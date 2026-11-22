"""Exercise a freshly staged Linux host from outside the checkout."""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile

APP = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(APP))
from host import GLib, Gtk, Host, ORIGIN


class CounterSmoke(Host):
    def __init__(self, allowed, dry_run=False):
        super().__init__()
        self.allowed = allowed
        self.dry_run = dry_run
        self.step = 0
        self.results = []
        self.request_types = set()
        self.response_types = set()
        self.closed = False

    def send(self, message):
        self.request_types.add(message["type"])
        if message["type"] == "capabilityResult":
            payload = message["payload"]
            assert payload["permissionManifestLoaded"] and payload["permissionScope"] == "window:main"
            assert payload["permissionManifestPath"] == "$APP/desktop-capabilities.json"
            assert payload["permissionManifestCommands"] == ("window.setTitle" if self.allowed and not self.dry_run else "")
            assert payload["permissionReason"] == ("dry-run-would-deny" if self.dry_run else
                                                  "manifest-allow" if self.allowed else "manifest-denied")
            self.results.append(message["payload"]["success"])
        super().send(message)

    def receive(self, message):
        self.response_types.add(message["type"])
        return super().receive(message)

    def open_window(self, payload):
        super().open_window(payload)
        GLib.timeout_add(100, self.observe)
        GLib.timeout_add_seconds(25, self.fail, "Counter interaction timed out")

    def observe(self):
        script = """JSON.stringify([location.href,
            document.querySelector('#counter-value')?.textContent,
            document.querySelector('h2')?.textContent])"""
        self.view.evaluate_javascript(script, -1, None, None, None, self.observed)
        return False

    def observed(self, view, result):
        try:
            url, count, heading = json.loads(view.evaluate_javascript_finish(result).to_string())
            title = self.window.get_title()
            if self.step < 3:
                expected = f"Counter: {self.step}" if self.allowed and self.step else "Vaadin Desktop Counter"
                matches = (url == ORIGIN and count == str(self.step) and title == expected
                           and self.results == [self.allowed] * self.step)
            elif self.step == 3:
                matches = url == ORIGIN + "details" and heading == "Counter details"
            else:
                matches = url == ORIGIN and count == "0"
            if matches:
                if self.step == 4:
                    self.closed = True
                    self.window.close()
                    return
                selector = "#counter-button" if self.step < 2 else "a"
                self.step += 1
                view.evaluate_javascript(f"void document.querySelector('{selector}').click()",
                                         -1, None, None, None, self.delivered)
            GLib.timeout_add(100, self.observe)
        except Exception as error:
            self.fail(f"Counter step {self.step}: {error}")


class PushSmoke(Host):
    """Reuse the macOS baseline's background UI.access fixture and browser bridge."""

    def open_window(self, payload):
        super().open_window(payload)
        self.completed = False
        self.step = 0
        GLib.timeout_add(100, self.observe)
        GLib.timeout_add_seconds(25, self.fail, "Push delivery timed out")

    def observe(self):
        state = self.windows.get("secondary")
        view = state.view if self.step in (1, 2, 5) and state else self.view
        script = """JSON.stringify([
            document.querySelector('#ipc-standard-push-status')?.textContent,
            window.VaadinDesktopIpcDiagnostics?.standardBundlePushAckCount || 0,
            window.VaadinDesktopIpcDiagnostics?.standardBundlePushConnected,
            location.href, document.querySelector('#ipc-checkbox-status')?.textContent,
            document.querySelector('#ipc-window-status')?.textContent])"""
        view.evaluate_javascript(script, -1, None, None, None, self.observed)
        return False

    def observed(self, view, result):
        try:
            text, acknowledgements, connected, url, checkbox, windows = json.loads(
                view.evaluate_javascript_finish(result).to_string())
            selector = None
            if self.step == 0 and text == "Standard push 2 READY" and connected and acknowledgements >= 2:
                selector = "#ipc-open-secondary-window-button"
            elif self.step == 1 and url == ORIGIN + "secondary" and checkbox:
                self.old_scope = self.windows["secondary"].scope.copy()
                selector = "#ipc-checkbox"
            elif self.step == 2 and checkbox == "Checkbox: checked":
                selector = "#ipc-close-secondary-window-button"
            elif self.step == 3 and "secondary" not in self.windows and windows == "Window: secondary opened":
                selector = "#ipc-open-secondary-window-button"
            elif self.step == 4 and "secondary" in self.windows:
                if self.windows["secondary"].scope["sessionId"] == self.old_scope["sessionId"]:
                    raise RuntimeError("Reopened window reused its retired session")
                self.window.close()
                self.step += 1
            elif self.step == 5 and url == ORIGIN + "secondary" and text == "Standard push 2 READY":
                if "main" in self.windows or self.process.poll() is not None:
                    raise RuntimeError("Main-window close did not preserve its sibling")
                self.completed = True
                self.windows["secondary"].window.close()
                return
            if selector:
                self.step += 1
                view.evaluate_javascript(f"void document.querySelector('{selector}').click()",
                                         -1, None, None, None, self.delivered)
            GLib.timeout_add(100, self.observe)
        except Exception as error:
            self.fail(str(error))


class CompatibilitySmoke(Host):
    def open_window(self, payload):
        super().open_window(payload)
        self.clicked = self.completed = False
        GLib.timeout_add(100, self.observe)
        GLib.timeout_add_seconds(45, self.fail, "Compatibility counter timed out")

    def observe(self):
        script = """JSON.stringify([location.origin,
            Boolean(window.VaadinDesktopOpaqueHttp),
            document.querySelector('#ipc-status')?.textContent])"""
        self.view.evaluate_javascript(script, -1, None, None, None, self.observed)
        return False

    def observed(self, view, result):
        try:
            origin, bridge, status = json.loads(view.evaluate_javascript_finish(result).to_string())
            if bridge:
                raise RuntimeError("Opaque bridge present on compatibility transport")
            if status == "Clicks: 0" and not self.clicked:
                if not origin.startswith("http://127.0.0.1:"):
                    raise RuntimeError(f"Unexpected compatibility origin {origin}")
                self.clicked = True
                view.evaluate_javascript("void document.querySelector('#ipc-button').click()",
                                         -1, None, None, None, self.delivered)
            if status == "Clicks: 1" and self.window.get_title() == "Vaadin Desktop Smoke App - 1":
                self.completed = True
                self.window.close()
                return
            GLib.timeout_add(100, self.observe)
        except Exception as error:
            self.fail(str(error))


def run_counter(allowed, dry_run=False):
    Gtk.init()
    host = CounterSmoke(allowed, dry_run)
    status = host.run()
    if status or not host.closed or host.process.poll() != 0:
        raise RuntimeError(f"Counter step {host.step}, host={status}, sidecar={host.process.returncode}")
    if not {"opaqueHttpStreamOpen", "windowClosed", "shutdown"} <= host.request_types:
        raise RuntimeError(f"Incomplete request or shutdown sequence: {host.request_types}")
    if "opaqueHttpStreamResponseEnd" not in host.response_types:
        raise RuntimeError("Missing sidecar response terminal")


def child(command, *, environment=None, error=None):
    # Kill the entire child group on a hung callback, including its Java process.
    with subprocess.Popen(command, env=environment, start_new_session=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as proc:
        try:
            output, _ = proc.communicate(timeout=45)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise
    if error is None:
        if proc.returncode:
            raise RuntimeError(output)
    elif proc.returncode != 1 or error not in output:
        raise RuntimeError(f"Expected exit 1 with {error!r}, got {proc.returncode}: {output}")


def run_suite():
    runner = [sys.executable, __file__, str(APP)]
    launch = [sys.executable, str(APP / "host.py")]
    child([*runner, "allow"])
    print("PASS counter, title, route round-trip, Flow IPC and graceful close", flush=True)
    permissions = APP / "desktop-capabilities.json"
    manifest = json.loads(permissions.read_text())
    manifest["windows"][0]["commands"] = []
    permissions.write_text(json.dumps(manifest))
    child([*runner, "deny"])
    print("PASS denied window command returns failure while Flow UI remains functional", flush=True)
    permissions.write_text(json.dumps({**manifest, "permissionMode": "trace-only-dry-run"}))
    child([*runner, "dry-run"])
    print("PASS dry-run reports the denied permission and the actual operation result", flush=True)

    config_file = APP / "VatoriHost.json"
    config = json.loads(config_file.read_text())
    (APP / "external").symlink_to(APP.parent)
    os.mkfifo(APP / "pipe")
    for key, value, reason in [
            ("webApp", "../source", "Invalid bundle-relative path"),
            ("webApp", "~user/webapp", "Invalid bundle-relative path"),
            ("webApp", "external", "Resource outside bundle"),
            ("opaqueBridge", "missing.js", "Missing regular file"),
            ("sidecarJar", "FlowWebApp", "Missing regular file"),
            ("capabilityManifest", "pipe", "Missing regular file"),
            ("applicationResources", "VatoriHost.json", "Missing application resources directory"),
            ("sidecarStartup", {"readyTimeoutSeconds": 0}, "Invalid sidecar ready timeout"),
            ("runtimeCandidates", {"invalid candidate": {}}, "Invalid runtime candidate"),
            ("version", True, "Unsupported launch manifest"),
            ("version", 2, "Unsupported launch manifest")]:
        config_file.write_text(json.dumps({**config, key: value}))
        child(launch, error=reason)
    config["sidecarStartup"]["readyTimeoutSeconds"] = 1
    config_file.write_text(json.dumps(config))
    print("PASS invalid launch version, escaping and missing/wrong-kind resources", flush=True)
    with tempfile.TemporaryDirectory() as directory:
        java = Path(directory, "bin/java")
        java.parent.mkdir()
        env = dict(os.environ, JAVA_HOME=directory)
        for body, reason in [
                ("exit 7", "Sidecar output closed"),
                ("read -r line", "Sidecar ready timed out"),
                ("""echo 'VFIPC {"version":"1","type":"ready"}'; read -r line""",
                 "Invalid envelope version"),
                ("""echo 'VFIPC {"version":1,"type":"ready","windowId":"other"}'; read -r line""",
                 "Invalid ready scope")]:
            java.write_text("#!/bin/sh\necho $$ > \"$JAVA_HOME/pid\"\n" + body + "\n")
            java.chmod(0o700)
            child(launch, environment=env, error=reason)
            pid = int(Path(directory, "pid").read_text())
            if Path(f"/proc/{pid}").exists():
                raise RuntimeError(f"Sidecar {pid} survived host exit")
    print("PASS early sidecar exit, ready timeout, invalid version/scope and process cleanup", flush=True)


if __name__ == "__main__":
    if sys.argv[2:] == ["compat"]:
        Gtk.init()
        host = CompatibilitySmoke()
        if host.run() or not host.completed:
            sys.exit("Compatibility HTTP regression failed")
        print("PASS real Spring loopback view and IPC window-title result")
    elif sys.argv[2:] == ["push"]:
        Gtk.init()
        host = PushSmoke()
        if host.run() or not host.completed:
            sys.exit("Push regression failed")
        print("PASS push delivery/ack, secondary interaction, scoped close/reopen, last-window shutdown")
    elif len(sys.argv) == 3:
        run_counter(sys.argv[2] in ("allow", "dry-run"), sys.argv[2] == "dry-run")
    else:
        with tempfile.TemporaryDirectory() as directory:
            # Faults change resources and permissions. Keep the built bundle
            # intact for the independent lifecycle and desktop scenarios.
            APP = Path(directory) / "copy"
            shutil.copytree(Path(sys.argv[1]), APP)
            run_suite()
