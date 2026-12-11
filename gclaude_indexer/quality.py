# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Quality summary of a run, to compare engines and models.

Everything comes from what the pipeline already records — `item.confidence`,
type, date, file status and page gaps. There is no new data model: the goal
is to let the same collection run with different engines and compare the
numbers side by side.

**About the score:** it is a synthesis of the measurements below, useful to
compare runs of the same collection against each other. It measures the
engine's *declared self-confidence* and how much it filled in the fields —
it does not measure actual correctness, which would require a hand-checked
answer key. An engine can score well here and still classify something
wrong.
"""

from __future__ import annotations

from datetime import datetime

from .config import ProjectConfig
from .file_status import FAILED, WINDOW_PENDING
from .local_models import model_to_use

_WEIGHTS = {"high": 1.0, "medium": 0.6, "low": 0.2}

# Column name cannot be a `?` SQL parameter, so `_count_nulls` (used by
# `_measure`) builds the query with string
# interpolation. Today it is only ever called with literals
# from this file, so there is no injection — but "column name" is exactly
# the kind of thing that stops being a literal the day someone wires a
# request parameter into it. This allowlist is what keeps that safe: any
# name outside it raises instead of reaching the query.
_NULLABLE_COLUMNS = frozenset({"type", "date", "summary"})


def _count_nulls(conn, column: str) -> int:
    """Items with `column` empty."""
    if column not in _NULLABLE_COLUMNS:
        raise ValueError(f"column not allowed: {column!r}")
    return conn.execute(
        f"SELECT COUNT(*) FROM item WHERE {column} IS NULL OR TRIM({column}) = ''"
    ).fetchone()[0]

# Below this share of dated items, the collection is treated as one whose
# documents simply do not carry dates, and `date` stops counting towards
# the fill rate.
#
# The reason is a measurement, not a preference. A collection of teaching
# material scored low even though almost every item had high confidence:
# `date` was empty on all of them, and empty was the *correct* answer — lecture notes are not dated documents. The formula charged 15 of
# the 30 fill-rate points for that, so the score punished the engine for
# being right, and 100 was unreachable no matter how good the
# classification got.
#
# 5% rather than 0: a collection with a handful of dated items among
# thousands is still an undated collection, and one stray date the model
# invented must not switch a whole collection into being graded on a field
# it does not have.
_DATED_COLLECTION_THRESHOLD = 0.05


def _fill_rate(total: int, missing_type: int, missing_date: int) -> tuple[float, bool]:
    """`(fill_rate, date_counted)` — how completely the fields are filled.

    `type` always counts: any collection has document types, and a missing
    one is a real gap in the index.

    `date` counts only when this collection turns out to have dates at all
    (see `_DATED_COLLECTION_THRESHOLD`). When it does not, the rate is
    measured on `type` alone, and the flag tells the screen to say so —
    a score that silently changes what it measures would be worse than the
    one it replaces.
    """
    if total <= 0:
        return 0.0, False

    dated = total - missing_date
    date_counted = (dated / total) >= _DATED_COLLECTION_THRESHOLD
    if date_counted:
        return 1 - ((missing_type + missing_date) / (2 * total)), True
    return 1 - (missing_type / total), False


def _coverage(conn) -> tuple[int, int, int]:
    """`(total, covered, classified)` of the collection's pages.

    A *covered* page falls inside some item **of its own group**. A
    *classified* page is covered by an item the model really described: an
    item of `low` confidence is the coverage guarantee at work, not
    classification.

    The sheet is the position of the page in the group
    (`group_page_positions`), the same one that produced
    `item.start_order`. It is not `page.number`, which is the page inside
    the file (1..391 in the largest PDF of one collection, against sheets
    1..2830 of the group): the two numbers are unrelated, and an SQL
    comparison of them without a join kept reporting 100.0% against a real
    82.7% after 967 items (a hole of 500 sheets) were removed from the
    index. Nor is it the number inside `page.reference`, which in a
    "biblioteca" collection restarts at 1 in every file.
    """
    from .windows_prep import group_page_counts

    # Only the number of sheets of each group (without reading the pages)
    # and a sweep over differences instead of comparing each sheet with
    # each item of the group: O(sheets + items), not O(sheets × items).
    # With more than a hundred thousand pages, the alternative reads the
    # text of all of them on every refresh of the Run screen.
    ranges: dict[str, list[tuple[int, int, str]]] = {}
    for group_key, start, end, confidence in conn.execute(
        "SELECT group_key, start_order, end_order, confidence FROM item"
    ):
        ranges.setdefault(group_key, []).append((start, end, confidence))

    total = covered = classified = 0
    for group_key, n in group_page_counts(conn).items():
        total += n
        all_ranges = [0] * (n + 2)
        described_ranges = [0] * (n + 2)
        for first, last, level in ranges.get(group_key, []):
            if first is None or last is None:
                continue
            first, last = max(1, first), min(n, last)
            if first > last:
                continue
            all_ranges[first] += 1
            all_ranges[last + 1] -= 1
            if level != "low":
                described_ranges[first] += 1
                described_ranges[last + 1] -= 1
        in_all = in_described = 0
        for sheet in range(1, n + 1):
            in_all += all_ranges[sheet]
            in_described += described_ranges[sheet]
            if in_all > 0:
                covered += 1
                if in_described > 0:
                    classified += 1
    return total, covered, classified


def _measure(conn) -> dict:
    """The quality score and the measurements that make it up, over the
    current items. The one calculation of the score: the header of the
    Result screen, the completion notice and the "Compare engines" table
    read from here."""
    total_items = conn.execute("SELECT COUNT(*) FROM item").fetchone()[0]

    confidence = {"high": 0, "medium": 0, "low": 0}
    for level, count in conn.execute(
        "SELECT confidence, COUNT(*) FROM item GROUP BY confidence"
    ):
        if level in confidence:
            confidence[level] = count

    missing_type = _count_nulls(conn, "type")
    missing_date = _count_nulls(conn, "date")
    missing_summary = _count_nulls(conn, "summary")

    failed_files = conn.execute(
        "SELECT COUNT(*) FROM file WHERE status = ?", (FAILED,)
    ).fetchone()[0]
    windows_pending = conn.execute(
        "SELECT COUNT(*) FROM window WHERE status = ?", (WINDOW_PENDING,)
    ).fetchone()[0]

    # Coverage: how many of the extracted pages are inside some item.
    #
    # It is the measurement that matters most for the real use of this
    # system: the index exists to take someone to the right PDF, on the
    # right page, and a page that appears in no item is information nobody
    # finds again. Measured on a 31-page report: four models returned 0 to
    # 3 items covering 9.7% of the pages, ALL with "high" confidence and
    # every field filled in. A formula without coverage scores that near
    # 100: the score does not look at the hole.
    total_pages, covered_pages, classified_pages = _coverage(conn)
    # The score measures CLASSIFIED coverage, not presence in the index.
    # `_group_pages_into_items` emits an item for every page of the window,
    # so presence is guaranteed by construction and would be worth 40 of 40
    # points even in a run where the model answered nothing.
    # `covered_pages` is still reported, because it tells a hole in the
    # index, which cannot be fixed downstream, from a page that is present
    # and badly described.
    coverage = (classified_pages / total_pages) if total_pages else 0.0

    confidence_weight = 0.0
    fill_rate = 0.0
    date_counted = False
    penalty = 0.0
    if total_items == 0:
        score = 0
    else:
        confidence_weight = sum(_WEIGHTS[n] * q for n, q in confidence.items()) / total_items
        fill_rate, date_counted = _fill_rate(total_items, missing_type, missing_date)
        penalty = 0.1 if (windows_pending or failed_files) else 0.0
        # Weights: coverage 40, confidence 35, fill 25. Coverage is the
        # largest share because it is the only one whose failure cannot be
        # fixed downstream: an empty type can be reclassified, a page
        # missing from the index is simply not found by whoever looks.
        score = int(
            round(
                max(0.0, min(1.0,
                    0.40 * coverage + 0.35 * confidence_weight + 0.25 * fill_rate - penalty)) * 100
            )
        )

    return {
        "total_items": total_items,
        "confidence": confidence,
        "missing_type": missing_type,
        "missing_date": missing_date,
        "missing_summary": missing_summary,
        "failed_files": failed_files,
        "windows_pending": windows_pending,
        "score": score,
        # The score broken into its parts. A single number the user cannot
        # take apart is a number they cannot act on: without the parts it
        # takes a database query to find out that one empty field accounts
        # for 30 of the 40 missing points.
        "coverage_pct": round(coverage * 100, 1),
        "pages_total": total_pages,
        "pages_covered": covered_pages,
        "pages_classified": classified_pages,
        "coverage_points": round(0.40 * coverage * 100, 1) if total_items else 0.0,
        "confidence_points": round(0.35 * confidence_weight * 100, 1) if total_items else 0.0,
        "fill_points": round(0.25 * fill_rate * 100, 1) if total_items else 0.0,
        "penalty_points": round(-penalty * 100, 1) if total_items else 0.0,
        "date_counted": date_counted if total_items else False,
    }


def quality_summary(conn, config: ProjectConfig, pending: dict | None = None) -> dict:
    from .artifacts import pending_items

    # The Result screen computes `pending_items` once and hands it
    # over; on a 2.3 GB project on Google Drive each call is ~5 s.
    if pending is None:
        pending = pending_items(conn)
    return {
        "engine": config.classification_engine,
        # The model that really runs (`model_to_use`): a profile or
        # `automatic` as the model it resolves to on this machine, the 4B one
        # when the profile's model is not downloaded. Reads the disk only.
        "model": model_to_use(config),
        **_measure(conn),
        "gaps": len(pending.get("gaps", {}) or {}),
    }


# --- Benchmark (time + quality side by side) --------------------------------
#
# `quality_summary` above answers "how good" for the *current* run. Comparing
# different models, both in time and in quality, also needs time. The `run`
# table (`db.py`) records the start/end of each step; the two functions
# below read that table.
#
# Important limitation, and why we're careful with `None` instead of making
# up a zero: `item` is always recalculated from scratch on every
# import (`import_items.py: _write_items` does `DELETE FROM item` before
# rewriting) — it only reflects the last imported classification, and
# `item.engine` only stores the engine (never the model name, see
# `classification.py: VALID_ENGINES`). That's why filtering by
# `engine` alone is not enough: two different (engine, model) groups can
# share the same `engine` (e.g. "local" with different models), and
# filtering by `engine` alone would attribute one's score to the other. The
# score and confidence distribution below only exist for the (engine,
# model) group of the last successful 'classification' run (`run.ok =
# 1`, largest `finished_at`) — it is the only one that can match what is
# currently in `item`; for every other group the score comes back `None`,
# never a number computed over data that no longer belongs to that
# engine/model.


def _last_classification_run(conn) -> tuple[str | None, str | None] | None:
    """`(engine, model)` of the last successful 'classification' run, or
    `None` if there is none. It is the only (engine, model) that can match
    the current content of `item` — see the note above `compare_runs`."""
    row = conn.execute(
        """
        SELECT engine, model
        FROM run
        WHERE step = 'classification' AND ok = 1 AND finished_at IS NOT NULL
        ORDER BY finished_at DESC, id DESC
        LIMIT 1
        """
    ).fetchone()
    if row is None:
        return None
    return row["engine"], row["model"]


def _engine_quality(conn, engine: str | None, summary: dict | None = None) -> tuple[int | None, dict | None]:
    """Score and confidence distribution of the current items, by the same
    computation as the Result screen's score (`_measure`), so a run's score
    and the same run's row in the benchmark can never disagree. `None` (not
    zero) when `item` holds nothing from this engine, which usually means
    the last import came from a different engine. `summary`: the Result's
    summary already computed, so the coverage is not read twice."""
    total = conn.execute("SELECT COUNT(*) FROM item WHERE engine = ?", (engine,)).fetchone()[0]
    if not total:
        return None, None
    measured = summary if summary is not None else _measure(conn)
    return measured["score"], dict(measured["confidence"])


def compare_runs(conn, summary: dict | None = None) -> list[dict]:
    """Groups classification runs by (engine, model) and returns, for each
    one: total time, items per minute, quality score and confidence
    distribution — the basis for answering "is model X worth the extra time
    over Y?".

    Only considers the 'classification' step: it is the only one whose
    engine/model varies from run to run, which is why it is the one that
    answers the benchmark question, unlike scan/conversion/extraction/
    windowing, which run the same way no matter which engine was chosen.

    Honesty (warnings the screen needs to repeat, not just this function):
    time is only comparable on the same collection and the same machine;
    the score measures self-confidence and field completion, not
    correctness; and when the parallelism mode changed between runs of the
    same group, the times are not comparable to each other — hence
    `mixed_parallelism` below.
    """
    run_rows = conn.execute(
        """
        SELECT engine, model, parallelism, started_at, finished_at, items
        FROM run
        WHERE step = 'classification' AND ok = 1 AND finished_at IS NOT NULL
        """
    ).fetchall()

    groups: dict[tuple, dict] = {}
    for row in run_rows:
        key = (row["engine"], row["model"])
        group = groups.setdefault(
            key,
            {"engine": row["engine"], "model": row["model"], "total_seconds": 0.0,
             "total_items": 0, "parallelism_modes": set()},
        )
        try:
            start = datetime.fromisoformat(row["started_at"])
            end = datetime.fromisoformat(row["finished_at"])
            group["total_seconds"] += max(0.0, (end - start).total_seconds())
        except (TypeError, ValueError):
            pass  # corrupted/incomplete record — does not block the comparison
        group["total_items"] += row["items"] or 0
        group["parallelism_modes"].add(row["parallelism"])

    last_run = _last_classification_run(conn)

    result = []
    for group in groups.values():
        total_seconds = group["total_seconds"]
        total_items = group["total_items"]
        items_per_minute = (
            round(total_items / (total_seconds / 60), 2) if total_seconds > 0 else None
        )

        modes = group["parallelism_modes"]
        mixed_parallelism = len(modes) > 1
        parallelism = None if mixed_parallelism else next(iter(modes), None)

        # Only the (engine, model) group of the last successful
        # classification run can match what is currently recorded in
        # `item` — `item.engine` never stores the model name, so filtering
        # by `engine` alone would attribute one model's score to another.
        if last_run is not None and (group["engine"], group["model"]) == last_run:
            score, confidence = _engine_quality(conn, group["engine"], summary)
        else:
            score, confidence = None, None

        result.append({
            "engine": group["engine"],
            "model": group["model"],
            "total_seconds": round(total_seconds, 1),
            "items_per_minute": items_per_minute,
            "score": score,
            "confidence": confidence,
            "parallelism": parallelism,
            "mixed_parallelism": mixed_parallelism,
        })

    result.sort(key=lambda row: (row["engine"] or "", row["model"] or ""))
    return result
