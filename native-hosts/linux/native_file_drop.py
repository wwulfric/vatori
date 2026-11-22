"""A GTK file-list drop target bound to one subscribed window and generation."""
from pathlib import Path

from gi.repository import Gdk, Gio, Gtk

from file_grants import LIMIT
from sidecar_lifecycle import identifier


DROP_PERMISSIONS = {"fileDrop.subscribe", "fileDrop.unsubscribe", "fileGrant.read", "fileGrant.release"}


class NativeFileDrop:
    def __init__(self, window, grants):
        self.window = window
        self.grants = grants
        self.target = None
        self.subscription = None
        self.live = self.publish = None

    def close(self):
        if self.target is not None:
            self.window.remove_controller(self.target)
        self.target = self.subscription = None
        self.live = self.publish = None

    def retire_document(self):
        if self.subscription is None or not self.live():
            return None
        subscription = self.subscription
        self.close()
        return subscription

    def command(self, command, args, live, publish):
        subscription = args.get("subscriptionId") if isinstance(args, dict) else None
        if not identifier(subscription) or set(args) != {"subscriptionId"}:
            return dict(success=False, error="Invalid file drop subscription id")
        if command == "fileDrop.unsubscribe":
            # A detached UI can release its registration after a new document
            # subscribed. Its own registration is already gone.
            if self.subscription == subscription:
                self.close()
            return dict(success=True, subscriptionId=subscription, subscribed=False)
        if not live():
            return dict(success=False, operationInvalidated=True, error="File drop owner is unavailable")
        if self.subscription is not None:
            if self.subscription != subscription:
                return dict(success=False, error="Window already has a file drop subscription")
            return dict(success=True, subscriptionId=subscription, subscribed=True)
        target = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        target.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        formats = target.get_formats().union_deserialize_mime_types()

        def accepts(controller, drop):
            return (self.target is controller and live() and drop is not None and drop.get_drag() is None
                    and bool(drop.get_actions() & Gdk.DragAction.COPY)
                    and formats.match(drop.get_formats()))

        def dropped(controller, value, x, y):
            if not accepts(controller, controller.get_current_drop()) or not isinstance(value, Gdk.FileList):
                return False
            return self.deliver(subscription, value.get_files())

        target.connect("accept", accepts)
        target.connect("drop", dropped)
        self.target, self.subscription = target, subscription
        self.live, self.publish = live, publish
        self.window.add_controller(target)
        return dict(success=True, subscriptionId=subscription, subscribed=True)

    def deliver(self, subscription, files):
        if (subscription is None or self.subscription != subscription or not self.live()
                or not 0 < len(files) <= LIMIT):
            return False
        grants = []
        accepted = False
        try:
            for file in files:
                if not isinstance(file, Gio.File) or not file.is_native() or not file.get_path():
                    return False
                result = self.grants.acquire(Path(file.get_path()), False)
                if not result["success"]:
                    return False
                grants.append({k: result[k] for k in ("grantId", "filename", "byteCount", "maxReadBytes")})
            accepted = self.publish({"subscriptionId": subscription, "files": grants})
            return accepted
        except (OSError, ValueError):
            return False
        finally:
            if not accepted:
                for item in grants:
                    self.grants.execute("fileGrant.release", {"grantId": item["grantId"]}, lambda **_: None)
