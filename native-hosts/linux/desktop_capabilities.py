"""Native operations owned by a single Linux window and sidecar generation."""
import os
from pathlib import Path
import stat

from gi.repository import Gdk, Gio, GLib, Gtk

from file_grants import BLOCK, FileGrants
from native_cleanup import NativeCleanup
from native_file_drop import NativeFileDrop


class DesktopCapabilities:
    def __init__(self, window, cleanup=None):
        self.window = window
        self.cleanup = cleanup or NativeCleanup()
        self.grants = FileGrants(self.cleanup)
        self.file_drop = NativeFileDrop(window, self.grants)
        self.cancel = Gio.Cancellable()
        self.picker = None
        self.close_reason = None

    def close(self, reason="owner-window-closed"):
        self.close_reason = reason
        self.file_drop.close()
        self.cancel.cancel()
        self.grants.close(reason)

    def execute(self, command, args, finish):
        if command == "clipboard.writeText":
            text = args.get("text")
            if not isinstance(text, str):
                finish(success=False, written=False, error="Missing text")
                return
            provider = Gdk.ContentProvider.new_for_value(text)
            written = self.window.get_clipboard().set_content(provider)
            finish(success=written, written=written, textLength=len(text), mode="native-gdk",
                   **({} if written else {"error": "Clipboard rejected text"}))
        elif command == "clipboard.readText":
            tracked = self.cleanup.begin()
            def read(clipboard, result):
                try:
                    text = clipboard.read_text_finish(result)
                    if self.cancel.is_cancelled():
                        finish(success=False, operationInvalidated=True, error="Clipboard operation retired")
                        return
                    payload = {"text": text} if text is not None else {}
                    finish(success=True, textPresent=text is not None, textLength=len(text or ""),
                           mode="native-gdk", **payload)
                except GLib.Error as error:
                    if self.cancel.is_cancelled():
                        finish(success=False, operationInvalidated=True, error="Clipboard operation retired")
                    elif error.matches(Gio.io_error_quark(), Gio.IOErrorEnum.NOT_SUPPORTED):
                        finish(success=True, textPresent=False, textLength=0, mode="native-gdk")
                    else:
                        finish(success=False, error="Clipboard read failed", mode="native-gdk")
                finally:
                    self.cleanup.complete(tracked)
            self.window.get_clipboard().read_text_async(self.cancel, read)
        elif command == "notification.show":
            self.notify(args, finish)
        elif command in ("fileGrant.release", "fileGrant.read", "fileGrant.releaseWrite",
                         "fileGrant.cancelWrite", "fileGrant.write"):
            self.grants.execute(command, args, finish)
        elif command in ("fileDialog.openFile", "fileDialog.openReadGrant", "fileDialog.saveNewWriteGrant",
                         "fileTransfer.download", "fileTransfer.selectUploadFile"):
            self.choose(command, args, finish)
        else:
            finish(success=False, error="Unsupported desktop command",
                   permissionDecision="denied", permissionReason="unsupported-command")

    def notify(self, args, finish):
        mode = "native-freedesktop-notifications"
        title = args.get("title")
        body = args.get("body")
        if not isinstance(title, str) or not title.strip():
            finish(success=False, mode=mode, scheduled=False, errorCode="notification-title-invalid",
                   error="Notification title must not be blank")
            return
        if not isinstance(body, str):
            finish(success=False, mode=mode, scheduled=False, error="Missing notification body")
            return
        service = "org.freedesktop.Notifications"
        path = "/org/freedesktop/Notifications"
        lifetime = self.cancel
        tracked = self.cleanup.begin()

        def failed():
            self.cleanup.complete(tracked)
            if lifetime.is_cancelled():
                finish(success=False, mode=mode, scheduled=False, operationInvalidated=True,
                       error="Notification operation retired")
            else:
                finish(success=False, mode=mode, scheduled=False, errorCode="notification-scheduling-failed",
                       error="Notification service did not accept the request")

        def submitted(bus, result, owner):
            try:
                identifier, = bus.call_finish(result).unpack()
            except GLib.Error:
                failed()
                return
            if not identifier:
                failed()
            elif lifetime.is_cancelled():
                # A retired window may already have submitted Notify. Retire only
                # this receipt on the same service instance that issued it.
                def closed(connection, response):
                    try:
                        connection.call_finish(response)
                        succeeded = True
                    except GLib.Error:
                        succeeded = False
                    self.cleanup.complete(tracked, succeeded=succeeded)
                    finish(success=False, mode=mode, scheduled=False, operationInvalidated=True,
                           error="Notification operation retired")
                bus.call(owner, path, service, "CloseNotification", GLib.Variant("(u)", (identifier,)),
                         None, Gio.DBusCallFlags.NONE, 5000, None, closed)
            else:
                self.cleanup.complete(tracked)
                finish(success=True, mode=mode, scheduled=True, notificationId=str(identifier))

        def connected(_, result):
            try:
                proxy = Gio.DBusProxy.new_for_bus_finish(result)
                owner = proxy.get_name_owner()
                if not owner or lifetime.is_cancelled():
                    failed()
                    return
                proxy.get_connection().call(
                    owner, path, service, "Notify",
                    GLib.Variant("(susssasa{sv}i)", ("Vatori", 0, "", title,
                                 GLib.markup_escape_text(body), [], {}, -1)),
                    GLib.VariantType("(u)"), Gio.DBusCallFlags.NONE, 5000, None, submitted, owner)
            except GLib.Error:
                failed()

        Gio.DBusProxy.new_for_bus(Gio.BusType.SESSION,
            Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES | Gio.DBusProxyFlags.DO_NOT_CONNECT_SIGNALS,
            None, service, path, service, lifetime, connected)

    def choose(self, command, args, finish):
        read_grant = command == "fileDialog.openReadGrant"
        write_grant = command == "fileDialog.saveNewWriteGrant"
        save = write_grant or command == "fileTransfer.download"
        metadata = {"mode": "native-gtk-save-panel" if save else "native-gtk-open-panel"}
        if read_grant:
            metadata.update(operation="open-read-grant", grantPresent=False, maxReadBytes=BLOCK, pathExposed=False)
        elif write_grant:
            metadata.update(operation="save-new-write-grant", grantPresent=False, maxWriteBytes=BLOCK,
                            pathExposed=False, createNewOnly=True)
        elif command == "fileTransfer.download":
            metadata.update(operation="download", bodyRedacted=True)
        elif command == "fileTransfer.selectUploadFile":
            metadata.update(operation="upload", bodyRedacted=True)

        def reply(**result):
            finish(**(metadata | result))

        if self.close_reason:
            reply(success=False, canceled=True, operationInvalidated=True, cancelReason=self.close_reason)
            return
        if self.picker:
            reply(success=False, canceled=not write_grant, errorCode="panel-in-progress",
                  error="File picker already in progress")
            return
        if (read_grant or write_grant) and self.grants.at_limit(write_grant):
            reply(success=False, canceled=False, errorCode="grant-limit-reached", error="Too many open grants")
            return
        title = args.get("title") or ("Save File" if save else "Open File")
        if not isinstance(title, str):
            reply(success=False, error="Invalid file dialog title")
            return
        metadata["title"] = title
        dialog = Gtk.FileDialog(title=title)
        if save:
            name = args.get("suggestedName") or ("untitled" if write_grant else "download.txt")
            if not isinstance(name, str) or not name.strip() or name in (".", "..") or "/" in name or "\0" in name:
                reply(success=False, error="Invalid suggested filename")
                return
            dialog.set_initial_name(name)
            if command == "fileTransfer.download":
                metadata["suggestedName"] = name
        self.picker = dialog
        tracked = self.cleanup.begin()
        multiple = command == "fileDialog.openFile" and args.get("allowsMultipleSelection") is True

        def selected(picker, result):
            self.picker = None
            metadata["usedSavePanel" if save else "usedOpenPanel"] = True
            try:
                if self.close_reason:
                    reply(success=False, canceled=True, operationInvalidated=True, cancelReason=self.close_reason)
                    return
                if multiple:
                    paths = [file.get_path() for file in picker.open_multiple_finish(result)]
                    if any(path is None for path in paths):
                        raise ValueError("Local files are required")
                    details = {"path": paths[0]} if len(paths) == 1 else {}
                    reply(success=True, paths=paths, canceled=False, securityScoped=False,
                           allowsMultipleSelection=True, **details)
                    return
                file = picker.save_finish(result) if save else picker.open_finish(result)
                path = file.get_path()
                if path is None:
                    raise ValueError("A local file is required")
                reply(**self.selected(command, args, Path(path)))
            except GLib.Error as error:
                if error.matches(Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED):
                    reply(success=True, canceled=True, cancelReason="user-canceled")
                else:
                    reply(success=False, error="File operation failed")
            except FileExistsError:
                reply(success=False, canceled=False, errorCode="target-exists", error="Destination already exists")
            except (OSError, ValueError) as error:
                code = {"fileDialog.saveNewWriteGrant": "grant-create-failed",
                        "fileDialog.openReadGrant": "grant-open-failed"}.get(command, "file-operation-failed")
                reply(success=False, canceled=False, errorCode=code,
                      error=error.strerror if isinstance(error, OSError) else str(error))
            finally:
                self.cleanup.complete(tracked)
        if multiple:
            dialog.open_multiple(self.window, self.cancel, selected)
        elif save:
            dialog.save(self.window, self.cancel, selected)
        else:
            dialog.open(self.window, self.cancel, selected)

    def selected(self, command, args, path):
        if self.cancel.is_cancelled():
            return dict(success=False, operationInvalidated=True, cancelReason=self.close_reason)
        if command in ("fileDialog.openReadGrant", "fileDialog.saveNewWriteGrant"):
            return self.grants.acquire(path, command == "fileDialog.saveNewWriteGrant")
        result = dict(success=True, path=str(path), paths=[str(path)], canceled=False,
                      securityScoped=False, filename=path.name)
        if command == "fileTransfer.download":
            body = args.get("body")
            if not isinstance(body, str) or len(body) > BLOCK or args.get("bodyEncoding", "utf-8") != "utf-8":
                raise ValueError("Invalid inline transfer body")
            data = body.encode()
            if len(data) > BLOCK or type(args.get("byteCount")) is not int or len(data) != args["byteCount"]:
                raise ValueError("Invalid inline transfer length")
            Gio.File.new_for_path(str(path)).replace_contents(
                data, None, False, Gio.FileCreateFlags.REPLACE_DESTINATION, self.cancel)
            result.update(byteCount=len(data), declaredByteCount=len(data), usedSavePanel=True,
                          bodyEncoding="utf-8", mimeType=args.get("mimeType"), bodyRedacted=True, operation="download")
        elif command == "fileTransfer.selectUploadFile":
            limit = args.get("readBytesLimit", BLOCK)
            if type(limit) is not int or not 0 <= limit <= BLOCK:
                raise ValueError("Invalid sample limit")
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("A regular file is required")
                result.update(sampledBytes=len(os.read(fd, limit)), byteCount=info.st_size,
                              operation="upload", usedOpenPanel=True, readBytesLimit=limit, bodyRedacted=True)
            finally:
                os.close(fd)
        return result
