"""Build the independent Windows Unlimited-SVG Studio runtime and launcher."""

import argparse
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path, PurePosixPath
import shutil
import tarfile
import tempfile
import tomllib
from urllib.request import urlopen
from zipfile import ZIP_DEFLATED, ZipFile

from package_portable import NODE, ROOT, node_zip

CORE_COMMIT = "a277b5bf213e8a44fa34817b7770b54f86ef4cea"
CORE_SHA256 = "adc831a3215d6181a8b3f6e801222a710f3baa8056101b9afdca1a05ed4973a3"
CORE_URL = "https://codeload.github.com/Comfy-Org/ComfyUI/tar.gz/" + CORE_COMMIT
MAX_CORE_BYTES = 32 * 1024 * 1024


def unpack_core(library, archive=None):
    if archive:
        payload = archive.read_bytes()
    else:
        with urlopen(CORE_URL, timeout=60) as response:
            payload = response.read(MAX_CORE_BYTES + 1)
    if len(payload) > MAX_CORE_BYTES or sha256(payload).hexdigest() != CORE_SHA256:
        raise ValueError("The pinned computation library source failed SHA-256 verification")
    library.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=BytesIO(payload), mode="r:gz") as source:
        for member in source:
            relative = PurePosixPath(member.name).relative_to("ComfyUI-" + CORE_COMMIT)
            parts = relative.parts
            if not member.isfile() or not parts or any(part in {".", ".."} for part in parts):
                continue
            if parts[0] == "comfy" or relative.as_posix() in {"folder_paths.py", "node_helpers.py", "LICENSE"}:
                destination = library / ("LICENSE.ComfyUI.txt" if relative.as_posix() == "LICENSE" else relative.as_posix())
                destination.parent.mkdir(parents=True, exist_ok=True)
                with source.extractfile(member) as item, destination.open("wb") as stream:
                    shutil.copyfileobj(item, stream)
    if not (library / "comfy/ops.py").is_file():
        raise ValueError("The Studio computation library is incomplete")


LITE_INSTALL = r'''@echo off
setlocal
pushd "%~dp0" || exit /b 1
if defined USVG_PYTHON goto custom
py -3.12 -c "import sys" >nul 2>nul
if not errorlevel 1 goto py312
py -3.13 -c "import sys" >nul 2>nul
if not errorlevel 1 goto py313
where python >nul 2>nul
if errorlevel 1 goto missing
python -s -B "%CD%\bootstrap.py"
goto done
:custom
"%USVG_PYTHON%" -s -B "%CD%\bootstrap.py"
goto done
:py312
py -3.12 -s -B "%CD%\bootstrap.py"
goto done
:py313
py -3.13 -s -B "%CD%\bootstrap.py"
goto done
:missing
echo Install 64-bit Python 3.12 or 3.13 first. See README.md.
popd
exit /b 1
:done
set "USVG_RESULT=%ERRORLEVEL%"
popd
exit /b %USVG_RESULT%
'''

LITE_RUN = r'''@echo off
setlocal
pushd "%~dp0" || exit /b 1
set "USVG_EXE=runtime\python_embeded\python.exe"
if exist "%USVG_EXE%" goto launch
set "USVG_EXE=runtime\venv\Scripts\python.exe"
if exist "%USVG_EXE%" if exist "runtime\studio-ready.json" goto launch
if /i "%~1"=="--offline" goto missing
call "Install.cmd"
if errorlevel 1 goto missing
:launch
"%USVG_EXE%" -s -B "%CD%\launcher.py" %*
set "USVG_RESULT=%ERRORLEVEL%"
popd
exit /b %USVG_RESULT%
:missing
echo Studio setup is incomplete. Run Install.cmd with an internet connection first.
popd
exit /b 1
'''


def build(output, runtime, model_path, repository, public_key, core_archive=None):
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    install = output / "Unlimited-SVG-Studio"
    payload = install / "versions" / version
    portable = install / "portable"
    portable.mkdir(parents=True, exist_ok=True)
    payload.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as temporary:
        archive = Path(temporary) / "source.zip"
        node_zip(archive)
        with ZipFile(archive) as source:
            source.extractall(payload)
    shutil.copy2(ROOT / "standalone/launcher.py", install / "launcher.py")
    shutil.copy2(ROOT / "standalone/README.md", install / "README.md")
    for name in ("manager.py", "download.py"):
        shutil.copy2(ROOT / "portable" / name, portable / name)
    runtime_spec = json.loads((ROOT / "portable/runtime.json").read_text(encoding="utf-8"))
    stamp = {"version": version, "repository": repository, "public_key": public_key,
             "runtime_sha256": runtime_spec["sha256"], "studio_runtime": "embedded" if runtime else "lite"}
    (portable / "deployment.json").write_text(json.dumps(stamp), encoding="utf-8")

    for name, flags in (("Start", "%*"), ("Start_Offline", "--offline %*"), ("Update", "--update %*")):
        command = ('@echo off\nsetlocal\ntitle Unlimited-SVG Studio - By T8star\n'
                   f'call "%~dp0Run.cmd" {flags}\n'
                   'set "USVG_RESULT=%ERRORLEVEL%"\nif not "%USVG_RESULT%"=="0" pause\nexit /b %USVG_RESULT%\n')
        (install / f"{name}.cmd").write_text(command, encoding="ascii", newline="\r\n")
    (install / "Run.cmd").write_text(LITE_RUN, encoding="ascii", newline="\r\n")
    open_output = '@echo off\nif not exist "%~dp0data\\output" mkdir "%~dp0data\\output"\nexplorer.exe "%~dp0data\\output"\n'
    (install / "Open_Output.cmd").write_text(open_output, encoding="ascii", newline="\r\n")
    if model_path:
        data = install / "data"
        data.mkdir(exist_ok=True)
        settings = data / "settings.json"
        if not settings.exists():
            settings.write_text(json.dumps({"model_path": str(model_path), "auto_update": True}, ensure_ascii=False), encoding="utf-8")

    target = install / "runtime"
    if not runtime:
        target.mkdir(exist_ok=True)
        unpack_core(target / "lib", core_archive)
        shutil.copy2(ROOT / "standalone/bootstrap.py", install / "bootstrap.py")
        shutil.copy2(ROOT / "standalone/requirements.txt", target / "requirements.txt")
        shutil.copy2(ROOT / "standalone/windows-wheels.json", target / "windows-wheels.json")
        (install / "Install.cmd").write_text(LITE_INSTALL, encoding="ascii", newline="\r\n")
    elif not (target / "studio-runtime.json").is_file():
        target.mkdir(exist_ok=True)
        python = target / "python_embeded"
        library = target / "lib"
        library.mkdir(exist_ok=True)
        host = runtime / "ComfyUI"
        for name in ("folder_paths.py", "node_helpers.py"):
            shutil.copy2(host / name, library / name)
        shutil.copy2(host / "LICENSE", library / "LICENSE.ComfyUI.txt")
        shutil.copytree(host / "comfy", library / "comfy", dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "comfyui_frontend_package*", "comfyui_workflow_templates*",
                                        "comfyui_embedded_docs*", "comfyui_manager*")
        shutil.copytree(runtime / "python_embeded", python, dirs_exist_ok=True, ignore=ignore)
        pth = next(python.glob("python*._pth"))
        core = pth.stem + ".zip"
        pth.write_text(f"../lib\n{core}\n.\nimport site\n", encoding="ascii")
        (target / "studio-runtime.json").write_text(json.dumps(runtime_spec), encoding="utf-8")
    assert (install / "versions" / version / NODE / "standalone" / "app.py").is_file()
    return install


def make_zip(install, version):
    stamp = json.loads((install / "portable/deployment.json").read_text(encoding="utf-8"))
    lite = stamp.get("studio_runtime") == "lite"
    variant = "-Lite" if lite else ""
    archive = install.parent / f"Unlimited-SVG-Studio-Windows{variant}-v{version}.zip"
    temporary = archive.with_suffix(".zip.part")
    try:
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED, compresslevel=1) as output:
            for path in sorted(install.rglob("*")):
                relative = path.relative_to(install)
                if lite and (relative.parts[:2] in {("runtime", "venv"), ("runtime", "python_embeded"), ("runtime", "wheels")}
                             or relative.name in {"studio-ready.json", "studio-install.lock"}):
                    continue
                if (path.is_file() and relative.parts[0] != "data" and "__pycache__" not in relative.parts
                        and path.suffix not in {".pyc", ".safetensors"}):
                    output.write(path, f"{install.name}/{relative.as_posix()}")
        temporary.replace(archive)
    finally:
        temporary.unlink(missing_ok=True)
    return archive


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--runtime", type=Path)
    parser.add_argument("--core-archive", type=Path, help="Local copy of the exact pinned GitHub source archive")
    parser.add_argument("--model-path", type=Path)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--public-key", required=True)
    parser.add_argument("--zip-only", action="store_true")
    parser.add_argument("--zip", action="store_true")
    args = parser.parse_args()
    output = args.output.resolve()
    if args.zip_only:
        install = output / "Unlimited-SVG-Studio"
        version = json.loads((install / "portable/deployment.json").read_text(encoding="utf-8"))["version"]
        print(make_zip(install, version))
    else:
        install = build(output, args.runtime.resolve() if args.runtime else None,
                        args.model_path.resolve() if args.model_path else None, args.repository, args.public_key, args.core_archive)
        print(install)
        if args.zip:
            version = json.loads((install / "portable/deployment.json").read_text(encoding="utf-8"))["version"]
            print(make_zip(install, version))


if __name__ == "__main__":
    main()
