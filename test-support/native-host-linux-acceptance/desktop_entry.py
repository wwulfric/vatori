"""Discover and launch a relocated counter package through the desktop application registry."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk

bundle = Path(sys.argv[1])
data = Path(os.environ["XDG_DATA_HOME"])
app_id = "dev.vatori.counter_app"
filename = app_id + ".desktop"
subprocess.run(["desktop-file-validate", bundle / filename], check=True)
for _ in range(2):
    subprocess.run([bundle / "install-desktop-entry"], check=True)
entry = Gio.DesktopAppInfo.new(filename)
assert entry and Path(entry.get_filename()) == data / "applications" / filename
assert entry.get_name() == "Vaadin Desktop Counter Example"
assert entry.get_icon().get_names()[0] == app_id
Gtk.init()
theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
icon = theme.lookup_icon(app_id, [], 256, 1, Gtk.TextDirection.NONE, Gtk.IconLookupFlags.NONE)
assert Path(icon.get_file().get_path()).resolve() == bundle / "icons" / (app_id + ".png")

log = data / "launch.log"
pids = []
with log.open("w") as output:
    assert entry.launch_uris_as_manager_with_fds(
        [], None, GLib.SpawnFlags.DO_NOT_REAP_CHILD, None, None,
        lambda _, pid, unused: pids.append(pid), None, -1, output.fileno(), output.fileno())
assert len(pids) == 1
launcher = pids[0]
try:
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        lines = log.read_text(errors="replace").splitlines()
        if any('"type":"webview.loaded"' in line for line in lines):
            break
        time.sleep(.1)
    else:
        raise AssertionError(log.read_text())
    # The packaged launcher uses uv, which supervises the actual GTK process.
    rows = [json.loads(line[14:]) for line in lines if line.startswith("HOST_PROTOCOL ")]
    sidecar, = [row["payload"]["processIdentifier"] for row in rows if row["type"] == "sidecar.started"]
    status = Path(f"/proc/{sidecar}/status").read_text().splitlines()
    host = int(next(line.split()[1] for line in status if line.startswith("PPid:")))
    assert Path(f"/proc/{host}/cwd").resolve() == bundle
    os.kill(host, signal.SIGTERM)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        pid, result = os.waitpid(launcher, os.WNOHANG)
        if pid:
            launcher = None
            assert os.waitstatus_to_exitcode(result) == 0
            break
        time.sleep(.1)
    assert launcher is None and not Path(f"/proc/{sidecar}").exists()
finally:
    if launcher is not None:
        os.kill(launcher, signal.SIGTERM)
        os.waitpid(launcher, 0)
print("PASS relocated Linux desktop entry, registry name, themed icon, real WebKit navigation and clean exit")
