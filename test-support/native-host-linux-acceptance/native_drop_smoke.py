"""Exercise the native file listener with real cross-process GTK drag sessions."""
import hashlib
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import traceback

from native_smoke import Gtk, Graphene, NativeSmoke, drag_source, pause, until
from native_input import Input


class XInput(Input):
    def place_window(self, pid, xid, x, y):
        self.place(xid, x, y)
        return x, y


class DropSmoke(NativeSmoke):
    def __init__(self, wayland, mode):
        super().__init__()
        self.wayland = wayland
        self.mode = mode
        self.drops = []
        self.subscriptions = []
        if wayland:
            from wayland_input import WaylandInput
            self.driver = WaylandInput()
        else:
            self.driver = XInput()

    def send(self, message):
        if message["type"] == "fileDrop":
            self.drops.append(message)
        if message["type"] == "capabilityResult" and message["payload"].get("command") == "fileDrop.subscribe":
            self.subscriptions.append(message["payload"])
        return super().send(message)

    def element(self, identifier, expression):
        return self.js(f"document.getElementById({json.dumps(identifier)})?.{expression}")

    def text(self, identifier, expected):
        until(lambda: self.element(identifier, "textContent") == expected, expected)

    def point(self, identifier):
        cx, cy = self.js(f"""(() => {{
          const b = document.getElementById({json.dumps(identifier)}).getBoundingClientRect();
          return [b.x + b.width / 2, b.y + b.height / 2];
        }})()""")
        offset = self.view.compute_point(self.window, Graphene.Point().init(0, 0))[1]
        return (int(self.origin[0] + offset.x + cx), int(self.origin[1] + offset.y + cy))

    def drag(self, start, end, started=None):
        x, y = start
        self.driver.move(x, y)
        pause(.1)
        self.driver.button(True)
        try:
            for step in range(1, 33):
                self.driver.move(x + (end[0] - x) * step // 32, y + (end[1] - y) * step // 32)
                pause(.03)
                if started is not None and step == 12:
                    started()
            pause(.2)
        finally:
            self.driver.button(False)

    def external(self, *paths):
        command = [sys.executable, __file__, sys.argv[1], sys.argv[2], "source", *paths]
        with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as source:
            def line():
                until(lambda: select.select([source.stdout], [], [], 0)[0], "external GTK source")
                return source.stdout.readline().strip()
            try:
                xid = int(line())
                origin = self.driver.place_window(source.pid, xid, 10, 20)
                self.element("native-drop-surface", "scrollIntoView({block:'center'})")
                pause(.15)
                self.drag((origin[0] + 80, origin[1] + 90), self.point("native-drop-surface"))
                assert line() == "ended", "GTK did not complete the external drag"
                pause(.15)
            finally:
                source.terminate()

    @staticmethod
    def descriptors(path):
        selected = path.stat()
        total = 0
        for fd in Path("/proc/self/fd").iterdir():
            try:
                info = fd.stat()
            except FileNotFoundError:
                continue
            if (info.st_dev, info.st_ino) == (selected.st_dev, selected.st_ino):
                total += 1
        return total

    @staticmethod
    def report(path):
        data = path.read_bytes()
        reads = max(1, (len(data) + 65535) // 65536)
        return f"{path.name} {len(data)} {len(data)} {reads} {hashlib.sha256(data).hexdigest()} RELEASED UNAVAILABLE"

    def page_drag(self):
        target = "framework-flow-dnd-target"
        source = "framework-flow-dnd-source"
        self.element(target, "scrollIntoView({block:'center'})")
        self.js("""(() => { window.pageDragEvents = [];
          for (const type of ['pointerdown', 'dragstart', 'drop', 'dragend']) {
            document.addEventListener(type, e => window.pageDragEvents.push([e.type, e.target.id, e.clientX, e.clientY,
                e.dataTransfer?.effectAllowed, e.dataTransfer?.dropEffect]), true);
          }
          window.addEventListener('error', e => window.pageDragEvents.push(['error', e.message]));
          window.addEventListener('unhandledrejection', e => window.pageDragEvents.push(['rejected', String(e.reason)]));
        })()""")
        self.view.grab_focus()
        if not self.wayland:
            self.driver.focus(self.window.get_surface().get_xid())
        pause(.15)
        start, end = self.point(source), self.point(target)
        def started():
            until(lambda: "data=flow-dnd-payload" in self.element("framework-flow-dnd-start-status", "textContent"),
                  "Flow server processed drag start")
        self.drag(start, end, started)
        try:
            until(lambda: "data=flow-dnd-payload" in (self.element("framework-flow-dnd-drop-status", "textContent") or ""),
                  "the original Flow DnD source and payload")
        except AssertionError as error:
            status = [self.element("framework-flow-dnd-" + suffix + "-status", "textContent")
                      for suffix in ("start", "drop", "end")]
            raise AssertionError((start, end, status, self.js("window.pageDragEvents"),
                                  self.js("window.VaadinDesktopIpcDiagnostics?.standardBundleOpaqueResponseError"))) from error
        assert "client=true change=1" in self.element("framework-flow-dnd-drop-status", "textContent")
        assert not self.drops

    def allowed(self, first, second):
        self.text("native-drop-subscription", "active")
        assert self.subscriptions[-1]["permissionDecision"] == "allowed" and self.subscriptions[-1]["success"]
        self.page_drag()
        self.external(first, first.parent)
        assert not self.drops, "partial invalid drop escaped to the listener"
        until(lambda: self.descriptors(first) == 0, "rejected batch released all opened files")
        self.external(first, second)
        self.text("native-drop-receipt", "1 | " + self.report(first) + " | " + self.report(second))
        assert len(self.drops) == 1
        event = self.drops[0]
        assert all(event[k] == v for k, v in self.main_scope.items())
        payload = event["payload"]
        assert set(payload) == {"subscriptionId", "files"} and payload["subscriptionId"]
        assert len({item["grantId"] for item in payload["files"]}) == 2
        for path, item in zip((first, second), payload["files"], strict=True):
            assert set(item) == {"grantId", "filename", "byteCount", "maxReadBytes"}
            assert (item["filename"], item["byteCount"], item["maxReadBytes"]) == (path.name, path.stat().st_size, 65536)
        assert str(first.parent) not in json.dumps(event)
        until(lambda: self.descriptors(first) == self.descriptors(second) == 0, "release from Java")

        self.element("native-drop-hold", "click()")
        self.text("native-drop-receipt", "waiting to retain")
        self.external(second)
        self.text("native-drop-receipt", "2 | retained " + second.name)
        assert self.descriptors(second) > 0
        self.element("native-drop-stop", "click()")
        self.text("native-drop-subscription", "inactive")
        self.external(first)
        assert len(self.drops) == 2
        self.element("native-drop-read", "click()")
        self.text("native-drop-receipt", self.report(second))

        self.element("native-drop-listen", "click()")
        self.text("native-drop-subscription", "active")
        self.element("native-drop-hold", "click()")
        self.text("native-drop-receipt", "waiting to retain")
        self.external(first)
        self.text("native-drop-receipt", "3 | retained " + first.name)
        assert self.drops[-1]["payload"]["subscriptionId"] != payload["subscriptionId"]
        assert self.descriptors(first) > 0
        self.window.close()
        until(lambda: self.descriptors(first) == 0, "window close retired the retained native grant")

    def exercise(self):
        try:
            until(lambda: self.js("!!document.querySelector('#framework-native-file-drop-open-route')"),
                  "initial Flow page", 30)
            self.element("framework-native-file-drop-open-route", "click()")
            self.text("native-drop-subscription", "inactive")
            xid = 0 if self.wayland else self.window.get_surface().get_xid()
            self.origin = self.driver.place_window(os.getpid(), xid, 240, 20)
            # Block browser navigation for unclaimed file URLs. Page drags keep
            # their original handlers, and the probe only observes real drops.
            if self.mode != "allowed":
                self.js("""(() => {
                  window.unclaimed = 0;
                  for (const name of ['dragover','drop']) document.addEventListener(name, e => {
                    if (e.dataTransfer.types.includes('text/uri-list')) {
                      e.preventDefault(); if (name === 'drop' && e.isTrusted) window.unclaimed++;
                    }
                  }, true);
                })()""")
            self.element("native-drop-listen", "click()")
            with tempfile.TemporaryDirectory() as directory:
                first = Path(directory, "outside GTK 文档.bin")
                first.write_bytes(bytes(range(256)) * 517)
                second = Path(directory, "empty.txt")
                second.touch()
                if self.mode == "allowed":
                    self.allowed(first, second)
                else:
                    self.text("native-drop-subscription", "rejected")
                    result = self.subscriptions[-1]
                    assert not result["success"] and result["permissionDecision"] == "denied", result
                    if self.mode == "no-release":
                        assert result["permissionReason"] == "missing-drop-permissions"
                        assert result["missingPermissions"] == ["fileGrant.release"]
                    else:
                        assert result["permissionReason"] == "manifest-denied"
                    self.external(first)
                    until(lambda: self.js("window.unclaimed") == 1, "trusted file drop reached the unclaimed WebView")
                    assert not self.drops and self.descriptors(first) == 0
                    self.text("native-drop-receipt", "none")
                    self.window.close()
            self.completed = True
        except Exception:
            self.fail(traceback.format_exc())
        return False


if __name__ == "__main__":
    Gtk.init()
    wayland = sys.argv[2] == "wayland"
    if sys.argv[3] == "source":
        drag_source(sys.argv[4:], wayland)
    else:
        host = DropSmoke(wayland, sys.argv[3])
        assert host.run() == 0 and host.completed
        print(f"Passed {sys.argv[2]} native GTK file drops through Java ({host.mode})")
