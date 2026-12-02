"""Start the standalone Studio and install compatible signed GitHub updates."""

import argparse
from hashlib import file_digest
from pathlib import Path
import subprocess
import sys
import time
from urllib.parse import urlparse
from urllib.request import urlopen
from uuid import uuid4
import webbrowser
import zipfile

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "portable"))
from download import file_lock
from manager import Installation, NODE_DIR, atomic_json, matches_archive, read_json, version_tuple


class StudioInstall(Installation):
    def __init__(self, root):
        super().__init__(root)
        embedded = self.root / "runtime" / "python_embeded" / "python.exe"
        self.python = embedded if embedded.is_file() else self.root / "runtime" / "venv" / "Scripts" / "python.exe"

    def base_runtime_digest(self):
        return self.deploy["runtime_sha256"]

    def stage_runtime(self, spec):
        raise RuntimeError("This update requires a new Studio runtime. Install the matching standalone bundle.")

    def assert_version(self, version):
        super().assert_version(version)
        app = self.versions / version / NODE_DIR / "standalone" / "app.py"
        if not app.is_file():
            raise FileNotFoundError(f"Studio is missing from release {version}")

    def launch_studio(self, version):
        self.assert_version(version)
        ready = self.data / f"ready-{uuid4().hex}.json"
        build = self.versions / version / NODE_DIR
        code = "import sys; sys.path[:0] = [sys.argv.pop(1), sys.argv.pop(1)]; from standalone.app import main; main()"
        log = self.log / f"studio-{time.strftime('%Y%m%d-%H%M%S')}.log"
        with log.open("ab") as stream:
            process = subprocess.Popen([str(self.python), "-s", "-B", "-c", code, str(build), str(self.root / "runtime/lib"), "--root", str(self.root),
                                        "--ready", str(ready)], cwd=self.root, stdout=stream, stderr=subprocess.STDOUT)
        print(f"Starting Unlimited-SVG Studio. Log: {log}", flush=True)
        keep = False
        try:
            deadline = time.monotonic() + (600 if self.root.drive.startswith("\\\\") else 180)
            while time.monotonic() < deadline and process.poll() is None:
                if ready.is_file():
                    url = read_json(ready)["url"]
                    address = urlparse(url)
                    if address.scheme == "http" and address.hostname == "127.0.0.1" and address.port:
                        try:
                            with urlopen(url, timeout=3) as response:
                                if response.status == 200:
                                    keep = True
                                    return process, url
                        except OSError:
                            pass
                time.sleep(.3)
            raise RuntimeError(f"Studio failed its startup check. See {log}")
        finally:
            ready.unlink(missing_ok=True)
            if not keep and process.poll() is None:
                process.terminate()
                process.wait(timeout=15)

    def start_studio(self, offline, probe):
        active = self.state["active"]
        pending = self.state.get("pending")
        if not offline and not probe and self.settings.get("auto_update", True) and not pending:
            try:
                print(self.check(install=True), flush=True)
                pending = self.state.get("pending")
            except (OSError, RuntimeError, ValueError) as exc:
                print(f"Update check deferred: {exc}", flush=True)
        bundled = self.deploy["version"]
        if not pending and version_tuple(bundled) > version_tuple(active) and bundled != self.state.get("failed"):
            pending = bundled
        if pending and version_tuple(pending) <= version_tuple(active):
            self.state.pop("pending", None)
            atomic_json(self.state_path, self.state)
            pending = None
        if pending:
            try:
                self.assert_version(pending)
                target = self.versions / pending
                receipt = read_json(target / "asset-state.json", {})
                if receipt:
                    archive = self.data / "cache" / f"{pending}.zip"
                    with archive.open("rb") as stream:
                        digest = file_digest(stream, "sha256").hexdigest()
                    if digest != receipt.get("sha256") or not matches_archive(archive, target):
                        raise ValueError("Staged update changed after its signature was checked")
                elif pending != bundled:
                    raise ValueError("The staged Studio update is missing its verification receipt")
                process, url = self.launch_studio(pending)
            except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
                self.state["failed"] = pending
                print(f"Update rolled back: {exc}", flush=True)
            else:
                self.state.update(active=pending, previous=active)
            self.state.pop("pending", None)
            atomic_json(self.state_path, self.state)
        if self.state["active"] == active:
            process, url = self.launch_studio(active)
        print(url, flush=True)
        try:
            if not probe:
                webbrowser.open(url)
                return process.wait()
            return 0
        except KeyboardInterrupt:
            return 0
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=15)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--update", action="store_true")
    args = parser.parse_args()
    install = StudioInstall(ROOT)
    with file_lock(install.data / "launcher.lock"):
        if args.update:
            print(install.check(install=True, retry=True))
            return 0
        return install.start_studio(args.offline, args.probe)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, ValueError) as error:
        print(f"Unlimited-SVG Studio: {error}", file=sys.stderr)
        raise SystemExit(1) from None
