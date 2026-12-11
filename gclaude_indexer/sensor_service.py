# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""The elevated sensor helper.

CPU temperature and power draw are the one thing in this system that
cannot be read without administrator rights: LibreHardwareMonitor loads a
kernel driver to talk to the chip, and without ring 0 every CPU sensor
comes back 0.0 (see `sensors.py`). GPU sensors need none of that and are
read normally either way.

**Elevation is an option here, never a requirement.** `Indexer.bat` and
`Indexer.vbs` start exactly as they always did, unprivileged; the user who
wants the CPU sensor opts in through a second desktop shortcut, and pays
one UAC prompt at startup for it.

What gets elevated is the narrow part. This module is a whole process
whose entire job is: read five numbers, write them to a file, sleep,
repeat. The server, uvicorn, every document parser, Ghostscript, Tesseract,
the Ollama client and every file the user indexes stay on an ordinary
token. Relaunching the *server* elevated would have been three lines of
batch file and would have put all of that on an administrator token in
order to read a thermometer — on a program whose day job is opening
untrusted documents. `install.ps1` already refuses the same trade for the
same reason: it elevates the two operations that need `C:\\Program Files`,
not the whole installation, so the venv and the shortcut are not left
owned by a token the user cannot manage.

Lifetime is bound to the server's, not to a timeout: the helper is given
the server's PID, opens a handle to that exact process, and waits on it.
When the server exits — cleanly or not — the wait completes, the helper
deletes its snapshot and exits. No orphaned administrator process outlives
the window that asked for it, and a recycled PID cannot fool it, because
the handle refers to a process instance and not to a number.

Nothing here parses input from a lower-privileged process. The only thing
this process reads from outside is its own command line, written by the
server that spawned it; the snapshot file is write-only from this side.
That is the direction that matters: data flows down from the elevated
process to the unprivileged one, never up.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import sys
from pathlib import Path

from . import paths, sensors
from .paths import machine_local_folder

# Set by `Indexer.bat --cpu-sensor` (which the "GClaude Indexer (CPU
# sensor)" desktop shortcut passes through `Indexer.vbs`). Its absence is
# the default, and the default is no elevation at all.
ELEVATION_REQUEST_ENV = "GCLAUDE_INDEXER_CPU_SENSOR"

# Spelled out rather than taken from `__name__`: under `python -m ...` this
# module *is* `__main__`, and a helper that respawned itself as `-m
# __main__` would fail in a way that only shows up in production.
MODULE_NAME = "gclaude_indexer.sensor_service"

# How often the helper republishes. Matches the Run screen's own 2s polling
# and `resources.ContinuousSampler`'s collection pace — reading faster would
# only spin the kernel driver for values nobody looks at.
POLL_INTERVAL_S = 2.0

# `Start-Process -Verb RunAs` equivalent, in the terms `ShellExecuteW` uses.
_SW_HIDE = 0
_SE_ERR_ACCESSDENIED = 5
_SHELL_EXECUTE_SUCCESS_FLOOR = 32

# `OpenProcess`/`WaitForSingleObject` constants (winnt.h / synchapi.h).
_SYNCHRONIZE = 0x00100000
_WAIT_OBJECT_0 = 0x00000000
_WAIT_TIMEOUT = 0x00000102


def elevation_requested(environment: dict | None = None) -> bool:
    """Whether this run was started by the CPU-sensor shortcut.

    Anything other than the exact opt-in values is treated as "no": the
    fail-safe direction for a switch whose only effect is to ask for
    administrator rights.
    """
    source = os.environ if environment is None else environment
    return str(source.get(ELEVATION_REQUEST_ENV, "")).strip().lower() in {"1", "true", "yes", "on"}


# Where the helper is run from, and why it is not the project folder.
#
# The project lives in a Google Drive folder, which Drive for Desktop
# mounts as a virtual drive (`H:` on the machine this was found on). That
# mount belongs to the *logged-on user's session token*. An elevated
# process runs under the administrator half of the same account's split
# token, and Windows does not carry drive mappings across that boundary —
# so `H:\...` simply does not exist for the elevated child. `python -m
# gclaude_indexer.sensor_service` with a working directory on `H:` fails
# with "No module named gclaude_indexer" before it executes a line of ours,
# and because the helper is started with `pythonw.exe` and `SW_HIDE` there
# is no console for that message to appear on: the CPU sensors just stay
# empty, exactly as if nothing had been installed.
#
# So the modules the helper actually needs are copied to a real local
# drive and it runs from that copy. Copies, not a rewrite: the elevated
# reading must stay the same code as the unprivileged one, or the two
# quietly drift apart.
HELPER_MODULES = (
    "__init__.py", "paths.py", "sensors.py", "sensor_service.py",
    # `sensors.py` imports it in the elevated process; left out,
    # the import fails there in silence and the fans stay empty.
    "dell_thermal.py",
)

# Why the helper could not be started, for the About screen to show. The
# server writes it; nothing reads it back into a decision.
LAUNCH_STATUS_FILE_NAME = "sensor_helper_status.txt"


# The helper runs as administrator, so nothing it loads may be a file an
# ordinary program of the same user can change. Everything it needs (the
# interpreter, the standard library, pythonnet, the sensor libraries and
# its own five modules) is copied by the installer, in one administrator
# step, into a folder under `Program Files`, where only administrators
# write. The helper is started from there, in Python's isolated mode, and
# from nowhere else: a machine without that folder has no CPU reading
# until the installer is run again, instead of an administrator process
# fed from a folder anyone can write to.
#
# What this does not cover: the program that asks Windows for the
# administrator prompt is still an ordinary one.
PROTECTED_FOLDER_PARTS = ("GClaudeIndexer", "sensor")
# Layout of the protected folder, written once here: the interpreter and
# its `._pth` at the top, then one folder each for what the installer
# brings from elsewhere.
RUNTIME_APP_FOLDER = "app"
RUNTIME_LIB_FOLDER = "lib"
RUNTIME_PACKAGES_FOLDER = "site-packages"
RUNTIME_DIGEST_FILE_NAME = "runtime.sha256"
# The distributions the helper imports, with what they import in turn.
RUNTIME_DISTRIBUTIONS = ("pythonnet", "clr-loader", "cffi", "pycparser")
# Parts of the standard library the helper never touches; left out of the
# copy to keep it small.
_STDLIB_LEFT_OUT = (
    "site-packages", "test", "idlelib", "tkinter", "turtledemo", "ensurepip", "venv", "lib2to3", "__pycache__",
)


def protected_runtime_folder() -> Path:
    """The administrator-only folder the elevated helper runs from."""
    base = os.environ.get("ProgramW6432") or os.environ.get("ProgramFiles") or r"C:\Program Files"
    return Path(base).joinpath(*PROTECTED_FOLDER_PARTS)


def protected_runtime_python(folder: Path | None = None) -> Path | None:
    """The windowless interpreter of the protected folder, or `None` when
    the installer has not put the runtime there."""
    root = Path(folder) if folder is not None else protected_runtime_folder()
    python = root / "pythonw.exe"
    if python.is_file() and (root / RUNTIME_APP_FOLDER / "gclaude_indexer" / "sensor_service.py").is_file():
        return python
    return None


def _copy_tree(source: Path, destination: Path, left_out: tuple[str, ...] = ()) -> None:
    shutil.copytree(
        source, destination, dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", *left_out),
    )


def _copy_distribution(name: str, destination: Path) -> None:
    """The files one installed distribution owns, by its own record."""
    from importlib import metadata

    distribution = metadata.distribution(name)
    for entry in distribution.files or ():
        parts = Path(str(entry)).parts
        if ".." in parts or "__pycache__" in parts or str(entry).endswith(".pyc"):
            continue  # scripts outside site-packages, and caches
        source = Path(distribution.locate_file(entry))
        if source.is_file():
            target = destination.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)


def _digest_of_tree(root: Path) -> str:
    """One checksum for every file under `root`, names included."""
    import hashlib

    total = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file() and p.name != RUNTIME_DIGEST_FILE_NAME):
        total.update(path.relative_to(root).as_posix().encode("utf-8"))
        total.update(b"\0")
        total.update(hashlib.sha256(path.read_bytes()).digest())
    return total.hexdigest()


def stage_protected_runtime(destination: Path) -> str:
    """Builds in `destination` the exact content of the protected folder,
    for the installer to copy there as administrator. Returns its checksum,
    also written inside (`runtime.sha256`), which is how the installer
    knows whether the folder already holds this content.

    Run by the installer with the program's own Python: the interpreter
    and standard library come from the Python that environment was made
    from, the packages from the environment, the sensor libraries from the
    machine's local folder."""
    root = Path(destination)
    if root.exists():
        # Only an earlier staging of this same function is ever replaced.
        if any(root.iterdir()) and not (root / RUNTIME_DIGEST_FILE_NAME).is_file():
            raise OSError(f"{root} is not an earlier staging of the sensor runtime")
        shutil.rmtree(root)
    root.mkdir(parents=True)

    base = Path(sys.base_prefix)
    copied = [shutil.copy2(item, root / item.name) for item in base.iterdir()
              if item.is_file() and item.suffix.lower() in {".exe", ".dll"}]
    if not copied or not (root / "pythonw.exe").is_file():
        raise OSError(f"no interpreter to copy in {base}")
    _copy_tree(base / "DLLs", root / "DLLs")
    _copy_tree(base / "Lib", root / "Lib", _STDLIB_LEFT_OUT)

    packages = root / RUNTIME_PACKAGES_FOLDER
    packages.mkdir()
    for name in RUNTIME_DISTRIBUTIONS:
        _copy_distribution(name, packages)

    package = root / RUNTIME_APP_FOLDER / "gclaude_indexer"
    package.mkdir(parents=True)
    source_package = Path(__file__).resolve().parent
    for module_name in HELPER_MODULES:
        shutil.copy2(source_package / module_name, package / module_name)

    libraries = root / RUNTIME_APP_FOLDER / RUNTIME_LIB_FOLDER
    libraries.mkdir()
    local_libraries = machine_local_folder() / "lib"
    if local_libraries.is_dir():
        for library in local_libraries.glob("*.dll"):
            shutil.copy2(library, libraries / library.name)

    # A `._pth` beside the interpreter is the whole of its search path:
    # no environment variable, no user folder, no current directory.
    version = f"python{sys.version_info.major}{sys.version_info.minor}"
    (root / f"{version}._pth").write_text(
        "\n".join(["Lib", "DLLs", RUNTIME_PACKAGES_FOLDER, RUNTIME_APP_FOLDER, ""]), encoding="ascii",
    )

    digest = _digest_of_tree(root)
    (root / RUNTIME_DIGEST_FILE_NAME).write_text(digest, encoding="ascii")
    return digest


def write_launch_status(outcome: str) -> None:
    """Records the helper's launch outcome where the About screen can read
    it. Never raises — a diagnostic that breaks the startup it describes is
    worse than no diagnostic."""
    try:
        path = machine_local_folder() / LAUNCH_STATUS_FILE_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(outcome, encoding="utf-8")
    except OSError:
        pass


def clear_launch_status() -> None:
    """Forgets the previous run's outcome.

    The file is written by the server that asked for the helper and never
    removed by anyone else, so without this it could still say `started`
    from a session that ended hours before, and
    `sensors.unavailable_reason()` would tell the Run screen of a server
    that asked for nothing that "the reader did not answer". Called once at
    startup, by the server that is
    about to own the status; never raises, like its siblings.
    """
    try:
        (machine_local_folder() / LAUNCH_STATUS_FILE_NAME).unlink(missing_ok=True)
    except OSError:
        pass


def read_launch_status() -> str | None:
    """The last recorded launch outcome, or `None`."""
    try:
        text = (machine_local_folder() / LAUNCH_STATUS_FILE_NAME).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return text or None


def helper_command(parent_pid: int, executable: str | None = None) -> tuple[str, list[str]]:
    """`(program, arguments)` for the elevated child.

    `-B` is passed explicitly rather than relying on
    `PYTHONDONTWRITEBYTECODE`: the elevated process is created by the
    Windows AppInfo service and its environment is not this process's to
    guarantee, while the project folder is synced by Google Drive and must
    never receive a `__pycache__` (section 11.1) — least of all one written
    by an administrator token.
    """
    program = executable or str(protected_runtime_folder() / "pythonw.exe")
    return program, [
        # Isolated: no `PYTHON*` variable, no user folder and no current
        # directory can add to what the administrator process imports.
        "-I",
        "-B",
        "-m",
        MODULE_NAME,
        "--parent-pid",
        str(int(parent_pid)),
        # The server's own local folder, not the child's idea of it. If the
        # user is a standard account and elevates with a *different*
        # administrator's credentials, `%LOCALAPPDATA%` in the child points
        # at that other profile — the helper would faithfully publish its
        # reading into a folder this server never reads, and the screen
        # would stay empty with nothing visibly wrong.
        "--local-folder",
        str(machine_local_folder()),
    ]


def _shell_execute_runas(program: str, arguments: str, working_directory: str) -> int:
    """`ShellExecuteW` with the `runas` verb — the UAC prompt.

    Isolated in its own function so the tests can substitute it: there is
    no way to exercise a refusal for real on a machine whose
    `ConsentPromptBehaviorAdmin` is 0.
    """
    shell_execute = ctypes.windll.shell32.ShellExecuteW
    shell_execute.restype = ctypes.c_void_p
    result = shell_execute(None, "runas", program, arguments, working_directory, _SW_HIDE)
    return int(result or 0)


def server_listening(host: str, port: int) -> bool:
    """`True` when something already answers on that address.

    A connect, not a bind attempt: binding to find out would take the port
    for an instant and race with the server being asked about.
    """
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        return probe.connect_ex((host, port)) == 0


def pid_listening_on(port: int) -> int | None:
    """Which process holds that port, or `None` when it cannot be told.

    Here, and not with the web server, because this exists for one reason:
    the helper outlives exactly one process — the one whose handle it waits
    on — and when the system is already open, that process is the server
    already running, not the short-lived one asking on its behalf.
    """
    try:
        import psutil

        for connection in psutil.net_connections(kind="tcp"):
            if (
                connection.laddr
                and connection.laddr.port == port
                and connection.status == psutil.CONN_LISTEN
                and connection.pid
            ):
                return int(connection.pid)
    except Exception:
        # psutil refuses to enumerate other users' sockets on some
        # machines. Not knowing is an answer the caller handles.
        return None
    return None


def start_elevated_helper(parent_pid: int | None = None) -> str:
    """Asks for the elevated helper, if this run asked for it.

    Returns what happened, as a code for the caller to log — never raises,
    and never blocks: the server carries on either way.

    * `not_requested` — the ordinary launcher. Nothing was asked of anyone.
    * `already_elevated` — the whole system is already running as
      administrator, so `sensors.py` reads the CPU in-process and a helper
      would be a second reader of the same driver for nothing.
    * `started` — the helper is coming up.
    * `refused` — the user said No to the UAC prompt, or policy forbids it.
      **This is a decision, not a failure.** The system goes on exactly as
      the unprivileged launcher would: the Run screen shows GPU data, shows
      "not measured" for the CPU sensors, and shows the same note it always
      shows. No dialog, no traceback, nothing in the user's face.
    * `unavailable` — not Windows, or `ShellExecuteW` failed for some other
      reason. Degrades identically to `refused`.
    """
    if not elevation_requested():
        return "not_requested"
    return _launch(parent_pid)


def request_helper_now(parent_pid: int) -> str:
    """The same helper, asked for by the button on the Run screen.

    Does not look at `GCLAUDE_INDEXER_CPU_SENSOR` on purpose: that flag is
    the *shortcut's* decision, taken once at startup; this is the *user's*
    decision, taken now, by a click on a page only they can see. The two
    paths share `_launch` so the outcome codes, the status file and the
    staging of the helper's modules are one thing, not two. The only
    caller is a route that the web layer guards with four checks (see
    `web/routes_run.py:request_sensor_elevation`); nothing else may call this.
    """
    return _launch(parent_pid)


def _launch(parent_pid: int | None) -> str:
    if sys.platform != "win32":
        write_launch_status("unavailable")
        return "unavailable"
    try:
        if sensors._is_admin():
            write_launch_status("already_elevated")
            return "already_elevated"
    except Exception:
        pass
    # A live helper is already publishing readings (`read_snapshot` only
    # returns recent ones). Without this check, opening the shortcut again
    # with the system open would ask for another one: two readers of the
    # same driver and a UAC prompt for nothing.
    try:
        if sensors.read_snapshot() is not None:
            return "already_running"
    except Exception:
        pass

    # Only from the protected folder. Without it there is no fallback to a
    # copy an ordinary program could have changed: no reading, and the
    # screen says to run the installer again.
    python = protected_runtime_python()
    if python is None:
        write_launch_status("not_installed")
        return "unavailable"

    program, arguments = helper_command(parent_pid if parent_pid is not None else os.getpid(), str(python))
    quoted = " ".join(f'"{argument}"' if " " in argument else argument for argument in arguments)
    working_directory = str(python.parent)

    try:
        result = _shell_execute_runas(program, quoted, working_directory)
    except Exception:
        write_launch_status("unavailable")
        return "unavailable"

    if result > _SHELL_EXECUTE_SUCCESS_FLOOR:
        write_launch_status("started")
        return "started"
    if result == _SE_ERR_ACCESSDENIED:
        write_launch_status("refused")
        return "refused"
    write_launch_status("unavailable")
    return "unavailable"


def _open_parent_handle(parent_pid: int):
    """A handle to wait on the server process, or `None` if it is gone.

    `SYNCHRONIZE` only — the helper never reads, writes or terminates the
    server, it just waits for it to end.
    """
    open_process = ctypes.windll.kernel32.OpenProcess
    open_process.restype = ctypes.c_void_p
    handle = open_process(_SYNCHRONIZE, False, int(parent_pid))
    return handle or None


def _wait_for_parent(handle, timeout_ms: int) -> bool:
    """Sleeps up to `timeout_ms`. `True` when the server has exited.

    The sleep and the liveness check are the same call on purpose: a helper
    that slept and then polled would keep a stale reading published for up
    to one interval after the server was gone.
    """
    wait = ctypes.windll.kernel32.WaitForSingleObject
    wait.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    wait.restype = ctypes.c_uint32
    return wait(handle, timeout_ms) == _WAIT_OBJECT_0


def _close_handle(handle) -> None:
    close = ctypes.windll.kernel32.CloseHandle
    close.argtypes = [ctypes.c_void_p]
    close(handle)


def run_helper(parent_pid: int, interval_s: float = POLL_INTERVAL_S, max_cycles: int | None = None) -> str:
    """The helper's whole life. Returns why it stopped.

    `max_cycles` exists for the tests; in production the loop ends only
    when the server it serves does.
    """
    handle = _open_parent_handle(parent_pid)
    if handle is None:
        # The server died between spawning us and our getting here. Nothing
        # to serve; do not publish a reading nobody will read.
        return "parent_gone"

    cycles = 0
    try:
        while True:
            try:
                sensors.write_snapshot(sensors.read_sensors())
            except OSError:
                # A transient failure writing the snapshot (the folder
                # momentarily locked, disk full) is not a reason to abandon
                # the run: the reading simply goes stale and the screen
                # falls back, and the next cycle may well succeed.
                pass

            cycles += 1
            if max_cycles is not None and cycles >= max_cycles:
                return "max_cycles"
            if _wait_for_parent(handle, int(interval_s * 1000)):
                return "parent_exited"
    finally:
        sensors.clear_snapshot()
        _close_handle(handle)


def main(argv: list[str] | None = None) -> int:
    """`python -B -m gclaude_indexer.sensor_service --parent-pid N`."""
    import argparse

    parser = argparse.ArgumentParser(description="Elevated CPU sensor reader for GClaude Indexer.")
    parser.add_argument(
        "--parent-pid",
        type=int,
        required=True,
        help="PID of the server process to serve; the helper exits when it does.",
    )
    parser.add_argument("--interval", type=float, default=POLL_INTERVAL_S)
    parser.add_argument(
        "--local-folder",
        default="",
        help="Folder to publish the snapshot into; the server's own, so a different administrator "
             "profile cannot send the reading somewhere the server never reads.",
    )
    arguments = parser.parse_args(argv)

    if arguments.local_folder:
        # Set before the first `sensors` call: `machine_local_folder()`
        # reads it on every call, and both the DLL path and the snapshot
        # path go through it.
        os.environ[paths.LOCAL_FOLDER_ENV] = arguments.local_folder
    # The local folder is only where the reading is published. The sensor
    # libraries this administrator process loads are the ones beside it, in
    # the protected folder; an empty folder there means no reading, never a
    # library taken from somewhere an ordinary program can write.
    sensors.set_library_folder(Path(__file__).resolve().parents[1] / RUNTIME_LIB_FOLDER)

    run_helper(arguments.parent_pid, interval_s=arguments.interval)
    return 0


if __name__ == "__main__":
    sys.exit(main())
