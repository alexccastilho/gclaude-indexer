# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Client of LexML, the legislative information network of the Senate.

Answers the question "which federal norms deal with X" when the norm is not
in the collection's folder: the search by topic (`search_cli`) and the
collection search screen call `search()` and list whatever comes, marked
as outside the collection.

Limitation measured at the end of 2026: both the SRU (`/busca/SRU`) and the
search page answer programs with the Senate's "Verificação de segurança"
page, an HTML page that asks for a browser. Getting around it is not an
option. This client recognises it and returns `status="challenge"` with the
search link for the person to open in the browser; if LexML answers
programs again, the same code lists the norms with no change. No query
happens during indexing: only when someone searches.
"""

from __future__ import annotations

import http.client
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import quote, urlencode
from xml.etree import ElementTree as ET

SRU_URL = "https://www.lexml.gov.br/busca/SRU"
SEARCH_PAGE_URL = "https://www.lexml.gov.br/busca/search?keyword={term}"
URN_PAGE_URL = "https://www.lexml.gov.br/urn/{urn}"
# The title of the page the Senate returns to programs.
CHALLENGE_MARK = "verificação de segurança"
# 10 s: the SRU, when it answers, answers in less than 2 s; above 10 s it is
# the network, and the local search is already ready to be shown.
DEFAULT_TIMEOUT = 10.0
MAX_BODY_BYTES = 4 * 1024 * 1024
_USER_AGENT = "GClaude Indexer (https://github.com/alexccastilho/gclaude-indexer)"

Fetch = Callable[[str, float], bytes]


@dataclass(frozen=True)
class LexmlRecord:
    title: str
    date: str
    description: str
    urn: str
    url: str


@dataclass
class LexmlResult:
    """`status`: `ok` (a list, possibly empty), `challenge` (the Senate
    asked for a check in the browser), `offline` (no answer) or `error`
    (an answer that is not the SRU's XML). `search_url` is always filled
    in: it is what the person opens when the program cannot do it."""

    status: str
    records: list[LexmlRecord] = field(default_factory=list)
    search_url: str = ""
    detail: str = ""


def search_page_url(term: str) -> str:
    return SEARCH_PAGE_URL.format(term=quote(term))


def sru_url(term: str, limit: int) -> str:
    return SRU_URL + "?" + urlencode({
        "operation": "searchRetrieve", "version": "1.1", "query": term, "maximumRecords": max(1, limit),
    })


def _fetch(url: str, timeout: float) -> bytes:
    request = urllib.request.Request(url, headers={
        "User-Agent": _USER_AGENT,
        "Accept": "application/xml, text/xml;q=0.9, */*;q=0.1",
    })
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _records(root: ET.Element) -> list[LexmlRecord]:
    """The Dublin Core records of the answer, without depending on the
    namespace prefixes the server chooses."""
    records = []
    for record in root.iter():
        if _local_name(record.tag) != "record":
            continue
        found: dict[str, str] = {}
        for element in record.iter():
            name = _local_name(element.tag)
            if name in ("title", "date", "description", "identifier") and name not in found:
                found[name] = " ".join((element.text or "").split())
        title = found.get("title", "")
        if not title:
            continue
        urn = found.get("identifier", "")
        if urn.startswith("urn:lex:"):
            url = URN_PAGE_URL.format(urn=urn)
        elif urn.startswith(("http://", "https://")):
            url = urn
        else:
            url = search_page_url(title)
        records.append(LexmlRecord(
            title=title, date=found.get("date", ""), description=found.get("description", ""),
            urn=urn, url=url,
        ))
    return records


def search(term: str, limit: int = 10, timeout: float = DEFAULT_TIMEOUT, fetch: Fetch | None = None) -> LexmlResult:
    """Queries the LexML SRU for `term`. Never raises: every failure becomes
    a `status` with the search link to open in the browser. `fetch` exists
    for the tests, which never talk to the network."""
    term = " ".join((term or "").split())
    page_url = search_page_url(term)
    if not term:
        return LexmlResult(status="error", search_url=page_url, detail="termo vazio")
    do_fetch = fetch or _fetch
    try:
        body = do_fetch(sru_url(term, limit), timeout)
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
        return LexmlResult(status="offline", search_url=page_url, detail=str(exc))
    text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else str(body)
    lowered = text.lower()
    start = lowered.lstrip()[:200]
    # The mark only counts in an HTML page (at the start or in the <title>):
    # a summary from the SRU may mention "verificação de segurança"
    # (Lei 12.334, on dams) and is not the Senate's page.
    title = re.search(r"<title[^>]*>(.*?)</title>", lowered, re.S)
    if start.startswith(("<!doctype html", "<html")) or (title and CHALLENGE_MARK in title.group(1)):
        return LexmlResult(status="challenge", search_url=page_url)
    # The SRU never sends a DTD or entities; an XML that brings them is
    # something else (and they are how a hostile XML blows up a parser). It
    # also never goes beyond a few KB per record: above 4 MB it is not the
    # answer.
    if "<!doctype" in lowered or "<!entity" in lowered or len(body) > MAX_BODY_BYTES:
        return LexmlResult(status="error", search_url=page_url, detail="resposta fora do formato do SRU")
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        return LexmlResult(status="error", search_url=page_url, detail=f"XML inválido: {exc}")
    return LexmlResult(status="ok", records=_records(root)[:limit], search_url=page_url)
