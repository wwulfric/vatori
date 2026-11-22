"""Hold three native operations across real host shutdown and verify their finalizers."""
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import traceback
from unittest.mock import patch

staged = str(Path(sys.argv[1]).resolve())
from files_smoke import GLib, closed, directory, initialize, pending, temporary, visible_picker, wait
from file_grants import FileGrants
from host import Host
from native_notifications import Notifications


def hang_in_filesystem():
    grants = FileGrants()
    token = grants.acquire(directory / "stuck.bin", True)["grantId"]
    entered = threading.Event()
    def blocked(*args):
        entered.set()
        threading.Event().wait()
    with patch.object(os, "pwrite", blocked):
        result = pending(grants, "fileGrant.write", grantId=token, offset=0, bodyBase64="YQ==")
        wait(entered.is_set, "stuck filesystem")
        grants.close("host-shutdown")
        start = time.monotonic()
        assert not grants.cleanup.drain(100)
        assert time.monotonic() - start < 1 and len(grants.cleanup.pending) == 1
        assert result[0]["operationInvalidated"]
    # The caller also times this interpreter's exit, including outstanding workers.


class ShutdownSmoke(Host):
    def open_window(self, payload):
        super().open_window(payload)
        GLib.idle_add(self.prepare)

    def prepare(self):
        try:
            self.service = Notifications()
            self.caps = self.windows["main"].capabilities
            token = self.caps.grants.acquire(directory / "partial.bin", True)["grantId"]
            self.fd = self.caps.grants.active[token].fd
            self.writing = pending(self.caps, "fileGrant.write", grantId=token, offset=0, bodyBase64="YWJj")
            wait(wrote.is_set, "partial file write")
            self.notifying = pending(self.caps, "notification.show", title="Retire", body="pending")
            wait(lambda: self.service.pending, "submitted notification")
            self.choosing = pending(self.caps, "fileDialog.openReadGrant", title="Shutdown with chooser")
            visible_picker("Shutdown with chooser")
            GLib.idle_add(self.resume_during_cleanup)
            self.close()
        except Exception:
            self.fail(traceback.format_exc())
        return GLib.SOURCE_REMOVE

    def resume_during_cleanup(self):
        if not self.stopping:
            return GLib.SOURCE_CONTINUE
        self.service.reply(41)
        resume.set()
        return GLib.SOURCE_REMOVE

    def send(self, message):
        if message["type"] == "shutdown":
            self.snapshot = (len(self.cleanup.pending), closed(self.fd), list(self.service.closed))
        super().send(message)


with temporary:
    if sys.argv[2:] == ["timeout"]:
        hang_in_filesystem()
    else:
        initialize()
        subprocess.run([sys.executable, __file__, staged, "timeout"], check=True, timeout=6)
        wrote, resume = threading.Event(), threading.Event()
        write = os.pwrite
        def partial(fd, data, offset):
            count = write(fd, data[:1], offset)
            wrote.set()
            if not resume.wait(8):
                raise OSError("host shutdown stalled")
            return count
        with patch.object(os, "pwrite", partial):
            host = ShutdownSmoke()
            try:
                status = host.run()
            finally:
                resume.set()
        assert status == 0 and host.process.returncode == 0
        assert host.snapshot == (0, True, [41]), host.snapshot
        for result in (host.writing, host.notifying, host.choosing):
            assert len(result) == 1 and result[0]["operationInvalidated"], result
        assert (directory / "partial.bin").read_bytes() == b"a"
        print("Linux host drained chooser, notification receipt and in-flight file write before shutdown")
