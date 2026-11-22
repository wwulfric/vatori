"""GTK 4 host for Vaadin Desktop."""
import json
from dataclasses import dataclass
import mimetypes
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import uuid
from urllib.parse import quote, unquote, urlsplit

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("WebKit", "6.0")
from gi.repository import Gdk, Gio, GLib, Gtk, WebKit
from desktop_capabilities import DesktopCapabilities
from development_server import DevelopmentServer
from native_window import install_window_actions
from native_cleanup import NativeCleanup
from native_file_drop import DROP_PERMISSIONS
from host_trace import trace
from sidecar_lifecycle import Assets, Lifecycle, identifier


ROOT = Path(__file__).resolve().parent
SCOPE = {"sessionId": "flow-ipc-session", "uiId": "main", "windowId": "main"}
ORIGIN = "vatori-app://app/"
INITIAL_NAVIGATION_TIMEOUT_MS = 30_000


@dataclass
class WindowState:
    scope: dict
    window: Gtk.Window
    view: WebKit.WebView
    route: str
    capabilities: DesktopCapabilities
    reload_count: int = 0
    closing: bool = False


def contained(root, name):
    if not isinstance(name, str) or name.startswith("~") or any(p in ("", ".", "..") for p in name.split("/")):
        raise ValueError("Invalid bundle-relative path")
    path = (root / name).resolve()
    if path == root or not path.is_relative_to(root):
        raise ValueError("Resource outside bundle")
    return path


def resource(root, name):
    path = contained(root, name)
    if not path.is_file():
        raise ValueError(f"Missing regular file: {name}")
    return path


def envelope(kind, payload, correlation=None):
    identifier = f"{kind}-{time.monotonic_ns()}"
    return {**SCOPE, "version": 1, "type": kind, "id": identifier,
            "correlationId": correlation or identifier, "route": "",
            "payload": payload, "error": None, "timestamp": time.time_ns() // 1000000}


def scope_identity(message):
    values = tuple(message.get(key) for key in SCOPE)
    return values if all(isinstance(value, str) and value for value in values) else None


def owner_closed(command):
    return dict(success=False, command=command, canceled=True, cancelReason="owner-window-closed",
                operationInvalidated=True, error="Owner window closed before native capability completed")


class Host:
    def __init__(self):
        config = json.loads(resource(ROOT, "VatoriHost.json").read_text())
        desktop_id = config.get("desktopId")
        if desktop_id is not None:
            if not isinstance(desktop_id, str) or not Gio.Application.id_is_valid(desktop_id):
                raise ValueError("Invalid desktop application ID")
            GLib.set_prgname(desktop_id)
            Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(str(ROOT / "icons"))
            Gtk.Window.set_default_icon_name(desktop_id)
        self.transport = config["transport"]
        if type(config["version"]) is not int or config["version"] != 1 or self.transport not in ("flow-ipc", "compatibility-http"):
            raise ValueError("Unsupported launch manifest")
        timeout = config.get("sidecarStartup", {}).get("readyTimeoutSeconds", 30)
        if type(timeout) is not int or not 1 <= timeout <= 2147483:
            raise ValueError("Invalid sidecar ready timeout")
        application_resources = config.get("applicationResources")
        if application_resources is not None:
            application_resources = contained(ROOT, application_resources)
            if not application_resources.is_dir():
                raise ValueError("Missing application resources directory")
        self.compat_url = None
        self.development_server = None
        self.frontend_mode = "production-bundle"
        self.feature_flags = []
        if self.transport == "flow-ipc":
            if config.get("webAppDevelopmentServer") is not None:
                if config.get("webApp") is not None:
                    raise ValueError("Multiple webapp sources in launch manifest")
                self.development_server = DevelopmentServer(config["webAppDevelopmentServer"])
                self.frontend_mode = "development-server"
            else:
                self.webapp = contained(ROOT, config["webApp"])
                self.index = resource(self.webapp, "index.html")
        elif config.get("webApp") is not None or config.get("webAppDevelopmentServer") is not None:
            raise ValueError("Compatibility HTTP cannot stage a Flow IPC webapp")
        self.bridge = resource(ROOT, config["opaqueBridge"]).read_text()
        self.push = resource(ROOT, config["pushBridge"])
        self.permission_path = "$APP/" + config["capabilityManifest"]
        permissions = json.loads(resource(ROOT, config["capabilityManifest"]).read_text())
        mode = permissions["permissionMode"]
        if (type(permissions["schemaVersion"]) is not int or permissions["schemaVersion"] != 1
                or mode not in ("allow-all-dev", "manifest-enforced", "trace-only-dry-run")):
            raise ValueError("Unsupported capability manifest")
        commands = {}
        for entry in permissions["windows"]:
            label = entry["label"]
            names = entry["commands"]
            if (not identifier(label)
                    or label in commands or not isinstance(names, list)
                    or not all(identifier(name) for name in names)):
                raise ValueError("Invalid window permissions")
            commands[label] = sorted(set(names))
        self.permission_mode = mode
        self.commands = commands
        self.windows = {}
        self.retired_scopes = set()
        self.cleanup = NativeCleanup()
        self.loop = GLib.MainLoop()
        self.main_scope = None
        self.window = None
        self.view = None
        self.navigation_deadline = 0
        self.navigation_handlers = []
        self.stopping = False
        self.status = 0
        jar = resource(ROOT, config["sidecarJar"])
        stable = Assets(jar, getattr(self, "webapp", None), application_resources)
        trace("recv", "launch", host="gtk4-webkitgtk", transport=self.transport)
        trace("send", "ready", host="gtk4-webkitgtk", protocolVersion=1, transport=self.transport)
        self.lifecycle = Lifecycle(self, config, stable, self.candidate_assets, lambda: envelope("shutdown", {}))

    @staticmethod
    def candidate_assets(declaration):
        jar = resource(ROOT, declaration["sidecarJar"])
        webapp = contained(ROOT, declaration["webApp"])
        resource(webapp, "index.html")
        resources = declaration.get("applicationResources")
        if resources is not None:
            resources = contained(ROOT, resources)
            if not resources.is_dir():
                raise ValueError("Missing candidate application resources")
        return Assets(jar, webapp, resources)

    def fail(self, reason):
        if not self.stopping:
            print(reason, file=sys.stderr, flush=True)
            self.status = 1
            self.loop.quit()
        return False

    def send(self, message):
        channel = self.lifecycle.channel
        if message["type"] == "shutdown":
            channel.retire(message)
        elif self.lifecycle.phase == "ready":
            return channel.send(message)
        return False

    def receive(self, message):
        try:
            if type(message["version"]) is not int or message["version"] != 1:
                raise ValueError("Invalid envelope version")
            kind = message["type"]
            if kind == "ready":
                scope = dict(SCOPE)
                if self.transport == "compatibility-http":
                    scope["sessionId"] = "compatibility-session"
                scope["windowId"] = message.get("payload", {}).get("application", {}).get("mainWindow", {}).get("id")
                if (self.lifecycle.phase == "ready" or (self.main_scope is not None and self.main_scope != scope)
                        or any(message.get(k) != v for k, v in scope.items())):
                    raise ValueError("Invalid ready scope")
                if self.main_scope is not None:
                    self.validate_ready(message["payload"])
                    self.reload_windows()
                else:
                    self.main_scope = scope
                    self.open_window(message["payload"])
                self.lifecycle.ready()
                if self.main_scope["windowId"] not in self.windows:
                    self.send({**envelope("windowClosed", {"windowId": scope["windowId"]}), **scope})
            else:
                state = self.windows.get(message.get("windowId"))
                if not state or any(message.get(k) != v for k, v in state.scope.items()):
                    if (kind == "command" and self.transport == "flow-ipc"
                            and scope_identity(message) in self.retired_scopes):
                        command = message["payload"].get("command", "unknown")
                        reply = envelope("capabilityResult", owner_closed(command),
                                         message.get("correlationId") or message.get("id"))
                        self.send({**reply, **{key: message[key] for key in SCOPE}})
                    return False
                if kind == "command":
                    self.command(state, message)
                elif kind.startswith("opaqueHttp") or kind in ("opaquePush", "opaquePushConnected"):
                    api = "VaadinDesktopOpaqueHttp" if kind.startswith("opaqueHttp") else "VaadinDesktopPush"
                    # Navigation can retire a document before this queued callback
                    # runs. Its successor may still be loading the push bridge.
                    script = f"void window.{api}?.receive({json.dumps(message)})"
                    state.view.evaluate_javascript(script, -1, None, None, None, self.delivered)
        except Exception as error:
            self.lifecycle.on_failure(self.lifecycle.channel, str(error))
        return False

    def command(self, state, message):
        command = message["payload"]["command"]
        args = message["payload"].get("args", {})
        owner = state.scope["windowId"]
        generation = self.lifecycle.generation
        target = args.get("id") if command in ("window.open", "window.close") else owner
        listed = isinstance(target, str) and command in self.commands.get(target, [])
        allowed = self.permission_mode != "manifest-enforced" or listed
        reason = {"allow-all-dev": "development-default", "manifest-enforced": "manifest-allow",
                  "trace-only-dry-run": "dry-run-manifest-allow" if listed else "dry-run-would-deny"}[self.permission_mode]

        def finish(**result):
            if (scope_identity(state.scope) in self.retired_scopes
                    and self.lifecycle.generation == generation and self.lifecycle.phase == "ready"):
                reply = envelope("capabilityResult", owner_closed(command), message["correlationId"])
                self.send({**reply, **state.scope})
                return
            if (self.windows.get(owner) is state and self.lifecycle.generation == generation
                    and self.lifecycle.phase == "ready"):
                payload = {"command": command, "permissionMode": self.permission_mode,
                           "permissionScope": f"window:{target}",
                           "permissionManifestLoaded": True,
                           "permissionManifestPath": self.permission_path,
                           "permissionManifestCommands": ",".join(self.commands.get(target, [])) if isinstance(target, str) else "",
                           "permissionDecision": "allowed" if allowed else "denied",
                           "permissionReason": reason if allowed else "manifest-denied",
                           **result}
                reply = envelope("capabilityResult", payload, message["correlationId"])
                trace("send", "capabilityResult", command=command, windowId=owner, generation=generation,
                      success=payload.get("success"), permissionDecision=payload["permissionDecision"])
                self.send({**reply, **state.scope})

        if not allowed:
            if command == "runtime.replacement.request":
                finish(success=False, error="Explicit manifest permission required",
                       permissionReason="explicit-manifest-permission-required")
            else:
                finish(success=False, error="Command not allowed by desktop-capabilities.json")
        elif command in ("runtime.replacement.status", "runtime.replacement.request"):
            finish(**self.lifecycle.product(state, command, args))
        elif command in ("fileDrop.subscribe", "fileDrop.unsubscribe"):
            if self.transport != "flow-ipc":
                finish(success=False, permissionDecision="denied", permissionReason="unsupported-transport",
                       error="Native file drop requires Flow IPC")
                return
            missing = DROP_PERMISSIONS.difference(self.commands.get(owner, []))
            if command == "fileDrop.subscribe" and self.permission_mode == "manifest-enforced" and missing:
                finish(success=False, permissionDecision="denied", permissionReason="missing-drop-permissions",
                       missingPermissions=sorted(missing), error="Incomplete file drop permissions")
                return
            def live():
                return (self.lifecycle.phase == "ready" and self.lifecycle.generation == generation
                        and not self.stopping and not state.closing and self.windows.get(owner) is state)
            def publish(payload):
                return live() and self.send({**envelope("fileDrop", payload), **state.scope})
            finish(**state.capabilities.file_drop.command(command, args, live, publish))
        elif command == "window.setTitle":
            title = args.get("title")
            if isinstance(title, str):
                state.window.set_title(title)
                finish(success=True, title=title, mode="native-gtk")
            else:
                finish(success=False, error="Missing title")
        elif command in ("window.open", "window.close") and self.transport == "compatibility-http":
            finish(success=False, error="Multiple windows require Flow IPC")
        elif command in ("window.open", "window.close") and not isinstance(target, str):
            finish(success=False, error="Invalid window id")
        elif command == "window.open":
            if target == self.main_scope["windowId"] or target in self.windows:
                finish(success=False, error="Window id is already open")
                return
            scope = {"windowId": target, "uiId": target, "sessionId": f"flow-ipc-window:{uuid.uuid4()}"}
            try:
                self.create_window(args, scope)
            except ValueError as error:
                finish(success=False, error=str(error))
                return
            finish(success=True, windowId=target, route=args["route"])
        elif command == "window.close" and (target not in self.windows or self.windows[target].closing):
            finish(success=False, error="Target window is not open",
                   permissionDecision="denied", permissionReason="invalid-window-command")
        elif command == "window.close":
            self.windows[target].closing = True
            finish(success=True, windowId=target)
            destination = self.windows[target]
            def close_target():
                if (self.lifecycle.generation == generation and self.lifecycle.phase == "ready"
                        and self.windows.get(target) is destination):
                    destination.window.close()
                return False
            GLib.idle_add(close_target)
        else:
            state.capabilities.execute(command, args, finish)

    def delivered(self, view, result):
        try:
            view.evaluate_javascript_finish(result)
        except GLib.Error as error:
            if self.lifecycle.phase == "ready" and any(state.view == view for state in self.windows.values()):
                self.fail(str(error))

    def serve(self, request):
        try:
            uri = urlsplit(request.get_uri())
            if uri.netloc != "app":
                raise ValueError("Unknown resource origin")
            name = unquote(uri.path[1:]) or "index.html"
            if name == "__vatori/FlowIpcPushBridge.js":
                path = self.push
            elif self.development_server:
                self.development_server.serve(request, self.prepare_html)
                return
            else:
                path = contained(self.webapp, name)
                if not path.is_file():
                    headers = request.get_http_headers()
                    accepts_html = headers and "text/html" in (headers.get_one("Accept") or "")
                    main_resource = request.get_web_view().get_main_resource()
                    if accepts_html and main_resource and main_resource.get_uri() == request.get_uri():
                        path = self.index
            if not path.is_file():
                raise ValueError("Unknown web resource")
            data = path.read_bytes()
            if path != self.push and path == self.index:
                data = self.prepare_html(data)
            mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            stream = Gio.MemoryInputStream.new_from_bytes(GLib.Bytes.new(data))
            request.finish(stream, len(data), mime)
        except (ValueError, OSError) as error:
            request.finish_error(GLib.Error.new_literal(Gio.io_error_quark(), str(error),
                                                        Gio.IOErrorEnum.NOT_FOUND))

    def prepare_html(self, data):
        extra = '<base href="https://app.vatori.invalid/">'
        if self.feature_flags:
            flags = json.dumps(self.feature_flags).replace("<", "\\u003c")
            extra += ("<script>window.Vaadin=window.Vaadin||{};"
                      "(Vaadin.featureFlagsUpdaters||=[]).push(f=>"
                      + flags + ".forEach(id=>f(id)));</script>")
        return data.replace(b"</head>", extra.encode() + b"</head>", 1)

    def from_browser(self, manager, value, scope):
        state = self.windows.get(scope["windowId"])
        if (self.lifecycle.phase != "ready" or not state or state.scope != scope
                or state.view.get_user_content_manager() != manager):
            return
        try:
            message = json.loads(value.to_json(0))
            if (type(message["version"]) is int and message["version"] == 1
                    and message["type"].startswith(("opaqueHttp", "opaquePush"))):
                self.send({**message, **scope})
        except Exception as error:
            self.fail(str(error))

    def navigation(self, view, decision, kind):
        if kind in (WebKit.PolicyDecisionType.NAVIGATION_ACTION, WebKit.PolicyDecisionType.NEW_WINDOW_ACTION):
            uri = decision.get_navigation_action().get_request().get_uri()
            if self.compat_url:
                origin = urlsplit(self.compat_url)
                target = urlsplit(uri)
                if kind == WebKit.PolicyDecisionType.NAVIGATION_ACTION and (target.scheme, target.netloc) == (origin.scheme, origin.netloc):
                    return False
                decision.ignore()
                return True
            virtual_origin = "https://app.vatori.invalid/"
            if (kind == WebKit.PolicyDecisionType.NAVIGATION_ACTION
                    and decision.get_navigation_action().get_navigation_type() == WebKit.NavigationType.LINK_CLICKED
                    and uri.startswith(virtual_origin)):
                decision.ignore()
                view.load_uri(ORIGIN + uri[len(virtual_origin):])
                return True
            if kind == WebKit.PolicyDecisionType.NEW_WINDOW_ACTION or not uri.startswith(ORIGIN):
                decision.ignore()
                return True
        return False

    def validate_ready(self, payload):
        app = payload["application"]
        self.feature_flags = [flag for flag in payload.get("enabledFeatureFlags", []) if isinstance(flag, str)]
        window = app["mainWindow"]
        if (payload["transport"] != self.transport or not isinstance(app["name"], str)
                or not app["name"].strip() or not isinstance(app["metadata"], dict)
                or any(not isinstance(v, str) for v in app["metadata"].values())
                or window["id"] != self.main_scope["windowId"]):
            raise ValueError("Invalid sidecar ready descriptor")
        if self.transport == "compatibility-http":
            url = urlsplit(payload["applicationUrl"])
            if url.scheme != "http" or url.hostname != "127.0.0.1" or not url.port or url.username or url.password:
                raise ValueError("Invalid compatibility loopback URL")
            self.compat_url = url.geturl()
        self.validate_window(window)

    def open_window(self, payload):
        self.validate_ready(payload)
        state = self.create_window(payload["application"]["mainWindow"], self.main_scope)
        self.window, self.view = state.window, state.view

    @staticmethod
    def validate_window(window):
        route = window.get("route")
        if (not isinstance(window.get("id"), str) or not re.fullmatch(r"[a-zA-Z0-9._:-]{1,128}", window["id"])
                or not isinstance(window.get("title"), str)
                or not window["title"].strip() or any(type(window.get(k)) is not int or
                    not 0 < window[k] <= 2147483647 for k in ("width", "height"))
                or not isinstance(route, str) or (route and any(
                    p in ("", ".", "..") for p in route.split("/"))) or "\\" in route or ":" in route):
            raise ValueError("Invalid sidecar ready descriptor")

    def new_view(self, scope, reload_count=0):
        if self.compat_url:
            view = WebKit.WebView(network_session=WebKit.NetworkSession.new_ephemeral())
        else:
            view = self.flow_webview(scope, reload_count)
            view.connect("load-changed", self.drop_document_changed, scope, self.lifecycle.generation)
        def terminated(view, why):
            if self.lifecycle.phase == "ready" and any(s.view == view for s in self.windows.values()):
                self.fail(str(why))
        view.connect("decide-policy", self.navigation)
        view.connect("web-process-terminated", terminated)
        return view

    def drop_document_changed(self, view, event, scope, generation):
        if event != WebKit.LoadEvent.COMMITTED or self.lifecycle.generation != generation:
            return
        state = self.windows.get(scope["windowId"])
        if state and state.scope == scope and state.view == view:
            subscription = state.capabilities.file_drop.retire_document()
            if subscription is not None:
                self.send({**envelope("fileDropRetired", {"subscriptionId": subscription}), **scope})

    def disconnect_views(self, reason):
        self.clear_initial_navigation()
        for state in self.windows.values():
            state.capabilities.close(reason=reason)
            state.view.evaluate_javascript(
                "window.VaadinDesktopOpaqueHttp?.sidecarDisconnected?.();"
                "window.VaadinDesktopPush?.sidecarDisconnected?.();", -1, None, None, None, None)

    def reload_windows(self):
        assets = self.lifecycle.launch_assets
        if assets.webapp is not None:
            self.webapp = assets.webapp
            self.index = resource(self.webapp, "index.html")
        for state in self.windows.values():
            state.reload_count += 1
            state.closing = False
            state.view = self.new_view(state.scope, state.reload_count)
            state.window.set_child(state.view)
            state.capabilities = DesktopCapabilities(state.window, self.cleanup)
            self.load_window(state)
            if state.window == self.window:
                self.view = state.view

    def create_window(self, window, scope):
        self.validate_window(window)
        if scope_identity(scope) in self.retired_scopes:
            raise ValueError("Retired window scope")
        route = window["route"]
        view = self.new_view(scope)
        widget = Gtk.Window(title=window["title"])
        widget.set_default_size(window["width"], window["height"])
        widget.set_child(view)
        install_window_actions(widget, self.close)
        state = WindowState(scope, widget, view, route, DesktopCapabilities(widget, self.cleanup))
        self.windows[scope["windowId"]] = state
        trace("send", "window.create", generation=self.lifecycle.generation, **scope)
        widget.connect("close-request", self.window_closed, scope["windowId"])
        self.load_window(state)
        widget.present()
        trace("recv", "window.ready", generation=self.lifecycle.generation, **scope)
        return state

    def clear_initial_navigation(self):
        if self.navigation_deadline:
            GLib.source_remove(self.navigation_deadline)
            self.navigation_deadline = 0
        for view, handler in self.navigation_handlers:
            view.disconnect(handler)
        self.navigation_handlers.clear()

    def load_window(self, state):
        view = state.view
        if self.transport == "flow-ipc" and state.scope == self.main_scope:
            self.clear_initial_navigation()
            committed = False
            generation = self.lifecycle.generation

            def changed(_, event):
                nonlocal committed
                if event == WebKit.LoadEvent.STARTED:
                    committed = False
                elif event == WebKit.LoadEvent.COMMITTED:
                    committed = True
                elif event == WebKit.LoadEvent.FINISHED and committed:
                    trace("recv", "webview.loaded", generation=generation, **state.scope)
                    self.clear_initial_navigation()

            def failed(*_):
                # WebKit emits FINISHED after a failed or cancelled load too.
                nonlocal committed
                committed = False
                return True  # Keep WebKit's substitute error page from satisfying the deadline.

            def expired():
                self.navigation_deadline = 0
                self.clear_initial_navigation()
                trace("send", "error", code="flowIpcInitialNavigationTimeout", generation=generation,
                      timeoutSeconds=INITIAL_NAVIGATION_TIMEOUT_MS // 1000, **state.scope)
                return self.fail(f"flowIpcInitialNavigationTimeout windowId={state.scope['windowId']} "
                                 f"generation={generation} timeoutMs={INITIAL_NAVIGATION_TIMEOUT_MS}")

            self.navigation_handlers = [(view, view.connect("load-changed", changed)),
                                        (view, view.connect("load-failed", failed))]
            self.navigation_deadline = GLib.timeout_add(INITIAL_NAVIGATION_TIMEOUT_MS, expired)
        view.load_uri(self.compat_url or ORIGIN + quote(state.route))

    def flow_webview(self, scope, reload_count=0):
        manager = WebKit.UserContentManager()
        manager.connect("script-message-received::flowIpc", self.from_browser, scope)
        manager.register_script_message_handler("flowIpc", None)
        script = (f"window.VaadinDesktopHostContext=Object.freeze({json.dumps(scope)});\n"
                  f"window.VaadinDesktopHostRecoveryGeneration={reload_count};\n"
                  f"window.__vatoriFlowWebAppMode={json.dumps(self.frontend_mode)};\n{self.bridge}")
        manager.add_script(WebKit.UserScript.new(script, WebKit.UserContentInjectedFrames.TOP_FRAME,
                           WebKit.UserScriptInjectionTime.START, [ORIGIN + "*"], None))
        context = WebKit.WebContext()
        context.register_uri_scheme("vatori-app", self.serve)
        security = context.get_security_manager()
        security.register_uri_scheme_as_secure("vatori-app")
        security.register_uri_scheme_as_cors_enabled("vatori-app")
        return WebKit.WebView(web_context=context, user_content_manager=manager,
                                   network_session=WebKit.NetworkSession.new_ephemeral())

    def window_closed(self, widget, label):
        state = self.windows.get(label)
        if state and state.window == widget:
            if state.scope == self.main_scope:
                self.clear_initial_navigation()
            del self.windows[label]
            if self.window == widget:
                self.window = self.view = None
            self.retired_scopes.add(scope_identity(state.scope))
            self.lifecycle.forget(state)
            state.capabilities.close(reason="host-shutdown" if self.stopping else "owner-window-closed")
            # GTK keeps a separate reference to its focused widget.
            widget.set_focus(None)
            widget.set_child(None)
            self.send({**envelope("windowClosed", {"windowId": label}), **state.scope})
            trace("send", "windowClosed", generation=self.lifecycle.generation, **state.scope)
        if not self.windows:
            self.loop.quit()
        return False

    def close(self, *_):
        self.loop.quit()
        return False

    def run(self):
        self.lifecycle.watch_control()
        for sig in (signal.SIGTERM, signal.SIGINT):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, self.close)
        try:
            self.loop.run()
        finally:
            orderly_shutdown = self.lifecycle.phase == "ready"
            self.stopping = True
            for state in list(self.windows.values()):
                state.window.close()
            trace("recv", "host.nativeResourceDrainStarted", pendingCount=len(self.cleanup.pending), timeoutSeconds=2)
            drained = self.cleanup.drain()
            trace("recv", "host.nativeResourceDrainCompleted", drained=drained,
                  pendingCount=len(self.cleanup.pending), failureCount=self.cleanup.failures)
            if not drained:
                print(f"Native cleanup incomplete (pending={len(self.cleanup.pending)}, "
                      f"failures={self.cleanup.failures})", file=sys.stderr, flush=True)
                self.status = 1
            self.send(envelope("shutdown", {}))
            try:
                self.lifecycle.stop()
                trace("recv", "host.sidecarShutdownCompleted", succeeded=True)
            except (OSError, subprocess.TimeoutExpired) as error:
                trace("recv", "host.sidecarShutdownFailed", succeeded=False)
                print(f"Sidecar shutdown could not confirm process exit: {error}", file=sys.stderr)
                self.status = 1
        status = self.status or int(orderly_shutdown and self.process.returncode != 0)
        if status and self.process.returncode is not None:
            trace("recv", "host.failureShutdownCompleted", exitStatus=status)
        return status


if __name__ == "__main__":
    Gtk.init()
    sys.exit(Host().run())
