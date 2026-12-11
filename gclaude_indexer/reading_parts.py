# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""The whole text of the large documents, in parts that claude.ai reads
through the Google Drive connector.

The index and the timeline say where each document is; its text stays in the
original. Measured: the connector returns less than a quarter of the text of
a PDF of a few hundred pages and nothing of a very large PDF. Without the
parts, Claude answers about what it has not read.

Each part has up to `config.reading_part_chars` characters, with one marker
per page (`--- p. N (f. M) ---`). The parts live in `<output>/leitura/` and
do not go to the Claude Project: the connector reads them in the Drive
folder. The map `leitura.md` goes in the package and says which parts each
document has.

The text comes from the topic search (`fulltext`), which keeps the whole
text; the `page` table cuts each page at `chars_per_page`.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from .config import READING_PART_CHARS_MAX, READING_PART_CHARS_MIN, ProjectConfig
from .file_status import CONVERSION_SUCCEEDED, in_params
from .i18n import translate
from .output_names import LEITURA_FOLDER, LEITURA_MAP_FILENAME
from .run_control import checkpoint

# Triggers measured on the reference collection: above this the connector
# does not return the whole original (or returns it too slowly to check).
PAGES_TRIGGER = 100
SIZE_TRIGGER = 20 * 1024 * 1024
PART_GLOB = "*-parte-*.md"
FOLDER_MARKER = ".gclaude-leitura"
_PART_RE = re.compile(r"-parte-\d{3,}\.md$")

# Lines of the text that would be mistaken for what the program writes: the
# page marker, the mark of a page with no text/with a table and the header.
# They get `ESCAPE` in front; a line that already starts with it gets one
# more, and the way back removes exactly one.
ESCAPE = "›"
HEADER_PREFIX = "> GClaude Indexer ·"
_MARKER_LIKE = re.compile(r"^(?:" + re.escape(ESCAPE) + r"|--- p\.|\[p\. \d|" + re.escape(HEADER_PREFIX) + ")")
_WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{n}" for n in range(1, 10)), *(f"LPT{n}" for n in range(1, 10))}
# The relative path of a part stays within ~110 characters (`leitura/` +
# group folder + name), so that the output can be up to ~150 characters deep
# in Drive without hitting the Windows limit of 260.
GROUP_SLUG_CHARS = 24
NAME_SLUG_CHARS = 40


def short_hash(text: str, size: int = 6) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:size]


def slug(text: str, limit: int) -> str:
    """A file name that any system accepts: no accents, only
    `[A-Za-z0-9_-]`, up to `limit` characters; a Windows reserved name
    (`CON`, `LPT1`...) gets `_`."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    plain = re.sub(r"-{2,}", "-", re.sub(r"[^A-Za-z0-9_-]+", "-", plain)).strip("-_")[:limit].strip("-_") or "x"
    if plain.upper() in _WINDOWS_RESERVED:
        plain += "_"
    return plain


def project_hash(conn: sqlite3.Connection, config: ProjectConfig) -> str:
    """The prefix of the parts of a project: from the `created_at` of the
    project, which does not change with the name; with no row in `project`,
    from the name."""
    try:
        row = conn.execute("SELECT created_at, id FROM project ORDER BY id LIMIT 1").fetchone()
    except sqlite3.Error:
        row = None
    base = f"{row[0]}|{row[1]}" if row else f"name|{config.name}"
    return short_hash(base)


def normalized_path(relative_path: str) -> str:
    return relative_path.replace("\\", "/")


def path_hash(relative_path: str) -> str:
    return short_hash(normalized_path(relative_path))


def part_folder(group_key: str | None) -> str:
    group = group_key or "-"
    return f"{slug(group, GROUP_SLUG_CHARS)}-{short_hash(group)}"


def _part_suffix(relative_path: str) -> str:
    """The piece of the name that identifies the document: the name and the
    hash of the path. The cleanup matches on all of it, not only on the
    short hash."""
    stem = Path(normalized_path(relative_path)).stem
    return f"-{slug(stem, NAME_SLUG_CHARS)}-{path_hash(relative_path)}-parte-"


def part_name(projhash: str, relative_path: str, number: int) -> str:
    return f"{projhash}{_part_suffix(relative_path)}{number:03d}.md"


def escape_line(line: str) -> str:
    return ESCAPE + line if _MARKER_LIKE.match(line) else line


def unescape_line(line: str) -> str:
    return line[len(ESCAPE):] if line.startswith(ESCAPE) else line


def normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _escape_text(text: str) -> str:
    return "\n".join(escape_line(line) for line in normalize_newlines(text).split("\n"))


@dataclass
class Page:
    number: int
    reference: str
    text: str = ""
    has_text: bool = False
    has_table: bool = False


@dataclass
class Part:
    name: str
    first: Page
    last: Page
    text: str = ""


@dataclass
class Entry:
    """One document of the map `leitura.md`."""
    path: str
    group: str | None
    kind: str  # "parts", "no_text", "not_available", "stale"
    parts: list[Part] = field(default_factory=list)
    folder: str = ""
    no_text_pages: list[int] = field(default_factory=list)
    table_pages: list[int] = field(default_factory=list)
    page_count: int = 0
    ocr_failed: bool = False


def page_range(first: Page, last: Page | None = None) -> str:
    """`p. 3` or `p. 3–9`, with the folio in parentheses when it says
    something else: `p. 3–9 (f. 12–f. 18)`. In library mode the reference is
    the page itself and is not repeated; a reference that is empty or equal
    at both ends appears only once."""
    if last is None or last.number == first.number:
        label = f"p. {first.number}"
        ref = first.reference
        is_own = ref == label
    else:
        label = f"p. {first.number}–{last.number}"
        a, b = first.reference, last.reference
        ref = (a if a == b else f"{a}–{b}") if a and b else (a or b)
        is_own = a == f"p. {first.number}" and b == f"p. {last.number}"
    if not ref or is_own or ref == label:
        return label
    return f"{label} ({ref})"


def _marker(page: Page, last: Page | None = None, cont: bool = False) -> str:
    return f"--- {page_range(page, last)}{' (cont.)' if cont else ''} ---"


def _ranged_text(conn: sqlite3.Connection, file_id: int, first: int, last: int | None) -> list[tuple[str, str]]:
    """The passages, `(locator, text)`, of a file with a range of rowids."""
    if last is None or last < first:
        return []
    rows = conn.execute(
        "SELECT locator, text FROM fulltext WHERE rowid BETWEEN ? AND ? AND file_id = ? ORDER BY rowid",
        (first, last, file_id),
    ).fetchall()
    return [(row[0] or "", row[1] or "") for row in rows]


# Files per query when reading those with no range: below the parameter
# limit of any SQLite.
_UNRANGED_CHUNK = 500


def _unranged_texts(conn: sqlite3.Connection, file_ids: list[int]) -> dict[int, list[tuple[str, str]]]:
    """The passages of the files with no range (an index from an older
    version that `fulltext.backfill_ranges` could not fill), all in one read
    of the table. `file_id` is UNINDEXED: one query per file would read the
    whole table for each one, hours on a large collection."""
    texts: dict[int, list[tuple[str, str]]] = {file_id: [] for file_id in file_ids}
    for start in range(0, len(file_ids), _UNRANGED_CHUNK):
        batch = file_ids[start:start + _UNRANGED_CHUNK]
        placeholders = ", ".join("?" for _ in batch)
        for file_id, locator, text in conn.execute(
            f"SELECT file_id, locator, text FROM fulltext WHERE file_id IN ({placeholders}) ORDER BY rowid", batch
        ):
            texts[file_id].append((locator or "", text or ""))
    return texts


def _pages(conn: sqlite3.Connection, file_id: int, passages: list[tuple[str, str]]) -> list[Page] | None:
    """The pages with the whole text; `None` when a passage points to a page
    the file no longer has (stale text)."""
    pages = [
        Page(row[0], row[1] or "", has_table=bool(row[2]))
        for row in conn.execute(
            "SELECT number, reference, has_table FROM page WHERE file_id = ? ORDER BY number", (file_id,)
        )
    ]
    by_ref: dict[str, Page] = {}
    for page in pages:
        if page.reference in by_ref:
            # Two pages with the same reference: the passage does not say
            # which one it belongs to, and putting everything in the first
            # would say that the other has no text.
            return None
        by_ref[page.reference] = page
    texts: dict[int, list[str]] = {}
    for locator, text in passages:
        page = by_ref.get(locator.split(" · ", 1)[0])
        if page is None:
            return None
        texts.setdefault(page.number, []).append(text)
    for page in pages:
        pieces = texts.get(page.number)
        if pieces:
            page.text = normalize_newlines("\n".join(pieces)).strip("\n")
            page.has_text = bool(page.text.strip())
    return pages


def _blocks(pages: list[Page], t) -> list[tuple[Page, Page, str | None, str | None]]:
    """The blocks of the text in order: `(first, last, text, mark)`.
    A page with no text becomes only a mark; a page with a table has text
    and a mark. Consecutive pages with the same text: the first goes whole
    (with the table mark, if it has one), and the following ones become a
    mark that points to it. The first must not become a mark too, with only
    200 characters of the text: the rest would be in no part at all."""
    blocks: list[tuple[Page, Page, str | None, str | None]] = []
    i = 0
    while i < len(pages):
        page = pages[i]
        if not page.has_text:
            blocks.append((page, page, None, "[" + t("reading.mark.no_text", page=page.number) + "]"))
            i += 1
            continue
        j = i
        while j + 1 < len(pages) and pages[j + 1].has_text and pages[j + 1].text == page.text:
            j += 1
        mark = "[" + t("reading.mark.table", page=page.number) + "]" if page.has_table else None
        blocks.append((page, page, page.text, mark))
        if j > i:
            repeated = t("reading.mark.same_text", count=j - i, page=page.number)
            if any(p.has_table for p in pages[i + 1 : j + 1]):
                repeated += "; " + t("reading.mark.same_text_table")
            blocks.append((pages[i + 1], pages[j], None, f"[{repeated}]"))
        i = j + 1
    return blocks


def _split(text: str, room: int) -> tuple[str, str]:
    """Cuts `text` at up to `room` characters: at the last paragraph,
    otherwise at the last line, otherwise at the last space, otherwise in
    the middle. The separator stays in the first piece, so that the way back
    joins the two without losing anything."""
    if len(text) <= room:
        return text, ""
    for sep in ("\n\n", "\n", " "):
        cut = text.rfind(sep, 0, room - len(sep) + 1)
        if cut > room // 3:
            return text[: cut + len(sep)], text[cut + len(sep):]
    return text[:room], text[room:]


def _header(t, config: ProjectConfig, path: str, first: Page, last: Page, number: int, total: int) -> str:
    page_span = page_range(first, last)
    return "\n".join((
        f"{HEADER_PREFIX} {t('reading.header.title', project=config.name)}",
        f"{HEADER_PREFIX} {t('reading.header.original', path=path)}",
        f"{HEADER_PREFIX} {t('reading.header.part', number=number, total=total, range=page_span)}",
        f"{HEADER_PREFIX} {t('reading.header.untrusted')}",
        "",
    )) + "\n"


def build_parts(pages: list[Page], budget: int, t) -> list[tuple[Page, Page, list[str]]]:
    """The parts without the header: `(first page, last, pieces)`.
    `budget` already discounts the header. Each piece is a marker, the
    escaped text and, if there is one, the mark; a page larger than the part
    goes in pieces with "(cont.)"."""
    parts: list[tuple[Page, Page, list[str]]] = []
    current: list[str] = []
    size = 0
    start: Page | None = None
    end: Page | None = None

    def close():
        nonlocal current, size, start
        if current:
            parts.append((start, end, current))
        current, size, start = [], 0, None

    def add(first: Page, last: Page, piece: str):
        nonlocal size, start, end
        if start is None:
            start = first
        current.append(piece)
        size += len(piece)
        end = last

    for first, last, text, mark in _blocks(pages, t):
        if text is None:
            line = _marker(first, last)
            # A page with no text: the mark on the line below (the way back
            # recognizes it by `_MARK_LINE`). Equal pages: on the marker line,
            # even when it is a single one.
            on_the_line = last is not first or first.has_text
            piece = f"{line} {mark}\n" if on_the_line else f"{line}\n{mark}\n"
            if size and size + len(piece) > budget:
                close()
            add(first, last, piece)
            continue
        tail = f"{mark}\n" if mark else ""
        whole = f"{_marker(first)}\n{_escape_text(text)}\n{tail}"
        if len(whole) <= budget:
            if size and size + len(whole) > budget:
                close()
            add(first, first, whole)
            continue
        rest = text
        continued = False
        while rest:
            head = _marker(first, cont=continued) + "\n"
            room = budget - size - len(head) - 1 - len(tail)
            if size and room < budget // 4:
                close()
                continue
            chunk, rest = _split(rest, max(room, 1))
            add(first, first, head + _escape_text(chunk) + "\n" + ("" if rest else tail))
            continued = True
            if rest:
                close()
    close()
    return parts


_MARKER_LINE = re.compile(r"^--- p\. (\d+)(?:–\d+)?(?: \((?!cont\.\))[^)]*\))?( \(cont\.\))? ---(?: .*)?$")
_MARK_LINE = re.compile(r"^\[p\. \d+:")


def reassemble(part_texts: list[str]) -> dict[int, str]:
    """The way back from the parts to the text of each page (tests and
    checking): removes header, markers, marks and escape, and joins the
    "(cont.)" pieces."""
    pages: dict[int, str] = {}
    for text in part_texts:
        lines = text.split("\n")
        while lines and lines[0].startswith(HEADER_PREFIX):
            lines.pop(0)
        if lines and lines[0] == "":
            lines.pop(0)
        if lines and lines[-1] == "":
            lines.pop()
        current: int | None = None
        cont = False
        body: list[str] = []

        def close():
            if current is None:
                return
            if body and _MARK_LINE.match(body[-1]):
                body.pop()
            piece = "\n".join(unescape_line(line) for line in body)
            pages[current] = pages.get(current, "") + piece if cont else piece

        for line in lines:
            found = _MARKER_LINE.match(line)
            if found:
                close()
                current, cont, body = int(found.group(1)), bool(found.group(2)), []
                continue
            body.append(line)
        close()
    return pages


def _needs_parts(text_chars: int, page_count: int, size: int, budget: int) -> bool:
    return text_chars > budget or page_count > PAGES_TRIGGER or size > SIZE_TRIGGER


def plan_entries(
    conn: sqlite3.Connection, config: ProjectConfig, language: str, should_stop=None,
) -> list[tuple[Entry, list[str]]]:
    """What the reading in parts writes: each entry of the map and the text
    of each of its parts.

    The text is only read for the files that will have parts. The size of
    the text of each file is kept in `fulltext_file.text_chars`, counted the
    first time from the very text read here (never from another source: it
    is what decides whether the document has parts) and cleared when the
    file is indexed again. Otherwise every generation would read the text of
    every file just to count."""
    from .artifacts import legislation_file_test

    t = lambda key, **kw: translate(language, key, **kw)  # noqa: E731
    budget = max(READING_PART_CHARS_MIN, min(config.reading_part_chars, READING_PART_CHARS_MAX))
    projhash = project_hash(conn, config)
    is_legislation = legislation_file_test(conn)
    marks, values = in_params(CONVERSION_SUCCEEDED)
    rows = [
        row for row in conn.execute(
            f"SELECT id, relative_path, name, group_key, size, page_count, ocr_failed FROM file"
            f" WHERE status IN ({marks}) ORDER BY group_key, relative_path",
            values,
        ).fetchall()
        if not is_legislation(row["group_key"], row["name"])
    ]
    ranges = {
        row[0]: (row[1], row[2], row[3])
        for row in conn.execute("SELECT file_id, first_rowid, last_rowid, text_chars FROM fulltext_file")
    }
    pages_per_file = dict(conn.execute("SELECT file_id, COUNT(*) FROM page GROUP BY file_id"))

    def needed(row, chars: int) -> bool:
        return _needs_parts(chars, pages_per_file.get(row["id"], 0), row["size"] or 0, budget)

    # Those with no range whose text will be read (to count or for the
    # parts): all at once.
    unranged = _unranged_texts(conn, [
        row["id"] for row in rows
        if row["id"] in ranges and ranges[row["id"]][0] is None
        and (ranges[row["id"]][2] is None or needed(row, ranges[row["id"]][2]))
    ])

    def text_of(file_id: int) -> list[tuple[str, str]]:
        first, last, _chars = ranges[file_id]
        return unranged[file_id] if first is None else _ranged_text(conn, file_id, first, last)

    counted: list[tuple[int, int]] = []
    result: list[tuple[Entry, list[str]]] = []
    for row in rows:
        checkpoint(should_stop)
        path = normalized_path(row["relative_path"])
        total_pages = pages_per_file.get(row["id"], 0)
        if row["id"] not in ranges:
            # The topic search does not have the file yet.
            if needed(row, 0):
                result.append((Entry(path, row["group_key"], "not_available", page_count=total_pages), []))
            continue
        passages = None
        chars = ranges[row["id"]][2]
        if chars is None:
            passages = text_of(row["id"])
            chars = sum(len(text) for _, text in passages)
            counted.append((chars, row["id"]))
        if not needed(row, chars):
            continue
        if passages is None:
            passages = text_of(row["id"])
        pages = _pages(conn, row["id"], passages)
        if pages is None:
            result.append((Entry(path, row["group_key"], "stale", page_count=total_pages), []))
            continue
        no_text = [p.number for p in pages if not p.has_text]
        tables = [p.number for p in pages if p.has_text and p.has_table]
        if not pages or len(no_text) == len(pages):
            result.append((Entry(
                path, row["group_key"], "no_text", no_text_pages=no_text, page_count=len(pages),
                ocr_failed=bool(row["ocr_failed"]),
            ), []))
            continue
        # The longest possible header goes into the budget.
        header_chars = len(_header(t, config, path, pages[0], pages[-1], 999, 999))
        raw_parts = build_parts(pages, max(budget - header_chars, 1000), t)
        folder = part_folder(row["group_key"])
        parts: list[Part] = []
        texts: list[str] = []
        for n, (first_page, last_page, pieces) in enumerate(raw_parts, start=1):
            name = part_name(projhash, row["relative_path"], n)
            body = _header(t, config, path, first_page, last_page, n, len(raw_parts)) + "".join(pieces)
            parts.append(Part(name, first_page, last_page))
            texts.append(body)
        result.append((Entry(
            path, row["group_key"], "parts", parts=parts, folder=folder,
            no_text_pages=no_text, table_pages=tables, page_count=len(pages),
            ocr_failed=bool(row["ocr_failed"]),
        ), texts))
    if counted:
        conn.executemany("UPDATE fulltext_file SET text_chars = ? WHERE file_id = ?", counted)
        conn.commit()
    return result


# --- writing and cleanup -----------------------------------------------


def _write_exact(path: Path, text: str) -> bool:
    """Writes only if the content changed, comparing byte by byte (the text
    of a document may have dates; `write_if_changed` would ignore them)."""
    data = text.encode("utf-8")
    try:
        if path.read_bytes() == data:
            return False
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return True


def _is_link(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", None)
    return path.is_symlink() or bool(is_junction and is_junction())


def reading_root(output_folder: str | Path) -> Path:
    return Path(output_folder) / LEITURA_FOLDER


def _safe_dirs(root: Path) -> list[Path]:
    """The folders of `root` that the cleanup may touch: inside the output,
    without following a link (symlink) or a junction."""
    if not root.is_dir() or _is_link(root):
        return []
    base = root.resolve()
    folders = [root]
    for entry in sorted(root.iterdir()):
        if entry.is_dir() and not _is_link(entry) and entry.resolve().is_relative_to(base):
            folders.append(entry)
    return folders


def clean_parts(output_folder: str | Path, keep: set[Path] | None = None, *, suffixes: set[str] | None = None) -> int:
    """Deletes the leftover parts: those not in `keep`, or (with `suffixes`,
    from `_part_suffix`) only those of these documents. Only `*-parte-*.md`,
    the marker and empty folders; nothing outside `leitura/`."""
    root = reading_root(output_folder)
    deleted = 0
    keep_resolved = {p.resolve() for p in (keep or set())}
    for folder in _safe_dirs(root):
        if folder == root:
            continue
        for part_file in folder.glob(PART_GLOB):
            if not part_file.is_file() or _is_link(part_file) or not _PART_RE.search(part_file.name):
                continue
            if suffixes is not None:
                if not any(s in part_file.name for s in suffixes):
                    continue
            elif part_file.resolve() in keep_resolved:
                continue
            try:
                part_file.unlink()
                deleted += 1
            except OSError:
                pass
        try:
            next(folder.iterdir())
        except StopIteration:
            try:
                folder.rmdir()
            except OSError:
                pass
        except OSError:
            pass
    return deleted


def _remove_folder(output_folder: str | Path) -> None:
    """The parts, the marker and the `leitura/` folder if it ended up empty."""
    clean_parts(output_folder, set())
    root = reading_root(output_folder)
    marker = root / FOLDER_MARKER
    if marker.is_file() and not _is_link(marker):
        try:
            marker.unlink()
        except OSError:
            pass
    try:
        if root.is_dir() and not _is_link(root):
            root.rmdir()
    except OSError:
        pass


def remove_reading(output_folder: str | Path, *, remove_map: bool = True) -> None:
    """Turning the reading in parts off (or deleting the project): the
    parts, the marker, the empty folders and, with `remove_map`, the map.
    The generation passes `remove_map=False` and deletes the map itself, so
    that it enters the list of what to remove from the Project."""
    _remove_folder(output_folder)
    if not remove_map:
        return
    map_file = Path(output_folder) / LEITURA_MAP_FILENAME
    try:
        map_file.unlink()
    except OSError:
        pass


def remove_parts_of(output_folder: str | Path, relative_paths) -> int:
    """The parts of the documents that left or changed (`invalidation`)."""
    suffixes = {_part_suffix(p) for p in relative_paths}
    return clean_parts(output_folder, suffixes=suffixes) if suffixes else 0


@dataclass
class WriteResult:
    entries: list[Entry]
    written: int
    removed: int
    unsafe: bool = False


def write_parts(conn: sqlite3.Connection, config: ProjectConfig, language: str, should_stop=None) -> WriteResult:
    """`should_stop` is checked at every file of the plan and at every part
    written: stopping leaves each part whole, the old one or the new one,
    and the next generation writes the ones that are missing."""
    entries = plan_entries(conn, config, language, should_stop)
    root = reading_root(config.output_folder)
    keep: set[Path] = set()
    written = 0
    if any(e.parts for e, _ in entries) and not _safe_to_write(config.output_folder, root):
        raise ReadingFolderUnsafe(str(root))
    # Everything is checked before the first write: an unsafe folder at the
    # end of the list does not leave the first parts written. `_is_link`
    # without `exists()`: a broken link says False in `exists()`.
    marker = root / FOLDER_MARKER
    to_write: list[tuple[Path, str]] = []
    for entry, texts in entries:
        folder = root / entry.folder
        if entry.parts and not _safe_to_write(config.output_folder, folder):
            raise ReadingFolderUnsafe(str(folder))
        for part, text in zip(entry.parts, texts):
            path = folder / part.name
            if _is_link(path):
                raise ReadingFolderUnsafe(str(path))
            to_write.append((path, text))
    if to_write and _is_link(marker):
        raise ReadingFolderUnsafe(str(marker))
    for path, text in to_write:
        checkpoint(should_stop)
        keep.add(path)
        if _write_exact(path, text):
            written += 1
    if keep:
        if not marker.exists():
            _write_exact(marker, "GClaude Indexer: partes de leitura (geradas; não edite).\n")
        removed = clean_parts(config.output_folder, keep)
    else:
        removed = clean_parts(config.output_folder, set())
        _remove_folder(config.output_folder)
    return WriteResult([e for e, _ in entries], written, removed)


class ReadingFolderUnsafe(OSError):
    """`leitura/` (or a folder inside it) is a link or a junction, or lies
    outside the output folder: writing there would write somewhere else."""


def _safe_to_write(output_folder: str | Path, folder: Path) -> bool:
    """The folder is not a link or a junction (nor is any above it up to
    the output) and, once resolved, lies inside the output."""
    base = Path(output_folder)
    current = folder
    # From `folder` up to `leitura/`, not counting the output itself: the
    # folder the user chose may be a junction (the resolution below follows
    # both).
    while current != base and current.parent != current:
        if _is_link(current):
            return False
        current = current.parent
    try:
        return folder.resolve().is_relative_to(base.resolve())
    except OSError:
        return False


def is_part_name(name: str) -> bool:
    return bool(_PART_RE.search(name))


def map_exists(output_folder: str | Path) -> bool:
    return (Path(output_folder) / LEITURA_MAP_FILENAME).is_file()


__all__ = [
    "Entry", "Part", "WriteResult", "build_parts", "clean_parts", "is_part_name", "map_exists",
    "plan_entries", "project_hash", "reassemble", "remove_parts_of", "remove_reading", "write_parts",
]
