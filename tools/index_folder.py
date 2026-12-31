# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Indexes a folder without the interface, from start to finish.

The same five steps the interface runs, through the same chain
(`pipeline.run_step`, in the order of `pipeline.STEP_ORDER`, with one row
per step in the `run` table), then the import of the pieces and the
artifacts (`index.md`, one `index-<group>.md` per group). It exists for two
things the interface does not do: running on a machine with nobody in front
of it (CI indexes the demo collection on every push) and leaving next to
`project.db` a `run_info.json` with engine, model, version and duration,
which `measure_accuracy.py` puts in the header of the report.

    python tools/index_folder.py demo/acervo <output folder> --engine rules
    python tools/index_folder.py demo/acervo <output folder> --engine local --model qwen3.5:9b

It does not touch `projects.json`: the project does not show up in the
interface. Everything else is what the steps already do (conversion writes
to `machine_local_folder()/work`, as always).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import platform
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# The categories the demo collection uses. The default of `ProjectConfig`
# is ["pdf", "docx", "imagens"]: it would leave the spreadsheet and the e-mail
# out, and the answer key coverage would drop with nothing being wrong.
EXTENSIONS = ["pdf", "docx", "xlsx", "imagens", "email"]


def _version() -> str:
    """`SYSTEM_VERSION` read from the file: importing `web.app` brings in the
    whole of FastAPI just for one string."""
    try:
        text = (ROOT / "gclaude_indexer" / "web" / "app.py").read_text(encoding="utf-8")
        match = re.search(r'^SYSTEM_VERSION\s*=\s*"([^"]+)"', text, re.M)
        return match.group(1) if match else "?"
    except OSError:
        return "?"


def run(
    source: Path, output: Path, engine: str = "rules", model: str = "automatic", language: str = "pt",
    window: int | None = None, overlap: int | None = None, card: str | None = None, cloud_consent: bool = False,
) -> dict:
    from gclaude_indexer.config import config_from_input
    from gclaude_indexer.engine_names import CLOUD_ENGINES, MODEL_ENGINES
    from gclaude_indexer.db import connect, init_schema
    from gclaude_indexer.import_items import import_and_consolidate
    from gclaude_indexer.artifacts import generate_all_artifacts
    from gclaude_indexer.orchestrator import decide_engine
    from gclaude_indexer.pipeline import STEP_ORDER, run_step

    source, output = Path(source).resolve(), Path(output).resolve()
    if not source.is_dir():
        raise SystemExit(f"Source folder not found: {source}")

    # Same rule as the screen: output outside the source, in a folder that is
    # empty or already a project. Before creating any folder.
    from gclaude_indexer.i18n import DEFAULT_LANGUAGE, translate
    from gclaude_indexer.paths import check_new_project_folders

    problems = check_new_project_folders(str(source), str(output))
    if problems:
        raise SystemExit("; ".join(
            translate(DEFAULT_LANGUAGE, problem.key, **problem.params) for problem in problems
        ))
    output.mkdir(parents=True, exist_ok=True)

    project_input = {
        "name": source.name,
        "source_folder": str(source),
        "output_folder": str(output),
        "extensions": EXTENSIONS,
        "classification_engine": engine,
        "local_model": model if engine == "local" else "automatic",
        "cloud_consent": cloud_consent,
    }
    if engine in CLOUD_ENGINES:
        project_input["cloud_model"] = model
    if card is not None:
        project_input["colab_card"] = card
    # Without these two, the default of `ProjectConfig` applies (16 pages,
    # overlap 2): this script does not resolve `auto_settings`
    # (`resolve_settings=False` below), which only the interface resolves; the
    # configuration here stays in memory, with no row in `project`. With them,
    # the window × overlap matrix of the measurement in `docs/QUALITY.md`.
    if window is not None:
        project_input["pages_per_window"] = window
    if overlap is not None:
        project_input["overlap"] = overlap
    config = config_from_input(project_input)

    started = time.monotonic()
    started_at = dt.datetime.now().isoformat(timespec="seconds")
    conn = connect(output / "project.db")
    try:
        init_schema(conn)
        # One engine for the whole run, decided once; the interface decides
        # per step.
        decision = decide_engine(conn, config, language=language)
        run_state: dict = {}  # `run_state` of the five steps
        engine_used = engine
        for step in STEP_ORDER:
            t0 = time.monotonic()
            result = run_step(
                conn, config, step, language=language, decision=decision, run_state=run_state,
                resolve_settings=False,
            )
            if step == "classification":
                engine_used = result.value[0]
            print(f"  {step:<15} {time.monotonic() - t0:6.1f} s")
        t0 = time.monotonic()
        import_and_consolidate(conn, config, language=language)
        generate_all_artifacts(conn, config, language)
        print(f"  {'import+index':<15} {time.monotonic() - t0:6.1f} s")
        windows = conn.execute("SELECT COUNT(*) FROM window").fetchone()[0]
        items = conn.execute("SELECT COUNT(*) FROM item").fetchone()[0]
    finally:
        conn.close()

    info = {
        "engine": engine_used,
        # The model actually used, not the name of the profile ("automatic").
        "model": decision.model if engine in MODEL_ENGINES else "",
        "version": _version(),
        "machine": platform.node(),
        "started_at": started_at,
        "duration_s": round(time.monotonic() - started, 1),
        "pages_per_window": config.pages_per_window,
        "overlap": config.overlap,
        "windows": windows,
        "items": items,
        "source": str(source),
    }
    (output / "run_info.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    return info


def main(argv: list[str] | None = None) -> int:
    # No abbreviations: each option has two spellings, and a short form that
    # fits both, or another option added later, would be ambiguous.
    parser = argparse.ArgumentParser(allow_abbrev=False, description="Indexes a folder without the interface, from start to finish.")
    parser.add_argument("source", type=Path, help="folder with the documents (e.g. demo/acervo)")
    parser.add_argument("output", type=Path, help="output folder of the project (project.db, index.md, run_info.json)")
    # The Portuguese spellings are the ones written down in older notes and
    # scripts: they stay as aliases.
    parser.add_argument("--engine", "--motor", dest="engine", choices=["rules", "local", "colab", "kaggle", "gemini", "openrouter_free", "nvidia"],
                        default="rules", help="rules: rules only, runs on any machine; local: a model through Ollama; "
                        "the others: cloud, with the key entered on the Cloud screen")
    parser.add_argument("--model", "--modelo", dest="model", default="automatic",
                        help="model of the engine (default: automatic)")
    parser.add_argument("--card", dest="card", default=None, help="Colab card: A100, L4 or G4")
    parser.add_argument("--allow-cloud", dest="allow_cloud", action="store_true",
                        help="authorizes sending the text of the documents to the cloud engine")
    parser.add_argument("--window", "--janela", dest="window", type=int, default=None,
                        help="pages per window (project default: 16)")
    parser.add_argument("--overlap", "--sobreposicao", dest="overlap", type=int, default=None,
                        help="pages repeated between windows (default: 2)")
    parser.add_argument("--language", "--idioma", dest="language", default="pt",
                        help="language of the texts of the index and of the log (pt, en, es)")
    args = parser.parse_args(argv)

    print(f"Indexing {args.source} with the '{args.engine}' engine...")
    info = run(args.source, args.output, engine=args.engine, model=args.model, language=args.language,
               window=args.window, overlap=args.overlap, card=args.card, cloud_consent=args.allow_cloud)
    print(f"Done in {info['duration_s']} s: {info['windows']} window(s), {info['items']} piece(s). "
          f"Output in {args.output.resolve()}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
