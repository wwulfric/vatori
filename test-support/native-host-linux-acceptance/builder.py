"""Linux staging policy, shared/platform resources and package fallback."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

builder = Path(__file__).resolve().parents[2] / "bin/vaadin-desktop-build-linux-host"
bundle = Path(sys.argv[1])
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    module = root / "example"
    common = module / "src/main/desktop/resources"
    linux = module / "src/main/desktop/linux/resources"
    common.mkdir(parents=True)
    linux.mkdir(parents=True)
    (common / "shared").write_text("shared")
    (common / "platform").write_text("common")
    (linux / "platform").write_text("linux")
    manifest = module / "desktop-capabilities.json"

    def stage(mode, success=True):
        with tempfile.TemporaryDirectory(dir=root) as directory:
            output = Path(directory)
            result = subprocess.run(["bash", builder, output, bundle / "Sidecar/application.jar",
                                     bundle / "FlowWebApp", module, mode], capture_output=True, text=True)
            assert (result.returncode == 0) == success, (mode, result.stderr)
            if success:
                assert (output / "Application/shared").read_text() == "shared"
                assert (output / "Application/platform").read_text() == "linux"
                return json.loads((output / manifest.name).read_text())

    assert stage("package") == {"schemaVersion": 1, "permissionMode": "manifest-enforced", "windows": []}
    assert stage("dev")["permissionMode"] == "allow-all-dev"
    for mode in ["allow-all-dev", "trace-only-dry-run"]:
        manifest.write_text(json.dumps({"schemaVersion": 1, "permissionMode": mode, "windows": []}))
        assert stage("dev")["permissionMode"] == mode
        stage("package", False)
    manifest.write_text('{"schemaVersion":1,"permissionMode":"allow-all-dev",'
                        '"permissionMode":"manifest-enforced","windows":[]}')
    assert stage("package")["permissionMode"] == "manifest-enforced"
    manifest.write_text("{")
    stage("package", False)
    (linux / "external").symlink_to(bundle)
    stage("dev", False)
print("PASS Linux builder permission modes, canonical package manifest and resource staging")
