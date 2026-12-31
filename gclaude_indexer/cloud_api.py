# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Hosted models called with the user's own key: Gemini (Google AI Studio),
Nemotron (NVIDIA) and the free model of OpenRouter. Standard library only.

`ask` answers one prompt or raises: `CloudStopError` when no other request
would work either (key refused, daily quota used up), `ModelAnswerError`
when only this prompt is the problem.
"""

from __future__ import annotations

import http.client
import json
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from .engine_local import Generation, ModelAnswerError
from .engine_names import ENGINE_GEMINI, ENGINE_NVIDIA, ENGINE_OPENROUTER

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models"
NVIDIA_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
OPENROUTER_URL = "https://openrouter.ai/api/v1"
REQUEST_TIMEOUT_S = 300
MAX_ATTEMPTS = 8
MAX_WAIT_S = 60.0
# Room for the answer of a full window (about 2,000 tokens) with a margin.
MAX_ANSWER_TOKENS = 16384


class CloudStopError(Exception):
    """The run cannot go on. `key`/`params`: the `log.cloud.*` text. Every
    window without an answer stays pending."""

    def __init__(self, key: str, **params):
        super().__init__(key)
        self.key, self.params = key, params


class RequestRefused(ModelAnswerError):
    """The service refused this request for a reason of its own (HTTP 4xx)."""

    def __init__(self, code: int):
        super().__init__(f"HTTP {code}")
        self.code = code


class Refusals:
    """Tells one refused window from a service that refuses everything (a
    country it does not serve, a parameter it dropped). Without it every
    window would end up "read" with nothing in it."""

    def __init__(self):
        self._answered = False
        self._in_a_row = 0
        self._lock = threading.Lock()

    def answered(self) -> None:
        with self._lock:
            self._answered, self._in_a_row = True, 0

    def refused(self, code: int) -> None:
        with self._lock:
            self._in_a_row += 1
            if not self._answered or self._in_a_row >= MAX_REFUSALS:
                raise CloudStopError("log.cloud.request_refused", code=code)


class CloudCancelled(Exception):
    """The user asked to stop while a request was waiting."""


@dataclass(frozen=True)
class Provider:
    requests_per_minute: float
    workers: int


# Gemini: 15 a minute is the free limit of the two models offered; one less
# leaves room for the clock. NVIDIA publishes no fixed number: 20 a minute
# never met a refusal. OpenRouter: 20 a minute over all the free models.
PROVIDERS = {
    ENGINE_GEMINI: Provider(14, 3), ENGINE_NVIDIA: Provider(20, 3), ENGINE_OPENROUTER: Provider(18, 3),
}
# Requests refused in a row that mean "it will refuse all of them".
MAX_REFUSALS = 8


class Pace:
    """Spaces the requests of every thread evenly."""

    def __init__(self, requests_per_minute: float):
        self._gap = 60 / requests_per_minute
        self._next = 0.0
        self._lock = threading.Lock()

    def reserve(self) -> float:
        """Seconds to wait before the next request."""
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next)
            self._next = slot + self._gap
            return slot - now


def _gemini_request(model: str, key: str, prompt: str, schema: dict | None):
    settings: dict = {
        "temperature": 0, "maxOutputTokens": MAX_ANSWER_TOKENS, "responseMimeType": "application/json",
        "thinkingConfig": {"thinkingLevel": "minimal"},
    }
    if schema:
        settings["responseJsonSchema"] = schema
    return (
        f"{GEMINI_URL}/{model}:generateContent", {"x-goog-api-key": key},
        {"contents": [{"role": "user", "parts": [{"text": prompt}]}], "generationConfig": settings},
    )


def _nvidia_request(model: str, key: str, prompt: str, schema: dict | None):
    if schema:
        prompt += "\n\nResponda só com JSON válido, sem cercas de código, neste esquema:\n" + json.dumps(schema)
    return (
        NVIDIA_URL, {"Authorization": f"Bearer {key}"},
        {"model": model, "messages": [{"role": "user", "content": prompt}], "temperature": 0,
         "max_tokens": MAX_ANSWER_TOKENS, "chat_template_kwargs": {"enable_thinking": False}},
    )


def _openrouter_request(model: str, key: str, prompt: str, schema: dict | None):
    body = {
        "model": model, "messages": [{"role": "user", "content": prompt}], "temperature": 0,
        # This model refuses (HTTP 400) to have its reasoning turned off.
        "max_tokens": MAX_ANSWER_TOKENS, "reasoning": {"effort": "low", "exclude": True},
        # Only a provider that says it does not keep the texts for training.
        "provider": {"data_collection": "deny"},
    }
    if schema:
        body["response_format"] = {
            "type": "json_schema", "json_schema": {"name": "pages", "strict": True, "schema": _closed(schema)},
        }
    return f"{OPENROUTER_URL}/chat/completions", {"Authorization": f"Bearer {key}"}, body


def _closed(schema):
    """The same schema with `additionalProperties: false`, which the strict
    mode asks for in every object."""
    if isinstance(schema, list):
        return [_closed(part) for part in schema]
    if not isinstance(schema, dict):
        return schema
    closed = {name: _closed(part) for name, part in schema.items()}
    return {**closed, "additionalProperties": False} if schema.get("type") == "object" else closed


def _generation(text: str, read: int, written: int, cut: bool) -> Generation:
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    # "length" with the cap reached is what `LocalEngine._attempt` takes as a
    # cut answer, and splits the window.
    return Generation(
        text=text, prompt_tokens=read, response_tokens=MAX_ANSWER_TOKENS if cut else written,
        done_reason="length" if cut else "stop", num_predict=MAX_ANSWER_TOKENS,
    )


def _gemini_answer(data: dict) -> Generation:
    candidates = data.get("candidates") or []
    reason = candidates[0].get("finishReason") if candidates else "PROMPT_BLOCKED"
    if reason not in ("STOP", "MAX_TOKENS"):
        raise ModelAnswerError(f"Gemini: {reason}")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    usage = data.get("usageMetadata") or {}
    return _generation(
        "".join(part.get("text", "") for part in parts if not part.get("thought")),
        int(usage.get("promptTokenCount") or 0), int(usage.get("candidatesTokenCount") or 0), reason == "MAX_TOKENS",
    )


def _chat_answer(data: dict) -> Generation:
    choices = data.get("choices") or []
    reason = choices[0].get("finish_reason") if choices else "empty"
    if reason not in ("stop", "length"):
        raise ModelAnswerError(f"answer: {reason}")
    usage = data.get("usage") or {}
    return _generation(
        (choices[0].get("message") or {}).get("content") or "",
        int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0), reason == "length",
    )


_REQUESTS = {ENGINE_GEMINI: _gemini_request, ENGINE_NVIDIA: _nvidia_request,
             ENGINE_OPENROUTER: _openrouter_request}
_ANSWERS = {ENGINE_GEMINI: _gemini_answer, ENGINE_NVIDIA: _chat_answer, ENGINE_OPENROUTER: _chat_answer}


def _retry_after(headers, body: str) -> float:
    found = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', body)
    value = found.group(1) if found else (headers.get("Retry-After") if headers else None)
    try:
        return min(MAX_WAIT_S, float(value))
    except (TypeError, ValueError):
        return 0.0


def _check_refusal(code: int, body: str, model: str) -> None:
    """Raises when trying again would not help."""
    if code in (401, 403) or "API_KEY_INVALID" in body:
        raise CloudStopError("log.cloud.key_refused", code=code)
    if code == 404 and "data policy" in body:
        raise CloudStopError("log.cloud.data_policy")
    if code == 404:
        raise CloudStopError("log.cloud.model_unavailable", model=model)
    if code in (402,) or (code == 429 and re.search(r"PerDay|per-day", body)):
        raise CloudStopError("log.cloud.quota_used_up", model=model)
    if code != 429 and code < 500:
        raise RequestRefused(code)


def ask(engine: str, model: str, key: str, prompt: str, schema: dict | None = None, *,
        pace: Pace | None = None, cancelled=lambda: False, attempts: int = MAX_ATTEMPTS) -> Generation:
    url, headers, body = _REQUESTS[engine](model, key, prompt, schema)
    payload = json.dumps(body).encode("utf-8")
    problem = ""
    for attempt in range(attempts):
        _wait(pace.reserve() if pace else 0.0, cancelled)
        delay = min(MAX_WAIT_S, 5.0 * 2 ** attempt)
        request = urllib.request.Request(
            url, data=payload, method="POST", headers={**headers, "Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_S) as response:
                data = json.loads(response.read().decode("utf-8"))
            fault = data.get("error") if isinstance(data, dict) else None
            if not fault:
                return _ANSWERS[engine](data)
            # OpenRouter reports a fault of the model's host inside a 200.
            code = int(fault.get("code") or 500) if isinstance(fault, dict) else 500
            _check_refusal(code, json.dumps(fault), model)
            problem = f"HTTP {code}"
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", "replace")
            _check_refusal(exc.code, text, model)
            problem = f"HTTP {exc.code}"
            delay = _retry_after(exc.headers, text) or delay
        except (OSError, ValueError, http.client.HTTPException) as exc:
            problem = type(exc).__name__
        if attempt + 1 < attempts:
            _wait(delay, cancelled)
    raise CloudStopError("log.cloud.service_down", error=problem, attempts=attempts)


def check_key(engine: str, model: str, key: str) -> None:
    """Raises `CloudStopError` when the key does not work. Of OpenRouter, asks
    about the key itself: a question to the model would spend one of the 50
    free requests of the day."""
    if engine != ENGINE_OPENROUTER:
        ask(engine, model, key, 'Responda só: {"ok": true}', attempts=1)
        return
    request = urllib.request.Request(f"{OPENROUTER_URL}/key", headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        _check_refusal(exc.code, "", model)
        raise CloudStopError("log.cloud.service_down", error=f"HTTP {exc.code}", attempts=1) from None
    except (OSError, http.client.HTTPException) as exc:
        raise CloudStopError("log.cloud.service_down", error=type(exc).__name__, attempts=1) from None


def _wait(seconds: float, cancelled) -> None:
    limit = time.monotonic() + seconds
    while True:
        if cancelled():
            raise CloudCancelled()
        left = limit - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(0.5, left))
