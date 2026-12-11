# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Translation, when it is shown, of an error text that was stored.

The message of an exception goes through places that only carry plain text:
a worker process, `file.error` in `project.db`, the parameters of an event.
The text stays stored exactly as it was raised (old projects hold it, and
`db.py` looks for `ocrmypdf falhou` in it) and is recognized on the way out:
each `error_text.*` entry of `i18n.py` is a template, and a text that matches
it in any of the languages is rendered in the one asked for. What matches
nothing (a message of Windows or of a library) is shown as it is.
"""

from __future__ import annotations

import re
from functools import lru_cache

from .i18n import _TRANSLATIONS, translate

KEY_PREFIX = "error_text."
# Event parameters that carry an error text. `errors` is a list joined
# with `ERROR_SEPARATOR`.
ERROR_PARAMS = frozenset({"error", "errors"})
ERROR_SEPARATOR = "; "
_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def _pattern(template: str) -> re.Pattern[str]:
    pieces = _PLACEHOLDER.split(template)
    source = "".join(
        f"(?P<{piece}>.*)" if position % 2 else re.escape(piece) for position, piece in enumerate(pieces)
    )
    return re.compile(source, re.DOTALL)


@lru_cache(maxsize=1)
def _patterns() -> list[tuple[re.Pattern[str], str]]:
    """`(pattern, key)`, the most specific template first: "could not start
    LibreOffice" before "could not start {program}"."""
    found = [
        (len(_PLACEHOLDER.sub("", template)), _pattern(template), key)
        for table in _TRANSLATIONS.values()
        for key, template in table.items()
        if key.startswith(KEY_PREFIX)
    ]
    found.sort(key=lambda entry: entry[0], reverse=True)
    return [(pattern, key) for _length, pattern, key in found]


@lru_cache(maxsize=1024)
def _localized(text: str, language: str) -> str:
    for pattern, key in _patterns():
        match = pattern.fullmatch(text)
        if match:
            params = {name: _localized(value, language) for name, value in match.groupdict().items()}
            return translate(language, key, **params)
    return text


def localize_error(text: str | None, language: str) -> str:
    """`text` in `language`, when it is one of the program's own errors."""
    return _localized(text, language) if text else ""


def localize_param(name: str, value: object, language: str) -> object:
    """An event parameter: translated when it carries an error text."""
    if name not in ERROR_PARAMS or not isinstance(value, str):
        return value
    if name == "errors":
        return ERROR_SEPARATOR.join(localize_error(piece, language) for piece in value.split(ERROR_SEPARATOR))
    return localize_error(value, language)
