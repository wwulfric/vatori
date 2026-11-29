"""Exercise the same 50 viewport observations as the WKWebView lazy-grid profile."""
import json
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
from host import GLib, Gtk, Host

mac = Path(__file__).resolve().parents[1] / "native-host-macos-acceptance"
source = mac / "Sources/VaadinDesktopHostAcceptanceSupport/FlowIpcLazyDataBaselineAcceptance.swift"
probe = re.search(r'static let script = """\n(.*?)\n    """', source.read_text(), re.DOTALL)[1]


class LazyGrid(Host):
    completed = False

    def open_window(self, payload):
        super().open_window(payload)
        self.view.get_settings().set_enable_write_console_messages_to_stdout(True)
        self.owner = self.process.pid
        GLib.timeout_add(200, self.inspect)

    def inspect(self):
        self.view.evaluate_javascript(probe, -1, None, None, None, self.observed)
        return False

    def observed(self, view, result):
        try:
            state = json.loads(view.evaluate_javascript_finish(result).to_string())
            if self.owner != self.process.pid or state["error"]:
                def diagnostic(view, result):
                    self.fail(f"Grid run interrupted: {state['error']}, {view.evaluate_javascript_finish(result).to_string()}")
                view.evaluate_javascript("JSON.stringify(Object.entries(window.VaadinDesktopIpcDiagnostics||{}).filter(([k])=>k.includes('Error')))",
                                         -1, None, None, None, diagnostic)
                return
            if state["done"]:
                scope = {**self.main_scope, "inputMode": "browser-programmatic", "processIdentifier": self.owner}
                self.events = [{"type": "lazyDataBaseline.stageObserved", "payload": {**s, **scope}}
                               for s in state["receipts"]]
                self.events.append({"type": "lazyDataBaseline.browserRunCompleted",
                                    "payload": {**scope, "receiptCount": len(state["receipts"]),
                                                "independentGatePassed": False}})
                self.completed = True
                self.window.close()
            else:
                GLib.timeout_add(200, self.inspect)
        except Exception as error:
            self.fail(str(error))


Gtk.init()
host = LazyGrid()
if host.run() or not host.completed or host.process.returncode != 0:
    sys.exit("Linux lazy-grid regression failed")
verifier = mac / "Tests/lazy-data-baseline-verify.mjs"
subprocess.run(["node", "--input-type=module", "-e",
                f"import {{verifySnapshots}} from {json.dumps(verifier.as_uri())};"
                "import {readFileSync} from 'node:fs';"
                "console.log(verifySnapshots(JSON.parse(readFileSync(0, 'utf8'))));"],
               input=json.dumps(host.events), text=True, check=True)
