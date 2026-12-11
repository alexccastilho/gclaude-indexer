# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Opening a project for a request: the catalog entry or 404, the sync and
lock checks of the first visit (section 11), an interrupted folder move
settled first, and the read-only connection of the screens that only read."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException

from ..catalog import CatalogEntry, find_project
from ..config import ConfigError, ProjectConfig
from ..db import (
    READER_TIMEOUT_SECONDS, SCHEMA_VERSION, WRITER_TIMEOUT_SECONDS, DatabaseDamagedError, SchemaTooNewError,
    schema_version,
)
from ..output_names import PROJECT_DB_JOURNAL
from .. import drive_catalog, relocation
from ..paths import PROJECT_DB_NAME, folder_key
from ..project import load_project, read_project
from ..sync import check_sync, mark_synced
from ..lock import check_lock
from .readers import reader_pool
from .i18n import DEFAULT_LANGUAGE, translate
from .caches import forget_screen_caches
from .rendering import _side_bar_cache
from .state import _release_project, lock_manager

# One first visit at a time per process. The checks, taking the lock and the
# first write connection are one step: two requests arriving together (a
# screen and its polls) must not both decide the project is free.
_FIRST_VISIT = threading.Lock()
_FIRST_VISIT_LOCKS: dict[str, threading.Lock] = {}


class TranslatedHTTPException(HTTPException):
    """An `HTTPException` whose `detail` is a translation key: it is raised
    where the request's language is not known, and `app.py`'s handler, which
    has the request, renders it."""

    def __init__(self, status_code: int, key: str, **params: object):
        super().__init__(status_code=status_code, detail=key)
        self.key = key
        self.params = params


def _project_or_404(project_id: int) -> CatalogEntry:
    """The catalog entry (`find_project`, resolved for this machine), or
    the 404 every project route answers when it is not there."""
    entry = find_project(project_id)
    if entry is None:
        raise TranslatedHTTPException(404, "error.project_not_found")
    return entry


class _ProjectCheckError(Exception):
    # Carries the translation key and its parameters, not rendered text: the
    # check runs before the request's language is known, and the screen is
    # what renders it.
    def __init__(self, entry: CatalogEntry, message_key: str, message_params: dict[str, object]):
        self.entry = entry
        self.message_key = message_key
        self.message_params = message_params


class LockBlockedError(_ProjectCheckError):
    """Another machine holds the project's lock and refreshed it recently
    (`lock_blocked.html`, 423)."""


class LockAbandonedError(_ProjectCheckError):
    """Another machine's lock, not refreshed for
    `lock.MINUTES_UNTIL_ABANDONED` minutes (`lock_abandoned.html`, 409)."""


class IncompleteSyncError(_ProjectCheckError):
    """`project.db` looks older than this machine last saw it: the sync
    has not finished downloading it (`incomplete_sync.html`, 409)."""


class ProjectTooNewError(Exception):
    """The project was last written by a newer version of the program, on
    the other computer (`project_too_new.html`, 409). This one may read it
    and must not write: update the program here."""

    def __init__(self, entry: CatalogEntry):
        self.entry = entry


class ProjectDamagedError(Exception):
    """The integrity check that runs before an older database is upgraded
    found a problem (`project_damaged.html`, 409). Nothing was written. The
    usual cause is a file the Drive has not finished downloading."""

    def __init__(self, entry: CatalogEntry):
        self.entry = entry


class RelocationNeededError(Exception):
    """The output of this project is inside the source and the user has not
    yet chosen between moving and postponing (on this machine)."""

    def __init__(self, entry: CatalogEntry, source_folder: str):
        self.entry = entry
        self.source_folder = source_folder


class RelocationBusyError(Exception):
    """The folder of this project is being moved right now."""


class ProjectFolderMissingError(Exception):
    """The project is in the list and its output folder is not at the
    recorded path (`project_missing.html`, 404). The Drive changed its drive
    letter or is now mirrored in another folder, or someone moved the folder.
    Without this it would be a 500, and the only way out the list offers
    would be to delete."""

    def __init__(self, entry: CatalogEntry):
        self.entry = entry


def _has_database(output_folder) -> bool:
    try:
        # With content: the Drive creates the file empty before downloading it.
        path = Path(output_folder) / PROJECT_DB_NAME
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _entry_with_folder(project_id: int, entry: CatalogEntry) -> CatalogEntry:
    """The entry with the folder that exists on this machine. If the recorded
    path has no project, the Drive list and the current "Meu Drive" folders
    are consulted (`drive_catalog`); if that fails too, the screen asks for
    the new place."""
    if _has_database(entry.output_folder):
        return entry
    if drive_catalog.synchronize(fresh=True):
        _side_bar_cache.clear()
    # Always read again, whether the list changes or not: the polls of the
    # screen arrive together, and the path may have been corrected by another
    # request a moment earlier.
    entry = _project_or_404(project_id)
    if _has_database(entry.output_folder):
        return entry
    raise ProjectFolderMissingError(entry)


@contextmanager
def _open_project(project_id: int, timeout: float = WRITER_TIMEOUT_SECONDS):
    """Opens the project for use in this request. The first time, in this
    server session, that this project is touched: checks the incomplete
    sync signal (section 11.4) and the other machine's lock (section 11.3)
    before releasing it — later visits no longer repeat the check, because
    the lock is already ours.

    `timeout`: the Execution screen's polls pass `READER_TIMEOUT_SECONDS`, so
    a busy database costs them a few seconds, not thirty."""
    entry = _project_or_404(project_id)
    # Before opening the database: after a crash in the middle of the folder
    # move, `project.db` may be on the other side, and opening the path of
    # the catalog would create an empty database in its place.
    entry = _settle_relocation(project_id, entry)
    entry = _entry_with_folder(project_id, entry)
    if lock_manager.is_open(entry.output_folder):
        config, conn = _load(entry, timeout)
    else:
        with _first_visit_lock(entry.output_folder):
            config, conn = _first_visit(entry, timeout)

    lock_manager.begin_use(entry.output_folder)
    try:
        yield entry, config, conn
    finally:
        lock_manager.end_use(entry.output_folder)
        conn.close()


@contextmanager
def _loading_errors():
    """The 500 a project that cannot be read answers with."""
    try:
        yield
    except ConfigError as exc:
        # No request-scoped language available here (see `config.py`'s
        # docstring): `DEFAULT_LANGUAGE`, same as every other caller with no
        # language of its own. This 500 is an internal-error fallback (a
        # project's saved config failed re-validation), not part of the
        # normal form-submission flow.
        details = "; ".join(translate(DEFAULT_LANGUAGE, e.key, **e.params) for e in exc.errors)
        raise TranslatedHTTPException(500, "error.project_config_invalid", details=details)
    # `sqlite3.Error` is left to pass: a busy database is answered by the
    # application's own handler (204 for a poll, 503 for a page).
    except (ValueError, OSError) as exc:
        raise TranslatedHTTPException(500, "error.project_open_failed", details=str(exc))


def _load(entry: CatalogEntry, timeout: float):
    try:
        with _loading_errors():
            return load_project(entry.output_folder, timeout=timeout)
    except SchemaTooNewError:
        # Upgraded by the other computer after this session's first visit.
        raise ProjectTooNewError(entry) from None
    except DatabaseDamagedError:
        raise ProjectDamagedError(entry) from None


def _first_visit_lock(output_folder) -> threading.Lock:
    """One lock per project folder: the first visit of a large project can
    take minutes (the integrity check before an upgrade reads the whole
    file) and must not hold up the first visit of every other project."""
    key = folder_key(output_folder)
    with _FIRST_VISIT:
        return _FIRST_VISIT_LOCKS.setdefault(key, threading.Lock())


def _left_in_the_middle_of_a_write(output_folder) -> bool:
    """A rollback journal with content beside the database: the program was
    killed (or the power went) during a write. Only a connection that can
    write puts the database back as it was; a read-only one fails on it."""
    try:
        return (Path(output_folder) / PROJECT_DB_JOURNAL).stat().st_size > 0
    except OSError:
        return False


def _first_visit(entry: CatalogEntry, timeout: float):
    """The first time this server session touches the project: the sync and
    lock checks, then the lock, and only then the write connection.

    The folder is shared with another computer. Until the lock is ours
    nothing here may write to `project.db`: opening it for writing upgrades
    the schema and saves configuration conversions, and doing that under
    another machine's lock, or over a half-downloaded file, is how a shared
    database gets damaged. The configuration the relocation check needs is
    read through a read-only connection."""
    if lock_manager.is_open(entry.output_folder):
        # Another request made the first visit while this one waited.
        return _load(entry, timeout)

    sync_result = check_sync(entry.output_folder)
    if not sync_result.ok:
        raise IncompleteSyncError(entry, sync_result.message_key, sync_result.message_params)

    lock_result = check_lock(entry.output_folder)
    if lock_result.status == "blocked":
        raise LockBlockedError(entry, lock_result.message_key, lock_result.message_params)
    if lock_result.status == "abandoned":
        raise LockAbandonedError(entry, lock_result.message_key, lock_result.message_params)

    checked = False
    with _loading_errors():
        try:
            config, reader = read_project(entry.output_folder, timeout=timeout)
        except sqlite3.OperationalError:
            if not _left_in_the_middle_of_a_write(entry.output_folder):
                raise
            # Nobody else holds the project (the checks above passed), so
            # the lock is taken and the write connection below repairs the
            # database. The checks that needed the read come after it.
        else:
            try:
                too_new = schema_version(reader) > SCHEMA_VERSION
            finally:
                reader.close()
            if too_new:
                raise ProjectTooNewError(entry)
            _check_relocation(entry, config)
            checked = True

    lock_manager.open(entry.output_folder)
    try:
        config, conn = _load(entry, timeout)
        if not checked:
            try:
                _check_relocation(entry, config)
            except BaseException:
                conn.close()
                raise
    except BaseException:
        # The project could not be opened: the lock taken a moment ago
        # would keep the other computer out for nothing.
        lock_manager.close(entry.output_folder)
        raise
    mark_synced(entry.output_folder)
    return config, conn


def _check_relocation(entry: CatalogEntry, config: ProjectConfig) -> None:
    if _relocation_due(config) and not relocation.is_postponed(entry.output_folder):
        raise RelocationNeededError(entry, config.source_folder)


@contextmanager
def _read_project(project_id: int, timeout: float = READER_TIMEOUT_SECONDS):
    """`_open_project` for the screens that only read: the same
    `(entry, config, conn)`, with `conn` the project's read-only connection
    that stays open between requests (see `readers.py`). The first visit of
    the session still goes through `_open_project`, which runs the sync and
    lock checks; anything that cannot use the reader falls back to it."""
    entry = _project_or_404(project_id)
    reader = None
    if lock_manager.is_open(entry.output_folder):
        if _has_database(entry.output_folder):
            reader = reader_pool.acquire(entry.output_folder)
        else:
            # The folder left its place with the project open (the Drive
            # changed path or went offline). Reading through the old connection
            # would give a 500; `_open_project` finds the folder again or asks
            # for the new place.
            reader_pool.close(entry.output_folder)
    if reader is None:
        with _open_project(project_id, timeout=timeout) as opened:
            yield opened
        return
    lock_manager.begin_use(entry.output_folder)
    try:
        yield entry, reader.config, reader.conn
    finally:
        lock_manager.end_use(entry.output_folder)
        reader_pool.release(reader)


# --- moving the output folder that is inside the source ------------------------


def _relocation_due(config: ProjectConfig) -> bool:
    """The output is inside the source (or is the source). The suite turns
    this off by default (`conftest.py`): many old tests create the output
    inside the temporary folder that serves as the source."""
    return relocation.output_inside_source(config.source_folder, config.output_folder)


def _after_relocation(old: str, new: str) -> None:
    """What the interface keeps under the old folder and has to forget."""
    _release_project(old, keep_lock_file=True)
    _side_bar_cache.clear()
    forget_screen_caches()


def _settle_relocation(project_id: int, entry: CatalogEntry) -> CatalogEntry:
    """Finishes or undoes an interrupted folder move (the journal is kept in
    the machine's local folder) before any access to the project."""
    if relocation.in_flight(entry.output_folder):
        raise RelocationBusyError()
    if relocation.pending_for(entry.output_folder) is None:
        return entry
    if not relocation.recover(entry.output_folder, on_finalize=_after_relocation):
        if relocation.in_flight(entry.output_folder):
            raise RelocationBusyError()
        raise TranslatedHTTPException(503, "error.relocation_interrupted")
    return _project_or_404(project_id)
