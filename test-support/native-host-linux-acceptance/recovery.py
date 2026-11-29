"""Crash recovery, candidate activation and rollback through a real packaged counter."""
import json
from pathlib import Path
import shutil
import sys
import tempfile
import threading

app = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(app))
import host
from host import GLib, Gtk, Host, envelope


class Recovery(Host):
    def __init__(self):
        super().__init__()
        self.step = 0
        self.results = {}
        self.old_processes = []
        self.done = False
        self.release_reader = threading.Event()

    def send(self, message):
        if message["type"] == "capabilityResult":
            self.results[message["correlationId"]] = message["payload"]
        super().send(message)

    def dispatch(self, command, args):
        message = envelope("command", {"command": command, "args": args})
        self.receive(message)
        return message["correlationId"]

    def request(self, command, args):
        return self.results[self.dispatch("runtime.replacement." + command, args)]

    def open_window(self, payload):
        super().open_window(payload)
        self.native_window = self.window
        GLib.timeout_add(80, self.observe)

    def observe(self):
        if self.lifecycle.phase != "ready":
            return True
        script = """JSON.stringify([document.querySelector('#counter-value')?.textContent,
                                  window.VaadinDesktopHostRecoveryGeneration,
                                  document.querySelector('meta[name=candidate]')?.content])"""
        self.view.evaluate_javascript(script, -1, None, None, None, self.observed)
        return False

    def observed(self, view, result):
        try:
            count, generation, marker = json.loads(view.evaluate_javascript_finish(result).to_string())
            if view == self.view and self.lifecycle.phase == "ready" and count is not None:
                self.advance(view, count, generation, marker)
            if not self.done:
                GLib.timeout_add(80, self.observe)
        except Exception as error:
            self.fail(f"Recovery step {self.step}: {error!r}")

    def advance(self, view, count, generation, marker):
        assert self.window == self.native_window
        pid = self.process.pid
        if self.step == 0 and count == "0":
            assert generation == 0 and self.request("status", {})["status"] == "none"
            self.step = 1
            view.evaluate_javascript("void document.querySelector('#counter-button').click()",
                                     -1, None, None, None, self.delivered)
        elif self.step == 1 and count == "1" and self.window.get_title() == "Counter: 1":
            self.old_processes.append(self.process)
            self.old_channel = self.lifecycle.channel
            self.process.kill()
            self.step = 2
        elif self.step == 2 and generation == 1 and count == "0":
            assert self.old_processes[-1].poll() is not None and pid != self.old_processes[-1].pid
            self.lifecycle.on_message(self.old_channel, envelope("command", {
                "command": "window.setTitle", "args": {"title": "stale"}}))
            assert self.window.get_title() != "stale"
            assert self.request("request", {"requestId": "x", "candidateId": "absent"})["errorCode"] == "invalid-candidate"
            self.selected = host.ROOT / "picked.txt"
            self.selected.write_bytes(b"stable")
            self.old_grants = self.windows["main"].capabilities.grants
            self.token = self.old_grants.acquire(self.selected, False)["grantId"]
            grant = self.old_grants.active[self.token]
            self.old_fd = grant.fd
            grant.worker.submit(self.release_reader.wait, 10)
            self.old_read = self.dispatch("fileGrant.read", {"grantId": self.token, "offset": 0, "maxBytes": 6})
            request = {"requestId": "upgrade", "candidateId": "updated"}
            receipt = self.request("request", request)
            assert receipt["success"] and receipt["status"] == "pending"
            self.operation = receipt["operationId"]
            duplicate = self.request("request", request)
            assert duplicate["duplicate"] and duplicate["operationId"] == self.operation
            assert self.request("request", {"requestId": "busy", "candidateId": "updated"})["errorCode"] == "busy"
            self.old_processes.append(self.process)
            self.step = 3
        elif self.step == 3 and generation == 2 and count == "0":
            assert marker == "updated" and self.old_processes[-1].poll() == 0
            assert self.old_grants.closed_reason == "sidecar-replacement"
            assert self.old_read not in self.results
            self.release_reader.set()
            params = {"grantId": self.token, "offset": 0, "maxBytes": 6}
            assert self.results[self.dispatch("fileGrant.read", params)]["errorCode"] == "grant-unavailable"
            new_selection = host.ROOT / "picked-again.txt"
            new_selection.write_bytes(b"stable")
            fresh = self.windows["main"].capabilities.grants.acquire(new_selection, False)
            assert fresh["grantId"] != self.token
            self.fresh_read = self.dispatch("fileGrant.read", {**params, "grantId": fresh["grantId"]})
            self.step = "fresh-grant"
        elif self.step == "fresh-grant" and self.fresh_read in self.results and not self.old_grants.active:
            assert self.results[self.fresh_read]["bodyBase64"] == "c3RhYmxl"
            assert self.old_read not in self.results
            assert Path(f"/proc/self/fd/{self.old_fd}").resolve() != self.selected
            result = self.request("status", {})
            assert result["operationId"] == self.operation and result["status"] == "replaced"
            assert self.request("request", {"requestId": "upgrade", "candidateId": "updated"})["errorCode"] == "request-conflict"
            self.old_processes.append(self.process)
            assert self.request("request", {"requestId": "broken", "candidateId": "invalid-jar"})["success"]
            self.step = 4
        elif self.step == 4 and generation == 3 and count == "0":
            result = self.request("status", {})
            assert result["status"] == "rolled-back" and result["requestId"] == "broken"
            assert marker == "updated" and all(p.poll() is not None for p in self.old_processes)
            self.step = 5
            view.evaluate_javascript("void document.querySelector('#counter-button').click()",
                                     -1, None, None, None, self.delivered)
        elif self.step == 5 and count == "1" and self.window.get_title() == "Counter: 1":
            self.done = True
            self.window.close()


if __name__ == "__main__":
    Gtk.init()
    with tempfile.TemporaryDirectory() as directory:
        bundle = Path(directory) / "app"
        shutil.copytree(app, bundle)
        host.ROOT = bundle
        config_file = bundle / "VatoriHost.json"
        config = json.loads(config_file.read_text())
        candidate = {"sidecarJar": config["sidecarJar"], "webApp": "UpdatedWebApp"}
        shutil.copytree(bundle / config["webApp"], bundle / candidate["webApp"])
        index = bundle / candidate["webApp"] / "index.html"
        index.write_text(index.read_text().replace("<head>", '<head><meta name="candidate" content="updated">'))
        (bundle / "broken.jar").write_bytes(b"invalid jar")
        config["runtimeCandidates"] = {"updated": candidate, "invalid-jar": {**candidate, "sidecarJar": "broken.jar"}}
        config_file.write_text(json.dumps(config))
        permissions_file = bundle / config["capabilityManifest"]
        permissions = json.loads(permissions_file.read_text())
        permissions["windows"][0]["commands"].extend(["runtime.replacement.request", "runtime.replacement.status",
                                                    "fileGrant.read"])
        permissions_file.write_text(json.dumps(permissions))
        runtime = Recovery()
        GLib.timeout_add_seconds(50, runtime.fail, "Recovery scenario timed out")
        if runtime.run() or not runtime.done or runtime.process.poll() != 0:
            sys.exit(f"Recovery counter failed at step {runtime.step}")
    print("PASS crash recovery, fresh counter document, generation isolation, candidate receipts and stable rollback")
