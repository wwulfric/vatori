"""Exercise window-scoped drop admission, permission preflight and atomic read grants."""
from types import SimpleNamespace
from files_smoke import DesktopCapabilities, Gio, Gtk, directory, initialize, pending, result, temporary, wait
from file_grants import LIMIT
from host import Host, ORIGIN, WebKit
from native_file_drop import DROP_PERMISSIONS


def run():
    initialize()
    window = Gtk.Window()
    caps = DesktopCapabilities(window)
    owner = SimpleNamespace(scope={"windowId": "main", "uiId": "main", "sessionId": "owner"},
                            capabilities=caps, closing=False)
    host = Host.__new__(Host)
    host.lifecycle = SimpleNamespace(phase="ready", generation=1)
    host.stopping = False
    host.permission_mode = "manifest-enforced"
    host.permission_path = "$APP/desktop-capabilities.json"
    host.retired_scopes = set()
    host.windows = {"main": owner}
    replies = []
    def emit(message):
        replies.append(message)
        return True
    host.send = emit
    def request(command, subscription):
        host.command(owner, {"payload": {"command": command, "args": {"subscriptionId": subscription}},
                             "correlationId": "command"})
        return replies.pop()["payload"]

    drop = caps.file_drop
    subscribe, unsubscribe = "fileDrop.subscribe", "fileDrop.unsubscribe"
    host.commands = {"main": sorted(DROP_PERMISSIONS)}
    host.transport = "compatibility-http"
    for command in (subscribe, unsubscribe):
        response = request(command, "compat")
        assert response["permissionReason"] == "unsupported-transport" and drop.target is None
    host.transport = "flow-ipc"
    # Load a real host-owned WebKit view and a local document without starting
    # another Vaadin build. The same view will commit the later reload.
    host.compat_url = host.development_server = None
    host.webapp = directory
    host.push, host.index = directory / "bridge.js", directory / "index.html"
    host.bridge, host.frontend_mode = "", "production-bundle"
    host.feature_flags = []
    host.index.write_text("""<!doctype html><html><head><title>Loading</title></head><body>
        <script src="vatori-app://app/missing-script"
                onerror="if(location.pathname.endsWith('1.2')) location.replace('vatori-app://app/releases/2.0');
                         else document.title='File Drop'" onload="document.title='Unexpected asset'"></script>
        </body></html>""")
    loaded = []
    owner.view = host.new_view(owner.scope)
    owner.view.connect("load-changed", lambda view, event: loaded.append(event))
    window.set_child(owner.view)
    window.present()
    owner.view.load_uri(ORIGIN + "releases/1.2")
    wait(lambda: WebKit.LoadEvent.FINISHED in loaded, "initial WebKit document")
    wait(lambda: owner.view.get_title() == "File Drop", "dotted route and missing extensionless script")
    assert not replies
    for permission in DROP_PERMISSIONS:
        host.commands = {"main": sorted(DROP_PERMISSIONS - {permission})}
        response = request(subscribe, "first")
        assert response["permissionDecision"] == "denied" and drop.target is None
        if permission != subscribe:
            assert response["missingPermissions"] == [permission]
    host.commands = {"main": sorted(DROP_PERMISSIONS)}
    assert not request(subscribe, "../bad")["success"]
    assert request(subscribe, "first")["subscribed"]
    target = drop.target
    assert request(subscribe, "first")["success"] and drop.target is target
    assert not request(subscribe, "second")["success"]
    assert request(unsubscribe, "second")["success"] and drop.target is target

    path = directory / "file.bin"
    path.write_bytes(b"data")
    file = Gio.File.new_for_path(str(path))
    for batch in ([], [file] * (LIMIT + 1), [file, Gio.File.new_for_uri("https://example.invalid/a")],
                  [file, Gio.File.new_for_path(str(directory))], [file, Gio.File.new_for_path(str(path) + ".gone")]):
        assert not drop.deliver("first", batch)
        wait(lambda: not caps.grants.active, "reclaim rejected file list")
    assert not drop.deliver("wrong", [file])
    host.lifecycle.generation += 1
    assert not drop.deliver("first", [file]) and not caps.grants.active
    host.lifecycle.generation -= 1
    assert not replies
    host.send = lambda _: False
    assert not drop.deliver("first", [file])
    host.send = emit
    wait(lambda: not caps.grants.active, "reclaim undelivered grant")

    for _ in range(LIMIT - 1):
        assert caps.grants.acquire(path, False)["success"]
    assert not drop.deliver("first", [file, file]) and not replies
    wait(lambda: len(caps.grants.active) == LIMIT - 1, "capacity rollback")
    for token in list(caps.grants.active):
        result(pending(caps, "fileGrant.release", grantId=token))

    assert drop.deliver("first", [file, file]) and len(replies) == 1
    envelope = replies.pop()
    assert envelope["type"] == "fileDrop" and all(envelope[k] == v for k, v in owner.scope.items())
    assert set(envelope["payload"]) == {"subscriptionId", "files"} and envelope["payload"]["subscriptionId"] == "first"
    a, b = envelope["payload"]["files"]
    for grant in (a, b):
        assert set(grant) == {"grantId", "filename", "byteCount", "maxReadBytes"}
        assert grant["filename"] == "file.bin" and grant["byteCount"] == 4
    assert a["grantId"] != b["grantId"]
    owner.view.evaluate_javascript("location.hash='same-document'", -1, None, None, None, None)
    wait(lambda: owner.view.get_uri().endswith("#same-document"), "same-document navigation")
    assert not replies and drop.target is target
    loaded.clear()
    owner.view.reload()
    wait(lambda: WebKit.LoadEvent.FINISHED in loaded, "WebKit reload")
    assert len(replies) == 1 and target.get_widget() is None
    retired = replies.pop()
    assert retired["type"] == "fileDropRetired" and retired["payload"] == {"subscriptionId": "first"}
    assert all(retired[k] == v for k, v in owner.scope.items())
    assert not drop.deliver("first", [file])
    assert result(pending(caps, "fileGrant.read", grantId=a["grantId"], offset=1, maxBytes=2))["bodyBase64"] == "YXQ="
    assert request(subscribe, "second")["success"]
    fresh_target = drop.target
    assert request(unsubscribe, "first")["success"] and drop.target is fresh_target
    host.drop_document_changed(owner.view, WebKit.LoadEvent.COMMITTED, owner.scope, host.lifecycle.generation - 1)
    assert drop.target is fresh_target and not replies
    caps.close("sidecar-replacement")
    assert drop.target is None and not drop.deliver("second", [file])
    assert caps.cleanup.drain() and not caps.grants.active
    fresh = DesktopCapabilities(window)
    assert not result(pending(fresh, "fileGrant.release", grantId=b["grantId"]))["success"]
    window.destroy()
    print("Linux file drop permission, atomic batch, grant ownership and subscription lifecycle passed")


with temporary:
    run()
