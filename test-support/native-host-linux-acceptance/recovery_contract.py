"""Exercise recovery policy and pipe failure paths using disposable child processes."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
from gi.repository import GLib
from sidecar_channel import SidecarChannel
from sidecar_lifecycle import Assets, Lifecycle


def until(condition, seconds=7):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() >= deadline:
            raise AssertionError(f"Timed out waiting for {condition}")
        GLib.MainContext.default().iteration(False)
        time.sleep(.002)


RUN = """import sys
print('VFIPC {"type":"ready"}', flush=True)
for line in sys.stdin:
    if '"shutdown"' in line:
        break
"""
SHUTDOWN = {"type": "shutdown"}


class Runtime:
    transport = "flow-ipc"
    stopping = False

    def __init__(self, jar, development=False):
        self.failures = []
        self.windows = {"main": object()}
        self.disconnects = []
        self.pids = []
        self.lifecycle = Lifecycle(self, {
            "webAppDevelopmentServer": {"origin": "local"} if development else None,
            "recovery": {"restartLimit": 1, "readyTimeoutSeconds": 1, "stableRunSeconds": 1},
            "sidecarStartup": {"readyTimeoutSeconds": 1}
        }, Assets(jar, None, jar.parent), None, lambda: SHUTDOWN)

    def receive(self, message):
        assert message["type"] == "ready"
        self.pids.append(self.process.pid)
        self.lifecycle.ready()

    def fail(self, reason):
        self.failures.append(reason)
        return False

    def disconnect_views(self, reason):
        self.disconnects.append(reason)

    def stop(self):
        self.stopping = True
        self.lifecycle.stop()
        assert self.process.poll() is not None


def budgets(jar):
    jar.write_text(RUN)
    host = Runtime(jar)
    try:
        until(lambda: len(host.pids) == 1)
        host.process.kill()
        host.process.wait(timeout=2)
        # Write before the queued stdout EOF callback is dispatched.
        assert not host.lifecycle.channel.send({"type": "opaqueHttpStreamOpen"})
        until(lambda: len(host.pids) == 2)
        assert not host.failures
        assert len(set(host.pids)) == 2 and host.lifecycle.attempts == 1
        until(lambda: host.lifecycle.attempts == 0)
        host.process.kill()
        until(lambda: len(host.pids) == 3)
        host.process.kill()
        until(lambda: host.failures)
        assert host.failures[-1].startswith("Sidecar recovery exhausted")
        assert host.disconnects == ["sidecar-exit"] * 3
    finally:
        host.stop()


def control(jar):
    jar.write_text(RUN)
    host = Runtime(jar, development=True)
    stream_read, stream_write = os.pipe()
    original = os.dup(0)
    os.dup2(stream_read, 0)
    os.close(stream_read)
    output = io.StringIO()
    def send(kind, identifier):
        command = dict(version=1, type=kind, requestId=identifier, reason="source-changed")
        os.write(stream_write, b"VATORI_HOST_CONTROL " + json.dumps(command).encode() + b"\n")

    try:
        with contextlib.redirect_stdout(output):
            until(lambda: host.lifecycle.phase == "ready")
            host.lifecycle.watch_control()
            host.process.kill()
            until(lambda: host.lifecycle.phase == "recovering")
            send("replaceSidecar", "queued")
            send("replaceSidecar", "extra")
            until(lambda: "queued ready candidate-ready" in output.getvalue())
            assert "extra failed replacement-queued" in output.getvalue()
            jar.write_text("import time; time.sleep(5)")
            send("replaceSidecar", "build")
            until(lambda: "build failed" in output.getvalue())
            assert host.lifecycle.phase == "awaitingRollback" and host.process.poll() is not None
            send("rollbackSidecar", "wrong")
            until(lambda: "wrong rollbackFailed rollback-not-expected" in output.getvalue())
            jar.write_text(RUN)
            send("rollbackSidecar", "build")
            until(lambda: "build rolledBack stable-sidecar-ready" in output.getvalue())
            jar.write_text("raise SystemExit(7)")
            send("replaceSidecar", "broken")
            until(lambda: "broken failed" in output.getvalue())
            send("rollbackSidecar", "broken")
            until(lambda: host.failures)
            assert "broken rollbackFailed" in output.getvalue() and host.process.poll() is not None
    finally:
        os.close(stream_write)
        os.dup2(original, 0)
        os.close(original)
        host.stop()


def writer(java, jar):
    jar.write_text("""import sys, json
for line in sys.stdin.buffer:
    value = json.loads(line[6:])
    if value.get("type") == "shutdown":
        break
    print("VFIPC " + json.dumps({"sequence": value["sequence"], "size": len(value["data"])}), flush=True)
""")
    replies, failures = [], []
    def new_channel():
        return SidecarChannel(java, os.environ.copy(), jar, lambda _, value: replies.append(value),
                              lambda _, error: failures.append(error))
    channel = new_channel()
    try:
        for number in range(12):
            channel.send({"data": "a" * 250000, "sequence": number})
        until(lambda: len(replies) == 12)
        assert replies == [dict(sequence=n, size=250000) for n in range(12)] and not failures
    finally:
        channel.retire(SHUTDOWN)
        assert channel.reap() == 0
    # An unresponsive child neither drains stdin nor exits on TERM.
    jar.write_text("""import time, signal
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print('VFIPC {"waiting":true}', flush=True)
time.sleep(30)
""")
    channel = new_channel()
    try:
        until(lambda: replies[-1] == {"waiting": True})
        failures.clear()
        channel.frame_limit = 2
        channel.idle_seconds = .2
        channel.send({"data": "b" * 500000})
        channel.send({"data": "second"})
        channel.send({"data": "rejected"})
        assert failures == ["Sidecar input queue full"] and len(channel.frames) == 2
        until(lambda: "Sidecar input stalled" in failures)
        assert channel.offset > 0
    finally:
        channel.retire(SHUTDOWN)
        assert channel.reap() < 0 and channel.process.poll() is not None


def fatal_channels(jar):
    for body, expected in [
            ("import time; print('VFIPC ]', flush=True); time.sleep(30)", "Invalid sidecar output"),
            ("import os,time; os.close(0); print('VFIPC {\"type\":\"ready\"}', flush=True); time.sleep(30)",
             "Sidecar input failed")]:
        jar.write_text(body)
        host = Runtime(jar)
        try:
            if expected == "Sidecar input failed":
                until(lambda: host.pids)
                host.lifecycle.channel.send({"type": "opaqueHttpStreamOpen"})
            until(lambda: host.failures)
            assert host.lifecycle.phase == "failed" and host.lifecycle.generation == 1
            assert len(host.failures) == 1 and host.failures[0].startswith(expected)
        finally:
            host.stop()

    jar.write_text(RUN)
    host = Runtime(jar, development=True)
    try:
        until(lambda: host.pids)
        channel = host.lifecycle.channel
        original = channel.poll_retirement
        def unconfirmed():
            raise TimeoutError("exit not confirmed")
        channel.poll_retirement = unconfirmed
        with contextlib.redirect_stdout(io.StringIO()) as output:
            host.lifecycle.control(dict(version=1, type="replaceSidecar", reason="change", requestId="unconfirmed"))
            until(lambda: host.failures)
            assert "unconfirmed failed retirement-failed" in output.getvalue()
        assert host.lifecycle.generation == 1 and host.lifecycle.channel is channel
        assert host.failures == ["Sidecar retirement failed: exit not confirmed"]
        channel.poll_retirement = original
        # Shutdown takes over the already-retired channel, preserving the deadline.
        previous_deadline = channel.retirement_deadline
        channel.retire(SHUTDOWN)
        assert previous_deadline == channel.retirement_deadline
    finally:
        host.stop()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        java = root / "bin/java"
        java.parent.mkdir()
        java.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$2"\n')
        java.chmod(0o700)
        os.environ["JAVA_HOME"] = directory
        jar = root / "application.jar"
        budgets(jar)
        control(jar)
        writer(java, jar)
        fatal_channels(jar)
    print("PASS bounded recovery/reset, queued replacements, rollback, pipe FIFO/stall, fatal channels and retirement faults")
