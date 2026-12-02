"""Local Windows launcher, shared model setup and transactional release upgrades."""

import argparse
import base64
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
from threading import Thread
import time
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4
import webbrowser
import zipfile

SCRIPT = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT))
from download import download, file_lock, matches_download

DEFAULT_ROOT = SCRIPT.parent
MODEL_DIR = "Unlimited-SVG"
NODE_DIR = "UnlimitedSVGNative"
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
VERSION = re.compile(r"v?(\d+)\.(\d+)\.(\d+)\Z")
SHA256 = re.compile(r"[a-f0-9]{64}\Z")
LOCKED_DEPS = ("resvg-py==0.5.0", "opencv-python-headless==4.14.0.94", "cryptography==49.0.0")
LEGACY_RUNTIME_SHA256 = "6a5255c7ec01fdc54bdbd8e4507073cf6acda2fbeea74ae1829a50681af5fac6"


def read_json(path, default=None):
    path = Path(path)
    if not path.is_file() and default is not None:
        return default
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read the JSON in {path}. Check the file and try again.") from exc
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object in {path}.")
    return value


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".new")
    with temp.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(path)


def version_tuple(value):
    match = VERSION.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise ValueError(f"Invalid stable version: {value!r}")
    return tuple(map(int, match.groups()))


def fetch(url, limit=2 * 1024 * 1024, headers=None):
    if urlparse(url).scheme != "https":
        raise ValueError("An HTTPS source is required")
    request = Request(url, headers={"User-Agent": "Unlimited-SVG-Portable/1", **(headers or {})})
    with urlopen(request, timeout=12) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Response exceeded the configured asset limit")
    return data


def latest_release(repo):
    api = f"https://api.github.com/repos/{repo}/releases/latest"
    try:
        return json.loads(fetch(api, headers={"Accept": "application/vnd.github+json"}))
    except HTTPError as error:
        if error.code not in {403, 429}:
            raise
        error.close()

    releases = f"https://github.com/{repo}/releases"
    request = Request(f"{releases}/latest", headers={"User-Agent": "Unlimited-SVG-Portable/1"}, method="HEAD")
    with urlopen(request, timeout=12) as response:
        final = urlparse(response.geturl())
    prefix = f"/{repo}/releases/tag/"
    if final.scheme != "https" or final.netloc != "github.com" or not final.path.casefold().startswith(prefix.casefold()):
        raise ValueError("GitHub did not redirect to a release in the configured repository")
    tag = final.path[len(prefix):]
    version_tuple(tag)
    return {"tag_name": tag, "assets": [
        {"name": name, "browser_download_url": f"{releases}/download/{tag}/{name}"}
        for name in ("release-manifest.json", "release-manifest.sig", "unlimited-svg-node.zip")
    ]}


def safe_unpack(archive, directory):
    directory = directory.resolve()
    visited = set()
    with zipfile.ZipFile(archive) as zipped:
        members = zipped.infolist()
        if sum(member.file_size for member in members) > 100 * 1024 * 1024:
            raise ValueError("Node update exceeds the uncompressed size limit")
        for member in members:
            relative = member.filename
            path = directory / relative
            parts = relative.replace("\\", "/").strip("/").split("/")
            if (not path.resolve().is_relative_to(directory) or any(part in {".", ".."} or ":" in part for part in parts)
                    or "\\" in relative or relative.startswith("/") or relative.casefold() in visited
                    or (member.external_attr >> 16) & 0o170000 == 0o120000
                    or any(part.lower() == "roadmap.md" for part in parts)):
                raise ValueError("Node archive contains an unsupported entry")
            visited.add(relative.casefold())
            if member.is_dir():
                path.mkdir(parents=True, exist_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                with zipped.open(member) as source, path.open("xb") as target:
                    shutil.copyfileobj(source, target)


def matches_archive(archive, directory):
    files = {}
    for base, directories, children in os.walk(directory):
        base = Path(base)
        if any((base / name).is_symlink() or getattr(base / name, "is_junction", lambda: False)()
               for name in directories + children):
            return False
        for name in children:
            path = base / name
            relative = path.relative_to(directory).as_posix()
            generated_bytecode = base.name == "__pycache__" and path.suffix == ".pyc"
            if relative not in {"runtime-state.json", "asset-state.json"} and not generated_bytecode:
                files[relative] = path
    with zipfile.ZipFile(archive) as zipped:
        entries = [member for member in zipped.infolist() if not member.is_dir()]
        if files.keys() != {member.filename for member in entries}:
            return False
        for member in entries:
            path = files[member.filename]
            if path.stat().st_size != member.file_size:
                return False
            with path.open("rb") as local, zipped.open(member) as original:
                while chunk := original.read(128 * 1024):
                    if local.read(len(chunk)) != chunk:
                        return False
    return True


def verify_manifest(raw, signature, public_key, repo):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key, validate=True))
    key.verify(base64.b64decode(signature.strip(), validate=True), raw)
    manifest = json.loads(raw)
    if manifest.get("repository") != repo or manifest.get("schema") != 1 or manifest.get("platform") != "windows-x64":
        raise ValueError("The signed release targets a different project or platform")
    version_tuple(manifest["version"])
    asset = manifest["asset"]
    if asset["name"] != "unlimited-svg-node.zip" or not (0 < asset["size"] < 100 * 1024 * 1024):
        raise ValueError("The signed asset is malformed")
    if not SHA256.fullmatch(asset["sha256"]):
        raise ValueError("Invalid release asset SHA-256")
    if not SHA256.fullmatch(manifest["runtime_sha256"]):
        raise ValueError("Invalid runtime SHA-256")
    return manifest


class Installation:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.data = self.root / "data"
        self.versions = self.root / "versions"
        self.runtime = self.root / "runtime" / "ComfyUI_windows_portable"
        self.python = self.runtime / "python_embeded" / "python.exe"
        self.comfy = self.runtime / "ComfyUI"
        settings_path = self.data / "settings.json"
        self.settings = read_json(settings_path, {})
        for key in ("model_path", "comfy_model_root", "extra_model_paths_yaml", "model_source", "github_repository", "release_public_key"):
            value = self.settings.get(key)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"Expected text for {key} in {settings_path}.")
        for key in ("check_updates", "auto_update"):
            if key in self.settings and not isinstance(self.settings[key], bool):
                raise ValueError(f"Expected true or false for {key} in {settings_path}.")
        port = self.settings.get("port", 8188)
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError(f"Expected a port from 0 to 65535 in {settings_path}.")
        self.state_path = self.data / "active.json"
        deploy_path = self.root / "portable" / "deployment.json"
        self.deploy = read_json(deploy_path, {})
        bundled_version = self.deploy.get("version", "0.1.0")
        if not isinstance(bundled_version, str) or not VERSION.fullmatch(bundled_version):
            raise ValueError(f"Expected a stable version in {deploy_path}.")
        self.state = read_json(self.state_path, {"active": bundled_version})
        for key in ("active", "pending", "trial", "previous", "failed"):
            version = self.state.get(key)
            if key == "active" or version is not None:
                if not isinstance(version, str) or not VERSION.fullmatch(version):
                    raise ValueError(f"Expected a stable version for {key} in {self.state_path}.")
        self.models = self.expand_path(self.settings.get("model_path") or "models/unlimited_svg")
        self.log = self.data / "logs"
        for name in ("user", "input", "output", "temp", "logs", "cache"):
            (self.data / name).mkdir(parents=True, exist_ok=True)

    def expand_path(self, value):
        path = Path(os.path.expandvars(value)).expanduser()
        return path if path.is_absolute() else self.root / path

    def open_browser(self, url):
        marker = self.data / ".first-launch"
        first = not marker.exists()
        destination = url + "/?unlimited-svg-example=1" if first else url
        try:
            if webbrowser.open(destination) and first:
                marker.touch()
        except OSError:
            print(f"Open this address in your browser: {destination}", flush=True)

    def yaml(self, version):
        paths = self.data / "extra_model_paths.yaml"
        self.assert_version(version)
        model_path = self.models.parent if self.models.is_file() else self.models
        lines = ["unlimited_svg_portable:", f"  unlimited_svg: {json.dumps(model_path.as_posix(), ensure_ascii=False)}",
                 f"  custom_nodes: {json.dumps((self.versions / version).as_posix(), ensure_ascii=False)}"]
        if self.models.is_file():
            lines.append(f"  unlimited_svg_file: {json.dumps(self.models.as_posix(), ensure_ascii=False)}")
        library = self.settings.get("comfy_model_root")
        if library:
            model_root = self.expand_path(library)
            lines.append("user_model_library:")
            lines.append(f"  base_path: {json.dumps(model_root.as_posix(), ensure_ascii=False)}")
            for category in ("checkpoints", "text_encoders", "diffusion_models", "loras", "vae", "controlnet", "clip_vision", "upscale_models", "embeddings"):
                lines.append(f"  {category}: {category}")
        paths.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return paths

    def assert_version(self, version):
        version_tuple(version)
        if not (self.versions / version / NODE_DIR / "__init__.py").is_file():
            raise FileNotFoundError(f"Missing installed node version {version}")

    def base_runtime_digest(self):
        receipt = read_json(self.runtime / "runtime-state.json", {})
        if not receipt:
            receipt = read_json(self.runtime.parent / "runtime-state.json", {})
        return receipt.get("sha256", LEGACY_RUNTIME_SHA256)

    def runtime_for(self, version):
        marker = read_json(self.versions / version / "runtime-state.json", {})
        digest = marker.get("sha256")
        if digest is None or digest == self.base_runtime_digest():
            return self.runtime
        if not SHA256.fullmatch(digest):
            raise ValueError("Invalid installed portable runtime reference")
        return self.root / "runtime_versions" / digest / "ComfyUI_windows_portable"

    @staticmethod
    def runtime_ready(runtime):
        return (runtime / "python_embeded/python.exe").is_file() and (runtime / "ComfyUI/main.py").is_file()

    def assert_runtime(self, version):
        runtime = self.runtime_for(version)
        if not self.runtime_ready(runtime):
            raise FileNotFoundError(f"ComfyUI runtime for release {version} is incomplete or missing: {runtime}")
        return runtime

    def stage_runtime(self, spec):
        import tempfile

        digest = spec["sha256"]
        if (not SHA256.fullmatch(digest) or not 0 < spec["size"] < 16 * 1024 ** 3
                or spec["name"] != "ComfyUI_windows_portable_nvidia.7z"
                or not spec["url"].startswith("https://github.com/Comfy-Org/ComfyUI/releases/download/")
                or spec["url"].split("/")[-1] != spec["name"]):
            raise ValueError("The signed release does not specify a supported ComfyUI runtime")
        parent = self.root / "runtime_versions"
        parent.mkdir(exist_ok=True)
        final = parent / digest
        runtime_dir = "ComfyUI_windows_portable"
        if self.runtime_ready(final / runtime_dir):
            return
        archive = download(spec["url"], self.data / "cache" / f"runtime-{digest}.7z", spec["size"], digest,
                           replace_invalid_cache=True)
        with tempfile.TemporaryDirectory(prefix="stage-", dir=parent) as staging:
            directory = Path(staging) / "verified"
            directory.mkdir()
            try:
                subprocess.run(["tar.exe", "-xf", str(archive), "-C", str(directory)], check=True, timeout=600)
            except subprocess.SubprocessError as exc:
                raise RuntimeError("Could not extract the verified update runtime.") from exc
            if not self.runtime_ready(directory / runtime_dir):
                raise RuntimeError("The update archive is missing the embedded Python or ComfyUI entry point.")
            python = directory / runtime_dir / "python_embeded/python.exe"
            try:
                subprocess.run([str(python), "-s", "-m", "pip", "install", "--disable-pip-version-check", *LOCKED_DEPS],
                               check=True, timeout=900)
            except subprocess.SubprocessError as exc:
                raise RuntimeError("Could not install the dependencies for the update runtime.") from exc
            with file_lock(self.data / "runtime-publish.lock"):
                if self.runtime_ready(final / runtime_dir):
                    return
                if final.exists():
                    final.replace(final.with_name(f"{digest}.invalid-{uuid4().hex}"))
                directory.replace(final)

    def launch(self, version, show_browser, timeout=None):
        paths = self.yaml(version)
        runtime = self.assert_runtime(version)
        network_runtime = runtime.drive.startswith("\\\\")
        if timeout is None:
            timeout = 600 if network_runtime else 180
        sample = self.versions / version / NODE_DIR / "workflows" / "example.png"
        sample_copy = self.data / "input" / "example.png"
        if sample.is_file() and not sample_copy.exists():
            shutil.copy2(sample, sample_copy)
        address = self.settings.get("port", 8188)
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", address))
            except OSError:
                probe.bind(("127.0.0.1", 0))
            address = probe.getsockname()[1]
        base_url = f"http://127.0.0.1:{address}"
        args = [str(runtime / "python_embeded/python.exe"), "-s", "-B"]
        if self.state.get("trial") == version:
            args.extend(("-X", f"pycache_prefix={self.data / 'cache' / 'python'}"))
        args.extend(("main.py", "--listen", "127.0.0.1", "--port", str(address),
                "--disable-auto-launch", "--disable-assets", "--extra-model-paths-config", str(paths),
                "--input-directory", str(self.data / "input"), "--output-directory", str(self.data / "output"),
                "--temp-directory", str(self.data / "temp"), "--user-directory", str(self.data / "user")))
        extra = self.settings.get("extra_model_paths_yaml")
        if extra:
            yaml_path = self.expand_path(extra)
            if not yaml_path.is_file():
                raise FileNotFoundError(f"The extra model-paths file is missing: {yaml_path}. Correct it in Settings.cmd.")
            args.extend(["--extra-model-paths-config", str(yaml_path)])
        log_path = self.log / f"launch-{time.strftime('%Y%m%d-%H%M%S')}-{address}.log"
        env = None
        if version_tuple(version) < (0, 1, 5):
            env = dict(os.environ, UNLIMITED_SVG_MODEL_DIR=str(self.models))
        with log_path.open("ab") as stream:
            process = subprocess.Popen(args, cwd=runtime / "ComfyUI", env=env, stdout=stream, stderr=subprocess.STDOUT)
        if network_runtime:
            print("Starting from a Windows network share. The first launch can take several minutes.", flush=True)
        print(f"Starting ComfyUI. Startup log: {log_path}", flush=True)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and process.poll() is None:
            try:
                with urlopen(base_url + "/object_info/UnlimitedSVGLoader", timeout=2) as response:
                    healthy = "UnlimitedSVGLoader" in json.load(response)
                if healthy:
                    if show_browser:
                        self.open_browser(base_url)
                    print(f"{base_url}  {log_path}", flush=True)
                    return process, base_url
            except (OSError, ValueError):
                pass
            time.sleep(.6)
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=15)
        raise RuntimeError(f"ComfyUI failed its startup check. See {log_path}")

    def check(self, install=False, retry=False):
        import tempfile
        from cryptography.exceptions import InvalidSignature

        repo = self.settings.get("github_repository") or self.deploy.get("repository", "")
        key = self.settings.get("release_public_key") or self.deploy.get("public_key", "")
        if not repo or not key:
            return "Configure the release repository and public key to enable GitHub updates."
        if not REPO.fullmatch(repo) or repo.count("/") != 1:
            raise ValueError("Specify the GitHub repository as owner/name")
        release = latest_release(repo)
        if release.get("draft") or release.get("prerelease"):
            return "No stable release is available."
        tag = release["tag_name"]
        if version_tuple(tag) <= version_tuple(self.state["active"]):
            return f"Installed release {self.state['active']} is current."
        assets = {asset["name"]: asset["browser_download_url"] for asset in release["assets"]}
        try:
            raw = fetch(assets["release-manifest.json"])
            sig = fetch(assets["release-manifest.sig"], 1024)
            manifest = verify_manifest(raw, sig, key, repo)
        except (InvalidSignature, KeyError, TypeError, ValueError) as exc:
            raise ValueError("The GitHub release manifest could not be verified. Check the release assets and public key.") from exc
        if version_tuple(manifest["version"]) != version_tuple(tag):
            raise ValueError("Release tag does not match the signed version")
        version = manifest["version"].removeprefix("v")
        if version == self.state.get("failed") and not retry:
            return f"Release {version} was rolled back. Use Retry Update to try again."
        if not install:
            return f"Update available: {version}"
        runtime_digest = manifest["runtime_sha256"]
        different_runtime = runtime_digest != self.base_runtime_digest()
        if different_runtime:
            runtime = manifest.get("runtime")
            if not runtime or runtime.get("sha256") != runtime_digest:
                raise ValueError("Signed update is missing its matching runtime descriptor")
            self.stage_runtime(runtime)
        spec = manifest["asset"]
        if spec["name"] not in assets:
            raise ValueError("The signed node ZIP is missing from the GitHub release")
        archive = download(assets[spec["name"]], self.data / "cache" / f"{version}.zip", spec["size"], spec["sha256"],
                           replace_invalid_cache=True)
        target = self.versions / version
        receipt = {"sha256": spec["sha256"], "runtime_sha256": runtime_digest if different_runtime else None}
        self.versions.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="stage-", dir=self.versions) as temp:
            unpacked = Path(temp) / "payload"
            unpacked.mkdir()
            safe_unpack(archive, unpacked)
            if not (unpacked / NODE_DIR / "__init__.py").is_file():
                raise ValueError("Update is missing the ComfyUI extension")
            atomic_json(unpacked / "asset-state.json", receipt)
            if different_runtime:
                atomic_json(unpacked / "runtime-state.json", {"sha256": runtime_digest})
            if target.exists():
                if version in {self.state.get("active"), self.state.get("previous")}:
                    installed_runtime = read_json(target / "runtime-state.json", {}).get("sha256") or self.base_runtime_digest()
                    if not matches_archive(archive, target) or installed_runtime != runtime_digest:
                        raise ValueError(f"Installed release {version} differs from the signed release. Its rollback copy was preserved.")
                    receipt["runtime_sha256"] = read_json(target / "runtime-state.json", {}).get("sha256")
                    atomic_json(target / "asset-state.json", receipt)
                else:
                    old = Path(temp) / "old"
                    target.replace(old)
                    try:
                        unpacked.replace(target)
                    except OSError:
                        old.replace(target)
                        raise
            else:
                unpacked.replace(target)
        self.assert_version(version)
        self.state["pending"] = version
        if retry and version == self.state.get("failed"):
            self.state.pop("failed")
        atomic_json(self.state_path, self.state)
        return f"Staged {version}. It will be checked on the next launch."

    def retry_bundled(self):
        version = self.deploy.get("version")
        if (not version or self.state.get("failed") != version or version_tuple(version) <= version_tuple(self.state["active"])
                or (self.versions / version / "asset-state.json").is_file()):
            return None
        self.assert_version(version)
        self.state.pop("failed")
        atomic_json(self.state_path, self.state)
        return f"Bundled release {version} will be retried on the next launch."

    def rollback(self):
        previous = self.state.get("previous")
        if not previous:
            raise ValueError("There is no previous version to roll back to")
        self.assert_version(previous)
        self.assert_runtime(previous)
        current = self.state["active"]
        self.state = {"active": previous, "previous": current, "failed": current}
        atomic_json(self.state_path, self.state)
        return f"Rolled back to {previous}"

    def start(self, offline=False, probe_only=False):
        installed = self.state["active"]
        if self.state.get("trial"):
            self.state["failed"] = self.state.pop("trial")
            self.state.pop("pending", None)
            atomic_json(self.state_path, self.state)
        trial = self.state.get("pending")
        bundled = self.deploy.get("version")
        if (not trial and bundled and bundled != self.state.get("failed")
                and version_tuple(bundled) > version_tuple(installed)):
            trial = bundled
        if trial and not probe_only:
            self.state["trial"] = trial
            atomic_json(self.state_path, self.state)
            try:
                target = self.versions / trial
                receipt = read_json(target / "asset-state.json", {})
                if receipt:
                    archive = self.data / "cache" / f"{trial}.zip"
                    with archive.open("rb") as source:
                        digest = file_digest(source, "sha256").hexdigest()
                    if (digest != receipt.get("sha256") or not matches_archive(archive, target)
                            or read_json(target / "runtime-state.json", {}).get("sha256") != receipt.get("runtime_sha256")):
                        raise ValueError("The staged update changed after verification. Use Retry Update to restore it.")
                process, url = self.launch(trial, False)
            except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
                self.state["failed"] = trial
                print(f"Update rolled back: {exc}", flush=True)
            else:
                self.state.update(active=trial, previous=installed)
            self.state.pop("trial", None)
            self.state.pop("pending", None)
            atomic_json(self.state_path, self.state)
            if self.state["active"] != installed:
                self.open_browser(url)
        if self.state["active"] == installed:
            process, _ = self.launch(installed, not probe_only)
        if probe_only:
            process.terminate()
            return process.wait(timeout=15) is not None

        if not self.state_path.exists():
            atomic_json(self.state_path, self.state)

        if not offline and (self.settings.get("check_updates", True) or self.settings.get("auto_update", False)):
            def background_check():
                try:
                    print(self.check(install=self.settings.get("auto_update", False)), flush=True)
                except Exception as exc:
                    print(f"Update check deferred: {exc}", flush=True)

            Thread(target=background_check, daemon=True).start()
        try:
            return process.wait() == 0
        except KeyboardInterrupt:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=15)
            return True

    def model_download(self):
        model = read_json(SCRIPT / "model.json")
        mirror = self.settings.get("model_source", "huggingface")
        hf_url = f"https://huggingface.co/{model['repo']}/resolve/{model['revision']}/"
        base_url = "https://modelscope.cn/models/baidu/Unlimited-SVG/resolve/master/" if mirror == "modelscope" else hf_url
        if self.models.is_file():
            if self.models.name.lower() != "model-00001-of-000001.safetensors":
                raise ValueError("An existing checkpoint is selected. To download the official snapshot, select a writable model directory in Settings.cmd.")
            destination = self.models.parent
            if all((destination / name).is_file() for name in model["files"]):
                for name, (size, digest) in model["files"].items():
                    if not matches_download(destination / name, size, digest):
                        raise ValueError(f"Existing official snapshot failed SHA-256: {destination / name}. Select a verified copy or move the damaged file aside.")
                print(f"Using the verified official model snapshot: {destination}", flush=True)
                return destination
        else:
            destination = self.models if self.models.name.lower() == MODEL_DIR.lower() else self.models / MODEL_DIR
        destination.mkdir(parents=True, exist_ok=True)
        print(f"Official Unlimited-SVG model directory: {destination}", flush=True)
        with file_lock(destination / ".snapshot.lock"):
            for name, (size, digest) in model["files"].items():
                url = base_url + name
                try:
                    download(url, destination / name, size, digest)
                except (OSError, ValueError):
                    if base_url == hf_url or (destination / name).exists():
                        raise
                    download(hf_url + name, destination / name, size, digest)
        return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["launch", "probe", "update", "retry-update", "rollback", "model", "diagnostics"])
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    install = Installation(args.root)
    if args.command == "model":
        if args.offline:
            raise ValueError("Model download requires network access. Point Settings.cmd to a local model to use offline mode.")
        print(install.model_download())
        return 0
    if args.command == "diagnostics":
        runtime = install.runtime_for(install.state["active"])
        pending = install.state.get("pending")
        print(json.dumps({"state": install.state, "runtime": str(runtime), "runtime_ready": install.runtime_ready(runtime),
                          "pending_runtime": str(install.runtime_for(pending)) if pending else None,
                          "base_runtime": str(install.runtime),
                          "model_path": str(install.models), "model_path_exists": install.models.exists(),
                          "logs": str(install.log)}, ensure_ascii=False, indent=2))
        return 0
    with file_lock(install.data / "launcher.lock"):
        if args.command in {"launch", "probe"}:
            return 0 if install.start(args.offline, args.command == "probe") else 1
        if args.command in {"update", "retry-update"}:
            retry = args.command == "retry-update"
            bundled = install.retry_bundled() if retry else None
            if bundled:
                print(bundled)
            elif args.offline:
                raise ValueError("GitHub update needs a network connection.")
            else:
                print(install.check(install=True, retry=retry))
        elif args.command == "rollback":
            print(install.rollback())
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, ValueError) as error:
        print(f"Unlimited-SVG: {error}", file=sys.stderr)
        raise SystemExit(1) from None
