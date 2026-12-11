# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Project creation: output folder, database and row in `project` (spec sections 4 and 6)."""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from .config import (
    ConfigError, ProjectConfig, config_data_to_json, config_to_json, extra_rules_errors, load_config,
    unknown_fields_of,
)
from .db import (
    READER_TIMEOUT_SECONDS, SCHEMA_VERSION, WRITER_TIMEOUT_SECONDS, SchemaTooNewError, connect,
    connect_read_only, init_schema, new_project_uuid, schema_version,
)
from .engine_names import ENGINE_AUTOMATIC, ENGINE_CLAUDE_CODE, ENGINE_RULES
from .events import record_event
from .paths import PROJECT_DB_NAME, folder_spelling_key, sqlite_readonly_uri
from .windows_prep import mark_answered_windows



@dataclass
class ProjectSummary:
    """What is inside a `project.db`, read without touching it.

    The output folder *is* the project: the database in it holds the
    configuration, every file scanned, every page extracted and every item
    classified. Nothing else is needed to identify a project — which is why
    reopening one on a new machine is a matter of reading this folder, not
    of recreating anything.
    """

    output_folder: str
    name: str
    subject: str
    source_folder: str
    created_at: str
    files: int
    pages: int
    items: int
    # How many rows the `project` table holds. More than one means the
    # database went through the defect described in `load_project` below.
    config_rows: int = 1
    # The project's identity across computers; "" in a database that has none
    # yet (written by an older version).
    uuid: str = ""


def source_seen_here(stored_source: str, stored_output: str, opened_output: str | Path) -> str:
    """The source folder as this computer reaches it.

    The database is shared by two computers through Google Drive, and each
    may mount the Drive somewhere else (`G:\\Meu Drive` on one,
    `C:\\Users\\...\\Meu Drive (account)` on the other). The stored
    output and source folders are a pair written by one computer. When this
    computer opens the project through another path and the stored source
    is not here, the source is looked for at the same place relative to the
    output. That is accepted only when it exists and stays inside the same
    "My Drive" as the opened output: `..` climbing out of the Drive would
    point at an unrelated folder that happens to have the same name.

    Nothing is written: opening a project must not replace the pair the
    other computer wrote, or each would overwrite the other on every open."""
    opened = str(opened_output)
    if not stored_source or not stored_output:
        return stored_source
    if folder_spelling_key(stored_output) == folder_spelling_key(opened):
        return stored_source
    try:
        if Path(stored_source).is_dir():
            return stored_source
        relative = os.path.relpath(os.path.normpath(stored_source), os.path.normpath(stored_output))
        candidate = Path(os.path.normpath(os.path.join(opened, relative)))
        if not candidate.is_dir():
            return stored_source
    except (OSError, ValueError):
        # ValueError: the pair was on two drives, nothing relative exists.
        return stored_source
    from . import drive_catalog
    from .paths import folder_key

    for root in drive_catalog.my_drive_folders():
        prefix = folder_key(root).rstrip("\\/") + os.sep
        if folder_key(opened).startswith(prefix) and folder_key(candidate).startswith(prefix):
            return str(candidate)
    return stored_source


def describe_project(output_folder: str | Path) -> ProjectSummary | None:
    """Reads the project in `output_folder`, or `None` if there is not one.

    **Opens the database read-only and creates nothing.** This is called to
    answer "is there already a project here?", including from the New
    project form, and a check that answers by creating an empty database in
    the folder it was asked about would be worse than no check at all.

    Never raises: a folder that does not exist, a file that is not a
    database, a database from a future version — all of them are "no
    project here", which is exactly what the caller needs to know.
    """
    path = Path(output_folder) / PROJECT_DB_NAME
    try:
        if not path.is_file():
            return None
    except OSError:
        return None

    try:
        # `mode=ro` through a URI: SQLite then refuses to create or modify
        # anything, so this cannot be the call that brings a stray database
        # into existence.
        conn = sqlite3.connect(sqlite_readonly_uri(path), uri=True, timeout=10)
    except sqlite3.Error:
        return None

    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT name, subject, source_folder, output_folder, created_at FROM project ORDER BY id LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        config_rows = conn.execute("SELECT COUNT(*) FROM project").fetchone()[0]
        return ProjectSummary(
            output_folder=str(output_folder),
            name=row["name"] or "",
            subject=row["subject"] or "",
            source_folder=source_seen_here(row["source_folder"] or "", row["output_folder"] or "", output_folder),
            created_at=row["created_at"] or "",
            files=_count(conn, "file"),
            pages=_count(conn, "page"),
            items=_count(conn, "item"),
            config_rows=config_rows,
            uuid=project_uuid(conn),
        )
    except (sqlite3.Error, KeyError, IndexError):
        return None
    finally:
        conn.close()


def _count(conn: sqlite3.Connection, table: str) -> int:
    """Row count, or 0 when the table is not there.

    A database written by an older version may predate a table this one
    knows about; a missing count is a zero, not a failure to read the
    project.
    """
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    except sqlite3.Error:
        return 0


def _record_once(conn: sqlite3.Connection, key: str, params: dict) -> None:
    """Records a warning at most once per project database.

    `load_project` runs on every request — the Execution screen alone calls
    it four times every two seconds through its polling fragments. A
    condition of the database itself, as opposed to something that just
    happened, has to be reported once and not turned into a wall of
    identical lines that buries the run's real log.
    """
    try:
        already = conn.execute(
            "SELECT 1 FROM event WHERE message_key = ? LIMIT 1", (key,)
        ).fetchone()
    except sqlite3.Error:
        return
    if already:
        return
    record_event(conn, "diagnostics", "warning", key, params)


def create_project(config: ProjectConfig) -> tuple[sqlite3.Connection, int]:
    """Creates the output folder (if needed), the database and the `project` row.

    Returns the open connection and the id of the created project. Closing
    the connection when done is the caller's responsibility.
    """
    output_folder = Path(config.output_folder)
    output_folder.mkdir(parents=True, exist_ok=True)

    conn = connect(output_folder / PROJECT_DB_NAME)
    init_schema(conn)

    created_at = datetime.now().isoformat(timespec="seconds")
    cursor = conn.execute(
        """
        INSERT INTO project (name, subject, source_folder, output_folder, config_json, created_at, uuid)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            config.name,
            config.subject,
            config.source_folder,
            config.output_folder,
            config_to_json(config),
            created_at,
            new_project_uuid(),
        ),
    )
    conn.commit()

    return conn, cursor.lastrowid


def project_uuid(conn: sqlite3.Connection) -> str:
    """The project's identity across computers (`db._ensure_project_uuid`),
    or "" in a database no version with identifiers has opened for writing
    yet."""
    try:
        row = conn.execute("SELECT uuid FROM project ORDER BY id LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        return ""
    return (row[0] or "") if row is not None else ""


# Databases `init_schema` already brought up to date in this process, with
# the identity they had right after it. `load_project` runs on every request
# (the Execution screen's polls reopen the project every two seconds while a
# step writes), and `init_schema` is some thirty statements and a commit on
# a database that is usually on Google Drive.
_SCHEMA_DONE: dict[str, tuple] = {}


def _schema_identity(conn: sqlite3.Connection, db_path: Path) -> tuple:
    """The file (its id and creation time: a database replaced on disk, by
    a restore or by Drive, is another file), its `schema_version`, which
    SQLite bumps on any change of schema by this process or any other, and
    a fingerprint of the schema itself, for a database written over the
    same file whose counter happens to match."""
    info = os.stat(db_path)
    version = conn.execute("PRAGMA schema_version").fetchone()[0]
    objects, length = conn.execute("SELECT COUNT(*), SUM(LENGTH(sql)) FROM sqlite_master").fetchone()
    # `user_version` too: it says which program last migrated the file, and
    # changing it alone does not move SQLite's own counter.
    return (info.st_ino, getattr(info, "st_birthtime_ns", None), version, objects, length, schema_version(conn))


def _ensure_schema(conn: sqlite3.Connection, db_path: Path) -> None:
    """`init_schema`, skipped when this same file already went through it
    and its schema has not changed since."""
    key = os.path.normcase(os.path.abspath(db_path))
    try:
        current = _schema_identity(conn, db_path)
    except OSError:
        current = None
    if current is not None and _SCHEMA_DONE.get(key) == current:
        return
    init_schema(conn)
    try:
        _SCHEMA_DONE[key] = _schema_identity(conn, db_path)
    except OSError:
        _SCHEMA_DONE.pop(key, None)


def read_project(
    output_folder: Path | str, timeout: float = READER_TIMEOUT_SECONDS
) -> tuple[ProjectConfig, sqlite3.Connection]:
    """`load_project` for whoever only reads: the same `(config, conn)`, with
    a connection that cannot write and a call that changes nothing on disk.

    Use it wherever this machine may not hold the project lock: the Projects
    screen, the search command, the members of a set, and the checks that
    come before the lock is taken. What `load_project` would save back is
    applied to the returned configuration only: a retired engine name is
    converted, and `output_folder` is the folder actually opened. The schema
    is not upgraded, so a table a newer version added may be missing; the
    caller treats that as "nothing there yet"."""
    db_path = Path(output_folder) / PROJECT_DB_NAME
    if not db_path.is_file():
        raise FileNotFoundError(f"project.db not found in {output_folder}")
    conn = connect_read_only(db_path, timeout=timeout)
    try:
        rows = conn.execute("SELECT id, config_json FROM project ORDER BY id").fetchall()
        if not rows:
            raise ValueError(f"no project found in {output_folder}")
        # The first row: see the note in `load_project`.
        data = json.loads(rows[0]["config_json"])
        if data.get("classification_engine") == "openrouter":
            data["classification_engine"] = ENGINE_RULES
        elif data.get("classification_engine") == ENGINE_CLAUDE_CODE:
            data["classification_engine"] = ENGINE_AUTOMATIC
        config = load_config(data)
    except BaseException:
        conn.close()
        raise
    _see_from_here(config, output_folder)
    return config, conn


def _see_from_here(config: ProjectConfig, output_folder) -> None:
    """Replaces the stored folders by the ones this computer uses, in
    memory only (`source_seen_here`)."""
    opened = str(Path(output_folder))
    config.source_folder = source_seen_here(config.source_folder, config.output_folder, opened)
    config.output_folder = opened


def load_project(
    output_folder: Path, timeout: float = WRITER_TIMEOUT_SECONDS
) -> tuple[ProjectConfig, sqlite3.Connection]:
    """Reopens an existing project from its output folder: reads the config
    stored in `project.config_json` and rebuilds `ProjectConfig` (revalidating
    — see section 11.4, incomplete-sync or different-machine warning).

    `timeout`: how long to wait for a locked database. The screens' polls pass
    `READER_TIMEOUT_SECONDS`; see `db.py`."""
    db_path = Path(output_folder) / PROJECT_DB_NAME
    # No database, no project: `connect` would create an empty `project.db`
    # in the folder asked for. With the folder move, the catalog's path can
    # be without the database, for a moment or after a crash, and an empty
    # database left there would keep the recovery from putting the real one
    # back (it never overwrites).
    if not db_path.is_file():
        raise FileNotFoundError(f"project.db não encontrado em {output_folder}")
    conn = connect(db_path, timeout=timeout)
    # Projects created before a new table existed (here, `execucao`) only
    # get it if `init_schema` also runs on reopen, not only on create. Once
    # per database in this process, though: see `_ensure_schema`.
    try:
        # Asked on every open, outside `_ensure_schema`'s cache: the other
        # computer may have upgraded the file since this process last looked.
        if schema_version(conn) > SCHEMA_VERSION:
            raise SchemaTooNewError(schema_version(conn))
        _ensure_schema(conn, db_path)
        rows = conn.execute("SELECT id, config_json FROM project ORDER BY id").fetchall()
    except (sqlite3.Error, RuntimeError):
        # A locked database must not leave a half-open connection behind
        # holding a lock of its own.
        conn.close()
        raise

    # `ORDER BY id` — the *first* row, which is the project as it was
    # created. Never `ORDER BY id DESC`, the last row.
    #
    # A database can hold more than one row. An older version accepted
    # "New project" pointing at an output folder that already held a
    # project, in silence: `create_project` INSERTed a second row. The
    # scanned files, pages and items all survive that, so it looks like it
    # worked, but reading the last row would replace the saved
    # configuration with whatever the form happened to contain. Structural
    # values would go with it: a project whose windows were built at 8
    # pages each would carry on at 16.
    #
    # Reading the first row keeps the original configuration on every
    # database this happened to. The extra rows are deliberately *not*
    # deleted — they are the only remaining record of the second attempt,
    # and a repair that destroys evidence to tidy up is not a repair.
    # `describe_project` reports how many there are, and the event below
    # says which one is in force.
    if not rows:
        conn.close()
        raise ValueError(f"nenhum projeto encontrado em {output_folder}")

    row = rows[0]
    if len(rows) > 1:
        _record_once(conn, "log.project.duplicate_config", {"count": len(rows), "kept": row["id"]})

    data = json.loads(row["config_json"])

    # Projects saved by an old version may have `classification_engine:
    # "openrouter"` — that engine was never implemented and the option is
    # not in `CLASSIFICATION_ENGINES`. Without this conversion,
    # `load_config` below would raise `ConfigError` and the project would
    # become inaccessible because of a cleanup on our end. The conversion is
    # silent (equivalent to the old behavior, which already fell back to
    # `rules`), but is recorded as a warning event so it doesn't disappear
    # without a trace. Like the Claude Code conversion below, the warning
    # goes out once and the configuration is saved converted; otherwise the
    # warning would repeat on every request.
    openrouter_converted = data.get("classification_engine") == "openrouter"
    if openrouter_converted:
        data["classification_engine"] = ENGINE_RULES

    # The "Claude Code (manual)" engine no longer exists. A project saved
    # with it opens and switches to `automatic`. First, the windows Claude
    # Code already answered (they have a line in `raw_items.jsonl`) are
    # marked as done, so the automatic classification does not redo them;
    # what was answered still counts on import. The warning goes out only
    # once and the configuration is saved again, otherwise the conversion
    # would repeat on every request.
    claude_code_converted = data.get("classification_engine") == ENGINE_CLAUDE_CODE
    if claude_code_converted:
        data["classification_engine"] = ENGINE_AUTOMATIC

    config = load_config(data)

    if openrouter_converted:
        try:
            # `load_project` has no request-scoped language to thread
            # through here; `record_event` falls back to `DEFAULT_LANGUAGE`.
            _record_once(
                conn, "log.project.classification_engine_converted",
                {"engine": "openrouter", "replacement": ENGINE_RULES},
            )
            save_project_config(conn, config)
        except sqlite3.Error:
            # Database locked by another process: it holds for this opening
            # only, and the next one tries again.
            pass

    if claude_code_converted:
        try:
            mark_answered_windows(conn, Path(output_folder))
            _record_once(
                conn, "log.project.classification_engine_converted",
                {"engine": ENGINE_CLAUDE_CODE, "replacement": ENGINE_AUTOMATIC},
            )
            save_project_config(conn, config)
        except sqlite3.Error:
            # Database locked by another process: it holds for this opening
            # only, and the next one tries again (everything above is
            # idempotent).
            pass

    # The folder may have been renamed or moved, or the project opened from
    # the other computer through another drive. What counts is the folder
    # actually opened: the stored path would send the artefacts somewhere
    # that is no longer this project. In memory only: if it were saved, two
    # computers that mount the Drive differently would rewrite each other's
    # path on every open.
    _see_from_here(config, output_folder)
    return config, conn


def record_paths(conn: sqlite3.Connection, config: ProjectConfig, moved_from=None) -> None:
    """Saves `config`'s output and source folders as the stored pair: for
    the folder move, the one place where the paths really change. Both are
    written together, as this computer sees them, so the pair stays one
    computer's view (`source_seen_here`).

    `moved_from`: the folder the output was in before the move. The source
    did not move, so it is worked out from there. `config` was loaded from
    the new folder, and relative to that one the stored pair points at
    some other folder."""
    row = conn.execute("SELECT id, config_json FROM project ORDER BY id LIMIT 1").fetchone()
    if row is None:
        return
    previous = json.loads(row["config_json"])
    if moved_from is not None:
        config.source_folder = source_seen_here(
            str(previous.get("source_folder") or ""), str(previous.get("output_folder") or ""), str(Path(moved_from)),
        )
    data = unknown_fields_of(previous) | asdict(config)
    _write_config(conn, row["id"], data, previous, output_folder=config.output_folder)
    conn.execute("UPDATE project SET source_folder = ? WHERE id = ?", (config.source_folder, row["id"]))
    conn.commit()


def save_project_config(conn: sqlite3.Connection, config: ProjectConfig) -> None:
    """Saves the configuration in force again. Only the first row, the one
    `load_project` reads; the extra rows of a repeated creation are
    evidence and stay as they are (see the comment above)."""
    row = conn.execute("SELECT id, config_json FROM project ORDER BY id LIMIT 1").fetchone()
    if row is None:
        raise ValueError("nenhum projeto para gravar a configuração")
    previous = json.loads(row["config_json"])
    _write_config(conn, row["id"], _rewrite_data(config, previous), previous)


def _rewrite_data(config: ProjectConfig, previous: dict) -> dict:
    """The whole configuration to write over `previous`: `config`, plus the
    keys of `previous` this version does not know (a newer version wrote
    them; `load_config` ignored them), so opening the project here does not
    erase them."""
    data = unknown_fields_of(previous) | asdict(config)
    # The folders in `config` are this computer's view. An ordinary save
    # keeps the stored pair; only `record_paths` replaces it.
    for key in ("output_folder", "source_folder"):
        if previous.get(key):
            data[key] = previous[key]
    return data


def merge_project_config(conn: sqlite3.Connection, values: dict) -> None:
    """Writes only these keys in the first row of `project` (the one
    `load_project` reads). Reads the JSON from the database again: the
    configuration in memory may be minutes old (the scan of a large Drive
    is long) and another screen may have written another key in that
    interval. The other keys, the retired ones included, stay as they are."""
    row = conn.execute("SELECT id, config_json FROM project ORDER BY id LIMIT 1").fetchone()
    if row is None:
        return
    previous = json.loads(row["config_json"])
    _write_config(conn, row["id"], previous | values, previous)


def _write_config(
    conn: sqlite3.Connection, row_id: int, data: dict, previous: dict, output_folder: str | None = None
) -> None:
    """The only `UPDATE` of `project.config_json` (creation does the `INSERT`
    in the same format, `config_to_json`). `previous`: the stored JSON, so
    the cap on the extra rules holds on every write that changes them;
    raises `ConfigError` before writing anything."""
    errors = extra_rules_errors(data.get("extra_rules", ""), previous.get("extra_rules", ""))
    if errors:
        raise ConfigError(errors)
    text = config_data_to_json(data)
    if output_folder is None:
        conn.execute("UPDATE project SET config_json = ? WHERE id = ?", (text, row_id))
    else:
        conn.execute(
            "UPDATE project SET output_folder = ?, config_json = ? WHERE id = ?", (output_folder, text, row_id)
        )
    conn.commit()
