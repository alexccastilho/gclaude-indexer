# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Reading of the light formats: OpenDocument, RTF, XLS, MBOX, DXF,
subtitles, the OOXML variants and the ICP-Brasil signatures (`.p7s/.p7m`).

Each function takes a path (or bytes) and returns text; `conversion.py`
decides what to do with it. None opens the network, none runs a macro or a
script of the document, and the content read is always data, never an
instruction. A reading failure becomes `LightFormatError` (the conversion
records it on the file, with no document content in the message).
"""

from __future__ import annotations

import base64
import email
import io
import mailbox
import re
import zipfile
from dataclasses import dataclass
from datetime import datetime
from email import policy
from pathlib import Path

from struct import error as struct_error

from .file_types import looks_binary
from .html_text import STRUCK_MARK, html_to_text, looks_like_html, mark_struck
from .text_decoding import decode_bytes, decode_markup
from .workdir import PAGE_SEPARATOR

# Ceilings on what is read from inside a ZIP (OpenDocument, OOXML, the content
# of a `.p7m`): a malicious package (decompression bomb, millions of members,
# a `content.xml` that becomes gigabytes of tree) must not exhaust the memory.
# They apply to every ZIP reader of this module.
_MAX_ZIP_MEMBER_BYTES = 64 * 1024 * 1024  # any one member
_MAX_XML_BYTES = 32 * 1024 * 1024  # an XML that becomes a tree (content.xml): the tree is ~10x that
_MAX_ZIP_TOTAL_BYTES = 256 * 1024 * 1024  # everything the package decompresses
_MAX_ZIP_MEMBERS = 10_000
_MAX_COMPRESSION_RATIO = 1_000  # only looked at on a large member: repeated text reaches 100x
_RATIO_MIN_BYTES = 1024 * 1024
# Ceiling on the text extracted from an OpenDocument (characters) and on the
# repetition of spaces (`text:s`) that a single element asks for.
_MAX_TEXT_CHARS = 50_000_000
_MAX_REPEATED_SPACES = 1_000
# Work, not only text: nodes visited and nesting depth. A `content.xml` of
# 32 MB full of empty elements or of tables inside tables emits no text, but
# costs time and stack.
_MAX_ODF_NODES = 5_000_000
_MAX_ODF_DEPTH = 32


def _check_package(archive: zipfile.ZipFile) -> None:
    """Refuses, from what the ZIP directory declares and without reading
    anything, the package with too many members or too large. The directory
    can lie; that is why every member read is also limited (`_read_member`)."""
    infos = archive.infolist()
    if len(infos) > _MAX_ZIP_MEMBERS:
        raise LightFormatError("pacote com membros demais")
    if sum(info.file_size for info in infos) > _MAX_ZIP_TOTAL_BYTES:
        raise LightFormatError("pacote grande demais depois de descompactado")


def _read_member(archive: zipfile.ZipFile, name: str, limit: int | None = None) -> bytes:
    """Reads a member without ever going past `limit` bytes: checks the
    declared size and compression ratio and, since what is declared can lie,
    reads at most `limit + 1`."""
    limit = _MAX_ZIP_MEMBER_BYTES if limit is None else limit
    info = archive.getinfo(name)
    if info.file_size > limit:
        raise LightFormatError("membro do pacote grande demais")
    if (
        info.file_size >= _RATIO_MIN_BYTES
        and info.file_size > max(info.compress_size, 1) * _MAX_COMPRESSION_RATIO
    ):
        raise LightFormatError("membro do pacote com compressão suspeita")
    with archive.open(info) as member:
        data = member.read(limit + 1)
    if len(data) > limit:
        raise LightFormatError("membro do pacote grande demais")
    return data
class LightFormatError(Exception):
    """Failure to read a light format. The message carries no document content."""


# --- OOXML variants --------------------------------------------------------

_WORD_MAIN = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
_PRESENTATION_MAIN = "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
# Types of the main document that `python-docx` and `python-pptx` refuse,
# replaced by the plain type: the content is the same (macro and template
# only change the declared type), and the macro is never read.
_OOXML_MAIN_TYPES = {
    "docx": {
        "application/vnd.ms-word.document.macroEnabled.main+xml": _WORD_MAIN,
        "application/vnd.openxmlformats-officedocument.wordprocessingml.template.main+xml": _WORD_MAIN,
        "application/vnd.ms-word.template.macroEnabledTemplate.main+xml": _WORD_MAIN,
    },
    "pptx": {
        "application/vnd.ms-powerpoint.presentation.macroEnabled.main+xml": _PRESENTATION_MAIN,
        "application/vnd.openxmlformats-officedocument.presentationml.slideshow.main+xml": _PRESENTATION_MAIN,
        "application/vnd.ms-powerpoint.slideshow.macroEnabled.main+xml": _PRESENTATION_MAIN,
        "application/vnd.openxmlformats-officedocument.presentationml.template.main+xml": _PRESENTATION_MAIN,
        "application/vnd.ms-powerpoint.template.macroEnabled.main+xml": _PRESENTATION_MAIN,
    },
}


def _with_plain_main_type(path: Path, kind: str) -> io.BytesIO:
    """The OOXML package in memory, with the type of the main document
    replaced by the plain one. The other members pass through untouched."""
    replacements = _OOXML_MAIN_TYPES[kind]
    output = io.BytesIO()
    try:
        source_zip = zipfile.ZipFile(path)
    except zipfile.BadZipFile as exc:
        raise LightFormatError("pacote OOXML ilegível ou corrompido") from exc
    total = 0
    with source_zip as source, zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as target:
        _check_package(source)
        for info in source.infolist():
            data = _read_member(source, info.filename)
            total += len(data)
            if total > _MAX_ZIP_TOTAL_BYTES:
                raise LightFormatError("pacote grande demais depois de descompactado")
            if info.filename == "[Content_Types].xml":
                text = data.decode("utf-8", errors="replace")
                for old, new in replacements.items():
                    text = text.replace(old, new)
                data = text.encode("utf-8")
            target.writestr(info.filename, data)
    output.seek(0)
    return output


def check_ooxml_package(path: Path, member_limit: int | None = None) -> None:
    """Refuses an OOXML package (`.docx`, `.xlsx`, `.pptx`) that declares too
    many members, too much data, a member over `member_limit` or a member
    with a suspicious compression ratio. Nothing is decompressed.

    The declared sizes are enough here: `zipfile` never hands out more than
    the size a member declares, and the Office readers all read through it.
    `member_limit` defaults to the ceiling of a member that becomes an XML
    tree; a reader that streams its XML passes the package budget instead."""
    limit = _MAX_ZIP_MEMBER_BYTES if member_limit is None else member_limit
    try:
        archive = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, struct_error) as exc:
        raise LightFormatError("pacote OOXML ilegível ou corrompido") from exc
    with archive:
        _check_package(archive)
        for info in archive.infolist():
            if info.file_size > limit:
                raise LightFormatError("membro do pacote grande demais")
            if (
                info.file_size >= _RATIO_MIN_BYTES
                and info.file_size > max(info.compress_size, 1) * _MAX_COMPRESSION_RATIO
            ):
                raise LightFormatError("membro do pacote com compressão suspeita")


def check_streamed_ooxml_package(path: Path) -> None:
    """`check_ooxml_package` for a reader that streams its XML instead of
    building a tree: a single member may take the whole package budget."""
    check_ooxml_package(path, member_limit=_MAX_ZIP_TOTAL_BYTES)


def open_docx(path: Path):
    """`docx.Document` of a `.docx` or of a variant (`.docm .dotx .dotm`)."""
    from docx import Document

    if path.suffix.lower() == ".docx":
        check_ooxml_package(path)
        return Document(path)
    return Document(_with_plain_main_type(path, "docx"))


def open_pptx(path: Path):
    """`pptx.Presentation` of a `.pptx` or of a variant
    (`.pptm .ppsx .potx .potm`)."""
    from pptx import Presentation

    if path.suffix.lower() == ".pptx":
        check_ooxml_package(path)
        return Presentation(path)
    return Presentation(_with_plain_main_type(path, "pptx"))


# --- OpenDocument ------------------------------------------------------------

_NS = {
    "office": "urn:oasis:names:tc:opendocument:xmlns:office:1.0",
    "text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0",
    "table": "urn:oasis:names:tc:opendocument:xmlns:table:1.0",
    "style": "urn:oasis:names:tc:opendocument:xmlns:style:1.0",
    "draw": "urn:oasis:names:tc:opendocument:xmlns:drawing:1.0",
}


def _q(prefix: str, name: str) -> str:
    return f"{{{_NS[prefix]}}}{name}"


_ODF_SKIPPED = {
    _q("office", "forms"), _q("office", "scripts"), _q("office", "font-face-decls"),
    _q("office", "automatic-styles"), _q("office", "styles"), _q("office", "master-styles"),
    _q("office", "settings"), _q("office", "meta"),
    # Text deleted with change tracking on: it is still in the file, but it
    # is no longer the text of the document.
    _q("text", "tracked-changes"),
}


class _OdfStyles(set):
    """The styles that strike the text through, and the count of characters
    already extracted (the ceiling on the text of an OpenDocument)."""

    chars = 0
    visits = 0
    depth = 0


def _odf_enter(context) -> None:
    """Counts one visit and one nesting level (the caller steps back down
    with `context.depth -= 1` on the way out)."""
    context.visits += 1
    if context.visits > _MAX_ODF_NODES:
        raise LightFormatError("OpenDocument com elementos demais")
    context.depth += 1
    if context.depth > _MAX_ODF_DEPTH:
        raise LightFormatError("OpenDocument aninhado demais")


def _odf_struck_styles(root) -> set[str]:
    """Names of the styles that strike the text through (`text-line-through-style`)."""
    names: set[str] = _OdfStyles()
    for style in root.iter(_q("style", "style")):
        properties = style.find(_q("style", "text-properties"))
        if properties is None:
            continue
        line_through = properties.get(_q("style", "text-line-through-style"))
        if line_through not in (None, "none"):
            name = style.get(_q("style", "name"))
            if name:
                names.add(name)
    return names


def _odf_inline(element, struck_styles: set[str], struck: bool, segments: list, notes: list) -> None:
    """Running text of a paragraph, with the struck-through text marked.
    Footnotes leave the flow and come after the paragraph, in `notes`."""

    def emit(text: str) -> None:
        struck_styles.chars += len(text)
        if struck_styles.chars > _MAX_TEXT_CHARS:
            raise LightFormatError("texto do OpenDocument grande demais")
        segments.append((text, struck))

    _odf_enter(struck_styles)
    try:
        _odf_inline_children(element, struck_styles, struck, segments, notes, emit)
    finally:
        struck_styles.depth -= 1


def _odf_inline_children(element, struck_styles, struck, segments, notes, emit) -> None:
    if element.text:
        emit(element.text)
    for child in element:
        struck_styles.visits += 1
        if struck_styles.visits > _MAX_ODF_NODES:
            raise LightFormatError("OpenDocument com elementos demais")
        tag = child.tag
        if tag == _q("text", "s"):
            try:
                count = int(child.get(_q("text", "c"), "1") or 1)
            except ValueError:
                count = 1
            # `text:c` is the repetition of spaces; with no ceiling, an element
            # of 30 bytes asks for gigabytes.
            emit(" " * min(max(count, 1), _MAX_REPEATED_SPACES))
        elif tag == _q("text", "tab"):
            emit("\t")
        elif tag == _q("text", "line-break"):
            emit("\n")
        elif tag == _q("text", "note"):
            body = child.find(_q("text", "note-body"))
            if body is not None:
                notes.extend(_odf_blocks(body, struck_styles))
        elif tag in (_q("text", "span"), _q("text", "a")):
            style = child.get(_q("text", "style-name"))
            _odf_inline(child, struck_styles, struck or style in struck_styles, segments, notes)
        elif tag in (_q("office", "annotation"), _q("text", "tracked-changes")):
            pass
        else:
            _odf_inline(child, struck_styles, struck, segments, notes)
        if child.tail:
            emit(child.tail)


def _odf_paragraph(element, struck_styles: set[str]) -> list[str]:
    segments: list = []
    notes: list[str] = []
    paragraph_style = element.get(_q("text", "style-name"))
    _odf_inline(element, struck_styles, paragraph_style in struck_styles, segments, notes)
    text = mark_struck(segments)
    lines = [text] if text.strip() else []
    return lines + notes


_ODF_ROW_GROUPS = (
    _q("table", "table-header-rows"), _q("table", "table-rows"), _q("table", "table-row-group"),
)


def _odf_rows(container, context):
    """The rows of the table itself: direct children and those of the groups
    (`table-header-rows`, `table-rows`, `table-row-group`). Never those of a
    nested table: that one is read only once, inside the cell that holds it."""
    for child in container:
        context.visits += 1
        if context.visits > _MAX_ODF_NODES:
            raise LightFormatError("OpenDocument com elementos demais")
        if child.tag == _q("table", "table-row"):
            yield child
        elif child.tag in _ODF_ROW_GROUPS:
            _odf_enter(context)
            try:
                yield from _odf_rows(child, context)
            finally:
                context.depth -= 1


def _odf_table(table, struck_styles: set[str]) -> list[str]:
    rows: list[str] = []
    for row in _odf_rows(table, struck_styles):
        cells = []
        for cell in row:
            if cell.tag == _q("table", "table-cell"):
                cells.append("\n".join(_odf_blocks(cell, struck_styles)))
        # A spreadsheet with thousands of empty rows repeated at the end.
        if any(text.strip() for text in cells):
            rows.append("\t".join(cells))
    return rows


def _odf_blocks(element, struck_styles: set[str]) -> list[str]:
    _odf_enter(struck_styles)
    try:
        return _odf_blocks_of(element, struck_styles)
    finally:
        struck_styles.depth -= 1


def _odf_blocks_of(element, struck_styles: set[str]) -> list[str]:
    lines: list[str] = []
    for child in element:
        struck_styles.visits += 1
        if struck_styles.visits > _MAX_ODF_NODES:
            raise LightFormatError("OpenDocument com elementos demais")
        tag = child.tag
        if tag in _ODF_SKIPPED:
            continue
        if tag in (_q("text", "p"), _q("text", "h")):
            lines.extend(_odf_paragraph(child, struck_styles))
        elif tag == _q("table", "table"):
            lines.extend(_odf_table(child, struck_styles))
        else:
            lines.extend(_odf_blocks(child, struck_styles))
    return lines


def _odf_parse(data: bytes):
    from lxml import etree

    # No external entities, no network: the content comes from third parties.
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)
    try:
        return etree.fromstring(data, parser)
    except etree.XMLSyntaxError as exc:
        raise LightFormatError("XML do OpenDocument ilegível") from exc


def extract_text_opendocument(path: Path) -> str:
    """`.odt .ods .odp .odg` (ZIP with `content.xml`) and the flat `.fodt
    .fods .fodp` (a single XML)."""
    if path.suffix.lower().startswith(".f"):
        if path.stat().st_size > _MAX_XML_BYTES:
            raise LightFormatError("XML do OpenDocument grande demais")
        root = _odf_parse(path.read_bytes())
    else:
        try:
            with zipfile.ZipFile(path) as archive:
                _check_package(archive)
                data = _read_member(archive, "content.xml", _MAX_XML_BYTES)
        except (zipfile.BadZipFile, KeyError) as exc:
            raise LightFormatError("OpenDocument ilegível ou corrompido") from exc
        root = _odf_parse(data)
    struck_styles = _odf_struck_styles(root)
    return "\n".join(_odf_blocks(root, struck_styles))


def odf_has_table(path: Path) -> bool:
    """A spreadsheet (`.ods`, `.fods`): it counts as a table, like `.xlsx`."""
    return path.suffix.lower() in (".ods", ".fods")


def iter_pages(path: Path, chunk_chars: int = 1 << 20):
    """The pages of the intermediate file of a mailbox (`.mbox`, `.pst`),
    read in pieces: the whole file (which can have gigabytes) is never in
    memory, only the current page."""
    buffer = ""
    with open(path, encoding="utf-8") as handle:
        while True:
            piece = handle.read(chunk_chars)
            if not piece:
                break
            buffer += piece
            # The separator may have been cut between two pieces: the last
            # part stays in the buffer until the rest arrives.
            *complete, buffer = buffer.split(PAGE_SEPARATOR)
            yield from complete
    yield buffer


# --- RTF -----------------------------------------------------------------------


def extract_text_rtf(path: Path) -> str:
    from striprtf.striprtf import rtf_to_text

    raw = path.read_bytes().decode("latin-1")
    return rtf_to_text(raw, encoding="cp1252", errors="ignore")


# --- XLS (old Excel binary) ----------------------------------------------------


def _xls_cell_text(book, cell) -> str:
    import xlrd

    kind = cell.ctype
    value = cell.value
    if kind in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
        return ""
    if kind == xlrd.XL_CELL_DATE:
        try:
            return xlrd.xldate.xldate_as_datetime(value, book.datemode).isoformat(sep=" ")
        except (xlrd.xldate.XLDateError, OverflowError, ValueError):
            return str(value)
    if kind == xlrd.XL_CELL_NUMBER and float(value).is_integer():
        return str(int(value))
    if kind == xlrd.XL_CELL_BOOLEAN:
        return "VERDADEIRO" if value else "FALSO"
    if kind == xlrd.XL_CELL_ERROR:
        return xlrd.error_text_from_code.get(value, "#ERRO")
    return str(value)


def _xls_struck(book, cell) -> bool:
    try:
        font = book.font_list[book.xf_list[cell.xf_index].font_index]
    except (AttributeError, IndexError):
        return False
    return bool(getattr(font, "struck_out", 0))


def _text_of_disguised_xls(data: bytes) -> str | None:
    """Many `.xls` spreadsheets are HTML or tab-separated text under an Excel
    name (a system export). Returns the text, or `None` if the bytes really
    are binary."""
    text, _ = decode_markup(data)
    if looks_like_html(text):
        return html_to_text(text)
    if looks_binary(data[:8192]):
        return None
    return decode_bytes(data)[0]


def extract_text_xls(path: Path, data: bytes | None = None) -> str:
    import xlrd

    raw = path.read_bytes() if data is None else data
    try:
        try:
            # `formatting_info` brings the fonts, where the strikethrough comes from.
            book = xlrd.open_workbook(file_contents=raw, formatting_info=True)
        except NotImplementedError:
            book = xlrd.open_workbook(file_contents=raw)
    except (xlrd.XLRDError, xlrd.compdoc.CompDocError, zipfile.BadZipFile, OSError, IndexError, struct_error) as exc:
        text = _text_of_disguised_xls(raw)
        if text is None:
            raise LightFormatError("planilha .xls ilegível ou corrompida") from exc
        return text
    try:
        rows: list[str] = []
        for sheet in book.sheets():
            for index in range(sheet.nrows):
                cells = []
                for cell in sheet.row(index):
                    text = _xls_cell_text(book, cell)
                    if text.strip() and _xls_struck(book, cell):
                        text = f"{STRUCK_MARK}{text.strip()}{STRUCK_MARK}"
                    cells.append(text)
                rows.append("\t".join(cells))
        return "\n".join(rows)
    finally:
        book.release_resources()


# --- MBOX ----------------------------------------------------------------------


def message_part_text(part) -> str:
    """Text of one MIME part. Decodes the bytes itself instead of calling
    `get_content()`, which raises `LookupError` on a charset label Python
    does not know — a common sight in old mail — and would fail the file."""
    payload = part.get_payload(decode=True) or b""
    charset = part.get_content_charset()
    if part.get_content_type() == "text/html":
        text, _ = decode_markup(payload, charset)
        return html_to_text(text)
    return decode_bytes(payload, charset)[0]


def _mbox_message_text(message) -> str:
    parts = [
        f"From: {message.get('From', '')}",
        f"Date: {message.get('Date', '')}",
        f"Subject: {message.get('Subject', '')}",
    ]
    body = message.get_body(preferencelist=("plain", "html"))
    if body is not None:
        parts.append(message_part_text(body))
    return "\n\n".join(parts).replace("\x0c", " ")


def extract_text_mbox(path: Path) -> str:
    """One page per message, separated by `PAGE_SEPARATOR`."""
    box = mailbox.mbox(
        str(path), create=False,
        factory=lambda handle: email.message_from_binary_file(handle, policy=policy.default),
    )
    try:
        pages = [_mbox_message_text(message) for message in box]
    except (mailbox.Error, OSError) as exc:
        raise LightFormatError("caixa .mbox ilegível") from exc
    finally:
        box.close()
    return PAGE_SEPARATOR.join(pages)


# --- DXF -----------------------------------------------------------------------


def _dxf_entity_lines(entity) -> list[str]:
    kind = entity.dxftype()
    lines: list[str] = []
    try:
        if kind == "TEXT":
            lines.append(entity.dxf.text)
        elif kind == "MTEXT":
            lines.append(entity.plain_text())
        elif kind in ("ATTRIB", "ATTDEF"):
            tag, text = entity.dxf.get("tag", ""), entity.dxf.get("text", "")
            if text:
                lines.append(f"{tag}: {text}" if tag else text)
        elif kind == "INSERT":
            for attribute in entity.attribs:
                lines.extend(_dxf_entity_lines(attribute))
        elif kind == "DIMENSION":
            override = entity.dxf.get("text", "")
            if override and override != "<>":
                lines.append(override)
            else:
                measurement = entity.dxf.get("actual_measurement", None)
                if measurement:
                    lines.append(f"{measurement:g}")
        elif kind == "MULTILEADER":
            lines.append(entity.get_mtext_content())
    except Exception:
        # One odd entity must not cost the whole drawing.
        return []
    return [line.strip() for line in lines if line and line.strip()]


def extract_text_dxf(path: Path) -> str:
    import ezdxf
    from ezdxf import recover

    try:
        document = ezdxf.readfile(str(path))
    except ezdxf.DXFError:
        try:
            document, _auditor = recover.readfile(str(path))
        except Exception as exc:
            raise LightFormatError("desenho DXF ilegível ou corrompido") from exc
    except OSError as exc:
        raise LightFormatError("desenho DXF ilegível") from exc

    containers = [document.modelspace()]
    containers += [layout for layout in document.layouts if not layout.is_modelspace]
    # Title block and legend live in blocks; the anonymous ones (`*D1`...)
    # repeat the dimensions and the hatches, and are left out.
    containers += [block for block in document.blocks if not block.name.startswith("*")]

    seen: set[str] = set()
    ordered: list[str] = []
    for container in containers:
        for entity in container:
            for line in _dxf_entity_lines(entity):
                if line not in seen:
                    seen.add(line)
                    ordered.append(line)
    return "\n".join(ordered)


# --- subtitles -----------------------------------------------------------------

_SUBTITLE_TIME = re.compile(r"^\s*(?:\d{1,2}:)?\d{1,2}:\d{2}[.,]\d{1,3}\s*-->\s*")
_SUBTITLE_TAGS = re.compile(r"<[^>]*>|\{\\[^}]*\}")


def extract_text_subtitles(path: Path) -> str:
    """`.srt` and `.vtt`: only the spoken lines. Cue number, timestamp,
    header and note blocks go away; a line repeated in sequence (automatic
    subtitles that roll) counts once."""
    text = decode_bytes(path.read_bytes())[0]
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    output: list[str] = []
    skip_block = False
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            skip_block = False
            continue
        if skip_block:
            continue
        if index == 0 and stripped.lstrip("﻿").startswith("WEBVTT"):
            skip_block = True
            continue
        if stripped.split(" ", 1)[0] in ("NOTE", "STYLE", "REGION") and not _SUBTITLE_TIME.match(stripped):
            skip_block = True
            continue
        if _SUBTITLE_TIME.match(stripped):
            continue
        following = lines[index + 1].strip() if index + 1 < len(lines) else ""
        if _SUBTITLE_TIME.match(following):
            continue  # number (SRT) or identifier (VTT) of the cue
        cleaned = _SUBTITLE_TAGS.sub("", stripped).strip()
        if cleaned and (not output or output[-1] != cleaned):
            output.append(cleaned)
    return "\n".join(output)


# --- ICP-Brasil signatures -------------------------------------------------------

# ICP-Brasil OIDs (DOC-ICP-04) in `otherName` of the certificate's SAN:
# 3.1 natural person (birth date 8 + CPF 11 + NIS + RG + issuing body), 3.3
# CNPJ of the legal entity, 3.4 person in charge (birth date 8 + CPF 11 + ...).
_OID_PERSON = "2.16.76.1.3.1"
_OID_COMPANY = "2.16.76.1.3.3"
_OID_RESPONSIBLE = "2.16.76.1.3.4"
_CN_DOCUMENT = re.compile(r":\s*(\d{11}|\d{14})\s*$")


@dataclass
class SignatureInfo:
    signer: str
    holder_document: str
    signed_at: str


@dataclass
class SignedFile:
    """What a `.p7m`/`.p7s` holds: the enveloped content (absent in a
    detached signature) and who signed."""
    content: bytes | None
    signatures: list[SignatureInfo]


def _format_cpf(digits: str) -> str:
    return f"CPF {digits[:3]}.{digits[3:6]}.{digits[6:9]}-{digits[9:]}"


def _format_cnpj(digits: str) -> str:
    return f"CNPJ {digits[:2]}.{digits[2:5]}.{digits[5:8]}/{digits[8:12]}-{digits[12:]}"


def _der_value(der: bytes) -> bytes:
    """The text inside a DER value, without the explicit `[0]` tag and without
    the type byte and the length byte. The ICP-Brasil fields are text in OCTET
    STRING, PrintableString or UTF8String; the length byte (`0x33`) is also an
    ASCII digit, and so it has to go before the numbers are searched for."""
    for _ in range(3):
        if len(der) < 2 or der[0] not in (0xA0, 0x04, 0x13, 0x0C, 0x16):
            break
        first = der[1]
        der = der[2 if first < 0x80 else 2 + (first & 0x7F):]
    return der


def _holder_document(certificate) -> tuple[str, str]:
    """`(holder name, holder document)` of the certificate. The document
    comes from the ICP-Brasil fields of the certificate and, when they are
    missing, from the end of the CN (`NOME:12345678901`). Empty when the
    certificate carries none."""
    common_name = certificate.subject.native.get("common_name") or ""
    if isinstance(common_name, list):
        common_name = common_name[0]
    common_name = str(common_name).strip()

    found: dict[str, bytes] = {}
    try:
        names = certificate.subject_alt_name_value
    except Exception:
        names = None
    for name in names or ():
        if name.name != "other_name":
            continue
        other = name.chosen
        oid = other["type_id"].dotted
        if oid in (_OID_PERSON, _OID_COMPANY, _OID_RESPONSIBLE):
            found[oid] = _der_value(other["value"].dump())

    document = ""
    company = re.search(rb"\d{14}", found.get(_OID_COMPANY, b""))
    person = re.search(rb"\d{19,}", found.get(_OID_PERSON, b""))
    responsible = re.search(rb"\d{19,}", found.get(_OID_RESPONSIBLE, b""))
    if company:
        document = _format_cnpj(company.group().decode())
    elif person:
        document = _format_cpf(person.group().decode()[8:19])
    elif responsible:
        document = _format_cpf(responsible.group().decode()[8:19])

    from_name = _CN_DOCUMENT.search(common_name)
    if from_name:
        common_name = common_name[: from_name.start()].strip()
        if not document:
            digits = from_name.group(1)
            document = _format_cpf(digits) if len(digits) == 11 else _format_cnpj(digits)
    return common_name, document


def _signing_time(signer_info) -> str:
    attributes = signer_info["signed_attrs"]
    if attributes.native is None:
        return ""
    for attribute in attributes:
        if attribute["type"].native == "signing_time":
            value = attribute["values"][0].native
            if isinstance(value, datetime):
                local = value.astimezone() if value.tzinfo else value
                return local.strftime("%Y-%m-%d %H:%M")
    return ""


def _certificate_matches(certificate, sid) -> bool:
    if sid.name == "issuer_and_serial_number":
        chosen = sid.chosen
        return (
            certificate.serial_number == chosen["serial_number"].native
            and certificate.issuer == chosen["issuer"]
        )
    if sid.name == "subject_key_identifier":
        return certificate.key_identifier == sid.chosen.native
    return False


def _decode_container(data: bytes) -> bytes:
    """Plain DER, PEM (`-----BEGIN PKCS7-----`) or DER in bare base64."""
    from asn1crypto import pem

    stripped = data.lstrip()
    if pem.detect(stripped):
        return pem.unarmor(stripped)[2]
    if stripped[:1] != b"\x30":  # PKCS#7 DER starts with SEQUENCE
        try:
            return base64.b64decode(b"".join(stripped.split()), validate=True)
        except ValueError:
            pass
    return data


def parse_signature_container(data: bytes) -> SignedFile:
    """Reads a PKCS#7/CMS SignedData: the enveloped content (when there is
    one) and the signers. It validates nothing: not the signature, not the
    chain, not the revocation. That would need the network (CRL, OCSP, root
    store), and the program never uses it to read a document."""
    from asn1crypto import cms

    try:
        info = cms.ContentInfo.load(_decode_container(data))
        if info["content_type"].native != "signed_data":
            raise LightFormatError("o arquivo não é uma assinatura (SignedData)")
        signed = info["content"]
        encapsulated = signed["encap_content_info"]
        content = encapsulated["content"].native if encapsulated["content"].contents else None
        certificates = []
        if signed["certificates"].native:
            certificates = [choice.chosen for choice in signed["certificates"] if choice.name == "certificate"]
        signatures: list[SignatureInfo] = []
        for signer_info in signed["signer_infos"]:
            certificate = next(
                (cert for cert in certificates if _certificate_matches(cert, signer_info["sid"])), None
            )
            name, document = _holder_document(certificate) if certificate is not None else ("", "")
            signatures.append(SignatureInfo(name, document, _signing_time(signer_info)))
    except LightFormatError:
        raise
    except Exception as exc:
        raise LightFormatError("assinatura ilegível ou corrompida") from exc
    return SignedFile(content if content else None, signatures)


def signed_content_of(data: bytes, depth: int = 4) -> SignedFile:
    """Like `parse_signature_container`, but goes down while the content is
    another signature (a `.p7m` signed twice), adding up the signers."""
    outer = parse_signature_container(data)
    signatures = list(outer.signatures)
    content = outer.content
    while content is not None and depth > 0:
        try:
            inner = parse_signature_container(content)
        except LightFormatError:
            break
        if inner.content is None:
            break
        signatures += inner.signatures
        content = inner.content
        depth -= 1
    return SignedFile(content, signatures)


# --- real type of the enveloped content ---------------------------------------------

# No `RIFF` on its own: WAV and AVI also start that way. WebP, the only RIFF
# that is an image, is recognized by the `WEBP` right after it
# (`sniff_content_type`).
_IMAGE_MAGIC = (
    b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"II*\x00", b"MM\x00*", b"GIF87a", b"GIF89a",
    b"\xff\x4f\xff\x51", b"\x00\x00\x00\x0cjP  ",
)


def sniff_content_type(data: bytes) -> str:
    """Real type of a content, from the byte signature: `pdf`, `docx`,
    `xlsx`, `pptx`, `odf`, `epub`, `image`, `rtf`, `xls`, `text` or
    `binary`. A ZIP that is not one of these is `binary`: an archive is
    never opened."""
    head = data[:8192]
    if b"%PDF-" in head[:1024]:
        return "pdf"
    if head.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                _check_package(archive)
                names = set(archive.namelist())
                if "mimetype" in names:
                    # At most 100 bytes of a member that may declare gigabytes.
                    info = archive.getinfo("mimetype")
                    if info.file_size > 1024:
                        raise LightFormatError("membro mimetype grande demais")
                    with archive.open(info) as member:
                        mimetype = member.read(100).decode("ascii", errors="ignore")
                    if mimetype.startswith("application/vnd.oasis.opendocument"):
                        return "odf"
                    if mimetype.startswith("application/epub+zip"):
                        return "epub"
                if "[Content_Types].xml" in names:
                    if any(name.startswith("word/") for name in names):
                        return "docx"
                    if any(name.startswith("xl/") for name in names):
                        return "xlsx"
                    if any(name.startswith("ppt/") for name in names):
                        return "pptx"
        except zipfile.BadZipFile:
            pass
        return "binary"
    if head.startswith(b"{\\rtf"):
        return "rtf"
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "xls"
    if (
        head.startswith(_IMAGE_MAGIC)
        or (head.startswith(b"RIFF") and head[8:12] == b"WEBP")
        or (head[4:8] == b"ftyp" and head[8:12] in (b"heic", b"heix", b"heim", b"heis", b"mif1", b"msf1"))
    ):
        return "image"
    return "binary" if looks_binary(head) else "text"


def convert_to_pdf_bytes(path: Path) -> bytes:
    """A paginated format (`.xps .oxps .epub .mobi .fb2 .svg .cbz`) as PDF,
    through PyMuPDF. The pages are those of the document (an `.svg` is a
    single one)."""
    import fitz

    try:
        document = fitz.open(path)
    except Exception as exc:
        raise LightFormatError(f"documento ilegível ou corrompido: {exc}") from exc
    try:
        if document.page_count == 0:
            raise LightFormatError("documento sem páginas")
        return document.convert_to_pdf()
    except LightFormatError:
        raise
    except Exception as exc:
        raise LightFormatError(f"falha ao converter para PDF: {exc}") from exc
    finally:
        document.close()
