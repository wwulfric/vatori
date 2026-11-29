"""Recover the surviving GTK window with an interrupted fetch and active Flow push."""
import json
import os
from pathlib import Path
import signal
import sys

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
from host import GLib, Gtk, Host


class WindowRecovery(Host):
    def __init__(self):
        super().__init__()
        self.step = 0
        self.done = False
        self.request_count = 0

    def open_window(self, payload):
        super().open_window(payload)
        GLib.timeout_add(80, self.observe)

    def send(self, message):
        super().send(message)
        if (message["type"] == "opaqueHttpStreamOpen"
                and message["payload"]["url"].endswith("/interrupted-probe")):
            self.request_count += 1
            if self.step == 2:
                self.process.kill()

    def observe(self):
        state = self.windows.get("secondary")
        view = (state.view if state else self.view) if self.step != 2 else self.old_view
        view.evaluate_javascript("""JSON.stringify([
            document.querySelector('#ipc-standard-push-status')?.textContent,
            document.querySelector('#ipc-checkbox-status')?.textContent,
            window.VaadinDesktopIpcDiagnostics?.standardBundlePushConnected,
            window.VaadinDesktopIpcDiagnostics?.standardBundlePushAckCount,
            window.VaadinDesktopHostRecoveryGeneration, window.settled])""",
            -1, None, None, None, self.observed)
        return False

    def observed(self, view, result):
        try:
            push, checkbox, connected, acks, generation, settled = json.loads(
                view.evaluate_javascript_finish(result).to_string())
            ready = push == "Standard push 2 READY" and connected and acks >= 2
            state = self.windows.get("secondary")
            script = None
            if self.step == 0 and ready:
                script = "void document.querySelector('#ipc-open-secondary-window-button').click()"
                self.step = 1
            elif self.step == 1 and state and view == state.view and ready and checkbox:
                self.owner, self.old_view, self.old_process = state.window, state.view, self.process
                self.scope = dict(state.scope)
                self.closed_main_window = self.window.weak_ref()
                self.closed_main_view = self.view.weak_ref()
                self.window.close()
                assert "main" not in self.windows and self.window is None and self.view is None
                os.kill(self.process.pid, signal.SIGSTOP)
                script = """void fetch('https://app.vatori.invalid/interrupted-probe')
                    .then(()=>window.settled='unexpected-success',async error=>{
                        try {await fetch('https://app.vatori.invalid/interrupted-probe')}
                        catch (late) {window.settled=error.message+'|'+late.message}
                    })"""
                self.step = 2
            elif self.step == 2 and settled:
                assert not connected and settled == "Flow IPC sidecar disconnected|Flow IPC sidecar disconnected"
                assert self.request_count == 1
                self.step = 3
            elif self.step == 3 and generation == 1 and ready and checkbox:
                assert list(self.windows) == ["secondary"] and state.scope == self.scope
                assert self.closed_main_window() is None, "Closed main window is still retained"
                assert self.closed_main_view() is None, "Closed main WebView is still retained"
                assert state.window == self.owner and state.view != self.old_view
                assert self.old_process.poll() is not None and self.old_process.pid != self.process.pid
                script = "void document.querySelector('#ipc-checkbox').click()"
                self.step = 4
            elif self.step == 4 and checkbox == "Checkbox: checked":
                self.done = True
                state.window.close()
                return
            if script:
                view.evaluate_javascript(script, -1, None, None, None, self.delivered)
            GLib.timeout_add(80, self.observe)
        except Exception as error:
            self.fail(f"Window recovery step {self.step}: {error!r}")


if __name__ == "__main__":
    Gtk.init()
    host = WindowRecovery()
    GLib.timeout_add_seconds(45, host.fail, "Surviving window did not recover")
    if host.run() or not host.done or host.process.poll() != 0:
        sys.exit(f"Window/push recovery failed at step {host.step}")
    print("PASS primary close, interrupted fetch settlement, stale-document rejection, secondary push recovery and UIDL")
