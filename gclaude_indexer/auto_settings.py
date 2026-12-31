# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Window, overlap, characters per page and OCR language, decided by the
program itself after the scan.

These values are not form fields. No value suits every collection, but
asking the person to choose "pages per window" is asking for something they
have no way of knowing. The program looks at what the scan found and stores
the values in the same configuration keys, with the reason in an event.

When to resolve comes from the state of the database, with no marker of its
own:

- no pages and no windows: everything (window, overlap, characters, language);
- pages and no windows: only window and overlap (the text has already been
  read with the old limits, and the OCR language has already been used);
- windows: never. Changing window or overlap in a project that has windows
  would discard the groups (`log.update.layout_mismatch`).

Reads the inventory from the `file` table (skipped files,
`status = 'skipped'`, do not count); only opens a sample of PDFs and of text
files.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .config import ProjectConfig
from .engine_names import CLOUD_ENGINES, ENGINE_LOCAL, ENGINE_RULES
from .project import merge_project_config
from .events import record_event
from .file_types import PAGED_CATEGORIES, PDF_CATEGORY, TEXT_CATEGORY, category_of_extension
from .file_status import SKIPPED
from .i18n import nested
from .ollama_models import list_installed_models
from .settings_proposal import (
    FolderSurvey,
    _count_languages,
    _round_up,
    _survey_pdfs,
    _survey_text_files,
    installed_ocr_languages,
)

SCOPE_ALL = "all"
SCOPE_WINDOWS = "windows"

# 8 pages per window on the local engine. Measured on `demo/acervo` (matrix
# of window {8, 12, 16} x overlap {1, 2}, 3 runs per cell, identical to each
# other; docs/QUALITY.md): window 12 ties with 8 at the best F1 (68.6%, at
# 12/1 and 8/2), but with a lower type accuracy (33.3% against 44.4%); the
# rule was to replace 8 with 12 only if it stayed within 1 p.p. of the best
# F1 AND got the type right with fewer requests. 16 has the worst F1 (62.5%).
# Measured again with ornith-1.5:9b and structured output. 8/1 saves 16% of
# the time but F1 drops from 93.2% to 88.9%, so the overlap stays 2.
# 10/1 gave F1 100% and 11% less time in a single run: a candidate, not the
# default.
WINDOW_LOCAL = 8
WINDOW_RULES = 16
# The size every cloud model was measured with (docs/QUALITY.md). The larger
# models keep the pieces' limits at 16 pages, and half of the requests is
# half of the free quota.
WINDOW_CLOUD = 16
MIN_CHARS = 1500
MAX_CHARS = 4000
# A page written in Chinese, Japanese or Korean (`language_detect.CJK_SCRIPTS`):
# one character there is worth close to one model token, against about three
# in an alphabetic script, so about 800 characters take up in the window what
# 2400 take up in Portuguese. Applied page by page in the extraction
# (`extraction.capped_text`), on top of the project's limit.
CJK_CHARS_PER_PAGE = 800
# Below this share of PDF and image pages the collection is, in practice,
# made of whole documents and the overlap only repeats pages: no document is
# split across the edge of two windows.
_MULTI_PAGE_SHARE_FOR_OVERLAP = 0.05
_MULTI_PAGE_CATEGORIES = PAGED_CATEGORIES


@dataclass
class AutoSettings:
    scope: str
    pages_per_window: int
    overlap: int
    engine: str
    chars_per_page: int | None = None  # None: nothing to sample, the value in force stays
    ocr_language: str | None = None
    reasons: dict[str, str] = field(default_factory=dict)


# --- database state -----------------------------------------------------------


def resolution_scope(conn: sqlite3.Connection) -> str | None:
    """What can still be resolved in this project, or `None` (it has windows)."""
    if conn.execute("SELECT 1 FROM window LIMIT 1").fetchone() is not None:
        return None
    if conn.execute("SELECT 1 FROM page LIMIT 1").fetchone() is not None:
        return SCOPE_WINDOWS
    return SCOPE_ALL


def _inventory(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """`(relative path, category)` of the files that go into the index.
    An extension with no category (the "all" rule) is read as text."""
    rows = conn.execute(
        "SELECT relative_path, extension FROM file WHERE status != ?", (SKIPPED,)
    ).fetchall()
    return [
        (row["relative_path"], category_of_extension("." + (row["extension"] or "")) or TEXT_CATEGORY)
        for row in rows
    ]


# --- rules --------------------------------------------------------------------


def window_for_engine(engine: str) -> int:
    if engine in CLOUD_ENGINES:
        return WINDOW_CLOUD
    return WINDOW_LOCAL if engine == ENGINE_LOCAL else WINDOW_RULES


def overlap_for(window: int, multi_page_share: float) -> int:
    if multi_page_share < _MULTI_PAGE_SHARE_FOR_OVERLAP:
        return 0
    return 2 if window >= 8 else 1


def chars_from_page_lengths(lengths: list[int]) -> int | None:
    """75th percentile of the pages' text, rounded to 500, between 1500 and
    4000. `None` when no page has text."""
    if not lengths:
        return None
    ordered = sorted(lengths)
    p75 = ordered[int(0.75 * (len(ordered) - 1))]
    return max(MIN_CHARS, min(MAX_CHARS, _round_up(p75, 500)))


def _effective_engine(conn: sqlite3.Connection, config: ProjectConfig, language: str | None) -> str:
    """The engine the classification would choose now. If it cannot be
    found out (Ollama down during the scan, for example), the configured
    engine applies: `automatic` counts as local only with a model installed."""
    try:
        from .orchestrator import resolve_effective_engine

        return resolve_effective_engine(conn, config, language=language)
    except Exception:
        if config.classification_engine in (ENGINE_LOCAL, ENGINE_RULES, *CLOUD_ENGINES):
            return config.classification_engine
        try:
            return ENGINE_LOCAL if list_installed_models() else ENGINE_RULES
        except Exception:
            return ENGINE_RULES


def _language_from_survey(survey: FolderSurvey) -> str | None:
    """The project's language from the sample (`language_detect`, any
    language). Each scanned document has its language detected in the
    conversion (`ocr_detection`); this is only the last resort, for the
    scanned document with little text in a group with no known language.

    Only a language that Tesseract does not have and that cannot be
    downloaded either (not in the manifest) is left out: the rest is
    downloaded in the conversion, on demand."""
    from . import ocr_languages

    counts: Counter = survey.language_counts
    total = sum(counts.values())
    if not total:
        return None
    ranked = [code for code, _ in counts.most_common() if counts[code] / total >= 0.25][:2]
    installed = installed_ocr_languages()
    ranked = [
        code for code in ranked
        if installed is None or code in installed or ocr_languages.downloadable(code)
    ]
    return "+".join(ranked) if ranked else None


# --- resolution ---------------------------------------------------------------


def _page_share(conn: sqlite3.Connection) -> float | None:
    """Share of the pages that comes from PDFs and images, counted on the
    pages already stored. `None` when there is no page."""
    rows = conn.execute(
        "SELECT f.extension AS extension, COUNT(*) AS pages FROM page p JOIN file f ON f.id = p.file_id"
        " WHERE f.status != ? GROUP BY f.extension", (SKIPPED,)
    ).fetchall()
    total = sum(row["pages"] for row in rows)
    if not total:
        return None
    multi = sum(
        row["pages"] for row in rows
        if category_of_extension("." + (row["extension"] or "")) in _MULTI_PAGE_CATEGORIES
    )
    return multi / total


def decide(
    conn: sqlite3.Connection, config: ProjectConfig, scope: str, engine: str
) -> AutoSettings | None:
    inventory = _inventory(conn)
    if not inventory:
        return None  # nothing found in the scan: no basis to decide

    # Before any page is read, the share of PDF and image pages comes from a
    # sample of PDFs (how many pages they usually have); with the pages
    # stored, it is counted.
    survey = FolderSurvey()
    survey.by_category.update(category for _path, category in inventory)
    share: float | None = None
    if scope == SCOPE_ALL:
        source = Path(config.source_folder)
        found: dict[str, list[Path]] = {}
        for relative_path, category in inventory:
            found.setdefault(category, []).append(source / relative_path)
        try:
            texts = _survey_pdfs(found.get(PDF_CATEGORY, []), survey) + _survey_text_files(found)
            _count_languages(texts, survey)
            share = survey.multi_page_share()
        except Exception:
            survey = None  # the sample failed: window and overlap are enough
    else:
        share = _page_share(conn)
    if share is None:  # no sample and no pages: by the number of files
        multi = sum(1 for _path, category in inventory if category in _MULTI_PAGE_CATEGORIES)
        share = multi / len(inventory)

    window = window_for_engine(engine)
    overlap = overlap_for(window, share)
    decision = AutoSettings(scope=scope, pages_per_window=window, overlap=overlap, engine=engine)
    if engine in CLOUD_ENGINES:
        decision.reasons["window"] = "auto.reason.window_cloud"
    else:
        decision.reasons["window"] = (
            "auto.reason.window_local" if engine == ENGINE_LOCAL else "auto.reason.window_rules"
        )
    decision.reasons["overlap"] = (
        "auto.reason.overlap_zero" if overlap == 0 else "auto.reason.overlap_repeat"
    )
    if scope != SCOPE_ALL or survey is None:
        return decision

    chars = chars_from_page_lengths(survey.native_page_chars)
    if chars is not None:
        decision.chars_per_page = chars
        decision.reasons["chars_per_page"] = "auto.reason.chars_pdf"
    language = _language_from_survey(survey)
    if language is not None:
        decision.ocr_language = language
        decision.reasons["ocr_language"] = "auto.reason.ocr_detected"
    return decision


def resolve_auto_settings(
    conn: sqlite3.Connection, config: ProjectConfig, *, language: str | None = None, engine: str | None = None
) -> AutoSettings | None:
    """Resolves and stores what the state of the database allows. Returns the
    decision (for the tests and for whoever wants to show it) or `None` when
    nothing was changed. Only the database changes: the `config` received
    stays as it is, and the next step reloads the configuration from the
    database (`web.background_runs.TaskManager.start_step`)."""
    scope = resolution_scope(conn)
    if scope is None:
        return None
    decision = decide(conn, config, scope, engine or _effective_engine(conn, config, language))
    if decision is None:
        return None

    values = {"pages_per_window": decision.pages_per_window, "overlap": decision.overlap}
    if decision.chars_per_page is not None:
        values["chars_per_page"] = decision.chars_per_page
    if decision.ocr_language is not None:
        values["ocr_language"] = decision.ocr_language
    merge_project_config(conn, values)

    record_event(
        conn, "scan", "info", "log.settings.window",
        {
            "value": decision.pages_per_window, "overlap": decision.overlap,
            "window_reason": nested(decision.reasons["window"]),
            "overlap_reason": nested(decision.reasons["overlap"], value=decision.overlap),
        },
        language=language,
    )
    if decision.chars_per_page is not None:
        record_event(
            conn, "scan", "info", "log.settings.chars_per_page",
            {"value": decision.chars_per_page, "reason": nested(decision.reasons["chars_per_page"])},
            language=language,
        )
    if decision.ocr_language is not None:
        record_event(
            conn, "scan", "info", "log.settings.ocr_language",
            {"value": decision.ocr_language, "reason": nested(decision.reasons["ocr_language"])},
            language=language,
        )
    return decision
