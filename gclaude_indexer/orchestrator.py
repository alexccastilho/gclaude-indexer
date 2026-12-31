# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Picks and runs the right classification engine according to
`config.classification_engine` (spec section 6, form field) — the link
between the form and the engines. `automatic` picks `local` if the hardware
allows a model, otherwise `rules`; it never picks a cloud engine, which only
runs when the project asks for it by name.

NOTE: `config.classification_engine` speaks the same English vocabulary
as `classification.VALID_ENGINES` — "rules", "local" — plus
the "automatic" sentinel, which is resolved right here and never itself
written to `item.engine`. `run.engine` (fed by
`config.classification_engine`) and `item.engine` (fed by the engines' own
output) must use the same literals, or `quality.compare_runs` could never
match one against the other.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from .config import ProjectConfig
from .cloud_models import cloud_model
from .engine_cloud import classify_pending as classify_pending_cloud
from .engine_names import CLOUD_ENGINES, ENGINE_AUTOMATIC, ENGINE_LOCAL, ENGINE_RULES
from .hardware import diagnose, choose_model
from .engine_local import classify_pending as classify_pending_local
from .local_models import model_to_use
from .engine_rules import classify_pending as classify_pending_rules


@dataclass(frozen=True)
class EngineDecision:
    """The engine a classification step runs, and the model when it
    reads with one. Decided once per step run (`decide_engine`, called by
    `pipeline.begin_step`), which records it in `run.engine`/`run.model`
    and hands the same decision to `run_classification`, so the row cannot
    name an engine or a model other than the one that ran (Ollama could come
    up or go down between two separate resolutions)."""

    engine: str
    model: str | None = None


def decide_engine(
    conn: sqlite3.Connection, config: ProjectConfig, language: str | None = None
) -> EngineDecision:
    """The one place where the project's choice becomes the engine that runs.

    `automatic` asks the hardware (`diagnose` + `choose_model`, which log
    the diagnostics) whether the local model fits. The per-window fallback
    of the local engine to the rules one while Ollama is down is a different
    decision, taken inside `engine_local.classify_pending`."""
    if config.classification_engine != ENGINE_AUTOMATIC:
        engine = config.classification_engine
        if engine in CLOUD_ENGINES:
            return EngineDecision(engine, cloud_model(engine, config.cloud_model))
        return EngineDecision(engine, model_to_use(config) if engine == ENGINE_LOCAL else None)
    model = model_to_use(config)
    diagnostics = diagnose(conn, language=language)
    choice = choose_model(conn, diagnostics, model, language=language)
    if choice.use_rules_engine:
        return EngineDecision(ENGINE_RULES)
    return EngineDecision(ENGINE_LOCAL, model)


def resolve_effective_engine(
    conn: sqlite3.Connection, config: ProjectConfig, language: str | None = None
) -> str:
    return decide_engine(conn, config, language=language).engine


def run_classification(
    conn: sqlite3.Connection, config: ProjectConfig, *, should_stop=None, language: str | None = None,
    decision: EngineDecision | None = None,
) -> tuple[str, object]:
    """Runs step 6 (`rules`, `local` or a cloud engine). Returns `(engine_used, result)`.

    `decision`: the engine already decided for this run
    (`pipeline.begin_step` decides it before the step, to record it);
    without one it is decided here."""
    if decision is None:
        decision = decide_engine(conn, config, language=language)

    if decision.engine == ENGINE_LOCAL:
        # The engine is built by `classify_pending` itself, from the
        # project. Built here, it would lose `config` (no Subject, Collection
        # type, Role or Extra rules would reach the prompt of a run started
        # from the interface) and `processing_mode` ("cpu" would still load
        # the whole model on the card). The prompt itself does not carry the
        # project block (`engine_local` drops it); `config` still drives
        # everything else.
        result = classify_pending_local(
            conn, config, should_stop=should_stop, language=language, model=decision.model
        )
        return ENGINE_LOCAL, result

    if decision.engine in CLOUD_ENGINES:
        result = classify_pending_cloud(
            conn, config, decision.engine, should_stop=should_stop, language=language, model=decision.model
        )
        return decision.engine, result

    result = classify_pending_rules(conn, config, should_stop=should_stop, language=language)
    return ENGINE_RULES, result
