# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Outlook files (`.pst`, `.ost`).

Each message becomes a page of the file (as in the `.mbox` mailbox), with a
header ("De", "Para", "Data", "Assunto", "Pasta") and the body. Each
attachment that has text becomes a page right after its message, with a
header line that says which attachment it is: the current model (one file,
several pages) already holds that, with no new table.

The reader (`libpff-python`, LGPL-3.0-or-later) sits behind a minimal
interface (`PstReader`), replaced in the tests by a fake reader. Without the
library, `open_reader` raises `ReaderUnavailable` and the file is ignored
with the reason `unsupported`.

Huge files (tens of gigabytes) are read as a stream: one message at a time,
the page written as soon as it is ready. The progress (how many messages are
already in the partial file and how many bytes it had) is saved beside it; on
resuming after Stop (or after a crash), the partial file is cut at that point
and the messages already written are skipped, without reading the
attachments again (the expensive work).
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, Protocol

from . import resumable
from .resumable import Interrupted

# Ceilings (a third-party file must not exhaust the disk or the memory).
MAX_MESSAGES = 200_000
MAX_ATTACHMENT_BYTES = 64 * 1024 * 1024
MAX_EXTRACTED_BYTES = 2 * 1024 * 1024 * 1024
# Ceiling on the text that goes to the intermediate file (a small attachment can become a lot of text).
MAX_OUTPUT_BYTES = 2 * 1024 * 1024 * 1024
MAX_ATTACHMENTS_PER_MESSAGE = 200
MAX_FOLDER_DEPTH = 64
# The progress goes to disk every so many messages (and always on stopping).
PROGRESS_EVERY = 25


class OutlookError(Exception):
    """The file could not be read (corrupted, protected, wrong format)."""


class ReaderUnavailable(OutlookError):
    """The library that reads `.pst`/`.ost` is not on this computer."""


class PstAttachment(Protocol):
    name: str
    size: int

    def read(self, limit: int) -> bytes: ...


@dataclass
class PstMessage:
    """One message. The text fields may be computed only when read (the real
    reader does so): skipping a message already written costs nothing."""

    folder: str = ""
    sender: str = ""
    recipients: str = ""
    date: str = ""
    subject: str = ""
    plain: str = ""
    html: str = ""
    rtf: str = ""
    attachments: list = field(default_factory=list)


class PstReader(Protocol):
    # Messages and folders the reader could not open (damaged file): they
    # stay out of the text, and the conversion reports how many.
    unreadable: int

    def messages(self) -> Iterator[PstMessage]: ...

    def close(self) -> None: ...


# --- real reader (libpff) ---------------------------------------------------------


def _text(value) -> str:
    """Text of a pypff value: `str`, `bytes` (decoded with the same detection
    as the rest of the program) or nothing."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    from .text_decoding import decode_bytes

    return decode_bytes(bytes(value))[0]


def _safe(call, default=""):
    try:
        return call()
    except Exception:
        return default


class _PypffAttachment:
    def __init__(self, attachment, index: int) -> None:
        self._attachment = attachment
        self.name = _safe(lambda: _text(attachment.long_filename)) or f"anexo-{index}"
        self.size = _safe(lambda: int(attachment.size or 0), 0)

    def read(self, limit: int) -> bytes:
        return self._attachment.read_buffer(min(self.size, limit)) or b""


class _PypffMessage:
    """The fields are read when asked for, never on listing."""

    def __init__(self, message, folder: str) -> None:
        self._message = message
        self.folder = folder

    sender = property(lambda self: _safe(lambda: _text(self._message.sender_name)))
    subject = property(lambda self: _safe(lambda: _text(self._message.subject)))
    plain = property(lambda self: _safe(lambda: _text(self._message.plain_text_body)))
    html = property(lambda self: _safe(lambda: _text(self._message.html_body)))

    @property
    def rtf(self) -> str:
        raw = _safe(lambda: self._message.rtf_body, None)
        return raw.decode("latin-1") if isinstance(raw, (bytes, bytearray)) else (raw or "")

    @property
    def date(self) -> str:
        for name in ("delivery_time", "client_submit_time", "creation_time"):
            value = _safe(lambda: getattr(self._message, name), None)
            if value:
                return str(value)
        return ""

    @property
    def recipients(self) -> str:
        names: list[str] = []
        try:
            recipients = self._message.recipients
            for index in range(recipients.get_number_of_recipients()):
                entries = {}
                for record_set in recipients.get_recipient(index).record_sets:
                    for entry in record_set.entries:
                        # 0x3001: display name; 0x39FE: SMTP address.
                        if entry.entry_type in (0x3001, 0x39FE):
                            entries[entry.entry_type] = _safe(lambda: _text(entry.data_as_string))
                name, address = entries.get(0x3001, ""), entries.get(0x39FE, "")
                names.append(f"{name} <{address}>" if name and address else name or address)
        except Exception:
            pass
        names = [name for name in names if name]
        if names:
            return "; ".join(names)
        # Without the recipient table, the transport headers (when the
        # message keeps them) still say who it went to.
        headers = _safe(lambda: _text(self._message.transport_headers))
        found = re.findall(r"^(?:To|Cc):[ \t]*(.+(?:\r?\n[ \t]+.+)*)", headers, re.IGNORECASE | re.MULTILINE)
        return "; ".join(" ".join(item.split()) for item in found)

    @property
    def attachments(self) -> list:
        count = _safe(lambda: int(self._message.number_of_attachments), 0)
        found = []
        for index in range(min(count, MAX_ATTACHMENTS_PER_MESSAGE)):
            try:
                found.append(_PypffAttachment(self._message.get_attachment(index), index + 1))
            except Exception:
                continue
        return found


class _PypffReader:
    def __init__(self, path: Path) -> None:
        import pypff

        self.unreadable = 0
        self._file = pypff.file()
        try:
            self._file.open(str(path))
        except Exception as exc:
            raise OutlookError(f"arquivo do Outlook ilegível ou protegido: {exc}") from exc

    def messages(self) -> Iterator[PstMessage]:
        # Explicit stack (no recursion): folders nested too deep do not
        # overflow the stack; the order is that of the file, stable across runs.
        root = self._file.get_root_folder()
        stack: list[tuple[object, str, int]] = [(root, "", 0)]
        while stack:
            folder, path, depth = stack.pop()
            for index in range(_safe(lambda: int(folder.number_of_sub_messages), 0)):
                try:
                    message = _PypffMessage(folder.get_sub_message(index), path)
                except Exception:
                    self.unreadable += 1
                    continue
                yield message
            if depth >= MAX_FOLDER_DEPTH:
                continue
            children = []
            for index in range(_safe(lambda: int(folder.number_of_sub_folders), 0)):
                try:
                    child = folder.get_sub_folder(index)
                except Exception:
                    self.unreadable += 1
                    continue
                name = _safe(lambda: _text(child.name)) or f"pasta-{index + 1}"
                children.append((child, f"{path}/{name}" if path else name, depth + 1))
            stack.extend(reversed(children))

    def close(self) -> None:
        try:
            self._file.close()
        except Exception:
            pass


def open_reader(path: Path) -> PstReader:
    """The reader of a `.pst`/`.ost`. The tests replace this function."""
    try:
        import pypff  # noqa: F401
    except ImportError as exc:
        raise ReaderUnavailable("leitor de Outlook indisponível neste computador") from exc
    return _PypffReader(path)


# --- attachment names -------------------------------------------------------------

_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{n}" for n in range(1, 10)), *(f"lpt{n}" for n in range(1, 10))}
)
_BAD_CONTROL = re.compile(r"[\x00-\x1f]")
_BAD_CHARS = re.compile(r'[\x00-\x1f<>:"/\\|?*]')


def sanitize_attachment_name(name: str, fallback: str = "anexo") -> str:
    """A safe file name: no path separators, no characters that Windows
    refuses, no reserved name (`CON`, `NUL`...), no trailing dot or space
    and of a reasonable length (the extension is kept)."""
    # Only the last component: the name never carries a path (`..\..\x.exe`, `a/b.txt`).
    base = re.split(r"[\\/]", str(name or ""))[-1]
    base = _BAD_CHARS.sub("_", base).strip().rstrip(". ")
    if not base or set(base) <= {"_", "."}:
        base = fallback
    stem, dot, extension = base.rpartition(".")
    if not dot:
        stem, extension = base, ""
    if stem.lower() in _RESERVED_NAMES:
        stem = f"_{stem}"
    extension = extension[:16]
    stem = stem[: 120 - len(extension)].rstrip(". ") or fallback
    return f"{stem}.{extension}" if extension else stem


# --- streamed conversion ----------------------------------------------------------


def _header(message: PstMessage) -> str:
    lines = [
        f"De: {message.sender}",
        f"Para: {message.recipients}",
        f"Data: {message.date}",
        f"Assunto: {message.subject}",
        f"Pasta: {message.folder}",
    ]
    return "\n".join(lines)


def message_body(message: PstMessage) -> str:
    """The body as text: the plain one when it exists; otherwise the HTML
    (through the same reader as the rest of the program) and, last, the RTF."""
    if message.plain and message.plain.strip():
        return message.plain
    if message.html and message.html.strip():
        from .html_text import html_to_text

        return html_to_text(message.html)
    if message.rtf and message.rtf.strip():
        from striprtf.striprtf import rtf_to_text

        return rtf_to_text(message.rtf, encoding="cp1252", errors="ignore")
    return ""


@dataclass
class PstResult:
    pages: int
    messages: int
    # Why the reading stopped before the end: "messages", "output" or `None`.
    truncated: str | None = None
    # Messages and folders the reader could not open.
    unreadable: int = 0


# `attachment_text(path, original_name)` returns the text of an attachment
# already written to disk, through the extractor of its real type, or `None`
# when the type is not read (archive, binary, key, image without OCR...).
# `original_name` is the name as it came in the file (no path), before the
# sanitizing: it is what the same rules as the scan (`.env`, `id_rsa`...)
# need to see.
AttachmentText = Callable[[Path, str], "str | None"]


def convert_pst(
    source: Path,
    destination: Path,
    attachments_root: Path,
    attachment_text: AttachmentText,
    should_stop: Callable[[], bool] | None = None,
    reader_factory: Callable[[Path], PstReader] | None = None,
    on_note: Callable[[str, dict], None] | None = None,
    heartbeat: Callable[[], None] | None = None,
) -> PstResult:
    """Writes the text of the file to `destination`, one page per message
    (and one per attachment with text), separated by `workdir.PAGE_SEPARATOR`.

    Raises `Interrupted` when Stop is requested (what was already written
    stays for the resume), `ReaderUnavailable` without the library and
    `OutlookError` for an unreadable file. The attachments are written to
    `attachments_root/<n>/<name>`, read and deleted right after."""
    reader_factory = reader_factory or open_reader
    saved = resumable.read_progress(destination, source)
    try:
        skip, size, pages = int(saved["messages"]), int(saved["bytes"]), int(saved.get("pages", saved["messages"]))
        # The attachment ceiling belongs to the file, not to the run: it also applies on resume.
        extracted = int(saved.get("extracted", 0))
    except (TypeError, KeyError, ValueError):
        skip = size = pages = extracted = 0
    reader = reader_factory(source)
    truncated = None
    written = skip
    try:
        with resumable.PageWriter(destination, size, pages) as writer:

            def save() -> None:
                writer.flush()
                resumable.write_progress(
                    destination, source, messages=written, bytes=writer.size, pages=writer.pages, extracted=extracted,
                )

            for index, message in enumerate(reader.messages()):
                # Also for the messages a resumed reading skips: going
                # through them again takes time and is progress.
                if heartbeat is not None:
                    heartbeat()
                if index >= MAX_MESSAGES:
                    truncated = "messages"
                    break
                if index < skip:
                    continue
                if writer.size >= MAX_OUTPUT_BYTES:
                    truncated = "output"
                    break
                if should_stop is not None and should_stop():
                    save()
                    raise Interrupted()
                writer.write(f"{_header(message)}\n\n{message_body(message)}")
                extracted += _attachments(
                    message, attachments_root / str(index + 1), attachment_text, writer.write,
                    MAX_EXTRACTED_BYTES - extracted, on_note, lambda: writer.size >= MAX_OUTPUT_BYTES,
                )
                written = index + 1
                if written % PROGRESS_EVERY == 0:
                    save()
            writer.flush()
            pages = writer.pages
        unreadable = reader.unreadable
    finally:
        reader.close()
        shutil.rmtree(attachments_root, ignore_errors=True)

    pages = resumable.finish(destination, pages)
    return PstResult(pages=pages, messages=written, truncated=truncated, unreadable=unreadable)


def _attachments(
    message: PstMessage,
    folder: Path,
    attachment_text: AttachmentText,
    emit: Callable[[str], None],
    budget: int,
    on_note: Callable[[str, dict], None] | None,
    output_full: Callable[[], bool] = lambda: False,
) -> int:
    """Writes each attachment to the folder of the message, reads it through
    the extractor of its real type and adds a page with the text; returns
    the bytes written."""
    used = 0
    taken: set[str] = set()
    try:
        attachments = list(message.attachments)[:MAX_ATTACHMENTS_PER_MESSAGE]
    except Exception:
        return 0
    for number, attachment in enumerate(attachments, start=1):
        if output_full():
            break
        raw_name = re.split(r"[\\/]", str(getattr(attachment, "name", "") or ""))[-1]
        # The same treatment as the name written to disk (no control
        # characters, no trailing space or dot): `.env `, `id_rsa.` and
        # `chave.pem. ` must not fool the secrets rule through a difference
        # in reading.
        raw_name = _BAD_CONTROL.sub("", raw_name).strip().rstrip(". ")
        label = sanitize_attachment_name(raw_name, f"anexo-{number}")
        if label.lower() in taken:
            label = f"{number}-{label}"
        taken.add(label.lower())
        size = int(getattr(attachment, "size", 0) or 0)
        if size > MAX_ATTACHMENT_BYTES or used + size > budget:
            if on_note is not None:
                on_note("attachment_too_large", {"name": label})
            continue
        try:
            data = attachment.read(MAX_ATTACHMENT_BYTES)
        except Exception:
            if on_note is not None:
                on_note("attachment_unreadable", {"name": label})
            continue
        if not data:
            continue
        if used + len(data) > budget:
            # The declared size lied: the ceiling applies to what was read.
            if on_note is not None:
                on_note("attachment_too_large", {"name": label})
            continue
        folder.mkdir(parents=True, exist_ok=True)
        target = (folder / label).resolve()
        if not target.is_relative_to(folder.resolve()):
            if on_note is not None:
                on_note("attachment_unreadable", {"name": label})
            continue
        target.write_bytes(data)
        used += len(data)
        try:
            text = attachment_text(target, raw_name)
        except Exception:
            # A type that is not read returns `None` with no error; an error
            # here is an attachment that should have text and could not be read.
            text = None
            if on_note is not None:
                on_note("attachment_unreadable", {"name": label})
        finally:
            # The extractor may have renamed the file (real type different
            # from the extension): the whole folder of the message goes away,
            # not only the target.
            shutil.rmtree(folder, ignore_errors=True)
        if text and text.strip():
            # The text has a ceiling too: a small attachment can become a lot of text.
            emit(f"Anexo: {label} (mensagem: {message.subject})\n\n{text}")
    shutil.rmtree(folder, ignore_errors=True)
    return used
