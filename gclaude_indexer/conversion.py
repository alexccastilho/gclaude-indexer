# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Conversion by type and OCR (section 5, steps 2 and 3). PDFs are not
sliced: extraction reads the pages straight from the PDF.

Every file with `status = "discovered"` is processed once. The original is
never read for writing nor altered — all output (OCR'd PDF,
extracted text) goes to `output_folder`. A corrupted file, or one that fails
at any step, gets `status = "failed"`, has the error recorded in `file.error`
and in an event, and processing moves on to the next file.
"""

from __future__ import annotations

import email
import os
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from email import policy
from pathlib import Path

import fitz  # PyMuPDF

from . import isolated_call, language_detect, legacy_office, light_formats, media, no_window, ocr_detection, outlook, resumable, tools, workdir
from .workdir import converted_artifact_path, text_suffix
from .config import ProjectConfig
from .db import ERROR_MESSAGE_CHAR_LIMIT, BatchWriter
from .subprocess_utils import run_hidden
from .events import record_event
from .i18n import DEFAULT_LANGUAGE, translate
from .worker_pool import (
    ERROR, OK, TIMED_OUT, DaemonThreadExecutor, PoolStalledError, ResilientPool, StepStalledError,
    call_releasing_frames, deadline_for_size,
)
from .parallelism import _physical_cores, io_workers_for, workers_for
from .fulltext import remove_file as remove_from_search
from .file_types import (
    ALWAYS_BLOCKED_EXTENSIONS, ARCHIVE_EXTENSIONS, CAD_CATEGORY, DOCX_CATEGORY, EMAIL_CATEGORY, EXTENSION_CATEGORIES,
    GOOGLE_DOC_EXTENSIONS, HEAD_BYTES, HTML_EXTENSIONS, IMAGE_CATEGORY, LEGACY_CATEGORY, LIGHT_TEXT_CATEGORIES,
    MBOX_CATEGORY, MEDIA_CATEGORY, MHTML_EXTENSIONS, OPENDOCUMENT_CATEGORY, OUTLOOK_CATEGORY,
    PAGED_FORMAT_CATEGORY, PDF_CATEGORY, PPTX_CATEGORY, QUEUE_HEAVY, QUEUE_LEGACY, QUEUE_LIGHT, QUEUE_MEDIA,
    QUEUE_OUTLOOK, REASON_BINARY, REASON_COMPONENT_UNAVAILABLE, REASON_SIGNATURE_DETACHED, REASON_UNSUPPORTED,
    RTF_CATEGORY, SECRET_EXTENSIONS, SIGNED_CATEGORY, SUBTITLE_CATEGORY, TEXT_CATEGORY, WEB_DATA_CATEGORY,
    XLSX_CATEGORY, category_of_extension, conversion_queue, file_extension, has_private_key_marker,
    index_decision, looks_binary,
)
from . import file_status
from .file_status import is_waiting_component
from .html_text import STRUCK_MARK, html_to_text, looks_like_html, mark_struck
from .text_decoding import decode_bytes, decode_markup

# How much of an unknown-extension file is checked for a NUL byte.
_BINARY_SNIFF_BYTES = 8192
# Which category goes to which queue is in `file_types.CATEGORY_TRAITS`
# (`conversion_queue`). The paged formats and the signed files (`.p7m` with a
# PDF inside) go through the same OCR as a PDF, in the heavy queue; so do the
# legacy formats (LibreOffice), once they are PDF, in a queue of their own.
# Outlook (`_convert_outlook`) and media (`_convert_media`) are read as a
# stream in this process, each in its own queue.


@dataclass
class ConversionResult:
    converted: int = 0
    ocr_applied: int = 0
    failed: int = 0


class ConversionError(Exception):
    """Failure converting a file. The message must not contain document content."""


class OcrError(ConversionError):
    """`ocrmypdf` itself failed. Kept apart from every other
    conversion failure because it is the one worth trying again: a file
    that failed this way gets `file.ocr_failed = 1` and goes back to the
    queue at the start of the next conversion (`requeue_ocr_failures`),
    while a corrupt or password-protected file stays failed."""


def _pdf_pages_needing_ocr(path: Path) -> tuple[list[int], int]:
    """Returns `(pages, page_count)`: the 1-based pages with fewer than 100
    characters of text, which need OCR (section 5, step 2).

    Decided page by page, not by the file's average: a native-text PDF
    with a few scanned pages in the middle (a signed minute, an annex) has
    an average well above the threshold, and by the average those pages
    would reach the index blank. The rule for one page is
    `ocr_detection.page_needs_ocr`."""
    try:
        document = fitz.open(path)
    except Exception as exc:
        raise ConversionError(f"PDF ilegível ou corrompido: {exc}") from exc

    try:
        page_count = document.page_count
        if page_count == 0:
            raise ConversionError("PDF sem páginas")

        pages = [
            number for number, page in enumerate(document, start=1)
            if ocr_detection.page_needs_ocr(page, page.get_text().strip())
        ]
        return pages, page_count
    finally:
        document.close()


def _ocr_environment() -> dict:
    """Environment for the OCR subprocess, with the console-window hook on
    its `PYTHONPATH`.

    Two entries, both needed and for different reasons:

    * the project root, so `python -m gclaude_indexer._ocr_runner` resolves
      at all — the worker process that builds this command may have been
      `spawn`ed with a different working directory;
    * `_nowindow_site`, whose `sitecustomize.py` the `site` module imports
      into **every** interpreter started with this environment. That is
      what reaches ocrmypdf's own `--jobs` pool workers, which are the
      direct parents of `tesseract.exe` and would otherwise each flash a
      console window (see `no_window.py`).
    """
    package_folder = Path(__file__).resolve().parent
    entries = [str(package_folder.parent), str(package_folder / "_nowindow_site")]
    existing = os.environ.get("PYTHONPATH", "")
    if existing:
        entries.append(existing)
    return {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(entries),
        "PYTHONDONTWRITEBYTECODE": "1",
        # ocrmypdf finds `tesseract` and `gswin64c` through `PATH` and
        # takes no configuration for either, so the locations the installer
        # recorded have to reach it this way (see `tools.py`).
        "PATH": tools.path_with_tools(),
    }


def _page_ranges(pages: list[int]) -> str:
    """`[1, 2, 3, 5]` → `"1-3,5"`: ocrmypdf's `--pages` accepts ranges."""
    parts: list[str] = []
    numbers = sorted(set(pages))
    start = previous = numbers[0]
    for number in [*numbers[1:], None]:
        if number is not None and number == previous + 1:
            previous = number
            continue
        parts.append(str(start) if start == previous else f"{start}-{previous}")
        if number is not None:
            start = previous = number
    return ",".join(parts)


# Above this, `--pages` goes in an argument file (`@file`, which ocrmypdf
# reads). The Windows command line holds up to 32,767 characters, and a
# scanned book of 9 thousand alternating pages would not fit in it
# ("[WinError 206] O nome do arquivo ou a extensão é muito grande").
_PAGES_INLINE_MAX_CHARS = 4000

# Exit code 4 of ocrmypdf (`ExitCode.invalid_output_pdf`): the output was
# written, but the final validation complained about it. An original with a
# malformed number in its content ("5.68434E") gives this even with the whole
# OCR done; with the output there and the same pages as the source, the OCR
# is kept.
_OCRMYPDF_INVALID_OUTPUT = 4


def _same_page_count(source: Path, destination: Path) -> bool:
    if not destination.exists():
        return False
    try:
        with fitz.open(source) as original, fitz.open(destination) as produced:
            return original.page_count == produced.page_count > 0
    except Exception:
        return False


# Output of ocrmypdf when Ghostscript fails to rasterize a page.
_GHOSTSCRIPT_FAILED = "Ghostscript rasterizing failed"


# How long after the deadline of the file the OCR is ended. The margin lets
# the pool of the parallel conversion, which counts the same deadline, act
# first: it knows how to send the file for a second try.
OCR_KILL_MARGIN_SECONDS = 60.0


def _run_ocrmypdf(
    source: Path, destination: Path, ocr_language: str, jobs: int = 1, pages: list[int] | None = None,
    rotate: bool = False,
) -> None:
    if destination.exists():
        destination.unlink()

    # With `pages`, only those are OCR'd — and forced: `--skip-text` would
    # skip a scanned page carrying a stamp or a "fl. 2" as text. The other
    # pages pass through untouched, native text included.
    argfile: Path | None = None
    if pages:
        page_list = _page_ranges(pages)
        if len(page_list) > _PAGES_INLINE_MAX_CHARS:
            destination.parent.mkdir(parents=True, exist_ok=True)
            argfile = destination.with_name(f"{destination.name}.pages.args")
            argfile.write_text(f"--pages\n{page_list}\n", encoding="utf-8")
            page_options = ["--force-ocr", f"@{argfile}"]
        else:
            page_options = ["--force-ocr", "--pages", page_list]
    else:
        page_options = ["--skip-text"]

    command = [
        sys.executable,
        # `-B` as well as `PYTHONDONTWRITEBYTECODE` in the environment: the
        # variable is the one that reaches ocrmypdf's own pool workers, but
        # it can be lost if a caller rebuilds the environment, and the
        # project folder is synced by Google Drive and must never receive a
        # `__pycache__` (section 11.1). The flag cannot be lost.
        "-B",
        "-m",
        # Not `ocrmypdf` directly: `_ocr_runner` is the same command line
        # with console windows suppressed first — see its docstring and
        # `no_window.py`. Ghostscript and Tesseract are started by this
        # process, and a windowless parent is exactly what makes each of
        # them pop a black window on the desktop.
        "gclaude_indexer._ocr_runner",
        *page_options,
        "--language",
        ocr_language,
        # A page that is sideways or upside down is straightened by
        # Tesseract's OSD before the OCR. Only with `osd.traineddata`
        # present: without it `ocrmypdf` stops with an error instead of
        # skipping the rotation.
        *(["--rotate-pages"] if rotate else []),
        "--deskew",
        # The OCR'd copy lives in the output folder and is only read for its
        # text; the signed original is never touched. Without this a signed
        # minute or ordinance is refused outright.
        "--invalidate-digital-signatures",
        "--jobs",
        str(max(1, jobs)),  # replaced by 1 on the second try (below)
        # A plain PDF, not PDF/A. The copy is only read for its text,
        # and the PDF/A conversion (Ghostscript) refuses a PDF with an
        # unusual color space (`ColorConversionNeededError`), which throws
        # away the OCR of every page of the file. Skipping it is also faster.
        "--output-type",
        "pdf",
        # Section 5 also asks for "--clean", but that option depends on the
        # `unpaper` binary, which has no official Windows distribution and
        # is not on the installable dependency list in section 10.3. Omitted
        # here so OCR works on this platform; revisit if `unpaper` becomes
        # installable on Windows.
        str(source),
        str(destination),
    ]
    # One budget for the file, shared by the second try below. The pool of
    # the parallel conversion has the same deadline and ends its own workers;
    # this one also covers the conversion that runs in a thread, where
    # nothing else would end the OCR.
    try:
        size = source.stat().st_size
    except OSError:
        size = 0  # the OCR itself reports the file it cannot read
    budget = deadline_for_size(size) + OCR_KILL_MARGIN_SECONDS
    deadline = time.monotonic() + budget

    def run(ocr_command: list[str]):
        try:
            return run_hidden(
                ocr_command, env=_ocr_environment(), timeout=max(1.0, deadline - time.monotonic()),
            )
        except subprocess.TimeoutExpired:
            raise OcrError(
                f"ocrmypdf passed its time limit ({int(budget // 60)} min) and was ended"
            ) from None

    try:
        result = run(command)
        if pages and result.returncode != 0 and _GHOSTSCRIPT_FAILED in (result.stderr or ""):
            # Ghostscript sometimes crashes with several files running
            # together ("Unrecoverable error, exit code 255"); the same pages,
            # again and in a single process, pass. Without this the file goes
            # on without them and stays marked to redo the OCR on the next
            # conversion. Only with `pages`: the whole file in a single
            # process may take twice the time, and that one is indeed left
            # for the next conversion.
            command = list(command)
            command[command.index("--jobs") + 1] = "1"
            if destination.exists():
                destination.unlink()
            result = run(command)
    finally:
        if argfile is not None:
            argfile.unlink(missing_ok=True)

    if result.returncode == _OCRMYPDF_INVALID_OUTPUT and _same_page_count(source, destination):
        return
    if result.returncode != 0:
        raise OcrError(
            f"ocrmypdf falhou (código {result.returncode}): "
            f"{result.stderr.strip()[-ERROR_MESSAGE_CHAR_LIMIT:]}"
        )


def _docx_paragraph_text(paragraph) -> str:
    """The paragraph's text with struck runs marked `~~`. Goes through
    `iter_inner_content()` because `paragraph.runs` skips the runs inside
    hyperlinks — a cross-reference to another law would lose its text."""
    segments = []
    for item in paragraph.iter_inner_content():
        for run in getattr(item, "runs", [item]):
            struck = bool(run.font.strike or run.font.double_strike)
            segments.append((run.text, struck))
    return mark_struck(segments)


def _extract_text_docx(path: Path) -> str:
    return _extract_docx(path)[0]


def _extract_docx(path: Path) -> tuple[str, bool]:
    """The text of a `.docx` and whether it has a table — one opening for
    both, so extraction does not reopen the original."""
    document = light_formats.open_docx(path)
    parts = [text for text in map(_docx_paragraph_text, document.paragraphs) if text.strip()]
    for table in document.tables:
        for row in table.rows:
            parts.append("\t".join(
                "\n".join(_docx_paragraph_text(p) for p in cell.paragraphs) for cell in row.cells
            ))
    return "\n".join(parts), len(document.tables) > 0


# Ceilings for one spreadsheet. The sheet XML is streamed, so its size on
# disk bounds neither: a sheet may declare a huge used range, which the
# reader pads with empty cells, and many cells may point at one long shared
# string. Both numbers are far above any real workbook seen so far.
MAX_XLSX_CELLS = 20_000_000
MAX_XLSX_TEXT_CHARS = 50_000_000


def _extract_text_xlsx(path: Path) -> str:
    from openpyxl import load_workbook

    light_formats.check_streamed_ooxml_package(path)
    workbook = load_workbook(path, read_only=True, data_only=True)
    text_rows = []
    cell_count = 0
    char_count = 0
    try:
        for sheet in workbook.worksheets:
            for row in sheet.iter_rows():
                cell_count += len(row)
                if cell_count > MAX_XLSX_CELLS:
                    raise light_formats.LightFormatError("spreadsheet with too many cells")
                cells = []
                for cell in row:
                    value = getattr(cell, "value", None)
                    text = "" if value is None else str(value)
                    font = getattr(cell, "font", None) if text.strip() else None
                    if font is not None and font.strike:
                        text = f"{STRUCK_MARK}{text.strip()}{STRUCK_MARK}"
                    # Counted cell by cell, before the row is joined: one
                    # row can repeat a long shared string thousands of times.
                    char_count += len(text) + 1
                    if char_count > MAX_XLSX_TEXT_CHARS:
                        raise light_formats.LightFormatError("spreadsheet with too much text")
                    cells.append(text)
                text_rows.append("\t".join(cells))
    finally:
        workbook.close()
    return "\n".join(text_rows)


def _pptx_run_struck(run) -> bool:
    # python-pptx has no `font.strike`; the attribute lives on `<a:rPr>`.
    properties = run._r.rPr
    return properties is not None and properties.get("strike") in ("sngStrike", "dblStrike")


def _extract_text_pptx(path: Path) -> str:
    presentation = light_formats.open_pptx(path)
    parts = []
    for slide in presentation.slides:
        for shape in slide.shapes:
            if shape.has_text_frame:
                for paragraph in shape.text_frame.paragraphs:
                    text = mark_struck([(run.text, _pptx_run_struck(run)) for run in paragraph.runs])
                    if text:
                        parts.append(text)
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
            parts.append(slide.notes_slide.notes_text_frame.text)
    return "\n".join(parts)


def _extract_text_eml(path: Path) -> str:
    with open(path, "rb") as file:
        message = email.message_from_binary_file(file, policy=policy.default)

    parts = [f"From: {message.get('From', '')}", f"Subject: {message.get('Subject', '')}"]
    body = message.get_body(preferencelist=("plain", "html"))
    if body is not None:
        parts.append(light_formats.message_part_text(body))
    return "\n\n".join(parts)


def _extract_text_msg(path: Path) -> str:
    import extract_msg

    message = extract_msg.Message(str(path))
    try:
        parts = [f"From: {message.sender or ''}", f"Subject: {message.subject or ''}"]
        if message.body:
            parts.append(message.body)
        elif message.htmlBody:
            text, _ = decode_markup(message.htmlBody)
            parts.append(html_to_text(text))
        return "\n\n".join(parts)
    finally:
        message.close()


# Without the dot: `_extract_text_web` gets the extension as the `file` row has it.
_HTML_EXTENSIONS = {extension.lstrip(".") for extension in HTML_EXTENSIONS}
_MHTML_EXTENSIONS = {extension.lstrip(".") for extension in MHTML_EXTENSIONS}


def _extract_text_mhtml(data: bytes) -> str:
    """A page saved by a browser as a single file: MIME, like an e-mail.
    The first HTML part is the page; images and styles are ignored."""
    message = email.message_from_bytes(data, policy=policy.default)
    plain = None
    for part in message.walk():
        if part.is_multipart():
            continue
        if part.get_content_type() == "text/html":
            return light_formats.message_part_text(part)
        if plain is None and part.get_content_type() == "text/plain":
            plain = part
    if plain is not None:
        return light_formats.message_part_text(plain)
    text, _ = decode_markup(data)
    return html_to_text(text)


def _extract_text_web(path: Path, extension: str) -> str:
    data = path.read_bytes()
    if extension in _MHTML_EXTENSIONS:
        return _extract_text_mhtml(data)
    if extension == "json":
        return decode_bytes(data)[0]
    text, _ = decode_markup(data)
    if extension in _HTML_EXTENSIONS or looks_like_html(text):
        return html_to_text(text)
    return text


# Ceiling for `tesseract` on a whole image. Without it, an image that hangs
# Tesseract hangs the conversion: ordinary images and the ones inside a `.p7m`
# run in a process of the pool, but the image attachments of a PST run in
# this process, with no other deadline above them. Going past it raises
# `RuntimeError`: a failure of that file (or only of that attachment), not of
# the conversion.
IMAGE_OCR_TIMEOUT_S = 300


# Pages read from one multi-page TIFF. Each page is one run of the OCR, so
# the ceiling is on work: a file that declares a million pages stops here.
# Real scanned processes and faxes stay far below it.
MAX_IMAGE_PAGES = 500


def image_page_count(path: Path) -> int:
    """How many pages the image file holds: the frames of a TIFF, one for
    anything else (the frames of an animation are not pages)."""
    from PIL import Image

    ocr_detection.register_heif()
    with Image.open(path) as image:
        return _page_frames(image)


def _page_frames(image) -> int:
    if image.format != "TIFF":
        return 1
    return max(1, int(getattr(image, "n_frames", 1)))


def _extract_text_image(path: Path, ocr_language: str, rotate: int = 0) -> str:
    """The OCR of an image. `rotate`: the clockwise degrees the OSD said to
    rotate (`pytesseract` does not straighten by itself, as `ocrmypdf` does).

    A TIFF with several pages gives the text of each one, up to
    `MAX_IMAGE_PAGES`, joined by `workdir.PAGE_SEPARATOR`."""
    from PIL import Image
    import pytesseract

    def read(image) -> str:
        image.load()
        if rotate:
            if image.mode not in ("L", "RGB"):
                image = image.convert("RGB")
            image = image.rotate(-rotate, expand=True, fillcolor="white")
        return pytesseract.image_to_string(image, lang=ocr_language, timeout=IMAGE_OCR_TIMEOUT_S)

    ocr_detection.register_heif()
    with Image.open(path) as image:
        frames = min(_page_frames(image), MAX_IMAGE_PAGES)
        if frames == 1:
            return read(image)
        pages = []
        for number in range(frames):
            image.seek(number)
            # The OCR ends its answer with a form feed, which is also what
            # separates pages here: only the separator may carry one.
            pages.append(read(image).replace("\x0c", "").rstrip("\n"))
        return workdir.PAGE_SEPARATOR.join(pages)


# Also tells which converted texts serve as the language sample of the group
# (`_group_language`).
_TEXT_CATEGORIES = LIGHT_TEXT_CATEGORIES

# Category → light extractor, `(path, extension without the dot) -> text`.
# Each extractor is resolved by name at call time (the tests swap some).
_LIGHT_TEXT_EXTRACTORS: dict[str, Callable[[Path, str], str]] = {
    DOCX_CATEGORY: lambda path, _extension: _extract_text_docx(path),
    XLSX_CATEGORY: lambda path, extension: (
        light_formats.extract_text_xls(path) if extension == "xls" else _extract_text_xlsx(path)
    ),
    PPTX_CATEGORY: lambda path, _extension: _extract_text_pptx(path),
    WEB_DATA_CATEGORY: lambda path, extension: _extract_text_web(path, extension),
    TEXT_CATEGORY: lambda path, _extension: decode_bytes(path.read_bytes())[0],
    OPENDOCUMENT_CATEGORY: lambda path, _extension: light_formats.extract_text_opendocument(path),
    RTF_CATEGORY: lambda path, _extension: light_formats.extract_text_rtf(path),
    MBOX_CATEGORY: lambda path, _extension: light_formats.extract_text_mbox(path),
    CAD_CATEGORY: lambda path, _extension: light_formats.extract_text_dxf(path),
    SUBTITLE_CATEGORY: lambda path, _extension: light_formats.extract_text_subtitles(path),
    EMAIL_CATEGORY: lambda path, extension: (
        _extract_text_msg(path) if extension == "msg" else _extract_text_eml(path)
    ),
}
if set(_LIGHT_TEXT_EXTRACTORS) != _TEXT_CATEGORIES:
    raise RuntimeError("conversion: _LIGHT_TEXT_EXTRACTORS não cobre exatamente LIGHT_TEXT_CATEGORIES")


def _extract_light_text(category: str, extension: str, source_path: Path) -> str:
    """The text of a file that becomes one page (or, for an `.mbox` mailbox,
    one page per message, separated by `workdir.PAGE_SEPARATOR`)."""
    return _LIGHT_TEXT_EXTRACTORS[category](source_path, extension)


# A page with an image whose OCR returned less than this is read once more,
# with the model of the script the OSD found on it (see `_reread_model`).
REREAD_MIN_CHARS = 100
# How many pages of one file go through the OSD for that: the OSD and the
# OCR of each one cost seconds, and a whole unreadable scanned book does not
# deserve hundreds of them.
REREAD_MAX_PAGES = 30


def _reread_model(image, used: list[str], usable) -> tuple[str | None, int, bool]:
    """`(model, degrees to rotate, the model is missing)` to read again a
    page whose OCR gave little text: the model of the script the OSD sees on
    it (`ocr_detection.osd_image`, the same as the language detection).
    `None` when the OSD does not tell the script or its model was the one
    already used (reading again with the same model would give the same
    text). What is missing on this machine is not downloaded here: the
    caller marks the file and the next conversion downloads it."""
    found = ocr_detection.osd_image(image)
    if found is None or found[0] is None:
        return None, 0, False
    script, degrees = found
    model = language_detect.script_model(script)
    if not model or model in used:
        return None, degrees, False
    return model, degrees, usable is not None and model not in set(usable)


def _ocr_pages_text(document, pages: list[int]) -> dict[int, int]:
    return {number: len(document[number - 1].get_text().strip()) for number in pages}


def _reread_weak_pdf_pages(
    name: str, source_pdf: Path, destination: Path, ocr_pages: list[int], used: list[str], usable,
    jobs: int, rotate: bool, events: list, notes: dict,
) -> tuple[list[str], bool]:
    """Reads again, once, the scanned pages the OCR left with fewer than
    `REREAD_MIN_CHARS` characters, each with the model of its script.
    Returns `(models missing here, whether anything was read)`. `ocrmypdf`
    runs over the copy already read, only on those pages (`--force-ocr
    --pages`: the others pass through untouched), once per model, like the
    plan with groups of pages."""
    try:
        document = fitz.open(destination)
        try:
            weak = [n for n, size in _ocr_pages_text(document, ocr_pages).items() if size < REREAD_MIN_CHARS]
            page_count = document.page_count
        finally:
            document.close()
    except Exception:
        return [], False
    if not weak:
        return [], False
    # A missing model is only asked for the file when the weak pages are the
    # majority. On an almost empty page (a signature, a stamp) the OSD says
    # "Greek" or "Arabic" with the same confidence as on a real Greek page,
    # and each one would redo the whole file with `por+script/Arabic+...`.
    # The majority is of the whole document, not only of the scanned pages:
    # in a volume of text with a few scanned slides (17 of 316 pages, almost
    # all weak), the OSD would still ask for Japanese, Greek or Cyrillic.
    may_ask = len(weak) * 2 > page_count

    groups: dict[str, list[int]] = {}
    missing: list[str] = []
    source = fitz.open(source_pdf)
    try:
        for number in weak[:REREAD_MAX_PAGES]:
            image = ocr_detection._prepared(ocr_detection._render(source, number))
            model, _degrees, absent = _reread_model(image, used, usable)
            if model is None:
                continue
            if absent:
                if may_ask and model not in missing:
                    missing.append(model)
                continue
            groups.setdefault(model, []).append(number)
    finally:
        source.close()

    done_models: list[str] = []
    current = destination
    temporaries: list[Path] = []
    try:
        for index, (model, pages) in enumerate(groups.items()):
            target = destination.with_name(f"{destination.name}.releitura{index}.pdf")
            temporaries.append(target)
            try:
                _run_ocrmypdf(current, target, model, jobs=jobs, pages=pages, rotate=rotate)
            except OcrError as exc:
                events.append((
                    "conversion", "warning", "log.conversion.ocr_pages_failed",
                    {"name": name, "pages": len(pages), "total": len(ocr_pages),
                     "error": str(exc)[:ERROR_MESSAGE_CHAR_LIMIT]},
                ))
                continue
            # The OSD of an almost empty page is not reliable: the new text
            # only goes into the pages where it came out LONGER than what was
            # already there; on the others the earlier page comes back.
            merged = destination.with_name(f"{destination.name}.mescla{index}.pdf")
            temporaries.append(merged)
            try:
                kept = _keep_longer_pages(current, target, pages, merged)
            except Exception:
                kept = 0
            if not kept:
                continue
            current = merged
            done_models.append(f"{model} ({kept})")
        if current != destination:
            os.replace(current, destination)
            temporaries.remove(current)
    finally:
        for temporary in temporaries:
            temporary.unlink(missing_ok=True)
    if done_models:
        events.append((
            "conversion", "info", "log.conversion.ocr_reread",
            {"name": name, "models": ", ".join(done_models)},
        ))
    return missing, bool(done_models)


def _keep_longer_pages(old: Path, new: Path, pages: list[int], output: Path) -> int:
    """Writes to `output` the PDF `new`, swapping back for the page of `old`
    each one of `pages` whose new text did not come out longer. Returns how
    many pages kept the new text."""
    document_old = fitz.open(old)
    document_new = fitz.open(new)
    try:
        kept = 0
        for number in pages:
            if len(document_new[number - 1].get_text().strip()) > len(document_old[number - 1].get_text().strip()):
                kept += 1
                continue
            document_new.delete_page(number - 1)
            document_new.insert_pdf(document_old, from_page=number - 1, to_page=number - 1, start_at=number - 1)
        if kept:
            document_new.save(output)
        return kept
    finally:
        document_new.close()
        document_old.close()


def _plan_with_models(plan: str, extra: list[str]) -> str | None:
    """The language plan of the file with the missing models added, for the
    next conversion to download them and read with them. Only a plan of a
    single group (`"por"`, `"deu+eng"`); with groups of pages, `None`: it is
    left alone."""
    groups = ocr_detection.parse_plan(plan)
    if len(groups) != 1 or groups[0][0] is not None:
        return None
    models = list(dict.fromkeys([*groups[0][1], *extra]))[: language_detect.MAX_LANGUAGES]
    return "+".join(models)


def _reread_image(
    path: Path, text: str, languages: str, rotate: int, usable, events: list, name: str
) -> tuple[str, list[str]]:
    """`(text, missing models)`: the image with a short OCR read again with
    the model of the script; the longer text is kept."""
    from PIL import Image

    try:
        ocr_detection.register_heif()
        with Image.open(path) as image:
            image.load()
            prepared = ocr_detection._prepared(image)
    except Exception:
        return text, []
    try:
        model, degrees, absent = _reread_model(prepared, languages.split("+"), usable)
    except Exception:
        return text, []
    if model is None:
        return text, []
    if absent:
        return text, [model]
    if not rotate and degrees:
        degrees = ocr_detection.confirm_rotation(prepared, degrees, model)
    try:
        again = _extract_text_image(path, model, rotate=rotate or degrees)
    except Exception:
        return text, []
    events.append(("conversion", "info", "log.conversion.ocr_reread", {"name": name, "models": model}))
    return (again if len(again.strip()) > len(text.strip()) else text), []


def _row_plan(config: ProjectConfig, row: dict | None) -> tuple[str, bool]:
    """`(language plan, whether a language is missing)` that the main process
    sent for this file (`convert`); with no plan (a direct call, a project
    without the detection pass), the language of the project."""
    if row is not None and "ocr_plan" in row:
        return row["ocr_plan"] or "", bool(row.get("ocr_short"))
    return config.ocr_language or "", False


def _detect_in_worker(native: str, plan: str, short: bool, usable, notes: dict) -> tuple[str, bool]:
    """The formats that only become PDF in the conversion (paged, signed,
    legacy) do not go through the detection that precedes the OCR: the
    native text of the converted PDF tells the language here, and the
    scanned pages are already read in it (a single pass). `py3langid` loads
    in this process only through this path, and only with enough native
    text; PDFs and images have their language decided in the main process,
    before the queue. With no language from the text, the script: CJK by
    itself; another script the plan does not read, its model. What is not on
    this machine is not downloaded here: the file stays marked and the next
    conversion downloads what it asked for (`file.ocr_lang`)."""
    if not ocr_detection.native_is_enough(native):
        return plan, short
    sample = native[:_GROUP_SAMPLE_CHARS]
    notes["language_sample"] = sample
    found = language_detect.detect_languages(sample)
    if found:
        # From the same sample `_resolve_language` reads: simplified and
        # traditional come out the same in both processes.
        wanted = "+".join(language_detect.tesseract_languages(found, sample))
        notes["language"] = ",".join(found)
    else:
        script = language_detect.dominant_script(sample)
        if script is None:
            return plan, short
        if script in language_detect.CJK_SCRIPTS:
            code = language_detect.east_asian_language(sample)
            wanted = "+".join(language_detect.tesseract_languages([code], sample)) if code else ""
        elif any(language_detect.model_script(model) == script for model in ocr_detection.plan_models(plan)):
            return plan, short
        else:
            wanted = language_detect.script_model(script) or ""
    if not wanted:
        return plan, short
    notes["ocr_lang"] = wanted
    if usable is None:  # what Tesseract has is not known: it tries anyway
        return wanted, False
    restricted, missing = ocr_detection.restrict_plan(wanted, set(usable))
    if not missing:
        return restricted, False
    # The model of the language is missing: the one of the script, if it is
    # here, reads for now; the file stays marked and comes back when the
    # model arrives.
    scripts = {language_detect.model_script(model) for model in ocr_detection.plan_models(wanted)}
    stand_ins = [
        model for model in (language_detect.script_model(script) for script in scripts if script)
        if model and model in set(usable)
    ]
    if restricted:
        return "+".join(dict.fromkeys(ocr_detection.plan_models(restricted) + stand_ins)), True
    if stand_ins:
        return "+".join(stand_ins), True
    return plan, True


def _ocr_pdf_pages(
    config: ProjectConfig, name: str, source_pdf: Path, destination: Path, ocrmypdf_jobs: int, events: list,
    row: dict | None = None, notes: dict | None = None,
) -> tuple[bool, bool, bool, int]:
    """Decides and does the OCR of the pages without text of a PDF. Returns
    `(needs_ocr, ocr_failed, ocr_applied, page_count)`. With OCR done, the
    result is in `destination`; without it, nothing is written there.

    The languages come from the plan of the file (`row["ocr_plan"]`, see
    `ocr_detection`). A plan with groups of pages runs `ocrmypdf` once per
    group, each time over the output of the previous one (it does not read
    and write the same file); the pages outside a group pass through
    untouched."""
    notes = notes if notes is not None else {}
    ocr_failed = False
    ocr_applied = False
    native = ""
    detect = row is not None and bool(row.get("ocr_detect"))
    if row is not None and row.get("ocr_pages") is not None and row.get("page_count"):
        ocr_pages, page_count = list(row["ocr_pages"]), int(row["page_count"])
    elif detect:
        # A single read: the pages without text and the sample of the native text.
        try:
            ocr_pages, page_count, native = ocr_detection.scan_pdf(source_pdf)
        except Exception as exc:
            raise ConversionError(f"PDF ilegível ou corrompido: {exc}") from exc
        if page_count == 0:
            raise ConversionError("PDF sem páginas")
    else:
        ocr_pages, page_count = _pdf_pages_needing_ocr(source_pdf)
    needs_ocr = bool(ocr_pages)
    plan, short = _row_plan(config, row)
    if needs_ocr and detect:
        plan, short = _detect_in_worker(native, plan, short, row.get("ocr_usable"), notes)
    rotate = bool(row is not None and row.get("ocr_rotate"))

    wanted_pages = set(ocr_pages)
    runs: list[tuple[list[int], str]] = []
    left_out = False
    for pages, models in ocr_detection.parse_plan(plan):
        selected = ocr_pages if pages is None else [number for number in ocr_pages if number in set(pages)]
        if not selected:
            continue
        if not models:
            left_out = True  # no language of this group is here: left for later
            continue
        runs.append((selected, "+".join(models)))
        wanted_pages -= set(selected)

    if needs_ocr and not runs:
        # No OCR language could be had (no network, download
        # refused) — `convert` already warned which one. The native
        # text is read as it is and `ocr_failed` brings the file back
        # once the language is there; the file is never failed for it.
        needs_ocr = False
        ocr_failed = True
    elif needs_ocr:
        destination.parent.mkdir(parents=True, exist_ok=True)
        partial = len(ocr_pages) < page_count
        current = source_pdf
        done = 0
        temporaries: list[Path] = []
        try:
            for index, (pages, languages) in enumerate(runs):
                last = index == len(runs) - 1
                target = destination if last else destination.with_name(f"{destination.name}.parte{index}.pdf")
                if not last:
                    temporaries.append(target)
                try:
                    _run_ocrmypdf(current, target, languages, jobs=ocrmypdf_jobs, pages=pages, rotate=rotate)
                except OcrError as exc:
                    # One failed scanned page must not cost the rest of a file
                    # with native text. Read the original (or what the groups
                    # before this one already read), and say which pages
                    # stayed blank.
                    # `ocr_failed` brings it back on the next conversion.
                    if not partial and done == 0:
                        raise
                    if done:
                        os.replace(current, destination)
                    needs_ocr = done > 0
                    ocr_failed = True
                    events.append((
                        "conversion", "warning", "log.conversion.ocr_pages_failed",
                        {"name": name, "pages": sum(len(group) for group, _ in runs[index:]),
                         "total": page_count, "error": str(exc)[:ERROR_MESSAGE_CHAR_LIMIT]},
                    ))
                    break
                current = target
                done += 1
        finally:
            for temporary in temporaries:
                temporary.unlink(missing_ok=True)
        if done:
            ocr_applied = True
            notes["ocr_used"] = "+".join(dict.fromkeys(
                model for _pages, languages in runs[:done] for model in languages.split("+")
            ))
            used = ", ".join(languages for _pages, languages in runs[:done])
            if partial:
                events.append((
                    "conversion", "info", "log.conversion.ocr_applied_pages",
                    {"name": name, "pages": sum(len(group) for group, _ in runs[:done]), "total": page_count,
                     "ocr_language": used},
                ))
            else:
                events.append((
                    "conversion", "info", "log.conversion.ocr_applied",
                    {"name": name, "ocr_language": used},
                ))
    if ocr_applied and not ocr_failed and not left_out and not wanted_pages and not short:
        # A page with an image and fewer than 100 characters after the OCR:
        # one more read, with the model of the script. What is missing here
        # is added to the plan of the file and the file goes back to the
        # queue (`ocr_failed`), the same route as a language that has not
        # arrived yet.
        used = [model for _pages, languages in runs for model in languages.split("+")]
        try:
            absent, _read = _reread_weak_pdf_pages(
                name, source_pdf, destination, ocr_pages, used,
                row.get("ocr_usable") if row is not None else None, ocrmypdf_jobs, rotate, events, notes,
            )
        except Exception:
            # The reread is an extra: it never brings down a conversion that already worked.
            absent = []
        if absent:
            wanted_plan = _plan_with_models(plan, absent)
            if wanted_plan:
                notes["ocr_lang"] = wanted_plan
                ocr_failed = True
    if left_out or wanted_pages or short:
        # Part of the pages was read without the right language (or got no
        # OCR): good enough for now, redone when the language arrives.
        ocr_failed = ocr_failed or bool(ocr_pages)
    return needs_ocr, ocr_failed, ocr_applied, page_count


def _store_pdf_intermediate(
    config: ProjectConfig, name: str, pdf_bytes: bytes, output_dir: Path, relative_path: str,
    extension: str, ocrmypdf_jobs: int, events: list, row: dict | None = None, notes: dict | None = None,
) -> tuple[bool, bool, bool, int]:
    """Writes the PDF of a format that is not PDF to
    `converted/<name>.<ext>.pdf` (with the OCR of the pages without text) and
    returns the same as `_ocr_pdf_pages`.

    Goes through a `.raw.pdf` file beside it, because `ocrmypdf` does not
    read and write the same file; without OCR, the `.raw.pdf` becomes the
    destination."""
    extension = extension.lstrip(".").lower()
    destination = workdir.converted_path(output_dir, relative_path, workdir.pdf_suffix(extension))
    raw = workdir.converted_destination(output_dir, relative_path, workdir.raw_pdf_suffix(extension))
    raw.write_bytes(pdf_bytes)
    try:
        # The pages the detection pass counted are those of the original, not
        # of this converted PDF: here they are counted again.
        pdf_row = None if row is None else {**row, "ocr_pages": None, "page_count": None}
        result = _ocr_pdf_pages(config, name, raw, destination, ocrmypdf_jobs, events, pdf_row, notes)
        if not result[2]:  # with no OCR applied, the converted PDF is the intermediate
            os.replace(raw, destination)
        return result
    finally:
        raw.unlink(missing_ok=True)


def _detached_sibling(source_path: Path, relative_path: str) -> str | None:
    """The file a detached signature signs: `X.pdf.p7s` signs `X.pdf`;
    `X.p7s` signs the only other file named `X.*` in the folder. Returns its
    relative path (with `/`), or `None`."""
    try:
        entries = [entry for entry in source_path.parent.iterdir() if entry.is_file()]
    except OSError:
        return None
    stem = source_path.stem.lower()
    chosen = [entry for entry in entries if entry.name.lower() == stem and entry != source_path]
    if not chosen:
        chosen = [
            entry for entry in entries
            if entry != source_path and entry.suffix.lower() not in EXTENSION_CATEGORIES[SIGNED_CATEGORY]
            and entry.stem.lower() == stem
        ]
        if len(chosen) != 1:
            return None
    folder = relative_path.rpartition("/")[0]
    return f"{folder}/{chosen[0].name}" if folder else chosen[0].name


# Sniffed type (`light_formats.sniff_content_type`) → `(extractor, suffix it
# expects)`: the part in which the content of a `.p7m` and the attachment of
# a message are read the same way. The rest of each dispatch differs (text,
# image, OLE, EPUB) and stays in each one.
_SNIFFED_DOCUMENT_READERS: dict[str, tuple[Callable[[Path], str], str]] = {
    "docx": (lambda path: _extract_text_docx(path), ".docx"),
    "xlsx": (lambda path: _extract_text_xlsx(path), ".xlsx"),
    "pptx": (lambda path: _extract_text_pptx(path), ".pptx"),
    "odf": (lambda path: light_formats.extract_text_opendocument(path), ".odt"),
    "rtf": (lambda path: light_formats.extract_text_rtf(path), ".rtf"),
}


def _signed_content_text(kind: str, content: bytes, config: ProjectConfig) -> tuple[str, bool]:
    """Text of the enveloped content of a type that is not PDF, and whether
    the OCR was left pending (an image with no OCR language)."""
    import tempfile

    if kind == "text":
        text, _ = decode_markup(content)
        return (html_to_text(text) if looks_like_html(text) else decode_bytes(content)[0]), False
    suffixes = {
        **{sniffed: suffix for sniffed, (_reader, suffix) in _SNIFFED_DOCUMENT_READERS.items()},
        "xls": ".xls", "image": ".img",
    }
    # The system's temporary folder: the content is third-party and never
    # stays in the project (which Google Drive syncs).
    with tempfile.TemporaryDirectory(prefix="gclaude-p7m-") as folder:
        inner = Path(folder) / ("conteudo" + suffixes[kind])
        inner.write_bytes(content)
        if kind in _SNIFFED_DOCUMENT_READERS:
            return _SNIFFED_DOCUMENT_READERS[kind][0](inner), False
        if kind == "xls":
            return light_formats.extract_text_xls(inner), False
        if config.ocr_language:
            return _extract_text_image(inner, config.ocr_language), False
        return "", True


# The stream each old Office program names its document with, inside the OLE
# container (the names are UTF-16 there).
_LEGACY_OLE_STREAMS = (
    ("WordDocument".encode("utf-16-le"), ".doc"),
    ("PowerPoint Document".encode("utf-16-le"), ".ppt"),
    ("VisioDocument".encode("utf-16-le"), ".vsd"),
)
_SPREADSHEET_OLE_STREAMS = ("Workbook\0".encode("utf-16-le"), "\0Book\0".encode("utf-16-le"))


def _legacy_suffix_of_signed(name: str, content: bytes) -> str | None:
    """The extension LibreOffice needs to open this OLE content: the one
    under the signature (`contrato.doc.p7m`), otherwise what the container
    holds. `None` when it is no old Office document (a spreadsheet, a
    message), which other readers take."""
    inner = Path(Path(name).stem).suffix.lower()
    if inner in EXTENSION_CATEGORIES[LEGACY_CATEGORY]:
        return inner
    if any(stream in content for stream in _SPREADSHEET_OLE_STREAMS):
        return None  # a document embedded in a sheet also leaves its stream here
    return next((suffix for stream, suffix in _LEGACY_OLE_STREAMS if stream in content), None)


def _convert_signed(
    config: ProjectConfig, row: dict, source_path: Path, output_dir: Path, ocrmypdf_jobs: int, events: list,
    notes: dict | None = None,
) -> dict:
    """`.p7m`/`.p7s` (ICP-Brasil): the enveloped content is indexed by its
    real type (detected from the bytes) and who signed goes to
    `file_signature`. A detached signature has no content: it is recorded on
    the sibling file and the `.p7s` itself leaves the index."""
    relative_path = row["relative_path"]
    extension = row["extension"].lower()
    signed = light_formats.signed_content_of(source_path.read_bytes())

    def signatures_for(target: str, source: str) -> list[dict]:
        return [
            {"relative_path": target, "source": source, "signer": item.signer,
             "holder_document": item.holder_document, "signed_at": item.signed_at}
            for item in signed.signatures
        ]

    skipped_sql = file_status.MARK_SKIPPED
    if signed.content is None:
        sibling = _detached_sibling(source_path, relative_path)
        return {
            "sql": skipped_sql, "params": (REASON_SIGNATURE_DETACHED, row["id"]), "ocr_applied": False,
            "signatures": signatures_for(sibling, f"detached:{row['name']}") if sibling else [],
        }

    signatures = signatures_for(relative_path, "embedded")
    kind = light_formats.sniff_content_type(signed.content)
    content = signed.content
    if kind == "epub":
        import tempfile

        with tempfile.TemporaryDirectory(prefix="gclaude-p7m-") as folder:
            inner = Path(folder) / "conteudo.epub"
            inner.write_bytes(content)
            content = light_formats.convert_to_pdf_bytes(inner)
        kind = "pdf"
    elif kind == "xls":
        suffix = _legacy_suffix_of_signed(row["name"], content)
        soffice = legacy_office.soffice_path() if suffix else None
        if soffice is not None:
            import tempfile

            with tempfile.TemporaryDirectory(prefix="gclaude-p7m-") as folder:
                inner = Path(folder) / ("conteudo" + suffix)
                inner.write_bytes(content)
                content = legacy_office.convert_to_pdf_bytes(inner, soffice)
            kind = "pdf"

    if kind == "binary":
        workdir.signed_intermediate(output_dir, relative_path, extension, None)
        return {
            "sql": skipped_sql, "params": (REASON_BINARY, row["id"]), "ocr_applied": False,
            "signatures": signatures,
        }
    if kind == "pdf":
        workdir.signed_intermediate(output_dir, relative_path, extension, PDF_CATEGORY)
        needs_ocr, ocr_failed, ocr_applied, page_count = _store_pdf_intermediate(
            config, row["name"], content, output_dir, relative_path, extension, ocrmypdf_jobs, events, row, notes
        )
        sql = file_status.MARK_CONVERTED
        return {
            "sql": sql, "params": (page_count, int(needs_ocr), int(ocr_failed), row["id"]),
            "ocr_applied": ocr_applied, "signatures": signatures,
        }

    try:
        text, ocr_pending = _signed_content_text(kind, content, config)
    except light_formats.LightFormatError:
        if kind != "xls":
            raise
        # OLE that is not a spreadsheet: a type nobody reads, or a `.doc`
        # with no LibreOffice on this computer.
        workdir.signed_intermediate(output_dir, relative_path, extension, None)
        return {
            "sql": skipped_sql, "params": (REASON_BINARY, row["id"]), "ocr_applied": False,
            "signatures": signatures,
        }
    destination = workdir.signed_intermediate(output_dir, relative_path, extension, TEXT_CATEGORY)
    destination.write_text(text, encoding="utf-8")
    is_image = kind == "image"
    if is_image and not ocr_pending:
        events.append((
            "conversion", "info", "log.conversion.ocr_applied",
            {"name": row["name"], "ocr_language": config.ocr_language},
        ))
    sql = file_status.MARK_CONVERTED_ONE_PAGE
    return {
        "sql": sql, "params": (int(is_image), int(ocr_pending), row["id"]),
        "ocr_applied": is_image and not ocr_pending, "signatures": signatures,
    }


@dataclass
class _FileJob:
    """One file on its way through `_process_file`: what every converter
    reads, plus the events and the detected language it fills in."""

    config: ProjectConfig
    row: dict
    ocrmypdf_jobs: int
    source_path: Path
    output_dir: Path
    # (step, level, i18n key, params) — rendered by `_apply_result`, which
    # runs in the main process and has `conn`/`language`; a converter may
    # run in a worker process and never does.
    events: list
    # Language detected here (`file.ocr_lang`, `file.language`): written by
    # `_apply_result`, in the main process.
    notes: dict


# Each converter returns `sql`, `params` and `ocr_applied` (and, for a
# signed file, `signatures`); `_process_file` adds the rest.


def _convert_pdf_file(job: _FileJob) -> dict:
    row = job.row
    destination = workdir.converted_path(job.output_dir, row["relative_path"], workdir.pdf_suffix(row["extension"]))
    needs_ocr, ocr_failed, ocr_applied, page_count = _ocr_pdf_pages(
        job.config, row["name"], job.source_path, destination, job.ocrmypdf_jobs, job.events, row, job.notes
    )
    return {
        "sql": file_status.MARK_CONVERTED,
        "params": (page_count, int(needs_ocr), int(ocr_failed), row["id"]),
        "ocr_applied": ocr_applied,
    }


def _convert_paged_file(job: _FileJob) -> dict:
    # PyMuPDF makes the PDF; from there on it is the PDF path (native
    # text, OCR of the pages without text).
    row = job.row
    needs_ocr, ocr_failed, ocr_applied, page_count = _store_pdf_intermediate(
        job.config, row["name"], light_formats.convert_to_pdf_bytes(job.source_path), job.output_dir,
        row["relative_path"], row["extension"], job.ocrmypdf_jobs, job.events, row, job.notes,
    )
    return {
        "sql": file_status.MARK_CONVERTED,
        "params": (page_count, int(needs_ocr), int(ocr_failed), row["id"]),
        "ocr_applied": ocr_applied,
    }


def _convert_legacy_file(job: _FileJob) -> dict:
    row = job.row
    soffice = legacy_office.soffice_path()
    if soffice is None:
        # LibreOffice could not be obtained (no network): the file does
        # not fail. It stays pending and goes back to the queue on the next
        # conversion; the warning (only once) comes from `convert`.
        return {
            "sql": file_status.MARK_SKIPPED_FOR_RETRY,
            "params": (REASON_COMPONENT_UNAVAILABLE, row["id"]),
            "ocr_applied": False,
        }
    needs_ocr, ocr_failed, ocr_applied, page_count = _store_pdf_intermediate(
        job.config, row["name"], legacy_office.convert_to_pdf_bytes(job.source_path, soffice), job.output_dir,
        row["relative_path"], row["extension"], job.ocrmypdf_jobs, job.events, row, job.notes,
    )
    return {
        "sql": file_status.MARK_CONVERTED,
        "params": (page_count, int(needs_ocr), int(ocr_failed), row["id"]),
        "ocr_applied": ocr_applied,
    }


def _convert_signed_file(job: _FileJob) -> dict:
    signed = _convert_signed(
        job.config, job.row, job.source_path, job.output_dir, job.ocrmypdf_jobs, job.events, job.notes
    )
    return {
        "sql": signed["sql"], "params": signed["params"], "ocr_applied": signed["ocr_applied"],
        "signatures": signed["signatures"],
    }


def _convert_image_file(job: _FileJob) -> dict:
    config, row, name = job.config, job.row, job.row["name"]
    ocr_applied = False
    ocr_failed = False
    plan, short = _row_plan(config, row)
    # An image has a single group; a plan with groups (it does not happen)
    # counts as the languages of all of them.
    languages = "+".join(ocr_detection.plan_models(plan))
    rotate = int(row.get("image_rotate") or 0)
    page_count = 1
    if languages:
        text = _extract_text_image(job.source_path, languages, rotate=rotate)
        page_count = text.count(workdir.PAGE_SEPARATOR) + 1
        held = image_page_count(job.source_path) if page_count == MAX_IMAGE_PAGES else page_count
        if held > page_count:
            job.events.append((
                "conversion", "warning", "log.conversion.image_pages_left_out",
                {"name": name, "pages": held, "limit": page_count},
            ))
        ocr_applied = True
        ocr_failed = short
        if not short and len(text.strip()) < REREAD_MIN_CHARS:
            text, absent = _reread_image(
                job.source_path, text, languages, rotate, row.get("ocr_usable"), job.events, name
            )
            wanted_plan = _plan_with_models(plan, absent) if absent else None
            if wanted_plan:
                job.notes["ocr_lang"] = wanted_plan
                ocr_failed = True
        job.events.append((
            "conversion", "info", "log.conversion.ocr_applied",
            {"name": name, "ocr_language": languages},
        ))
    else:
        # Same as the scanned PDF — no text for now, done again
        # when the OCR language is there.
        text = ""
        ocr_failed = True
    destination = workdir.converted_destination(job.output_dir, row["relative_path"], text_suffix(row["extension"]))
    destination.write_text(text, encoding="utf-8")
    return {
        "sql": file_status.MARK_CONVERTED_IMAGE, "params": (page_count, int(ocr_failed), row["id"]),
        "ocr_applied": ocr_applied,
    }


def _convert_light_file(job: _FileJob) -> dict:
    row = job.row
    category = category_of_extension("." + row["extension"])
    extension = row["extension"].lower()
    has_table = None
    if category == DOCX_CATEGORY:
        text, has_table = _extract_docx(job.source_path)
    else:
        text = _extract_light_text(category, extension, job.source_path)
    destination = workdir.converted_destination(job.output_dir, row["relative_path"], text_suffix(extension))
    destination.write_text(text, encoding="utf-8")
    if has_table is not None:
        workdir.write_table_flag(destination, has_table)
    # An `.mbox` mailbox has one page per message.
    pages = text.count(workdir.PAGE_SEPARATOR) + 1 if category == MBOX_CATEGORY else 1
    return {"sql": file_status.MARK_CONVERTED_TEXT_KEEP_OCR_FLAG, "params": (pages, row["id"]), "ocr_applied": False}


def _convert_uncategorized_file(job: _FileJob) -> dict:
    # Extension with no category ("all" rule). The scan already refused
    # binary content by the first bytes; the check stays here for rows an
    # older version left as `discovered`, but only the start is read to
    # decide — the whole file is read only once it is known to be text.
    with open(job.source_path, "rb") as source_file:
        head = source_file.read(_BINARY_SNIFF_BYTES)
    if looks_binary(head):
        text = ""
    else:
        text = decode_bytes(job.source_path.read_bytes())[0]
    # No category: `text_suffix` gives `.txt`.
    row = job.row
    destination = workdir.converted_destination(job.output_dir, row["relative_path"], text_suffix(row["extension"]))
    destination.write_text(text, encoding="utf-8")
    return {"sql": file_status.MARK_CONVERTED_PLAIN_KEEP_OCR_FLAG, "params": (row["id"],), "ocr_applied": False}


# Category → converter of `_process_file`. Outlook and media are not here:
# they have a queue of their own (`_convert_outlook`, `_convert_media`).
_CONVERTERS: dict[str, Callable[[_FileJob], dict]] = {
    PDF_CATEGORY: _convert_pdf_file,
    PAGED_FORMAT_CATEGORY: _convert_paged_file,
    LEGACY_CATEGORY: _convert_legacy_file,
    SIGNED_CATEGORY: _convert_signed_file,
    IMAGE_CATEGORY: _convert_image_file,
    **{category: _convert_light_file for category in _TEXT_CATEGORIES},
}
_OWN_QUEUE_CATEGORIES = {
    category for category in EXTENSION_CATEGORIES
    if conversion_queue(category) in (QUEUE_OUTLOOK, QUEUE_MEDIA)
}
# Every category has a converter or a queue of its own: a new category with
# neither stops here, at import, instead of being read as raw text.
_MISROUTED = (set(EXTENSION_CATEGORIES) - set(_CONVERTERS) - _OWN_QUEUE_CATEGORIES) | (
    set(_CONVERTERS) & _OWN_QUEUE_CATEGORIES
)
if _MISROUTED:
    raise RuntimeError(f"conversion: categorias sem rota de conversão (ou com duas): {sorted(_MISROUTED)}")


def _process_file(config: ProjectConfig, row: dict, ocrmypdf_jobs: int) -> dict:
    """Converts one file and returns what the main process needs to write to
    the database — never touches `conn`.

    Runs both on the sequential path (direct call) and inside a
    `ProcessPoolExecutor` worker process (via `pickle`, on Windows with
    `spawn`): that's why it's a module-level function, takes only
    serializable arguments (`config` is a plain dataclass; `row` is a
    `dict`, not a `sqlite3.Row`/`sqlite3.Connection`), and never receives
    `conn`.
    """
    category = category_of_extension("." + row["extension"])
    if category is None:
        converter = _convert_uncategorized_file
    elif category in _OWN_QUEUE_CATEGORIES:
        # Outlook and media never get here (`convert` sends them to their own
        # queue); if they did, reading them as raw text would index garbage.
        raise ConversionError(f"{category}: categoria de fila própria fora da fila")
    else:
        converter = _CONVERTERS[category]
    job = _FileJob(
        config=config, row=row, ocrmypdf_jobs=ocrmypdf_jobs,
        source_path=Path(config.source_folder) / row["relative_path"], output_dir=Path(config.output_folder),
        events=[], notes={},
    )
    outcome = converter(job)
    return {
        "id": row["id"],
        "name": row["name"],
        "sql": outcome["sql"],
        "params": outcome["params"],
        "events": job.events,
        "ocr_applied": outcome["ocr_applied"],
        **({"signatures": outcome["signatures"]} if "signatures" in outcome else {}),
        **_language_update(job.notes),
    }


def _language_update(notes: dict) -> dict:
    """The language found in the conversion, for `_apply_result` to write (and
    the sample, for the main process to decide the language:
    `_resolve_language`)."""
    update: dict = {}
    if notes.get("ocr_lang") or notes.get("language"):
        update["language_update"] = (notes.get("ocr_lang"), notes.get("language"))
    if notes.get("language_sample"):
        update["language_sample"] = notes["language_sample"]
        update["ocr_used"] = notes.get("ocr_used") or ""
    return update


def _resolve_language(info: dict) -> tuple[tuple[str | None, str | None] | None, bool]:
    """`(language_update, redo)`. For the formats that detect in the worker
    (`_detect_in_worker`), the language of the sample is decided here, in
    the main process; if the OCR was done without the model of that
    language, the right plan stays in `file.ocr_lang` and `ocr_failed`
    brings the file back on the next conversion."""
    update = info.get("language_update")
    sample = info.get("language_sample")
    if not sample:
        return update, False
    found = language_detect.detect_languages(sample)
    if not found:
        return update, False
    wanted = language_detect.tesseract_languages(found, sample)
    used = ocr_detection.plan_models(info.get("ocr_used"))
    redo = bool(info.get("ocr_applied")) and not _covers(used, wanted)
    return ("+".join(wanted) or None, ",".join(found)), redo


def _covers(used: list[str], wanted: list[str]) -> bool:
    """Whether the OCR done with `used` read what `wanted` asks for: each
    model asked for is there, or the model of its script is (put there when
    the one of the language was missing; then the file already came back
    marked by the worker)."""
    present = set(used)
    for model in wanted:
        if model in present:
            continue
        script = language_detect.model_script(model)
        if script is None or language_detect.script_model(script) not in present:
            return False
    return True


def _store_signatures(conn, signatures) -> None:
    """Writes the signers read from a `.p7m`/`.p7s` to `file_signature`, on
    the signed file. Redoing the conversion replaces what the same source
    wrote before (each detached `.p7s` has its own)."""
    if not signatures:
        return
    ids: dict[str, int | None] = {}
    for item in signatures:
        path = item["relative_path"]
        if path not in ids:
            found = conn.execute("SELECT id FROM file WHERE relative_path = ?", (path,)).fetchone()
            ids[path] = found["id"] if found is not None else None
    cleared: set[tuple[int, str]] = set()
    for item in signatures:
        file_id = ids[item["relative_path"]]
        if file_id is None:
            continue
        if (file_id, item["source"]) not in cleared:
            conn.execute(
                "DELETE FROM file_signature WHERE file_id = ? AND source = ?", (file_id, item["source"])
            )
            cleared.add((file_id, item["source"]))
        conn.execute(
            "INSERT INTO file_signature (file_id, signer, holder_document, signed_at, source)"
            " VALUES (?, ?, ?, ?, ?)",
            (file_id, item["signer"], item["holder_document"], item["signed_at"], item["source"]),
        )


def _apply_result(writer: BatchWriter, result: ConversionResult, info: dict, language: str | None = None) -> None:
    # Outside the writer's operation: the first detection loads the model.
    language_update, redo = _resolve_language(info)

    def op(conn) -> None:
        conn.execute(info["sql"], info["params"])
        if language_update:
            ocr_lang, detected = language_update
            conn.execute(
                "UPDATE file SET ocr_lang = COALESCE(?, ocr_lang), language = COALESCE(?, language) WHERE id = ?",
                (ocr_lang, detected, info["id"]),
            )
        if redo:
            conn.execute("UPDATE file SET ocr_failed = 1 WHERE id = ?", (info["id"],))
        _store_signatures(conn, info.get("signatures", ()))
        for step, level, key, params in info["events"]:
            record_event(conn, step, level, key, params, language=language, commit=False)

    writer.add(op)
    # A file that leaves the index (detached signature, unreadable mailbox)
    # was not converted: counting it would make the log overstate the work.
    if info["sql"] not in _SKIPPED_SQL:
        result.converted += 1
    result.ocr_applied += int(info["ocr_applied"])


_SKIPPED_SQL = frozenset({file_status.MARK_SKIPPED, file_status.MARK_SKIPPED_FOR_RETRY})


def _record_failure(
    writer: BatchWriter, result: ConversionResult, row, error_message: str, language: str | None = None,
    ocr_failed: bool = False,
) -> None:
    error_message = error_message[:ERROR_MESSAGE_CHAR_LIMIT]

    def op(conn) -> None:
        conn.execute(
            file_status.MARK_CONVERSION_FAILED,
            (error_message, int(ocr_failed), row["id"]),
        )
        record_event(
            conn, "conversion", "error", "log.conversion.failed",
            {"name": row["name"], "error": error_message}, language=language, commit=False,
        )

    writer.add(op)
    result.failed += 1


def _record_event_op(step: str, level: str, key: str, params: dict | None = None, language: str | None = None):
    return lambda conn: record_event(conn, step, level, key, params, language=language, commit=False)


def _convert_sequential(
    conn, config: ProjectConfig, rows, ocrmypdf_jobs: int, should_stop, result, language: str | None = None
) -> None:
    """Economy mode and single files: one file at a time, in this process.

    Under the same `ResilientPool` as the parallel path, with a
    `DaemonThreadExecutor` instead of worker processes. A file frozen on
    Google Drive is abandoned at its deadline instead of freezing the step,
    and the rest of the behaviour (deadlines, retries, stall detection)
    is the parallel path's."""
    _convert_guarded(
        conn, config, rows, 1, ocrmypdf_jobs, should_stop, result, language, DaemonThreadExecutor,
    )


def _convert_in_parallel(
    conn, config: ProjectConfig, rows, workers: int, ocrmypdf_jobs: int, should_stop, result,
    language: str | None = None,
) -> None:
    _convert_guarded(
        conn, config, rows, workers, ocrmypdf_jobs, should_stop, result, language,
        lambda: ProcessPoolExecutor(max_workers=workers, initializer=no_window.install),
    )


def _convert_guarded(
    conn, config: ProjectConfig, rows, workers: int, ocrmypdf_jobs: int, should_stop, result,
    language: str | None, executor_factory: Callable[[], object],
) -> None:
    """One file per worker (a process, or a daemon thread in economy mode,
    see `_convert_sequential`). `sqlite3.Connection` never crosses a
    process boundary — each worker only returns the result (a serializable
    dict); the one that always writes to the database is this main process.

    `initializer=no_window.install`: each worker is `spawn`ed as a fresh
    interpreter, so the main process's console-window suppression does not
    carry over on its own. A worker that handles an image calls
    `pytesseract`, which starts `tesseract.exe` through a `subprocess.Popen`
    of its own that we do not control — without the initializer that is one
    visible console window per image.

    `ResilientPool` (see `worker_pool.py`) instead of a bare
    `with ProcessPoolExecutor(...)`, whose exit waits forever for workers
    stuck on a Google Drive file, and `BatchWriter` instead of one commit
    per file."""
    writer = BatchWriter(conn)
    crash_reported = False

    def on_restart(reason: str, row) -> None:
        nonlocal crash_reported
        if reason == "stalled":
            writer.add(_record_event_op(
                "conversion", "warning", "log.worker_restarted",
                {"name": row["name"], "minutes": _minutes(deadline_for_size(row["size"]))}, language,
            ))
        elif not crash_reported:
            # A worker died (e.g. `MemoryError` on a large PDF) and took the
            # pool down with it. The pool is
            # rebuilt and the files it held are tried again; a file caught
            # in two crashes keeps its 'discovered' status for the next run
            # instead of being failed, since a crash does not say which
            # file caused it.
            crash_reported = True
            writer.add(_record_event_op("conversion", "error", "log.pool_broken", language=language))

    def submit(executor, row):
        return executor.submit(call_releasing_frames, _process_file, config, dict(row), ocrmypdf_jobs)

    try:
        with ResilientPool(
            executor_factory,
            workers,
            deadline_for=lambda row: deadline_for_size(row["size"]),
            should_stop=should_stop,
            on_restart=on_restart,
            on_idle=writer.flush_if_due,
        ) as pool:
            for outcome in pool.run(rows, submit):
                row = outcome.item
                if outcome.kind == OK:
                    _apply_result(writer, result, outcome.value, language=language)
                elif outcome.kind == ERROR:
                    _record_failure(
                        writer, result, row, str(outcome.value), language=language,
                        ocr_failed=isinstance(outcome.value, OcrError),
                    )
                elif outcome.kind == TIMED_OUT:
                    _record_failure(
                        writer, result, row,
                        translate(language or DEFAULT_LANGUAGE, "error.file_timed_out", minutes=_minutes(outcome.value)),
                        language=language,
                    )
                # CRASHED: left 'discovered' on purpose (see `on_restart`).
        writer.flush()
    except PoolStalledError as exc:
        writer.add(_record_event_op(
            "conversion", "error", "log.pool_stalled", {"name": exc.item["name"]}, language,
        ))
        writer.flush()
        raise StepStalledError(
            translate(language or DEFAULT_LANGUAGE, "log.pool_stalled", name=exc.item["name"])
        ) from exc
    except BaseException as exc:
        # Work already done is good whatever went wrong elsewhere; a database
        # error, though, means the batch itself cannot be trusted.
        if isinstance(exc, sqlite3.Error):
            writer.discard()
        else:
            try:
                writer.flush()
            except Exception:
                writer.discard()
        raise


def _minutes(seconds: float) -> int:
    return max(1, round(seconds / 60))


@dataclass(frozen=True)
class _ExternalComponent:
    """The external component the files of a category depend on.

    `display_name`: how the log shows it (a stored parameter of the events).
    `ready`: whether it is on this machine now, without the network.
    `obtain`: downloads what is missing (`should_stop`, `on_download`)."""

    display_name: str
    ready: Callable[[], bool]
    obtain: Callable[..., object]


# Category → external component. A category not listed here depends on
# none. The order is the one in which `_obtain_held_components` tries to
# obtain them. The functions are called through the module name at call time
# (the test suite swaps them).
_CATEGORY_COMPONENTS: dict[str, _ExternalComponent] = {
    LEGACY_CATEGORY: _ExternalComponent(
        "LibreOffice",
        lambda: legacy_office.soffice_path() is not None,
        lambda **fetch: legacy_office.ensure_available(**fetch),
    ),
    MEDIA_CATEGORY: _ExternalComponent(
        "ffmpeg/whisper.cpp",
        lambda: media.tools_present(),
        lambda **fetch: media.prepare(**fetch),
    ),
}


def component_ready(extension: str) -> bool:
    """Whether the component a file of this extension depends on is on this
    machine now: LibreOffice (the downloaded one or one of the system) for
    the legacy formats, ffmpeg/whisper.cpp/model for media. Never uses the
    network. An extension that depends on no component: `True`.

    It is the same question the conversion asks before marking the file as
    `component_unavailable`; if the two disagreed, the update plan would
    point at the file, the conversion would mark it again, and the group
    would lose its windows on every run. With the answer `False`, the plan
    leaves the waiting file alone even if it has been edited, without
    reading the bytes (`update_plan.detect_changes`)."""
    component = _CATEGORY_COMPONENTS.get(category_of_extension("." + extension.lstrip(".")))
    return True if component is None else component.ready()


def _groups_with_windows(conn) -> set[str]:
    return {row[0] for row in conn.execute("SELECT DISTINCT group_key FROM window")}


def _waiting_component(row, windowed: set[str]) -> bool:
    """A file that waits for a component in a group that already has windows.

    It stays out of the queue, like the `extracted` file whose OCR failed:
    the new pages would land in the middle of the group without the windows
    being redone. What brings it back is the update plan, which only points
    at it when the component is on this machine
    (`update_plan.detect_changes`) and then redoes the windows of the group
    along with it. Edited while it waits, it keeps waiting: the scan writes
    only the new bytes (`scanning._record_scanned_file`), so that nothing
    takes it out of here without going through the plan."""
    return is_waiting_component(row["status"], row["error"]) and row["group_key"] in windowed


def _ocr_retry_candidates(conn) -> tuple[list, list[str]]:
    """`(rows to requeue, names held back)` — see `requeue_ocr_failures`.
    Files waiting for a component in a group with windows are in neither
    list (`components_held_back`)."""
    has_windows = conn.execute("SELECT 1 FROM window LIMIT 1").fetchone() is not None
    windowed = _groups_with_windows(conn) if has_windows else set()
    marks, finished = file_status.in_params(file_status.CONVERSION_FINISHED)
    rows = conn.execute(
        "SELECT id, name, status, error, group_key, extension, size FROM file WHERE ocr_failed = 1"
        f" AND (status IN ({marks})"
        # A `skipped` file only goes back to the queue if it was the missing
        # component that left it so; what the scan refused (secret, binary,
        # archive…) is never reopened through here.
        f" OR {file_status.WAITING_COMPONENT_SQL}) ORDER BY relative_path",
        (*finished, *file_status.WAITING_COMPONENT_PARAMS),
    ).fetchall()
    rows = [row for row in rows if not _waiting_component(row, windowed)]
    requeue = [row for row in rows if not (row["status"] == file_status.EXTRACTED and has_windows)]
    held_back = [row["name"] for row in rows if row["status"] == file_status.EXTRACTED and has_windows]
    return requeue, held_back


def components_held_back(conn) -> list:
    """The files that wait for a component outside the queue (see
    `_waiting_component`), in path order."""
    windowed = _groups_with_windows(conn)
    if not windowed:
        return []
    rows = conn.execute(
        "SELECT id, name, status, error, group_key, extension FROM file"
        f" WHERE {file_status.WAITING_COMPONENT_SQL} ORDER BY relative_path",
        file_status.WAITING_COMPONENT_PARAMS,
    ).fetchall()
    return [row for row in rows if _waiting_component(row, windowed)]


def ocr_retry_files(conn) -> list:
    """The files the next conversion will send back to the queue (`id`,
    `size`...) — the Execution screen counts them as pending conversion."""
    return _ocr_retry_candidates(conn)[0]


def ocr_retry_count(conn) -> int:
    """How many files the next conversion will send back to the queue."""
    return len(ocr_retry_files(conn))


def requeue_ocr_failures(conn, language: str | None = None) -> int:
    """Sends every file whose OCR failed (`file.ocr_failed = 1`) back to
    'discovered', so this conversion tries it again. Only OCR
    failures: a corrupt or protected file would fail the same way forever.

    The flag goes with the return to the queue (`reset_to_discovered`) and
    the conversion sets it again when OCR fails again, so a file that keeps
    failing is retried on every run — at the cost of one more attempt.

    An 'extracted' file is only requeued while the project has no windows.
    Its pages are already inside window text files, which the windows step
    never rewrites (`prepare_windows` keeps a `.txt` that exists); sending
    it back would silently leave the old blank pages in those windows.
    Those files are named in a warning instead — the project update is the
    path that discards windows correctly. A file waiting for a component in
    a group with windows is held the same way (`components_held_back`)."""
    rows, held_back = _ocr_retry_candidates(conn)
    requeued = 0
    try:
        for row in rows:
            remove_from_search(conn, row["id"])
            conn.execute("DELETE FROM page WHERE file_id = ?", (row["id"],))
            # Unlike a changed file (`invalidation._apply`), keeps `ocr_lang`/`language`: the bytes
            # are the same, and `ocr_lang` is the plan this retry exists to apply.
            file_status.reset_to_discovered(conn, row["id"], keep=file_status.KEEP_SAME_BYTES)
            requeued += 1
        if requeued:
            record_event(
                conn, "conversion", "info", "log.conversion.ocr_retry",
                {"count": requeued}, language=language, commit=False,
            )
        if held_back:
            record_event(
                conn, "conversion", "warning", "log.conversion.ocr_retry_held",
                {"count": len(held_back), "names": ", ".join(held_back[:20])},
                language=language, commit=False,
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return requeued


def component_display_name(name: str) -> str:
    """The name of a manifest component as the log shows it."""
    if name == legacy_office.COMPONENT_NAME:
        return _CATEGORY_COMPONENTS[LEGACY_CATEGORY].display_name
    return media.DISPLAY_NAMES.get(name, name)


def _announce_download(conn, language):
    """The `on_download` of `components.ensure`: before a download of
    hundreds of megabytes starts, the log says what is coming and how large
    it is. Without it the conversion sits still, with no notice, for
    minutes."""
    def on_download(component) -> None:
        record_event(
            conn, "conversion", "info", "log.conversion.component_downloading",
            {"component": component_display_name(component.name), "size_mb": max(1, round(component.size / 1_000_000))},
            language=language,
        )

    return on_download


def _obtain_held_components(conn, should_stop, language) -> None:
    """Tries to obtain the component of the files that wait outside the queue
    (`components_held_back`) and says in the log why they were left out.

    Without this nobody else would ask for the download: only the conversion
    queue calls `legacy_office.ensure_available`/`media.prepare`, and these
    files do not go back to the queue. With the component obtained here, the
    next run (or "Atualizar") points at them as changed and redoes the
    windows of the group."""
    held = components_held_back(conn)
    if not held:
        return
    fetch = {"should_stop": should_stop, "on_download": _announce_download(conn, language)}
    for category, component in _CATEGORY_COMPONENTS.items():
        names = [row["name"] for row in held if category_of_extension("." + row["extension"]) == category]
        if not names or (should_stop is not None and should_stop()):
            continue
        try:
            component.obtain(**fetch)
        except Exception:
            # `ensure` never raises; this is only so that something unforeseen
            # here does not bring down the conversion of the other files.
            pass
        if should_stop is not None and should_stop():
            return
        record_event(
            conn, "conversion", "warning", "log.conversion.component_held",
            {"component": component.display_name, "count": len(names), "names": ", ".join(names[:20])},
            language=language,
        )


def _convert_heavy(conn, config: ProjectConfig, heavy, should_stop, result, language) -> None:
    """The files that may need OCR, one per physical core."""
    workers = workers_for(config.parallelism)
    # With 0 or 1 file there's nothing to parallelize — spawning processes
    # would cost more than processing directly (Windows' `spawn` has a real
    # startup cost), so the sequential path is used even with an
    # "automatic"/"maximum" mode configured.
    if workers <= 1 or len(heavy) <= 1:
        # With no pool of processes competing for the same cores, `--jobs 1`
        # avoids the whole problem below at no cost (it's a single file).
        _convert_sequential(conn, config, heavy, 1, should_stop, result, language=language)
    else:
        # Each pool worker runs its own `ocrmypdf --jobs N`. The two axes of
        # parallelism (pool processes x ocrmypdf threads) multiply: using the
        # same value for both gives, in "maximum" mode with 8 cores,
        # 8 processes x `--jobs 8` = up to 64 simultaneous tesseracts
        # competing for 8 cores. That setting measured a 6.73x gain with
        # 3-page PDFs, which take little RAM per file; a real scanned
        # collection has far more pages per file, and memory per tesseract
        # scales by a different order of magnitude. Since one worker running
        # out of memory takes down the whole pool, overallocating threads is
        # doubly risky. Splitting the physical cores across the pool's
        # workers keeps the product (processes x jobs) close to the machine's
        # core count.
        #
        # Floor of 2, not 1: dividing with no floor gives `--jobs 1` in
        # "maximum" mode (physical // workers = 8 // 8), which measured as
        # too conservative: the gain drops from 6.43x to 5.06x (a 27% drop)
        # on a corpus of 12 3-page PDFs. With a floor of 2, 8 workers x 2
        # jobs = 16 threads on 8 cores: 2x oversubscription, the usual
        # pattern for a mixed CPU/IO workload, far from the 64 tesseracts of
        # equal values on both axes.
        ocrmypdf_jobs = max(2, _physical_cores() // workers)
        _convert_in_parallel(conn, config, heavy, workers, ocrmypdf_jobs, should_stop, result, language=language)


# --- Outlook (`.pst`, `.ost`) ---------------------------------------------------------


def _pdf_native_text(data: bytes) -> str:
    """The native text of a PDF (no OCR: a scanned attachment is not read)."""
    document = fitz.open(stream=data, filetype="pdf")
    try:
        return "\n".join(page.get_text() for page in document)
    finally:
        document.close()


def _renamed_for(path: Path, accepted: set[str], canonical: str) -> Path:
    """The attachment with the extension the extractor of the real type
    expects, when the one in its name is not one of them (the real type
    rules, not the name)."""
    if path.suffix.lower() in accepted:
        return path
    target = path.with_name(path.stem + canonical)
    path.replace(target)
    return target


def _attachment_text(path: Path, config: ProjectConfig, original_name: str | None = None) -> str | None:
    """The text of an attachment written to `path`, by the extractor of its
    real type (from the bytes, not the name). `None` when the type is not
    read: an archive (still ignored, as in the inventory), binary,
    executable, key, or an image with no OCR language.

    The same rule as the scan applies (`index_decision`): the original name
    of the attachment (`.env`, `id_rsa`, `.pfx`…) and the start of the
    content (a private key) bar the attachment; and the extracted text goes
    through the private key check again, because a container (DOCX, PDF)
    hides it from the first bytes."""
    name = original_name or path.name
    head = path.read_bytes()[:HEAD_BYTES] if path.stat().st_size else b""
    # `binary` does not bar here: an attachment with an odd extension but the
    # content of a PDF or DOCX counts by its real type, and what is really
    # binary the sniffer (`sniff_content_type`) refuses just below.
    # The original name and the name written to disk: if either is refused,
    # the attachment is refused.
    for candidate in (name, path.name):
        reason = index_decision(candidate, head, config.extensions)
        if reason is not None and reason != REASON_BINARY:
            return None
    text = _extract_attachment_text(path, config)
    if text and has_private_key_marker(text.encode("utf-8", errors="ignore")):
        return None
    return text


# Extensions with which the extractor of each sniffed type reads the
# attachment without renaming it (`_renamed_for`); RTF is read with whatever
# name it has. An `.xls` with ZIP bytes is renamed to `.xlsx`. ODF has only
# the ZIP formats: the `.fod*` of the category are XML and are never sniffed
# as `odf`.
_ATTACHMENT_ACCEPTED_EXTENSIONS: dict[str, set[str]] = {
    "docx": EXTENSION_CATEGORIES[DOCX_CATEGORY],
    "xlsx": EXTENSION_CATEGORIES[XLSX_CATEGORY] - {".xls"},
    "pptx": EXTENSION_CATEGORIES[PPTX_CATEGORY],
    "odf": {".odt", ".ods", ".odp", ".odg"},
}
# The OLE2 container read as a spreadsheet. `.xlt` (the old Excel template)
# is in no category, but may arrive as an attachment.
_XLS_ATTACHMENT_EXTENSIONS = (".xls", ".xlt")


def _extract_attachment_text(path: Path, config: ProjectConfig) -> str | None:
    # `file_extension` (and not `Path.suffix`): `.env` is an extension, not a name.
    extension = file_extension(path.name)
    if (
        extension in ARCHIVE_EXTENSIONS or extension in ALWAYS_BLOCKED_EXTENSIONS
        or extension in SECRET_EXTENSIONS or extension in GOOGLE_DOC_EXTENSIONS
        or extension in EXTENSION_CATEGORIES[OUTLOOK_CATEGORY] or extension in EXTENSION_CATEGORIES[MBOX_CATEGORY]
        or extension in EXTENSION_CATEGORIES[MEDIA_CATEGORY]
    ):
        return None
    data = path.read_bytes()
    kind = light_formats.sniff_content_type(data)
    if kind == "pdf":
        return _pdf_native_text(data)
    if kind in _SNIFFED_DOCUMENT_READERS:
        reader, suffix = _SNIFFED_DOCUMENT_READERS[kind]
        accepted = _ATTACHMENT_ACCEPTED_EXTENSIONS.get(kind)
        return reader(path if accepted is None else _renamed_for(path, accepted, suffix))
    if kind == "epub":
        return _pdf_native_text(light_formats.convert_to_pdf_bytes(_renamed_for(path, {".epub"}, ".epub")))
    if kind == "image":
        if not config.ocr_language:
            return None
        return _extract_text_image(path, config.ocr_language)
    if kind == "xls":
        # The old OLE2 container: the name tells whether it is a spreadsheet,
        # a message or a legacy Office document (the last only if LibreOffice
        # is already there).
        if extension in _XLS_ATTACHMENT_EXTENSIONS:
            return light_formats.extract_text_xls(path, data)
        if extension == ".msg":
            return _extract_text_msg(path)
        if extension in EXTENSION_CATEGORIES[LEGACY_CATEGORY]:
            soffice = legacy_office.soffice_path()
            if soffice is not None:
                return _pdf_native_text(legacy_office.convert_to_pdf_bytes(path, soffice))
        return None
    if kind == "text":
        if extension == ".eml":
            return _extract_text_eml(path)
        if extension in EXTENSION_CATEGORIES[SUBTITLE_CATEGORY]:
            return light_formats.extract_text_subtitles(path)
        if extension in EXTENSION_CATEGORIES[CAD_CATEGORY]:
            return light_formats.extract_text_dxf(path)
        if extension in EXTENSION_CATEGORIES[WEB_DATA_CATEGORY]:
            return _extract_text_web(path, extension.lstrip("."))
        return decode_bytes(data)[0]
    return None


# How long the reading of an Outlook file may go without a sign of progress
# before it is ended. A sign is given at every message and every attachment,
# and the slowest single step is the OCR of one image attachment
# (`IMAGE_OCR_TIMEOUT_S`), so this is three times the slowest honest step.
OUTLOOK_STALL_SECONDS = 900.0


def _run_outlook_file(config: ProjectConfig, row: dict, should_stop) -> dict | None:
    """`_process_outlook` in a process of its own (`isolated_call`): the
    native reader and the attachment extractors work on a third-party file,
    and a crash or a hang there must not take the server with it. `None`
    when Stop was asked."""
    try:
        return isolated_call.run_isolated(
            _process_outlook, (config, row), stall_seconds=OUTLOOK_STALL_SECONDS, should_stop=should_stop,
        )
    except isolated_call.IsolatedCallStopped:
        return None


def _process_outlook(config: ProjectConfig, row: dict, should_stop, heartbeat=None) -> dict | None:
    """Converts a `.pst`/`.ost`; `None` when Stop was asked (the file stays
    `discovered` and the next conversion resumes from the message where it
    stopped). One file at a time: the streamed reading and the resuming
    depend on a single owner of the partial file. Never opens the project
    database: the caller writes what this returns.

    `heartbeat` is called at every message and every attachment, for the
    side that watches this call from another process."""
    name = row["name"]
    relative_path = row["relative_path"]
    extension = row["extension"].lower()
    output_dir = Path(config.output_folder)
    source_path = Path(config.source_folder) / relative_path
    destination = workdir.converted_destination(output_dir, relative_path, text_suffix(extension))
    attachments_root = workdir.attachments_folder(output_dir, relative_path)
    events: list[tuple[str, str, str, dict]] = []
    notes: Counter = Counter()

    def on_note(kind: str, params: dict) -> None:
        notes[kind] += 1

    def attachment_text(path: Path, name: str) -> str | None:
        if heartbeat is not None:
            heartbeat()
        return _attachment_text(path, config, name)

    try:
        result = outlook.convert_pst(
            source_path, destination, attachments_root, attachment_text,
            should_stop=should_stop, on_note=on_note, heartbeat=heartbeat,
        )
    except resumable.Interrupted:
        return None
    except outlook.ReaderUnavailable:
        return {
            "id": row["id"], "name": name, "events": [], "ocr_applied": False, "unavailable": True,
            "sql": file_status.MARK_SKIPPED,
            "params": (REASON_UNSUPPORTED, row["id"]),
        }
    if result.truncated == "messages":
        events.append((
            "conversion", "warning", "log.conversion.outlook_truncated",
            {"name": name, "limit": outlook.MAX_MESSAGES},
        ))
    elif result.truncated == "output":
        events.append((
            "conversion", "warning", "log.conversion.outlook_output_limit",
            {"name": name, "limit_mb": outlook.MAX_OUTPUT_BYTES // (1024 * 1024)},
        ))
    if notes["attachment_too_large"]:
        events.append((
            "conversion", "warning", "log.conversion.outlook_attachments_skipped",
            {"name": name, "count": notes["attachment_too_large"]},
        ))
    if notes["attachment_unreadable"]:
        events.append((
            "conversion", "warning", "log.conversion.outlook_attachments_unreadable",
            {"name": name, "count": notes["attachment_unreadable"]},
        ))
    if result.unreadable:
        events.append((
            "conversion", "warning", "log.conversion.outlook_items_unreadable",
            {"name": name, "count": result.unreadable},
        ))
    return {
        "id": row["id"], "name": name, "events": events, "ocr_applied": False,
        "sql": file_status.MARK_CONVERTED_TEXT_KEEP_OCR_FLAG,
        "params": (result.pages, row["id"]),
    }


def _convert_outlook(conn, config: ProjectConfig, rows, should_stop, result, language) -> None:
    """One Outlook file at a time, each in a process of its own
    (`_run_outlook_file`), with no deadline per file (a `.pst` of tens of
    gigabytes takes the time it takes; Stop applies at every message), but
    ended when it gives no sign of progress for `OUTLOOK_STALL_SECONDS`.
    Without the reading library the files are skipped with the reason
    `unsupported` and the log says so once."""
    writer = BatchWriter(conn)
    unavailable = 0
    try:
        for row in rows:
            if should_stop is not None and should_stop():
                break
            try:
                info = _run_outlook_file(config, dict(row), should_stop)
            except Exception as exc:
                _record_failure(writer, result, row, str(exc) or exc.__class__.__name__, language=language)
                continue
            if info is None:
                break
            if info.get("unavailable"):
                unavailable += 1
            _apply_result(writer, result, info, language=language)
        if unavailable:
            writer.add(_record_event_op(
                "conversion", "warning", "log.conversion.outlook_unavailable", {"count": unavailable}, language,
            ))
    finally:
        try:
            writer.flush()
        except Exception:
            writer.discard()


def _process_media(config: ProjectConfig, row: dict, tools: media.Toolset, should_stop, on_estimate) -> dict | None:
    """Transcribes an audio or video file; `None` when Stop was asked (the
    file stays `discovered` and the next conversion resumes from the segment
    where it stopped). Runs in this process: the resuming depends on a
    single owner of the partial file."""
    name = row["name"]
    relative_path = row["relative_path"]
    extension = row["extension"].lower()
    output_dir = Path(config.output_folder)
    source_path = Path(config.source_folder) / relative_path
    destination = workdir.converted_destination(output_dir, relative_path, text_suffix(extension))
    work = workdir.media_work_folder(output_dir, relative_path)
    try:
        outcome = media.transcribe(source_path, destination, work, tools, should_stop, on_estimate)
    except resumable.Interrupted:
        return None
    except media.Postponed:
        # It went past the expected time: the progress is kept and the file
        # stays in the queue (`discovered`) for the next conversion, which
        # resumes from it.
        return {"postponed": True, "name": name}
    except media.MediaRefused:
        # A playlist or a script disguised as media: it is not read.
        return {
            "id": row["id"], "name": name, "events": [], "ocr_applied": False,
            "sql": file_status.MARK_SKIPPED,
            "params": (REASON_UNSUPPORTED, row["id"]),
        }
    events: list[tuple[str, str, str, dict]] = []
    if outcome.no_audio:
        events.append(("conversion", "warning", "log.conversion.media_no_audio", {"name": name}))
    if outcome.language:
        events.append((
            "conversion", "info", "log.conversion.media_language",
            {"name": name, "lang": outcome.language},
        ))
    if outcome.truncated:
        events.append((
            "conversion", "warning", "log.conversion.media_truncated",
            {"name": name, "hours": media.MAX_AUDIO_SECONDS // 3600, "limit_mb": media.MAX_OUTPUT_BYTES // (1024 * 1024)},
        ))
    return {
        "id": row["id"], "name": name, "events": events, "ocr_applied": False,
        "sql": file_status.MARK_CONVERTED_TEXT_CLEAR_OCR_FLAG,
        "params": (outcome.pages, row["id"]),
        # The spoken language (whisper) goes to `file.language`, like that
        # of any document.
        **({"language_update": (None, outcome.language)} if outcome.language else {}),
    }


def _convert_media(conn, config: ProjectConfig, rows, should_stop, result, language) -> None:
    """Audio and video (`midia`) through ffmpeg and whisper.cpp, one file at
    a time, in this process, with no fixed deadline per file (each has its
    own, proportional to its duration; Stop applies at every segment).

    The components and the model chosen for the computer are downloaded
    here, only because the collection has media selected. Without them (no
    network, download refused) nothing fails: each file stays pending, the
    conversion tries again on every run (`requeue_ocr_failures`, or
    `_obtain_held_components` when the group already has windows) and the
    log says once what was missing."""
    found, missing = media.prepare(should_stop=should_stop, on_download=_announce_download(conn, language))
    if found is None and should_stop is not None and should_stop():
        # Stop in the middle of the download: the files stay in the queue.
        return
    writer = BatchWriter(conn)
    if found is None:
        def mark(row):
            return lambda c: c.execute(
                file_status.MARK_SKIPPED_FOR_RETRY, (REASON_COMPONENT_UNAVAILABLE, row["id"]),
            )

        try:
            for row in rows:
                writer.add(mark(row))
            writer.add(_record_event_op(
                "conversion", "warning", "log.conversion.media_component_unavailable",
                {"component": ", ".join(missing), "count": len(rows)}, language,
            ))
            writer.flush()
        except Exception:
            writer.discard()
        return

    def announce(name):
        def on_estimate(info: dict) -> None:
            record_event(
                conn, "conversion", "info", "log.conversion.media_estimate",
                {
                    "name": name, "model": info["model"], "device": "GPU (Vulkan)" if info["vulkan"] else "CPU",
                    "duration": media.format_clock(info["duration"]),
                    "minutes": max(1, round(info["estimate"] / 60)),
                },
                language=language,
            )

        return on_estimate

    try:
        for row in rows:
            if should_stop is not None and should_stop():
                break
            try:
                info = _process_media(config, dict(row), found, should_stop, announce(row["name"]))
            except Exception as exc:
                _record_failure(writer, result, row, str(exc) or exc.__class__.__name__, language=language)
                continue
            if info is None:
                break
            if info.get("postponed"):
                record_event(
                    conn, "conversion", "warning", "log.conversion.media_postponed",
                    {"name": info["name"]}, language=language,
                )
                continue
            _apply_result(writer, result, info, language=language)
    finally:
        try:
            writer.flush()
        except Exception:
            writer.discard()


def _convert_legacy(conn, config: ProjectConfig, rows, should_stop, result, language) -> None:
    """`.doc`, `.ppt`, `.wpd`… through LibreOffice, one at a time, in this
    process.

    The component is downloaded here, only because the collection has one of
    these files. Without it (no network, download refused) nothing fails:
    each file stays pending (`_process_file`), the conversion tries again on
    every run (`requeue_ocr_failures`, or `_obtain_held_components` when the
    group already has windows) and the log says once what was missing."""
    soffice = legacy_office.ensure_available(should_stop=should_stop, on_download=_announce_download(conn, language))
    if should_stop is not None and should_stop():
        # Stop in the middle of the download: the files stay in the queue,
        # without the "no internet" warning, which would not be true.
        return
    if soffice is None:
        record_event(
            conn, "conversion", "warning", "log.conversion.component_unavailable",
            {"component": _CATEGORY_COMPONENTS[LEGACY_CATEGORY].display_name, "count": len(rows)}, language=language,
        )
    _convert_sequential(conn, config, rows, _legacy_ocr_jobs(config), should_stop, result, language=language)


def _legacy_ocr_jobs(config: ProjectConfig) -> int:
    """`--jobs` for the OCR of a legacy file. The files go one at a time, so
    half the cores is safe — except in "economy" mode, which promises one
    core, as the rest of the conversion does."""
    if workers_for(config.parallelism) <= 1:
        return 1
    return max(1, _physical_cores() // 2)


# --- OCR language per file ----------------------------------------------------------

# Categories the detection pass opens before the OCR. The others of the heavy
# queue only become PDF in the conversion and detect there
# (`_detect_in_worker`).
_DETECTABLE_CATEGORIES = frozenset({PDF_CATEGORY, IMAGE_CATEGORY})
_DETECT_IN_WORKER_CATEGORIES = frozenset({PAGED_FORMAT_CATEGORY, SIGNED_CATEGORY, LEGACY_CATEGORY})
# How many texts of a group are read to give the language of the group to a
# scanned file with little text, and how much of each one.
_GROUP_SAMPLE_FILES = 5
_GROUP_SAMPLE_CHARS = 4000


def _ensure_models(models: list[str], tesseract: str | None) -> list[str]:
    """`ocr_languages.ensure` for these models; returns the ones still
    missing.

    `ensure` only points Tesseract at the private folder when nothing is
    missing; with one language impossible to download, the others
    (downloaded there) would stay invisible. So, when any is missing, what
    did come is ensured again, without downloading."""
    from . import ocr_languages

    models = [model for model in dict.fromkeys(models) if model]
    if not models:
        return []
    missing = ocr_languages.ensure("+".join(models), tesseract)
    obtained = [model for model in models if model not in missing]
    if missing and obtained:
        ocr_languages.ensure("+".join(obtained), tesseract, download=False)
    return missing


def _run_detection(
    config: ProjectConfig, rows: list[dict], present: frozenset[str], osd_ready: bool, should_stop, on_stall=None,
):
    """`ocr_detection.detect_file` of each row, in the same guarded pool as
    the conversion (deadline per file, Stop). A file that fails or goes past
    its deadline gets no detection: the language of the group or of the
    project applies. `on_stall(count)` is told when the pool gives up, with
    the number of files left without one."""
    results: dict[int, dict] = {}
    if not rows:
        return results
    workers = workers_for(config.parallelism)
    if workers <= 1 or len(rows) <= 1:
        factory, workers = DaemonThreadExecutor, 1
    else:
        def factory():
            return ProcessPoolExecutor(max_workers=workers, initializer=no_window.install)

    def submit(executor, row):
        return executor.submit(
            call_releasing_frames, ocr_detection.detect_file, row, config.source_folder, present, osd_ready,
        )

    try:
        with ResilientPool(
            factory, workers, deadline_for=lambda row: deadline_for_size(row["size"]), should_stop=should_stop,
        ) as pool:
            for outcome in pool.run(rows, submit):
                if outcome.kind == OK:
                    results[outcome.item["id"]] = outcome.value
    except PoolStalledError:
        if on_stall is not None:
            on_stall(len(rows) - len(results))
    return results


def _report_detection_stall(conn, language):
    def report(count: int) -> None:
        record_event(
            conn, "conversion", "warning", "log.conversion.detection_stalled", {"count": count}, language=language,
        )

    return report


def _majority(values) -> str | None:
    """The most frequent first language (ISO) among values of `file.language`."""
    counts: Counter = Counter()
    for value in values:
        first = (value or "").split(",")[0].strip()
        if first:
            counts[first] += 1
    return counts.most_common(1)[0][0] if counts else None


def _group_language(conn, config: ProjectConfig, group_key: str) -> str | None:
    """The language of the majority of the group: what is already known of
    its files and, with nothing known, the text of some of those already
    converted (which is then stored)."""
    known = _majority(
        row[0] for row in conn.execute(
            "SELECT language FROM file WHERE group_key = ? AND language IS NOT NULL AND language != ''",
            (group_key,),
        )
    )
    if known:
        return known
    marks, with_intermediate = file_status.in_params(file_status.HAS_INTERMEDIATE)
    rows = conn.execute(
        "SELECT id, relative_path, extension, needs_ocr FROM file WHERE group_key = ?"
        f" AND status IN ({marks}) AND (language IS NULL OR language = '')"
        " ORDER BY relative_path",
        (group_key, *with_intermediate),
    ).fetchall()
    found = []
    for row in rows:
        if len(found) >= _GROUP_SAMPLE_FILES:
            break
        if category_of_extension("." + row["extension"]) not in _TEXT_CATEGORIES:
            continue
        intermediate = converted_artifact_path(
            config.output_folder, row["relative_path"], row["extension"], bool(row["needs_ocr"])
        )
        try:
            with open(intermediate, encoding="utf-8", errors="replace") as handle:
                text = handle.read(_GROUP_SAMPLE_CHARS)
        except (OSError, TypeError):
            continue
        detected = language_detect.detect_languages(text)
        if detected:
            value = ",".join(detected)
            conn.execute("UPDATE file SET language = ? WHERE id = ?", (value, row["id"]))
            found.append(value)
    if found:
        conn.commit()
    return _majority(found)


def _fallback_plan(conn, config: ProjectConfig, row, cache: dict) -> str:
    """The language of a file with little text (or whose detection did not
    run): the majority of the group, then that of the project, and last
    `config.ocr_language` (which the automatic configuration also takes from
    the collection)."""
    group = row["group_key"]
    iso = None
    if group:
        key = ("group", group)
        if key not in cache:
            cache[key] = _group_language(conn, config, group)
        iso = cache[key]
    if not iso:
        if "project" not in cache:
            cache["project"] = _majority(
                value for (value,) in conn.execute(
                    "SELECT language FROM file WHERE language IS NOT NULL AND language != ''"
                )
            )
        iso = cache["project"]
    models = language_detect.tesseract_languages([iso]) if iso else []
    return "+".join(models) if models else (config.ocr_language or "")


def _decide_plan(raw: dict, fallback: Callable[[], str]) -> tuple[str | None, list[str], bool]:
    """`(plan, ISO languages, unavailable)` of a file, from what the heavy
    pass found. Plan `None`: nothing to say (little text), the `fallback`
    applies. Unavailable: the script was seen but no model of it could be
    obtained for the sample."""
    native = raw.get("native") or ""
    if native and ocr_detection.native_is_enough(native):
        found = language_detect.detect_languages(native)
        if found:
            return "+".join(language_detect.tesseract_languages(found, native)), found, False
    scripts = raw.get("scripts") or {}
    if not scripts:
        return None, [], False
    pages = raw.get("ocr_pages") or [1]
    groups = ocr_detection.group_pages(pages, scripts)
    samples = raw.get("samples") or {}
    unavailable = False
    found_all: list[str] = []
    planned: list[tuple[list[int], list[str]]] = []
    for script, group in groups.items():
        text = samples.get(script, "")
        found = language_detect.detect_languages(text)
        if found:
            # The Han sample is read with the simplified Chinese model, which
            # does not write the traditional characters: it does not tell
            # which of the two forms it is, and the final OCR reads with both.
            models = language_detect.tesseract_languages(found, "" if script == "han" else text)
            found_all.extend(code for code in found if code not in found_all)
        else:
            if script not in samples:
                unavailable = True
            # Little text in the sample: the language of the group or of the
            # project, if it is of the same script; otherwise the model of
            # the script, which reads any language of it (a Russian file in a
            # Portuguese collection is not read as Portuguese).
            chosen = fallback()
            same = bool(chosen) and all(
                language_detect.model_script(model) == script for model in chosen.split("+")
            )
            models = chosen.split("+") if same else [language_detect.script_model(script) or ""]
        planned.append((group, [model for model in models if model]))
    if len(planned) == 1:
        return "+".join(planned[0][1]), found_all, unavailable
    return ocr_detection.format_plan(planned), found_all, unavailable


def _plan_languages(conn, config: ProjectConfig, rows, tesseract: str | None, should_stop, language) -> dict[int, dict]:
    """The detection pass before the heavy queue (see `ocr_detection`).

    Three rounds of `ensure`, all before the OCR pool is created (the
    processes inherit `TESSDATA_PREFIX` when they start): `osd` (already
    ensured with the language of the project, by the caller), the script
    models the OSD asked for (here) and the languages found (by the caller,
    in the union of all of them). Writes `file.ocr_lang` (the plan asked
    for, not the one used: the next conversion downloads what was missing)
    and `file.language` as it decides."""
    from . import ocr_languages

    candidates = [
        dict(row) for row in rows if category_of_extension("." + row["extension"]) in _DETECTABLE_CATEGORIES
    ]
    if not candidates:
        return {}
    present = ocr_languages.present_models(tesseract) if tesseract else frozenset()
    osd_ready = "osd" in present
    on_stall = _report_detection_stall(conn, language)
    raw = _run_detection(config, candidates, present, osd_ready, should_stop, on_stall=on_stall)
    needs = sorted({model for result in raw.values() for model in result["needs"]})
    if needs and not (should_stop is not None and should_stop()):
        _ensure_models(needs, tesseract)
        present = ocr_languages.present_models(tesseract)
        again = [row for row in candidates if raw.get(row["id"], {}).get("needs")]
        raw.update(_run_detection(config, again, present, osd_ready, should_stop, on_stall=on_stall))
    still_missing = sorted({model for result in raw.values() for model in result["needs"]})

    cache: dict = {}
    infos: dict[int, dict] = {}
    counted: Counter = Counter()
    detected_files = 0
    unavailable_files = 0
    for row in candidates:
        result = raw.get(row["id"])
        if result is None:
            continue
        info: dict = {}
        if result.get("category") == IMAGE_CATEGORY:
            info["rotate"] = int((result.get("rotate") or {}).get(1, 0))
        if result.get("ocr_pages") is not None:
            info["ocr_pages"] = result["ocr_pages"]
            info["page_count"] = result["page_count"]
        if row.get("ocr_lang"):
            infos[row["id"]] = info  # a plan from an earlier conversion: it stands
            continue
        plan, found, unavailable = _decide_plan(result, lambda row=row: _fallback_plan(conn, config, row, cache))
        detected = ",".join(found) or None
        if result.get("ocr_pages") == []:
            plan = None  # no page for the OCR: only the language, for the group
        if unavailable:
            info["unavailable"] = True
            unavailable_files += 1
        if plan:
            info["plan"] = plan
        stored_plan = plan if plan and not unavailable else None
        if stored_plan or detected:
            conn.execute(
                "UPDATE file SET ocr_lang = COALESCE(?, ocr_lang), language = COALESCE(?, language) WHERE id = ?",
                (stored_plan, detected, row["id"]),
            )
        if found:
            detected_files += 1
        for code in found:
            counted[code] += 1
        infos[row["id"]] = info
    conn.commit()
    if counted:
        record_event(
            conn, "conversion", "info", "log.conversion.languages_detected",
            {"files": detected_files, "languages": ", ".join(
                f"{code} ({count})" for code, count in counted.most_common()
            )},
            language=language,
        )
    if unavailable_files:
        record_event(
            conn, "conversion", "warning", "log.conversion.language_detection_unavailable",
            {"count": unavailable_files, "models": ", ".join(still_missing)}, language=language,
        )
    return infos


def _prepare_ocr(conn, config: ProjectConfig, heavy, legacy, should_stop, language):
    """OCR languages before the heavy queue: the detection per file
    (`_plan_languages`), the union of everything it asked for (plus the
    language of the project) downloaded in one go by the components manager,
    and the plan of each file restricted to what Tesseract has. Returns the
    queues as dictionaries (with the plan of each row) and the configuration
    for the rest (Outlook attachments, image content of a `.p7m`), with the
    project language that could be had."""
    # The OCR language is installed here if the installer could
    # not (no administrator rights needed), before the OCR workers are
    # started — they inherit this process's `TESSDATA_PREFIX`.
    from . import ocr_languages

    tesseract = tools.find("tesseract")
    project_models = ocr_languages.wanted(config.ocr_language) if config.ocr_language else []
    # The language of the project first (`ensure` brings `osd` along): the
    # detection pass needs the OSD and the languages already present.
    _ensure_models(project_models, tesseract)
    plans = _plan_languages(conn, config, heavy, tesseract, should_stop, language) if heavy else {}

    cache: dict = {}
    rows: list[dict] = []
    for row in list(heavy) + list(legacy):
        item = dict(row)
        info = plans.get(item["id"], {})
        category = category_of_extension("." + item["extension"])
        if info.get("ocr_pages") == [] and not item.get("ocr_lang"):
            plan = None  # all native: no OCR, nothing to download for it
        else:
            plan = item.get("ocr_lang") or info.get("plan") or _fallback_plan(conn, config, item, cache)
        item.update(
            ocr_plan=plan, ocr_short=bool(info.get("unavailable")), image_rotate=info.get("rotate", 0),
            ocr_detect=category in _DETECT_IN_WORKER_CATEGORIES and not item.get("ocr_lang"),
        )
        if "ocr_pages" in info:
            item.update(ocr_pages=info["ocr_pages"], page_count=info["page_count"])
        rows.append(item)

    union = list(project_models)
    for item in rows:
        union.extend(ocr_detection.plan_models(item["ocr_plan"]))
    missing = _ensure_models(union, tesseract)
    # A language that could not be downloaded (no network, a
    # refused file) never fails a file. The OCR runs with the languages
    # Tesseract has (none: no OCR), the files that needed it are marked
    # `ocr_failed` and come back on the next conversion, and the log
    # says what was missing. Without Tesseract at all nothing changes:
    # that is an installation problem the About screen reports. Nor
    # when the data folder Tesseract reads cannot be told (no
    # `TESSDATA_PREFIX`, no `tessdata` beside the executable): then
    # `usable` would find nothing and skip OCR that may well work.
    folder_known = bool(tesseract) and ocr_languages.active_folder(tesseract) is not None
    present = ocr_languages.present_models(tesseract) if folder_known else frozenset()
    heavy_config = config
    if missing and folder_known:
        usable = set(ocr_languages.usable("+".join(dict.fromkeys(union)), tesseract))
        heavy_config = replace(config, ocr_language="+".join(m for m in project_models if m in usable))
        # Only the files that asked for what is missing go back to the queue,
        # not the whole heavy queue (a rare language would redo the entire
        # collection every time).
        for item in rows:
            item["ocr_plan"], short = ocr_detection.restrict_plan(item["ocr_plan"], usable)
            item["ocr_short"] = item["ocr_short"] or short
        record_event(
            conn, "conversion", "warning", "log.conversion.ocr_language_unavailable",
            {"languages": ", ".join(missing)}, language=language,
        )
    osd_ready = "osd" in present
    usable_models = sorted(present) if folder_known else None
    for item in rows:
        item["ocr_rotate"] = osd_ready
        item["ocr_usable"] = usable_models
    heavy_ids = {row["id"] for row in heavy}
    return (
        [item for item in rows if item["id"] in heavy_ids],
        [item for item in rows if item["id"] not in heavy_ids],
        heavy_config,
    )


def convert(
    conn, config: ProjectConfig, *, should_stop: Callable[[], bool] | None = None, language: str | None = None
) -> ConversionResult:
    # Covers the sequential path, which runs `pytesseract` (and therefore
    # `tesseract.exe`) inside this very process. The parallel path installs
    # it per worker instead, through the pool's initializer.
    no_window.install()
    # `pytesseract` finds `tesseract.exe` only through this
    # process's `PATH`. The server corrects `PATH` once at start-up, but a
    # conversion started any other way (the test suite, a shell whose
    # `PATH` never got the installer's entry — both seen in practice)
    # fails every image with "tesseract is not installed". Idempotent:
    # a `PATH` already correct is left exactly as it is.
    tools.ensure_on_path()

    result = ConversionResult()
    workdir.ensure_work_folder(config.output_folder)

    requeue_ocr_failures(conn, language=language)
    _obtain_held_components(conn, should_stop, language)

    rows = conn.execute(
        "SELECT * FROM file WHERE status = ? ORDER BY relative_path", (file_status.DISCOVERED,)
    ).fetchall()

    # Two queues. OCR (PDFs, images) is CPU-bound and keeps the
    # per-core pool below; everything else waits on the disk and gets a far
    # larger pool (`parallelism.io_workers_for`). Light files first: they
    # are the bulk of a large collection and show progress at once.
    # The legacy formats form a queue of their own: LibreOffice runs one at
    # a time (each `soffice` takes hundreds of megabytes), outside the OCR
    # process pool. Each queue keeps the path order.
    queues: dict[str, list] = {
        queue: [] for queue in (QUEUE_LIGHT, QUEUE_HEAVY, QUEUE_LEGACY, QUEUE_OUTLOOK, QUEUE_MEDIA)
    }
    for row in rows:
        queues[conversion_queue(category_of_extension("." + row["extension"]))].append(row)
    light, heavy, legacy = queues[QUEUE_LIGHT], queues[QUEUE_HEAVY], queues[QUEUE_LEGACY]
    outlook_rows, media_rows = queues[QUEUE_OUTLOOK], queues[QUEUE_MEDIA]
    # Largest first. In path order a PDF of hundreds of pages could start
    # last and run alone for minutes after every other file was done;
    # started first, it runs alongside the rest.
    heavy.sort(key=lambda row: row["size"] or 0, reverse=True)

    if light:
        light_workers = io_workers_for(config.parallelism)
        if light_workers <= 1 or len(light) <= 1:
            _convert_sequential(conn, config, light, 1, should_stop, result, language=language)
        else:
            _convert_in_parallel(conn, config, light, light_workers, 1, should_stop, result, language=language)

    heavy_config = config
    if (heavy or legacy or outlook_rows) and not (should_stop is not None and should_stop()):
        # After the light ones: the language of a scanned file with little
        # text comes from the majority of the group, and the texts of the
        # group are already converted.
        heavy, legacy, heavy_config = _prepare_ocr(conn, config, heavy, legacy, should_stop, language)

    if heavy and not (should_stop is not None and should_stop()):
        _convert_heavy(conn, heavy_config, heavy, should_stop, result, language)

    if legacy and not (should_stop is not None and should_stop()):
        _convert_legacy(conn, heavy_config, legacy, should_stop, result, language)

    if outlook_rows and not (should_stop is not None and should_stop()):
        _convert_outlook(conn, heavy_config, outlook_rows, should_stop, result, language)

    if media_rows and not (should_stop is not None and should_stop()):
        _convert_media(conn, heavy_config, media_rows, should_stop, result, language)

    record_event(
        conn,
        "conversion",
        "info",
        "log.conversion.summary",
        {
            "converted": result.converted, "ocr": result.ocr_applied,
            "failed": result.failed,
        },
        language=language,
    )

    return result
