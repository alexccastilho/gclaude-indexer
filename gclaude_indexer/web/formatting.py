# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Date/time formatting for display in the interface:
the stored value stays ISO 8601 (standard format, sortable, no
ambiguity — never changes), but the screen always shows the customary
format of the language chosen at the moment of display.
"""

from __future__ import annotations

from datetime import datetime


def _to_datetime(value: str | datetime | None) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def format_datetime(value: str | datetime | None, language: str) -> str:
    dt = _to_datetime(value)
    if dt is None:
        return "-"
    if language == "en":
        return dt.strftime("%m/%d/%Y %I:%M:%S %p")
    # pt-BR and es-ES: DD/MM/YYYY, 24-hour clock.
    return dt.strftime("%d/%m/%Y %H:%M:%S")


def format_date(value: str | datetime | None, language: str) -> str:
    dt = _to_datetime(value)
    if dt is None:
        return "-"
    if language == "en":
        return dt.strftime("%m/%d/%Y")
    return dt.strftime("%d/%m/%Y")


def _format_time(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}min {seconds}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}min"
