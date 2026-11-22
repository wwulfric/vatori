"""Main-context accounting shared across window and sidecar lifetimes."""
from gi.repository import GLib


class NativeCleanup:
    def __init__(self):
        self.pending = set()
        self.failures = 0
        self.loop = None

    def begin(self):
        token = object()
        self.pending.add(token)
        return token

    def complete(self, token, succeeded=True):
        self.pending.remove(token)
        if not succeeded:
            self.failures += 1
        if not self.pending and self.loop:
            self.loop.quit()

    def drain(self, timeout_ms=2000):
        if self.pending:
            self.loop = GLib.MainLoop()
            timer = GLib.timeout_source_new(timeout_ms)
            def timed_out(*_):
                self.loop.quit()
                return GLib.SOURCE_REMOVE
            timer.set_callback(timed_out)
            timer.attach(self.loop.get_context())
            try:
                self.loop.run()
            finally:
                timer.destroy()
                self.loop = None
        return not self.pending and not self.failures
