"""Launcher: makes sure this machine's environment is ready before starting
the server (section 11.2). It is the recommended entry point: `run_server.py`
assumes the environment is already in place.

It first runs with any Python available on the system. It uses only the
standard library up to this point, because fastapi/uvicorn/etc. exist only
after they are ensured in the local virtual environment:

1. Does `%LOCALAPPDATA%\\GClaudeIndexer\\venv` exist? If not, it is created.
   If another Python minor version made it, it is removed (with the recorded
   hash) and created again.
2. Has the hash of `requirements.lock` changed since the last installation?
   If it has (or on the first run), installs the locked packages with pip
   and records the new hash.
3. Starts the server with the virtual environment's Python.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

# The project folder is synced by Google Drive: never write
# __pycache__ into it (section 11.1).
sys.dont_write_bytecode = True

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gclaude_indexer.paths import machine_local_folder, app_root  # noqa: E402
from gclaude_indexer.subprocess_utils import run_hidden  # noqa: E402

REQUIREMENTS_HASH_FILE_NAME = "requirements.sha256"
BUILD_LOCK_FILE_NAME = "requirements-build.lock"
# The same version `install.ps1` requires and `Indexer.bat` looks for.
REQUIRED_PYTHON = "3.14"


def _venv_python(venv_folder: Path) -> Path:
    if sys.platform == "win32":
        return venv_folder / "Scripts" / "python.exe"
    return venv_folder / "bin" / "python"


def _already_in_venv(venv_folder: Path) -> bool:
    try:
        return Path(sys.executable).resolve() == _venv_python(venv_folder).resolve()
    except OSError:
        return False


def _venv_python_version(venv_folder: Path) -> str | None:
    """`major.minor` of the Python that made the environment, or None when
    nothing in the folder can say it.

    `pyvenv.cfg` comes first: it still answers when the base Python was
    uninstalled and the environment's interpreter no longer starts.
    """
    try:
        lines = (venv_folder / "pyvenv.cfg").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    for line in lines:
        key, _, value = line.partition("=")
        # `version` is what the standard `venv` writes; `version_info` is
        # the spelling of `virtualenv`.
        match = re.match(r"\s*(\d+)\.(\d+)", value)
        if key.strip().lower() in ("version", "version_info") and match:
            return f"{match.group(1)}.{match.group(2)}"

    venv_python = _venv_python(venv_folder)
    if not venv_python.is_file():
        return None
    try:
        # `-I`: the answer must not depend on environment variables or on
        # a `sys.py` sitting in the current folder.
        result = run_hidden(
            [str(venv_python), "-I", "-c", "import sys; print('%d.%d' % sys.version_info[:2])"], timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    answer = (result.stdout or "").strip()
    return answer if result.returncode == 0 and re.fullmatch(r"\d+\.\d+", answer) else None


def _remove_tree(folder: Path) -> None:
    """Removes the folder, read-only files included: Windows refuses to
    delete a file with that attribute, and some packages install such files."""
    for root, _folders, files in os.walk(folder):
        for name in files:
            path = os.path.join(root, name)
            if not os.path.islink(path) and not os.access(path, os.W_OK):
                os.chmod(path, stat.S_IWRITE)
    shutil.rmtree(folder)


def _ensure_venv(venv_folder: Path, hash_path: Path) -> None:
    """Creates the environment when it is missing, and makes it again when
    another Python minor version made it (the same rule as `install.ps1`):
    its packages were built for that version, not for the required one."""
    this_python = "%d.%d" % sys.version_info[:2]
    if venv_folder.exists():
        found = _venv_python_version(venv_folder)
        if found == REQUIRED_PYTHON:
            return
        if this_python != REQUIRED_PYTHON:
            # Whatever is there, this Python is not the one to replace it:
            # a good environment must not be deleted to make a wrong one.
            raise RuntimeError(
                f"Python {REQUIRED_PYTHON} is required and this is Python {this_python}. "
                "Run install.ps1, which installs it and prepares the environment."
            )
        # A folder that cannot say its version is what an interrupted
        # removal leaves behind: it is not taken for a ready environment.
        print(
            f"[launcher] the virtual environment was made with {'Python ' + found if found else 'an unknown Python'}; "
            f"making it again with Python {this_python} ..."
        )
        try:
            # The hash goes first: if the folder is only partly removed, the
            # next run still installs everything instead of trusting it.
            hash_path.unlink(missing_ok=True)
            _remove_tree(venv_folder)
        except OSError as exc:
            raise RuntimeError(
                f"could not replace the virtual environment in {venv_folder} ({exc}). "
                "Close GClaude Indexer completely and run the launcher again."
            ) from exc
    if this_python != REQUIRED_PYTHON:
        raise RuntimeError(
            f"Python {REQUIRED_PYTHON} is required and this is Python {this_python}. "
            "Run install.ps1, which installs it and prepares the environment."
        )
    print(f"[launcher] creating the virtual environment in {venv_folder} ...")
    result = run_hidden([sys.executable, "-m", "venv", str(venv_folder)], timeout=300)
    if result.returncode != 0:
        raise RuntimeError(f"could not create the virtual environment: {result.stderr}")


def _file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _ensure_dependencies(venv_folder: Path, requirements_path: Path, hash_path: Path) -> bool:
    """Returns True if it installed or reinstalled anything."""
    current_hash = _file_hash(requirements_path)
    previous_hash = hash_path.read_text(encoding="utf-8").strip() if hash_path.exists() else None

    if current_hash == previous_hash:
        return False

    print("[launcher] requirements.lock changed (or this is the first run): installing the dependencies...")
    venv_python = _venv_python(venv_folder)
    # `--require-hashes`: pip refuses any package file whose checksum is not
    # in the lock.
    # Two steps: the build tools first, then the rest without build
    # isolation, or pip would fetch unchecked build tools of its own.
    pip = [str(venv_python), "-m", "pip", "install", "--require-hashes", "--disable-pip-version-check"]
    result = run_hidden(
        [*pip, "-r", str(requirements_path.with_name(BUILD_LOCK_FILE_NAME))], timeout=600,
    )
    if result.returncode == 0:
        result = run_hidden([*pip, "--no-build-isolation", "-r", str(requirements_path)], timeout=1800)
    if result.returncode != 0:
        raise RuntimeError(f"'pip install -r requirements.lock' failed:\n{result.stderr}")

    hash_path.parent.mkdir(parents=True, exist_ok=True)
    hash_path.write_text(current_hash, encoding="utf-8")
    print("[launcher] dependencies installed.")
    return True


def prepare_environment() -> Path:
    """Steps 1-2 of the list at the top. Returns the Python of the local venv, ready
    to run the server."""
    venv_folder = machine_local_folder() / "venv"
    hash_path = machine_local_folder() / REQUIREMENTS_HASH_FILE_NAME
    _ensure_venv(venv_folder, hash_path)

    requirements_path = app_root() / "requirements.lock"
    _ensure_dependencies(venv_folder, requirements_path, hash_path)

    # Tesseract, Ghostscript, Ollama and the sensor libraries are the job of
    # `install.ps1`, which `Indexer.bat` calls by itself when the environment
    # does not exist yet. This module does not install them on its own: a
    # second implementation in Python duplicates the work, nobody looks at
    # both, and it falls behind (running the Ghostscript installer with `/S`
    # and waiting 900 s for a window that waits for a click). One installer
    # only.
    return _venv_python(venv_folder)


def main() -> None:
    venv_folder = machine_local_folder() / "venv"

    if _already_in_venv(venv_folder):
        # Already running with the right Python (relaunched by the step below,
        # or called directly from inside the venv): start the server.
        from gclaude_indexer.web.app import start_server

        start_server()
        return

    venv_python = prepare_environment()
    print(f"[launcher] environment ready. Starting the server with {venv_python} ...")
    child_environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    subprocess.run([str(venv_python), str(Path(__file__).resolve())], shell=False, env=child_environment)


if __name__ == "__main__":
    main()
