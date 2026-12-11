# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""`local` engine (spec section 5, step 6) — open model served by Ollama at
`http://127.0.0.1:11434`. No account, no API key, no external network: the
host is fixed to loopback and never comes from external configuration. A
connection failure falls back to the `rules` engine, with a warning — it
never brings the run down.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from .classification import (
    STOP_CLASSIFYING, WindowItems, WindowPage, WindowRunCounts, ClassifiedItem, classify_windows,
    page_order, starts_new_document, normalize_type,
    FALLBACK_SUMMARY_CHARS, SUMMARY_CHAR_LIMIT, coverage_items, item_for_pages,
)
from .config import ProjectConfig
from .engine_names import ENGINE_LOCAL
from .file_types import PAGED_CATEGORIES, category_of_extension
from .events import record_event
from .i18n import DEFAULT_LANGUAGE, nested, translate
from .item_normalize import BLANK_PAGE_TYPE
from .engine_rules import RulesEngine, load_rules
from .gpu_budget import server_environment
from .html_text import STRUCK_MARK
from . import fulltext, hardware, local_models, ollama_backend, ollama_models
from .ollama_backend import OLLAMA_SERVE_LOG_NAME
from .subprocess_utils import start_in_background
from . import language_detect, planalto
from .file_status import WINDOW_PENDING
from . import raw_items
from .paths import machine_local_folder
from .tools import find as find_tool

# 120 is too short. A full window in the per-page mode answers ~1,800
# tokens; on a 6 GB laptop card running hot (84 °C) that takes
# 40 s on average and past 120 s on the heavy ones, which would then time
# out, restart Ollama and start the same window over. This is a hang
# detector, not a pace target.
GENERATION_TIMEOUT_S = 300
PING_TIMEOUT_S = 5
# When Ollama does not respond, try to restart the
# server on our own before giving up and falling back to the 'rules' engine.
OLLAMA_RESTART_ATTEMPTS = 3
WAIT_BETWEEN_ATTEMPTS_S = 4.0


class OllamaConnectionError(Exception):
    """Ollama did not respond on 127.0.0.1:11434 — reason to fall back to
    the `rules` engine, never to bring the run down."""


class ModelAnswerError(Exception):
    """Ollama is up and answered, but with an error about *this* prompt,
e.g. "prediction aborted, token repeat limit reached" when the
    model loops on garbled text. Not an outage: restarting Ollama or sending
    the same window again gets the same answer. The window is split instead
    (`_classify_in_parts`)."""


class ModelNotFoundError(Exception):
    """Ollama is up but does not have the model the run asks for (HTTP 404,
    `model '<name>' not found`: removed, never downloaded, or a name typed
    wrong). No window can be classified, so it is not an error about one
    prompt: the run ends with it, and every window stays pending."""


# Words every "prompt too long" error from Ollama carries. Strings found in
# the 0.40.13 binary: "the input length exceeds the context length", "input
# exceeds maximum context length and cannot be truncated further", "exceeds
# the model's maximum context length", and the one measured here
# with `truncate: false` at `num_ctx` 4096 — HTTP 400, `request
# (10289 tokens) exceeds the available context size (4096 tokens), try
# increasing it`. Any other error about the prompt stays a
# `ModelAnswerError`.
_PROMPT_TOO_LONG_MARKERS = ("exceed", "context")
_PROMPT_TOKENS_IN_ERROR = re.compile(r"\((\d+) tokens\)")


class PromptTooLongError(ModelAnswerError):
    """Ollama refused the prompt because it does not fit `num_ctx` (the
    request carries `truncate: false`, so a window that does not fit is
    refused instead of cut to half in silence). `tokens` is the prompt's
    real size when the error text says it (0.40.13 does), else 0. Handled
    inside `_classify_pages`: the context grows, then the window splits —
    never `_classify_in_parts` straight away."""

    def __init__(self, message: str):
        super().__init__(message)
        found = _PROMPT_TOKENS_IN_ERROR.search(message or "")
        self.tokens = int(found.group(1)) if found else 0


def _try_restart_ollama(
    conn: sqlite3.Connection, local_engine: "LocalEngine", language: str | None = None
) -> bool:
    """Before giving up on the 'local' engine because
    Ollama is not responding, check why and try to restart the server on our
    own, up to `OLLAMA_RESTART_ATTEMPTS` times. Returns `True` if Ollama
    started responding again."""
    ollama_path = find_tool("ollama")
    if not ollama_path:
        record_event(conn, "classification", "warning", "log.local_engine.ollama_binary_missing", language=language)
        return False

    record_event(
        conn, "classification", "warning", "log.local_engine.restarting",
        {"url": local_engine.url_base, "path": ollama_path, "attempts": OLLAMA_RESTART_ATTEMPTS},
        language=language,
    )

    for attempt in range(1, OLLAMA_RESTART_ATTEMPTS + 1):
        try:
            # With the VRAM settings applied: Ollama reads them once, at
            # server startup, so a server we bring up ourselves is the one
            # chance to set them from here (`install.ps1` writes the same
            # values as user environment variables, for the server Windows
            # starts on its own).
            start_in_background(
                [ollama_path, "serve"], env=server_environment(),
                log_path=machine_local_folder() / OLLAMA_SERVE_LOG_NAME,
            )
        except OSError as exc:
            record_event(
                conn, "classification", "warning", "log.local_engine.restart_attempt_failed_to_start",
                {"attempt": attempt, "total": OLLAMA_RESTART_ATTEMPTS, "error": str(exc)},
                language=language,
            )
            continue

        time.sleep(WAIT_BETWEEN_ATTEMPTS_S)

        if local_engine.is_available():
            record_event(
                conn, "classification", "info", "log.local_engine.restart_succeeded",
                {"attempt": attempt, "total": OLLAMA_RESTART_ATTEMPTS}, language=language,
            )
            return True

        record_event(
            conn, "classification", "warning", "log.local_engine.restart_attempt_timed_out",
            {"attempt": attempt, "total": OLLAMA_RESTART_ATTEMPTS}, language=language,
        )

    record_event(
        conn, "classification", "warning", "log.local_engine.restart_gave_up",
        {"attempts": OLLAMA_RESTART_ATTEMPTS}, language=language,
    )
    return False


def _num_gpu_for(processing_mode: str) -> int:
    """Value of Ollama's `options.num_gpu` according to the processing mode
    chosen by the user in the project (the "Processamento" field, explicit
    request): -1 uses as much GPU as possible and overflows the rest to RAM
    (default and "gpu" mode); 0 forces CPU/RAM, even with a GPU available.

    `-1` is the *starting point*, not the final value: on the GPU path
    `LocalEngine` replaces it with a measured layer count when it can read
    the card and the model (see `gpu_budget.py`), because `-1` leaves the
    decision to Ollama's deliberately conservative scheduler and measurably
    leaves VRAM unused.
    """
    return 0 if processing_mode == "cpu" else -1


# Characters per token, for sizing the context window. Deliberately low
# (real ratios for Portuguese prose run nearer 4): overestimating the token
# count costs a slightly larger context, while underestimating it silently
# truncates the window and the model classifies a document whose end it
# never saw.
_CHARS_PER_TOKEN = 3.0

# Floor of the calibration. A ratio below this describes no text at all (it
# is a corrupted answer or absurd telemetry), and accepting it inflates the
# context of every following window, since the context only grows.
_CHARS_PER_TOKEN_FLOOR = 1.2

# How many intact windows the calibration remembers. The value used is the
# minimum of them: conservative within the stretch, but a page of numeric
# codes at the start of the run does not inflate the context of every
# following window. Underestimating after that costs, at worst, one
# attempt: Ollama refuses the large prompt (`truncate: false`) and says
# the exact size.
_CALIBRATION_MEMORY = 8

# Tolerance for recognizing the truncation signature. Ollama 0.34 cuts the
# prompt at exactly half of `num_ctx`, measured at 1026/2048, 1538/3072 and
# 2050/4096: always two tokens above the exact half. 64 is a wide margin
# for a signature that comes with an error of 2.
_TRUNCATION_TOLERANCE = 64

# With `truncate: false` a current Ollama refuses an oversize
# prompt, so a server that still cuts is an old one — and on it the
# signature alone is treated as a failed attempt. To keep an honest prompt
# that merely lands near `num_ctx / 2` from paying a whole attempt, the
# signature only counts when the calibrated estimate of the prompt is at
# least this many times what the model read: a real cut leaves the read
# part at half the prompt or less, so the ratio is ≥ 1.4 even with the
# estimate 30% optimistic, while an honest prompt sits between 0.8 and 1.3.
_TRUNCATION_RATIO = 1.35

# Room for the model's own answer on top of the prompt.
#
# 1024 was sized for the ranges mode, whose reply is a handful of items. The
# per-page mode answers with one object per page — nine fields each — and on
# an 8-page window that runs past this budget. When it does, the JSON is cut
# off mid-object and every page after the cut disappears from the answer.
#
# Measured on the 31-page report, and the correlation is the whole story:
#
#   granite4.2:8b   0 windows short of pages -> 100% of items typed
#   qwen3:8b        2 windows short          ->  50% typed
#   qwen3.5:4b      4 windows short          ->  16% typed
#
# It reads like the smaller models being worse at the task. They were being
# cut off. `_response_tokens_for` sizes the budget by what is actually being
# asked for.
_RESPONSE_TOKENS = 1024

# Per page, in the per-page mode: nine short fields plus JSON punctuation,
# with room for a two-sentence `detail`. Measured at 90-130 tokens on real
# answers; 220 leaves the margin that matters, since running out truncates
# and losing a page is the one outcome this system must not have.
_RESPONSE_TOKENS_PER_PAGE = 220


def _response_tokens_for(page_count: int = 0) -> int:
    """Tokens to reserve for the answer: one budget per page described,
    never below `_RESPONSE_TOKENS`."""
    return max(_RESPONSE_TOKENS, page_count * _RESPONSE_TOKENS_PER_PAGE)


# The most the model may write for one request (`num_predict`), as a
# multiple of the reserve above. With no cap, a model caught in a repetition
# loop (one case number and court repeated over and over, seen on a large
# collection) only stopped at the 300 s timeout, and at temperature 0 every
# retry looped the same way. Real answers for 8 pages measured 998 and
# 1,470 tokens.
#
# 1.8x (3,168 tokens for 8 pages) and not 3x (5,280): still more than
# twice the largest answer measured, while a loop is cut in a little over
# half the generation time it would burn at 3x before the window is split.
_ANSWER_CAP_FACTOR = 1.8


def _answer_cap(page_count: int) -> int:
    return int(_response_tokens_for(page_count) * _ANSWER_CAP_FACTOR)

# Context sizes are rounded up to a multiple of this — a stable value
# across windows of slightly different lengths means Ollama keeps one
# loaded model instead of reloading it whenever the prompt grows by a
# sentence.
_CONTEXT_GRANULARITY = 1024

# Ollama's own default when `num_ctx` is not sent. A prompt longer than
# this is silently truncated, which is why the context is now computed and
# sent explicitly instead of left out.
_OLLAMA_DEFAULT_CONTEXT = 4096


def _looks_truncated(generation: "Generation", estimated_prompt_tokens: int = 0) -> bool:
    """Whether Ollama cut this prompt. With `estimated_prompt_tokens` (the
    calibrated estimate of the prompt sent), the signature only counts when
    the estimate is ≥ `_TRUNCATION_RATIO` times what was read (see the
    constant).

    Observed behaviour, not documented: when the prompt does not fit,
    Ollama truncates it to half of the requested context. It is internal
    behaviour and may change between versions, so it NEVER decides on its
    own whether the window failed (that criterion is the number of rows
    returned, in `_classify_pages`). It serves to choose the next `num_ctx`
    and to discard a calibration that would teach the wrong ratio.
    """
    if not generation.context or not generation.prompt_tokens:
        return False
    if abs(generation.prompt_tokens - generation.context / 2) > _TRUNCATION_TOLERANCE:
        return False
    if estimated_prompt_tokens > 0:
        return estimated_prompt_tokens >= _TRUNCATION_RATIO * generation.prompt_tokens
    return True


def context_tokens_for(
    prompt: str,
    model_limit: int = 0,
    page_count: int = 0,
    chars_per_token: float = _CHARS_PER_TOKEN,
) -> int:
    """Context size to request for `prompt`.

    Never below Ollama's own default, so this can only ever widen the
    window, never narrow it; never above what the model itself supports,
    when that is known.

    `page_count` is the number of pages the answer has to describe, in the
    per-page mode — the reply grows with it, and a budget that does not
    grow along truncates the answer (see `_RESPONSE_TOKENS_PER_PAGE`).
    """
    estimated = int(len(prompt) / chars_per_token) + _response_tokens_for(page_count)
    rounded = -(-estimated // _CONTEXT_GRANULARITY) * _CONTEXT_GRANULARITY
    wanted = max(_OLLAMA_DEFAULT_CONTEXT, rounded)
    if model_limit and model_limit > 0:
        wanted = min(wanted, model_limit)
    return wanted


@dataclass
class Generation:
    """What one call to Ollama returned, with its telemetry.

    `prompt_tokens` is `prompt_eval_count`: how many tokens of the prompt
    the model really read, counted by its own tokenizer. When it is smaller
    than the prompt sent, the prompt was cut. That is the only way to know,
    since Ollama truncates in silence and version 0.34 exposes no
    tokenization endpoint.
    """

    text: str
    prompt_tokens: int = 0
    response_tokens: int = 0
    context: int = 0
    # Ollama's `done_reason`: "length" with `response_tokens` at the cap
    # means the answer was cut by `num_predict`.
    done_reason: str = ""
    num_predict: int = 0


@dataclass
class LocalEngine:
    model: str
    # A factory, not a plain default: a dataclass default is bound when the
    # class is defined, and the test suite replaces `OLLAMA_BASE_URL` with a
    # closed port so that no test ever reaches the Ollama of the machine it
    # runs on. In production the two are the same value.
    url_base: str = field(default_factory=lambda: ollama_models.OLLAMA_BASE_URL)
    timeout: int = GENERATION_TIMEOUT_S
    num_gpu: int = -1
    # Explicit context size. `None` means "let Ollama use its default",
    # which is 4096 tokens and silently truncates a longer window —
    # `plan_gpu_use()` computes a real value from the prompt on the first
    # call.
    num_ctx: int | None = None
    # The project, so the prompt can say what this collection *is*. Kept
    # optional: `LocalEngine` is constructed directly in several tests, and
    # a missing config simply means the prompt has no context block — the
    # exact behaviour this class had before `build_context` existed.
    config: "ProjectConfig | None" = None
    # The per-page answer is constrained by a JSON Schema (`format`
    # with a schema, not just "json"): exactly one object per page, `n` an
    # integer within the window, booleans that are booleans. The model can
    # no longer copy the page into `n`, close the JSON early or skip pages,
    # the failures that used to cost a second request or a split window.
    structured_output: bool = True
    # Warnings from the last call to `classify()` — pages the model's answer
    # left out. `classify_pending`
    # reads this right after calling `classify()` to record an event; it is
    # not part of the common `ClassificationEngine` interface (only
    # `LocalEngine` exposes it). Each entry is (i18n key, params),
    # rendered by `_log_rejection_warnings`, not pre-rendered
    # text, so the final log event follows the interface's language.
    last_window_warnings: list[tuple[str, dict]] = field(default_factory=list)
    # What happened to the last window's context — raised to fit
    # it whole, or split by size before/after asking — as (i18n key,
    # params), at `info` level. Same contract as `last_window_warnings`;
    # `classify_pending` turns them into events and counts them.
    last_window_notes: list[tuple[str, dict]] = field(default_factory=list)
    # Filled by `plan_gpu_use()` on the first window and reused after that:
    # the measurement costs two HTTP calls plus a performance counter read,
    # and neither the card's capacity nor the model changes during a run.
    gpu_plan: dict | None = field(default=None, repr=False)
    _planned: bool = field(default=False, repr=False)
    # The characters/token ratio of this collection, learned during the
    # run. `_CHARS_PER_TOKEN` is only the seed for the first window, when
    # there is no measurement yet. The MINIMUM observed is kept, and not
    # the average, for the same asymmetry that justifies the constant:
    # overestimating costs a little VRAM, underestimating costs an attempt.
    # It is the minimum of the last `_CALIBRATION_MEMORY` windows, and not
    # of the whole run.
    _chars_per_token: float = field(default=_CHARS_PER_TOKEN, repr=False)
    _recent_ratios: deque = field(
        default_factory=lambda: deque(maxlen=_CALIBRATION_MEMORY), repr=False
    )
    # Largest `num_ctx` the card (or the RAM, with no card) holds with the
    # whole model. Measured once per run (`gpu_budget.
    # measure_context_ceiling`); `ceiling_details` is what went into the
    # calculation, for the log.
    context_ceiling: int = field(default=0, repr=False)
    ceiling_details: dict = field(default_factory=dict, repr=False)
    # Where the whole text of a page comes from (the search index keeps
    # what the window cut). Filled in by `classify_pending`; without it the
    # second reading of untyped pages does not happen.
    page_text: "Callable[[WindowPage], str] | None" = field(default=None, repr=False)
    # Counters of the second attempt (see `_second_attempts`): normal
    # requests, extra requests and what each kind of second attempt handled.
    # The cap on extra requests is `EXTRA_REQUEST_SHARE` of the normal ones.
    base_requests: int = field(default=0, repr=False)
    extra_requests: int = field(default=0, repr=False)
    second_missing: int = field(default=0, repr=False)
    second_untyped: int = field(default=0, repr=False)
    second_capped: int = field(default=0, repr=False)
    # Pages that already had their extra attempt (at most one per page,
    # even if it appears in two overlapping windows).
    _retried: set = field(default_factory=set, repr=False)
    _window_pages: list = field(default_factory=list, repr=False)
    # The last request was refused for its size: rereading the page with
    # its neighbours would only enlarge the prompt that already did not fit.
    _last_refused: bool = field(default=False, repr=False)

    def _measure_ceiling(self) -> int:
        """The largest context that still fits on the card with the whole
        model.

        A window that needs more than this is split, and not pushed into
        RAM: a large collection has hundreds of windows, and a window six
        times slower multiplied by a few hundred costs hours.

        It is computed from the free VRAM and the KV cost per token, and
        not from a fixed list that stops at 16384. In a run on a large
        collection (RX 6000 (12 GB)) a fixed ceiling left gigabytes of the
        card idle while part of the requests was cut by Ollama; this
        calculation gives 131072 on that card, and the windows of 20 to 26
        thousand tokens fit whole. In "cpu" mode the ceiling comes from the
        RAM (`use_gpu=False`).
        """
        if self.context_ceiling:
            return self.context_ceiling
        from . import gpu_budget

        try:
            ceiling, details = gpu_budget.measure_context_ceiling(
                self.model, self.url_base, use_gpu=self.num_gpu != 0
            )
        except Exception:
            ceiling, details = _OLLAMA_DEFAULT_CONTEXT, {"source": "none", "reason": "erro"}
        self.context_ceiling = int(ceiling) or _OLLAMA_DEFAULT_CONTEXT
        self.ceiling_details = dict(details or {})
        return self.context_ceiling

    def _calibrate(self, prompt: str, generation: "Generation") -> None:
        """Learns the characters/token ratio from what the model just read.

        Only valid for an intact call: on a truncated prompt,
        `prompt_eval_count` counts the part that was left, and the ratio
        computed over the whole prompt would come out optimistic, exactly
        the error this is meant to correct.
        """
        # Without the estimate, on purpose: on an old server that cuts, the
        # estimate of tabular content comes out optimistic and would not
        # recognize the cut, and the ratio learned from the part read would
        # be the wrong one.
        if not generation.prompt_tokens or _looks_truncated(generation):
            return
        observed = len(prompt) / generation.prompt_tokens
        self._recent_ratios.append(max(_CHARS_PER_TOKEN_FLOOR, observed))
        self._chars_per_token = min(_CHARS_PER_TOKEN, min(self._recent_ratios))

    def plan_gpu_use(self, prompt: str, page_count: int = 0, minimum: int = 0) -> dict | None:
        """Replaces `num_gpu = -1` with a measured layer count.

        Runs on the first window and again whenever a later window needs
        more context than the one measured so far. Returns the details of
        the decision (for the log) or `None` when nothing could be measured
        and the previous behaviour stands.

        Running exactly once would size the whole run by the first window.
        A denser window further in then overflows the context the first one
        asked for, Ollama truncates the answer, the JSON comes back unclosed
        and the parser gets zero rows: the window reaches the index with no
        classification at all, in a noticeable share of the windows of a
        large run.

        The context only ever grows. A `num_ctx` that oscillates makes
        Ollama reload the model between windows, which is what the single
        measurement was avoiding in the first place.

        In "cpu" mode (`num_gpu == 0`) the layer count is never measured —
        that is the user asking for the CPU on purpose — but `num_ctx` is
        still sized here: a request that goes out without `num_ctx` gets
        Ollama's 4096 default, which cuts every full window in silence. The
        ceiling on that path comes from the RAM
        (`measure_context_ceiling(use_gpu=False)`).
        """
        context = context_tokens_for(
            prompt, page_count=page_count, chars_per_token=self._chars_per_token
        )
        context = max(context, minimum)
        ceiling = self._measure_ceiling()
        if ceiling:
            context = min(context, ceiling)
        if self.num_gpu == 0:
            if context > (self.num_ctx or 0):
                self.num_ctx = context
            return self.gpu_plan
        if self._planned and context <= (self.num_ctx or 0):
            return self.gpu_plan
        self._planned = True

        try:
            from .gpu_budget import plan

            layers, details = plan(self.model, self.url_base, context)
        except Exception:
            # A measurement that fails must cost nothing: the run carries
            # on with `-1`, exactly as it did before this existed.
            return None

        self.num_ctx = context
        if layers is not None:
            self.num_gpu = layers
        details["context_ceiling"] = ceiling
        self.gpu_plan = details
        return details

    def classify_per_page(self, pages: list[WindowPage]) -> list[ClassifiedItem]:
        """One row per page, grouped into items by the code.

        Coverage is guaranteed by construction: `_group_pages_into_items`
        walks the pages of the window, not the rows the model returned, so
        a page it forgot enters the index anyway, with whatever is known
        about it.
        """
        self.last_window_warnings = []
        self.last_window_notes = []
        self._window_pages = list(pages)
        return self._classify_pages(pages)

    def _classify_pages(self, pages: list[WindowPage]) -> list[ClassifiedItem]:
        """The whole window first; the context rises until it fits; only
        then is it split.

        Seen in a run on a large collection: part of the requests were
        windows of 20–26 thousand tokens in a `num_ctx` of 16384. Ollama
        cut them in half in silence, the model answered about half a
        window, the guard `rows < pages` split it, and each one had paid
        ~70 s for an attempt that could not work. So: (1) if the calibrated
        estimate already exceeds the ceiling, the window is split before
        any request; (2) the request carries `truncate: false`, and
        Ollama's refusal (or, on an old server, the signature of the cut)
        is a failed attempt, never an accepted answer; (3) the failure
        raises `num_ctx` to what is needed and repeats the whole window;
        (4) only when not even the ceiling is enough is it split. The final
        trigger is still `rows < pages`.
        """
        prompt = _build_page_prompt(pages, self.config)
        total = len(pages)
        ceiling = self._measure_ceiling()
        needed = context_tokens_for(prompt, page_count=total, chars_per_token=self._chars_per_token)
        if ceiling and needed > ceiling and total > 1:
            self.last_window_notes.append((
                "log.local_engine.window_split_for_size",
                {"pages": total, "needed": needed, "ceiling": ceiling},
            ))
            middle = total // 2
            return self._classify_pages(pages[:middle]) + self._classify_pages(pages[middle:])

        self.plan_gpu_use(prompt, page_count=total)
        rows, target = self._attempt(prompt, total)

        # `target` above the ceiling is an exact count (the server said how
        # many tokens the prompt has): no context this machine allows holds
        # the window, and raising `num_ctx` to the ceiling would only reload
        # the model to receive the same refusal — and leave a "context
        # raised" note with nothing read. A guess
        # (`_context_needed`) never exceeds the ceiling, so it still raises.
        if len(rows) < total and target > (self.num_ctx or 0) and not (ceiling and target > ceiling):
            self.plan_gpu_use(prompt, page_count=total, minimum=target)
            self.last_window_notes.append((
                "log.local_engine.window_context_raised", {"context": self.num_ctx},
            ))
            new_rows, _target = self._attempt(prompt, total)
            if len(new_rows) > len(rows):
                rows = new_rows

        # Still missing and there is something to split: two smaller
        # windows fit where one did not. The ITEMS are concatenated, and not
        # the rows: each half numbers its pages from 1 to N.
        if len(rows) < total and total > 1:
            if ceiling and target >= ceiling:
                self.last_window_notes.append((
                    "log.local_engine.window_split_for_size",
                    {"pages": total, "needed": target, "ceiling": ceiling},
                ))
            middle = total // 2
            return self._classify_pages(pages[:middle]) + self._classify_pages(pages[middle:])

        rows = self._second_attempts(pages, rows)
        missing = max(0, len(pages) - len(_rows_by_index(rows, len(pages))))
        if missing:
            # No reason to refuse anything: the grouping covers the page
            # anyway. It is recorded because it tells a model that answered
            # about everything from one that answered about half.
            self.last_window_warnings.append((
                "log.local_engine.pages_missing_from_answer",
                {"missing": missing, "total": len(pages)},
            ))
        return _group_pages_into_items(pages, rows)

    def _extra_allowed(self) -> bool:
        """Whether one more extra request fits under the cap of
        `EXTRA_REQUEST_SHARE` of the normal requests already made in this
        execution. Counted in requests, not in pages: that is what costs
        time."""
        return (self.extra_requests + 1) <= EXTRA_REQUEST_SHARE * self.base_requests

    def _second_attempts(self, pages: list[WindowPage], rows: list[dict]) -> list[dict]:
        """The second attempt, in the same pass (and not a whole second
        pass reviewing the low-confidence items).

        Two situations, each with at most one extra request per stretch and
        one extra attempt per page:

        1. a page with no answer after everything (`_classify_pages` has
           already raised the context and split the stretch): a new request
           with only those pages and one neighbouring page on each side,
           with a note that the previous one brought no answer;
        2. a page that opens an item answered without a type: a new request
           with its whole text (the search index keeps what the character
           limit cut), if that text is longer than the window's.

        The cap is `EXTRA_REQUEST_SHARE` of additional requests per
        execution; what did not fit is counted (`second_capped`) and goes
        in as it was."""
        by_index = _rows_by_index(rows, len(pages))
        if len(by_index) < len(pages):
            by_index = self._retry_missing(pages, by_index)
        if self.page_text is not None:
            by_index = self._retry_untyped(pages, by_index)
        return [dict(row, n=index + 1) for index, row in sorted(by_index.items())]

    def _retry_key(self, page: WindowPage) -> tuple:
        return (page.file_id, page.reference, page.file_name)

    def _retry_missing(self, pages: list[WindowPage], by_index: dict[int, dict]) -> dict[int, dict]:
        window = self._window_pages or pages
        position = {id(page): place for place, page in enumerate(window)}
        missing = [
            index for index in range(len(pages))
            if index not in by_index and self._retry_key(pages[index]) not in self._retried
        ]
        if not missing or self._last_refused or any(id(pages[i]) not in position for i in missing):
            return by_index
        if not self._extra_allowed():
            self.second_capped += len(missing)
            return by_index

        places: set[int] = set()
        for index in missing:
            center = position[id(pages[index])]
            places.update(place for place in (center - 1, center, center + 1) if 0 <= place < len(window))
        chosen = [window[place] for place in sorted(places)]
        for index in missing:
            self._retried.add(self._retry_key(pages[index]))
        prompt = _build_page_prompt(
            chosen, self.config, note=_RETRY_MISSING_NOTE.format(count=len(chosen))
        )
        new_rows = self._extra_attempt(prompt, chosen)
        if new_rows is None:
            return by_index
        self.second_missing += len(missing)
        by_new = _rows_by_index(new_rows, len(chosen))
        place_in_new = {id(page): number for number, page in enumerate(chosen)}
        for index in missing:
            new_row = by_new.get(place_in_new[id(pages[index])])
            if new_row:
                by_index[index] = new_row
        return by_index

    def _retry_untyped(self, pages: list[WindowPage], by_index: dict[int, dict]) -> dict[int, dict]:
        rows = [dict(row, n=index + 1) for index, row in sorted(by_index.items())]
        order_to_index = {page_order(page): index for index, page in enumerate(pages)}
        candidates: list[tuple[int, str]] = []
        for item in _group_pages_into_items(pages, rows):
            index = order_to_index.get(item.start_order)
            if index is None or index not in by_index or normalize_type(item.type):
                continue
            page = pages[index]
            if self._retry_key(page) in self._retried:
                continue
            try:
                whole = (self.page_text(page) or "").strip()
            except Exception:
                whole = ""
            # With no more text than the window already had, the same
            # request would give the same answer: it does not spend the cap.
            if len(whole) <= len(page.text.strip()) * 1.1:
                continue
            candidates.append((index, whole[:_FULL_PAGE_CHARS]))
        if not candidates:
            return by_index
        if not self._extra_allowed():
            self.second_capped += len(candidates)
            return by_index

        chosen: list[tuple[int, str]] = []
        size = 0
        for index, text in candidates:
            if chosen and size + len(text) > _RETRY_PROMPT_CHARS:
                break
            chosen.append((index, text))
            size += len(text)
        full_pages = [replace(pages[index], text=text) for index, text in chosen]
        for index, _text in chosen:
            self._retried.add(self._retry_key(pages[index]))
        prompt = _build_page_prompt(
            full_pages, self.config, note=_RETRY_UNTYPED_NOTE.format(count=len(full_pages))
        )
        new_rows = self._extra_attempt(prompt, full_pages)
        if new_rows is None:
            return by_index
        self.second_untyped += len(chosen)
        by_new = _rows_by_index(new_rows, len(full_pages))
        for position, (index, _text) in enumerate(chosen):
            new_row = by_new.get(position)
            if new_row and normalize_type(new_row.get("type")):
                # Only what the whole reading brought anew replaces; the
                # continuation signal is still the one from the first
                # reading.
                by_index[index] = dict(new_row, continues=by_index[index].get("continues", False))
        return by_index

    def _extra_attempt(self, prompt: str, pages: list[WindowPage]) -> list[dict] | None:
        """One extra request. `None` when it does not fit in the context
        this machine allows or the server fails: the second attempt never
        brings the stretch down, it goes on with what it had."""
        ceiling = self._measure_ceiling()
        needed = context_tokens_for(prompt, page_count=len(pages), chars_per_token=self._chars_per_token)
        if ceiling and needed > ceiling:
            self.second_capped += len(pages)
            return None
        self.plan_gpu_use(prompt, page_count=len(pages))
        try:
            rows, _target = self._attempt(prompt, len(pages), extra=True)
        except ModelAnswerError:
            return None
        return rows

    def _attempt(self, prompt: str, page_count: int, extra: bool = False) -> tuple[list[dict], int]:
        """One attempt at the window: `(rows, context it would ask for)`.

        The second value is 0 when the answer covered every page. A refusal
        for size (`PromptTooLongError`) or the signature of the cut on an
        old server count as zero rows: the answer to a cut prompt is never
        accepted, even with the right number of rows. The calibration only
        learns from an intact call.
        """
        ceiling = self._measure_ceiling()
        if extra:
            self.extra_requests += 1
        else:
            self.base_requests += 1
        try:
            schema = _page_schema(page_count) if self.structured_output else None
            self._answer_cap = _answer_cap(page_count)
            generation = self._generate(prompt, schema)
        except PromptTooLongError as exc:
            self._last_refused = True
            if exc.tokens:
                # Exact: returned uncapped, so that a count above the ceiling
                # is recognisable as "does not fit at all" by the caller.
                target = exc.tokens + _response_tokens_for(page_count)
                return [], -(-target // _CONTEXT_GRANULARITY) * _CONTEXT_GRANULARITY
            target = (self.num_ctx or _OLLAMA_DEFAULT_CONTEXT) * 2
            target = -(-target // _CONTEXT_GRANULARITY) * _CONTEXT_GRANULARITY
            return [], min(target, ceiling) if ceiling else target

        self._last_refused = False
        if (
            generation.done_reason == "length" and generation.num_predict
            and generation.response_tokens >= generation.num_predict
        ):
            # Cut by the answer cap, not by the context: a repetition loop.
            # The same request would loop again (temperature 0); the caller
            # splits the window, which changes the prompt.
            raise ModelAnswerError(
                f"answer cut at {generation.num_predict} tokens (repetition loop)"
            )
        estimate = int(len(prompt) / self._chars_per_token)
        if _looks_truncated(generation, estimate):
            return [], self._context_needed(generation, page_count)
        self._calibrate(prompt, generation)
        rows = _pages_json(generation.text)
        if len(rows) < page_count:
            return rows, self._context_needed(generation, page_count)
        return rows, 0

    def _context_needed(self, generation: "Generation", page_count: int) -> int:
        """The context this window was asking for, read from the attempt
        that failed.

        When the prompt was cut there is no way to know how much it needed:
        `prompt_eval_count` counts only the part read. Doubling the context
        is the step that covers the largest window of this collection in a
        single attempt: 4096 becomes 8192, and the 5091-token window fits.
        """
        # Without the estimate, on purpose: rows were missing, and doubling
        # a context that might have been enough costs a reload; not
        # doubling one that was cut leaves the window with no answer.
        if _looks_truncated(generation):
            target = generation.context * 2
        else:
            target = generation.prompt_tokens + _response_tokens_for(page_count)
        target = -(-target // _CONTEXT_GRANULARITY) * _CONTEXT_GRANULARITY
        ceiling = self._measure_ceiling()
        return min(target, ceiling) if ceiling else target

    def is_available(self) -> bool:
        request = urllib.request.Request(f"{self.url_base}/api/version", method="GET")
        try:
            with urllib.request.urlopen(request, timeout=PING_TIMEOUT_S) as response:
                response.read()
            return True
        except (urllib.error.URLError, OSError, TimeoutError):
            return False

    def classify(self, pages: list[WindowPage]) -> list[ClassifiedItem]:
        return self.classify_per_page(pages)

    def _generate(self, prompt: str, schema: dict | None = None) -> Generation:
        options: dict = {
            "temperature": 0,
            # How many of the model's layers run on the GPU. `-1` asks
            # Ollama to decide, which is what this used to send always;
            # `plan_gpu_use()` normally replaces it with a measured count
            # that fills the card instead of leaving VRAM idle behind
            # Ollama's own margin. `0` forces CPU/RAM when the project asks
            # for "cpu" processing, and is never overridden.
            "num_gpu": self.num_gpu,
        }
        if self.num_ctx:
            # Sent explicitly because Ollama's default (4096) is smaller
            # than a full window of this project's default settings (16
            # pages x 2000 characters), and a prompt over the limit is
            # truncated silently — the model would classify a window whose
            # end it never received.
            options["num_ctx"] = self.num_ctx
        answer_cap = getattr(self, "_answer_cap", 0)
        if answer_cap:
            options["num_predict"] = answer_cap

        body = json.dumps(
            {
                "model": self.model,
                "prompt": prompt,
                "stream": False,
                "format": schema or "json",
                # Turns off the "thinking" channel for models that have it
                # (e.g. qwen3, qwen3.5): without this, those models dump the
                # whole answer into `thinking` and return an empty
                # `response`, and an engine that only reads `response`
                # silently turns every window into 0 items (confirmed by
                # running the real prompt against qwen3.5:9b).
                # Top-level Ollama field, not under `options`; models without
                # this capability (e.g. gemma4:e4b) ignore it with no effect.
                "think": False,
                # A prompt that does not fit `num_ctx` comes back as
                # an HTTP 400 (`PromptTooLongError`) instead of being cut to
                # half in silence — measured on 0.40.13. An older server
                # that ignores the field cuts as before, and the cut is then
                # caught by its signature (`_looks_truncated`).
                "truncate": False,
                "options": options,
            }
        ).encode("utf-8")
        request = urllib.request.Request(
            f"{self.url_base}/api/generate", data=body, method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            # An HTTP error with Ollama's own JSON body is the model refusing
            # this prompt, not the server being down.
            try:
                message = json.loads(exc.read().decode("utf-8", "replace")).get("error")
            except Exception:
                message = None
            if message and exc.code < 503:
                lowered = str(message).lower()
                if exc.code == 404 and "not found" in lowered:
                    raise ModelNotFoundError(str(message)) from exc
                if all(marker in lowered for marker in _PROMPT_TOO_LONG_MARKERS):
                    raise PromptTooLongError(str(message)) from exc
                raise ModelAnswerError(str(message)) from exc
            raise OllamaConnectionError(f"{self.url_base}: {exc}") from exc
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise OllamaConnectionError(f"{self.url_base}: {exc}") from exc
        # Second safety net for the same "thinking" problem above: if for
        # some reason (model ignores `think`, old Ollama version) the text
        # still comes back in `thinking` with an empty `response`, use it
        # instead of treating the answer as empty.
        return Generation(
            text=data.get("response") or data.get("thinking") or "",
            prompt_tokens=int(data.get("prompt_eval_count") or 0),
            response_tokens=int(data.get("eval_count") or 0),
            context=int(options.get("num_ctx") or 0),
            done_reason=str(data.get("done_reason") or ""),
            num_predict=int(options.get("num_predict") or 0),
        )


# Caps on what goes into the prompt from the project's free-text fields.
# These are the user's own words, but they share the context window with
# the pages being classified: a very long instruction would push out the
# document it is supposed to help read.
_CONTEXT_FIELD_LIMIT = 700


def _clip(text: str, limit: int = _CONTEXT_FIELD_LIMIT) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def build_context(config: ProjectConfig | None) -> str:
    """The "what am I looking at" block of the prompt, from the project form.

    This is the fix for the largest defect found in the quality review: the
    Subject, Collection type, Role instructions and Extra rules fields were
    collected on the New project form, stored, and then used **only** to
    write `instrucoes-do-projeto.md` — an artifact produced *after*
    classification. No engine ever showed them to the model.

    What that cost is measurable. A collection of teaching material
    classified by a prompt whose only worked examples were
    "OFÍCIO, MEMORANDO, PARECER" came back with almost no item typed at
    all, because those examples describe an administrative case file and
    the documents were lecture notes. The model was not failing — it was
    answering the question it had been asked.

    The user's free text is presented as **context for recognising the
    documents**, never as the task: `extra_rules` in that same collection
    said "all current legislation must be observed, as well as case law" —
    an instruction for the later research use of the index, not something
    the classifier should try to carry out. The framing below keeps the job
    unchanged and uses the text only for what it genuinely tells us: what
    this collection is about.

    Returns `""` when there is nothing to say, which leaves the prompt
    exactly as it was before this existed.
    """
    if config is None:
        return ""

    # Only what the user wrote. The two lines the program could write on
    # its own, the collection profile taken from the files ("arquivos: pdf
    # (15); termos frequentes nos títulos: …") and the collection type
    # ("processo/dossiê: peças numeradas por folha…"), are not sent.
    # Measured with ornith-1.5:9b against both answer keys: no context
    # 73.7% / 100% F1 (second collection / demo), collection type only 68.8% /
    # 93.0%, profile only 50.0% / 84.0%, both 60.6% / 94.1%. The model took
    # a case file's documents for one long process and merged them. The
    # per-page prompt, the one in use, sends none of this block (see
    # `_build_page_prompt`).
    lines: list[str] = []
    subject = _clip(getattr(config, "subject", "") or "")
    if subject:
        lines.append(f"- Assunto do acervo: {subject}")

    role = _clip(getattr(config, "role_instructions", "") or "")
    if role:
        lines.append(f"- Papel definido para este acervo: {role}")

    rules = _clip(getattr(config, "extra_rules", "") or "")
    if rules:
        lines.append(f"- Observações do responsável pelo acervo: {rules}")

    if not lines:
        return ""

    return (
        "\nContexto deste acervo (serve para você reconhecer e nomear os "
        "documentos; NÃO é a sua tarefa, que continua sendo identificar as "
        "peças do texto abaixo):\n" + "\n".join(lines) + "\n"
    )


# Only goes into the prompt when some page has the mark: a collection of
# PDFs does not pay the tokens of a rule that never applies to it.
_STRUCK_TEXT_NOTE = (
    "\nTexto entre ~~ e ~~ estava tachado no original: é dispositivo "
    "revogado, suprimido ou substituído. Ele continua fazendo parte da "
    "peça, mas não o use como data, tipo ou resumo do que está em vigor.\n"
)


# Language per document. The prompt stays in Portuguese (see
# `_PAGE_PROMPT`), but the type and the summary of each item come out in the
# language of the document itself: a contract in German is indexed in
# German, as whoever searches in it would search. The language is detected
# here, page by page, for each window: a `.pst` mixes messages in different
# languages, and the window carries whichever it has. With more than one
# language, the one of the largest part holds. Old projects are not
# rewritten: only what is classified from now on follows this rule.
_PAGE_FIELDS = '"subject", "type" e "detail"'


def _language_note(pages: list[WindowPage], fields: str) -> str:
    languages, main = language_detect.majority_language([page.text for page in pages])
    # Portuguese is the language of the prompt itself: a window in
    # Portuguese keeps the usual prompt (without ~70 more tokens in every
    # collection that already existed).
    if main is None or main == "pt":
        return ""
    name = language_detect.language_name(main)
    others = [language_detect.language_name(code) for code in languages[1:3]]
    line = f"\nIdioma do texto desta janela: {name}"
    if others:
        line += f" na maior parte; também aparece {', '.join(others)}"
    return (
        line + ".\n"
        f"Escreva {fields} em {name}, o idioma do documento, mesmo que estas "
        "instruções estejam em português; quando a janela misturar idiomas, "
        f"use o da maior parte ({name}). Nomes, números e citações ficam como "
        "estão no texto. O tipo vai em MAIÚSCULAS só se a escrita do idioma "
        "tiver maiúsculas.\n"
    )


def _prompt_context(
    pages: list[WindowPage], config: ProjectConfig | None, fields: str,
    note: str = "",
) -> str:
    context = build_context(config) + note
    if any(STRUCK_MARK in page.text for page in pages):
        context += _STRUCK_TEXT_NOTE
    context += _language_note(pages, fields)
    return context


# --- "one row per page" mode ------------------------------------------------
#
# Why the prompt is per page.
#
# A prompt that asks for RANGES ("return the items, each one from ref_start
# to ref_end") makes the model do bookkeeping: enumerate intervals that,
# added up, cover exactly the pages of the window, with no hole and no
# overlap. Measured in two benchmarks over a 31-page report:
#
#   windows of 16 pages, 5 models: coverage from 0% to 9.7%
#   windows of 8 pages, with the prompt already requiring full coverage
#     explicitly: qwen3.5:4b and gemma4:e4b covered 22.6% each
#
# Five models of three families, the same hole, and the identical number
# across different models is what closes the diagnosis: it is not a lack of
# capacity in one model, it is the task that is badly posed. A small model
# reads a page well; what it does not do reliably is close the arithmetic
# of a partition.
#
# Here the question changes: for EACH page listed, say what is in it. One
# row per page, no range to compute. Coverage is guaranteed by
# construction (if the model answers about the page, it is in the index)
# and grouping into items becomes the work of the code, which knows how to
# add. The model only says whether the page continues the subject of the
# previous one.
# The second attempt per page (see `LocalEngine._second_attempts`).
# At most 15% of extra requests over the normal ones of the execution.
EXTRA_REQUEST_SHARE = 0.15
# Whole text of a page: enough to read a type that was after the cut of
# `chars_per_page`, without overflowing the context of the extra request.
_FULL_PAGE_CHARS = 6000
_RETRY_PROMPT_CHARS = 24000
_RETRY_MISSING_NOTE = (
    "\nO pedido anterior não trouxe resposta para algumas destas {count} páginas; esta é uma segunda "
    "leitura. As páginas vizinhas estão aqui só como contexto, mas todas precisam da sua linha.\n"
)
_RETRY_UNTYPED_NOTE = (
    "\nEstas {count} páginas vêm COM O TEXTO INTEIRO (antes elas foram lidas cortadas). Releia cada uma "
    "e preencha o \"type\" se o texto permitir reconhecer o documento.\n"
)

# NOTE (do not translate): this prompt is sent verbatim to the local model,
# and the project owner's collections are in Portuguese. Translating it would
# change classification behavior — it's a behavior knob, not code — so it
# stays in Portuguese on purpose.
_PAGE_PROMPT = """\
Você é um indexador de um acervo documental.
{context}
Abaixo estão {count} páginas de um trecho do acervo, NUMERADAS de 1 a \
{count}.

Para CADA uma das {count} páginas, devolva um objeto. Exatamente {count} \
objetos, na mesma ordem. Responda SOMENTE com um objeto JSON neste formato:

{{"pages": [
  {{"n": <o NÚMERO da página, de 1 a {count} — apenas o número, nada mais>,
   "subject": "<o assunto desta página: o exame, o documento, a seção ou o tema tratado nela>",
   "type": "<tipo em MAIÚSCULAS adequado a este acervo, ou null>",
   "date": "<AAAA-MM-DD, se a página trouxer uma data, senão null>",
   "author": "<autor/responsável, se a página disser, senão null>",
   "detail": "<uma ou duas frases dizendo o que exatamente está nesta página: nomes, números, exames, artigos, temas>",
   "continues": <true se esta página continua o MESMO assunto da anterior, false se começa um assunto novo>}}
]}}

Regras:
- "n" é só o número inteiro da página (1, 2, 3...). NUNCA copie o texto da \
página para dentro de "n", nem de nenhum campo que não seja "detail".
- Uma linha para cada página, sempre. Página em branco, ilegível ou sem \
conteúdo relevante também recebe a sua linha, com "subject" dizendo isso.
- "detail" é o que será lido para decidir abrir esta página: seja \
específico, cite o que está escrito ali, e use no máximo duas frases. \
Evite "continuação do texto" ou "informações diversas".
- "continues": a página 1 é sempre false. Use true quando a página é \
continuação direta do mesmo documento, exame ou seção da anterior.
- Nunca copie a página inteira. O JSON tem de ser curto.

Páginas:
{text}
"""

# The pages are told apart from the instructions by position (every rule
# comes first, the pages last) and by the header line this module writes
# above each one. The text comes from third-party documents and their file
# names, so `_as_page_data` keeps it from carrying a header of its own.
#
# Fencing the pages between two marks, with or without a sentence saying
# that pages are data and not orders, was measured on the demo collection
# (five wordings) and is not used: with the default model the
# pieces found fell from F1 88.9% to 80.5%, and type and author fell with
# both models. That rule is given to Claude in `project_instructions.md`.
_MANY_DASHES = re.compile(r"-{3,}")
_FORGED_PAGE_HEADER = re.compile(r"(?mi)^(\s*)---(?=\s*p[áa]gina\b)")


def _as_page_data(text: str) -> str:
    """`text` with no line that reads as one of the page headers of the
    prompt: such a line loses the three dashes in a row. The words stay as
    they are, for the model to index."""
    return _FORGED_PAGE_HEADER.sub(r"\1- - -", text)


def _as_header_data(text: str) -> str:
    """A file name for the header line of a page: one line, no header of
    its own."""
    return _MANY_DASHES.sub("-", _as_page_data(" ".join(text.split())))


def _build_page_prompt(
    pages: list[WindowPage], config: ProjectConfig | None = None, note: str = ""
) -> str:
    """The pages numbered from 1 to N.

    The number is what the model returns to identify the page, instead of
    the citable reference. Asking for the reference back ("copied exactly
    as it appears") was measured and failed completely: `qwen3.5:4b` copied
    the WHOLE text of the page into the `ref` field, the JSON overflowed
    before closing and the parser received zero rows: 0% of types and one
    item per page. A small integer cannot be mistaken for the content, and
    the code already knows which reference corresponds to each position.
    """
    blocks = [
        f"--- Página {number} ({page.reference}, {_as_header_data(page.file_name)}) ---\n"
        f"{_as_page_data(page.text)}"
        for number, page in enumerate(pages, start=1)
    ]
    # No project block here (`config` is not handed to the context). It was
    # measured with ornith-1.5:9b against both answer keys, and every line
    # of it made the model cut the documents worse. With the Subject filled
    # in: F1 73.7% -> 50.0% on a second collection (15 -> 11 of 16
    # document starts, 1 -> 3 merged documents) and 100% -> 96.5% on the
    # demo, even though the type got better on that one (73% -> 91%).
    # Finding the document comes first. The Subject still goes into the
    # instructions written for Claude, which is what its hint on the form
    # promises.
    del config
    return _PAGE_PROMPT.format(
        context=_prompt_context(pages, None, _PAGE_FIELDS, note), count=len(pages),
        text="\n\n".join(blocks),
    )


def _page_schema(count: int) -> dict:
    """The JSON Schema of `_PAGE_PROMPT`'s answer for a window of `count`
    pages, handed to Ollama as `format` (structured outputs): decoding is
    constrained to it, so the answer always parses, has exactly `count`
    rows and `n` is a page number. The prompt still explains every field;
    the schema only makes the shape impossible to get wrong."""
    text_or_null = {"type": ["string", "null"]}
    row = {
        "type": "object",
        "properties": {
            "n": {"type": "integer", "minimum": 1, "maximum": count},
            "subject": {"type": "string"},
            "type": text_or_null,
            "date": text_or_null,
            "author": text_or_null,
            "detail": {"type": "string"},
            "continues": {"type": "boolean"},
            # No `has_table`/`has_image`: extraction already sets
            # them per page (`find_tables`, the image count) and the
            # grouping ORs them in; asking the model too cost ~45
            # characters of answer per page.
        },
        "required": ["n", "subject", "type", "date", "author", "detail", "continues"],
    }
    return {
        "type": "object",
        "properties": {"pages": {"type": "array", "items": row, "minItems": count, "maxItems": count}},
        "required": ["pages"],
    }


def _pages_json(response_text: str) -> list[dict]:
    """The rows the model returned, or `[]`."""
    try:
        data = json.loads(response_text)
    except json.JSONDecodeError:
        return []
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    if isinstance(data, dict):
        rows = data.get("pages") or data.get("items")
        if isinstance(rows, list):
            return [row for row in rows if isinstance(row, dict)]
    return []


# Words too short to tell one subject from another.
_SUBJECT_NOISE = frozenset({"de", "do", "da", "e", "com", "para", "em", "a", "o", "-", "–", "—"})


def _gap_between(previous: WindowPage, page: WindowPage) -> bool:
    """Whether a page was left out between the two (only when the position
    of both is known)."""
    return bool(previous.order and page.order and page.order != previous.order + 1)


def _subject_key(subject: object) -> str:
    """Comparable form of a subject: lower case, without punctuation or
    empty words. Two pages of the same section written with different
    punctuation have to match."""
    if not isinstance(subject, str):
        return ""
    cleaned = "".join(c if c.isalnum() or c.isspace() else " " for c in subject.lower())
    words = [p for p in cleaned.split() if p not in _SUBJECT_NOISE]
    return " ".join(words)


def _same_topic_start(a: str, b: str, words: int = 2) -> bool:
    """Whether two subjects start with the same meaningful words.

    It is what separates "Instalações elétricas bloco A" from "Instalações
    elétricas bloco B" (same document, different wording) from "Fundação"
    and "Cobertura" (different documents).
    """
    if not a or not b:
        return False
    if language_detect.is_unspaced(a) and language_detect.is_unspaced(b):
        # With no space between the words (Chinese, Japanese…), "the first
        # two words" would be the whole subject: the first characters count.
        prefix = 2 * words
        return a.replace(" ", "")[:prefix] == b.replace(" ", "")[:prefix]
    return a.split()[:words] == b.split()[:words]


def _rows_by_index(rows: list[dict], total: int) -> dict[int, dict]:
    """Position of the page (from 0) → row of the model. Matched by the
    number `n`; a row without a usable `n` goes in by its position in the
    answer."""
    by_index: dict[int, dict] = {}
    unnumbered: list[dict] = []
    for row in rows:
        number = row.get("n")
        if isinstance(number, str) and number.strip().isdigit():
            number = int(number.strip())
        if isinstance(number, int) and not isinstance(number, bool) and 1 <= number <= total:
            by_index.setdefault(number - 1, row)
        else:
            unnumbered.append(row)

    for position, row in enumerate(unnumbered):
        by_index.setdefault(position, row)
    return by_index


# Types that name a part of a document, not a document (see
# `_group_pages_into_items`), already as `_subject_key` leaves them.
_SECTION_TYPE_WORDS = frozenset({
    "seção", "secao", "subseção", "subsecao", "capítulo", "capitulo", "item", "tópico", "topico", "parte",
})


def _answer_text(row: dict, key: str) -> str | None:
    """A field of the model's answer for one page, as stripped text, or
    `None` when it is missing or empty."""
    return str(row[key]).strip() if row.get(key) else None


def _group_pages_into_items(pages: list[WindowPage], rows: list[dict]) -> list[ClassifiedItem]:
    """Joins the rows per page into items, grouping consecutive pages of
    the same subject.

    The code does the arithmetic the model gets wrong: it matches each row
    with its page, walks the pages IN WINDOW ORDER (not in the order the
    model answered) and closes an item whenever the subject changes. A page
    the model said nothing about is not lost: it goes in as a continuation
    of the current item, or opens an item of its own with whatever is known
    about it.
    """
    # Matches each row with its page by the number (1..N). A row without a
    # usable "n" goes in by its position in the answer, which is the order
    # asked for, and a row that matches no page at all is simply ignored:
    # it never makes its page disappear.
    by_index = _rows_by_index(rows, len(pages))

    items: list[ClassifiedItem] = []
    current: list[tuple[WindowPage, dict]] = []

    def close():
        if not current:
            return
        data = current[0][1]
        details = [str(d.get("detail") or d.get("subject") or "").strip() for _p, d in current]
        details = [d for d in details if d]
        # With no detail at all from the model, the text of the page itself
        # still takes the search to the right place.
        if not details:
            raw = " ".join(" ".join(p.text.split()) for p, _d in current).strip()
            details = [raw[:_FALLBACK_SUMMARY_CHARS]] if raw else []
        summary = " ".join(dict.fromkeys(details))[:SUMMARY_CHAR_LIMIT] or None

        subject = str(data.get("subject") or "").strip()
        if subject and summary and not summary.lower().startswith(subject.lower()[:20]):
            summary = f"{subject}: {summary}"[:SUMMARY_CHAR_LIMIT]

        # Three cases, not two. A page the model said NOTHING about enters
        # the index through the grouping (that guarantee is what prevents
        # the loss), but it must not reach the report with the same
        # confidence as a row the model answered by half. Without this,
        # hundreds of blind items would come out as `medium`, the summary
        # of step 6 would close with `baixa=0` and the quality score would
        # be too high.
        answered = any(row for _page, row in current)
        if data.get("type") and data.get("detail"):
            confidence = "high"
        elif answered:
            confidence = "medium"
        else:
            confidence = "low"
        item_pages = [p for p, _d in current]
        items.append(item_for_pages(
            item_pages, engine=ENGINE_LOCAL, confidence=confidence,
            type_=_answer_text(data, "type"), date=_answer_text(data, "date"),
            author=_answer_text(data, "author"), summary=summary,
            has_table=any(bool(d.get("has_table")) or p.has_table for p, d in current),
            has_image=any(bool(d.get("has_image")) or bool(p.image_count) for p, d in current),
        ))
        current.clear()

    previous_subject = None
    previous_type = ""
    for index, page in enumerate(pages):
        data = by_index.get(index, {})
        subject = _subject_key(data.get("subject"))
        type_ = _subject_key(data.get("type"))

        # The grouping is decided by the SUBJECT, not by the `continues`
        # the model returns. Measured: `qwen3.5:4b` identified flawlessly
        # the eight sections of a window (foundation, structure, roofing,
        # installations, window frames, painting and others) and marked
        # `continues: true` on all of them, because it understood "continues
        # the same report" and not "the same subject". The question was
        # ambiguous and the answer predictable: comparing two labels is work
        # for code.
        #
        # `continues` still serves the case where the subject changes
        # wording without changing document ("Instalações elétricas, bloco
        # A" / "Instalações elétricas, bloco B"): there it breaks the tie,
        # as long as the start of the subject matches.
        if not current or starts_new_document(current[-1][0], page) or _gap_between(current[-1][0], page):
            # A whole-document file (HTML, DOCX, TXT…) is always one item:
            # two laws in a row have the same "subject" for the model and
            # would be joined. A page left out of the request (the blank
            # page, which does not go to the model) also separates: the
            # item cannot cover a page it does not have. The subject of
            # the previous item does not count for the new one.
            continues = False
            previous_subject = None
        elif subject and previous_subject:
            # `continues` also joins when the TYPE is the same as the
            # previous page's, in the same file. Measured: a 29-page report came out in ~25 items of
            # one page, all of the same type and with `continues` true,
            # because the subject of each page is the paragraph it carries.
            # Sections of different types stay separate. Measured with an
            # answer key: on a second collection, ornith-1.5:9b went from 57
            # to 22 items (16 documents) and from 9 to 11 exact documents,
            # with no new merge (qwen3.5:4b gained one merge and lost one
            # document start); on the demo collection, F1 from 96.5% to
            # 100% (ornith) and from 57.6% to 87.5% (qwen3.5:4b).
            # It does not apply when the type names a part of the document
            # ("SEÇÃO", "CAPÍTULO"): there the model itself said that each
            # page is a section, and sections of different subjects stay
            # separate.
            same_type = (
                bool(type_) and type_ == previous_type and type_.split()[0] not in _SECTION_TYPE_WORDS
                and page.file_name == current[-1][0].file_name
            )
            continues = subject == previous_subject or (
                bool(data.get("continues")) and (_same_topic_start(subject, previous_subject) or same_type)
            )
        else:
            # With no subject on one of the sides, only the model's signal is left.
            continues = bool(data.get("continues"))

        if current and not continues:
            close()
        current.append((page, data))
        if subject:
            previous_subject = subject
        previous_type = type_
    close()
    return items

@dataclass
class LocalClassificationResult(WindowRunCounts):
    windows_via_rules_fallback: int = 0
    windows_skipped: int = 0
    windows_structured: int = 0
    # Windows whose context had to grow past the run's initial
    # value, and windows split in two because they did not fit the ceiling.
    windows_context_raised: int = 0
    windows_split_for_size: int = 0
    # Blank pages that did not even go to the model, and the second attempt
    # (pages with no answer, pages with no type, extra and normal requests,
    # what the 15% cap left out).
    blank_pages: int = 0
    second_missing: int = 0
    second_untyped: int = 0
    extra_requests: int = 0
    base_requests: int = 0
    second_capped: int = 0


def _log_window_notes(
    conn: sqlite3.Connection,
    local_engine: "LocalEngine",
    window_key: str,
    language: str | None = None,
    writer=None,
) -> tuple[int, int]:
    """Logs (at `info` level) what happened to the last window's context
    (`LocalEngine.last_window_notes`) and returns `(raised,
    split)` — how many notes of each kind — for the step's summary. Same
    shape as `_log_rejection_warnings`: the reason travels as a nested
    key so the event is retranslated on a later read.

    Why it is logged at all: the windows the Ollama cut in a large run
    left no trace in the project log — the only record was the server's
    own log, which the user never sees. A window that needed more context
    than the run started with, or that had to be split, is the fact that
    explains a slower stretch of the run.
    """
    raised = split = 0
    for note_key, note_params in getattr(local_engine, "last_window_notes", None) or []:
        if note_key.endswith("window_context_raised"):
            raised += 1
        elif note_key.endswith("window_split_for_size"):
            split += 1
        params = {"window": window_key, "reason": nested(note_key, **note_params)}
        if writer is not None:
            writer.add(lambda c, params=params: record_event(
                c, "classification", "info", "log.local_engine.window_note",
                params, language=language, commit=False,
            ))
            continue
        record_event(conn, "classification", "info", "log.local_engine.window_note", params, language=language)
    return raised, split


def _log_rejection_warnings(
    conn: sqlite3.Connection, local_engine: LocalEngine, window_key: str, language: str | None = None,
    writer=None,
) -> None:
    """Logs (at `warning` level) every warning from the last call to
    `local_engine.classify()` (`last_window_warnings`) — a loss the window
    survived must not be silent.

    `reason` is `nested(warning_key, **warning_params)`, not pre-translated
    text: it stays retranslatable along with the rest of the event on a
    later read (`list_events`), see `nested()`'s docstring in `i18n.py`."""
    for warning_key, warning_params in local_engine.last_window_warnings:
        params = {"window": window_key, "reason": nested(warning_key, **warning_params)}
        if writer is not None:
            # Joins the window's batch instead of a commit of its own.
            writer.add(lambda c, params=params: record_event(
                c, "classification", "warning", "log.local_engine.window_rejection",
                params, language=language, commit=False,
            ))
            continue
        record_event(
            conn, "classification", "warning", "log.local_engine.window_rejection",
            params, language=language,
        )


_FALLBACK_SUMMARY_CHARS = FALLBACK_SUMMARY_CHARS

# Summary of the item for a page with no text and no image (type
# `item_normalize.BLANK_PAGE_TYPE`). It is what the collection really has
# (the blank sheet of a bound volume): known by the code, it needs no
# request to the model and comes out with high confidence.
BLANK_PAGE_SUMMARY = "Página em branco: sem texto e sem imagem."


def is_blank_page(page: WindowPage) -> bool:
    """A page of a paged document (PDF, image, converted formats) with no
    text and no image. E-mail messages (`.mbox`, Outlook) and transcript
    excerpts are one page each and are left out on purpose: an empty
    message is a message, not a blank sheet; and an empty whole-document
    file (TXT, DOCX…) goes on through the usual path."""
    if page.text.strip() or page.image_count:
        return False
    return category_of_extension(Path(page.file_name).suffix) in PAGED_CATEGORIES


# A page that only has the repeated footer (or header) of the document.
# Scanned case files can have thousands of empty sheets with only "Para
# verificar as assinaturas... código NNNNNNNN." and an icon, and the model
# would read them one by one. The rule takes the whole text of the page,
# short, the same in at least `FOOTER_MIN_SHARE` of the pages of a file of
# `FOOTER_MIN_PAGES` pages or more. Slides with short and different
# titles, or a title repeated on a few pages, go on to the model.
FOOTER_MAX_CHARS = 200
FOOTER_MIN_PAGES = 20
FOOTER_MIN_SHARE = 0.3
FOOTER_PAGE_SUMMARY = "Página sem texto próprio: só o rodapé ou cabeçalho que se repete no documento."

# The text is compared exactly, numbers included. Replacing the numbers
# with "#" would catch the footer "folha N de M", but would also make form
# letters, receipts and official letters that differ only in the number
# look like the same footer, and they would go away without reaching the
# model. Losing content is worse than spending a request on a footer sheet.
# file_id → {footer text: typical number of images on the pages with it}
FooterTexts = dict[int, dict[str, int]]


def _footer_key(text: str) -> str:
    return " ".join(text.split())


def repeated_footer_texts(conn: sqlite3.Connection) -> FooterTexts:
    """The footer texts of each file, one read per classification.
    A file with failed OCR is left out: the scanned sheet whose OCR did not
    come out may have content, and the native footer would be its only
    text.

    With each footer goes the most common number of images on the pages
    that have it (the footer's icon). Taking the smallest number of the
    whole file instead would let a single sheet without the icon turn the
    rule off for all of them."""
    totals: dict[int, int] = {}
    for file_id, pages in conn.execute(
        """
        SELECT page.file_id, COUNT(*)
        FROM page JOIN file ON file.id = page.file_id
        WHERE COALESCE(file.ocr_failed, 0) = 0
        GROUP BY page.file_id
        HAVING COUNT(*) >= ?
        """,
        (FOOTER_MIN_PAGES,),
    ):
        totals[file_id] = pages
    counts: dict[int, dict[str, dict[int, int]]] = {}
    for file_id, text, images in conn.execute(
        "SELECT file_id, text, image_count FROM page WHERE length(text) <= ? AND trim(text) != ''",
        (FOOTER_MAX_CHARS * 2,),
    ):
        if file_id not in totals:
            continue
        key = _footer_key(text or "")
        if key and len(key) <= FOOTER_MAX_CHARS:
            per_key = counts.setdefault(file_id, {}).setdefault(key, {})
            per_key[images or 0] = per_key.get(images or 0, 0) + 1
    found: FooterTexts = {}
    for file_id, per_file in counts.items():
        pages = totals[file_id]
        texts = {}
        for key, by_images in per_file.items():
            if sum(by_images.values()) >= FOOTER_MIN_SHARE * pages:
                # Tie: the smallest number, so that one more photo never passes.
                texts[key] = max(by_images, key=lambda n: (by_images[n], -n))
        if texts:
            found[file_id] = texts
    return found


def is_footer_only_page(page: WindowPage, footers: FooterTexts | None) -> bool:
    """A page whose whole text is the repeated footer of the file, with no
    image beyond those the pages with that footer usually have (the icon)."""
    if not footers or page.file_id not in footers:
        return False
    typical = footers[page.file_id].get(_footer_key(page.text))
    if typical is None or page.image_count > typical:
        return False
    return category_of_extension(Path(page.file_name).suffix) in PAGED_CATEGORIES


def split_blank_pages(
    pages: list[WindowPage], footers: FooterTexts | None = None,
) -> tuple[list[ClassifiedItem], list[WindowPage]]:
    """`(items of the blank pages, pages that go on to the model)`.
    Consecutive blank pages of the same file and of the same kind (nothing
    at all; only the footer) are one item."""
    def kind(page: WindowPage) -> str | None:
        if is_blank_page(page):
            return BLANK_PAGE_SUMMARY
        if is_footer_only_page(page, footers):
            return FOOTER_PAGE_SUMMARY
        return None

    kinds = [kind(page) for page in pages]
    blank = [(page, summary) for page, summary in zip(pages, kinds) if summary]
    if not blank:
        return [], pages
    blocks: list[list[tuple[WindowPage, str]]] = [[blank[0]]]
    for previous, current in zip(blank, blank[1:]):
        (before, before_kind), (page, page_kind) = previous, current
        if (
            page.file_name == before.file_name and page_kind == before_kind
            and page_order(page) == page_order(before) + 1
        ):
            blocks[-1].append(current)
        else:
            blocks.append([current])
    items: list[ClassifiedItem] = []
    for block in blocks:
        items.append(item_for_pages(
            [page for page, _ in block], engine=ENGINE_LOCAL, confidence="high", type_=BLANK_PAGE_TYPE,
            summary=block[0][1], has_table=False, has_image=False,
        ))
    return items, [page for page, summary in zip(pages, kinds) if not summary]


def _coverage_items(pages: list[WindowPage]) -> list[ClassifiedItem]:
    """Coverage items of the local engine (`classification.coverage_items`)."""
    return coverage_items(pages, ENGINE_LOCAL)


def _log_gpu_plan(
    conn: sqlite3.Connection, local_engine: LocalEngine, language: str | None = None
) -> bool:
    """Records how the GPU is being used for this run. Returns `True` once
    it has logged, so the caller stops asking.

    The user asked to be able to see that the card is actually being filled
    before anything spills into RAM — a number that is otherwise invisible:
    Ollama does not report it, and the Run screen's VRAM gauge shows the
    result without ever explaining the decision behind it.
    """
    plan = local_engine.gpu_plan
    if plan is None:
        return False

    # The one message that changes what the user should *do*. Everything
    # else here is information; this is the case where no setting will
    # help, because the weights are simply larger than the card — and the
    # difference is not subtle: on the collection that prompted this work,
    # a 9.1 GB model on an 8 GB card ran with 17% of itself on the GPU.
    if plan.get("model_fits_card") is False:
        record_event(
            conn, "classification", "warning", "log.local_engine.model_too_big_for_gpu",
            {
                "model": plan.get("model", ""),
                "model_mb": plan.get("model_mb", 0),
                "vram_mb": plan.get("vram_total_mb", 0),
            },
            language=language,
        )

    if plan.get("layers_on_gpu") is None:
        record_event(
            conn, "classification", "info", "log.local_engine.gpu_plan_unavailable",
            {"model": plan.get("model", ""), "context": plan.get("context_tokens", 0)},
            language=language,
        )
        return True

    record_event(
        conn, "classification", "info", "log.local_engine.gpu_plan",
        {
            "model": plan.get("model", ""),
            "layers": plan.get("layers_on_gpu", 0),
            "layers_total": plan.get("layers_total", 0),
            "free_vram": plan.get("free_vram_mb") or 0,
            "context": plan.get("context_tokens", 0),
            "ceiling": plan.get("context_ceiling", 0),
        },
        language=language,
    )
    return True


def _log_backend(conn: sqlite3.Connection, language: str | None = None) -> None:
    """Records which backend the server is on — once per run,
    after the first window, because the scheduler's "parallel requests"
    warning is only written when the model loads. Read-only over the
    server logs (`ollama_backend.read_backend`); nothing found means an
    event saying so, never an exception."""
    try:
        info = ollama_backend.read_backend()
    except Exception:
        info = None
    if info is None:
        record_event(conn, "classification", "info", "log.local_engine.backend_unknown", language=language)
        return

    if info.parallel_pinned_family:
        note = nested("log.local_engine.backend_parallel_pinned", family=info.parallel_pinned_family)
    else:
        note = nested("log.local_engine.backend_no_note")
    if ollama_backend.prefers_flash_attention_off(info):
        tuning = nested("log.local_engine.backend_flash_attention_off")
    else:
        tuning = nested("log.local_engine.backend_tuning_default")
    record_event(
        conn, "classification", "info", "log.local_engine.backend",
        {"device": info.device, "library": info.library, "total": info.total, "note": note, "tuning": tuning},
        language=language,
    )
    # "AMD driver is too old" with the card on Vulkan means two different
    # things. RX 5000/6000: Ollama's ROCm needs the driver's `amdhip64_7.dll`,
    # which AMD does not ship for them on Windows (measured here: only
    # `amdhip64_6.dll`, in the October 2026 driver) — nothing the user does today
    # reaches ROCm, Vulkan is the path. Any other AMD card (RX 7000, W7000):
    # the same line, but a current Adrenalin with HIP 7 does bring ROCm —
    # telling that user "no update changes this" would be false and would
    # contradict the installer.
    if info.amd_driver_old and info.library.lower() == "vulkan":
        # Without HIP 7 there is nothing to do, so it is information, not
        # a warning that would show up as a problem at every classification.
        # The old driver of an RX 7000 can be fixed (by updating) and stays
        # a warning.
        if ollama_backend.prefers_flash_attention_off(info):
            key, level = "log.local_engine.backend_amd_no_hip7", "info"
        else:
            key, level = "log.local_engine.backend_amd_driver_old", "warning"
        record_event(conn, "classification", level, key, {"device": info.device}, language=language)


MODEL_RETRY_SECONDS = 60.0
def _prepare_second_attempts(conn: sqlite3.Connection, local_engine) -> None:
    """Gives the engine where to read the whole text of a page from (the
    search index). An engine that does not have that field (a test double,
    another engine) goes on without it. The collection profile does not go
    into the prompt (see `build_context`)."""

    try:
        if getattr(local_engine, "page_text", None) is None:
            local_engine.page_text = lambda page: fulltext.page_text(conn, page.file_id, page.reference)
    except Exception:
        pass


def _classify_in_parts(engine: "LocalEngine", pages: list[WindowPage]) -> list[ClassifiedItem]:
    """The window in halves, and each half in halves again, until the page
    the model cannot read is alone. That page gets no item from the
    model; the coverage guarantee in `classify_pending` indexes it by file
    name. Connection errors are not caught here: an outage in the middle is
    handled by the caller like any other."""
    # The warnings and the notes of each half are added up and stay on the
    # engine as if they were of the whole window, for the caller to record.
    warnings: list[tuple[str, dict]] = []
    notes: list[tuple[str, dict]] = []
    items = _classify_halves(engine, pages, warnings, notes)
    engine.last_window_warnings = warnings
    engine.last_window_notes = notes
    return items


def _classify_halves(engine, pages, warnings, notes) -> list[ClassifiedItem]:
    if not pages:
        return []
    try:
        items = engine.classify(pages)
    except ModelAnswerError:
        if len(pages) == 1:
            return []
        middle = len(pages) // 2
        return (
            _classify_halves(engine, pages[:middle], warnings, notes)
            + _classify_halves(engine, pages[middle:], warnings, notes)
        )
    warnings.extend(getattr(engine, "last_window_warnings", None) or [])
    notes.extend(getattr(engine, "last_window_notes", None) or [])
    return items


MODEL_MAX_OUTAGES = 10
WINDOW_MAX_ATTEMPTS = 3


def _has_dedicated_gpu() -> bool:
    """A graphics card Ollama runs on (NVIDIA through `nvidia-smi`, or an
    AMD card reported by Windows). Integrated graphics do not count."""
    if hardware.detect_nvidia_gpu() is not None:
        return True
    gpu = hardware.detect_wmi_gpu()
    vendor = (gpu.vendor if gpu else "").lower()
    return gpu is not None and ("amd" in vendor or "advanced micro" in vendor) and gpu.vram_mb >= 2048


def _mentions_fallback(jsonl_path: Path) -> bool:
    """Whether the file has the `"fallback"` key anywhere, by a byte search.

    Almost every classification finds none (the model was up last time),
    and parsing every line of a file of gigabytes to learn that took
    seconds. Inside a JSON string a quote is escaped, so the quoted key
    only appears as a key (or as a whole string value, which just means
    the full pass below runs, as before)."""
    needle = b'"' + raw_items.FALLBACK.encode("ascii") + b'"'
    tail = b""
    with open(jsonl_path, "rb") as file:
        while True:
            block = file.read(1 << 20)
            if not block:
                return False
            if needle in tail + block[: len(needle) - 1] or needle in block:
                return True
            tail = block[-(len(needle) - 1):]


def _fallback_only_windows(jsonl_path: Path) -> set:
    """Keys of the windows whose every line in `raw_items.jsonl` carries
    `"fallback": true`. One pass, holding only keys."""
    if not jsonl_path.exists() or not _mentions_fallback(jsonl_path):
        return set()
    marked: set = set()
    unmarked: set = set()
    for _, text in raw_items.iter_lines(jsonl_path):
        data = raw_items.parse(text)
        if data is None:
            continue
        window_key = data.get(raw_items.WINDOW)
        (marked if data.get(raw_items.FALLBACK) else unmarked).add(window_key)
    return marked - unmarked


def drop_fallback_lines_of_pending_windows(conn, jsonl_path: Path) -> int:
    """Finishes a requeue the process did not: windows already `pending`
    whose fallback lines are still in `raw_items.jsonl` (the crash between
    the commit and the prune in `requeue_fallback_windows`). Their lines go;
    the windows stay as they are. Returns how many windows.

    `requeue_fallback_windows` itself only runs with the model up or a
    graphics card; without both, the run classified those windows with the
    Rules engine again and their lines ended up in the file twice."""
    candidates = sorted(_fallback_only_windows(jsonl_path))
    pending: set = set()
    for start in range(0, len(candidates), 500):
        chunk = candidates[start:start + 500]
        pending.update(
            row[0] for row in conn.execute(
                f"SELECT key FROM window WHERE status = ? AND key IN ({','.join('?' * len(chunk))})",
                (WINDOW_PENDING, *chunk),
            )
        )
    if not pending:
        return 0
    raw_items.prune(
        jsonl_path, lambda line: line.get(raw_items.WINDOW) in pending, temporary_suffix=".requeue.tmp"
    )
    return len(pending)


def requeue_fallback_windows(conn, jsonl_path: Path) -> int:
    """Windows the Rules engine classified only because the model
    was down (their lines carry `"fallback": true`) go back to 'pending',
    and their lines leave `raw_items.jsonl`. Returns how many.

    The database is committed before the file is pruned (`raw_items.
    prune`, which swaps in a complete new file): a crash between the two
    leaves the windows pending with their old lines still in the file,
    which the next call removes. The other way round left them done with
    no lines, and nothing would ever classify them again. A window with
    any line not marked is left alone.

    Two passes over the file, holding only window keys: on a large
    collection it has gigabytes, and this runs at every classification."""
    to_requeue = _fallback_only_windows(jsonl_path)
    if not to_requeue:
        return 0
    keys = sorted(to_requeue)
    for start in range(0, len(keys), 500):
        chunk = keys[start:start + 500]
        conn.execute(
            f"UPDATE window SET status = ? WHERE key IN ({','.join('?' * len(chunk))})", (WINDOW_PENDING, *chunk)
        )
    conn.commit()
    raw_items.prune(
        jsonl_path, lambda line: line.get(raw_items.WINDOW) in to_requeue, temporary_suffix=".requeue.tmp"
    )
    return len(to_requeue)


def classify_pending(
    conn: sqlite3.Connection,
    config: ProjectConfig,
    local_engine: LocalEngine | None = None,
    should_stop=None,
    language: str | None = None,
    model: str | None = None,
) -> LocalClassificationResult:
    """Classifies every `pending` window with the `local` engine.

    With a graphics card, a model that stops responding is waited
    for (and restarted) and the run carries on from the same window; the
    Rules engine is never used. Without one, the window falls back to the
    `rules` engine, marked so the next run gives it back to the model.

    `model`: the model already decided for the run (`orchestrator.
    decide_engine`); without it, the project's."""
    result = LocalClassificationResult()

    if local_engine is None:
        local_engine = LocalEngine(
            model=model or local_models.model_to_use(config), num_gpu=_num_gpu_for(config.processing_mode),
            config=config,
        )

    _prepare_second_attempts(conn, local_engine)
    footers = repeated_footer_texts(conn)

    rules_fallback_engine = RulesEngine(load_rules())
    # With a graphics card the model is the only engine. Losing it means
    # waiting for it to come back and carrying on from the same window,
    # never the Rules engine (one slow window can otherwise send thousands
    # of windows to Rules in a few minutes, with no word in the log).
    # Without a card the fallback stays, marked so the next run gives
    # those windows back to the model.
    model_required = config.processing_mode != "cpu" and _has_dedicated_gpu()
    ollama_available = local_engine.is_available()

    if not ollama_available:
        ollama_available = _try_restart_ollama(conn, local_engine, language=language)

    jsonl_path = raw_items.path_in(config.output_folder)
    if ollama_available or model_required:
        # What the Rules engine stood in for last time goes back to the model.
        requeued = requeue_fallback_windows(conn, jsonl_path)
        if requeued:
            record_event(
                conn, "classification", "info", "log.local_engine.fallback_requeued",
                {"windows": requeued}, language=language,
            )
    else:
        # The model stays down and the Rules engine will stand in again:
        # nothing goes back to the queue, but a requeue cut short leaves
        # pending windows whose old lines would be written a second time.
        drop_fallback_lines_of_pending_windows(conn, jsonl_path)
    model_retry_at = 0.0 if model_required else time.monotonic() + MODEL_RETRY_SECONDS
    outages = 0
    gpu_plan_logged = False
    backend_logged = False

    def wait_until(moment: float) -> bool:
        """Sleeps until `moment`; `False` if asked to stop meanwhile."""
        while time.monotonic() < moment:
            if should_stop is not None and should_stop():
                return False
            time.sleep(min(1.0, max(0.0, moment - time.monotonic())))
        return True

    def classify_window(window, pages, writer):
        """The window's items, or `None` (skipped: stays pending), or
        `STOP_CLASSIFYING` (asked to stop while waiting for the model)."""
        nonlocal ollama_available, model_retry_at, outages, gpu_plan_logged, backend_logged
        # Planalto acts are read from their own structure
        # (`planalto.py`); only the other pages go to the model. A
        # window made only of acts never waits for the model.
        # A blank page (no text and no image) does not go to the model:
        # it becomes "PÁGINA EM BRANCO" with high confidence.
        blank_items, pages_to_read = split_blank_pages(pages, footers)
        result.blank_pages += sum(item.end_order - item.start_order + 1 for item in blank_items)
        structured_items, model_pages = planalto.split(pages_to_read)
        result.windows_structured += 1 if structured_items else 0

        items = None if model_pages else []
        via_fallback = False
        failures_here = 0
        while items is None:
            if not ollama_available and (
                model_required or (outages < MODEL_MAX_OUTAGES and time.monotonic() >= model_retry_at)
            ):
                if not wait_until(model_retry_at):
                    return STOP_CLASSIFYING
                writer.flush()  # the events below commit on their own
                ollama_available = local_engine.is_available() or _try_restart_ollama(
                    conn, local_engine, language=language
                )
                if ollama_available:
                    if outages:
                        record_event(conn, "classification", "info",
                                     "log.local_engine.model_resumed", language=language)
                else:
                    outages += 1
                    model_retry_at = time.monotonic() + MODEL_RETRY_SECONDS
                    if model_required:
                        if outages == 1 or outages % 10 == 0:
                            record_event(
                                conn, "classification", "warning", "log.local_engine.model_waiting",
                                {"seconds": int(MODEL_RETRY_SECONDS), "outages": outages},
                                language=language,
                            )
                        continue
                    if outages >= MODEL_MAX_OUTAGES:
                        record_event(
                            conn, "classification", "warning", "log.local_engine.model_given_up",
                            {"seconds": int(MODEL_RETRY_SECONDS), "outages": outages,
                             "max": MODEL_MAX_OUTAGES},
                            language=language,
                        )

            if ollama_available:
                try:
                    items = local_engine.classify(model_pages)
                    outages = 0
                    if not gpu_plan_logged:
                        # Commits on its own: the batch goes first, so a
                        # later replay never writes these ops twice.
                        writer.flush()
                        gpu_plan_logged = _log_gpu_plan(conn, local_engine, language=language)
                    if not backend_logged:
                        writer.flush()
                        _log_backend(conn, language=language)
                        backend_logged = True
                    _log_rejection_warnings(
                        conn, local_engine, window["key"], language=language, writer=writer
                    )
                    raised, split = _log_window_notes(
                        conn, local_engine, window["key"], language=language, writer=writer
                    )
                    result.windows_context_raised += raised
                    result.windows_split_for_size += split
                    break
                except ModelNotFoundError:
                    writer.flush()  # this event commits on its own
                    params = {"model": getattr(local_engine, "model", "") or ""}
                    record_event(
                        conn, "classification", "error", "log.local_engine.model_missing", params,
                        language=language,
                    )
                    raise ModelNotFoundError(
                        translate(language or DEFAULT_LANGUAGE, "log.local_engine.model_missing", **params)
                    ) from None
                except ModelAnswerError as exc:
                    writer.flush()  # these events commit on their own
                    record_event(
                        conn, "classification", "warning", "log.local_engine.window_split",
                        {"window": window["key"], "error": str(exc)}, language=language,
                    )
                    items = _classify_in_parts(local_engine, model_pages)
                    _log_rejection_warnings(
                        conn, local_engine, window["key"], language=language, writer=writer
                    )
                    raised, split = _log_window_notes(
                        conn, local_engine, window["key"], language=language, writer=writer
                    )
                    result.windows_context_raised += raised
                    result.windows_split_for_size += split
                    break
                except OllamaConnectionError as exc:
                    writer.flush()  # these events commit on their own
                    failures_here += 1
                    record_event(
                        conn, "classification", "warning", "log.local_engine.connection_lost",
                        {"error": str(exc)}, language=language,
                    )
                    if failures_here >= WINDOW_MAX_ATTEMPTS:
                        # The model answers other windows but not this
                        # one: it stays pending for the next run instead
                        # of holding up the rest.
                        record_event(
                            conn, "classification", "error", "log.local_engine.window_skipped",
                            {"window": window["key"], "attempts": failures_here},
                            language=language,
                        )
                        result.windows_skipped += 1
                        break
                    # A server that still answers is busy, not dead:
                    # the same window is sent again with no restart.
                    if local_engine.is_available():
                        continue
                    ollama_available = False
                    model_retry_at = 0.0 if model_required else time.monotonic()
                    if not model_required:
                        ollama_available = _try_restart_ollama(conn, local_engine, language=language)
                        if ollama_available:
                            continue
                        outages += 1
                        model_retry_at = time.monotonic() + MODEL_RETRY_SECONDS
                        record_event(
                            conn, "classification", "warning",
                            "log.local_engine.model_paused" if outages < MODEL_MAX_OUTAGES
                            else "log.local_engine.model_given_up",
                            {"seconds": int(MODEL_RETRY_SECONDS), "outages": outages,
                             "max": MODEL_MAX_OUTAGES},
                            language=language,
                        )
                    continue

            if not model_required:
                items = rules_fallback_engine.classify(model_pages)
                result.windows_via_rules_fallback += 1
                via_fallback = True

        if items is None:
            return None  # skipped: the window stays pending
        return WindowItems(
            blank_items + structured_items + items,
            # So the next run gives it back to the model.
            {raw_items.FALLBACK: True} if via_fallback else {},
        )

    # The window's events and its "done" go in one batch (`BatchWriter`)
    # instead of 2–4 commits per window. The coverage fill is done by the
    # loop, and not inside `classify`, so it also holds when the window
    # failed and fell back to the rules engine.
    def run_pass() -> None:
        classify_windows(
            conn, config, classify_window, result,
            invalid_item_event=lambda item, window_key, errors: (
                "log.local_engine.invalid_item",
                {"engine": item.engine, "window": window_key, "errors": "; ".join(errors)},
            ),
            coverage=("log.local_engine.coverage_filled", _coverage_items),
            should_stop=should_stop, language=language,
        )

    run_pass()
    # A window the model failed to answer 3 times in a row (Ollama up, but
    # slow for a few minutes) gets an extra round at the end, when it has
    # usually come back. Otherwise it would stay pending until someone ran
    # the classification again, and the index would come out with the hole.
    skipped = result.windows_skipped
    if skipped and not (should_stop is not None and should_stop()):
        record_event(
            conn, "classification", "info", "log.local_engine.skipped_retry", {"count": skipped},
            language=language,
        )
        run_pass()

    if result.windows_context_raised or result.windows_split_for_size:
        # The context story of the step, once — the per-window
        # notes say which, this says how many and against which ceiling.
        record_event(
            conn, "classification", "info", "log.local_engine.context_summary",
            {
                "raised": result.windows_context_raised, "split": result.windows_split_for_size,
                "ceiling": int(getattr(local_engine, "context_ceiling", 0) or 0),
            },
            language=language,
        )

    result.base_requests = int(getattr(local_engine, "base_requests", 0) or 0)
    result.extra_requests = int(getattr(local_engine, "extra_requests", 0) or 0)
    result.second_missing = int(getattr(local_engine, "second_missing", 0) or 0)
    result.second_untyped = int(getattr(local_engine, "second_untyped", 0) or 0)
    result.second_capped = int(getattr(local_engine, "second_capped", 0) or 0)
    if result.blank_pages or result.extra_requests or result.second_capped:
        record_event(
            conn, "classification", "info", "log.local_engine.second_pass_summary",
            {
                "blank": result.blank_pages, "missing": result.second_missing,
                "untyped": result.second_untyped, "extra": result.extra_requests,
                "base": result.base_requests, "capped": result.second_capped,
            },
            language=language,
        )

    record_event(
        conn,
        "classification",
        "info",
        "log.local_engine.summary",
        {
            "windows": result.windows_processed, "fallback": result.windows_via_rules_fallback,
            "items": result.items_generated, "high": result.high_confidence,
            "medium": result.medium_confidence, "low": result.low_confidence,
            "invalid": result.invalid_items,
        },
        language=language,
    )

    return result
