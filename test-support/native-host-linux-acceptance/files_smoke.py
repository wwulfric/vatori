"""Drive GTK's real file picker and check window-owned file descriptors and results."""
import base64
import errno
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
temporary = tempfile.TemporaryDirectory()
directory = Path(temporary.name)
os.chdir(directory)
for name in ("CONFIG", "DATA", "CACHE", "STATE"):
    os.environ["XDG_" + name + "_HOME"] = str(directory / name.lower())
os.environ.update(GDK_DEBUG="no-portals", GSETTINGS_BACKEND="memory", GIO_USE_VFS="local")
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gio, GLib, Gtk
from desktop_capabilities import DesktopCapabilities
from file_grants import BLOCK, LIMIT


def wait(check, label, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        GLib.MainContext.default().iteration(False)
        value = check()
        if value:
            return value
        time.sleep(.002)
    raise AssertionError(f"Timed out waiting for {label}")


def pending(owner, command, **args):
    results = []
    owner.execute(command, args, lambda **value: results.append(value))
    return results


def result(results):
    return wait(lambda: results and results[0], "command result")


def expect(value, **fields):
    for key, expected in fields.items():
        assert key in value and value[key] == expected, (key, expected, value)
    return value


def picker(owner, command, **args):
    results = pending(owner, command, title=command, **args)
    return results, visible_picker(command)


def visible_picker(title):
    def visible():
        return next((window for window in Gtk.Window.get_toplevels()
                     if isinstance(window, Gtk.FileChooser) and window.get_visible()
                     and window.get_title() == title), None)
    return wait(visible, f"visible {title} chooser")


def pick(owner, command, path, **args):
    results, chooser = picker(owner, command, **args)
    select_path(chooser, path)
    return expect(result(results), success=True, canceled=False)


def select_path(chooser, path):
    if chooser.get_action() == Gtk.FileChooserAction.SAVE:
        # GTK completes initial-folder discovery after presenting its dialog.
        # Wait for that initial load before navigating to our private directory.
        initial = wait(lambda: chooser.get_current_folder(), "initial save folder")
        if initial.get_path() != str(path.parent):
            chooser.set_current_folder(Gio.File.new_for_path(str(path.parent)))
            wait(lambda: chooser.get_current_folder() and chooser.get_current_folder().get_path() == str(path.parent),
                 "save folder")
        if chooser.get_current_name() != path.name:
            chooser.set_current_name(path.name)
    else:
        chooser.set_file(Gio.File.new_for_path(str(path)))
    wait(lambda: chooser.get_file() and chooser.get_file().get_path() == str(path), "chosen file")
    chooser.response(Gtk.ResponseType.ACCEPT)


def closed(fd):
    try:
        os.fstat(fd)
    except OSError as error:
        assert error.errno == errno.EBADF
        return True
    return False


def grants(owner, other, directory):
    source = directory / "source.bin"
    source.write_bytes(bytes(range(256)) * 300)
    grant = pick(owner, "fileDialog.openReadGrant", source)
    expect(grant, byteCount=76800, filename=source.name, maxReadBytes=BLOCK, pathExposed=False)
    assert "path" not in grant and "paths" not in grant
    token = grant["grantId"]
    fd = owner.grants.active[token].fd
    def call(command, **args):
        return result(pending(owner, command, grantId=token, **args))
    expect(call("fileGrant.read", offset=10, maxBytes=10), bytesRead=10, endOfFile=False,
           bodyBase64=base64.b64encode(source.read_bytes()[10:20]).decode())
    expect(call("fileGrant.read", offset=76798, maxBytes=BLOCK), bytesRead=2, nextOffset=76800, endOfFile=True)
    expect(call("fileGrant.read", offset=76801, maxBytes=1), bytesRead=0, endOfFile=True)
    for offset, limit in [(False, 2), (-1, 1), (0, 0), (0, BLOCK + 1)]:
        expect(call("fileGrant.read", offset=offset, maxBytes=limit), errorCode="invalid-read-range")
    expect(call("fileGrant.releaseWrite"), errorCode="grant-unavailable")
    expect(result(pending(other, "fileGrant.release", grantId=token)), errorCode="grant-unavailable")
    expect(call("fileGrant.release"), released=True, grantUnavailable=True)
    assert closed(fd)
    expect(call("fileGrant.release"), errorCode="grant-unavailable")

    destination = directory / "granted.bin"
    grant = pick(owner, "fileDialog.saveNewWriteGrant", destination, suggestedName=destination.name)
    expect(grant, createNewOnly=True, pathExposed=False, maxWriteBytes=BLOCK)
    assert "path" not in grant and "paths" not in grant
    token = grant["grantId"]
    actual_destination = Path(os.readlink(f"/proc/self/fd/{owner.grants.active[token].fd}"))
    assert actual_destination == destination, actual_destination
    for invalid in ["", "a*==", "YR==", base64.b64encode(bytes(BLOCK+1)).decode()]:
        expect(call("fileGrant.write", offset=0, bodyBase64=invalid), errorCode="invalid-write-data")
    expect(call("fileGrant.write", offset=1, bodyBase64="YQ=="), errorCode="invalid-write-range")
    expect(call("fileGrant.write", offset=0, bodyBase64="YQ=="), bytesWritten=1, nextOffset=1)
    expect(call("fileGrant.releaseWrite"), released=True, nextOffset=1)
    assert destination.read_bytes() == b"a"
    try:
        owner.grants.acquire(destination, True)
    except FileExistsError:
        pass
    else:
        raise AssertionError("create-new grant accepted an existing file")
    assert destination.read_bytes() == b"a"

    expected = "download ✓"
    output = directory / "download.txt"
    data = expected.encode()
    reply = pick(owner, "fileTransfer.download", output, suggestedName=output.name, body=expected,
                 bodyEncoding="utf-8", byteCount=len(data), mimeType="text/plain")
    expect(reply, operation="download", usedSavePanel=True, byteCount=len(data), bodyRedacted=True)
    assert output.read_bytes() == data
    expect(pick(owner, "fileTransfer.selectUploadFile", output, readBytesLimit=3), sampledBytes=3,
           usedOpenPanel=True, bodyRedacted=True, byteCount=len(data))
    expect(pick(owner, "fileDialog.openFile", source, allowsMultipleSelection=True), paths=[str(source)])

    opened, chooser = picker(owner, "fileDialog.openReadGrant")
    expect(result(pending(owner, "fileDialog.openFile")), success=False)
    chooser.response(Gtk.ResponseType.CANCEL)
    expect(result(opened), success=True, canceled=True, cancelReason="user-canceled")
    for _ in range(LIMIT):
        expect(owner.grants.acquire(source, False), success=True)
    expect(owner.grants.acquire(source, False), errorCode="grant-limit-reached")
    expect(result(pending(owner, "fileDialog.openReadGrant")), errorCode="grant-limit-reached",
           pathExposed=False, grantPresent=False)
    assert owner.picker is None
    fds = [grant.fd for grant in owner.grants.active.values()]
    opened, chooser = picker(owner, "fileDialog.openFile")
    owner.close(reason="sidecar-replacement")
    expect(result(opened), operationInvalidated=True, cancelReason="sidecar-replacement")
    wait(lambda: not owner.grants.active, "generation grant reclamation")
    assert all(closed(fd) for fd in fds)


def cancel_during_write(owner, path):
    token = owner.grants.acquire(path, True)["grantId"]
    fd = owner.grants.active[token].fd
    wrote = threading.Event()
    resume = threading.Event()
    real_write = os.pwrite
    def first_byte(descriptor, data, offset):
        written = real_write(descriptor, data[:1], offset)
        wrote.set()
        if not resume.wait(6):
            raise OSError("test timed out waiting for cancellation")
        return written
    with patch.object(os, "pwrite", first_byte):
        writing = pending(owner, "fileGrant.write", grantId=token, offset=0, bodyBase64="YWJj")
        try:
            wait(wrote.is_set, "partial on-disk write")
            expect(result(pending(owner, "fileGrant.write", grantId=token, offset=0, bodyBase64="Yg==")),
                   errorCode="grant-busy")
            cancel = pending(owner, "fileGrant.cancelWrite", grantId=token)
            expect(result(pending(owner, "fileGrant.releaseWrite", grantId=token)), errorCode="grant-unavailable")
            assert not cancel
        finally:
            resume.set()
        expect(result(writing), canceled=True, bytesWritten=1, nextOffset=1)
        expect(result(cancel), cancellationRequested=True, nextOffset=1, grantUnavailable=True)
    assert path.read_bytes() == b"a" and closed(fd)


def invalidate_read(window, path, reason):
    owner = DesktopCapabilities(window)
    token = owner.grants.acquire(path, False)["grantId"]
    descriptor = owner.grants.active[token].fd
    entered, resume = threading.Event(), threading.Event()
    real_read = os.pread
    def blocked_read(fd, count, offset):
        entered.set()
        if not resume.wait(6):
            raise OSError("test timed out waiting for owner retirement")
        return real_read(fd, count, offset)
    with patch.object(os, "pread", blocked_read):
        reading = pending(owner, "fileGrant.read", grantId=token, offset=0, maxBytes=1)
        try:
            wait(entered.is_set, "in-flight read")
            expect(result(pending(owner, "fileGrant.read", grantId=token, offset=0, maxBytes=1)),
                   errorCode="grant-busy")
            releasing = pending(owner, "fileGrant.release", grantId=token)
            owner.close(reason)
            expect(result(reading), operationInvalidated=True, cancelReason=reason, grantState="unavailable")
            expect(result(releasing), operationInvalidated=True, cancelReason=reason)
            assert not closed(descriptor)
        finally:
            resume.set()
        wait(lambda: not owner.grants.active, "in-flight descriptor reclamation")
    assert closed(descriptor) and len(reading) == len(releasing) == 1
    replacement = DesktopCapabilities(window)
    expect(result(pending(replacement, "fileGrant.release", grantId=token)), errorCode="grant-unavailable")
    replacement.close()


def io_errors(owner, directory):
    token = owner.grants.acquire(directory / "source.bin", False)["grantId"]
    with patch.object(os, "pread", side_effect=OSError(errno.EIO, "I/O error")):
        expect(result(pending(owner, "fileGrant.read", grantId=token, offset=0, maxBytes=1)),
               errorCode="grant-read-failed", grantState="active", bytesRead=0)
    expect(result(pending(owner, "fileGrant.release", grantId=token)), released=True)
    path = directory / "partial.bin"
    token = owner.grants.acquire(path, True)["grantId"]
    fd = owner.grants.active[token].fd
    write = os.pwrite
    def full(descriptor, data, offset):
        if offset:
            raise OSError(errno.ENOSPC, "No space left")
        return write(descriptor, data[:1], offset)
    with patch.object(os, "pwrite", full):
        expect(result(pending(owner, "fileGrant.write", grantId=token, offset=0, bodyBase64="YWJj")),
               errorCode="write-failed", bytesWritten=1, nextOffset=1, grantUnavailable=True)
        wait(lambda: token not in owner.grants.active, "failed write cleanup")
    assert closed(fd) and path.read_bytes() == b"a"


def initialize():
    GLib.set_prgname("vatori-file-acceptance")
    GLib.set_application_name("Vatori file acceptance")
    Gtk.init()


def run():
    initialize()
    window = Gtk.Window(title="File grants acceptance")
    window.present()
    owner, other = DesktopCapabilities(window), DesktopCapabilities(window)
    try:
        grants(owner, other, directory)
        cancel_during_write(other, directory / "canceled.bin")
        for reason in ("owner-window-closed", "sidecar-exit", "sidecar-replacement", "host-shutdown"):
            invalidate_read(window, directory / "source.bin", reason)
        io_errors(other, directory)
    finally:
        owner.close()
        other.close()
        window.destroy()
    print("Linux GTK file chooser, transfers and window-owned file grant regressions passed")


if __name__ == "__main__":
    with temporary:
        run()
