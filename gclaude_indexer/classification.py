# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Common classification interface (spec section 5, step 6).

Every classification engine — `rules`, `local` — receives the
text of one window and returns the same item structure, so that the import
step does not need to know which engine ran. This module defines
that common structure and the validation required by section 7 before any
item is written.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Protocol

from .config import ProjectConfig
from .db import BatchWriter
from .engine_names import ENGINE_CLAUDE_CODE, ENGINE_RULES, ENGINE_STRUCTURED, MODEL_ENGINES
from .events import record_event
from .file_status import MARK_WINDOW_DONE, WINDOW_DONE, WINDOW_PENDING
from .file_types import is_whole_document_file
from . import raw_items
from .windows_prep import pages_for_group

VALID_ENGINES = {ENGINE_RULES, ENGINE_CLAUDE_CODE, ENGINE_STRUCTURED} | MODEL_ENGINES
VALID_CONFIDENCES = {"high", "medium", "low"}


@dataclass
class WindowPage:
    """One page inside a window — what the engines receive as input.
    `text` is already the truncated text."""

    reference: str
    file_name: str
    text: str
    has_table: bool
    image_count: int
    # Position of the page in its group, 1-based — what `item.start_order`
    # and `end_order` mean. Not the number in `reference`: in a "biblioteca"
    # collection the reference restarts at "p. 1" in every file, so in a
    # group of many files that number repeats. 0 = unknown (a page built by
    # hand), and `page_order` falls back to the reference.
    order: int = 0
    # The `file.id` of the page, for the full text kept in the search index
    # (`fulltext.page_text`). 0 = unknown (a page built by hand).
    file_id: int = 0


def page_order(page: WindowPage) -> int:
    return page.order or reference_number(page.reference)


def starts_new_document(previous: WindowPage | None, page: WindowPage) -> bool:
    """Whether `page` must open a new item because the file changed and one
    of the two files is a whole document (HTML, DOCX, TXT, e-mail…).

    PDFs and images are left to the engine: a scanned document often spans
    several image files, and a case file several PDF volumes."""
    if previous is None or page.file_name == previous.file_name:
        return False
    return is_whole_document_file(previous.file_name) or is_whole_document_file(page.file_name)


@dataclass
class ClassifiedItem:
    """Output structure common to every engine — same shape as the `item`
    table (minus `id`/`group`, filled in by whoever orchestrates)."""

    start_ref: str
    end_ref: str
    start_order: int
    end_order: int
    type: str | None
    date: str | None
    author: str | None
    summary: str | None
    has_table: bool
    has_image: bool
    engine: str
    confidence: str
    files: list[str] = field(default_factory=list)


def files_in_page_order(pages: Sequence[WindowPage]) -> list[str]:
    """The item's files in the order their pages appear: every engine (rules,
    local, Planalto acts, blank pages and coverage items)."""
    return list(dict.fromkeys(page.file_name for page in pages))


def item_for_pages(
    pages: Sequence[WindowPage],
    *,
    engine: str,
    confidence: str,
    type_: str | None = None,
    date: str | None = None,
    author: str | None = None,
    summary: str | None = None,
    has_table: bool | None = None,
    has_image: bool | None = None,
    files: Callable[[Sequence[WindowPage]], list[str]] = files_in_page_order,
    order_of: Callable[[WindowPage], int] = page_order,
) -> ClassifiedItem:
    """The item spanning `pages` (in window order): references and orders
    from the first and last page, files by `files`. `has_table`/`has_image`
    left as `None` come from the pages themselves; an engine that saw more
    (or knows better) passes its own value.

    The fields the model or the rules fill in (`type_`, `date`...) go in as
    the engine made them: `item_to_dict` normalizes them on the way to
    `raw_items.jsonl`."""
    return ClassifiedItem(
        start_ref=pages[0].reference,
        end_ref=pages[-1].reference,
        start_order=order_of(pages[0]),
        end_order=order_of(pages[-1]),
        type=type_,
        date=date,
        author=author,
        summary=summary,
        has_table=any(page.has_table for page in pages) if has_table is None else has_table,
        has_image=any(page.image_count > 0 for page in pages) if has_image is None else has_image,
        engine=engine,
        confidence=confidence,
        files=files(pages),
    )


class ClassificationEngine(Protocol):
    """Single interface every classification engine implements."""

    def classify(self, pages: list[WindowPage]) -> list[ClassifiedItem]: ...


def reference_number(reference: str) -> int:
    """Extracts the numeric part of a reference ('f. 178' -> 178)."""
    match = re.search(r"(\d+)\s*$", reference)
    return int(match.group(1)) if match else 0


# How often the classification engines commit (`db.BatchWriter`).
# A window's "done" can wait this long to show on the progress bar.
CLASSIFICATION_BATCH_SECONDS = 2.0


class WindowPageLoader:
    """Loads the pages of window after window without rereading the group.

    `load_window_pages` alone rebuilds the whole group — every page, text
    included, naturally sorted — to slice out the 16 pages of one window.
    Classifying all of a group's windows that way reads the group once per
    window: for a group of a hundred thousand pages or more that is
    thousands of reads of half a gigabyte each. This keeps only the
    group's page ids in order (a few MB) and fetches each window's pages by
    id. Same order as `windows_prep.pages_for_group`, so the same slice.

    Valid while the pages do not change — the length of one classification
    run, which only ever writes windows and items."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        # Every group seen so far: windows come in id order, and an update
        # appends a group's new windows after other groups' ones.
        self._ids: dict[str, list[int]] = {}

    def _ordered_ids(self, group_key: str) -> list[int]:
        if group_key not in self._ids:
            from .paths import natural_sort_key

            rows = self._conn.execute(
                """
                SELECT page.id, page.number, file.relative_path
                FROM page JOIN file ON file.id = page.file_id
                WHERE file.group_key = ?
                """,
                (group_key,),
            ).fetchall()
            rows.sort(key=lambda row: (natural_sort_key(row[2]), row[1]))
            self._ids[group_key] = [row[0] for row in rows]
        return self._ids[group_key]

    def load(self, window_row: sqlite3.Row) -> list[WindowPage]:
        start, end = _key_positions(window_row["key"])
        ids = self._ordered_ids(window_row["group_key"])[start - 1 : end]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        by_id = {
            row["id"]: row
            for row in self._conn.execute(
                f"SELECT page.*, file.name AS file_name FROM page"
                f" JOIN file ON file.id = page.file_id WHERE page.id IN ({placeholders})",
                ids,
            )
        }
        return [
            WindowPage(
                reference=by_id[page_id]["reference"],
                file_name=by_id[page_id]["file_name"],
                text=readable_text(by_id[page_id]["text"]),
                has_table=bool(by_id[page_id]["has_table"]),
                image_count=by_id[page_id]["image_count"],
                order=start + offset,
                file_id=by_id[page_id]["file_id"],
            )
            for offset, page_id in enumerate(ids)
        ]


def readable_text(text: str | None) -> str:
    """The page text, or `""` when it is the raw bytes of a binary file.

    Zip, font, audio and CAD files are not read as text, but pages
    converted by an older version stay in the database ("no change" in the
    scan).
    Sent to the model, those control characters made it repeat itself until
    Ollama aborted the answer ("token repeat limit reached", on a .zip
    file). An empty page is still indexed, by file name,
    through the coverage guarantee."""
    if text and "\x00" in text:
        return ""
    return text or ""


def load_window_pages(
    conn: sqlite3.Connection, window_row: sqlite3.Row, loader: WindowPageLoader | None = None
) -> list[WindowPage]:
    """Rebuilds, from the database, exactly the pages that make up a
    window — the same slice used to write the window's `.txt`.

    Pass a `WindowPageLoader` when loading many windows in a row."""
    if loader is not None:
        return loader.load(window_row)
    start, end = _key_positions(window_row["key"])
    all_pages = pages_for_group(conn, window_row["group_key"])
    block = all_pages[start - 1 : end]

    return [
        WindowPage(
            reference=row["reference"],
            file_name=row["file_name"],
            text=readable_text(row["text"]),
            has_table=bool(row["has_table"]),
            image_count=row["image_count"],
            order=start + offset,
            file_id=row["file_id"],
        )
        for offset, row in enumerate(block)
    ]


def _key_positions(key: str) -> tuple[int, int]:
    match = re.search(r"::(\d+)-(\d+)$", key)
    if not match:
        raise ValueError(f"chave de janela em formato inesperado: {key!r}")
    return int(match.group(1)), int(match.group(2))


# Cap on the summary of one item. The whole index has to fit in the context
# of a Claude project, and it is the sum of these summaries that fills it. A
# summary with no limit would turn the index into a second copy of the
# collection, which is exactly what it exists to avoid. Each engine applies
# it in its own way: the local one cuts the whole summary, the Planalto one
# cuts only the act's summary, the "ementa" (with "…"), the rules one does
# not cut.
SUMMARY_CHAR_LIMIT = 600


def normalize_confidence(value: object, fallback: str = "low") -> str:
    """`value` when it is a valid confidence level, else `fallback`: an
    engine that did not report it properly is treated with suspicion."""
    return value if isinstance(value, str) and value in VALID_CONFIDENCES else fallback


# Words a model sometimes returns instead of leaving `type` empty. Stored
# as-is they become their own document type in the index, sitting next to
# the real ones and inflating the "types found" count with nothing.
_EMPTY_TYPES = {"NULL", "NONE", "N/A", "NA", "-", "--", "?", "DESCONHECIDO", "INDEFINIDO", "SEM TIPO"}


def normalize_type(type_: object) -> str | None:
    """Canonical form of a document type, or `None`.

    Upper-cased and stripped, because a model is not consistent about case
    across windows: one collection came back with both `ÍNDICE` and
    `Índice`, which the index then listed as two different kinds of
    document and the quality report counted twice. Case is not information
    here — the type is a label, and two labels differing only in case are
    the same label.
    """
    if not isinstance(type_, str):
        return None
    cleaned = " ".join(type_.split()).upper()
    if not cleaned or cleaned in _EMPTY_TYPES:
        return None
    return cleaned


def item_to_dict(item: ClassifiedItem, window_key: str, group: str) -> dict:
    """The item's `raw_items.jsonl` line, type and date normalized."""
    return raw_items.make_line(
        window_key,
        group,
        ref_start=item.start_ref,
        ref_end=item.end_ref,
        order_start=item.start_order,
        order_end=item.end_order,
        type=normalize_type(item.type),
        date=normalize_date(item.date),
        author=item.author,
        summary=item.summary,
        has_table=bool(item.has_table),
        has_image=bool(item.has_image),
        engine=item.engine,
        confidence=item.confidence,
        files=item.files,
    )


_ISO_DATE_REGEX = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_MONTH_REGEX = re.compile(r"^\d{4}-\d{2}$")
_ISO_YEAR_REGEX = re.compile(r"^\d{4}$")


def is_calendar_day(value: object) -> bool:
    """Whether `value` is a `YYYY-MM-DD` date that exists in the calendar."""
    if not (isinstance(value, str) and _ISO_DATE_REGEX.match(value)):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def normalize_date(value: object) -> str | None:
    """The date at the highest precision it really supports, or `None`.

    Accounting and administrative documents are dated by period ("jan/
    2020", "exercício 2019"), and the model returns `2020-01` because that
    is what the document says. Requiring `YYYY-MM-DD` would discard the
    WHOLE item because of one optional field: in a large collection, whole
    items would be lost for that alone.

    Reduced precision is legitimate ISO 8601 and, what decides it here, it
    sorts correctly in the lexicographic order `artifacts.py` uses for the
    timeline (`2019-12` < `2020-01` < `2020-01-05`). So it is kept as it
    came, instead of becoming a day 1 the document does not state.

    When the finer precision does not hold, it drops one step instead of
    disappearing: `2021-09-31` (a day that does not exist) becomes
    `2021-09`, because the month is still reliable. What is no date at all
    (a range, a date in Brazilian format) becomes `None`, and the item goes
    on without it.
    """
    if not isinstance(value, str):
        return None

    text = value.strip()

    if _ISO_DATE_REGEX.match(text):
        if is_calendar_day(text):
            return text
        text = text[:7]  # the day does not exist; the month may still hold

    if _ISO_MONTH_REGEX.match(text):
        if 1 <= int(text[5:7]) <= 12:
            return text
        text = text[:4]  # impossible month; the year is left

    if _ISO_YEAR_REGEX.match(text):
        return text

    return None


def validate_item(item: dict) -> list[str]:
    """Field-by-field validation required by section 7 before writing an
    item: type, range within the group, plausible ISO date. Returns the
    list of problems found (empty if valid)."""
    errors: list[str] = []

    if not item.get("group"):
        errors.append("agrupador ausente")

    if not item.get("ref_start") or not item.get("ref_end"):
        errors.append("ref_inicial/ref_final ausente")

    if not item.get("files"):
        errors.append("arquivos ausente")

    order_start = item.get("order_start")
    order_end = item.get("order_end")
    if not isinstance(order_start, int) or not isinstance(order_end, int):
        errors.append("ordem_inicial/ordem_final devem ser inteiros")
    elif order_start > order_end:
        errors.append("ordem_inicial maior que ordem_final")

    type_ = item.get("type")
    if type_ is not None and not isinstance(type_, str):
        errors.append("tipo deve ser texto ou nulo")

    date_str = item.get("date")
    if date_str is not None:
        # The canonical form is what `normalize_date` would return: YYYY,
        # YYYY-MM or YYYY-MM-DD, the last one existing in the calendar.
        # Anything else did not go through `item_to_dict`, and the
        # validation remains the safety net.
        canonical = normalize_date(date_str)
        if canonical is None:
            errors.append(f"data fora do formato ISO (AAAA, AAAA-MM ou AAAA-MM-DD): {date_str!r}")
        elif canonical != date_str:
            errors.append(f"data não é uma data de calendário válida: {date_str!r}")

    if item.get("engine") not in VALID_ENGINES:
        errors.append(f"motor inválido: {item.get('engine')!r}")

    if item.get("confidence") not in VALID_CONFIDENCES:
        errors.append(f"confianca inválida: {item.get('confidence')!r}")

    return errors


# --- the window loop both engines share --------------------------------------


@dataclass
class WindowRunCounts:
    """What every engine counts over a classification step."""

    windows_processed: int = 0
    items_generated: int = 0
    invalid_items: int = 0
    high_confidence: int = 0
    medium_confidence: int = 0
    low_confidence: int = 0

    def count_written(self, confidence: str) -> None:
        self.items_generated += 1
        if confidence == "high":
            self.high_confidence += 1
        elif confidence == "medium":
            self.medium_confidence += 1
        else:
            self.low_confidence += 1


@dataclass
class WindowItems:
    """What an engine made of one window: its items, in order, and fields
    added to each of their lines in `raw_items.jsonl`."""

    items: list[ClassifiedItem]
    extra_fields: dict = field(default_factory=dict)


# Returned by a window callback to end the step there (asked to stop while
# waiting): that window and the ones after it stay pending.
STOP_CLASSIFYING = object()


def uncovered_pages(pages: list[WindowPage], items: list[ClassifiedItem]) -> list[WindowPage]:
    """Pages of the window that no item covers, in the order they appear."""
    covered: set[int] = set()
    for item in items:
        for number in range(item.start_order, item.end_order + 1):
            covered.add(number)
    missing = []
    for page in pages:
        number = page_order(page)
        if number not in covered:
            missing.append(page)
    return missing


# How many characters of the page text go into the emergency summary of a
# coverage item. Enough for someone to recognize what is there and decide to
# open the page; short enough for the index to remain an index, and not a
# copy of the collection.
FALLBACK_SUMMARY_CHARS = 300

def coverage_items(pages: list[WindowPage], engine: str) -> list[ClassifiedItem]:
    """Coverage items for pages the model left out.

    They exist because of the central requirement of this system: the index
    is read to find *in which PDF and on which page* a piece of information
    is, and a page missing from the index is information nobody finds
    again. A prompt can ask for full coverage; only code can guarantee it.

    Measured in the benchmark that motivated this: over a 31-page report,
    three different models (`gemma4:e4b`, `qwen3:8b`, `qwen3.5:9b`)
    returned 0 to 3 items covering at most 9.7% of the pages, all with
    "high" confidence. It is not a bad model; it is what happens when
    grouping is asked for without requiring coverage.

    These items are deliberately honest about what they are: "low"
    confidence, null type, and a summary taken from the start of the page
    itself. They do not fake a classification that did not happen. They
    guarantee that the page exists in the index, with its reference and its
    file, so that the search reaches it.

    Consecutive pages are grouped into one item, so the index is not
    bloated with one line per page when a whole block was left out.

    `engine`: the engine the item carries (both have the guarantee; in the
    rules engine it only acts after an item refused by the validation).
    """
    if not pages:
        return []

    blocks: list[list[WindowPage]] = [[pages[0]]]
    for previous, page in zip(pages, pages[1:]):
        if page_order(page) == page_order(previous) + 1 and not starts_new_document(previous, page):
            blocks[-1].append(page)
        else:
            blocks.append([page])

    items: list[ClassifiedItem] = []
    for block in blocks:
        text = " ".join(" ".join(p.text.split()) for p in block).strip()
        summary = text[:FALLBACK_SUMMARY_CHARS].rstrip()
        if len(text) > FALLBACK_SUMMARY_CHARS:
            summary += "…"
        items.append(item_for_pages(
            block, engine=engine, confidence="low", summary=summary or None,
        ))
    return items


def requeue_windows_without_lines(conn: sqlite3.Connection, jsonl_path) -> dict[str, int]:
    """Windows marked `done` with no line at all in `raw_items.jsonl` go
    back to `pending`. Returns how many per group (empty: none).

    Every classified window leaves at least one line: both engines fill
    the pages no item covers (`coverage`). A `done` window without lines
    lost its items after the fact, and nothing would ever classify it again;
    the import would turn its pages into gaps. Real case: a project
    classified on two PCs through the same Google Drive folder, where the
    database reaches the second one with the first one's windows done, but
    not the lines the first one appended to the file.

    One pass over the file, holding only window keys. No file at all means
    no window has lines."""
    with_lines: set = set()
    if jsonl_path.exists():
        for _, text in raw_items.iter_lines(jsonl_path):
            data = raw_items.parse(text)
            if data is not None:
                with_lines.add(data.get(raw_items.WINDOW))

    lost = [
        (row[0], row[1], row[2])
        for row in conn.execute("SELECT id, key, group_key FROM window WHERE status = ? ORDER BY id", (WINDOW_DONE,))
        if row[1] not in with_lines
    ]
    if not lost:
        return {}
    per_group: dict[str, int] = {}
    for _, _, group in lost:
        per_group[group] = per_group.get(group, 0) + 1
    conn.executemany(
        "UPDATE window SET status = ? WHERE id = ?", [(WINDOW_PENDING, window_id) for window_id, _, _ in lost]
    )
    conn.commit()
    return per_group


# Literal keys, so a search for an event key
# finds them in the code.
_WINDOWS_WITHOUT_LINES_KEYS = {
    "import": "log.import.windows_without_items",
    "classification": "log.classification.windows_without_items",
}


def record_windows_without_lines(
    conn: sqlite3.Connection, step: str, per_group: dict[str, int], language: str | None = None
) -> None:
    """The warning for `requeue_windows_without_lines`, under `step`
    (`import` or `classification`): how many windows and from which groups."""
    if not per_group:
        return
    record_event(
        conn, step, "warning", _WINDOWS_WITHOUT_LINES_KEYS[step],
        {
            "windows": sum(per_group.values()),
            "groups": ", ".join(f"{group} ({count})" for group, count in sorted(per_group.items())),
        },
        language=language,
    )


def classify_windows(
    conn: sqlite3.Connection,
    config: ProjectConfig,
    classify_window: Callable,
    result: WindowRunCounts,
    *,
    invalid_item_event: Callable[[ClassifiedItem, str, list[str]], tuple[str, dict]],
    coverage: tuple[str, Callable[[list[WindowPage]], list[ClassifiedItem]]] | None = None,
    should_stop=None,
    language: str | None = None,
) -> None:
    """Classifies every `pending` window: the protocol both engines follow.

    Each window ends `done`, with every item that passed `validate_item` in
    `raw_items.jsonl` and an `error` event for each one refused, or stays
    `pending` when `classify_window` gives up on it (returns `None`) or
    stops the step (returns `STOP_CLASSIFYING`). The items are flushed to
    the file before the window is queued as done, so a commit never marks
    done a window whose items could still be lost.

    `classify_window(window, pages, writer)` returns a `WindowItems`. The
    `writer` is the step's `BatchWriter`: an event the engine records itself
    either joins the batch or follows a `writer.flush()`.

    `invalid_item_event(item, window_key, errors)` gives the event key and
    params of a refused item (each engine has its own).

    `coverage` (event key, items builder): pages no written item covers get
    items of their own, after validation, so a refused item never takes its
    pages out of the index (both engines, `coverage_items`).

    One commit every couple of seconds (`BatchWriter`) instead of one per
    window plus one per event: each commit on a Drive-synced database costs
    seconds and locks the screens out."""
    jsonl_path = raw_items.path_in(config.output_folder)
    # Windows whose items were lost after the fact (a Drive sync that did
    # not bring the whole file) are classified again in this same pass.
    record_windows_without_lines(
        conn, "classification", requeue_windows_without_lines(conn, jsonl_path), language=language
    )
    pending_windows = conn.execute(
        "SELECT * FROM window WHERE status = ? ORDER BY id", (WINDOW_PENDING,)
    ).fetchall()

    loader = WindowPageLoader(conn)  # One read of each group's order
    writer = BatchWriter(conn, max_seconds=CLASSIFICATION_BATCH_SECONDS)
    with raw_items.open_for_append(jsonl_path) as jsonl_file:
        try:
            for window in pending_windows:
                if should_stop is not None and should_stop():
                    break

                pages = load_window_pages(conn, window, loader)
                outcome = classify_window(window, pages, writer)
                if outcome is STOP_CLASSIFYING:
                    break
                if outcome is None:
                    continue

                def write(item: ClassifiedItem, window=window, outcome=outcome) -> bool:
                    """Validates and writes the item. `False` when it was refused."""
                    item_dict = item_to_dict(item, window["key"], window["group_key"])
                    item_dict.update(outcome.extra_fields)
                    errors = validate_item(item_dict)
                    if errors:
                        result.invalid_items += 1
                        key, params = invalid_item_event(item, window["key"], errors)
                        writer.add(lambda c, key=key, params=params: record_event(
                            c, "classification", "error", key, params, language=language, commit=False,
                        ))
                        return False
                    raw_items.append(jsonl_file, item_dict)
                    result.count_written(item.confidence)
                    return True

                written = [item for item in outcome.items if write(item)]

                if coverage is not None:
                    # Coverage guarantee (central requirement: nothing may
                    # be missing from the index). After the validation, and
                    # not before: a refused item must not take its pages
                    # with it. With the coverage computed before, counting
                    # on those items, each item refused because of its date
                    # would be a range of pages that vanishes from the index
                    # without a trace.
                    coverage_event, coverage_items = coverage
                    missing = uncovered_pages(pages, written)
                    if missing:
                        params = {"window": window["key"], "pages": len(missing)}
                        writer.add(lambda c, params=params: record_event(
                            c, "classification", "warning", coverage_event,
                            params, language=language, commit=False,
                        ))
                        for item in coverage_items(missing):
                            write(item)

                jsonl_file.flush()
                writer.add(lambda c, window_id=window["id"]: c.execute(MARK_WINDOW_DONE, (window_id,)))
                result.windows_processed += 1
            writer.flush()
        except BaseException:
            jsonl_file.flush()
            try:
                writer.flush()
            except Exception:
                writer.discard()
            raise
