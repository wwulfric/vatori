"""Run the macOS framework fixture's public file-grant APIs through a staged Linux host."""
import json
import os
import time
import traceback

from files_smoke import GLib, Gtk, directory, initialize, select_path, temporary, visible_picker, wait
from host import Host, ORIGIN


class FileIpcSmoke(Host):
    def __init__(self):
        self.commands_seen = []
        self.completed = False
        super().__init__()

    def send(self, message):
        if message["type"] == "capabilityResult":
            self.commands_seen.append((message["windowId"], message["payload"]["command"]))
        super().send(message)

    def open_window(self, payload):
        super().open_window(payload)
        GLib.idle_add(self.exercise)

    def javascript(self, script):
        response = []
        def complete(view, result):
            try:
                response.append((True, view.evaluate_javascript_finish(result).to_string()))
            except GLib.Error as error:
                response.append((False, error.message))
        self.browser.evaluate_javascript(script, -1, None, None, None, complete)
        success, value = wait(lambda: response and response[0], "WebKit script result")
        if not success:
            raise AssertionError(value)
        return value

    def click(self, id):
        find = f"document.getElementById({json.dumps(id)})"
        wait(lambda: self.javascript(f"Boolean({find})") == "true", id, 25)
        self.javascript(f"void {find}.click()")

    def stage(self, step, outcome, panel=None, path=None, extra=()):
        id = self.prefix + step
        self.click(id)
        if panel:
            chooser = visible_picker(panel)
            if path:
                select_path(chooser, path)
                if outcome == "TARGET_EXISTS":
                    confirm = wait(lambda: next((w for w in Gtk.Window.get_toplevels()
                                   if isinstance(w, Gtk.MessageDialog) and w.get_visible()
                                   and w.get_transient_for() == chooser), None), "replace confirmation")
                    confirm.response(confirm.get_response_for_widget(confirm.get_default_widget()))
            else:
                chooser.response(Gtk.ResponseType.CANCEL)
        value = ""
        deadline = time.monotonic() + 14
        while time.monotonic() < deadline:
            value = self.javascript(f"document.getElementById({json.dumps(id + '-status')})?.textContent")
            if "change=1" in value:
                break
            stop = time.monotonic() + .06
            wait(lambda: time.monotonic() >= stop, "next Flow patch")
        for field in ("outcome=" + outcome + " ", "client=true", "change=1", *extra):
            assert field in value, (step, field, value)

    def exercise(self):
        try:
            self.browser = self.view
            self.prefix = "framework-flow-file-write-grant-"
            path = directory / "vatori-file-write-grant-fixture.bin"
            self.write_fixture(path)
            self.stage("release", "RELEASED")
            self.stage("write-after-release", "UNAVAILABLE")
            self.stage("select-existing", "TARGET_EXISTS", "Flow file write grant existing target", path,
                       ("publicTokenHidden=true", "noPath=true", "originalGrantRetained=true"))
            self.stage("select-canceled", "CANCELED", "Flow file write grant canceled")
            expected = bytes(i % 251 for i in range(65536)) + bytes([0, 255, 1, 254, 42, 10])
            assert path.read_bytes() == expected
            path.rename(directory / "released.bin")
            self.browser.load_uri(ORIGIN)
            self.write_fixture(path)
            self.stage("cancel", "CANCELED", extra=("cancellationRequested=true", "nextOffset=65542"))
            self.stage("cancel-again", "ALREADY_CANCELED")
            self.stage("write-after-cancel", "UNAVAILABLE")
            assert path.read_bytes() == expected

            self.browser.load_uri(ORIGIN)
            self.prefix = "framework-flow-file-read-grant-"
            self.click(self.prefix + "open-route")
            self.click(self.prefix + "open-secondary")
            sibling = wait(lambda: self.windows.get("file-read-grant-secondary"), "read grant owner window")
            self.browser = sibling.view
            source = directory / "vatori-file-read-grant-fixture.txt"
            source.write_bytes(b"vatori-file-read-grant-fixture::0123456789::tail")
            self.stage("select-first", "SELECTED", "Flow file read grant explicit release", source,
                       ("backgroundSessionAbsent=true", "filename=" + source.name))
            self.stage("read-first", "DATA", extra=("contentMatches=true", "bytesRead=19"))
            self.stage("release-first", "RELEASED")
            self.stage("read-after-release", "UNAVAILABLE")
            self.stage("select-second", "SELECTED", "Flow file read grant automatic revoke", source)
            descriptor = next(iter(sibling.capabilities.grants.active.values()))
            sibling.window.close()
            wait(lambda: not sibling.capabilities.grants.active, "revoked read grant")
            assert descriptor.closing
            assert {("main", cmd) for cmd in ("fileDialog.saveNewWriteGrant", "fileGrant.write",
                   "fileGrant.releaseWrite")} <= set(self.commands_seen)
            assert {("file-read-grant-secondary", cmd) for cmd in ("fileDialog.openReadGrant",
                   "fileGrant.read", "fileGrant.release")} <= set(self.commands_seen)
            self.replay_after_exit(source)
            self.completed = True
            self.window.close()
        except Exception:
            self.fail(traceback.format_exc())
        return GLib.SOURCE_REMOVE

    def write_fixture(self, path):
        self.click(self.prefix + "open-route")
        self.stage("select-new", "SELECTED", "Flow file write grant new file", path,
                   ("publicTokenHidden=true", "noPath=true", "permissionAllowed=true"))
        self.stage("write-first", "WRITTEN", extra=("bytesWritten=65536",))
        self.stage("invalid-range", "INVALID_RANGE")
        self.stage("write-tail", "WRITTEN", extra=("nextOffset=65542",))

    def replay_after_exit(self, source):
        self.browser = self.view
        self.browser.load_uri(ORIGIN)
        self.prefix = "framework-flow-file-read-grant-replay-"
        self.click(self.prefix + "open-route")
        self.click(self.prefix + "open-secondary")
        owner = wait(lambda: self.windows.get("file-read-grant-replay-secondary"), "replay window")
        self.browser = owner.view
        self.stage("select-old", "SELECTED", "Flow file read grant before recovery", source,
                   ("handoffVerified=true",))
        previous = owner.capabilities
        old_pid = self.process.pid
        self.process.kill()
        wait(lambda: self.lifecycle.phase == "ready" and owner.capabilities is not previous,
             "recovered Java sidecar and window", 30)
        assert self.process.pid != old_pid and not previous.grants.active
        self.browser = owner.view
        self.stage("old-read", "UNAVAILABLE", extra=("sameTokenUsed=true", "recoveredProcess=true", "noContent=true"))
        self.stage("old-release", "UNAVAILABLE", extra=("handoffRetained=true",))
        self.stage("select-fresh", "SELECTED", "Flow file read grant after recovery", source,
                   ("freshTokenDistinct=true",))
        self.stage("fresh-read", "DATA", extra=("contentMatches=true",))
        self.stage("fresh-release", "RELEASED", extra=("handoffRemoved=true",))
        owner.window.close()


with temporary:
    os.environ["VATORI_FILE_READ_GRANT_REPLAY_HANDOFF"] = str(directory / "old-grant-token.bin")
    initialize()
    host = FileIpcSmoke()
    status = host.run()
    if status or not host.completed or host.process.returncode != 0:
        raise SystemExit(f"Linux file grant Java IPC failed (host {status}, sidecar {host.process.returncode})")
print("Linux Java file-grant selection, write, read, release, replay and owner-close passed")
