# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Search by subject in the output folder, from the command line.

It is what Claude Code runs when someone asks "quais leis tratam de
saneamento" (which laws deal with sanitation): the same engine as the
"Search the collection" screen (`fulltext`, FTS5), with the output in
Markdown to be read by a model. The `buscar.bat` that
`artifacts.generate_search_launcher` writes in the output folder calls this
module with the folder itself as the first argument:

    buscar.bat saneamento
    buscar.bat "segurança alimentar" --so-legislacao --limite 30
    buscar.bat saneamento --lexml

When no norm in the collection cites the term, or with `--lexml`, it also
queries LexML (`lexml.py`) and lists what comes back as "outside the
collection". With no network, or with the Senate's verification in the way,
it says what happened and gives the link to open in the browser; the local
part comes out all the same.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from pathlib import Path

from . import lexml
from .artifacts import legislation_file_test, norm_links_by_file
from .fulltext import MATCH_END, MATCH_START
from .fulltext import search as fulltext_search
from .i18n import DEFAULT_LANGUAGE, translate, valid_language
from .output_names import NORMS_FILENAME
from .paths import PROJECT_DB_NAME
from .project import read_project

# The filters by group and by legislation apply after the FTS query, which
# sorts by relevance: more is asked for than is shown, so that the filter
# does not return an empty page when the requested group is further down.
FETCH_FACTOR = 5
# Excerpts per file: three are enough to say "this is the norm" and open
# the right file; the whole output is meant to be read by a model, and 21
# excerpts of the same decree (a measured case) only spend context.
EXCERPTS_PER_FILE = 3
LEXML_LIMIT = 10


def _snippet(text: str) -> str:
    """The FTS5 excerpt on a single line, with the term in bold."""
    line = " ".join(text.replace(MATCH_START, "**").replace(MATCH_END, "**").split())
    return line.replace("** **", " ")


def run(
    output_folder: Path | str, term: str, group: str | None, only_legislation: bool, limit: int,
    lexml_flag: bool, language: str, lexml_search: Callable[..., lexml.LexmlResult] = lexml.search,
) -> str:
    """The result in Markdown: the "In the collection" section and, when
    queried, the LexML section. `lexml_search` can be injected so that the
    test suite never goes out to the network."""
    t = lambda key, **kw: translate(language, key, **kw)  # noqa: E731
    limit = max(1, limit)
    # Read-only: the command runs from the output folder, possibly while
    # another computer holds the project lock.
    config, conn = read_project(Path(output_folder))
    try:
        is_norm_file = legislation_file_test(conn)
        links = norm_links_by_file(conn)
        hits, total = fulltext_search(conn, term, limit=max(limit * FETCH_FACTOR, 100))
    finally:
        conn.close()

    # One entry per file, in the order of each file's best excerpt.
    # Otherwise a term can return several excerpts of the same decree
    # before any other norm; "quais leis tratam de X" (which laws deal with
    # X) wants the list of norms, with the excerpts under each one.
    files: dict[tuple[str | None, str], dict] = {}
    for hit in hits:
        is_norm = is_norm_file(hit.group_key, hit.name)
        if group and hit.group_key != group:
            continue
        if only_legislation and not is_norm:
            continue
        entry = files.setdefault((hit.group_key, hit.relative_path), {"hit": hit, "is_norm": is_norm, "excerpts": []})
        if len(entry["excerpts"]) < EXCERPTS_PER_FILE:
            entry["excerpts"].append(hit)
    norms_in_collection = sum(1 for entry in files.values() if entry["is_norm"])
    shown = list(files.values())[:limit]

    filters = []
    if group:
        filters.append(t("buscar.filter_group", group=group))
    if only_legislation:
        filters.append(t("buscar.filter_legislation"))

    lines = [f"# {t('buscar.title', term=term)}", ""]
    if filters:
        lines += [t("buscar.filters", filters="; ".join(filters)), ""]
    lines += [f"## {t('buscar.local_title', files=len(shown), total=total)}", ""]
    if not shown:
        lines.append(t("buscar.local_empty"))
    for entry in shown:
        hit = entry["hit"]
        lines.append(f"- **{hit.name}**; {t('buscar.group')}: {hit.group_key or '?'}; `{hit.relative_path}`")
        if entry["is_norm"]:
            url = links.get((hit.group_key, hit.name))
            lines.append(f"  {t('buscar.norm_link')}: {url or t('buscar.norm_unknown', norms=NORMS_FILENAME)}")
        for excerpt in entry["excerpts"]:
            where = []
            if excerpt.locator:
                where.append(excerpt.locator)
            if excerpt.line:
                where.append(t("search.line", line=excerpt.line))
            if excerpt.struck:
                where.append(t("search.struck"))
            prefix = f"[{', '.join(where)}] " if where else ""
            lines.append(f"  > {prefix}{_snippet(excerpt.snippet)}")

    if lexml_flag or norms_in_collection == 0:
        result = lexml_search(term, limit=LEXML_LIMIT)
        lines += ["", f"## {t('search.lexml_title')}", ""]
        if result.status == "ok" and result.records:
            for record in result.records:
                line = f"- **{record.title}**"
                if record.date:
                    line += f" ({record.date})"
                line += f"; {t('search.lexml_outside')}; {record.url}"
                lines.append(line)
                if record.description:
                    lines.append(f"  > {record.description}")
        elif result.status == "ok":
            lines.append(t("search.lexml_empty"))
        else:
            lines.append(f"{t('search.lexml_' + result.status)} {result.search_url}")
    return "\n".join(lines) + "\n"


def _help_language(argv: list[str]) -> str:
    """The `--language` (or `--idioma`) of `argv`, or the default one."""
    for position, argument in enumerate(argv):
        option, separator, value = argument.partition("=")
        if option in ("--language", "--idioma"):
            return valid_language(value if separator else next(iter(argv[position + 1:]), None))
    return DEFAULT_LANGUAGE


def main(argv: list[str] | None = None) -> int:
    # Before the arguments: the help and the argument errors have accents.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    # The help is printed while the arguments are parsed, so the language
    # is read before them.
    language = _help_language(sys.argv[1:] if argv is None else argv)
    t = lambda key: translate(language, f"buscar.help.{key}")  # noqa: E731

    # No abbreviations: each option has two spellings, and a short form that
    # fits both, or another option added later, would be ambiguous.
    parser = argparse.ArgumentParser(
        allow_abbrev=False,
        prog="buscar", description=t("description"),
    )
    parser.add_argument("folder", help=t("folder"))
    parser.add_argument("term", nargs="+", help=t("term"))
    # The Portuguese spellings are the ones the generated `buscar.bat` and
    # the instructions in each output folder teach: they stay as aliases.
    parser.add_argument("--group", "--grupo", dest="group", default=None, help=t("group"))
    parser.add_argument("--legislation-only", "--so-legislacao", dest="legislation_only", action="store_true",
                        help=t("legislation"))
    parser.add_argument("--limit", "--limite", dest="limit", type=int, default=20,
                        help=t("limit"))
    parser.add_argument("--lexml", action="store_true", help=t("lexml"))
    parser.add_argument("--language", "--idioma", dest="language", default=DEFAULT_LANGUAGE,
                        choices=("pt", "en", "es"), help=t("language"))
    args = parser.parse_args(argv)
    folder = Path(args.folder)
    if not (folder / PROJECT_DB_NAME).exists():
        print(translate(args.language, "buscar.no_project", folder=str(folder), db=PROJECT_DB_NAME), file=sys.stderr)
        return 2
    print(run(
        folder, " ".join(args.term), args.group, args.legislation_only, args.limit, args.lexml, args.language,
    ), end="")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
