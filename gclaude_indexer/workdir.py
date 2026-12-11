# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Where a project's intermediate files live.

`converted/` (the OCR'd PDFs and each file's extracted text) and `blocks/`
(the slices of large PDFs) do not sit in the output folder. That folder is
normally inside Google Drive, and Drive creates files almost one at a time:
measured on a large collection, ~800 ms to write each small `.txt`, against
0.3 ms on the local disk. The whole conversion of a hundred thousand HTML
files would wait on it with the CPU idle.

They go to a per-machine work folder,
`%LOCALAPPDATA%\\GClaudeIndexer\\work\\<key>\\`, where `<key>` is derived
from the output folder's path. Nothing the user takes away from a project
needs them: the pages and the full-text search are in `project.db`, the
indexes are `.md` files in the output folder, and the windows the Claude
Code engine reads stay there too. On another computer a file whose
intermediate is missing is simply converted again when it is needed.

A project may hold its intermediates in the output folder; `intermediate_path` still finds them there, so nothing is redone.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Iterable
from pathlib import Path, PurePosixPath

from .file_types import PDF_CATEGORY, READ_AS_PDF_CATEGORIES, SIGNED_CATEGORY, TEXT_CATEGORY, category_of_extension
from .paths import folder_spelling_key, machine_local_folder

# The basic extensions: their intermediate text is
# still `<name>.txt`, so that the conversion of existing projects is not
# redone. Every newer extension gets `<name>.<ext>.txt`: `Planilha.xls` and
# `Planilha.xlsx`, `IMG_1.HEIC` and `IMG_1.JPG` must not compete for the
# same file.
_ORIGINAL_EXTENSIONS = frozenset({
    "docx", "xlsx", "pptx", "jpg", "jpeg", "png", "tif", "tiff", "bmp", "gif", "webp",
    "txt", "md", "log", "csv", "html", "htm", "xhtml", "xht", "shtml", "mht", "mhtml", "xml", "json",
    "eml", "msg",
})

# Page separator in the intermediate text of a document with one page per
# message, attachment or media segment (`.mbox`, `.pst`, audio and video:
# `file_types.CategoryTraits.page_per_message`), written by
# `light_formats.extract_text_mbox` and `resumable.PageWriter` and read by
# `light_formats.iter_pages`. The form feed does not appear in real e-mail;
# it is removed from the body, to be safe.
PAGE_SEPARATOR = "\n\x0c\n"

WORK_FOLDER_NAME = "work"
ORIGIN_FILE_NAME = "origin.txt"

# Subfolders of the work folder (and of the output folder).
CONVERTED_FOLDER = "converted"
BLOCKS_FOLDER = "blocks"
INTERMEDIATE_FOLDERS: tuple[str, ...] = (CONVERTED_FOLDER, BLOCKS_FOLDER)

# Inside `converted/`, the folder of one document: `<document>/anexos`
# (attachments of a `.pst`/`.ost`) and `<document>/midia` (audio segments).
ATTACHMENTS_FOLDER = "anexos"
MEDIA_FOLDER = "midia"


def work_folder(output_folder: str | Path) -> Path:
    """The local folder holding this project's intermediates.

    Keyed by the output folder's path, not by the project's id in the
    catalog: the id is per machine, the path is what identifies the
    project's files. `origin.txt` inside says which project it belongs to,
    for whoever opens the folder by hand."""
    # The spelling, unresolved: it is what has always named these folders.
    normalized = folder_spelling_key(output_folder)
    key = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    name = Path(normalized).name or "project"
    safe = "".join(c if c.isalnum() or c in "-_ " else "_" for c in name).strip() or "project"
    return work_root() / f"{safe[:40]}-{key}"


WORK_FOLDER_ENV = "GCLAUDE_INDEXER_WORK_FOLDER"


def work_root() -> Path:
    r"""`%LOCALAPPDATA%\GClaudeIndexer\work`, or the folder named by
    `GCLAUDE_INDEXER_WORK_FOLDER` (the test suite points it at a temporary
    folder; it is read from the environment so the conversion's worker
    processes see it too)."""
    override = os.environ.get(WORK_FOLDER_ENV, "").strip()
    if override:
        return Path(override)
    return machine_local_folder() / WORK_FOLDER_NAME


def ensure_work_folder(output_folder: str | Path) -> Path:
    folder = work_folder(output_folder)
    folder.mkdir(parents=True, exist_ok=True)
    origin = folder / ORIGIN_FILE_NAME
    if not origin.exists():
        try:
            origin.write_text(str(output_folder) + "\n", encoding="utf-8")
        except OSError:
            pass  # a label for humans; never worth failing the step over
    return folder


def _named(relative_path: str, suffix: str) -> Path:
    """The intermediate's path inside its subfolder: the document's path
    with its last extension replaced by `suffix`. Every name written and
    read under `converted/` goes through here."""
    return Path(relative_path).with_suffix(suffix)


def local_path(output_folder: str | Path, subfolder: str, relative_path: str, suffix: str) -> Path:
    """Where a new intermediate is written: always the local work folder."""
    return work_folder(output_folder) / subfolder / _named(relative_path, suffix)


def legacy_path(output_folder: str | Path, subfolder: str, relative_path: str, suffix: str) -> Path:
    """Where the output folder may hold the same intermediate."""
    return Path(output_folder) / subfolder / _named(relative_path, suffix)


def intermediate_path(output_folder: str | Path, subfolder: str, relative_path: str, suffix: str) -> Path:
    """Where to read an intermediate from: the local copy, else the one an
    older version left in the output folder, else the local path (which
    does not exist — the caller's existence check then says so)."""
    local = local_path(output_folder, subfolder, relative_path, suffix)
    if local.exists():
        return local
    legacy = legacy_path(output_folder, subfolder, relative_path, suffix)
    if legacy.exists():
        return legacy
    return local


def destination(output_folder: str | Path, subfolder: str, relative_path: str, suffix: str) -> Path:
    """`local_path` with its parent folder created, ready to be written."""
    path = local_path(output_folder, subfolder, relative_path, suffix)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


# --- Names inside `converted/` ----------------------------------------------
# The writer (`conversion`) and the reader (`converted_artifact_path`) build
# the name with the same functions. The names are a contract: existing
# projects have these files, and changing a suffix here makes the conversion
# be redone.


def _bare(extension: str) -> str:
    return extension.lstrip(".").lower()


def _tagged_pdf_suffix(extension: str) -> str:
    return f".{_bare(extension)}.pdf"


def _tagged_text_suffix(extension: str) -> str:
    return f".{_bare(extension)}.txt"


def pdf_suffix(extension: str) -> str:
    """Suffix of the intermediate PDF: `<name>.pdf` for a PDF (the copy with
    OCR), `<name>.<ext>.pdf` for what is not a PDF and is read as one."""
    extension = _bare(extension)
    if category_of_extension("." + extension) == PDF_CATEGORY:
        return ".pdf"
    return _tagged_pdf_suffix(extension)


def raw_pdf_suffix(extension: str) -> str:
    """`<name>.<ext>.raw.pdf`: the freshly converted PDF, before OCR
    (`ocrmypdf` does not read and write the same file). Gone when the
    conversion ends."""
    return f".{_bare(extension)}.raw.pdf"


def text_suffix(extension: str) -> str:
    """Suffix of the intermediate `.txt` of an extension."""
    extension = _bare(extension)
    if category_of_extension("." + extension) is not None and extension not in _ORIGINAL_EXTENSIONS:
        return _tagged_text_suffix(extension)
    return ".txt"


def converted_path(output_folder: str | Path, relative_path: str, suffix: str) -> Path:
    """`local_path` in `converted/`."""
    return local_path(output_folder, CONVERTED_FOLDER, relative_path, suffix)


def converted_destination(output_folder: str | Path, relative_path: str, suffix: str) -> Path:
    """`destination` in `converted/`."""
    return destination(output_folder, CONVERTED_FOLDER, relative_path, suffix)


def _converted_intermediate(output_folder: str | Path, relative_path: str, suffix: str) -> Path:
    return intermediate_path(output_folder, CONVERTED_FOLDER, relative_path, suffix)


def attachments_folder(output_folder: str | Path, relative_path: str) -> Path:
    """`converted/<document>/anexos`: the attachments of a `.pst`/`.ost`."""
    return work_folder(output_folder) / CONVERTED_FOLDER / relative_path / ATTACHMENTS_FOLDER


def media_work_folder(output_folder: str | Path, relative_path: str) -> Path:
    """`converted/<document>/midia`: the audio segments of a media file."""
    return work_folder(output_folder) / CONVERTED_FOLDER / relative_path / MEDIA_FOLDER


# --- The rule for signed files ----------------------------------------------
# The intermediate of a `.p7m`/`.p7s` is a PDF or text, according to the
# enveloped content. Only one of the two exists: `signed_intermediate`,
# called by the converter, deletes the other; `converted_artifact_path`
# finds the one that exists and `category_to_read` says how to read it.


def signed_intermediate(
    output_folder: str | Path, relative_path: str, extension: str, read_as: str | None,
) -> Path | None:
    """Prepares the intermediate of a signed file read as `read_as`
    (`PDF_CATEGORY` or `TEXT_CATEGORY`; `None`: neither, the content is not
    read) and deletes the one of the other form. Returns where to write: the
    PDF (the writer creates the folder) or the text (folder already
    created); `None` with `read_as=None`."""
    pdf_path = converted_path(output_folder, relative_path, pdf_suffix(extension))
    text_path = converted_path(output_folder, relative_path, _tagged_text_suffix(extension))
    if read_as == PDF_CATEGORY:
        text_path.unlink(missing_ok=True)
        return pdf_path
    if read_as == TEXT_CATEGORY:
        pdf_path.unlink(missing_ok=True)
        return converted_destination(output_folder, relative_path, _tagged_text_suffix(extension))
    for stale in (pdf_path, text_path):
        stale.unlink(missing_ok=True)
    return None


def category_to_read(category: str | None, intermediate: Path | None) -> str | None:
    """The category the intermediate is read as. The same as the file's,
    except for a signed file: what came inside decides (PDF, with real
    pages, or text), and that is in the name of the intermediate that
    exists."""
    if category == SIGNED_CATEGORY:
        return PDF_CATEGORY if intermediate.suffix.lower() == ".pdf" else TEXT_CATEGORY
    return category


def converted_artifact_path(
    output_folder: str | Path,
    relative_path: str,
    extension: str,
    needs_ocr: bool,
) -> Path | None:
    """The intermediate `extraction` re-reads this file from, or `None`
    when it reads the original document in the source folder.

    The single place that answers "does this file have an intermediate on
    disk". `conversion._process_file` writes it and
    `extraction._extract_file_pages` reads it, so a third party that needs
    to know whether it is still there — the incremental update, which
    sends a merely-renumbered file back to `'converted'` precisely so
    extraction can re-read the intermediate instead of paying OCR again —
    must agree with both. Agreeing means asking here, not restating the
    rule: `cleanup.py` deletes `converted/` permanently, and a guess that
    says "the artifact is there" when it is not costs the document.

    A PDF that already had a text layer is the one case with no
    intermediate: nothing was written to `converted/` for it and
    extraction opens the original, so there is nothing `cleanup.py` could
    have taken away.
    """
    extension = _bare(extension)
    category = category_of_extension("." + extension)
    if category == PDF_CATEGORY:
        # `file.needs_ocr` (recorded by the conversion: "it needed OCR") read
        # as "there is a copy with OCR in converted/": a PDF with
        # needs_ocr=1 has the PDF with OCR written. `conversion._ocr_pdf_pages`
        # only returns a true needs_ocr after writing the destination.
        has_ocr_copy = needs_ocr
        if not has_ocr_copy:
            return None
        return _converted_intermediate(output_folder, relative_path, pdf_suffix(extension))
    if category in READ_AS_PDF_CATEGORIES:
        # The others read as PDF: there is always an intermediate PDF (the
        # original is not a PDF).
        return _converted_intermediate(output_folder, relative_path, pdf_suffix(extension))
    if category == SIGNED_CATEGORY:
        as_pdf = _converted_intermediate(output_folder, relative_path, pdf_suffix(extension))
        if as_pdf.exists():
            return as_pdf
        return _converted_intermediate(output_folder, relative_path, _tagged_text_suffix(extension))
    return _converted_intermediate(output_folder, relative_path, text_suffix(extension))


# --- Table mark of a `.docx` -------------------------------------------------
# The conversion already opens the `.docx` to take its text; without the
# mark the extraction would open it again in the source folder (on Drive,
# ~200 ms per file) only to learn whether it has a table. The answer stays
# beside the intermediate, with its size: an intermediate rewritten by
# another version does not match, and the extraction asks the original
# again.

TABLE_FLAG_SUFFIX = ".tables"


def table_flag_path(intermediate: Path) -> Path:
    return intermediate.with_name(intermediate.name + TABLE_FLAG_SUFFIX)


def write_table_flag(intermediate: Path, has_table: bool) -> None:
    table_flag_path(intermediate).write_text(f"{int(has_table)} {intermediate.stat().st_size}", encoding="ascii")


def read_table_flag(intermediate: Path) -> bool | None:
    """`True`/`False` as the conversion recorded, or `None` when there is no
    mark or it belongs to another intermediate."""
    try:
        flag, size = table_flag_path(intermediate).read_text(encoding="ascii").split()
        if int(size) != intermediate.stat().st_size or flag not in ("0", "1"):
            return None
    except (OSError, ValueError):
        return None
    return flag == "1"


# --- Recognizing what is in `converted/` ------------------------------------


def converted_names(relative_path: str) -> tuple[str, ...]:
    """The names (with `/`, relative to `converted/`) that this module
    writes, or wrote in earlier versions, for one document: `<name>.pdf`,
    `<name>.txt`, `<name>.<ext>.pdf`, `<name>.<ext>.raw.pdf` and
    `<name>.<ext>.txt`. Every form, whatever today's category is: an old
    project may have converted the extension by another rule."""
    extension = Path(relative_path).suffix
    suffixes = [".pdf", ".txt"]
    if extension:
        suffixes += [_tagged_pdf_suffix(extension), raw_pdf_suffix(extension), _tagged_text_suffix(extension)]
    names: list[str] = []
    for suffix in suffixes:
        try:
            names.append(_named(relative_path, suffix).as_posix())
        except ValueError:
            continue
    # The table mark of each text intermediate.
    names += [name + TABLE_FLAG_SUFFIX for name in names if name.endswith(".txt")]
    return tuple(names)


def document_folders(relative_path: str) -> tuple[str, ...]:
    """The folders of one document inside `converted/` (with `/`)."""
    base = PurePosixPath(Path(relative_path).as_posix())
    return ((base / ATTACHMENTS_FOLDER).as_posix(), (base / MEDIA_FOLDER).as_posix())


def converted_entry_matcher(documents: Iterable[str]) -> Callable[[str], bool]:
    """For the documents of a project (relative paths), a predicate that
    says whether a file in `converted/` (path relative to it) is one of
    those this module writes: an intermediate (`converted_names`) or
    anything inside the folders of a document (`document_folders`).
    Case-insensitive."""
    names: set[str] = set()
    folders: set[str] = set()
    for document in documents:
        document = str(document).replace("\\", "/").lower()
        names.update(converted_names(document))
        folders.update(document_folders(document))

    def matches(relative: str) -> bool:
        path = PurePosixPath(str(relative).replace("\\", "/").lower())
        if path.as_posix() in names:
            return True
        return any(parent.as_posix() in folders for parent in path.parents)

    return matches
