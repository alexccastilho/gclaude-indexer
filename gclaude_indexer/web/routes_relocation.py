# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""The lock between machines and the output folder that lives inside the
source: keeping the lock, taking over an abandoned one,
continuing past an incomplete sync, and moving the folder out."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..catalog import CatalogEntry, find_project
from .. import relocation
from ..paths import suggest_output_folder
from ..run_control import OperationCancelled
from ..project import describe_project
from ..sync import check_sync, mark_synced
from ..lock import LockLostError, check_lock, create_lock, keep_alive_for
from .operations import _OperationMessage, _operation_busy_response, _operation_response, _start_operation
from .project_access import (
    IncompleteSyncError, LockBlockedError, _after_relocation, _project_or_404, _settle_relocation,
)
from .rendering import render
from .state import _operation_in_progress, _release_project, _step_in_progress, lock_manager


router = APIRouter()


@router.post("/projects/{project_id}/alive")
def project_alive(project_id: int):
    """A screen of the project is still open: keeps its lock.
    Never takes the lock — that is the next real request's job, with the
    usual check of who else holds it."""
    entry = find_project(project_id)
    if entry is not None:
        lock_manager.touch(entry.output_folder)
    return Response(status_code=204)


# --- cross-machine portability: lock and sync (section 11) -------------------


@router.post("/projects/{project_id}/take-lock")
def take_over_lock_route(project_id: int):
    """Explicit user confirmation to take over an abandoned lock (section
    11.3 — a lock from another machine, unused for more than 10 minutes)."""
    entry = _project_or_404(project_id)
    # Checked again now, not trusted from the screen: the button may be
    # pressed minutes after the page was drawn (or sent by hand), and in the
    # meantime the other computer may have come back, or the database may
    # still be half downloaded.
    sync_result = check_sync(entry.output_folder)
    if not sync_result.ok:
        raise IncompleteSyncError(entry, sync_result.message_key, sync_result.message_params)
    lock_result = check_lock(entry.output_folder)
    if lock_result.status == "blocked":
        raise LockBlockedError(entry, lock_result.message_key, lock_result.message_params)
    if lock_result.status == "abandoned":
        _release_project(entry.output_folder, keep_lock_file=True)
        lock_manager.take_over(entry.output_folder)
        mark_synced(entry.output_folder)
    # Free, or already ours: nothing to take over; the next screen opens the
    # project through the usual first visit.
    return RedirectResponse(url=f"/projects/{project_id}/run", status_code=303)


@router.post("/projects/{project_id}/continue-anyway")
def continue_anyway_route(project_id: int):
    """Explicit user confirmation to continue despite the incomplete sync
    warning (section 11.4)."""
    entry = _project_or_404(project_id)
    mark_synced(entry.output_folder)
    return RedirectResponse(url=f"/projects/{project_id}/run", status_code=303)


def _render_relocation(
    request: Request, entry: CatalogEntry, source_folder: str, *,
    error_key: str = "", error_params: dict | None = None, status_code: int = 200,
) -> HTMLResponse:
    """The interruption screen (template `lock_abandoned.html`): what
    changes, where to, the warnings and the Move now / Postpone buttons."""
    plan = None
    plan_error_key, plan_error_params = "", {}
    try:
        plan = relocation.build_plan(source_folder, entry.output_folder)
    except relocation.RelocationError as exc:
        plan_error_key, plan_error_params = exc.key, exc.params
    except OSError as exc:
        plan_error_key, plan_error_params = "relocation.error.failed", {"error": str(exc)}
    destination = plan.new if plan is not None else (suggest_output_folder(source_folder) or "")
    return render(
        request, "relocation.html",
        {
            "project": entry,
            "source_folder": source_folder,
            "destination": destination,
            "plan": plan,
            "plan_size": relocation.megabytes(plan.total_bytes) if plan is not None else "",
            "plan_error_key": plan_error_key,
            "plan_error_params": plan_error_params,
            "error_key": error_key,
            "error_params": error_params or {},
            "postponed": relocation.is_postponed(entry.output_folder),
        },
        status_code=status_code,
    )


def _relocation_source(entry: CatalogEntry) -> str | None:
    """The source recorded in the project, read without opening the database
    for writing (`describe_project` creates nothing)."""
    summary = describe_project(entry.output_folder)
    return summary.source_folder if summary is not None else None


@router.get("/projects/{project_id}/relocate", response_class=HTMLResponse)
def relocation_screen(request: Request, project_id: int):
    entry = _project_or_404(project_id)
    entry = _settle_relocation(project_id, entry)
    source = _relocation_source(entry)
    if source is None or not relocation.output_inside_source(source, entry.output_folder):
        return RedirectResponse(url=f"/projects/{project_id}/run", status_code=303)
    return _render_relocation(request, entry, source)


@router.post("/projects/{project_id}/relocate/postpone")
def postpone_relocation_route(project_id: int):
    """"Postpone", with no deadline: kept on this machine. The interruption
    screen does not come back; the Execution screen shows the notice on every
    opening until the move."""
    entry = _project_or_404(project_id)
    relocation.postpone(entry.output_folder)
    return RedirectResponse(url=f"/projects/{project_id}/run", status_code=303)


@router.post("/projects/{project_id}/relocate")
def relocate_route(request: Request, project_id: int):
    """"Move now". The request carries only the id: the source comes from
    the database and the destination is computed here
    (`paths.suggest_output_folder`), never taken from the form. The
    protection against another site is the same as in the other routes that
    change something (`_only_own_pages`)."""
    entry = _project_or_404(project_id)
    entry = _settle_relocation(project_id, entry)
    source = _relocation_source(entry)
    if source is None or not relocation.output_inside_source(source, entry.output_folder):
        return RedirectResponse(url=f"/projects/{project_id}/run", status_code=303)

    def refuse(key: str, **params) -> HTMLResponse:
        return _render_relocation(request, entry, source, error_key=key, error_params=params, status_code=409)

    if _step_in_progress(project_id):
        return refuse("relocation.error.step_running")
    if _operation_in_progress(project_id):
        return _operation_busy_response(request, project_id)
    if not check_sync(entry.output_folder).ok:
        return refuse("relocation.error.sync")
    lock_result = check_lock(entry.output_folder)
    if lock_result.status in ("blocked", "abandoned"):
        return refuse("relocation.error.other_machine", machine=lock_result.message_params.get("machine", ""))
    try:
        plan = relocation.build_plan(source, entry.output_folder)
    except relocation.RelocationError as exc:
        return refuse(exc.key, **exc.params)
    except OSError as exc:
        return refuse("relocation.error.failed", error=str(exc))

    old = entry.output_folder
    run_url = f"/projects/{project_id}/run"

    def work(should_stop):
        try:
            with relocation.flying(old, plan.new):
                # No connection of ours may stay open: Windows does not
                # let an open file be renamed. The lock stays in the file
                # (this machine's) and goes along with the folder.
                _release_project(old, keep_lock_file=True)
                create_lock(old)
                relocation.execute(
                    plan, should_stop=should_stop, on_finalize=_after_relocation,
                    on_progress=keep_alive_for(old, plan.new),
                )
        except relocation.RelocationCancelled:
            raise OperationCancelled()
        except LockLostError:
            # The other computer took the project over while the move ran;
            # `execute` has already put back what it had moved.
            raise _OperationMessage(
                "relocation.error.other_machine", next_url=f"/projects/{project_id}/relocate", machine="",
            )
        except relocation.RelocationError as exc:
            raise _OperationMessage(exc.key, next_url=f"/projects/{project_id}/relocate", **exc.params)
        return run_url

    operation = _start_operation(project_id, "relocation.move", work, next_url=run_url)
    return _operation_response(request, operation, project_id, waiting_url="/projects")
