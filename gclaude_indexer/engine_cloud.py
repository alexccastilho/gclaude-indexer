# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""The cloud engines: the same reading as the `local` one, with the model
somewhere else.

`LocalEngine` keeps the prompt, the schema, the grouping and the second
attempts; only the place where the model answers changes. That is what makes
the results comparable. Two differences from `engine_local.classify_pending`:

- the Rules engine never stands in. A service that stops answering, a refused
  key or a used-up quota ends the step with a clear text, and the windows
  without an answer stay pending for the next run;
- several windows are read at a time (`ApiSource`, `remote_run.RemoteSource`),
  while this thread alone writes the results, in order.
"""

from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field, replace

from . import cloud_api, cloud_secrets, fulltext, planalto, raw_items
from .classification import (
    STOP_CLASSIFYING,
    ClassifiedItem,
    WindowItems,
    WindowPage,
    WindowPageLoader,
    classify_windows,
    load_window_pages,
    record_windows_without_lines,
    requeue_windows_without_lines,
)
from .cloud_api import CloudCancelled, CloudStopError
from .cloud_models import cloud_model
from .config import ProjectConfig
from .engine_local import (
    LocalClassificationResult,
    LocalEngine,
    ModelAnswerError,
    _classify_in_parts,
    _coverage_items,
    _log_rejection_warnings,
    _log_window_notes,
    _pages_json,
    repeated_footer_texts,
    requeue_fallback_windows,
    split_blank_pages,
)
from .engine_names import (
    ENGINE_COLAB,
    ENGINE_GEMINI,
    ENGINE_KAGGLE,
    ENGINE_LOCAL,
    ENGINE_NVIDIA,
    ENGINE_OPENROUTER,
)
from .events import record_event
from .file_status import WINDOW_PENDING
from .i18n import DEFAULT_LANGUAGE, translate

# The hosted models read far more than any window; this only keeps
# `LocalEngine` from measuring this computer's card.
API_CONTEXT = 131072
# Windows in a row without one usable answer that end the run.
MAX_UNREAD_WINDOWS = 5
# The engines whose sign-in is one key (Colab has a file and a sign-in).
KEY_OF_ENGINE = {
    ENGINE_GEMINI: cloud_secrets.GEMINI_KEY, ENGINE_NVIDIA: cloud_secrets.NVIDIA_KEY,
    ENGINE_OPENROUTER: cloud_secrets.OPENROUTER_KEY, ENGINE_KAGGLE: cloud_secrets.KAGGLE_TOKEN,
}


class CloudRunError(Exception):
    """The step ended early. The text is already in the user's language."""


class WindowUnread(Exception):
    """This window got no answer; it stays pending for the next run. `quiet`:
    the whole job ended, which has a text of its own."""

    def __init__(self, error: str, quiet: bool = False):
        super().__init__(error)
        self.quiet = quiet


@dataclass
class WindowAnswer:
    """What the model made of one window. The two lists have the same shape as
    `LocalEngine.last_window_warnings` and `last_window_notes`."""

    items: list[ClassifiedItem]
    last_window_warnings: list = field(default_factory=list)
    last_window_notes: list = field(default_factory=list)


def answer_with(engine: LocalEngine, pages: list[WindowPage]) -> WindowAnswer:
    """One window, in halves when the model refuses it whole. With no part
    answered it stays unread: written with nothing in it, it would never be
    asked for again."""
    try:
        items = engine.classify(pages)
    except ModelAnswerError as exc:
        items = _classify_in_parts(engine, pages)
        if not items:
            raise WindowUnread(str(exc)[:200]) from None
    return WindowAnswer(items, list(engine.last_window_warnings), list(engine.last_window_notes))


@dataclass
class ApiEngine(LocalEngine):
    """`LocalEngine` whose model is a hosted one."""

    engine: str = ENGINE_GEMINI
    key: str = field(default="", repr=False)
    pace: cloud_api.Pace | None = field(default=None, repr=False)
    refusals: cloud_api.Refusals = field(default_factory=cloud_api.Refusals, repr=False)
    cancelled: object = field(default=lambda: False, repr=False)

    def __post_init__(self) -> None:
        self.context_ceiling = self.num_ctx = API_CONTEXT
        self._planned = True

    def _generate(self, prompt: str, schema: dict | None = None):
        try:
            generation = cloud_api.ask(
                self.engine, self.model, self.key, prompt, schema, pace=self.pace, cancelled=self.cancelled
            )
        except cloud_api.RequestRefused as exc:
            self.refusals.refused(exc.code)
            raise
        self.refusals.answered()
        # Cut answers (`length`) have a way of their own in `LocalEngine`.
        if generation.done_reason != "length" and not _pages_json(generation.text):
            raise ModelAnswerError("answer without pages")
        return replace(generation, context=API_CONTEXT)


class ApiSource:
    """Asks for a few windows ahead of the one being written."""

    def __init__(self, conn: sqlite3.Connection, config: ProjectConfig, engine: str, model: str, prepare):
        key = cloud_secrets.load(KEY_OF_ENGINE[engine])
        if not key:
            raise CloudStopError("log.cloud.key_missing")
        provider = cloud_api.PROVIDERS[engine]
        self._conn, self._prepare = conn, prepare
        self._database = next(row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main")
        self._ahead = provider.workers * 2
        self._stopped = threading.Event()
        self._local = threading.local()
        self._opened: list[sqlite3.Connection] = []
        refusals = cloud_api.Refusals()
        self._new_engine = lambda: ApiEngine(
            model=model, config=config, engine=engine, key=key, pace=self._pace, refusals=refusals,
            cancelled=self._stopped.is_set,
        )
        self._pace = cloud_api.Pace(provider.requests_per_minute)
        self._pool = ThreadPoolExecutor(max_workers=provider.workers, thread_name_prefix="cloud")
        self._answers: dict[str, Future] = {}
        self._last_id = 0
        self._unread_in_a_row = 0
        # As in `RemoteSource`: what had already arrived is still written.
        self.ended: CloudStopError | None = None
        self._loader = WindowPageLoader(conn)

    def __enter__(self) -> "ApiSource":
        return self

    def __exit__(self, *_error) -> None:
        self._stopped.set()
        self._pool.shutdown(wait=True, cancel_futures=True)
        for conn in self._opened:
            conn.close()

    def _thread_engine(self) -> ApiEngine:
        """One engine per thread: it keeps the state of its last window."""
        engine = getattr(self._local, "engine", None)
        if engine is None:
            conn = sqlite3.connect(self._database, timeout=30, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            self._opened.append(conn)
            engine = self._new_engine()
            engine.page_text = lambda page: fulltext.page_text(conn, page.file_id, page.reference)
            self._local.engine = engine
        return engine

    def _ask_ahead(self) -> None:
        room = self._ahead - len(self._answers)
        if room <= 0:
            return
        rows = self._conn.execute(
            "SELECT * FROM window WHERE status = ? AND id > ? ORDER BY id LIMIT ?",
            (WINDOW_PENDING, self._last_id, room),
        ).fetchall()
        for window in rows:
            self._last_id = window["id"]
            pages = self._prepare(load_window_pages(self._conn, window, self._loader))
            if pages:
                self._answers[window["key"]] = self._pool.submit(
                    lambda pages=pages: answer_with(self._thread_engine(), pages)
                )

    def answer(self, window_key: str, pages: list[WindowPage], should_stop) -> WindowAnswer | None:
        """The window's answer, or `None` when asked to stop meanwhile."""
        if self.ended is None:
            self._ask_ahead()
        future = self._answers.pop(window_key, None)
        if future is None:
            if self.ended is not None:
                raise WindowUnread("", quiet=True)
            future = self._pool.submit(lambda: answer_with(self._thread_engine(), pages))
        while True:
            if should_stop is not None and should_stop():
                self._stopped.set()
                return None
            try:
                answer = future.result(timeout=0.5)
                self._unread_in_a_row = 0
                return answer
            except FutureTimeout:
                continue
            except (CloudCancelled, CancelledError):
                if self.ended is not None:
                    raise WindowUnread("", quiet=True) from None
                return None
            except CloudStopError as exc:
                self._end(exc)
                raise WindowUnread("", quiet=True) from None
            except WindowUnread as exc:
                self._unread_in_a_row += 1
                if self._unread_in_a_row >= MAX_UNREAD_WINDOWS:
                    self._end(CloudStopError("log.cloud.nothing_read", windows=MAX_UNREAD_WINDOWS, error=str(exc)))
                raise

    def _end(self, reason: CloudStopError) -> None:
        """No new request; the answers already on their way are waited for."""
        self.ended = self.ended or reason
        self._stopped.set()


def _open_source(conn, config, engine, model, prepare, language, should_stop):
    if engine == ENGINE_COLAB:
        from .colab_run import ColabSource  # only this engine needs a machine

        return ColabSource(conn, config, model, prepare, language=language, should_stop=should_stop)
    if engine == ENGINE_KAGGLE:
        from .kaggle_run import KaggleSource

        return KaggleSource(conn, model, prepare, language=language, should_stop=should_stop)
    return ApiSource(conn, config, engine, model, prepare)


def classify_pending(
    conn: sqlite3.Connection, config: ProjectConfig, engine: str, *, should_stop=None,
    language: str | None = None, model: str | None = None,
) -> LocalClassificationResult:
    """Classifies every pending window with a cloud engine."""
    result = LocalClassificationResult()
    model = model or cloud_model(engine, config.cloud_model)
    try:
        if not config.cloud_consent:
            raise CloudStopError("log.cloud.no_consent")
        _classify(conn, config, engine, model, result, should_stop, language)
    except CloudStopError as exc:
        if should_stop is not None and should_stop():
            return result  # paused while the service was being waited for
        record_event(conn, "classification", "error", exc.key, exc.params, language=language)
        raise CloudRunError(translate(language or DEFAULT_LANGUAGE, exc.key, **exc.params)) from None
    record_event(
        conn, "classification", "info", "log.cloud.summary",
        {
            "model": model, "windows": result.windows_processed, "items": result.items_generated,
            "high": result.high_confidence, "medium": result.medium_confidence, "low": result.low_confidence,
            "invalid": result.invalid_items,
        },
        language=language,
    )
    return result


def _classify(conn, config, engine, model, result, should_stop, language) -> None:
    jsonl_path = raw_items.path_in(config.output_folder)
    # Before the source lists the windows: both give windows back to the queue.
    requeue_fallback_windows(conn, jsonl_path)
    record_windows_without_lines(
        conn, "classification", requeue_windows_without_lines(conn, jsonl_path), language=language
    )
    if conn.execute("SELECT 1 FROM window WHERE status = ? LIMIT 1", (WINDOW_PENDING,)).fetchone() is None:
        return
    footers = repeated_footer_texts(conn)

    def split(pages):
        blank_items, to_read = split_blank_pages(pages, footers)
        structured_items, model_pages = planalto.split(to_read)
        return blank_items, structured_items, model_pages

    def ours(items):
        """The shared code signs as `local`; what this engine read is its own."""
        return [replace(item, engine=engine) if item.engine == ENGINE_LOCAL else item for item in items]

    record_event(conn, "classification", "info", "log.cloud.started", {"model": model}, language=language)
    with _open_source(conn, config, engine, model, lambda pages: split(pages)[2], language, should_stop) as source:

        def classify_window(window, pages, writer):
            blank_items, structured_items, model_pages = split(pages)
            result.blank_pages += sum(item.end_order - item.start_order + 1 for item in blank_items)
            result.windows_structured += 1 if structured_items else 0
            items: list[ClassifiedItem] = []
            if model_pages:
                try:
                    answer = source.answer(window["key"], model_pages, should_stop)
                except WindowUnread as exc:
                    result.windows_skipped += 1
                    if exc.quiet:
                        return None
                    params = {"window": window["key"], "error": str(exc)}
                    writer.add(lambda c: record_event(
                        c, "classification", "error", "log.cloud.window_unread", params,
                        language=language, commit=False,
                    ))
                    return None
                if answer is None:
                    return STOP_CLASSIFYING
                _log_rejection_warnings(conn, answer, window["key"], language=language, writer=writer)
                _log_window_notes(conn, answer, window["key"], language=language, writer=writer)
                items = answer.items
            return WindowItems(ours(blank_items + structured_items + items))

        classify_windows(
            conn, config, classify_window, result,
            invalid_item_event=lambda item, window_key, errors: (
                "log.local_engine.invalid_item",
                {"engine": item.engine, "window": window_key, "errors": "; ".join(errors)},
            ),
            coverage=("log.local_engine.coverage_filled", lambda pages: ours(_coverage_items(pages))),
            should_stop=should_stop, language=language,
        )
        ended = getattr(source, "ended", None)
        if ended is not None:
            raise ended
