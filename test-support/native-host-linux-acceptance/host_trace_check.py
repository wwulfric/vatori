"""Check stdout from the real recovery and navigation hosts, plus the privacy boundary."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from host_trace import trace


def records(lines):
    result = []
    for line in lines:
        if line.startswith("HOST_PROTOCOL "):
            row = json.loads(line.removeprefix("HOST_PROTOCOL "))
            assert set(row) == {"type", "direction", "at", "payload"}
            assert type(row["at"]) is int and row["at"] > 0
            assert row["direction"] in ("send", "recv") and isinstance(row["payload"], dict)
            result.append((row["type"], row["payload"]))
    return result


def ordered(rows, *names):
    remaining = iter(name for name, _ in rows)
    for expected in names:
        assert expected in remaining, (expected, rows)


def payloads(rows, event):
    return [payload for name, payload in rows if name == event]


recovery, navigation = (records(Path(path).read_text().splitlines()) for path in sys.argv[2:])
starts = payloads(recovery, "sidecar.started")
exits = payloads(recovery, "sidecar.exit")
assert [p["generation"] for p in starts] == [1, 2, 3, 4, 5]
assert [(p["generation"], p["processIdentifier"]) for p in exits] == [
    (p["generation"], p["processIdentifier"]) for p in starts]
assert not exits[0]["expected"] and exits[0]["status"] != 0
assert exits[-1]["expected"] and exits[-1]["status"] == 0
assert any(p["command"] == "fileGrant.read" and p["success"]
           for p in payloads(recovery, "capabilityResult"))
ordered(recovery, "launch", "ready", "sidecar.started", "window.create", "window.ready",
        "capabilityResult", "sidecar.exit", "sidecar.recoveryScheduled", "sidecar.recoveryReady",
        "sidecar.replacementReady", "sidecar.rollbackReady", "windowClosed",
        "host.nativeResourceDrainStarted", "host.nativeResourceDrainCompleted", "sidecar.exit",
        "host.sidecarShutdownCompleted")
assert [p["status"] for p in payloads(recovery, "sidecar.productReplacementResult")] == ["replaced", "rolled-back"]

ordered(navigation, "launch", "webview.loaded", "windowClosed", "host.sidecarShutdownCompleted",
        "launch", "window.ready", "error", "windowClosed", "host.nativeResourceDrainCompleted",
        "sidecar.exit", "host.sidecarShutdownCompleted", "host.failureShutdownCompleted")
error, = payloads(navigation, "error")
assert error["code"] == "flowIpcInitialNavigationTimeout" and error["generation"] == 1
assert error["windowId"] == "main" and error["timeoutSeconds"] == 5
assert payloads(navigation, "host.failureShutdownCompleted") == [{"exitStatus": 1}]
for result in payloads(navigation, "host.nativeResourceDrainCompleted"):
    assert result == {"drained": True, "pendingCount": 0, "failureCount": 0}

for mode in ("compact", "full"):
    os.environ["VAADIN_DESKTOP_FLOW_IPC_TRACE_DETAIL"] = mode
    output = io.StringIO()
    with redirect_stdout(output):
        trace("send", "error", generation=1, grantId="secret", path="/private/secret",
              code="line\ninjection", bodyBase64="c2VjcmV0", uiId="x" * 129,
              envelope={"payload": {"csrfToken": "secret"}}, windowId=["secret"], command="secret")
    assert records(output.getvalue().splitlines()) == [("error", {"generation": 1, "command": "unknown"})]
print("PASS Linux HOST_PROTOCOL lifecycle order, generation/PID pairing, navigation failure and privacy boundary")
