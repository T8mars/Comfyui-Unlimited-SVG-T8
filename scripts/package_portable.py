"""Build publication archives and optionally a ready-to-run local Windows directory."""

import argparse
import base64
import json
from pathlib import Path
import shutil
import sys
import tempfile
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "portable"))
from download import digest_file

NODE = "UnlimitedSVGNative"
NODE_FILES = ("__init__.py", "unlimited_svg", "standalone", "web", "workflows", "scripts/quantize_unlimited_svg.py", "pyproject.toml",
              "requirements.txt", "LICENSE", "NOTICE", "README.md", "README.en.md")


def files_under(source):
    for path in sorted(source.rglob("*")) if source.is_dir() else [source]:
        if path.is_file() and "__pycache__" not in path.parts and path.name.lower() != "roadmap.md" and path.suffix != ".pyc":
            yield path


def node_zip(out):
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for entry in NODE_FILES:
            for path in files_under(ROOT / entry):
                archive.write(path, f"{NODE}/{path.relative_to(ROOT).as_posix()}")


def deployment(out, version, repository, public_key, runtime=None, model_path=None):
    portable = out / "portable"
    portable.mkdir(parents=True, exist_ok=True)
    for path in sorted((ROOT / "portable").iterdir()):
        if not path.is_file():
            continue
        target = portable / path.name
        if path.name in ("Start.cmd", "Settings.cmd", "Open_Output.cmd"):
            target = out / path.name
        shutil.copy2(path, target)
    for name, command in (("Start_Offline", "launch --offline"), ("Download_Model", "model"), ("Update", "update"),
                          ("Retry_Update", "retry-update"), ("Rollback", "rollback"), ("Diagnostics", "diagnostics")):
        (out / f"{name}.cmd").write_text(f'@echo off\ncall "%~dp0portable\\Run.cmd" {command}\npause\n', encoding="ascii")
    stamp = {"version": version, "repository": repository, "public_key": public_key}
    (portable / "deployment.json").write_text(json.dumps(stamp), encoding="utf-8")
    version_dir = out / "versions" / version / NODE
    for entry in NODE_FILES:
        for path in files_under(ROOT / entry):
            dest = version_dir / path.relative_to(ROOT)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)
    runtime_digest = json.loads((ROOT / "portable/runtime.json").read_text(encoding="utf-8"))["sha256"]
    (version_dir.parent / "runtime-state.json").write_text(json.dumps({"sha256": runtime_digest}), encoding="utf-8")
    shutil.copy2(ROOT / "README.md", out / "README.md")
    shutil.copy2(ROOT / "README.en.md", out / "README.en.md")
    if model_path:
        (out / "data").mkdir(exist_ok=True)
        settings_path = out / "data" / "settings.json"
        settings = json.loads(settings_path.read_text(encoding="utf-8-sig")) if settings_path.exists() else {}
        if not settings.get("model_path"):
            settings["model_path"] = str(model_path.resolve())
            settings_path.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
    fixture = ROOT / "workflows" / "example.png"
    sample_dir = out / "data" / "input"
    if fixture.is_file() and not (sample_dir / "example.png").exists():
        sample_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(fixture, sample_dir / "example.png")
    if runtime:
        target = out / "runtime" / "ComfyUI_windows_portable"
        if not target.exists():
            skip = {"custom_nodes", "input", "output", "temp", "user", "models", ".git"}
            comfy_root = (runtime / "ComfyUI").resolve()

            def ignored(directory, names):
                if Path(directory).resolve() == comfy_root:
                    return skip.intersection(names)
                return {"__pycache__"}.intersection(names)

            shutil.copytree(runtime, target, ignore=ignored)
            for folder in ("custom_nodes", "models"):
                (target / "ComfyUI" / folder).mkdir(exist_ok=True)
            (target / "runtime-state.json").write_text(json.dumps({"sha256": runtime_digest}), encoding="utf-8")


def build_installer(path, staging, *, runtime=None, wheelhouse=None):
    temp = path.with_suffix(".zip.part")
    compression = zipfile.ZIP_STORED if runtime else zipfile.ZIP_DEFLATED
    try:
        with zipfile.ZipFile(temp, "w", compression, compresslevel=6) as archive:
            for member in files_under(staging):
                relative = member.relative_to(staging)
                if relative.parts[0] != "data":
                    archive.write(member, f"{staging.name}/{relative.as_posix()}")
            if runtime:
                archive.write(runtime, f"{staging.name}/{runtime.name}")
                for wheel in sorted(wheelhouse.glob("*.whl")):
                    archive.write(wheel, f"{staging.name}/wheelhouse/{wheel.name}")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def package(args):
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    if args.tag and args.tag.removeprefix("v") != version:
        raise ValueError("Tag and package version do not match")
    public_key = args.public_key or ""
    node = out / "unlimited-svg-node.zip"
    node_zip(node)
    target = out / "Unlimited-SVG-Windows"
    deployment(target, version, args.repository or "", public_key, args.runtime, args.model_path)
    with tempfile.TemporaryDirectory(dir=out, prefix="installer-") as temp:
        staging = Path(temp) / target.name
        deployment(staging, version, args.repository or "", public_key)
        build_installer(out / "Unlimited-SVG-Windows-Installer.zip", staging)
        if args.offline_runtime:
            spec = json.loads((ROOT / "portable/runtime.json").read_text(encoding="utf-8"))
            if (args.offline_runtime.name != spec["name"] or args.offline_runtime.stat().st_size != spec["size"]
                    or digest_file(args.offline_runtime) != spec["sha256"] or not args.wheelhouse or not list(args.wheelhouse.glob("*.whl"))):
                raise ValueError("An offline installer needs the locked runtime archive and local wheels")
            build_installer(out / "Unlimited-SVG-Windows-Offline.zip", staging, runtime=args.offline_runtime, wheelhouse=args.wheelhouse)
    if args.signing_key:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(args.signing_key, validate=True))
        actual_public_key = base64.b64encode(key.public_key().public_bytes_raw()).decode()
        if actual_public_key != public_key or not args.repository:
            raise ValueError("The release signing key must match the deployed public key and repository")
        spec = json.loads((ROOT / "portable/runtime.json").read_text(encoding="utf-8"))
        manifest = {"schema": 1, "platform": "windows-x64", "repository": args.repository, "version": version,
                    "runtime_sha256": spec["sha256"], "runtime": spec,
                    "asset": {"name": node.name, "size": node.stat().st_size,
                                                                  "sha256": digest_file(node)}}
        payload = json.dumps(manifest, sort_keys=True).encode()
        (out / "release-manifest.json").write_bytes(payload)
        (out / "release-manifest.sig").write_bytes(base64.b64encode(key.sign(payload)))
    print(target)


if __name__ == "__main__":
    import os

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    parser.add_argument("--runtime", type=Path, help="Verified, extracted ComfyUI_windows_portable directory")
    parser.add_argument("--model-path", type=Path, help="Existing shared model directory for local builds")
    parser.add_argument("--offline-runtime", type=Path, help="Locked official portable .7z for an offline ZIP")
    parser.add_argument("--wheelhouse", type=Path, help="Windows wheels for the offline ZIP")
    parser.add_argument("--repository", default=os.getenv("GITHUB_REPOSITORY"))
    parser.add_argument("--tag")
    parser.add_argument("--public-key", default=os.getenv("UNLIMITED_SVG_RELEASE_PUBLIC_KEY"))
    parser.add_argument("--signing-key", default=os.getenv("UNLIMITED_SVG_RELEASE_PRIVATE_KEY"))
    package(parser.parse_args())
