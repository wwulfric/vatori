"""Window-owned file descriptors. Grant admission runs on the GTK main context."""
import base64
import binascii
from concurrent.futures import Future
from dataclasses import dataclass, field
import os
from queue import SimpleQueue
import stat
import threading
import uuid

from gi.repository import GLib
from native_cleanup import NativeCleanup


BLOCK = 64 * 1024
LIMIT = 32
MAX_OFFSET = 2**63 - 1
OPERATIONS = {
    "fileGrant.read": "read-grant",
    "fileGrant.write": "write-grant",
    "fileGrant.release": "release-grant",
    "fileGrant.releaseWrite": "release-write-grant",
    "fileGrant.cancelWrite": "cancel-write-grant",
}


def failure(code, message, **fields):
    return dict(success=False, errorCode=code, error=message, **fields)


class GrantWorker:
    """One serial descriptor queue, with at most one I/O and one close admitted."""
    def __init__(self):
        self.queue = SimpleQueue()
        self.thread = None

    def submit(self, operation, *args):
        future = Future()
        self.queue.put((future, operation, args))
        if self.thread is None:
            # A hung filesystem must not keep the interpreter alive after the
            # host's cleanup deadline. Process exit reclaims its descriptors.
            self.thread = threading.Thread(target=self.run, name="vatori-file-grant", daemon=True)
            self.thread.start()
        return future

    def run(self):
        while (job := self.queue.get()) is not None:
            future, operation, args = job
            try:
                future.set_result(operation(*args))
            except Exception as error:
                future.set_exception(error)

    def stop(self):
        self.queue.put(None)


@dataclass
class Grant:
    fd: int
    writing: bool
    size: int
    # One bounded data request and at most one queued close per descriptor.
    worker: GrantWorker = field(default_factory=GrantWorker)
    cancel: threading.Event = field(default_factory=threading.Event)
    busy: bool = False
    closing: bool = False

    def read(self, offset, limit):
        count = min(limit, max(0, self.size - offset))
        data = os.pread(self.fd, count, offset) if count else b""
        return dict(success=True, bodyEncoding="base64", bodyBase64=base64.b64encode(data).decode(),
                    bytesRead=len(data), offset=offset, nextOffset=offset + len(data),
                    endOfFile=offset + len(data) >= self.size or len(data) < count,
                    byteCount=self.size, maxReadBytes=BLOCK)

    def write(self, offset, data):
        written = 0
        try:
            while written < len(data) and not self.cancel.is_set():
                count = os.pwrite(self.fd, data[written:], offset + written)
                if count == 0:
                    raise OSError("Write made no progress")
                written += count
                self.size += count
        except OSError:
            return failure("write-failed", "Unable to write the selected file",
                           offset=offset, bytesWritten=written, nextOffset=self.size,
                           grantState="unavailable", grantUnavailable=True)
        prefix = dict(offset=offset, bytesWritten=written, nextOffset=self.size, maxWriteBytes=BLOCK)
        if written < len(data):
            return failure("write-canceled", "File write canceled", canceled=True,
                           grantState="unavailable", grantUnavailable=True, **prefix)
        return dict(success=True, **prefix)

    def close(self):
        # This task runs behind any admitted read/write on the same executor.
        os.close(self.fd)
        return self.size


class FileGrants:
    def __init__(self, cleanup=None):
        self.cleanup = cleanup or NativeCleanup()
        self.active = {}
        self.pending = set()
        self.closed_reason = None

    def close(self, reason="owner-window-closed"):
        if self.closed_reason:
            return
        self.closed_reason = reason
        for reply in list(self.pending):
            reply()
        for token, grant in list(self.active.items()):
            grant.cancel.set()
            if not grant.closing:
                self.retire(token, grant, "fileGrant.releaseWrite" if grant.writing else "fileGrant.release",
                            lambda **result: None)

    def acquire(self, path, writing):
        if self.closed_reason:
            return failure("grant-invalidated", "Owner closed", operationInvalidated=True,
                           cancelReason=self.closed_reason)
        if self.at_limit(writing):
            return failure("grant-limit-reached", "Too many open grants")
        if not path.name.strip():
            raise ValueError("A nonblank filename is required")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL if writing else os.O_RDONLY
        fd = os.open(path, flags | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("A regular file is required")
            token = str(uuid.uuid4())
            self.active[token] = Grant(fd, writing, info.st_size)
        except BaseException:
            os.close(fd)
            raise
        result = dict(success=True, grantId=token, filename=path.name, securityScoped=False,
                      grantPresent=True, canceled=False, pathExposed=False)
        if writing:
            result.update(operation="save-new-write-grant", maxWriteBytes=BLOCK,
                          createNewOnly=True, usedSavePanel=True)
        else:
            result.update(operation="open-read-grant", byteCount=info.st_size,
                          maxReadBytes=BLOCK, usedOpenPanel=True)
        return result

    def at_limit(self, writing):
        return sum(grant.writing == writing for grant in self.active.values()) >= LIMIT

    def execute(self, command, args, finish):
        writing = command in ("fileGrant.write", "fileGrant.releaseWrite", "fileGrant.cancelWrite")
        token = args.get("grantId")
        grant = self.active.get(token) if isinstance(token, str) else None

        def reply(**result):
            if reply not in self.pending:
                return
            self.pending.remove(reply)
            if self.closed_reason:
                result = failure("grant-invalidated", "Owner unavailable", operationInvalidated=True,
                                 cancelReason=self.closed_reason, grantUnavailable=True, grantState="unavailable")
            elif grant and grant.writing == writing:
                result.setdefault("grantUnavailable", grant.closing)
                result.setdefault("grantState", "unavailable" if grant.closing else "active")
            finish(operation=OPERATIONS[command], pathExposed=False, **result)

        self.pending.add(reply)
        if not grant or grant.writing != writing or grant.closing:
            reply(**failure("grant-unavailable", "Grant unavailable", grantUnavailable=True,
                            grantState="unavailable"))
            return
        if command in ("fileGrant.release", "fileGrant.releaseWrite", "fileGrant.cancelWrite"):
            if command == "fileGrant.cancelWrite":
                grant.cancel.set()
            self.retire(token, grant, command, reply)
            return
        offset = args.get("offset")
        if type(offset) is not int or not 0 <= offset <= MAX_OFFSET:
            reply(**failure("invalid-write-range" if writing else "invalid-read-range", "Invalid offset"))
            return
        if grant.busy:
            reply(**failure("grant-busy", "Grant already has an operation in progress"))
            return
        if writing:
            data = self.decode_body(args.get("bodyBase64"))
            if data is None:
                reply(**failure("invalid-write-data", "Invalid write data"))
                return
            if offset != grant.size or offset > MAX_OFFSET - len(data):
                reply(**failure("invalid-write-range", "Invalid write range"))
                return
            future = grant.worker.submit(grant.write, offset, data)
        else:
            limit = args.get("maxBytes")
            if type(limit) is not int or not 0 < limit <= BLOCK:
                reply(**failure("invalid-read-range", "Invalid read limit"))
                return
            future = grant.worker.submit(grant.read, offset, limit)
        grant.busy = True

        def completed(task):
            grant.busy = False
            try:
                result = task.result()
            except OSError:
                result = failure("grant-read-failed", "Unable to read the selected file",
                                 offset=offset, bytesRead=0)
            if result.get("errorCode") == "write-failed" and not grant.closing:
                self.retire(token, grant, "fileGrant.releaseWrite", lambda **result: None)
            reply(**result)
            return GLib.SOURCE_REMOVE

        future.add_done_callback(lambda task: GLib.idle_add(completed, task))

    @staticmethod
    def decode_body(encoded):
        if not isinstance(encoded, str) or not 0 < len(encoded) <= 4 * ((BLOCK + 2) // 3):
            return None
        try:
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            return None
        if len(data) > BLOCK or not data or base64.b64encode(data).decode() != encoded:
            return None
        return data

    def retire(self, token, grant, command, reply):
        grant.closing = True
        tracked = self.cleanup.begin()
        future = grant.worker.submit(grant.close)
        grant.worker.stop()

        def completed(task):
            del self.active[token]
            cancel = command == "fileGrant.cancelWrite"
            result = dict(grantUnavailable=True, grantState="unavailable", securityScopeStopped=False,
                          nextOffset=grant.size)
            if cancel:
                result["cancellationRequested"] = True
            try:
                task.result()
                result.update(success=True)
            except OSError:
                result.update(failure("grant-close-failed", "Could not close the selected file"))
            self.cleanup.complete(tracked, succeeded=result["success"])
            result["canceled" if cancel else "released"] = result["success"]
            reply(**result)
            return GLib.SOURCE_REMOVE

        future.add_done_callback(lambda task: GLib.idle_add(completed, task))
