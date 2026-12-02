# GClaude Indexer — document collection indexer
# Copyright (C) 2026  Alex Camacho Castilho
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option)
# any later version. See the LICENSE file for details.

"""SQLite connection and database schema (spec section 4).

Important (section 11.3): the database lives in a folder synced by Google
Drive. Always open with a rollback journal (`journal_mode=TRUNCATE`) and
`synchronous=FULL`; never WAL, whose auxiliary files do not survive the sync.

TRUNCATE, not DELETE: both are rollback journals with the same
crash safety, but DELETE creates and deletes `project.db-journal` on every
commit, and on a Google Drive folder each create/delete pair cost ~0.3 s —
measured 0.285 s per commit against 0.009 s with TRUNCATE on the same
folder. At one commit per file that was hours of a large conversion
spent only on the journal, and the file churn is what the Drive client
fights over. TRUNCATE leaves a zero-byte journal behind after each commit:
nothing for the sync to carry.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from .file_status import CONVERSION_SUCCEEDED, FAILED, in_params

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS project (
    id            INTEGER PRIMARY KEY,
    name          TEXT NOT NULL,
    subject       TEXT,
    source_folder TEXT NOT NULL,
    output_folder TEXT NOT NULL,
    config_json   TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS file (
    id            INTEGER PRIMARY KEY,
    relative_path TEXT NOT NULL UNIQUE,
    name          TEXT NOT NULL,
    extension     TEXT NOT NULL,
    size          INTEGER NOT NULL,
    sha256        TEXT NOT NULL,
    group_key     TEXT,
    page_count    INTEGER,
    needs_ocr     INTEGER NOT NULL DEFAULT 0,
    status        TEXT NOT NULL,
    error         TEXT
);

CREATE TABLE IF NOT EXISTS page (
    id            INTEGER PRIMARY KEY,
    file_id       INTEGER NOT NULL REFERENCES file(id),
    number        INTEGER NOT NULL,
    reference     TEXT NOT NULL,
    char_count    INTEGER NOT NULL,
    image_count   INTEGER NOT NULL,
    has_table     INTEGER NOT NULL,
    text          TEXT NOT NULL,
    UNIQUE (file_id, number)
);

CREATE TABLE IF NOT EXISTS window (
    id            INTEGER PRIMARY KEY,
    key           TEXT NOT NULL UNIQUE,
    group_key     TEXT NOT NULL,
    start_ref     TEXT NOT NULL,
    end_ref       TEXT NOT NULL,
    status        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS item (
    id            INTEGER PRIMARY KEY,
    group_key     TEXT NOT NULL,
    start_ref     TEXT NOT NULL,
    end_ref       TEXT NOT NULL,
    start_order   INTEGER NOT NULL,
    end_order     INTEGER NOT NULL,
    type          TEXT,
    date          TEXT,
    author        TEXT,
    summary       TEXT,
    has_table     INTEGER NOT NULL DEFAULT 0,
    has_image     INTEGER NOT NULL DEFAULT 0,
    engine        TEXT NOT NULL,
    confidence    TEXT NOT NULL,
    files         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event (
    id            INTEGER PRIMARY KEY,
    step          TEXT NOT NULL,
    level         TEXT NOT NULL,
    message       TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

-- Task 15 (Phase 13): duration of each step, to compare engines/models
-- by time too, not just by quality (`quality.py`). `parallelism` was not
-- in this table's original design, but without it two times measured in
-- different modes (e.g. "economical" vs "maximum") would look comparable
-- without being so — `compare_runs` uses this column to warn when the
-- mode changed between runs.
CREATE TABLE IF NOT EXISTS run (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    step          TEXT NOT NULL,
    engine        TEXT,
    model         TEXT,
    parallelism   TEXT,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    items         INTEGER NOT NULL DEFAULT 0,
    ok            INTEGER NOT NULL DEFAULT 0
);

-- Phase 17: a document that left the source folder. This is state, not a log:
-- `review.md` reports removals, and an event would vanish if the log were cleared.
CREATE TABLE IF NOT EXISTS removed_file (
    id            INTEGER PRIMARY KEY,
    relative_path TEXT NOT NULL,
    name          TEXT NOT NULL,
    removed_at    TEXT NOT NULL
);

-- Phase 18: the state the four artifacts describe, written when they are
-- generated. One row, always id 1.
--
-- Without it there is no way to tell a current report from one written
-- before the last classification finished, and the difference is invisible
-- to the eye: a collection gained three documents, the pipeline converted,
-- extracted and classified all of them, and `review.md` went on reporting
-- the previous thirteen files and 307 windows because generating the
-- reports is a separate step nobody had run yet. Comparing counts is exact
-- and costs three `COUNT(*)`; comparing the files' modification times would
-- not work here, since the output folder is synced by Google Drive and the
-- client rewrites timestamps on files whose bytes never changed (the same
-- trap `update_plan.py` documents for detection).
CREATE TABLE IF NOT EXISTS artifact_state (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    generated_at  TEXT NOT NULL,
    files         INTEGER NOT NULL,
    windows_done  INTEGER NOT NULL,
    items         INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_file_status ON file(status);
CREATE INDEX IF NOT EXISTS idx_page_file_id ON page(file_id);
CREATE INDEX IF NOT EXISTS idx_item_group_key_order ON item(group_key, start_order);

-- Full-text search (`fulltext.py`): the whole text of every file, untruncated,
-- in passages that know where they are. Accents are folded, so "vigencia"
-- finds "vigência".
CREATE VIRTUAL TABLE IF NOT EXISTS fulltext USING fts5(
    text,
    file_id UNINDEXED,
    locator UNINDEXED,
    line UNINDEXED,
    tokenize = 'unicode61 remove_diacritics 2'
);
CREATE TABLE IF NOT EXISTS fulltext_file (
    file_id     INTEGER PRIMARY KEY,
    -- 1.5.9: the file's passages are rowids first..last of `fulltext`,
    -- so removing it never scans the table (`fulltext.remove_file`).
    first_rowid INTEGER,
    last_rowid  INTEGER,
    -- 2.1.9: the characters of the file's whole text, counted the first
    -- time the reading parts read it (`reading_parts.plan_entries`), so the
    -- next generations decide without reading the text. NULL = not counted.
    text_chars  INTEGER
);
-- The Execution screen counts windows by status every two seconds, and
-- review.md lists the error events: both scanned the whole table.
CREATE INDEX IF NOT EXISTS idx_window_status ON window(status);
CREATE INDEX IF NOT EXISTS idx_event_level ON event(level);
"""


# `file.error` keeps the start of the message (the end, for a tool's
# stderr): enough to tell the cause, never a whole document.
ERROR_MESSAGE_CHAR_LIMIT = 500
WRITER_TIMEOUT_SECONDS = 30.0
# The Execution screen polls every two seconds. A poll that waits 30 s for a
# busy database ties up a server thread and shows nothing; one that gives up
# after a few seconds keeps the last picture on screen and tries again.
READER_TIMEOUT_SECONDS = 5.0


def connect(db_path: Path, timeout: float = WRITER_TIMEOUT_SECONDS) -> sqlite3.Connection:
    """Opens the project database connection with the pragmas that are safe for Drive."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # High timeout for the steps (sqlite3's default is 5s): the folder is
    # synced by Google Drive, whose client can briefly hold a file during
    # sync. The screens' polls pass `READER_TIMEOUT_SECONDS` instead.
    conn = sqlite3.connect(str(db_path), timeout=timeout)
    conn.execute("PRAGMA journal_mode=TRUNCATE")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.row_factory = sqlite3.Row
    return conn


def isolated_write(conn: sqlite3.Connection, fn, *, immediate: bool = False):
    """Runs `fn(conn)` inside a SAVEPOINT of the current transaction and
    returns `(value, None)`, or `(None, exc)` when `fn` raised something
    that is not an SQLite error — with only `fn`'s writes undone, and the
    rest of the batch intact.

    For operations that read a file while they write (`MessagePages`,
    `MessagePassages` open the intermediate only when iterated): a file
    that vanishes in the middle must cost that file, not the batch. SQLite
    errors go on to the caller, whose `BatchWriter` replays or discards
    the whole transaction. The transaction is opened first (`BEGIN`, or
    `BEGIN IMMEDIATE` with `immediate`) because releasing an outermost
    savepoint would commit (2.1.6).

    The savepoint name is a fixed literal: SQLite targets the innermost
    savepoint of a name, so nested or successive calls stay correct, and
    no text is ever built into the SQL."""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    conn.execute("SAVEPOINT isolated_write")
    try:
        value = fn(conn)
    except sqlite3.Error:
        raise
    except Exception as exc:  # noqa: BLE001 - handed back to the caller
        conn.execute("ROLLBACK TO isolated_write")
        conn.execute("RELEASE isolated_write")
        return None, exc
    conn.execute("RELEASE isolated_write")
    return value, None


def is_lock_error(exc: BaseException) -> bool:
    """`database is locked` / `database is busy`: another connection holds
    the file. Worth waiting for, unlike every other database error."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    text = str(exc).lower()
    return "locked" in text or "busy" in text


# How long a step keeps retrying one batch while the database stays locked
# before it gives up with an error. Long on purpose: the lock is someone
# else's (a screen reading, the Drive client syncing) and always ends.
LOCK_RETRY_SECONDS = 600.0


class BatchWriter:
    """Groups a step's writes into one transaction per batch.

    One commit per file was the 1.5.4 pattern, and it failed two ways on a
    large collection in a Drive folder. Throughput: every commit is a disk
    round trip the whole step waits on. Robustness: a commit that met a
    locked database raised, the step left its loop with the transaction
    still open, and the open transaction then locked every screen out.

    Each write is an `op(conn)` that only touches the database. It runs
    immediately, so reads on the same connection see it. Ops are kept until
    the batch commits, and that is what makes a locked database harmless:
    on `database is locked` the batch is rolled back and **every op is
    applied again** before the next commit. Never retry a bare `commit()`
    after a failed statement; that would commit half a batch.

    The batch commits after `max_items` ops or `max_seconds` since its first
    op, whichever comes first. The progress bar reads committed counts, so
    `max_seconds` is how stale it can get. 1.5.9: 2 s and 500 ops (were
    1 s and 200): on a 400 MB database in Drive a commit takes seconds, and
    one per second left the screens' reads locked out ~40% of the time.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        max_items: int = 500,
        max_seconds: float = 2.0,
        retry_seconds: float = LOCK_RETRY_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.conn = conn
        self._max_items = max_items
        self._max_seconds = max_seconds
        self._retry_seconds = retry_seconds
        self._sleep = sleep
        self._clock = clock
        self._ops: list[Callable[[sqlite3.Connection], object]] = []
        self._first_at: float | None = None

    @property
    def pending(self) -> int:
        return len(self._ops)

    def add(self, op: Callable[[sqlite3.Connection], object]) -> None:
        self._ops.append(op)
        if self._first_at is None:
            self._first_at = self._clock()
        try:
            op(self.conn)
        except sqlite3.OperationalError as exc:
            if not is_lock_error(exc):
                raise
            self._replay_until_committed()
            return
        self.flush_if_due()

    def flush_if_due(self) -> None:
        if not self._ops:
            return
        if len(self._ops) >= self._max_items or self._clock() - self._first_at >= self._max_seconds:
            self.flush()

    def flush(self) -> None:
        if not self._ops:
            return
        try:
            self.conn.commit()
        except sqlite3.OperationalError as exc:
            if not is_lock_error(exc):
                raise
            self._replay_until_committed()
            return
        self._reset()

    def run_own_transaction(self, fn: Callable[[sqlite3.Connection], object]) -> object:
        """`fn(conn)` for work that opens and commits its own transaction
        (the scan's net, `invalidation.discard_changed_file`), with the same
        patience as a batch: the pending batch is committed first, and a
        `database is locked` makes it wait and try again until
        `retry_seconds`, instead of aborting the step. `fn` must leave
        nothing behind when it raises (it rolls back), so trying it again is
        safe."""
        self.flush()
        deadline = self._clock() + self._retry_seconds
        delay = 0.25
        while True:
            try:
                return fn(self.conn)
            except sqlite3.OperationalError as exc:
                if not is_lock_error(exc) or self._clock() >= deadline:
                    raise
                try:
                    self.conn.rollback()
                except sqlite3.Error:
                    pass
                self._sleep(delay)
                delay = min(delay * 2, 5.0)

    def discard(self) -> None:
        """Rolls back whatever is pending. Safe to lose: a step only marks
        work done inside its ops, so the next run redoes it."""
        try:
            self.conn.rollback()
        finally:
            self._reset()

    def _reset(self) -> None:
        self._ops = []
        self._first_at = None

    def _replay_until_committed(self) -> None:
        deadline = self._clock() + self._retry_seconds
        delay = 0.25
        while True:
            # Releases our own locks too: a commit that failed on a busy
            # database keeps a PENDING lock, which shuts out new readers.
            self.conn.rollback()
            self._sleep(delay)
            try:
                for op in self._ops:
                    op(self.conn)
                self.conn.commit()
            except sqlite3.OperationalError as exc:
                if not is_lock_error(exc) or self._clock() >= deadline:
                    self.discard()
                    raise
                delay = min(delay * 2, 5.0)
                continue
            self._reset()
            return


def init_schema(conn: sqlite3.Connection) -> None:
    """Creates section 4's tables and indexes, idempotent."""
    conn.executescript(SCHEMA_SQL)
    _ensure_event_message_columns(conn)
    _ensure_file_mtime_column(conn)
    _ensure_file_ocr_failed_column(conn)
    _ensure_file_group_key_index(conn)
    _ensure_window_group_key_index(conn)
    _ensure_fulltext_file_range_columns(conn)
    _ensure_file_ocr_failed_index(conn)
    _ensure_file_signature_table(conn)
    _ensure_file_language_columns(conn)
    _ensure_fulltext_trigram_table(conn)
    _ensure_trigram_filter_revision(conn)
    _ensure_artifact_state_extra_hash(conn)
    conn.commit()


def _ensure_event_message_columns(conn: sqlite3.Connection) -> None:
    """Adds `event.message_key`/`event.message_params`:
    `record_event` now stores a translation key plus its parameters (JSON)
    alongside the already-rendered `message`, so a later read can
    retranslate an event into a different language — see `events.py`.

    `CREATE TABLE IF NOT EXISTS` above only creates the table the first
    time; it never adds a column to one that already exists, so a plain
    `ALTER TABLE` is needed here too. Guarded by `PRAGMA table_info`
    instead of try/except so calling `init_schema` twice — which happens
    routinely, see `project.load_project` — never raises "duplicate column
    name"."""
    existing_columns = {row[1] for row in conn.execute("PRAGMA table_info(event)").fetchall()}
    if "message_key" not in existing_columns:
        conn.execute("ALTER TABLE event ADD COLUMN message_key TEXT")
    if "message_params" not in existing_columns:
        conn.execute("ALTER TABLE event ADD COLUMN message_params TEXT")


def _ensure_file_mtime_column(conn: sqlite3.Connection) -> None:
    """Adds `file.mtime`: the update plan compares size and
    modification time before hashing, so opening a project does not read
    every byte of a Drive-synced collection. Same guard as
    `_ensure_event_message_columns` — `CREATE TABLE IF NOT EXISTS` never
    adds a column to a table that already exists, and `init_schema` runs
    on every project load."""
    existing_columns = {row[1] for row in conn.execute("PRAGMA table_info(file)").fetchall()}
    if "mtime" not in existing_columns:
        conn.execute("ALTER TABLE file ADD COLUMN mtime REAL")


def _ensure_file_group_key_index(conn: sqlite3.Connection) -> None:
    """The windows step and every classification engine read a
    group's pages by `file.group_key`; without an index each read scanned
    the whole file table (over a hundred thousand rows in a large
    collection). Guarded
    by column, like the migrations above: a table older than `group_key`
    has nothing to index."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(file)").fetchall()}
    if "group_key" in columns:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_file_group_key ON file(group_key)")
    # 2.1.10: removing a document asks whether another one holds the same
    # bytes and which copies leaned on it (`invalidation._apply`), by
    # `file.sha256`. Without an index each removed document read the whole
    # file table: a folder of a hundred thousand files taken out of the
    # collection was days of reading.
    if "sha256" in columns:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_file_sha256 ON file(sha256)")
    # And each removal replaces its own line of `removed_file`, found by
    # path: the same whole-table read, on a table that grows with every
    # document removed.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'removed_file'").fetchone():
        conn.execute("CREATE INDEX IF NOT EXISTS idx_removed_file_path ON removed_file(relative_path)")


def _ensure_window_group_key_index(conn: sqlite3.Connection) -> None:
    """The windows step, the update plan and the invalidation read a group's
    windows by `window.group_key`, one query per group; without an index
    each one scanned the whole window table. Guarded by column, like
    `_ensure_file_group_key_index`."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(window)").fetchall()}
    if "group_key" in columns:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_window_group_key ON window(group_key)")


def _ensure_artifact_state_extra_hash(conn: sqlite3.Connection) -> None:
    """2.1.7: `artifact_state.extra_hash`, o que as três contagens não
    veem (o caminho de uma cópia, a situação de cada arquivo). Estado
    gravado antes fica com NULL e não é comparado."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(artifact_state)").fetchall()}
    if columns and "extra_hash" not in columns:
        conn.execute("ALTER TABLE artifact_state ADD COLUMN extra_hash TEXT")


def _ensure_fulltext_file_range_columns(conn: sqlite3.Connection) -> None:
    """Adds `fulltext_file.first_rowid`/`last_rowid`. Files indexed
    before keep NULL and are removed the old, slower way."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(fulltext_file)").fetchall()}
    if columns and "first_rowid" not in columns:
        conn.execute("ALTER TABLE fulltext_file ADD COLUMN first_rowid INTEGER")
    if columns and "last_rowid" not in columns:
        conn.execute("ALTER TABLE fulltext_file ADD COLUMN last_rowid INTEGER")
    # 2.1.9: see the column in `SCHEMA_SQL`. A file indexed again gets a new
    # row (`fulltext._store_passages`), so the count never outlives its text.
    if columns and "text_chars" not in columns:
        conn.execute("ALTER TABLE fulltext_file ADD COLUMN text_chars INTEGER")


def _ensure_file_ocr_failed_index(conn: sqlite3.Connection) -> None:
    """The steps table counts the files waiting for an OCR retry
    every two seconds (`conversion.ocr_retry_count`); without an index that
    read the whole file table. Partial: only the few flagged rows."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(file)").fetchall()}
    if "ocr_failed" in columns:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_ocr_failed ON file(ocr_failed) WHERE ocr_failed = 1"
        )


def _ensure_file_ocr_failed_column(conn: sqlite3.Connection) -> None:
    """Adds `file.ocr_failed`: set when `ocrmypdf` failed on the
    file, so the next conversion tries it again
    (`conversion.requeue_ocr_failures`).

    The column is added once per database, and that is also the one moment
    the files that failed before 1.5.7 can be found and flagged — from the
    two traces older versions left:
    - a whole-file failure kept the message in `file.error`, always
      starting with "ocrmypdf falhou" (the wording since the first release);
    - a file with native text whose scanned pages failed stayed 'converted'
      with no error, and only a `log.conversion.ocr_pages_failed` event
      names it. Event parameters carry the name, not the path, so a
      same-named PDF may be flagged too; it costs one more conversion of
      that file, nothing else.
    Doing it here, inside the guard, keeps it a one-time recovery: running
    it on every load would flag the same files again from the old events."""
    existing_columns = {row[1] for row in conn.execute("PRAGMA table_info(file)").fetchall()}
    if "ocr_failed" in existing_columns:
        return
    conn.execute("ALTER TABLE file ADD COLUMN ocr_failed INTEGER NOT NULL DEFAULT 0")
    if not {"name", "extension", "error"} <= existing_columns:
        return  # a table older than any OCR failure: nothing to recover
    conn.execute(
        "UPDATE file SET ocr_failed = 1 WHERE status = ? AND error LIKE 'ocrmypdf falhou%'", (FAILED,)
    )
    names: set[str] = set()
    for (params,) in conn.execute(
        "SELECT message_params FROM event WHERE message_key = 'log.conversion.ocr_pages_failed'"
    ).fetchall():
        try:
            name = json.loads(params or "{}").get("name")
        except (ValueError, AttributeError):
            continue
        if isinstance(name, str) and name:
            names.add(name)
    marks, succeeded = in_params(CONVERSION_SUCCEEDED)
    for name in names:
        conn.execute(
            "UPDATE file SET ocr_failed = 1 WHERE name = ? AND extension = 'pdf'"
            f" AND status IN ({marks})",
            (name, *succeeded),
        )


def _ensure_file_signature_table(conn: sqlite3.Connection) -> None:
    """Cria `file_signature`: quem assinou um arquivo `.p7m`/`.p7s`
    (ICP-Brasil), o documento do titular quando o certificado traz, a data
    da assinatura e de onde veio (`embedded`, ou `detached:<nome do .p7s>`).

    Uma tabela à parte, não colunas em `file`: um arquivo pode ter mais de um
    signatário, e a assinatura destacada pertence ao arquivo irmão, não ao
    `.p7s`. `ON DELETE CASCADE`: sair do inventário leva a assinatura junto.
    O certificado nunca é validado (nada de cadeia, nada de rede): o que está
    aqui é o que o arquivo declara."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS file_signature (
            file_id         INTEGER NOT NULL REFERENCES file(id) ON DELETE CASCADE,
            signer          TEXT,
            holder_document TEXT,
            signed_at       TEXT,
            source          TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_file_signature_file_id ON file_signature(file_id)")


def _ensure_file_language_columns(conn: sqlite3.Connection) -> None:
    """Cria `file.ocr_lang` e `file.language` (2.0.0, idioma por documento).

    Duas colunas porque são dois vocabulários, e misturá-los numa só
    confundiria quem lê:

    - `ocr_lang`: o **plano do OCR** em modelos do Tesseract, o que o
      arquivo pediu (não o que foi usado quando faltou algum): `"deu+eng"`
      para o arquivo todo, ou `"1-3:chi_sim|4-9:deu"` por grupo de páginas
      (`ocr_detection.parse_plan`). A conversão seguinte baixa o que ele
      pediu. `NULL`: sem plano próprio (sem OCR, ou pouco texto para dizer),
      e vale a maioria do grupo, a do projeto e por fim
      `config.ocr_language`, que vira o último recurso.
    - `language`: os **idiomas detectados**, códigos ISO 639 separados por
      vírgula, do mais presente ao menos (`"de,en"`), do texto (nativo ou da
      amostra do OCR) ou da fala (whisper, em áudio e vídeo).

    Projetos antigos ficam com as duas `NULL` e continuam como antes. A
    varredura e a atualização as zeram quando o conteúdo do arquivo muda."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(file)").fetchall()}
    if "ocr_lang" not in columns:
        conn.execute("ALTER TABLE file ADD COLUMN ocr_lang TEXT")
    if "language" not in columns:
        conn.execute("ALTER TABLE file ADD COLUMN language TEXT")


def trigram_available(conn: sqlite3.Connection) -> bool:
    """Se o banco tem a tabela `fulltext_trigram` (SQLite com o tokenizador
    `trigram`, 3.34 ou mais novo)."""
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'fulltext_trigram'"
    ).fetchone() is not None


def _ensure_fulltext_trigram_table(conn: sqlite3.Connection) -> None:
    """Cria `fulltext_trigram`, a segunda tabela da busca (2.0.0).

    A `fulltext` (`unicode61`) parte o texto nos espaços. Chinês, japonês,
    coreano e tailandês não têm espaço entre as palavras: um parágrafo
    inteiro vira uma "palavra" e a busca por um termo dentro dele não acha
    nada. Os trechos de escrita sem espaço vão também para esta tabela, com o
    **mesmo rowid** da `fulltext` (a faixa de `fulltext_file` vale para as
    duas, e o texto continua inteiro na `fulltext`), e a busca consulta as
    duas (`fulltext.search`).

    O `trigram` existe desde o SQLite 3.34 (o Python 3.12 do instalador traz
    o 3.49). Num SQLite mais velho a criação falha, a tabela não existe e a
    busca em escritas sem espaço cai para `LIKE` na `fulltext`, mais lenta.

    Um projeto que já tinha trechos indexados recebe a tabela vazia e um
    marcador em `fulltext_trigram_state`: a etapa de extração (ou a tela de
    busca) copia os trechos de escrita sem espaço uma vez
    (`fulltext.backfill_trigram`), nunca a abertura do projeto, que tem de
    ser rápida."""
    if trigram_available(conn):
        return
    # `remove_diacritics` no `trigram` só existe desde o 3.45; antes dele, a
    # tabela sem a opção ainda serve (o japonês e o chinês não têm acento).
    for options in ("trigram remove_diacritics 1", "trigram"):
        try:
            conn.execute(f"CREATE VIRTUAL TABLE fulltext_trigram USING fts5(text, tokenize = '{options}')")
            break
        except sqlite3.OperationalError:
            continue
    else:
        return
    conn.execute(
        "CREATE TABLE IF NOT EXISTS fulltext_trigram_state ("
        " id INTEGER PRIMARY KEY CHECK (id = 1), backfilled INTEGER NOT NULL)"
    )
    has_passages = conn.execute("SELECT 1 FROM fulltext LIMIT 1").fetchone() is not None
    conn.execute(
        "INSERT OR REPLACE INTO fulltext_trigram_state (id, backfilled) VALUES (1, ?)", (0 if has_passages else 1,)
    )


# Sobe quando muda o que vai para a `fulltext_trigram` (o filtro do
# `fulltext.backfill_trigram` e as faixas das escritas sem espaço de
# `language_detect`). 1: o `GLOB` que tinha divergido da indexação (8072f88)
# e o hangul de meia largura como escrita sem espaço.
TRIGRAM_FILTER_REVISION = 1


def _ensure_trigram_filter_revision(conn: sqlite3.Connection) -> None:
    """Reconstrói a `fulltext_trigram` uma vez quando o filtro mudou.

    Um projeto que passou pelo `backfill_trigram` com o filtro antigo ficou
    com a tabela incompleta (trechos de tibetano, hangul jamo, katakana de
    meia largura e outros de fora), e o marcador `backfilled = 1` impede que
    o backfill rode de novo. A coluna `filter_revision` guarda com que
    filtro a tabela foi feita; abaixo da revisão atual, o marcador volta a 0
    e a etapa de extração (ou a tela de busca) refaz a tabela uma vez
    (`fulltext.backfill_trigram`, que apaga e regrava). A abertura só muda o
    marcador, nunca lê os trechos. Sem trecho indexado não há o que refazer."""
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(fulltext_trigram_state)").fetchall()}
    except sqlite3.Error:
        return
    if not columns:  # sem trigram neste SQLite
        return
    if "filter_revision" not in columns:
        conn.execute("ALTER TABLE fulltext_trigram_state ADD COLUMN filter_revision INTEGER NOT NULL DEFAULT 0")
    row = conn.execute("SELECT filter_revision FROM fulltext_trigram_state WHERE id = 1").fetchone()
    if row is None or row[0] >= TRIGRAM_FILTER_REVISION:
        return
    if conn.execute("SELECT 1 FROM fulltext LIMIT 1").fetchone() is not None:
        conn.execute("UPDATE fulltext_trigram_state SET backfilled = 0 WHERE id = 1")
    conn.execute("UPDATE fulltext_trigram_state SET filter_revision = ? WHERE id = 1", (TRIGRAM_FILTER_REVISION,))
