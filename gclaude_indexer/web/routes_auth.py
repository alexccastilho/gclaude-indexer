# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Logging in, creating the account and leaving.

These are the only screens that answer without a session (`PUBLIC_PATHS`
in `app.py`). Every failure to log in gets the same answer, whatever was
wrong, and the password is never written anywhere — not in the log, not
back into the form.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from .. import account
from . import auth
from .i18n import translate
from .rendering import _request_language, render

router = APIRouter()

_HOME = "/projects"


def _safe_next(value) -> str:
    """Where to go after the login: a path of this program and nothing
    else. `//host/x` is a path to a parser and another site to a browser."""
    value = value if isinstance(value, str) else ""
    if not value.startswith("/") or value.startswith("//") or "\\" in value or any(ord(c) < 32 for c in value):
        return _HOME
    if value.split("?", 1)[0] in ("/login", "/logout", "/account/new"):
        return _HOME
    return value


def _logged_in(request: Request) -> bool:
    return auth.sessions.check(request.cookies.get(auth.SESSION_COOKIE_NAME), renew=False)


def _enter(request: Request, destination: str) -> Response:
    """A new session for this browser. Whatever session it had ends: the
    token of before the login is never the token of after it."""
    auth.sessions.end(request.cookies.get(auth.SESSION_COOKIE_NAME))
    response = RedirectResponse(url=destination, status_code=303)
    # No `Secure`: the server speaks plain HTTP, on 127.0.0.1 only.
    response.set_cookie(
        auth.SESSION_COOKIE_NAME, auth.sessions.start(), max_age=auth.ABSOLUTE_SECONDS,
        httponly=True, samesite="strict", path="/",
    )
    return response


def _log(message: str) -> None:
    # `run_server.py` sends stdout to the server log.
    print(f"[login] {message}", flush=True)


def _login_page(request: Request, *, next_path: str, name: str = "", error: str | None = None, status_code: int = 200):
    found = account.find()
    return render(
        request, "login.html",
        {
            "next": next_path, "name": name, "error": error,
            "unreadable": found.unreadable, "several": len(found.accounts) > 1,
        },
        status_code=status_code,
    )


@router.get("/login")
def login_page(request: Request, next: str = ""):
    destination = _safe_next(next)
    if request.headers.get("sec-fetch-site") in ("cross-site", "same-site"):
        # Another site may link to a screen, never to a screen with
        # parameters of its choosing (`app.py`). Arriving here through such
        # a link must not turn the login into the way around that rule.
        destination = destination.split("?", 1)[0]
    if _logged_in(request):
        return RedirectResponse(url=destination, status_code=303)
    if not account.find().exists:
        return RedirectResponse(url="/account/new", status_code=303)
    return _login_page(request, next_path=destination)


@router.post("/login")
async def login(request: Request):
    # The form is read here; everything after it looks at the Drive, and
    # runs off the event loop so the other screens keep answering.
    form = await request.form()
    return await run_in_threadpool(_login, request, form)


def _login(request: Request, form):
    name = str(form.get("name") or "")[: account.MAX_NAME_CHARS]
    password = str(form.get("password") or "")
    destination = _safe_next(form.get("next"))
    language = _request_language(request)

    found = account.find()
    if found.unreadable:
        # Nothing to check the password against yet (the Drive is still
        # bringing the file): the screen says so, and no failure is counted.
        return _login_page(request, next_path=destination, name=name, status_code=503)

    winner, wait, failures = auth.throttle.attempt(lambda: account.verify(name, password))
    if wait:
        return _login_page(
            request, next_path=destination, name=name,
            error=translate(language, "login.error.wait", seconds=wait), status_code=429,
        )
    if winner is None:
        _log(f"refused: wrong name or password ({failures} in a row)")
        return _login_page(
            request, next_path=destination, name=name,
            error=translate(language, "login.error.wrong"), status_code=401,
        )
    account.adopt(winner)
    _log("accepted")
    return _enter(request, destination)


def _new_account_page(request: Request, *, name: str = "", errors: list[str] | None = None, status_code: int = 200):
    return render(
        request, "account_new.html",
        {"name": name, "errors": errors or [], "drive_in_use": account.drive_already_in_use()},
        status_code=status_code,
    )


@router.get("/account/new")
def new_account_page(request: Request):
    if account.find().exists:
        return RedirectResponse(url="/login", status_code=303)
    return _new_account_page(request)


@router.post("/account/new")
async def new_account(request: Request):
    form = await request.form()
    return await run_in_threadpool(_new_account, request, form)


def _new_account(request: Request, form):
    if account.find().exists:
        return RedirectResponse(url="/login", status_code=303)
    name = str(form.get("name") or "")
    password = str(form.get("password") or "")
    language = _request_language(request)

    def refused(reason: str):
        return _new_account_page(
            request, name=name[: account.MAX_NAME_CHARS],
            errors=[translate(language, f"account.error.{reason}")], status_code=400,
        )

    if password != str(form.get("password_again") or ""):
        return refused("mismatch")
    if account.drive_already_in_use() and form.get("confirm_new") != "1":
        return refused("confirm_needed")
    try:
        account.create(name, password)
    except account.AccountError as error:
        if error.reason == "exists":
            return RedirectResponse(url="/login", status_code=303)
        return refused(error.reason)
    _log("account created")
    return _enter(request, _HOME)


@router.post("/logout")
def logout(request: Request):
    auth.sessions.end(request.cookies.get(auth.SESSION_COOKIE_NAME))
    _log("left")
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(auth.SESSION_COOKIE_NAME, path="/", httponly=True, samesite="strict")
    return response
