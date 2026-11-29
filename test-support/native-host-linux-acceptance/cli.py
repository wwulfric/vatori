"""Exercise the public CLI with a disposable reactor and a standalone application."""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time


root = Path(__file__).resolve().parents[2]
environment = dict(os.environ, MAVEN_REPO=os.environ.get("MAVEN_REPO", str(root / ".m2/repository")),
                   VAADIN_DESKTOP_MAVEN_OFFLINE="1", PYTHONDONTWRITEBYTECODE="1")
app = "examples/counter-app"


def frontend_hmr(bundle, module):
    frontend = module / "src/main/frontend"
    sys.path.insert(0, str(bundle))
    from host import GLib, Gtk, Host

    class HmrCounter(Host):
        def open_window(self, payload):
            super().open_window(payload)
            self.step = 0
            self.pid = self.process.pid
            self.report = None
            GLib.timeout_add(100, self.observe)

        def observe(self):
            self.view.evaluate_javascript("""JSON.stringify([
                document.querySelector('#counter-value')?.textContent,
                document.querySelector('vatori-vite-hmr-probe')?.dataset.moduleRevision,
                getComputedStyle(document.documentElement).getPropertyValue('--hmr-probe').trim(),
                window.hmrTestDocument, window.hmrTestError])""",
                -1, None, None, None, self.observed)
            return False

        def observed(self, view, result):
            try:
                self.report = json.loads(view.evaluate_javascript_finish(result).to_string())
                value, revision, css, document, error = self.report
                assert not error, error
                if self.step == 0 and value == "0":
                    self.step = 1
                    view.evaluate_javascript("""void (async () => {
                        window.hmrTestDocument = 'original';
                        await import('vatori-app://app/vatori-vite-hmr-probe.js');
                        document.body.append(document.createElement('vatori-vite-hmr-probe'));
                        document.querySelector('#counter-button').click()
                    })().catch(e=>window.hmrTestError=String(e))""",
                        -1, None, None, None, self.delivered)
                elif self.step == 1 and value == "1" and revision == css == "baseline":
                    source = frontend / "vatori-vite-hmr-probe.js"
                    source.write_text(source.read_text().replace("= 'baseline';", "= 'updated';"))
                    self.step = 2
                elif self.step == 2 and revision == "updated":
                    (frontend / "vatori-hmr-probe.css").write_text(":root { --hmr-probe: updated }")
                    self.step = 3
                elif self.step == 3 and css == "updated":
                    assert revision == "updated" and value == "1" and document == "original"
                    assert self.process.pid == self.pid and self.window.get_title() == "Counter: 1"
                    self.step = 4
                    self.window.close()
                    return
                GLib.timeout_add(100, self.observe)
            except Exception as error:
                self.fail(str(error))

    Gtk.init()
    runtime = HmrCounter()
    GLib.timeout_add_seconds(35, runtime.fail, "Vite module or stylesheet did not hot-update")
    if runtime.run() or runtime.step != 4:
        sys.exit(f"WebKit HMR step {runtime.step}, observed {runtime.report}")


if sys.argv[1:2] == ["hmr"]:
    frontend_hmr(Path(sys.argv[2]), Path(sys.argv[3]))
    sys.exit(0)


def counter(bundle, directory):
    subprocess.run([sys.executable, str(Path(__file__).with_name("smoke.py")), str(bundle), "allow"],
                   env=dict(environment, VAADIN_DESKTOP_FLOW_PROJECT_DIRECTORY=str(directory / app)),
                   check=True, timeout=60)


def wait_for(process, log, marker, seconds=120):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if marker in log.read_text():
            return
        if process.poll() is not None:
            break
        time.sleep(0.25)
    raise RuntimeError(f"Waiting for {marker!r}: {log.read_text()[-4000:]}")


def close_host(process, bundle, log):
    for pid in Path("/proc").glob("[0-9]*"):
        try:
            if ((pid / "cwd").resolve(strict=True) == bundle
                    and (pid / "cmdline").read_bytes().split(b"\0")[-2:] == [b"host.py", b""]
                    and (pid / "exe").resolve().name.startswith("python")):
                os.kill(int(pid.name), signal.SIGTERM)
                break
        except (OSError, IndexError):
            continue
    if process.wait(timeout=20):
        raise RuntimeError(log.read_text()[-4000:])


def stop_on_failure(process):
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()


with tempfile.TemporaryDirectory() as temporary:
    directory = Path(temporary)
    for pom in [root / "pom.xml", *root.glob("vaadin-*/pom.xml"), *root.glob("examples/*/pom.xml"),
                *root.glob("test-apps/*/pom.xml")]:
        target = directory / pom.relative_to(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(pom, target)
    compat = "test-apps/vaadin-desktop-smoke-app"
    for module in [app, compat, "vaadin-desktop-spring-boot", "vaadin-desktop-cli",
                   "vaadin-desktop-core", "vaadin-desktop-ipc", "vaadin-desktop-flow"]:
        shutil.copytree(root / module / "src", directory / module / "src")
    shutil.copy2(Path(__file__).with_name("CompatibilityPageProbe.java"),
                 directory / compat / "src/main/java/dev/vatori/smoke")
    shutil.copy2(root / app / "desktop-capabilities.json", directory / app)
    for path in ["bin", "native-hosts/linux", "native-hosts/macos/Resources"]:
        shutil.copytree(root / path, directory / path)
    brand = directory / "assets/brand"
    brand.mkdir(parents=True)
    shutil.copy2(root / "assets/brand/vatori-icon-256.png", brand)
    cli = ["bash", "bin/vaadin-desktop"]
    staged = directory / ".build/native-hosts/linux"
    log = directory / "cli.log"
    with log.open("w") as output:
        status = subprocess.run([*cli, "package", app], cwd=directory, env=environment,
                                stdout=output, stderr=subprocess.STDOUT, timeout=180)
    if status.returncode:
        raise RuntimeError(log.read_text()[-4000:])
    bundle, = staged.glob("package.*")
    relocated = directory / "relocated bundle % $ 中文"
    bundle.rename(relocated)
    subprocess.run([sys.executable, Path(__file__).with_name("desktop_entry.py"), relocated],
                   env=dict(environment, XDG_DATA_HOME=str(directory / "desktop data")), check=True, timeout=75)
    counter(relocated, directory)
    print("PASS public Linux package and interaction after relocation", flush=True)

    # The reactor build above installed the framework into the shared Maven cache.
    with tempfile.TemporaryDirectory(prefix="standalone app ") as external:
        standalone = Path(external)
        shutil.copytree(root / app / "src", standalone / "src")
        pom = (root / app / "pom.xml").read_text().replace(
            "<relativePath>../../pom.xml</relativePath>", "<relativePath/>")
        (standalone / "pom.xml").write_text(pom)
        with log.open("w") as output:
            process = subprocess.Popen([*cli, "dev", external], cwd=directory, env=environment,
                                       stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            wait_for(process, log, '"type":"webview.loaded"', seconds=180)
            bundle, = staged.glob("dev.*")
            close_host(process, bundle, log)
        finally:
            stop_on_failure(process)
    print("PASS public Linux dev with a standalone Maven POM", flush=True)

    with log.open("w") as output:
        process = subprocess.Popen([*cli, "dev-compat", compat], cwd=directory, env=environment,
                                   stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        wait_for(process, log, "Compatibility page completed native title command on 127.0.0.1", seconds=180)
        bundle, = staged.glob("dev-compat.*")
        close_host(process, bundle, log)
    finally:
        stop_on_failure(process)
    print("PASS public dev-compat builds, renders and executes a native command from a clean module", flush=True)

    probe = root / "test-apps/flow-over-ipc-framework-app/src/main/frontend/vatori-vite-hmr-probe.js"
    frontend = directory / app / "src/main/frontend"
    frontend.mkdir(parents=True, exist_ok=True)
    (frontend / probe.name).write_text("import './vatori-hmr-probe.css';\n" + probe.read_text())
    (frontend / "vatori-hmr-probe.css").write_text(":root { --hmr-probe: baseline }")
    with log.open("w") as output:
        process = subprocess.Popen([*cli, "dev-vite", app], cwd=directory, env=environment,
                                   stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        wait_for(process, log, "Watching development inputs")
        bundle, = staged.glob("dev-vite.*")
        subprocess.run([sys.executable, __file__, "hmr", str(bundle), str(directory / app)],
                       env=dict(environment, VAADIN_DESKTOP_FLOW_PROJECT_DIRECTORY=str(directory / app)),
                       check=True, timeout=50)
        if "Development inputs changed; rebuilding sidecar." in log.read_text():
            raise RuntimeError("Frontend-only edits triggered a Java rebuild")
        print("PASS Vite JavaScript and CSS HMR in the same WebKit document and Flow session", flush=True)
        source, = (directory / app / "src").rglob("CounterApplication.java")
        with source.open("a") as stream:
            stream.write("\n// trigger a development rebuild\n")
        wait_for(process, log, "Rebuilt Java runtime is ready.")
        counter(bundle, directory)
        # Signal the staged GTK host, just as a desktop session logout would.
        # Its normal exit lets the CLI reap Vite and clean its generated workspace.
        close_host(process, bundle, log)
    finally:
        stop_on_failure(process)
    print("PASS public Linux dev-vite, WebKit rendering, Java rebuild and controlled replacement")
