# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Legacy formats (`.doc .ppt .wpd .wps .pub .vsd`…) through LibreOffice.

No Python library reads these formats; LibreOffice does. It is a component
downloaded on demand (`components`, name `libreoffice`), only when the
collection has one of these files, and it converts each one to PDF: from
there on it is the PDF path (native text, OCR of the pages without text).

How the conversion is done:
- `soffice --headless --convert-to pdf`, an argument list, no shell and no
  window;
- a temporary profile for that run only (`-env:UserInstallation`): never
  the user's profile, never one left over from a run that hung;
- the file is copied to a simple name inside a temporary folder
  (LibreOffice chokes on some paths and Google Drive may be holding the
  original); spaces and accents of the source path never reach it;
- the profile is created already locked down (`registrymodifications.xcu`,
  see `PROFILE_LOCKDOWN`): macros off, external links, fields and charts not
  updated on open, links from an untrusted origin blocked and LibreOffice's
  own update check off. This closes the most common ways for a third-party
  document to read local files or make the computer reach the network, but
  it is not a guarantee that LibreOffice never fetches anything (the same
  that SECURITY.md promises: macros, links and updater off); LibreOffice is
  still isolated from the user's profile;
- one conversion at a time in this process (each `soffice` loads hundreds
  of megabytes, and two on the same installation profile trip over each
  other);
- a time limit per file; past it, the whole process tree is killed
  (`soffice.exe` is only a launcher for `soffice.bin`).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

from . import components
from .subprocess_utils import kill_tree, popen_hidden

COMPONENT_NAME = "libreoffice"
# Where the executable sits inside the extracted component.
SOFFICE_RELATIVE = "program/soffice.exe"
CONVERT_TIMEOUT_S = 120

_STANDARD_LOCATIONS = (
    "ProgramFiles", "ProgramFiles(x86)",
)

# A LibreOffice already installed on the machine is only good if it is this
# version or newer (the earlier ones have import filters with security flaws
# fixed later); below that, or with no readable version, the downloaded
# component is the only one accepted. The component, when it exists, always
# comes first.
MIN_SYSTEM_VERSION = (7, 6)

# (configuration path, name, type, value): goes into the profile of each
# run before `soffice` opens. Only keys that exist in LibreOffice's schema
# (checked in `share/registry/main.xcd` of 26.2).
PROFILE_LOCKDOWN: tuple[tuple[str, str, str, str], ...] = (
    # Never update links, fields and charts when the document opens
    # (Calc/Writer: 2 = never).
    ("/org.openoffice.Office.Calc/Content/Update", "Link", "int", "2"),
    ("/org.openoffice.Office.Writer/Content/Update", "Link", "int", "2"),
    ("/org.openoffice.Office.Writer/Content/Update", "Field", "boolean", "false"),
    ("/org.openoffice.Office.Writer/Content/Update", "Chart", "boolean", "false"),
    # Macros: "very high" level and execution off.
    ("/org.openoffice.Office.Common/Security/Scripting", "MacroSecurityLevel", "int", "3"),
    ("/org.openoffice.Office.Common/Security/Scripting", "DisableMacrosExecution", "boolean", "true"),
    # Links that come from another document or from outside are not followed.
    ("/org.openoffice.Office.Common/Security/Scripting", "BlockUntrustedRefererLinks", "boolean", "true"),
    ("/org.openoffice.Office.Common/Security/Scripting", "CheckDocumentEvents", "boolean", "true"),
    # No update check of LibreOffice itself over the network.
    ("/org.openoffice.Office.Update/Update", "Enabled", "boolean", "false"),
)

_lock = threading.Lock()


class LegacyOfficeError(Exception):
    """Failure converting. The message carries no document content."""


def soffice_path() -> Path | None:
    """The `soffice` that exists now: the one of the downloaded component,
    otherwise a LibreOffice already installed on the machine (the default
    folder of their installer). `None` when neither exists."""
    folder = components.path_of(COMPONENT_NAME)
    if folder is not None:
        candidate = folder / SOFFICE_RELATIVE
        if candidate.is_file():
            return candidate
    for variable in _STANDARD_LOCATIONS:
        base = os.environ.get(variable)
        if not base:
            continue
        candidate = Path(base) / "LibreOffice" / "program" / "soffice.exe"
        if candidate.is_file():
            version = _version_of(candidate)
            if version is not None and version >= MIN_SYSTEM_VERSION:
                return candidate
    return None


def _version_of(soffice: Path) -> tuple[int, int] | None:
    """`(major, minor)` read from the `bootstrap.ini` next to `soffice`
    (`ProductKey=LibreOffice 26.2`). `None` if unreadable."""
    import re

    try:
        text = (soffice.parent / "bootstrap.ini").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    found = re.search(r"^ProductKey\s*=\s*LibreOffice\s+(\d+)\.(\d+)", text, re.MULTILINE | re.IGNORECASE)
    return (int(found.group(1)), int(found.group(2))) if found else None


def write_profile(profile: Path) -> Path:
    """Writes the locked-down `registrymodifications.xcu` in `<profile>/user/`,
    where LibreOffice reads it when it creates the profile. Returns the path."""
    from xml.sax.saxutils import quoteattr

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<oor:items xmlns:oor="http://openoffice.org/2001/registry"'
        ' xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">',
    ]
    for path, name, kind, value in PROFILE_LOCKDOWN:
        lines.append(
            f'<item oor:path={quoteattr(path)}><prop oor:name={quoteattr(name)} oor:op="fuse">'
            f"<value>{value}</value></prop></item>"
        )
    lines.append("</oor:items>")
    target = profile / "user" / "registrymodifications.xcu"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def ensure_available(should_stop=None, on_download=None) -> Path | None:
    """The `soffice`, downloading the component if it is missing. `None` when
    that was not possible (no network, download refused, Stop in the middle
    of the download): the caller leaves the file pending. `should_stop` and
    `on_download` go to `components.ensure`."""
    found = soffice_path()
    if found is not None:
        return found
    components.ensure([COMPONENT_NAME], should_stop=should_stop, on_download=on_download)
    return soffice_path()


# --- process -----------------------------------------------------------------


def _popen(command: list[str], env: dict) -> subprocess.Popen:
    """The only place that creates the process (the test suite swaps it for a fake)."""
    return popen_hidden(
        command, new_session=True, env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _command(soffice: Path, profile: Path, outdir: Path, source: Path) -> list[str]:
    return [
        str(soffice), "--headless", "--norestore", "--nolockcheck", "--nodefault", "--nologo",
        f"-env:UserInstallation={profile.resolve().as_uri()}",
        "--convert-to", "pdf", "--outdir", str(outdir), str(source),
    ]


def convert_to_pdf_bytes(source: Path, soffice: Path, timeout: float = CONVERT_TIMEOUT_S) -> bytes:
    """The document as PDF. Raises `LegacyOfficeError` (time limit, a file
    LibreOffice cannot open, output that is not a PDF)."""
    with _lock, tempfile.TemporaryDirectory(prefix="gclaude-lo-", ignore_cleanup_errors=True) as work:
        work_path = Path(work)
        profile = work_path / "perfil"
        outdir = work_path / "saida"
        indir = work_path / "entrada"
        for folder in (profile, outdir, indir):
            folder.mkdir()
        # Before `soffice` opens: it reads these keys when it creates the profile.
        write_profile(profile)
        # A simple name, keeping only the extension: LibreOffice picks the
        # import filter by it.
        copy = indir / ("documento" + source.suffix.lower())
        try:
            shutil.copyfile(source, copy)
        except OSError as exc:
            raise LegacyOfficeError(f"não foi possível ler o arquivo: {exc.strerror or 'erro de leitura'}") from exc

        try:
            process = _popen(_command(soffice, profile, outdir, copy), dict(os.environ))
        except OSError as exc:
            raise LegacyOfficeError(f"não foi possível iniciar o LibreOffice: {exc.strerror or 'erro'}") from exc
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_tree(process)
            raise LegacyOfficeError(
                f"o LibreOffice passou de {int(timeout)} s e foi encerrado (arquivo travado, protegido ou corrompido)"
            ) from None
        except BaseException:
            kill_tree(process)
            raise

        produced = outdir / (copy.stem + ".pdf")
        if code != 0 or not produced.is_file():
            raise LegacyOfficeError("o LibreOffice não conseguiu converter o arquivo (protegido por senha ou corrompido)")
        data = produced.read_bytes()
        if not data.startswith(b"%PDF"):
            raise LegacyOfficeError("o LibreOffice não produziu um PDF")
        return data
