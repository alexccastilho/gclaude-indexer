"""Marks for reclassification only the windows that failed in a run.

Why this exists: the system does not have this operation. The only window
state transition in the code is `pending -> done`, and the incremental
update only reacts to changes in the *source files*: with the PDFs intact,
it invalidates nothing. So, without this, the options are to reindex the
whole collection or to live with the result.

What it does, in this order:

  1. reads from the `event` table which windows recorded a failure;
  2. makes a backup copy of `project.db` and of `raw_items.jsonl`;
  3. returns those windows to `status = 'pending'` (and commits the database);
  4. only then deletes from `raw_items.jsonl` the pieces that came from
     those windows.

The order is that of the product's own window requeue
(`engine_local.requeue_fallback_windows`): if the process dies between the
two steps, the windows stay `pending` with the old pieces still in the file,
and running again finishes the job. In the opposite order a crash leaves the
windows `done` with no piece at all, and nothing reclassifies them.

After that, running step 6 in the interface reclassifies only those, and
step 7 (import) rewrites the whole table of pieces from the pruned JSONL:
`import_items._write_items` does `DELETE FROM item` before inserting, so no
duplicate and no orphan piece is left.

Usage:

    python tools/requeue_failed_windows.py "<output folder of the project>"
    python tools/requeue_failed_windows.py "<folder>" --apply

Without `--apply` it writes nothing: it lists what it would do and stops.
The output folder is the one that contains `project.db` (by default, the
folder next to the source with `-AI` at the end).
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gclaude_indexer import raw_items  # noqa: E402

# The two failure signatures of step 6, as `events.record_event` writes
# them. Both keep the key of the window in `message_params` (JSON).
#
#   - `window_rejection` is the wrapper of several warnings; the one that
#     matters here is the one with `pages_missing_from_answer` inside
#     `reason`: "o modelo não respondeu sobre N de N página(s)". The other
#     reasons (an unrecognised reference, for example) cannot be
#     reclassified just by trying again.
#   - `invalid_item` is the piece refused in validation.
FAILED_WINDOWS_QUERY = """
    SELECT message_params, created_at, message_key
      FROM event
     WHERE step = 'classification'
       AND message_params IS NOT NULL
       AND (
             (message_key = 'log.local_engine.window_rejection'
              AND message_params LIKE '%pages_missing_from_answer%')
          OR message_key = 'log.local_engine.invalid_item'
           )
       AND created_at >= ?
     ORDER BY id
"""

LABELS = {
    "log.local_engine.window_rejection": "the model did not answer",
    "log.local_engine.invalid_item": "piece refused in validation",
}


def failed_windows(conn: sqlite3.Connection, since: str) -> dict[str, set[str]]:
    """`{window key: {reasons}}`, only for windows that still exist.

    A window named in an old event may have been discarded by a later
    update; reopening it would bring back a position that no longer
    exists.
    """
    existing = {
        line[0] for line in conn.execute("SELECT key FROM window").fetchall()
    }

    found: dict[str, set[str]] = {}
    for params_json, _created_at, message_key in conn.execute(FAILED_WINDOWS_QUERY, (since,)):
        try:
            params = json.loads(params_json)
        except (json.JSONDecodeError, TypeError):
            continue
        window = params.get("window")
        if not isinstance(window, str) or window not in existing:
            continue
        found.setdefault(window, set()).add(LABELS.get(message_key, message_key))

    return found


def prune_jsonl(path: Path, windows: set[str]) -> tuple[int, int]:
    """Removes the lines whose pieces came from `windows`.

    Returns `(lines removed, lines kept)`. A line that does not decode is
    kept: the import already reports that as an error, and silently deleting
    what cannot be read is not this script's decision. It is the same rule
    `invalidation._prune_raw_items` follows. The replacement is the
    product's own (`raw_items.prune`): read as a stream, the new file written
    alongside and renamed over the old one only when complete, the kept
    lines byte for byte.
    """
    if not path.exists():
        return (0, 0)

    total = sum(1 for _ in raw_items.iter_lines(path))
    removed = raw_items.prune(path, lambda line: line.get(raw_items.WINDOW) in windows)
    return (removed, total - removed)


def main(argv: list[str] | None = None) -> int:
    # No abbreviations: each option has two spellings, and a short form that
    # fits both, or another option added later, would be ambiguous.
    parser = argparse.ArgumentParser(allow_abbrev=False, description=__doc__)
    parser.add_argument("output_folder", help="the folder of the project that holds project.db")
    # The Portuguese spellings are the ones written down in older notes and
    # scripts: they stay as aliases.
    parser.add_argument(
        "--apply", "--aplicar", dest="apply", action="store_true",
        help="writes the changes; without it the script only lists what it would do",
    )
    parser.add_argument(
        "--since", "--desde", dest="since", default="0000",
        help="only considers failures recorded from this date on (YYYY-MM-DD)",
    )
    args = parser.parse_args(argv)

    output = Path(args.output_folder).expanduser().resolve()
    database = output / "project.db"
    jsonl = output / "raw_items.jsonl"

    if not database.exists():
        print(f"ERROR: {database} not found", file=sys.stderr)
        print("The output folder is the one that holds project.db (by default, it ends in '-AI').", file=sys.stderr)
        return 1

    conn = sqlite3.connect(database)
    try:
        windows = failed_windows(conn, args.since)

        if not windows:
            print("No failed window on record. Nothing to do.")
            return 0

        print(f"{len(windows)} failed window(s):\n")
        for key in sorted(windows):
            print(f"  {key}  ({', '.join(sorted(windows[key]))})")

        total = conn.execute("SELECT COUNT(*) FROM window").fetchone()[0]
        print(f"\n{len(windows)} of {total} windows ({len(windows) / total:.0%} of the collection).")

        if not args.apply:
            print("\nDry run. Nothing was changed: repeat with --apply to write the changes.")
            return 0

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.copy2(database, database.with_suffix(f".db.bak-{stamp}"))
        if jsonl.exists():
            shutil.copy2(jsonl, jsonl.with_suffix(f".jsonl.bak-{stamp}"))
        print(f"\nBackup copy written with the suffix .bak-{stamp}")

        # The database first, the file afterwards (see the module docstring).
        conn.executemany(
            "UPDATE window SET status = 'pending' WHERE key = ?",
            [(key,) for key in windows],
        )
        conn.commit()
        print(f"{len(windows)} window(s) returned to 'pending'.")

        removed, kept = prune_jsonl(jsonl, set(windows))
        print(f"raw_items.jsonl: {removed} piece(s) removed, {kept} kept")

        print(
            "\nDone. Now, in the GClaude Indexer interface:\n"
            "  1. open the project and go to the Run screen;\n"
            "  2. run the steps: only the windows above will be classified;\n"
            "  3. let the import and the report generation run afterwards,\n"
            "     or the index keeps showing the old result."
        )
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
