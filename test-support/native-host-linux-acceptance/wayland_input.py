"""Place native Wayland surfaces in the acceptance compositor's single output."""
import json
import subprocess
import time

from native_input import Input


def windows(node):
    if node.get("pid") and node.get("shell"):
        yield node
    for child in node["nodes"] + node["floating_nodes"]:
        yield from windows(child)


class WaylandInput(Input):
    # XTEST supplies pointer events to Sway's nested output. Sway delivers
    # wl_pointer and wl_data_device events to the two GTK Wayland clients.
    def place_window(self, pid, xid, x, y):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            tree = json.loads(subprocess.check_output(["swaymsg", "-r", "-t", "get_tree"]))
            view = next((view for view in windows(tree) if view["pid"] == pid), None)
            if view:
                break
            time.sleep(.05)
        else:
            raise RuntimeError(f"Wayland surface for process {pid} did not map")
        assert xid == 0 and view["shell"] == "xdg_shell", view
        criteria = f"[con_id={view['id']}]"
        subprocess.run(["swaymsg", "-q", criteria, "floating enable, border none,",
                        f"move position {x} {y}"], check=True)
        # Sway applies floating geometry on the next Wayland configure/commit.
        # Returning the tiled rectangle here offsets the pointer by the old titlebar.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            tree = json.loads(subprocess.check_output(["swaymsg", "-r", "-t", "get_tree"]))
            rect = next(v["rect"] for v in windows(tree) if v["id"] == view["id"])
            if (rect["x"], rect["y"]) == (x, y):
                return x, y
            time.sleep(.03)
        raise RuntimeError(f"Wayland surface did not reach ({x}, {y}): {rect}")
