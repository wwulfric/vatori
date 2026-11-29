"""One subprocess generation's ordered, bounded stdin/stdout channel."""
from collections import deque
import json
import os
import subprocess
import threading
import time

from gi.repository import GLib


class SidecarChannel:
    byte_limit = 16 * 1024 * 1024
    frame_limit = 256
    idle_seconds = 10

    def __init__(self, java, env, jar, receive, failed):
        self.process = subprocess.Popen([java, "-jar", jar], cwd=jar.parent, env=env,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        self.receive = receive
        self.failed = failed
        self.frames = deque()
        self.size = self.offset = 0
        self.watch = self.timer = 0
        self.retired = False
        self.input_closed = False
        self.progress = 0
        self.pending = threading.BoundedSemaphore(4)
        os.set_blocking(self.process.stdin.fileno(), False)
        threading.Thread(target=self.read, daemon=True).start()

    def dispatch(self, message):
        self.pending.release()
        if not self.retired:
            self.receive(self, message)
        return False

    def read(self):
        try:
            # Buffered readline avoids a syscall per byte on the raw pipe.
            with os.fdopen(os.dup(self.process.stdout.fileno()), "rb") as stream:
                while not self.retired:
                    line = stream.readline(self.byte_limit + 1)
                    if not line:
                        break
                    if len(line) > self.byte_limit:
                        raise ValueError("Sidecar output frame exceeds byte limit")
                    if line.startswith(b"VFIPC "):
                        message = json.loads(line[6:])
                        while not self.retired:
                            if self.pending.acquire(timeout=.1):
                                GLib.idle_add(self.dispatch, message)
                                break
        except (OSError, ValueError) as error:
            GLib.idle_add(self.failed, self, f"Invalid sidecar output: {error}")
        finally:
            self.process.stdout.close()
        GLib.idle_add(self.failed, self, "Sidecar output closed")

    @staticmethod
    def frame(message):
        return b"VFIPC " + json.dumps(message, separators=(",", ":")).encode() + b"\n"

    def send(self, message):
        if self.retired or self.input_closed:
            return False
        frame = self.frame(message)
        if len(self.frames) >= self.frame_limit or self.size + len(frame) > self.byte_limit:
            self.failed(self, "Sidecar input queue full")
            return False
        self.frames.append(frame)
        self.size += len(frame)
        if self.watch:
            return True
        self.progress = time.monotonic()
        pending = self.drain()
        if pending:
            self.watch = GLib.io_add_watch(self.process.stdin.fileno(), GLib.PRIORITY_DEFAULT,
                                           GLib.IO_OUT | GLib.IO_HUP | GLib.IO_ERR, self.writable)
            self.timer = GLib.timeout_add(250, self.check_progress)
        return pending is not None

    def drain(self):
        budget = 256 * 1024
        try:
            while self.frames and budget:
                data = self.frames[0]
                n = os.write(self.process.stdin.fileno(), memoryview(data)[self.offset:self.offset+budget])
                self.offset += n
                budget -= n
                self.progress = time.monotonic()
                if self.offset == len(data):
                    self.size -= len(self.frames.popleft())
                    self.offset = 0
        except BlockingIOError:
            return True
        except BrokenPipeError as error:
            self.input_closed = True
            # The kernel can close stdin before waitpid reports exit and before
            # the queued stdout EOF reaches this context. Keep a live child
            # that closed only stdin distinguishable from a crashed generation.
            GLib.timeout_add(100, self.check_closed_input, str(error))
            return None
        except OSError as error:
            self.failed(self, f"Sidecar input failed: {error}")
            return None
        return bool(self.frames)

    def check_closed_input(self, error):
        if not self.retired:
            if self.process.poll() is None:
                self.failed(self, f"Sidecar input failed: {error}")
            else:
                self.failed(self, "Sidecar output closed")
        return False

    def writable(self, fd, condition):
        if self.drain():
            return True
        self.watch = 0
        if self.timer:
            GLib.source_remove(self.timer)
            self.timer = 0
        return False

    def check_progress(self):
        if time.monotonic() - self.progress < self.idle_seconds:
            return True
        self.timer = 0
        self.failed(self, "Sidecar input stalled")
        return False

    def retire(self, shutdown):
        if self.retired:
            return
        self.retired = True
        for source in (self.watch, self.timer):
            if source:
                GLib.source_remove(source)
        self.watch = self.timer = 0
        self.frames.clear()
        self.size = 0
        self.retirement_step = 0
        self.retirement_deadline = time.monotonic() + 1.5
        try:
            # Never splice shutdown into a partially written VFIPC frame.
            if not self.offset:
                os.write(self.process.stdin.fileno(), self.frame(shutdown))
        except OSError:
            pass
        self.process.stdin.close()

    def poll_retirement(self):
        """One deadline per retained child, including when shutdown takes over."""
        if self.process.poll() is not None:
            return True
        if time.monotonic() < self.retirement_deadline:
            return False
        if self.retirement_step == 0:
            self.process.terminate()
            self.retirement_deadline = time.monotonic() + 1.5
        elif self.retirement_step == 1:
            self.process.kill()
            self.retirement_deadline = time.monotonic() + 3
        else:
            raise TimeoutError(f"Sidecar {self.process.pid} exit not confirmed after SIGKILL")
        self.retirement_step += 1
        return False

    def reap(self):
        try:
            while not self.poll_retirement():
                time.sleep(.025)
        except OSError:
            # Final host shutdown owns the retained child even if a previous
            # retirement could not confirm exit. Retry and require waitpid.
            self.process.kill()
            self.process.wait(timeout=3)
        return self.process.returncode
