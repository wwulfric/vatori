"""Main-loop ownership of generation changes and runtime replacement records."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sys
import threading
import uuid

from gi.repository import GLib
from sidecar_channel import SidecarChannel
from host_trace import trace


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", value) is not None


@dataclass(frozen=True)
class Assets:
    jar: Path
    webapp: Path | None
    resources: Path | None


class Lifecycle:
    def __init__(self, host, config, stable, resolve, shutdown):
        self.host = host
        self.stable = stable
        self.resolve = resolve
        self.shutdown_frame = shutdown
        self.development = bool(config.get("webAppDevelopmentServer"))
        self.catalog = {}
        for key, declaration in config.get("runtimeCandidates", {}).items():
            if self.development or host.transport != "flow-ipc" or not identifier(key):
                raise ValueError("Invalid runtime candidate")
            self.catalog[key] = declaration, resolve(declaration)
        policy = config.get("recovery", {})
        self.limit = policy.get("restartLimit", 3)
        self.timeout = policy.get("readyTimeoutSeconds", 15)
        self.stable_seconds = policy.get("stableRunSeconds", 30)
        if (type(self.limit) is not int or self.limit < 0 or
                any(type(n) not in (int, float) or not 1 <= n <= 2147483
                    for n in (self.timeout, self.stable_seconds))):
            raise ValueError("Invalid sidecar recovery policy")
        self.phase = "initial"
        self.generation = self.attempts = self.timer = 0
        self.records = {}
        self.transaction = None
        self.queued_control = None
        self.channel = None
        self.start(stable, config.get("sidecarStartup", {}).get("readyTimeoutSeconds", 30))

    def start(self, assets, timeout):
        env = dict(os.environ, VAADIN_DESKTOP_TRANSPORT=self.host.transport)
        if self.host.transport == "flow-ipc":
            env["VAADIN_DESKTOP_FLOW_FRONTEND_MODE"] = "development-server" if self.development else "production-bundle"
        else:
            env.pop("VAADIN_DESKTOP_FLOW_FRONTEND_MODE", None)
        if assets.resources is None:
            env.pop("VATORI_APPLICATION_RESOURCES", None)
        else:
            env["VATORI_APPLICATION_RESOURCES"] = str(assets.resources)
        java = Path(env["JAVA_HOME"], "bin/java") if env.get("JAVA_HOME") else "java"
        self.generation += 1
        self.launch_assets = assets
        try:
            self.channel = SidecarChannel(java, env, assets.jar, self.on_message, self.on_failure)
        except OSError:
            trace("send", "sidecar.startFailed", generation=self.generation, phase=self.phase)
            if self.phase == "initial":
                raise
            self.after_failure(self.phase, "sidecar-launch-failed")
            return
        self.host.process = self.channel.process
        self.exit_reported = False
        self.expected_exit = True
        trace("recv", "sidecar.started", generation=self.generation,
              processIdentifier=self.channel.process.pid, transport=self.host.transport, phase=self.phase)
        self.timer = GLib.timeout_add(int(timeout * 1000), self.expired, self.channel)

    def expired(self, channel):
        self.timer = 0
        code = "sidecarInitialReadyTimeout" if self.phase == "initial" else "sidecarReadyTimeout"
        trace("send", "error", code=code, generation=self.generation, phase=self.phase)
        self.on_failure(channel, "Sidecar ready timed out")
        return False

    def clear_timer(self):
        if self.timer:
            GLib.source_remove(self.timer)
            self.timer = 0

    def on_message(self, channel, message):
        if channel is not self.channel or channel.retired or self.host.stopping or self.phase == "failed":
            return
        if self.phase != "ready" and isinstance(message, dict) and message.get("type") != "ready":
            self.on_failure(channel, "Expected sidecar ready")
        else:
            self.host.receive(message)

    def ready(self):
        phase = self.phase
        if phase not in ("initial", "candidate", "rollback", "recovering"):
            raise ValueError("Unexpected sidecar ready")
        self.clear_timer()
        self.phase = "ready"
        event = {"initial": "sidecar.ready", "recovering": "sidecar.recoveryReady",
                 "candidate": "sidecar.replacementReady", "rollback": "sidecar.rollbackReady"}[phase]
        trace("recv", event, generation=self.generation, processIdentifier=self.channel.process.pid)
        if phase in ("candidate", "rollback"):
            self.settle("replaced" if phase == "candidate" else "rolled-back")
        if self.attempts:
            def stable():
                self.timer = 0
                self.attempts = 0
                return False
            self.timer = GLib.timeout_add(int(self.stable_seconds * 1000), stable)
        if self.queued_control:
            request, self.queued_control = self.queued_control, None
            GLib.idle_add(self.control, request)

    def retire(self, reason, then):
        self.clear_timer()
        self.phase = "retiring"
        channel = self.channel
        channel.retire(self.shutdown_frame())
        self.host.disconnect_views(reason)
        def check():
            if self.host.stopping or channel is not self.channel or self.phase != "retiring":
                return False
            try:
                if not channel.poll_retirement():
                    return True
            except OSError as error:
                self.timer = 0
                self.settle("retirement-failed")
                return self.fatal(f"Sidecar retirement failed: {error}")
            self.timer = 0
            self.report_exit(channel)
            then()
            return False
        self.timer = GLib.timeout_add(25, check)

    def report_exit(self, channel):
        status = channel.process.poll()
        if status is not None and not self.exit_reported:
            self.exit_reported = True
            trace("recv", "sidecar.exit", generation=self.generation, processIdentifier=channel.process.pid,
                  status=status, expected=self.expected_exit)

    def fatal(self, reason):
        self.clear_timer()
        self.phase = "failed"
        self.host.fail(reason)
        return False

    def on_failure(self, channel, reason):
        if self.host.stopping or channel is not self.channel or channel.retired or self.phase == "failed":
            return False
        previous = self.phase
        self.expected_exit = False
        trace("send", "sidecar.failure", generation=self.generation, phase=previous)
        if previous == "initial" or self.host.transport != "flow-ipc":
            return self.fatal(reason)
        if previous == "ready" and reason != "Sidecar output closed":
            return self.fatal(reason)
        if previous == "ready" and self.transaction:
            # The generation exited between admission and the scheduled retirement.
            self.settle("interrupted")
        self.retire("sidecar-replacement" if self.transaction else "sidecar-exit",
                    lambda: self.after_failure(previous, reason))
        return False

    def after_failure(self, previous, reason):
        if previous == "candidate":
            if self.transaction["kind"] == "dev":
                self.phase = "awaitingRollback"
                self.control_result(self.transaction["id"], "failed", "candidate-failed")
            else:
                self.phase = "rollback"
                self.start(self.stable, self.timeout)
        elif previous == "rollback":
            self.settle("rollback-failed")
            self.fatal("Sidecar rollback failed: " + reason)
        elif self.attempts >= self.limit or not self.host.windows:
            self.fatal("Sidecar recovery exhausted: " + reason)
        else:
            delay = (500, 1000, 2000)[min(2, self.attempts)]
            self.attempts += 1
            self.phase = "recovering"
            trace("recv", "sidecar.recoveryScheduled", generation=self.generation, attempt=self.attempts, delayMs=delay)
            self.timer = GLib.timeout_add(delay, self.restart)

    def restart(self):
        self.timer = 0
        if not self.host.stopping and self.host.windows:
            self.start(self.stable, self.timeout)
        return False

    def settle(self, outcome):
        txn, self.transaction = self.transaction, None
        if txn is None:
            return
        if txn["kind"] == "product":
            trace("recv", "sidecar.productReplacementResult", generation=self.generation, status=outcome)
            txn["record"]["status"] = outcome
            if outcome == "replaced":
                self.stable = txn["assets"]
        else:
            status, cause = {"replaced": ("ready", "candidate-ready"),
                             "rolled-back": ("rolledBack", "stable-sidecar-ready"),
                             "rollback-failed": ("rollbackFailed", "rollback-failed"),
                             "retirement-failed": ("failed", "retirement-failed"),
                             "interrupted": ("failed", "host-shutdown")}[outcome]
            self.control_result(txn["id"], status, cause)

    def begin(self, txn):
        if self.host.stopping or self.phase != "ready" or txn is not self.transaction:
            return False
        if txn["kind"] == "product" and txn["owner"] not in self.host.windows.values():
            self.settle("interrupted")
            return False
        def candidate():
            self.phase = "candidate"
            self.start(txn["assets"], self.timeout)
        self.retire("sidecar-replacement", candidate)
        return False

    def product(self, state, command, args):
        base = dict(mode="host-runtime-replacement")
        def rejected(code):
            return dict(base, success=False, error=code, errorCode=code)
        if self.host.transport != "flow-ipc":
            return dict(base, success=False, operationInvalidated=True,
                        error="A live Flow IPC native window owner is required")
        owner = state.scope["sessionId"], id(state.window)
        if command == "runtime.replacement.status":
            if args:
                return rejected("invalid-request")
            latest = next((record for (key, _), record in reversed(self.records.items()) if key == owner), {})
            return dict(base, **({"status": "none"} | latest), success=True)
        if self.host.permission_mode != "manifest-enforced":
            return dict(base, success=False, error="Explicit manifest permission required",
                        permissionDecision="denied", permissionReason="explicit-manifest-permission-required")
        if self.development or self.phase != "ready" or self.host.stopping:
            return dict(base, success=False, error="Runtime is unavailable for product replacement")
        if set(args) != {"requestId", "candidateId"} or not all(identifier(arg) for arg in args.values()):
            return rejected("invalid-request")
        request, candidate = args["requestId"], args["candidateId"]
        try:
            declaration, assets = self.catalog[candidate]
            if self.resolve(declaration) != assets:
                return rejected("invalid-candidate")
        except (KeyError, ValueError, OSError):
            return rejected("invalid-candidate")
        previous = self.records.get((owner, request))
        if previous:
            if previous["candidateId"] != candidate or previous["requestingGeneration"] != self.generation:
                return rejected("request-conflict")
            return dict(base, **previous, success=True, duplicate=True)
        if self.transaction:
            return rejected("busy")
        if len(self.records) >= 256:
            return rejected("capacity")
        record = dict(requestId=request, candidateId=candidate, operationId=str(uuid.uuid4()),
                      requestingGeneration=self.generation, status="pending")
        self.records[owner, request] = record
        self.transaction = dict(kind="product", record=record, assets=assets, owner=state)
        GLib.idle_add(self.begin, self.transaction)
        return dict(base, **record, success=True, duplicate=False)

    def forget(self, state):
        owner = state.scope["sessionId"], id(state.window)
        self.records = {key: value for key, value in self.records.items() if key[0] != owner}

    @staticmethod
    def control_result(identifier, status, cause):
        print(f"VATORI_HOST_CONTROL_RESULT 1 {identifier} {status} {cause}", flush=True)

    def watch_control(self):
        def read():
            with os.fdopen(os.dup(sys.stdin.fileno()), "rb") as stream:
                prefix = b"VATORI_HOST_CONTROL "
                for line in stream:
                    if line.startswith(prefix):
                        try:
                            request = json.loads(line[len(prefix):])
                        except ValueError:
                            continue
                        GLib.idle_add(self.control, request)
        if self.development:
            threading.Thread(target=read, daemon=True).start()

    def control(self, request):
        if not self.development or not isinstance(request, dict) or self.host.stopping:
            return False
        identifier, reason = request.get("requestId"), request.get("reason")
        if (type(request.get("version")) is not int or request["version"] != 1 or
                not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", identifier) or
                not isinstance(reason, str) or not 0 < len(reason) <= 128 or not reason.isprintable()):
            return False
        if request.get("type") == "replaceSidecar":
            if self.transaction:
                self.control_result(identifier, "failed", "replacement-busy")
            elif self.phase in ("recovering", "retiring"):
                if self.queued_control is None:
                    self.queued_control = request
                else:
                    self.control_result(identifier, "failed", "replacement-queued")
            elif self.phase != "ready":
                self.control_result(identifier, "failed", "runtime-not-ready")
            else:
                self.transaction = dict(kind="dev", id=identifier, assets=self.stable)
                self.begin(self.transaction)
        elif request.get("type") == "rollbackSidecar":
            if self.phase != "awaitingRollback" or self.transaction["id"] != identifier:
                self.control_result(identifier, "rollbackFailed", "rollback-not-expected")
            else:
                self.phase = "rollback"
                self.start(self.stable, self.timeout)
        return False

    def stop(self):
        self.clear_timer()
        self.settle("interrupted")
        if self.queued_control:
            self.control_result(self.queued_control["requestId"], "failed", "host-shutdown")
            self.queued_control = None
        self.phase = "stopped"
        if self.channel is not None:
            self.channel.retire(self.shutdown_frame())
            self.channel.reap()
            self.report_exit(self.channel)
