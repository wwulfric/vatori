"""Compact host diagnostics on stdout. VFIPC frames stay on the sidecar pipes."""
import json
import re
import time


# Only lifecycle metadata belongs here. Never serialize command arguments,
# protocol envelopes, free-form errors or browser data, even in detail mode.
_FIELDS = frozenset("""
    host transport protocolVersion phase generation processIdentifier expected
    status succeeded exitStatus code attempt delayMs timeoutSeconds pendingCount
    drained failureCount windowId uiId sessionId permissionDecision success command
""".split())
_COMMANDS = frozenset("""
    window.setTitle window.open window.close clipboard.readText clipboard.writeText
    fileDialog.openFile fileDialog.openReadGrant fileDialog.saveNewWriteGrant
    fileDrop.subscribe fileDrop.unsubscribe fileGrant.read fileGrant.release
    fileGrant.write fileGrant.cancelWrite fileGrant.releaseWrite fileTransfer.download
    fileTransfer.selectUploadFile notification.show runtime.replacement.request
    runtime.replacement.status
""".split())


def trace(direction, event, **fields):
    payload = {key: value for key, value in fields.items() if key in _FIELDS and
               (type(value) in (int, bool) or
                isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", value))}
    if "command" in payload and payload["command"] not in _COMMANDS:
        payload["command"] = "unknown"
    record = dict(direction=direction, type=event, at=time.time_ns() // 1_000_000, payload=payload)
    try:
        print("HOST_PROTOCOL " + json.dumps(record, separators=(",", ":")), flush=True)
    except OSError:
        # Closing a log consumer must not interrupt host or sidecar cleanup.
        pass
