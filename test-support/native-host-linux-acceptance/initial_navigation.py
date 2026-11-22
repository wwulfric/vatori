"""Real WebKitGTK main navigation with a healthy or stalled bundled counter."""
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
import host
from host import Gio, GLib, Gtk, Host, ORIGIN, WebKit


class NavigationProbe(Host):
    def __init__(self, stalled):
        self.stalled = stalled
        self.request = None
        self.failures = []
        self.healthy = False
        self.secondary_finished = False
        super().__init__()

    def serve(self, request):
        if request.get_uri() == ORIGIN + "probe-secondary":
            content = GLib.Bytes.new(b"<html><title>Secondary</title></html>")
            request.finish(Gio.MemoryInputStream.new_from_bytes(content), content.get_size(), "text/html")
            return
        if self.stalled and request.get_uri() == ORIGIN:
            self.request = request  # Keep the real main-resource request pending.
            return
        super().serve(request)

    def open_window(self, payload):
        self.started = time.monotonic()
        super().open_window(payload)
        if self.stalled:
            scope = dict(self.main_scope, windowId="secondary", uiId="secondary")
            descriptor = dict(payload["application"]["mainWindow"], id="secondary", route="probe-secondary")
            secondary = self.create_window(descriptor, scope)
            secondary.view.connect("load-changed", self.secondary_loaded)
        else:
            GLib.timeout_add(50, self.check_finished)

    def secondary_loaded(self, view, event):
        if event == WebKit.LoadEvent.FINISHED and view.get_uri() == ORIGIN + "probe-secondary":
            self.secondary_finished = True

    def check_finished(self):
        if self.navigation_deadline:
            return True
        self.healthy = self.view.get_uri() == ORIGIN and not self.view.is_loading()
        return self.close()

    def fail(self, reason):
        self.failures.append(reason)
        return super().fail(reason)


Gtk.init()
for stalled in (False, True):
    if stalled:
        # Exercise the production GLib timer with a shorter test interval.
        host.INITIAL_NAVIGATION_TIMEOUT_MS = 5000
    probe = NavigationProbe(stalled)
    status = probe.run()
    assert probe.process.poll() == 0 and not probe.windows
    assert not probe.navigation_deadline and not probe.navigation_handlers
    if stalled:
        assert probe.secondary_finished and probe.request is not None and time.monotonic() - probe.started >= 5
        assert status == 1 and probe.failures == [
            "flowIpcInitialNavigationTimeout windowId=main generation=1 timeoutMs=5000"
        ], (status, probe.failures)
    else:
        assert status == 0 and probe.healthy and not probe.failures
print("PASS initial main navigation completion, scoped timeout and orderly sidecar exit")
