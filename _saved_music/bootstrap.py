"""Creates the plugin virtual environment and installs all dependencies.

Runs with any system Python 3.10+ (stdlib only). The plugin calls it as
``py -3.11 _saved_music/bootstrap.py`` when ``.venv`` is missing. It creates
``_saved_music/.venv``, then delegates to ``worker.py bootstrap`` which
installs the pip packages (yt-dlp, ytmusicapi, winrt, tinytag, yt-dlp-ejs,
Telethon) and downloads Node.js if it is not already available.
"""

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
VENV = HERE / ".venv"
VENV_PYTHON = VENV / "Scripts" / "python.exe"
VENV_PYTHONW = VENV / "Scripts" / "pythonw.exe"
WORKER = HERE / "worker.py"
STATE = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "AyuSavedMusic"
LOG_FILE = STATE / "bootstrap.log"


def log(message):
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as file:
            file.write("{0} {1}\n".format(time.strftime("%Y-%m-%d %H:%M:%S"), message))
    except OSError:
        pass


def is_supported_python(executable, prefix=()):
    try:
        result = subprocess.run(
            [*prefix, executable, "-c",
             "import sys; print(sys.version_info >= (3, 10) and sys.maxsize > 2**32)"],
            capture_output=True, text=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and result.stdout.strip() == "True"


def find_base_python():
    """Return the command prefix needed to run a Python 3.10+ x64 interpreter."""
    candidates = []
    if sys.version_info >= (3, 10) and sys.maxsize > 2**32:
        candidates.append([sys.executable])
    candidates += [
        ["py", "-3.11"],
        ["py", "-3"],
        [shutil.which("python") or "python"],
        ["python3"],
    ]
    for candidate in candidates:
        executable = candidate[-1]
        if not executable or (len(candidate) == 1 and not Path(executable).is_file()
                              and shutil.which(executable) is None):
            continue
        prefix = candidate[:-1] if len(candidate) > 1 else []
        if is_supported_python(executable, prefix):
            return candidate
    return None


def venv_ready():
    return VENV_PYTHON.is_file() and VENV_PYTHONW.is_file() and WORKER.is_file()


def create_venv(base):
    log("Creating virtual environment at {0} using {1}".format(VENV, base))
    command = [*base, "-m", "venv", str(VENV)]
    result = subprocess.run(
        command, capture_output=True, text=True, errors="replace", timeout=600,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode or not venv_ready():
        log("venv creation failed: {0}".format((result.stderr or result.stdout or "").strip()[-800:]))
        raise RuntimeError("Could not create the Python virtual environment.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--upgrade", action="store_true",
                        help="Upgrade pip packages to the newest allowed versions.")
    args = parser.parse_args()

    try:
        if not venv_ready():
            base = find_base_python()
            if base is None:
                raise RuntimeError(
                    "Python 3.10+ x64 (preferably 3.11) was not found. Install it from python.org "
                    "and run the plugin again.")
            if VENV.exists():
                shutil.rmtree(VENV, ignore_errors=True)
            create_venv(base)
        command = [str(VENV_PYTHON), str(WORKER), "bootstrap"]
        if args.upgrade:
            command.append("--upgrade")
        log("Running: {0}".format(" ".join(command)))
        result = subprocess.run(
            command, capture_output=True, text=True, errors="replace", timeout=1200,
            cwd=str(HERE),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        if result.returncode:
            detail = (result.stderr or result.stdout or "").strip().splitlines()
            log("bootstrap failed: {0}".format(" | ".join(detail[-5:])))
            print("Dependency installation failed: {0}".format(
                " | ".join(detail[-3:]) or "see bootstrap.log"))
            return 1
        log("bootstrap completed successfully")
        print("Dependencies are installed.")
        return 0
    except Exception as error:
        log("bootstrap error: {0}".format(error))
        print(str(error))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
