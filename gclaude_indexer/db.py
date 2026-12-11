# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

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
import uuid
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

-- Duration of each step, to compare engines/models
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

-- A document that left the source folder. This is state, not a log:
-- `review.md` reports removals, and an event would vanish if the log were cleared.
CREATE TABLE IF NOT EXISTS removed_file (
    id            INTEGER PRIMARY KEY,
    relative_path TEXT NOT NULL,
    name          TEXT NOT NULL,
    removed_at    TEXT NOT NULL
);

-- The state the four artifacts describe, written when they are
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
    -- The file's passages are rowids first..last of `fulltext`,
    -- so removing it never scans the table (`fulltext.remove_file`).
    first_rowid INTEGER,
    last_rowid  INTEGER,
    -- The characters of the file's whole text, counted the first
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


def connect_read_only(db_path: Path, timeout: float = READER_TIMEOUT_SECONDS) -> sqlite3.Connection:
    """Opens the project database for reading only.

    The output folder is shared between computers, and only the one holding
    the project lock may write. `mode=ro` makes SQLite refuse every write and
    never create the file, so a screen that only shows figures cannot change
    a database another computer is working on. No pragma is set that would
    touch the file. The caller checks the file exists (`read_project`)."""
    from .paths import sqlite_readonly_uri

    conn = sqlite3.connect(sqlite_readonly_uri(Path(db_path)), uri=True, timeout=timeout)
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
    savepoint would commit.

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

    One commit per file fails two ways on a large collection in a Drive
    folder. Throughput: every commit is a disk round trip the whole step
    waits on. Robustness: a commit that meets a locked database raises, the
    step leaves its loop with the transaction still open, and the open
    transaction then locks every screen out.

    Each write is an `op(conn)` that only touches the database. It runs
    immediately, so reads on the same connection see it. Ops are kept until
    the batch commits, and that is what makes a locked database harmless:
    on `database is locked` the batch is rolled back and **every op is
    applied again** before the next commit. Never retry a bare `commit()`
    after a failed statement; that would commit half a batch.

    The batch commits after `max_items` ops or `max_seconds` since its first
    op, whichever comes first. The progress bar reads committed counts, so
    `max_seconds` is how stale it can get. 2 s and 500 ops: on a 400 MB
    database in Drive a commit takes seconds, and one per second leaves the
    screens' reads locked out ~40% of the time.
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


# The schema this program writes, kept in the file as `PRAGMA user_version`.
# Raise it whenever a version changes the schema in a way an older program
# must not write over. A database with a higher number was written by a
# newer program on the other computer: this one reads it and refuses to
# write (`SchemaTooNewError`), instead of "upgrading" it in silence.
# Databases from before 3.0 carry 0.
SCHEMA_VERSION = 1


class SchemaTooNewError(RuntimeError):
    """The database was written by a newer version of the program."""

    def __init__(self, found: int):
        super().__init__(f"database schema {found} is newer than this program's {SCHEMA_VERSION}")
        self.found = found


class DatabaseDamagedError(RuntimeError):
    """`PRAGMA quick_check` found a problem; nothing was migrated."""


def schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _integrity_problem(conn: sqlite3.Connection) -> str | None:
    """The first problem `PRAGMA quick_check` reports, or `None`."""
    row = conn.execute("PRAGMA quick_check(1)").fetchone()
    return None if row is None or row[0] == "ok" else str(row[0])


def init_schema(conn: sqlite3.Connection) -> None:
    """Creates section 4's tables and indexes, idempotent.

    Refuses a database newer than this program. One older than it is
    checked for damage once, before it is migrated: a half-synced file must
    not be altered on top of whatever is wrong with it."""
    found = schema_version(conn)
    if found > SCHEMA_VERSION:
        raise SchemaTooNewError(found)
    if found < SCHEMA_VERSION and conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
        problem = _integrity_problem(conn)
        if problem is not None:
            raise DatabaseDamagedError(problem)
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
    _ensure_project_uuid(conn)
    if found < SCHEMA_VERSION:
        conn.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION)}")
    conn.commit()


def new_project_uuid() -> str:
    return uuid.uuid4().hex


def _ensure_project_uuid(conn: sqlite3.Connection) -> None:
    """Adds `project.uuid` and gives each existing row one.

    The identity of a project across computers. The folder path differs per
    machine (another drive letter, a mirrored Drive) and the id in each
    machine's list is local, so neither can say "this is the same project".
    Written once, under the lock, and synced with the database itself."""
    existing_columns = {row[1] for row in conn.execute("PRAGMA table_info(project)").fetchall()}
    if "uuid" not in existing_columns:
        conn.execute("ALTER TABLE project ADD COLUMN uuid TEXT")
    for (row_id,) in conn.execute("SELECT id FROM project WHERE uuid IS NULL OR uuid = ''").fetchall():
        conn.execute("UPDATE project SET uuid = ? WHERE id = ?", (new_project_uuid(), row_id))


def _ensure_event_message_columns(conn: sqlite3.Connection) -> None:
    """Adds `event.message_key`/`event.message_params`:
    `record_event` stores a translation key plus its parameters (JSON)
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
    # Removing a document asks whether another one holds the same
    # bytes and which copies leaned on it (`invalidation._apply`), by
    # `file.sha256`. Without an index each removed document reads the whole
    # file table: a folder of a hundred thousand files taken out of the
    # collection is days of reading.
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
    """Adds `artifact_state.extra_hash`, what the three counts do not see
    (the path of a copy, the status of each file). A state stored without
    it keeps NULL and is not compared."""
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
    # See the column in `SCHEMA_SQL`. A file indexed again gets a new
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
    the files that failed before it can be found and flagged — from the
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
    """Creates `file_signature`: who signed a `.p7m`/`.p7s` file
    (ICP-Brasil), the holder's document number when the certificate carries
    it, the date of the signature and where it came from (`embedded`, or
    `detached:<name of the .p7s>`).

    A separate table, not columns in `file`: a file may have more than one
    signer, and a detached signature belongs to the sibling file, not to the
    `.p7s`. `ON DELETE CASCADE`: leaving the inventory takes the signature
    along. The certificate is never validated (no chain, no network): what
    is here is what the file declares."""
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
    """Creates `file.ocr_lang` and `file.language` (language per document).

    Two columns because they are two vocabularies, and mixing them in one
    would confuse the reader:

    - `ocr_lang`: the **OCR plan** in Tesseract models, what the file asked
      for (not what was used when one was missing): `"deu+eng"` for the
      whole file, or `"1-3:chi_sim|4-9:deu"` per group of pages
      (`ocr_detection.parse_plan`). The next conversion downloads what it
      asked for. `NULL`: no plan of its own (no OCR, or too little text to
      tell), and what applies is the majority of the group, that of the
      project and finally `config.ocr_language`, which becomes the last
      resort.
    - `language`: the **detected languages**, ISO 639 codes separated by
      commas, from the most present to the least (`"de,en"`), from the text
      (native or from the OCR sample) or from the speech (whisper, in audio
      and video).

    Projects created without them keep both `NULL` and work as they did.
    The scan and the update clear them when the file's content changes."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(file)").fetchall()}
    if "ocr_lang" not in columns:
        conn.execute("ALTER TABLE file ADD COLUMN ocr_lang TEXT")
    if "language" not in columns:
        conn.execute("ALTER TABLE file ADD COLUMN language TEXT")


def trigram_available(conn: sqlite3.Connection) -> bool:
    """Whether the database has the `fulltext_trigram` table (SQLite with
    the `trigram` tokenizer, 3.34 or newer)."""
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'fulltext_trigram'"
    ).fetchone() is not None


def _ensure_fulltext_trigram_table(conn: sqlite3.Connection) -> None:
    """Creates `fulltext_trigram`, the second table of the search.

    `fulltext` (`unicode61`) splits the text at the spaces. Chinese,
    Japanese, Korean and Thai have no space between words: a whole paragraph
    becomes one "word" and a search for a term inside it finds nothing. The
    passages in a script without spaces also go into this table, with the
    **same rowid** as in `fulltext` (the range in `fulltext_file` applies to
    both, and the text stays whole in `fulltext`), and the search queries
    both (`fulltext.search`).

    `trigram` exists since SQLite 3.34 (the installer's Python ships
    3.49). On an older SQLite the creation fails, the table does not exist
    and the search in scripts without spaces falls back to `LIKE` on
    `fulltext`, which is slower.

    A project that already had indexed passages gets the empty table and a
    marker in `fulltext_trigram_state`: the extraction step (or the search
    screen) copies the passages in scripts without spaces once
    (`fulltext.backfill_trigram`), never the opening of the project, which
    has to be fast."""
    if trigram_available(conn):
        return
    # `remove_diacritics` on `trigram` only exists since 3.45; before it, the
    # table without the option still works (Japanese and Chinese have no
    # accents).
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


# Goes up when what goes into `fulltext_trigram` changes (the filter of
# `fulltext.backfill_trigram` and the ranges of the scripts without spaces in
# `language_detect`). 1: the `GLOB` that had diverged from the indexing, and
# half-width hangul as a script without spaces.
TRIGRAM_FILTER_REVISION = 1


def _ensure_trigram_filter_revision(conn: sqlite3.Connection) -> None:
    """Rebuilds `fulltext_trigram` once when the filter has changed.

    A project that went through `backfill_trigram` with an older filter has
    an incomplete table (passages in Tibetan, hangul jamo, half-width
    katakana and others left out), and the marker `backfilled = 1` keeps the
    backfill from running again. The `filter_revision` column records which
    filter the table was built with; below the current revision, the marker
    goes back to 0 and the extraction step (or the search screen) rebuilds
    the table once (`fulltext.backfill_trigram`, which deletes and writes
    again). Opening the project only changes the marker, it never reads the
    passages. With no indexed passage there is nothing to rebuild."""
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(fulltext_trigram_state)").fetchall()}
    except sqlite3.Error:
        return
    if not columns:  # no trigram in this SQLite
        return
    if "filter_revision" not in columns:
        conn.execute("ALTER TABLE fulltext_trigram_state ADD COLUMN filter_revision INTEGER NOT NULL DEFAULT 0")
    row = conn.execute("SELECT filter_revision FROM fulltext_trigram_state WHERE id = 1").fetchone()
    if row is None or row[0] >= TRIGRAM_FILTER_REVISION:
        return
    if conn.execute("SELECT 1 FROM fulltext LIMIT 1").fetchone() is not None:
        conn.execute("UPDATE fulltext_trigram_state SET backfilled = 0 WHERE id = 1")
    conn.execute("UPDATE fulltext_trigram_state SET filter_revision = ? WHERE id = 1", (TRIGRAM_FILTER_REVISION,))
