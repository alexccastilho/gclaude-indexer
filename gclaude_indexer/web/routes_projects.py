# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Projects screen, New project and Open project forms, shared catalog and
deleting a project."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..catalog import catalog_folder, find_project, list_projects, register_project
from ..config import FORM_FIELDS, ConfigError, config_from_input, defaults, field_kind
from ..deletion import delete_project
from ..lock import check_lock
from .. import drive_catalog, relocation
from ..output_names import PROJECT_DB_SIDECARS
from ..paths import (
    check_new_project_folders, ensure_writable_folder, suggest_output_folder,
    PROJECT_DB_NAME as _PROJECT_DB_NAME,
)
from ..config import ConfigErrorMessage
from ..project import describe_project, create_project
from ..file_types import CATEGORY_ALL, EXTENSION_CATEGORIES, MEDIA_CATEGORY, categories_by_family, normalize_categories
from .step_state import project_status
from .i18n import translate
from ..local_models import LOCAL_MODEL_PROFILES, default_local_profile
from ..engine_names import ENGINE_AUTOMATIC, ENGINE_LOCAL, ENGINE_RULES
from ..ollama_models import list_installed_models
from .folder_picker import choose_folder
from .operations import _operation_busy_response, _step_busy_response
from .caches import forget_screen_caches
from .project_access import LockBlockedError, _has_database, _project_or_404
from .rendering import _request_language, _side_bar_cache, render
from .state import StepStillRunning, _generation_slot, _release_project


router = APIRouter()


# Presentation order of the engines in the form, from the simplest to use to
# the one that demands the most from the user. `CLASSIFICATION_ENGINES`
# (config.py) is a set and has no stable order — it stays the source of
# truth for validation, never for presentation. A test guarantees the two
# sets match.
CLASSIFICATION_ENGINES_ORDER: tuple[str, ...] = (ENGINE_AUTOMATIC, ENGINE_RULES, ENGINE_LOCAL)


def _config_to_form(data: dict | None = None) -> dict:
    """Values shown in the form: the section 6 defaults, overridden by
    whatever was submitted (to redisplay it on a validation error).
    `name`, `source_folder` and `output_folder` have no default (they are
    required): they start empty."""
    base = {name: "" for name in FORM_FIELDS} | defaults()
    if data:
        base.update(data)
    # "automatic" is the dataclass default, not the name of an installed
    # model — without this, no <option> of the <select> ends up `selected`
    # and the browser picks the first one. Resolved *after* `update(data)`
    # so an explicit user choice (a real model name, coming from the
    # <select>) always wins; only the "automatic" sentinel (from the
    # default, or resubmitted as-is) falls back to the default.
    if base.get("local_model") in ("", "automatic"):
        base["local_model"] = default_local_profile()
    return base


# --- screen: Projects ---------------------------------------------------------


@router.get("/", include_in_schema=False)
def root():
    return RedirectResponse(url="/projects")


@router.get("/projects", response_class=HTMLResponse)
def projects_screen(request: Request):
    from ..settings import configured_shared_catalog_folder

    # The list follows Google Drive by itself. Before listing, the folders
    # that changed path are found again and the local list is reconciled
    # with the one of each "Meu Drive" (`drive_catalog`).
    if drive_catalog.synchronize():
        _side_bar_cache.clear()

    folder = catalog_folder()
    projects = []
    for e in list_projects():
        # The path as *this* machine sees it: with a shared catalog, the
        # entry was very likely written on a computer whose Drive is
        # mounted under a different letter (section 11.5).
        resolved = e.resolved_output_folder(folder)
        # A folder without the database does not open; the row offers "Locate".
        available = e.is_available(folder) and _has_database(resolved)
        if available and (relocation.in_flight(resolved) or relocation.pending_for(resolved)):
            # The folder is being moved (or the move stopped half-way):
            # reading the database now could find it on the other side.
            key, variables = "unavailable", {}
        elif available:
            key, variables = project_status(resolved)
        else:
            # Listed, not hidden: a shared catalog legitimately contains
            # projects stored on another computer's local disk, and the
            # honest thing is to show them as out of reach here rather than
            # pretend they do not exist or report them as broken.
            key, variables = "unavailable_here", {"folder": resolved}
        projects.append({
            "id": e.id, "name": e.name, "created_at": e.created_at,
            "status_key": key, "status_vars": variables, "available": available,
        })
    return render(
        request, "projects.html",
        {
            "projects": projects,
            "shared_catalog_folder": configured_shared_catalog_folder(),
            "shared_catalog_active": folder is not None,
        },
    )


@router.post("/projects/shared-catalog", response_class=HTMLResponse)
async def set_shared_catalog(request: Request):
    form = await request.form()
    return await run_in_threadpool(_set_shared_catalog_body, request, form)


def _set_shared_catalog_body(request: Request, form):
    """Points the catalog at a folder on the Drive (or clears it).

    Adopting the machine's existing projects into the shared file is part
    of the same action on purpose: setting the folder and then finding the
    screen still empty on the other computer — because nothing was copied
    until each project happened to be reopened here — would look exactly
    like the bug this fixes.
    """
    from ..catalog import adopt_local_projects
    from ..settings import set_shared_catalog_folder

    set_shared_catalog_folder(str(form.get("shared_catalog_folder", "")))
    try:
        adopt_local_projects()
    except OSError:
        # The folder went away between being chosen and being written to
        # (Drive still starting, a typed path that does not exist). The
        # setting is kept — the screen shows it as not reachable — and the
        # local catalog goes on working.
        pass
    return RedirectResponse("/projects", status_code=303)


# --- screen: New project -------------------------------------------------------


@router.get("/projects/new", response_class=HTMLResponse)
def new_project_screen(request: Request):
    return render(request, "new_project.html", _new_project_context(_config_to_form()))


def _new_project_context(values: dict, errors: list | None = None, **extra) -> dict:
    """What `new_project.html` needs, the same on the first visit and on
    every answer that shows the form again."""
    return {
        "values": values,
        "families": categories_by_family(),
        "category_all": CATEGORY_ALL,
        "media_extensions": sorted(EXTENSION_CATEGORIES[MEDIA_CATEGORY]),
        "engines": CLASSIFICATION_ENGINES_ORDER,
        "local_models": list_installed_models(),
        "default_local_model": default_local_profile(),
        "local_model_profiles": LOCAL_MODEL_PROFILES,
        "errors": errors if errors is not None else [],
        **extra,
    }


@router.post("/projects/new", response_class=HTMLResponse)
async def create_new_project(request: Request):
    form = await request.form()
    return await run_in_threadpool(_create_new_project_body, request, form)


def _create_new_project_body(request: Request, form):

    data: dict = {}
    for name in FORM_FIELDS:
        kind = field_kind(name)
        if kind is list:
            data[name] = [str(value) for value in form.getlist(name)]
        elif kind is bool:
            data[name] = name in form  # checkbox: only arrives when ticked
        elif name in form:
            data[name] = str(form[name])
    # "TODOS" already covers the specific categories (except audio and
    # video, which only come in by ticking `midia`): the server enforces the
    # rule that the form only enforces in JavaScript.
    data["extensions"] = normalize_categories(data["extensions"])

    # Blank output (the field is not `required`, or the POST came without
    # it): the server computes the same `<source>-AI` suggestion the screen
    # shows, instead of refusing or leaving the decision to the browser.
    if not str(data.get("output_folder", "")).strip():
        suggestion = suggest_output_folder(str(data.get("source_folder", "")))
        if suggestion:
            data["output_folder"] = suggestion

    # Shown again together with the form, so that an edited output is not
    # replaced by a suggestion after an error.
    values = _config_to_form(data)
    values["output_touched"] = str(form.get("output_touched", ""))

    def _refuse(errors: list) -> HTMLResponse:
        return render(request, "new_project.html", _new_project_context(values, errors), status_code=400)

    try:
        config = config_from_input(data)
    except ConfigError as exc:
        return _refuse(exc.errors)

    # The folder rules apply only here, on creation (not in `_validate`,
    # which runs on every opening and must not lock old projects out). They
    # come before `describe_project` and any `mkdir`: nothing is created if
    # the source and the output do not pass.
    folder_errors = check_new_project_folders(config.source_folder, config.output_folder)
    if folder_errors:
        return _refuse(folder_errors)

    # A project already in this output folder is not an error to report and
    # walk away from — it is almost always the user trying to *reopen* it,
    # which is the gesture that had no other route. Creating here would
    # INSERT a second configuration row into that project's own database
    # and replace the saved settings with this form's, silently, keeping
    # the processed data so that nothing looked wrong (see `load_project`).
    # So the form stops and offers the thing that was actually meant.
    existing = describe_project(config.output_folder)
    if existing is not None:
        return render(
            request, "new_project.html", _new_project_context(values, existing_project=existing),
            status_code=409,
        )

    # Creates the folder and proves it can be written to before the
    # database: no permission, a missing drive or an invalid name become a
    # message on the screen, not a 500.
    try:
        created_folder = ensure_writable_folder(config.output_folder)
    except OSError:
        return _refuse([ConfigErrorMessage("config_error.output_not_writable", {"path": config.output_folder})])

    try:
        conn, _ = create_project(config)
    except (OSError, sqlite3.Error):
        _undo_created_output_folder(config.output_folder, created_folder)
        return _refuse([ConfigErrorMessage("config_error.output_not_writable", {"path": config.output_folder})])
    conn.close()
    with drive_catalog.exclusive():
        entry = register_project(config.name, config.output_folder)
        drive_catalog.mark_registered(config.output_folder)
    _side_bar_cache.clear()  # The side bar shows it at once
    return RedirectResponse(url=f"/projects/{entry.id}/run", status_code=303)


def _undo_created_output_folder(folder: str, created: bool) -> None:
    """If creating the database failed after the folder was created by us,
    does not leave an orphan folder behind: removes the half-made database
    and the folder, but only if it ends up empty (never deletes what is not
    ours)."""
    if not created:
        return
    base = Path(folder)
    for name in (_PROJECT_DB_NAME, *PROJECT_DB_SIDECARS):
        try:
            (base / name).unlink()
        except OSError:
            pass
    try:
        base.rmdir()
    except OSError:
        pass


@router.get("/projects/open", response_class=HTMLResponse)
def open_project_screen(request: Request, folder: str = ""):
    """Reopening a project that this machine's catalog does not list.

    The shared catalog covers "the same Drive on another computer". This
    covers everything else: a reinstall, a reformatted machine, a different
    account, a folder that was moved, a folder someone sent you. In all of
    those the project is intact — the output folder holds `project.db` with
    the configuration, the scanned files, the pages and the classified
    items — and what was missing was a way to say "open that one".

    `folder` arrives pre-filled when the New project form redirects here
    after finding a project already in the chosen output folder: the user
    has picked that folder once and should not have to pick it again.
    """
    summary = describe_project(folder) if folder else None
    return render(request, "open_project.html", {"value": folder, "summary": summary, "error": None})


@router.post("/projects/open", response_class=HTMLResponse)
async def open_project(request: Request):
    form = await request.form()
    return await run_in_threadpool(_open_project_body, request, form)


def _open_project_body(request: Request, form):
    """Two steps in one route: inspect, then (on confirmation) adopt.

    The inspection is read-only (`describe_project` opens the database with
    `mode=ro`), so looking at a folder can never be what creates something
    in it. Only the confirmed second pass writes, and all it writes is the
    catalog entry — the project itself is used exactly as it was found.
    """
    folder = str(form.get("existing_output_folder", "")).strip()
    confirmed = "confirm" in form

    if not folder:
        return render(
            request, "open_project.html",
            {"value": "", "summary": None, "error": "open_project.error_empty"},
            status_code=400,
        )

    summary = describe_project(folder)
    if summary is None:
        return render(
            request, "open_project.html",
            {"value": folder, "summary": None, "error": "open_project.error_not_found"},
            status_code=400,
        )

    if not confirmed:
        return render(request, "open_project.html", {"value": folder, "summary": summary, "error": None})

    with drive_catalog.exclusive():
        entry = register_project(summary.name or Path(folder).name, folder)
        drive_catalog.mark_registered(folder)
    _side_bar_cache.clear()  # The side bar shows it at once
    return RedirectResponse(url=f"/projects/{entry.id}/run", status_code=303)


# --- the project is listed and its folder is somewhere else -------------------


@router.get("/projects/{project_id}/locate", response_class=HTMLResponse)
def locate_project_screen(request: Request, project_id: int):
    """Where the folder is, for a project of the list whose recorded path no
    longer exists. It is the screen the missing folder error shows, and the
    "Locate" button of the list leads to it."""
    entry = _project_or_404(project_id)
    return render(
        request, "project_missing.html", {"project": entry, "value": "", "error": None, "found_name": None},
    )


@router.post("/projects/{project_id}/locate", response_class=HTMLResponse)
async def locate_project(request: Request, project_id: int):
    form = await request.form()
    return await run_in_threadpool(_locate_project_body, request, project_id, form)


def _locate_project_body(request: Request, project_id: int, form):
    # The same slot as the deletion and the reports: changing the path in the
    # middle of a long operation would leave it writing to the old work folder.
    with _generation_slot(project_id, "locate.submit") as claimed:
        if not claimed:
            return _operation_busy_response(request, project_id)
        return _locate_project_unlocked(request, project_id, form)


def _locate_project_unlocked(request: Request, project_id: int, form):
    """Changes the path of the project in the list, moving nothing. The id
    stays (the Sets keep the id), and what this machine keeps under the path
    follows (`relocation.adopt_new_path`). The check is read-only: looking
    at a folder never creates anything in it."""
    from ..paths import folder_key

    entry = _project_or_404(project_id)
    folder = str(form.get("located_output_folder", "")).strip()

    def _answer(error: str | None, found_name: str | None = None, status_code: int = 400):
        return render(
            request, "project_missing.html",
            {"project": entry, "value": folder, "error": error, "found_name": found_name}, status_code=status_code,
        )

    if not folder:
        return _answer("open_project.error_empty")
    if not Path(folder).is_absolute():
        # A relative path would be resolved against the folder the server
        # was started from, and would go into the list like that.
        return _answer("open_project.error_not_found")
    if relocation.in_flight(entry.output_folder) or relocation.pending_for(entry.output_folder):
        return _answer("locate.error_moving")
    summary = describe_project(folder)
    if summary is None:
        return _answer("open_project.error_not_found")
    key = folder_key(folder)
    catalog_dir = catalog_folder()
    for other in list_projects():
        if other.id != project_id and folder_key(other.resolved_output_folder(catalog_dir)) == key:
            return _answer("locate.error_already_listed")
    confirmed = str(form.get("confirm_folder", "")).strip()
    if (summary.name or "").strip() != (entry.name or "").strip() and not (confirmed and folder_key(confirmed) == key):
        # A wrong click in the picker would tie this project (and its work
        # folder) to another one: with a different name, only on confirmation.
        return _answer(None, found_name=summary.name or Path(folder).name, status_code=200)

    if folder_key(entry.output_folder) != key:
        try:
            _release_project(entry.output_folder, project_id, keep_lock_file=True)
        except StepStillRunning:
            return _step_busy_response(request, project_id, "run.step_busy.stopping")
        with drive_catalog.exclusive():
            # Again, now that the sync of another tab cannot come in: it may
            # have adopted this folder as another project a moment earlier.
            current = find_project(project_id)
            if current is None:
                return RedirectResponse(url="/projects", status_code=303)
            for other in list_projects():
                if other.id != project_id and folder_key(other.resolved_output_folder(catalog_dir)) == key:
                    return _answer("locate.error_already_listed")
            relocation.adopt_new_path(current.output_folder, folder)  # tells the Drive list
    else:
        drive_catalog.mark_registered(folder)
    _side_bar_cache.clear()
    forget_screen_caches()
    return RedirectResponse(url=f"/projects/{project_id}/run", status_code=303)


@router.post("/select-folder", response_class=HTMLResponse)
async def select_folder(request: Request):
    form = await request.form()
    return await run_in_threadpool(_select_folder_body, request, form)


def _select_folder_body(request: Request, form):
    # `field` is the form's internal DOM id/hook (see `_folder_field.html`,
    # `new_project.html`) — the same string as the input's `name=` (what
    # actually reaches the POST body); no separate mapping is needed.
    # The wire key itself is `field`, the same as `_folder_field.html`'s
    # Jinja variable and `new_project.html`'s `hx-vals`: all three have to
    # change together.
    field = str(form.get("field", "source_folder"))
    current_value = str(form.get(field, ""))

    # `title`: the native Windows folder picker gets its title bar in the
    # interface's language from here. This dialog is not a Jinja template,
    # so nothing else translates it.
    language = _request_language(request)
    folder = choose_folder(title=translate(language, "new_project.folder_picker_title"), initial=current_value)
    value = folder or current_value

    # `output_touched` not empty = the person has already touched the
    # output. Choosing the output through Browse also counts as touching it.
    touched = bool(str(form.get("output_touched", "")).strip()) or field == "output_folder"
    context = {
        "field": field, "form_field_name": field, "value": value,
        "touched": "1" if touched else "",
    }
    if field == "source_folder" and folder and not touched:
        # Browse does not fire `input` on the field: without this the output
        # would only be filled in for whoever typed the source. The suggestion
        # arrives through an out-of-band swap of the output field.
        suggestion = suggest_output_folder(folder)
        if suggestion:
            context["output_suggestion"] = suggestion
    return render(request, "_folder_field.html", context)


@router.post("/projects/suggest-output", response_class=HTMLResponse)
async def suggest_output(request: Request):
    form = await request.form()
    return await run_in_threadpool(_suggest_output_body, request, form)


def _suggest_output_body(request: Request, form):
    """Output suggestion for a typed source. Only computes and returns the
    field: creates no folder at all. With no suggestion, or with the output
    already edited by the person, answers 204 and the screen stays as it
    is."""
    if str(form.get("output_touched", "")).strip():
        return Response(status_code=204)
    suggestion = suggest_output_folder(str(form.get("source_folder", "")))
    if not suggestion:
        return Response(status_code=204)
    return render(
        request, "_folder_field.html",
        {"field": "output_folder", "form_field_name": "output_folder", "value": suggestion, "touched": ""},
    )


# --- delete project ----------------------------------------------------------


@router.get("/projects/{project_id}/delete", response_class=HTMLResponse)
def confirm_deletion(request: Request, project_id: int):
    entry = _project_or_404(project_id)
    return render(request, "delete_project.html", {"project": entry})


@router.post("/projects/{project_id}/delete")
async def delete_project_route(request: Request, project_id: int):
    form = await request.form()
    return await run_in_threadpool(_delete_project_route_body, request, project_id, form)


def _delete_project_route_body(request: Request, project_id: int, form):
    with _generation_slot(project_id, "delete.confirm") as claimed:
        if not claimed:
            return _operation_busy_response(request, project_id)
        return _delete_project_unlocked(request, project_id, form)


def _delete_project_unlocked(request: Request, project_id: int, form):
    entry = _project_or_404(project_id)

    delete_files = str(form.get("delete_files", "")) == "all"

    # The other computer is working on it right now: neither the files nor
    # the entry go (the deletion mark would take it off that computer's
    # list as soon as it closed the project).
    lock_result = check_lock(entry.output_folder)
    if lock_result.status == "blocked":
        raise LockBlockedError(entry, lock_result.message_key, lock_result.message_params)

    # Releases the lock and closes this session's connection before touching
    # the folder — Windows won't let you delete a file that's open.
    try:
        _release_project(entry.output_folder, project_id)
    except StepStillRunning:
        return _step_busy_response(request, project_id, "run.step_busy.stopping")
    # The mark goes to the Drive list first, so that the other computers
    # take the project out of their list (and so that the next opening of
    # the Projects screen, here, does not bring it back).
    with drive_catalog.exclusive():
        drive_catalog.mark_removed(entry.output_folder)
        try:
            delete_project(entry, delete_files)
        except Exception:
            # The project stayed in the list here: the mark must not take it
            # out of the list of the other computers.
            if find_project(entry.id) is not None:
                drive_catalog.mark_registered(entry.output_folder)
            raise
    _side_bar_cache.clear()  # The side bar shows it at once

    return RedirectResponse(url="/projects", status_code=303)
