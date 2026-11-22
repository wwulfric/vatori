"""Run real Linux clipboard, menu, keyboard, external drop and notification contracts."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import traceback

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
from host import DesktopCapabilities, GLib, Gtk, Host, ORIGIN
import gi
gi.require_version("GdkX11", "4.0")
from gi.repository import Gdk, GdkX11, Gio, Graphene
from native_input import Input
from native_notifications import Notifications


def until(probe, label, seconds=8):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        GLib.MainContext.default().iteration(False)
        result = probe()
        if result:
            return result
        time.sleep(.005)
    raise AssertionError(f"Timed out waiting for {label}")


def pause(duration):
    end = time.monotonic() + duration
    until(lambda: time.monotonic() >= end, "X event delivery")


def widgets(parent):
    yield parent
    child = parent.get_first_child()
    while child is not None:
        yield from widgets(child)
        child = child.get_next_sibling()


def drag_source(paths, wayland=False):
    window = Gtk.Window(title="External file source")
    window.set_default_size(160, 180)
    label = Gtk.Label(label="Drag this file")
    source = Gtk.DragSource(actions=Gdk.DragAction.COPY)
    uris = [Gio.File.new_for_path(path).get_uri() for path in paths]
    source.set_content(Gdk.ContentProvider.new_for_bytes("text/uri-list", GLib.Bytes.new("\r\n".join(uris).encode())))
    source.connect("drag-end", lambda *_: print("ended", flush=True))
    label.add_controller(source)
    window.set_child(label)
    window.present()
    print(0 if wayland else window.get_surface().get_xid(), flush=True)
    GLib.MainLoop().run()


class NativeSmoke(Host):
    completed = False
    quit_requested = False

    def close(self, *_):
        self.quit_requested = True
        return super().close()

    def open_window(self, payload):
        super().open_window(payload)
        self.view.connect("script-dialog", lambda _, dialog: self.fail("WebKit script dialog: " + dialog.get_message()))
        GLib.idle_add(self.exercise)

    def js(self, expression, view=None):
        values = []

        def done(view, result):
            try:
                values.append(json.loads(view.evaluate_javascript_finish(result).to_string()))
            except Exception as error:
                values.append(error)
        (view or self.view).evaluate_javascript("JSON.stringify((" + expression + ") ?? null)", -1, None,
                                               None, None, done)
        until(lambda: values, expression[:55])
        if isinstance(values[0], Exception):
            raise values[0]
        return values[0]

    def capability(self, command, arguments):
        result = []
        self.windows["main"].capabilities.execute(command, arguments, lambda **r: result.append(r))
        return until(lambda: result, command)[0]

    def clipboard(self):
        result = self.capability("clipboard.readText", {})
        assert result["success"] and result["mode"] == "native-gdk", result
        return result.get("text")

    def editing(self, driver):
        value = "Linux 剪贴板 😀"
        clipboard = self.window.get_clipboard()
        clipboard.set_content(Gdk.ContentProvider.new_for_bytes("application/octet-stream", GLib.Bytes.new(b"x")))
        assert self.clipboard() is None
        for text in ("", value):
            result = self.capability("clipboard.writeText", {"text": text})
            assert result["written"] and result["textLength"] == len(text) and self.clipboard() == text, result
        until(lambda: self.js("!!document.querySelector('#ipc-text-input')"), "Flow text input", 25)
        self.view.grab_focus()
        self.js("document.querySelector('#ipc-text-input').focus()")
        driver.focus(self.window.get_surface().get_xid())
        driver.keys("Control_L", "v")
        read = lambda: self.js("document.querySelector('#ipc-text-input').value")
        until(lambda: read() == value, "native paste")
        driver.keys("Control_L", "a")
        self.capability("clipboard.writeText", {"text": "copy sentinel"})
        driver.keys("Control_L", "c")
        until(lambda: self.clipboard() == value, "native copy")
        driver.keys("Control_L", "x")
        until(lambda: read() == "", "native cut")
        assert self.clipboard() == value
        driver.keys("Control_L", "z")
        until(lambda: read() == value, "native undo")
        menu = next(w for w in widgets(self.window.get_titlebar()) if isinstance(w, Gtk.MenuButton))
        menu.popup()
        until(lambda: self.window.activate_action("desktop.redo", None) and read() == "", "visible Edit menu redo")
        menu.popdown()
        self.view.grab_focus()
        assert self.window.activate_action("desktop.paste", None)
        until(lambda: read() == value, "Edit menu paste")
        assert self.window.activate_action("desktop.selectall", None)
        assert self.window.activate_action("desktop.copy", None)
        driver.keys("Tab")
        until(lambda: self.js("document.querySelector('#ipc-text-status').textContent") == "Text input: " + value,
              "Flow change event")

    def edit_reopen(self, driver):
        input_node = "document.querySelector('#ipc-text-input')"
        original = self.js(input_node + ".value")
        for text in ("second window", "reopened window"):
            self.js("document.querySelector('#ipc-open-secondary-window-button').click()")
            state = until(lambda: self.windows.get("secondary"), "secondary GTK window")
            until(lambda: self.js("!!" + input_node, state.view), "secondary Flow editor")
            assert self.js(input_node + ".value", state.view) == ""
            state.view.grab_focus()
            self.js(input_node + ".focus()", state.view)
            driver.focus(state.window.get_surface().get_xid())
            self.capability("clipboard.writeText", {"text": text})
            assert state.window.activate_action("desktop.paste", None)
            until(lambda: self.js(input_node + ".value", state.view) == text, "secondary native paste")
            assert self.js(input_node + ".value") == original
            if text == "second window":
                driver.keys("Control_L", "w")
                until(lambda: "secondary" not in self.windows, "close only the focused window")
            else:
                driver.keys("Control_L", "q")
                until(lambda: self.quit_requested, "quit from reopened secondary window")

    def notifications(self):
        service = Notifications()
        args = {"title": "Private smoke", "body": "<b>body & text</b>"}
        invalid = self.capability("notification.show", {**args, "title": " "})
        assert not invalid["scheduled"] and not service.messages
        caps = DesktopCapabilities(self.window)
        for identifier in (0, 41, 42):
            result = []
            caps.execute("notification.show", args, lambda **r: result.append(r))
            until(lambda: service.pending, "Notify")
            assert service.messages[-1][3:5] == ("Private smoke", "&lt;b&gt;body &amp; text&lt;/b&gt;")
            if identifier == 42:
                caps.close()
            service.reply(identifier)
            response = until(lambda: result, "Notify receipt")[0]
            assert response["scheduled"] == (identifier == 41), response
            if identifier == 41:
                assert response["notificationId"] == "41" and response["mode"] == "native-freedesktop-notifications"
            if identifier == 42:
                assert response["operationInvalidated"]
                until(lambda: service.closed == [42], "CloseNotification for retired request")

    def drop(self, driver):
        button = "document.querySelector('#framework-flow-external-file-drop-open-route')"
        until(lambda: self.js(f"!!{button}"), "framework route", 35)
        self.js(button + ".click()")
        upload = "document.querySelector('#framework-flow-external-file-drop-upload')"
        try:
            until(lambda: self.js(f"!!{upload}?.shadowRoot"), "Vaadin Upload", 15)
        except AssertionError as error:
            raise AssertionError(self.js("[location.href, document.body.innerText.slice(-900)]")) from error
        self.js(upload + ".scrollIntoView({block:'center'})")
        self.js("""document.addEventListener('drop', e => {
            window.dropResult = {trusted:e.isTrusted, types:[...e.dataTransfer.types],
                files:[...e.dataTransfer.files].map(f => f.name)};
        }, {capture:true, once:true})""")
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory, "external file.txt")
            file.write_text("external file contents")
            args = [sys.executable, __file__, sys.argv[1], "source", str(file)]
            with subprocess.Popen(args, stdout=subprocess.PIPE, text=True) as source:
                try:
                    source_id = int(source.stdout.readline())
                    driver.place(source_id, 10, 20)
                    driver.place(self.window.get_surface().get_xid(), 240, 20)
                    pause(.2)
                    point = self.view.compute_point(self.window, Graphene.Point().init(0, 0))[1]
                    x, y = self.js(f"""(() => {{
                        const r={upload}.getBoundingClientRect();
                        return [r.x + r.width / 2, r.y + r.height / 2];
                    }})()""")
                    end_x, end_y = int(240 + point.x + x), int(20 + point.y + y)
                    driver.move(80, 100)
                    driver.button(True)
                    for step in range(1, 40):
                        driver.move(80 + (end_x - 80) * step // 39, 100 + (end_y - 100) * step // 39)
                        pause(.025)
                    pause(.25)
                    driver.button(False)
                    result = until(lambda: self.js("window.dropResult"), "trusted external file drop")
                finally:
                    source.terminate()
            assert result["trusted"], result
            if result["files"]:
                assert result["files"] == [file.name] and "Files" in result["types"], result
                self.check_upload(file)
                print("Passed trusted native file drop to Vaadin Upload")
                self.view.reload()
                until(lambda: self.js("document.querySelector('#framework-flow-external-file-drop-listener-status')?.textContent?.includes('allFinished=0')"),
                      "fresh upload fixture", 25)
            else:
                assert "text/uri-list" in result["types"] and "Files" not in result["types"], result
                print("UNSUPPORTED: WebKitGTK trusted external drop exposed no files (webkit.org/b/271957)", flush=True)
            self.chooser(driver, file, upload)
            if not result["files"] and "--require-file-drop" in sys.argv:
                raise AssertionError("Required trusted external file drop did not supply the file to Vaadin Upload")

    def check_upload(self, file):
        prefix = "#framework-flow-external-file-drop-"
        def status(suffix):
            return self.js(f"document.querySelector('{prefix}{suffix}-status').textContent")
        digest = hashlib.sha256(file.read_bytes()).hexdigest()
        try:
            until(lambda: "allFinished=1" in status("listener"), "Vaadin upload completion", 15)
        except AssertionError as error:
            raise AssertionError([status(suffix) for suffix in ("listener", "upload", "response")]) from error
        report = status("upload")
        assert all(text in report for text in ("handlerCalls=1, handlerFailures=0", "fileName=" + file.name,
                   f"bytesRead={file.stat().st_size}", "sha256=" + digest, "requestMethod=POST, multipart=true")), report
        assert "successfulResponses=1, failedResponses=0" in status("response")

    def chooser(self, driver, file, upload):
        # Activate the real component upload button and let WebKit present its
        # native GtkFileChooser. The acceptance driver selects the private file.
        opened = []
        self.js(upload + """.shadowRoot.querySelector('input[type=file]').addEventListener('change', async e => {
           const f = e.target.files[0]; if (!f) return;
           try { window.chooserRead = [f.name, f.size, (await f.arrayBuffer()).byteLength]; }
           catch (error) { window.chooserRead = [f.name, f.size, String(error)]; }
        }, {once:true})""")
        self.view.connect("run-file-chooser", lambda _v, _r: opened.append(True) or False)
        button = f"({upload}.querySelector('[slot=add-button]') || {upload}.shadowRoot.querySelector('slot[name=add-button]')?.assignedElements()[0])"
        assert self.js(f"!!{button}"), self.js(upload + ".innerHTML")
        self.js(button + ".focus()")
        driver.focus(self.window.get_surface().get_xid())
        driver.keys("space")
        until(lambda: opened, "WebKit file chooser")
        picker = until(lambda: next((w for w in Gtk.Window.get_toplevels()
                                     if isinstance(w, Gtk.FileChooserDialog) and w.get_visible()), None),
                       "visible GTK chooser")
        picker.set_file(Gio.File.new_for_path(str(file)))
        until(lambda: picker.get_file() and picker.get_file().get_path() == str(file), "chooser selection")
        picker.response(Gtk.ResponseType.ACCEPT)
        observed = until(lambda: self.js("window.chooserRead"), "selected WebKit file")
        assert observed == [file.name, file.stat().st_size, file.stat().st_size], observed
        self.check_upload(file)
        print("Passed GTK file chooser to Vaadin multipart Upload with verified size and SHA-256")

    def flow_capabilities(self, restricted):
        def element(identifier):
            return "document.getElementById(" + json.dumps("framework-flow-" + identifier) + ")"
        def click(identifier):
            button = element(identifier)
            until(lambda: self.js(f"!!{button}"), identifier, 15)
            self.js(button + ".click()")
        def verify_status(identifier, text):
            node = element(identifier)
            until(lambda: text in (self.js(node + "?.textContent") or ""), text)

        self.view.load_uri(ORIGIN + "flow-clipboard-outcomes")
        if not restricted:
            clipboard = self.window.get_clipboard()
            clipboard.set_content(Gdk.ContentProvider.new_for_bytes("application/octet-stream", GLib.Bytes.new(b"x")))
            click("clipboard-outcomes-read-no-text")
            verify_status("clipboard-outcomes-no-text-status", "outcome=NO_TEXT textPresent=false")
            click("clipboard-outcomes-write-read-empty")
            verify_status("clipboard-outcomes-empty-status", "writeOutcome=WRITTEN readOutcome=TEXT textPresent=true length=0")
            print("Passed Flow clipboard NO_TEXT and empty TEXT results")
            return

        self.capability("clipboard.writeText", {"text": "original"})
        click("clipboard-outcomes-invoke-denied")
        verify_status("clipboard-outcomes-denied-status", "writeOutcome=DENIED")
        verify_status("clipboard-outcomes-denied-status", "readOutcome=DENIED textPresent=false")
        assert self.clipboard() == "original"
        service = Notifications()
        self.view.load_uri(ORIGIN + "flow-notification-delivery")
        click("notification-delivery-invoke-probe")
        until(lambda: service.pending, "notification requested from Java")
        assert service.messages[-1][3:5] == ("Vatori foreground probe", "Native foreground delivery validation")
        service.reply(58)
        verify_status("notification-delivery-probe-status", "outcome=SCHEDULED success=true scheduled=true notificationIdPresent=true")
        verify_status("notification-delivery-probe-status", "permissionMetadataValid=true")
        digest = self.js(element("notification-delivery-probe-status") + ".dataset.notificationDigest")
        assert digest == hashlib.sha256(b"58").hexdigest(), digest
        print("Passed manifest-denied clipboard and manifest-authorized notification scheduling through the Java sidecar")

    def exercise(self):
        try:
            driver = Input()
            if sys.argv[2] == "upload":
                self.drop(driver)
                self.flow_capabilities(False)
            elif sys.argv[2] == "notifications":
                until(lambda: self.js("!!document.querySelector('#framework-flow-notification-delivery-open-route')"),
                      "framework notification fixture", 30)
                self.flow_capabilities(True)
            else:
                self.editing(driver)
                self.notifications()
                self.edit_reopen(driver)
                print("Passed Linux native clipboard, per-window editing, close/reopen, quit and notification contracts")
            if not self.quit_requested:
                driver.focus(self.window.get_surface().get_xid())
                driver.keys("Control_L", "w")
                until(lambda: "main" not in self.windows, "native close shortcut")
            self.completed = True
        except Exception:
            self.fail(traceback.format_exc())
        return False


if __name__ == "__main__":
    Gtk.init()
    if sys.argv[2] == "source":
        drag_source(sys.argv[3:])
    else:
        host = NativeSmoke()
        assert host.run() == 0 and host.completed
