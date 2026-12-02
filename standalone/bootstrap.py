"""Install the lightweight Studio against an existing Windows Python."""

import json
from pathlib import Path
import struct
import subprocess
import sys
import venv


ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "portable"))
from download import download, file_lock

PIP_FLAGS = ("--disable-pip-version-check", "--timeout", "60", "--retries", "3", "--only-binary", ":all:")


def install():
    if sys.platform != "win32" or struct.calcsize("P") != 8 or sys.version_info[:2] not in {(3, 12), (3, 13)}:
        raise RuntimeError("Use a 64-bit Python 3.12 or 3.13 installation on Windows. See README.md.")
    runtime = ROOT / "runtime"
    environment = runtime / "venv"
    python = environment / "Scripts" / "python.exe"
    receipt = runtime / "studio-ready.json"
    abi = f"{sys.version_info.major}{sys.version_info.minor}"
    cuda = json.loads((runtime / "windows-wheels.json").read_text(encoding="utf-8"))[abi]
    stamp = {"schema": 1, "python": abi, "cuda": cuda, "dependencies": (runtime / "requirements.txt").read_text(encoding="utf-8")}
    with file_lock(runtime / "studio-install.lock"):
        if python.is_file() and receipt.is_file() and json.loads(receipt.read_text(encoding="utf-8")) == stamp:
            print("Unlimited-SVG Studio dependencies are ready.", flush=True)
            return
        if not python.is_file():
            print("Creating the Studio virtual environment...", flush=True)
            venv.EnvBuilder(with_pip=True).create(environment)
        pip = [str(python), "-s", "-m", "pip", "install", *PIP_FLAGS, "--index-url", "https://pypi.org/simple"]
        print("Installing the NVIDIA CUDA build of PyTorch...", flush=True)
        wheels = [download(wheel["url"], runtime / "wheels" / wheel["name"], wheel["size"], wheel["sha256"],
                           workers=12, replace_invalid_cache=True) for wheel in cuda]
        print("Installing Studio dependencies...", flush=True)
        subprocess.run([*pip, *(str(wheel) for wheel in wheels), "-r", str(runtime / "requirements.txt")], check=True)
        version = json.loads((ROOT / "portable/deployment.json").read_text(encoding="utf-8"))["version"]
        payload = ROOT / "versions" / version / "UnlimitedSVGNative"
        check = ("import sys; sys.path[:0] = sys.argv[1:]; "
                 "from standalone.app import make_app; import torch; "
                 "print('CUDA detected:', torch.cuda.is_available())")
        subprocess.run([str(python), "-s", "-B", "-c", check, str(payload), str(runtime / "lib")], check=True)
        ready = receipt.with_suffix(".tmp")
        ready.write_text(json.dumps(stamp), encoding="utf-8")
        ready.replace(receipt)
        print("Unlimited-SVG Studio dependencies are ready.", flush=True)


if __name__ == "__main__":
    try:
        install()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"Unlimited-SVG Studio setup: {error}", file=sys.stderr)
        raise SystemExit(1) from None
