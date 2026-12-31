# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""The Cloud screen: the keys of the cloud engines and the guides to get them.

A key goes from the form to the encrypted store (`cloud_secrets`) and is
never sent back to the page, to an address or to the log."""

from __future__ import annotations

import json
import re

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from .. import cloud_api, cloud_secrets, colab_api, kaggle_api, remote_record
from ..cloud_models import CLOUD_MODELS
from ..engine_cloud import KEY_OF_ENGINE
from ..engine_local import ModelAnswerError
from ..engine_names import ENGINE_COLAB, ENGINE_GEMINI, ENGINE_KAGGLE, ENGINE_NVIDIA, ENGINE_OPENROUTER
from .rendering import _request_language, render

router = APIRouter()

# What each service may leave behind, and how to delete it.
_CLEANUP = {
    ENGINE_COLAB: lambda: colab_api.delete_forgotten_machines(),
    ENGINE_KAGGLE: lambda: kaggle_api.delete_forgotten_runs(),
}
_KEY_SHAPE = re.compile(r"[A-Za-z0-9_.\-]{20,300}")
RESULTS = frozenset({
    "saved", "saved_client", "removed", "refused", "unavailable", "bad_client", "not_saved", "still_on", "forgotten",
})
_BAD_RESULTS = frozenset({"refused", "unavailable", "bad_client", "not_saved", "still_on"})


def _back(result: str) -> RedirectResponse:
    return RedirectResponse(f"/cloud?result={result}", status_code=303)


def _states() -> dict[str, str]:
    """`ready`, `missing` or `connect` (Colab: file saved, account not)."""
    states = {
        engine: "ready" if cloud_secrets.load(name) else "missing" for engine, name in KEY_OF_ENGINE.items()
    }
    if not cloud_secrets.load(cloud_secrets.COLAB_CLIENT):
        states[ENGINE_COLAB] = "missing"
    else:
        states[ENGINE_COLAB] = "ready" if cloud_secrets.load(cloud_secrets.COLAB_TOKEN) else "connect"
    return states


@router.get("/cloud", response_class=HTMLResponse)
def cloud_screen(request: Request):
    result = request.query_params.get("result")
    return render(request, "cloud.html", {
        "states": _states(), "key_engines": (ENGINE_GEMINI, ENGINE_OPENROUTER, ENGINE_KAGGLE, ENGINE_NVIDIA),
        "left_on": {engine for engine in _CLEANUP if remote_record.abandoned(engine)},
        "result": result if result in RESULTS else None, "result_is_bad": result in _BAD_RESULTS,
        "guide_language": _request_language(request),
    })


def _save_key(engine: str, key: str) -> str:
    if not _KEY_SHAPE.fullmatch(key):
        return "refused"
    result = "saved"
    try:
        if engine == ENGINE_KAGGLE:
            kaggle_api.Account(key)
        else:
            cloud_api.check_key(engine, CLOUD_MODELS[engine][0], key)
    except kaggle_api.TokenRefused:
        return "refused"
    except kaggle_api.KaggleError:
        result = "unavailable"
    except cloud_api.CloudStopError as exc:
        if exc.key in ("log.cloud.key_refused", "log.cloud.request_refused"):
            return "refused"
        result = "unavailable"
    except ModelAnswerError:
        pass  # the key was accepted; the answer itself does not matter here
    if not _nothing_left(engine):
        return "still_on"  # another account could not delete it
    try:
        cloud_secrets.save(KEY_OF_ENGINE[engine], key)
    except OSError:
        return "not_saved"
    return result


@router.post("/cloud/key")
async def save_key(request: Request):
    form = await request.form()
    engine = str(form.get("engine", ""))
    if engine not in KEY_OF_ENGINE:
        return _back("not_saved")
    return _back(await run_in_threadpool(_save_key, engine, str(form.get("key", "")).strip()))


def _nothing_left(engine: str) -> bool:
    """Deletes what the service still has. Without the sign-in it could never
    be deleted, so the sign-in stays while something is there or in use."""
    if engine not in _CLEANUP:
        return True
    _CLEANUP[engine]()
    return not remote_record.names(engine)


@router.post("/cloud/forget")
async def forget_left_on(request: Request):
    """The user ended them on the service's own site."""
    engine = str((await request.form()).get("engine", ""))
    if engine in _CLEANUP:
        await run_in_threadpool(remote_record.forget_all, engine)
    return _back("forgotten")


@router.post("/cloud/remove")
async def remove_key(request: Request):
    form = await request.form()
    engine = str(form.get("engine", ""))
    if not await run_in_threadpool(_nothing_left, engine):
        return _back("still_on")
    if engine == ENGINE_COLAB:
        names = (cloud_secrets.COLAB_TOKEN, cloud_secrets.COLAB_CLIENT)
    else:
        names = (KEY_OF_ENGINE[engine],) if engine in KEY_OF_ENGINE else ()
    for name in names:
        cloud_secrets.remove(name)
    return _back("removed")


@router.post("/cloud/colab/client")
async def save_colab_client(request: Request):
    form = await request.form()
    try:
        client = colab_api.read_client(str(form.get("client", "")))
    except ValueError:
        return _back("bad_client")
    if not await run_in_threadpool(_nothing_left, ENGINE_COLAB):
        return _back("still_on")
    try:
        cloud_secrets.remove(cloud_secrets.COLAB_TOKEN)  # belongs to the previous client
        cloud_secrets.save(cloud_secrets.COLAB_CLIENT, json.dumps(client))
    except OSError:
        return _back("not_saved")
    return _back("saved_client")


@router.post("/cloud/colab/connect")
def connect_colab():
    """Takes the person to Google's own page, where they allow the access."""
    try:
        return RedirectResponse(colab_api.begin_sign_in(), status_code=303)
    except (colab_api.ColabError, OSError):
        return _back("bad_client")
