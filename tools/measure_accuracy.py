# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Measures the accuracy of an index against an answer key.

Reads the `project.db` of an output folder already indexed and the CSV of
the answer key (`demo/gabarito.csv` shows the format), and writes a report
in Markdown with page coverage, pieces found (precision, recall, F1) and,
among the ones found, the accuracy of type, date and author. The
computation is in `gclaude_indexer/answer_key.py`.

    python tools/measure_accuracy.py <output folder> demo/gabarito.csv --output-md accuracy.md
    python tools/measure_accuracy.py <output folder> demo/gabarito.csv --require-coverage 1.0

`--require-coverage` makes the script exit with code 1 when the coverage is
below the value: it is what CI demands of the demo collection (every page
in some piece). No threshold of type accuracy is demanded: that number is
published, not required.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def run(output: Path, key_csv: Path, report_md: Path | None = None, machine: str | None = None):
    from gclaude_indexer.answer_key import compare_with_answer_key, load_answer_key, render_report
    from gclaude_indexer.db import connect

    output = Path(output)
    database = output / "project.db"
    if not database.is_file():
        raise SystemExit(f"{database} not found; the output folder is the one that holds project.db.")

    key = load_answer_key(Path(key_csv))
    conn = connect(database)
    try:
        report = compare_with_answer_key(conn, key)
    finally:
        conn.close()

    info: dict = {}
    run_info = output / "run_info.json"
    if run_info.is_file():
        try:
            info = json.loads(run_info.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            info = {}
    context = {
        "engine": info.get("engine", ""),
        "model": info.get("model", ""),
        "version": info.get("version", ""),
        "machine": machine or info.get("machine", ""),
        "date": str(info.get("started_at", ""))[:10],
        "duration_s": info.get("duration_s"),
    }
    text = render_report(report, context)
    if report_md is not None:
        Path(report_md).parent.mkdir(parents=True, exist_ok=True)
        Path(report_md).write_text(text, encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    # No abbreviations: each option has two spellings, and a short form that
    # fits both, or another option added later, would be ambiguous.
    parser = argparse.ArgumentParser(allow_abbrev=False, description="Measures the accuracy of an index against an answer key.")
    parser.add_argument("output", type=Path, help="output folder of the project (with project.db)")
    parser.add_argument("answer_key", type=Path, help="CSV of the answer key (format of demo/gabarito.csv)")
    # The Portuguese spellings are the ones written down in older notes and
    # scripts: they stay as aliases.
    parser.add_argument("--output-md", "--saida-md", dest="output_md", type=Path, default=None,
                        help="where to write the report in Markdown")
    parser.add_argument("--machine", "--maquina", dest="machine", default=None,
                        help="text of the Machine column of the report (e.g. the graphics card)")
    parser.add_argument("--require-coverage", "--exigir-cobertura", dest="require_coverage", type=float,
                        default=None, metavar="FRACTION",
                        help="exits with code 1 if the page coverage is below it (e.g. 1.0)")
    args = parser.parse_args(argv)

    report = run(args.output, args.answer_key, args.output_md, machine=args.machine)
    print(
        f"Coverage {report.pages_covered}/{report.pages_total} ({_pct(report.coverage)}); "
        f"pieces: {report.matched} found out of {report.key_pieces} in the answer key and "
        f"{report.index_pieces} in the index "
        f"(precision {_pct(report.precision)}, recall {_pct(report.recall)}, F1 {_pct(report.f1)}); "
        f"type {_pct(report.type_score.rate)}, date {_pct(report.date_score.rate)}, "
        f"author {_pct(report.author_score.rate)}."
    )
    total = sum(level.pieces for level in report.by_confidence.values())
    for name, level in report.by_confidence.items():
        if level.pieces:
            print(
                f"  confidence {name}: {level.pieces} pieces ({_pct(level.pieces / total)}), "
                f"right boundaries {_pct(level.boundary_rate)}, type {_pct(level.type_score.rate)} "
                f"({level.type_score.hits}/{level.type_score.total})"
            )
    if report.missing_files:
        print(f"Files of the answer key missing from the index: {', '.join(report.missing_files)}")
    if report.unknown_files:
        print(f"Files of the index outside the answer key: {', '.join(report.unknown_files)}")
    if args.output_md is not None:
        print(f"Report in {args.output_md}")
    if args.require_coverage is not None and (report.coverage or 0.0) < args.require_coverage:
        print(f"Coverage below {_pct(args.require_coverage)}: failure.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
