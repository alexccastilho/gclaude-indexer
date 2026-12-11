# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""The OCR language data, installed without administrator rights.

`winget install UB-Mannheim.TesseractOCR` brings English only, and its data
folder (`C:\\Program Files\\Tesseract-OCR\\tessdata`) needs administrator
rights to write. Asking Windows for elevation to copy `por.traineddata`
there is not reliable: when that approval does not happen (refused, hidden
behind the setup window, timed out) the language is simply missing, and the
user is left to download it by hand, for something the program cannot work
without.

So the language data lives in this machine's own folder
(`%LOCALAPPDATA%\\GClaudeIndexer\\tessdata`), which never needs elevation:
the languages Tesseract already has are copied there, the missing ones are
downloaded from the pinned `tessdata_fast` commit with their SHA-256
checked, and **this process only** points Tesseract at that folder through
`TESSDATA_PREFIX`. Nothing machine-wide changes: other programs that use
Tesseract keep its own folder.

Tesseract's own folder is used as it is whenever it already has every
language needed — then nothing is copied, downloaded or redirected.

A data folder is only usable with its `configs/` too —
`tesseract … hocr txt` reads those names as config files — so the private
folder also receives `configs/` and `tessconfigs/` (copied, or the
essential ones written), and a folder without them is never "ready".
"""

from __future__ import annotations

import os
import shutil
import threading
from pathlib import Path

from . import components
from .paths import machine_local_folder

# Every language and script is in the components manifest
# (`manifests/tessdata_fast.json`, with its SHA-256), and the download goes
# through `components.py`. Only a pinned file is ever downloaded: the hash
# decides.
_lock = threading.Lock()


def private_folder() -> Path:
    return machine_local_folder() / "tessdata"


def wanted(ocr_language: str | None) -> list[str]:
    """Tesseract's own syntax: "por+eng" means both."""
    return [part.strip() for part in (ocr_language or "por").split("+") if part.strip()]


def _has(folder: Path | None, language: str) -> bool:
    return folder is not None and (folder / f"{language}.traineddata").is_file()


# The data folder is not only the `.traineddata` files. Tesseract reads the
# output format as a *configuration file*: `tesseract img out hocr txt` (what
# ocrmypdf runs) opens `TESSDATA_PREFIX/configs/hocr` and `.../configs/txt`.
# With a private folder that holds only the languages, Tesseract warns
# ("read_params_file: Can't open hocr"), produces only the `.txt`, and
# ocrmypdf breaks in `render_hocr_page` (exit code 15) on **every** scanned
# PDF page: in a large collection, several files are left unprepared and
# others partial, while JPG images pass because pytesseract asks for no
# config at all. With `configs/` in the folder, the same file exits with
# code 0.
_CONFIG_FOLDERS = ("configs", "tessconfigs")
# Official content (tessdata/configs of Tesseract itself), for a portable
# distribution that does not bring the folder: enough for hOCR, text, PDF
# and TSV, the formats ocrmypdf and pytesseract may ask for.
_MINIMAL_CONFIGS = {
    "hocr": "tessedit_create_hocr 1\n",
    "txt": "tessedit_create_txt 1\n",
    "pdf": "tessedit_create_pdf 1\n",
    "tsv": "tessedit_create_tsv 1\n",
}


def _has_configs(folder: Path | None) -> bool:
    return folder is not None and all((folder / "configs" / name).is_file() for name in ("hocr", "txt"))


def _ready(folder: Path | None, languages: list[str]) -> bool:
    """A folder Tesseract can be pointed at as it is: every language *and*
    the output configs ocrmypdf asks for."""
    return all(_has(folder, lang) for lang in languages) and _has_configs(folder)


def _complete_configs(private: Path, sources: tuple[Path | None, ...]) -> None:
    """Brings `configs/` and `tessconfigs/` into the private folder: copied
    from the first source that has them (Tesseract's own folder keeps ~25
    configs; all come, a user may ask for `tsv` or `pdf` elsewhere), and the
    four essential ones written when no source had them. Runs on every
    `ensure`, so a folder created by an older version without them is
    repaired on the first conversion after the update — nothing is
    overwritten."""
    for source in sources:
        if source is None or not source.is_dir() or source == private:
            continue
        for name in _CONFIG_FOLDERS:
            origin = source / name
            if not origin.is_dir():
                continue
            target_folder = private / name
            try:
                target_folder.mkdir(exist_ok=True)
            except OSError:
                continue
            for item in origin.iterdir():
                target = target_folder / item.name
                if item.is_file() and not target.exists():
                    try:
                        shutil.copy2(item, target)
                    except OSError:
                        pass
    configs = private / "configs"
    try:
        configs.mkdir(exist_ok=True)
    except OSError:
        return
    for name, content in _MINIMAL_CONFIGS.items():
        target = configs / name
        if not target.exists():
            try:
                target.write_text(content, encoding="ascii")
            except OSError:
                pass


def tesseract_folder(tesseract_path: str | None) -> Path | None:
    """Tesseract's own data folder, next to the executable."""
    if not tesseract_path:
        return None
    folder = Path(tesseract_path).resolve().parent / "tessdata"
    return folder if folder.is_dir() else None


def component_name(language: str) -> str:
    """The manifest name of a language or script ("por", "script/Latin")."""
    return f"tessdata/{language}"


def downloadable(language: str) -> bool:
    return components.get(component_name(language)) is not None


def _download(language: str, target: Path) -> bool:
    """Downloads one language through the components manager. `target` is
    where `ensure` expects it; the manifest destination is the same file
    (`tessdata/<language>.traineddata` in the private folder)."""
    status = components.ensure([component_name(language)])[component_name(language)]
    return status != components.STATUS_UNAVAILABLE and target.is_file()


def active_folder(tesseract_path: str | None) -> Path | None:
    """The folder Tesseract reads in this process: `TESSDATA_PREFIX` when
    set, its own folder otherwise."""
    current = os.environ.get("TESSDATA_PREFIX", "").strip()
    return Path(current) if current else tesseract_folder(tesseract_path)


def usable(ocr_language: str | None, tesseract_path: str | None) -> list[str]:
    """The languages of `ocr_language` Tesseract can read right now — what
    the conversion falls back to when `ensure` could not get them all."""
    folder = active_folder(tesseract_path)
    return [lang for lang in wanted(ocr_language) if _has(folder, lang)]


def present_models(tesseract_path: str | None) -> frozenset[str]:
    """The models Tesseract reads right now in this process ("eng", "osd",
    "script/Cyrillic"…): what the language detection can use without a
    download."""
    folder = active_folder(tesseract_path)
    if folder is None or not folder.is_dir():
        return frozenset()
    found = {item.stem for item in folder.glob("*.traineddata")}
    found |= {f"script/{item.stem}" for item in (folder / "script").glob("*.traineddata")}
    return frozenset(found)


def list_langs_output(tesseract_path: str, timeout: float) -> tuple[str, str]:
    """`tesseract --list-langs`, as `(stdout, stderr)`: the languages
    Tesseract itself reports, one per line after a heading. Raises what
    `run_hidden` raises; each caller reads the answer its own way."""
    from .subprocess_utils import run_hidden

    result = run_hidden([tesseract_path, "--list-langs"], timeout=timeout)
    return result.stdout or "", result.stderr or ""


def ensure(ocr_language: str | None, tesseract_path: str | None, download: bool = True) -> list[str]:
    """Makes every language of `ocr_language` readable by Tesseract in this
    process, and returns the ones still missing (empty: all set).

    In order: a `TESSDATA_PREFIX` the user set that is ready (languages and
    `configs/`) is left alone; Tesseract's own folder that is ready is used
    as it is; otherwise the private folder is completed (languages copied
    from Tesseract's own folder, downloaded when `download`; `configs/`
    copied or written) and this process points at it."""
    languages = wanted(ocr_language)
    with _lock:
        private = private_folder()
        current = os.environ.get("TESSDATA_PREFIX", "").strip()
        current_folder = Path(current) if current else None
        # The private folder itself is never "left alone": it is the one
        # this module owns, and the one that may still lack `configs/`.
        if current_folder is not None and current_folder != private and _ready(current_folder, languages):
            return []
        own = tesseract_folder(tesseract_path)
        if current_folder is None and own is not None and _ready(own, languages):
            return []

        try:
            private.mkdir(parents=True, exist_ok=True)
        except OSError:
            return [lang for lang in languages if not _has(own, lang)]
        # Everything Tesseract already knows comes along: pointing it at
        # this folder must not make it forget English or the orientation
        # model, nor a language the user added to its own folder.
        for source in (own, current_folder):
            if source is None or not source.is_dir() or source == private:
                continue
            for data in source.glob("*.traineddata"):
                target = private / data.name
                if not target.exists():
                    try:
                        shutil.copy2(data, target)
                    except OSError:
                        pass
        for lang in languages + ["osd"]:
            if not _has(private, lang) and download:
                _download(lang, private / f"{lang}.traineddata")
        _complete_configs(private, (own, current_folder))

        missing = [lang for lang in languages if not _has(private, lang)]
        if not missing and _has_configs(private):
            os.environ["TESSDATA_PREFIX"] = str(private)
        return missing


def ensure_in_background(ocr_language: str | None, tesseract_path: str | None) -> threading.Thread:
    """`ensure` without holding up the server's start (a download is ~2 MB
    per language, on a slow network that is seconds)."""
    thread = threading.Thread(
        target=lambda: ensure(ocr_language, tesseract_path), name="ocr-languages", daemon=True
    )
    thread.start()
    return thread
