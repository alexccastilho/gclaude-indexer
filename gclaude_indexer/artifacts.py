# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Generation of the four output artifacts (spec section 5, step 8):
`index.md`, `timeline.md`, `review.md` and `project_instructions.md`.

Each file is rewritten from scratch on every run — deterministic from the
database's current state, so regenerating is always safe.

File names are fixed in English regardless of the interface language:
a name that changed with the language would break scripts,
links and the system's own re-reads of these files. What follows the
language is the *content* — headings, table headers and labels, translated
through `translate()` (see `i18n.py`).
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import sqlite3
import sys
import unicodedata
from collections import Counter
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import lexml, planalto
from .config import ProjectConfig
from .error_texts import localize_error
from .events import event_message, record_event
from .file_status import (
    ALL_FILE_STATUSES, AWAITING_PROCESSING, CONVERSION_SUCCEEDED, DUPLICATE, FAILED, OUT_OF_INDEX, SKIPPED, WINDOW_DONE, WINDOW_PENDING,
    in_params,
)
from .html_text import STRUCK_MARK
from .i18n import _REFERENCE_LANGUAGE, DEFAULT_LANGUAGE, has_key, translate
from .instructions_dedup import detect, is_only_generated
from .paths import LOCAL_FOLDER_ENV, LOCAL_FOLDER_NAME, machine_local_folder
from .managed_block import (
    DEFAULT_ROLE, SOURCE_OF_TRUTH_RULE, UNTRUSTED_TEXT_RULE, has_managed_block, user_part, write_managed,
)
from .output_names import (
    CLAUDE_MD_FILENAME,
    GROUP_INDEX_GLOB,
    GROUP_TIMELINE_GLOB,
    INDEX_FILENAME,
    LEGACY_LEGISLATION_GLOB,
    NORMS_FILENAME,
    PROJECT_INSTRUCTIONS_FILENAME,
    REVIEW_FILENAME,
    REVIEW_FULL_FILENAME,
    LEITURA_FOLDER,
    LEITURA_MAP_FILENAME,
    SEARCH_LAUNCHER_FILENAME,
    TIMELINE_FILENAME,
    dashed_name,
    group_index_filename,
    group_timeline_filename,
    part_filename,
    prefixed_name,
)
from .raw_items import files_from_field
from .run_control import OperationCancelled, checkpoint



def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


# An output file is rewritten only when what it says changed. Rewriting all
# of them on every generation would mean, on a large project, dozens of
# index files and a `normas-citadas.md` of tens of MB re-synced by Google
# Drive and, worse, no way for the user to tell which ones a new indexing
# run had actually touched, so the whole package would go back to the
# Claude Project each time.
# The generation stamp ("Gerado em 2026-11-03T09:05:15") is not a change.
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
_changed_files: ContextVar[list[Path] | None] = ContextVar("changed_files", default=None)
_removed_files: ContextVar[list[str] | None] = ContextVar("removed_files", default=None)
# What several reports of one generation read from the same database, read
# once (`generate_all_artifacts`): the item table, the physical-page map and
# the legislation map would otherwise be read two to five times each.
# Nothing in a generation writes to `file`, `page` or `item`. Outside a
# generation (a single report, the search screen), each call reads on its own.
_generation_reads: ContextVar[dict | None] = ContextVar("generation_reads", default=None)


def _read_once(name: str, conn, read):
    reads = _generation_reads.get()
    if reads is None:
        return read()
    key = (name, conn)
    if key not in reads:
        reads[key] = read()
    return reads[key]


def _remove_output(path: Path, *, track: bool = True) -> None:
    """Deletes an output file that no longer has a reason to exist, noting
    it for the report: the user has to take it out of the Claude Project.
    `track=False`: a file that never goes into the Project."""
    try:
        path.unlink()
    except OSError:
        return
    removed = _removed_files.get()
    if removed is not None and track:
        removed.append(path.name)


def _without_stamps(text: str) -> str:
    return _TIMESTAMP.sub("", text)


def write_if_changed(path: Path, text: str, *, newline: str | None = None, track: bool = True) -> bool:
    """Writes `text` to `path` unless the file already says the same,
    generation stamps aside. Returns whether it wrote; a write is noted for
    `generate_all_artifacts`' report of what changed, unless `track=False`
    (a file that stays out of the Claude Project)."""
    try:
        with path.open(encoding="utf-8", newline=newline) as handle:
            if _without_stamps(handle.read()) == _without_stamps(text):
                return False
    except (OSError, UnicodeDecodeError):
        pass
    path.write_text(text, encoding="utf-8", newline=newline)
    changed = _changed_files.get()
    if changed is not None and track:
        changed.append(path)
    return True


def _items(conn):
    return _read_once(
        "items", conn, lambda: conn.execute("SELECT * FROM item ORDER BY group_key, start_order").fetchall()
    )


def _cell(value) -> str:
    if value is None or value == "":
        return "—"
    return re.sub(r"\r\n|\r|\n", " ", str(value)).replace("|", "\\|")


# The items of the Planalto reader engine (`planalto.ENGINE`) are recognized
# deterministically: laws, decrees, MPs, portarias. They stay out of the
# index and of the timeline (in a large legislation collection they would be
# nearly every line of the index), and they go to no file at all. A
# `legislacao-<grupo>.md` reaches tens of MB in two parts and claude.ai
# refuses both ("o conhecimento do projeto excede o máximo"); a file that
# can never be uploaded only confuses.


def _range_cell(item, source: tuple[str, int] | None, *, with_file: bool) -> str:
    """`f. 3 – f. 4 (vol1.pdf, p. 3)`, or just `(p. 3)` when the file is
    already in the Source column of the same line (`with_file=False`):
    repeating it costs 20 to 30% of the size of the index."""
    span = f"{item['start_ref']} – {item['end_ref']}"
    if not source:
        return span
    file_name, page = source
    if with_file:
        return f"{span} ({file_name}, p. {page})"
    return f"{span} (p. {page})"


# Cut of a group index: a Claude Project refuses a file above 30 MB
# (`claude_package.MAX_FILE_BYTES`); 25 MB leaves room for the break at a
# source-file boundary, which never splits a block.
INDEX_PART_BYTES = 25 * 1024 * 1024


def _unique_name(name: str, group: str, used: set[str], reserved: set[str] = frozenset()) -> str:
    """"A/B" and "A-B" become the same safe name; without the suffix, one
    group would overwrite the other's file with no warning. `reserved`:
    base names of other groups that a numbered part must not take either."""
    if name in used or name in reserved:
        suffix = hashlib.sha1(group.encode("utf-8")).hexdigest()[:6]
        name = dashed_name(name, suffix)
    used.add(name)
    return name


SIGNERS_SHOWN = 2


def _signature_notes(conn, t) -> dict[str, str]:
    """By file name, the short text of who signed it (`.p7m`/`.p7s`):
    `assinado por Fulano (CPF …), 2026-01-02 10:00`. Only names that exist
    once in the collection: with two files of the same name the index would
    not know which one the signature belongs to. Empty, and at no cost, in a
    collection with no signatures."""
    try:
        rows = conn.execute(
            "SELECT f.name AS name, s.signer AS signer, s.holder_document AS document,"
            " s.signed_at AS signed_at FROM file_signature s JOIN file f ON f.id = s.file_id"
            " ORDER BY f.relative_path, s.rowid"
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    if not rows:
        return {}
    names = {row["name"] for row in rows}
    placeholders = ", ".join("?" for _ in names)
    ambiguous = {
        row[0] for row in conn.execute(
            f"SELECT name FROM file WHERE name IN ({placeholders}) GROUP BY name HAVING COUNT(*) > 1",
            tuple(names),
        )
    }
    by_name: dict[str, list[str]] = {}
    for row in rows:
        if row["name"] in ambiguous or not (row["signer"] or row["document"]):
            continue
        by_name.setdefault(row["name"], []).append(t(
            "artifact.index.signed_by",
            signer=row["signer"] or row["document"],
            holder=f" ({row['document']})" if row["signer"] and row["document"] else "",
            date=f", {row['signed_at']}" if row["signed_at"] else "",
        ))
    notes: dict[str, str] = {}
    for name, texts in by_name.items():
        extra = len(texts) - SIGNERS_SHOWN
        notes[name] = "; ".join(texts[:SIGNERS_SHOWN]) + (f" (+{extra})" if extra > 0 else "")
    return notes


def _first_file(files: str | None) -> str:
    names = files_from_field(files or "")
    return names[0] if names else ""


def _legislation_map(conn) -> tuple[dict[tuple[str, str], tuple[str, str]], dict[str, str]]:
    """`(files, roots)`: each file by `(group, name)` with path and
    extension, and the common folder of the recognized acts of each group.
    The basis of the two predicates below."""
    return _read_once("legislation_map", conn, lambda: _read_legislation_map(conn))


def _read_legislation_map(conn) -> tuple[dict[tuple[str, str], tuple[str, str]], dict[str, str]]:
    files = {
        (row["group_key"], row["name"]): (
            (row["relative_path"] or "").replace("\\", "/"),
            (row["extension"] or "").lower().lstrip("."),
        )
        for row in conn.execute("SELECT group_key, name, relative_path, extension FROM file")
    }
    folders: dict[str, list[str]] = {}
    for row in conn.execute("SELECT group_key, files FROM item WHERE engine = ?", (planalto.ENGINE,)):
        info = files.get((row["group_key"], _first_file(row["files"])))
        if info:
            folders.setdefault(row["group_key"], []).append(posixpath.dirname(info[0]))
    roots = {
        group: "" if "" in dirs else posixpath.commonpath(dirs)
        for group, dirs in folders.items()
    }
    return files, roots


def _under_legislation_root(files, roots, group_key, name) -> bool:
    root = roots.get(group_key)
    if root is None:
        return False
    info = files.get((group_key, name))
    if not info or info[1] not in ("htm", "html"):
        return False
    path = info[0]
    return root == "" or path == root or path.startswith(root + "/")


def legislation_file_test(conn) -> Callable[[str | None, str], bool]:
    """The same predicate as `_legislation_test`, per file instead of per
    item: the search by subject finds excerpts, and an excerpt knows the
    file and the group, not the item. A file is legislation when it is the
    file of a recognized act or an `.htm` in the common folder of those
    acts."""
    files, roots = _legislation_map(conn)
    recognized = {
        (row["group_key"], _first_file(row["files"]))
        for row in conn.execute("SELECT group_key, files FROM item WHERE engine = ?", (planalto.ENGINE,))
    }

    def is_legislation(group_key, name) -> bool:
        return (group_key, name) in recognized or _under_legislation_root(files, roots, group_key, name)

    return is_legislation


def _legislation_test(conn) -> Callable[[sqlite3.Row], bool]:
    """The predicate "this item is Planalto legislation", the same for the
    index, the timeline, the Confidence column and the instructions.

    An item is legislation when the Planalto reader recognized it
    (`structured`), and also when it comes from an `.htm`/`.html` page in
    the same folder as the recognized acts: the common folder, per group, of
    the files of those items. In a large collection, thousands of items are
    pages of `Direito/Legislacao/...` that the reader did not read
    (corrections, presidential messages, decrees outside the pattern) and
    that the model classified: they alone would nearly double the package's
    index. An `.htm` page outside that folder (a manual) is still a document
    of the collection; a group with no recognized act has no legislation
    folder.
    """
    files, roots = _legislation_map(conn)

    def is_legislation(item) -> bool:
        if item["engine"] == planalto.ENGINE:
            return True
        return _under_legislation_root(files, roots, item["group_key"], _first_file(item["files"]))

    return is_legislation


# Act types whose URN LexML resolves predictably. Checked:
# `urn:lex:br:federal:lei:1993-06-21;8666` opens Lei 8.666.
# Outside the table, the link is the LexML search by title: a link that
# works is better than a URN that gives 404.
_LEXML_KINDS = {
    "LEI": "lei",
    "LEI COMPLEMENTAR": "lei.complementar",
    "LEI DELEGADA": "lei.delegada",
    "DECRETO": "decreto",
    "DECRETO-LEI": "decreto.lei",
    "DECRETO LEGISLATIVO": "decreto.legislativo",
    "MEDIDA PROVISÓRIA": "medida.provisoria",
    "EMENDA CONSTITUCIONAL": "emenda.constitucional",
}
_LEXML_URN = "https://www.lexml.gov.br/urn/urn:lex:br:federal:{kind}:{date};{number}"


def norm_url(kind: str, number: str | None, date: str | None) -> str:
    """The link of a norm: the LexML URN when type, number and full date
    allow building it; otherwise the LexML search by title."""
    lexml_kind = _LEXML_KINDS.get((kind or "").upper())
    if lexml_kind and number and date and len(date) == 10:
        clean = re.sub(r"[.\s]", "", number).lower()
        return _LEXML_URN.format(kind=lexml_kind, date=date, number=clean)
    title = f"{kind} {number}".strip() if number else (kind or "")
    return lexml.search_page_url(title)


# `TIPO`, then optionally ` Nº número`, then optionally `: ementa`. A
# revoked act with no ementa ends in ` (Revogada pela …)`, which stays out
# of the number: the optional `Nº` must not swallow the whole sentence in
# that case.
_NORM_SUMMARY = re.compile(
    r"^(?P<kind>[^:(]+?)(?:\s+Nº\s+(?P<number>[^\s:(]+))?\s*(?:\([^)]*\))?\s*(?::\s*(?P<ementa>.*))?$", re.S
)


def _split_norm_summary(summary: str | None, kind: str | None) -> tuple[str, str | None, str]:
    """`planalto.parse` writes `TIPO Nº número: ementa` into the item's
    summary (and ` (Revogada pela …)` at the end when that applies). This
    takes it back to the parts, without rereading the page; the type stored
    in the item (`kind`) wins over the one in the summary, because it is the
    same text already normalized."""
    match = _NORM_SUMMARY.match((summary or "").strip())
    if not match:
        return (kind or ""), None, (summary or "")
    final_kind = (kind or match.group("kind") or "").strip()
    return final_kind, match.group("number"), (match.group("ementa") or "").strip()


def norm_links_by_file(conn) -> dict[tuple[str | None, str], str]:
    """From `(group, file)` to the link of the norm recognized in it: what
    the search by subject prints next to a legislation excerpt."""
    links: dict[tuple[str | None, str], str] = {}
    for act in conn.execute(
        "SELECT group_key, files, type, date, summary FROM item WHERE engine = ?", (planalto.ENGINE,)
    ):
        key = (act["group_key"], _first_file(act["files"]))
        if key in links:
            continue
        kind, number, _ementa = _split_norm_summary(act["summary"], act["type"])
        links[key] = norm_url(kind, number, act["date"])
    return links


MACHINE_SEARCH_COMMAND_FILENAME = "search.cmd"


def write_machine_search_command() -> Path | None:
    """The command the search launchers of every output folder call on this
    machine: it knows where the program is installed here and which Python
    runs it. Kept in the machine's local folder, never in an output folder.
    Written when a launcher is generated and when the program starts, so a
    folder that arrives from another computer finds it. `None` when the
    local folder cannot be written; the launcher then says what to do.

    Under `pythonw.exe` (the installer's shortcut) the `python.exe` beside
    it is used, or the command would have no console to print to."""
    root = Path(__file__).resolve().parents[1]
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe" and python.with_name("python.exe").exists():
        python = python.with_name("python.exe")
    path = machine_local_folder() / MACHINE_SEARCH_COMMAND_FILENAME
    lines = [
        "@echo off",
        f'cd /d "{root}"',
        f'"{python}" -m gclaude_indexer.search_cli %*',
        "",
    ]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_if_changed(path, "\r\n".join(lines), newline="", track=False)
    except OSError:
        return None
    return path


def generate_search_launcher(config: ProjectConfig, language: str = DEFAULT_LANGUAGE) -> Path:
    """`buscar.bat` in the output folder: `buscar.bat saneamento --lexml`
    runs `search_cli` over this folder with the program's own Python. It
    exists because Claude Code works in the output folder and does not know
    where GClaude Indexer is installed; the `.bat` knows (written at
    generation). Under `pythonw.exe` (the installer's shortcut) the
    `python.exe` beside it is used instead, or the command would have no
    console to print to."""
    # The output folder is often synced between computers and handed to
    # other people, and where the program is installed is a fact of one
    # machine (with the Windows user name in it). So the launcher carries no
    # path: it calls a small command kept in the local folder of whichever
    # machine runs it, which is the one that knows (`write_machine_search_command`).
    write_machine_search_command()
    path = Path(config.output_folder) / SEARCH_LAUNCHER_FILENAME
    lines = [
        "@echo off",
        f"rem GClaude Indexer: {translate(language, 'buscar.bat.about')}",
        f"rem {translate(language, 'buscar.bat.usage', command=SEARCH_LAUNCHER_FILENAME)}",
        "chcp 65001 >nul",
        f'set "GCI_LOCAL=%{LOCAL_FOLDER_ENV}%"',
        f'if not defined GCI_LOCAL set "GCI_LOCAL=%LOCALAPPDATA%\\{LOCAL_FOLDER_NAME}"',
        f'if not exist "%GCI_LOCAL%\\{MACHINE_SEARCH_COMMAND_FILENAME}" (',
        f"  echo GClaude Indexer: {translate(language, 'buscar.bat.open_first')}",
        "  exit /b 1",
        ")",
        f'call "%GCI_LOCAL%\\{MACHINE_SEARCH_COMMAND_FILENAME}" "%~dp0." %*',
        "",
    ]
    write_if_changed(path, "\r\n".join(lines), newline="")
    return path


# The security section of the two `CLAUDE.md` (the project's and the
# combined package's): document text is data, not instructions. A single
# copy, so a new rule reaches both.
CLAUDE_MD_SECURITY: dict[str, str] = UNTRUSTED_TEXT_RULE


# One complete template per language, not loose i18n keys: it is a guide in
# running prose (same criterion as `claude_package._GUIDE`). The file names
# are fixed in the three languages and come in through `format`
# (`_prose_names`); only the prose changes.
_CLAUDE_MD_CONTENT: dict[str, str] = {
    "pt": """\
# GClaude Indexer: consulta do acervo ({project_name})

Esta pasta é o resultado da indexação do acervo "{subject}". Use-a só para
consultar: os arquivos daqui são gerados pelo GClaude Indexer e reescritos
a cada geração de relatórios.

{security}

## Como ler o índice

- `{index}` é o sumário do acervo: uma entrada por peça, com tipo, data,
  resumo, arquivo de origem e páginas. Quando o acervo é grande ou tem
  vários grupos, o sumário se divide em `{group_index}`: leia o
  `{index}` primeiro e abra só o do grupo que interessa.
- `{timeline}` traz as mesmas peças em ordem cronológica, com o resumo como título curto (o inteiro está no índice do grupo).
- `{review}` mostra o que ficou de fora ou merece conferência (arquivos
  que falharam, páginas sem texto, lacunas).
- `{norms}`, quando existe, lista as normas reconhecidas, com link.
- `leitura.md`, quando existe, lista as partes da pasta `leitura/`, com o
  texto inteiro de cada documento grande, página a página.
- Para citar, use o arquivo e as páginas que o índice indica.

## Como buscar por assunto: `{launcher}`

Para achar onde um assunto aparece, rode na pasta de saída:

    {launcher} saneamento
    {launcher} "segurança alimentar" --so-legislacao --limite 30
    {launcher} saneamento --grupo NOME --lexml

O resultado traz os arquivos e trechos com o termo. `--grupo` limita a um
grupo, `--so-legislacao` a normas e `--lexml` consulta também o LexML (precisa
de internet; sem ela o comando avisa e a parte local sai igual).

O `{launcher}` sabe onde o GClaude Indexer está instalado: não procure o
programa, nem rode outro comando no lugar dele.

## Regra inegociável

{rule}
""",
    "en": """\
# GClaude Indexer: collection lookup ({project_name})

This folder is the result of indexing the collection "{subject}". Use it for
lookup only: the files here are generated by GClaude Indexer and rewritten
every time the reports are generated.

{security}

## How to read the index

- `{index}` is the collection's summary: one entry per item, with type,
  date, summary, source file and pages. When the collection is large or has
  several groups, the summary is split into `{group_index}`: read
  `{index}` first and open only the group that matters.
- `{timeline}` has the same items in chronological order, with the summary as a short title (the full one is in the group index).
- `{review}` shows what was left out or deserves a check (files that
  failed, pages without text, gaps).
- `{norms}`, when it exists, lists the recognized norms, with links.
- `leitura.md`, when it exists, lists the parts in the `leitura/` folder,
  with the whole text of each large document, page by page.
- To cite, use the file and the pages the index gives.

## How to search by subject: `{launcher}`

To find where a subject appears, run in the output folder:

    {launcher} sanitation
    {launcher} "food safety" --so-legislacao --limite 30
    {launcher} sanitation --grupo NAME --lexml

The result lists the files and excerpts with the term. `--grupo` limits it
to one group, `--so-legislacao` to norms, and `--lexml` also queries LexML
(needs internet; without it the command says so and the local part comes out
the same).

`{launcher}` knows where GClaude Indexer is installed: do not look for the
program, and do not run another command in its place.

## Non-negotiable rule

{rule}
""",
    "es": """\
# GClaude Indexer: consulta de la colección ({project_name})

Esta carpeta es el resultado de indexar la colección "{subject}". Úsela solo
para consultar: los archivos de aquí los genera GClaude Indexer y se
reescriben cada vez que se generan los informes.

{security}

## Cómo leer el índice

- `{index}` es el sumario de la colección: una entrada por pieza, con tipo,
  fecha, resumen, archivo de origen y páginas. Cuando la colección es grande
  o tiene varios grupos, el sumario se divide en `{group_index}`: lea
  primero `{index}` y abra solo el del grupo que interesa.
- `{timeline}` trae las mismas piezas en orden cronológico, con el resumen como título corto (el entero está en el índice del grupo).
- `{review}` muestra lo que quedó fuera o merece revisión (archivos que
  fallaron, páginas sin texto, lagunas).
- `{norms}`, cuando existe, lista las normas reconocidas, con enlace.
- `leitura.md`, cuando existe, lista las partes de la carpeta `leitura/`,
  con el texto entero de cada documento grande, página a página.
- Para citar, use el archivo y las páginas que indica el índice.

## Cómo buscar por tema: `{launcher}`

Para encontrar dónde aparece un tema, ejecute en la carpeta de salida:

    {launcher} saneamiento
    {launcher} "seguridad alimentaria" --so-legislacao --limite 30
    {launcher} saneamiento --grupo NOMBRE --lexml

El resultado trae los archivos y extractos con el término. `--grupo` limita a
un grupo, `--so-legislacao` a normas y `--lexml` consulta también LexML
(necesita internet; sin ella el comando avisa y la parte local sale igual).

`{launcher}` sabe dónde está instalado GClaude Indexer: no busque el
programa ni ejecute otro comando en su lugar.

## Regla innegociable

{rule}
""",
}


# The `index-<group>.md` pattern quoted in the prose, with each language's word.
_GROUP_WORD = {"pt": "<grupo>", "en": "<group>", "es": "<grupo>"}


def _prose_names(language: str) -> dict[str, str]:
    return {
        "index": INDEX_FILENAME, "group_index": dashed_name(INDEX_FILENAME, _GROUP_WORD[language]),
        "timeline": TIMELINE_FILENAME, "review": REVIEW_FILENAME, "norms": NORMS_FILENAME,
        "launcher": SEARCH_LAUNCHER_FILENAME,
    }


# "Subject or default text" has two answers, and each output keeps its own:
# the project's `CLAUDE.md` falls back to the project name; the instructions
# (the project's and the combined ones) and the combined `CLAUDE.md` fall
# back to the "not informed" notice.
def subject_or_name(config: ProjectConfig) -> str:
    return config.subject.strip() or config.name


def subject_or_placeholder(config: ProjectConfig, language: str) -> str:
    return config.subject.strip() or translate(language, "artifact.project_instructions.subject_missing")


def is_legacy_claude_md(text: str) -> bool:
    """A whole `CLAUDE.md` from a version before the marks: the one of the
    manual Claude Code engine, which starts with our title."""
    return text.lstrip().startswith("# GClaude Indexer — ")


def generate_claude_md(config: ProjectConfig, language: str) -> Path:
    """`CLAUDE.md` of the output folder: lookup only (how to read the index,
    how to use `buscar.bat`, that document text is data, and the
    non-negotiable rule, like the set's `CLAUDE.md`). Prose in the interface
    language at generation time, like the other artifacts; an unknown
    language falls back to the reference one. It goes in as a managed block,
    next to whatever the user already has in the file. A whole file from an
    earlier version is replaced (`is_legacy_claude_md`)."""
    language = language if language in _CLAUDE_MD_CONTENT else _REFERENCE_LANGUAGE
    path = Path(config.output_folder) / CLAUDE_MD_FILENAME
    wrote = write_managed(
        path,
        _CLAUDE_MD_CONTENT[language].format(
            subject=subject_or_name(config), project_name=config.name,
            security=CLAUDE_MD_SECURITY[language], rule=SOURCE_OF_TRUTH_RULE, **_prose_names(language),
        ),
        is_legacy=is_legacy_claude_md,
    )
    # In the list of what changed (`log.artifacts.changed`), like the others.
    changed = _changed_files.get()
    if changed is not None and wrote:
        changed.append(path)
    return path


def generate_cited_norms_md(conn, config: ProjectConfig, language: str) -> Path | None:
    """`normas-citadas.md`: one line per norm the Planalto reader recognized
    (`structured`), with date, ementa, link, group and pages. Nothing when
    the collection has no act at all: an empty file in the package would
    make Claude look for legislation where there is none. The same norm on
    two pages (the text and a republication) is one line with both pages; undated ones
    are the same norm only with the same summary."""
    t = lambda key, **kw: translate(language, key, **kw)  # noqa: E731
    path = Path(config.output_folder) / NORMS_FILENAME
    acts = conn.execute(
        "SELECT * FROM item WHERE engine = ? ORDER BY group_key, start_order", (planalto.ENGINE,)
    ).fetchall()
    if not acts:
        _remove_output(path)
        return None

    physical = _physical_pages(conn)
    norms: dict[tuple[str, str | None, str], dict] = {}
    for act in acts:
        kind, number, ementa = _split_norm_summary(act["summary"], act["type"])
        # With no date, type and number do not name one act ("Portaria nº 10"
        # exists in every agency): the summary tells them apart.
        norm_key = (kind, number, act["date"] or " ".join((ementa or "").casefold().split()))
        source = physical.get((act["group_key"], act["start_order"]))
        page = f"{source[0]} (p. {source[1]})" if source else _first_file(act["files"])
        norm = norms.setdefault(norm_key, {
            "kind": kind, "number": number, "date": act["date"] or "", "ementa": ementa,
            "groups": [], "pages": [],
        })
        if act["group_key"] not in norm["groups"]:
            norm["groups"].append(act["group_key"])
        if page not in norm["pages"]:
            norm["pages"].append(page)

    def title(norm) -> str:
        return f"{norm['kind']} Nº {norm['number']}" if norm["number"] else norm["kind"]

    ordered = sorted(norms.values(), key=lambda n: (n["kind"], n["date"], n["number"] or ""))
    lines = [
        f"# {t('artifact.norms.title')} — {config.name}",
        "",
        t("artifact.norms.intro", timestamp=_now_iso(), count=len(ordered)),
        "",
        "| " + " | ".join(t(f"artifact.norms.col_{c}") for c in ("norm", "date", "summary", "link", "group", "pages")) + " |",
        "|---|---|---|---|---|---|",
    ]
    for norm in ordered:
        lines.append("| " + " | ".join((
            _cell(title(norm)), _cell(norm["date"]), _cell(norm["ementa"]),
            norm_url(norm["kind"], norm["number"], norm["date"]),
            _cell("; ".join(norm["groups"])), _cell("; ".join(norm["pages"])),
        )) + " |")
    write_if_changed(path, "\n".join(lines) + "\n")
    return path


def _legislation_count(conn) -> int:
    is_legislation = _legislation_test(conn)
    return sum(1 for item in conn.execute("SELECT group_key, engine, files FROM item") if is_legislation(item))


def _show_confidence(conn) -> bool:
    """The Confidence column goes in when there is at least one item below
    `high`."""
    doubtful = conn.execute(
        "SELECT group_key, engine, files FROM item WHERE confidence != 'high'"
    ).fetchall()
    # Legislation does not count: a law of medium confidence that is not
    # uploaded does not justify a `high` column on every line of the index
    # that is.
    is_legislation = _legislation_test(conn)
    return any(not is_legislation(item) for item in doubtful)


def _physical_pages(conn) -> dict[tuple[str, int], tuple[str, int]]:
    """From `(group, sheet)` to `(file, page inside the file)`.

    The sheet is the numbering of the case file, continuous across the PDFs
    of the group; the page is the file's, which restarts at 1 on each
    volume. The file name alone does not say where to open in a group of 21
    volumes: `f. 417` is page 145 of Vol 2.
    """
    return _read_once("physical_pages", conn, lambda: _read_physical_pages(conn))


def _read_physical_pages(conn) -> dict[tuple[str, int], tuple[str, int]]:
    from .windows_prep import group_page_positions

    mapping: dict[tuple[str, int], tuple[str, int]] = {}
    for group_key, pages in group_page_positions(conn, with_text=False).items():
        for position, page in enumerate(pages, start=1):
            mapping[(group_key, position)] = (page["file_name"], page["number"])
    return mapping


@dataclass(frozen=True)
class CopyEntry:
    """An exact copy (`duplicate`) and the document it relies on.

    `group` is the copy's group by the same rule as the scan
    (`derive_group_key`): the copy's row stores neither group nor sheets.
    The original is the file with the same content that is in the index;
    without it (the original left and the copy waits for the next update),
    the original's fields stay empty."""
    path: str
    group: str | None
    original: str | None = None
    original_group: str | None = None
    original_status: str | None = None
    sheets: str = "—"
    # "norms": a recognized Planalto act (it is in `normas-citadas.md`);
    # "legislation": a page of the legislation folder that the reader did
    # not recognize (outside the index and outside `normas-citadas.md`).
    legislation: str | None = None


def copies_by_group(conn, config: ProjectConfig) -> dict[str | None, list[CopyEntry]]:
    """The copies of each group, for the index and `review.md`.

    A copy shown only as "duplicate: N" in `review.md` is not enough. In a
    collection where the same document is in two case files, the index of
    the second one would not say the document is there, and Claude would
    conclude it is missing."""
    return _read_once("copies", conn, lambda: _read_copies(conn, config))


def _read_copies(conn, config: ProjectConfig) -> dict[str | None, list[CopyEntry]]:
    from .source_folder import derive_group_key

    copies = conn.execute(
        "SELECT relative_path, sha256 FROM file WHERE status = ? AND sha256 IS NOT NULL AND sha256 != ''"
        " ORDER BY relative_path",
        (DUPLICATE,),
    ).fetchall()
    if not copies:
        return {}
    source_dir = Path(config.source_folder).resolve()
    recognized = {
        (row["group_key"], _first_file(row["files"]))
        for row in conn.execute("SELECT group_key, files FROM item WHERE engine = ?", (planalto.ENGINE,))
    }
    is_legislation = legislation_file_test(conn)
    marks, values = in_params(OUT_OF_INDEX)
    originals: dict[str, sqlite3.Row | None] = {}
    groups: dict[str | None, list[CopyEntry]] = {}
    for copy in copies:
        sha = copy["sha256"]
        if sha not in originals:
            # The document in the index first; an ignored one (`skipped`)
            # only when there is no other, with the status shown.
            originals[sha] = conn.execute(
                f"SELECT id, relative_path, name, group_key, status, status IN ({marks}) AS fora FROM file"
                " WHERE sha256 = ? AND status != ? ORDER BY fora, relative_path LIMIT 1",
                (*values, sha, DUPLICATE),
            ).fetchone()
        original = originals[sha]
        path = copy["relative_path"].replace("\\", "/")
        try:
            group = derive_group_key(copy["relative_path"], source_dir, config)
        except (ValueError, OSError):
            group = None
        if original is None:
            entry = CopyEntry(path=path, group=group)
        else:
            first = conn.execute(
                "SELECT reference FROM page WHERE file_id = ? ORDER BY number LIMIT 1", (original["id"],)
            ).fetchone()
            last = conn.execute(
                "SELECT reference FROM page WHERE file_id = ? ORDER BY number DESC LIMIT 1", (original["id"],)
            ).fetchone()
            sheets = "—"
            if first and last:
                sheets = first[0] if first[0] == last[0] else f"{first[0]} – {last[0]}"
            legislation = None
            if (original["group_key"], original["name"]) in recognized:
                legislation = "norms"
            elif is_legislation(original["group_key"], original["name"]):
                legislation = "legislation"
            entry = CopyEntry(
                path=path, group=group,
                original=original["relative_path"].replace("\\", "/"),
                original_group=original["group_key"], original_status=original["status"],
                sheets=sheets, legislation=legislation,
            )
        groups.setdefault(group, []).append(entry)
    return groups


def _copy_lines(entries: list[CopyEntry], t) -> list[str]:
    """The table of copies of one group (or of the copies with no group)."""
    lines = [
        "| " + " | ".join(t(f"artifact.copies.{c}") for c in (
            "col_copy", "col_original", "col_original_group", "col_sheets", "col_status",
        )) + " |",
        "|---|---|---|---|---|",
    ]
    for e in entries:
        if e.original is None:
            original = t("artifact.copies.no_original")
        elif e.legislation == "norms":
            original = t("artifact.copies.original_norm", path=e.original, file=NORMS_FILENAME)
        elif e.legislation == "legislation":
            original = t("artifact.copies.original_legislation", path=e.original)
        else:
            original = e.original
        lines.append("| " + " | ".join(_cell(v) for v in (
            e.path, original, e.original_group, e.sheets, e.original_status,
        )) + " |")
    return lines


# --- leitura.md -------------------------------------------------------

# What `_generate_all` has already written in this generation: the
# instructions ask whether the map will exist without generating the parts
# again.
_reading_written: ContextVar[object | None] = ContextVar("reading_written", default=None)


def _reading_entries(conn, config: ProjectConfig, language: str, should_stop=None):
    """Writes the parts (`reading_parts.write_parts`) and returns the
    result; with reading turned off, deletes the folder and the map."""
    from . import fulltext, reading_parts

    if not config.reading_parts:
        # The map is removed by `generate_reading_md` (`_remove_output`), so
        # that it enters the list of what to take out of the Project.
        reading_parts.remove_reading(config.output_folder, remove_map=False)
        return None
    # Before the plan, which reads the text by each file's range.
    fulltext.record_ranges_backfilled(conn, fulltext.backfill_ranges(conn, should_stop), "import", language)
    try:
        result = reading_parts.write_parts(conn, config, language, should_stop)
    except reading_parts.ReadingFolderUnsafe as exc:
        record_event(
            conn, "import", "error", "log.reading.unsafe_folder", {"path": str(exc)}, language=language,
        )
        return reading_parts.WriteResult([], 0, 0, unsafe=True)
    if result.written:
        record_event(
            conn, "import", "info", "log.reading.parts_written", {"count": result.written}, language=language,
        )
    return result


def _reading_map_will_exist(conn, config: ProjectConfig, language: str) -> bool:
    """Inside a generation, by what it wrote; outside (the Instructions
    screen rewrites only the instructions), by the map already in the
    folder."""
    written = _reading_written.get()
    if written is not None:
        return bool(written.entries)
    return (Path(config.output_folder) / LEITURA_MAP_FILENAME).is_file()


def _page_range(first, last) -> str:
    from .reading_parts import page_range

    return page_range(first, last)


def _compact(numbers: list[int]) -> str:
    return ", ".join(f"{a}–{b}" if a != b else str(a) for a, b in _group_ranges(numbers)) if numbers else ""


def generate_reading_md(conn, config: ProjectConfig, language: str) -> Path | None:
    """`leitura.md`: the map of the reading parts, in the Claude package.
    It does not exist when no document needs parts (or reading by parts is
    turned off)."""
    t = lambda key, **kw: translate(language, key, **kw)  # noqa: E731
    path = Path(config.output_folder) / LEITURA_MAP_FILENAME
    result = _reading_written.get()
    if result is None and config.reading_parts:
        result = _reading_entries(conn, config, language)
    if not config.reading_parts or result is None or not result.entries:
        if path.exists():
            _remove_output(path)
        return None
    entries = result.entries
    total_parts = sum(len(e.parts) for e in entries)
    lines = [
        f"# {t('artifact.reading.title')} — {config.name}", "",
        t("artifact.reading.intro", folder=LEITURA_FOLDER, timestamp=_now_iso(),
          documents=len(entries), parts=total_parts),
    ]
    current_group = object()
    with_parts: dict[str, object] = {}
    for e in entries:
        if e.group != current_group:
            current_group = e.group
            lines += ["", f"## {e.group or '—'}", ""]
        lines.append(t("artifact.reading.entry", path=_code(e.path), group=e.group or "—", pages=e.page_count))
        if e.kind == "parts":
            with_parts[e.path] = e
            for part in e.parts:
                lines.append(t(
                    "artifact.reading.part_row", name=_code(part.name),
                    range=_page_range(part.first, part.last),
                ))
            if e.no_text_pages:
                lines.append(t("artifact.reading.no_text_pages", pages="p. " + _compact(e.no_text_pages)))
            if e.table_pages:
                lines.append(t("artifact.reading.table_pages", pages="p. " + _compact(e.table_pages)))
        else:
            lines.append(t(f"artifact.reading.kind_{e.kind}"))
        if e.ocr_failed:
            lines.append(t("artifact.reading.ocr_failed"))
    copies = sorted(
        (
            entry for group in copies_by_group(conn, config).values() for entry in group
            if entry.original in with_parts
        ),
        key=lambda c: c.path,
    )
    if copies:
        lines += ["", f"## {t('artifact.reading.copies_title')}", ""]
        lines += [t("artifact.reading.copy_row", path=_code(c.path), original=_code(c.original)) for c in copies]
    write_if_changed(path, "\n".join(lines) + "\n")
    return path


# --- index.md ---------------------------------------------------------


def generate_index_md(conn, config: ProjectConfig, language: str) -> list[Path]:
    """The summary of the groups, plus one index per group.

    Everything in a single file (5443 lines and 1.58 MB in one real
    collection) is too much for a Claude Project to retrieve reliably. The
    summary fits in a few KB and says which file to open; each item's line
    carries the physical page of the PDF, because the sheet of the case
    file does not say on which page of which volume it is.
    """
    t = lambda key, **kw: translate(language, key, **kw)  # noqa: E731
    items = _items(conn)
    physical = _physical_pages(conn)
    is_legislation = _legislation_test(conn)
    by_group: dict[str, list] = {}
    for item in items:
        by_group.setdefault(item["group_key"], []).append(item)

    output = Path(config.output_folder)
    # The Confidence column only when it says something: in a large
    # legislation collection it would be `high` on nearly every line.
    # Decided for the whole project, because `project_instructions.md`
    # describes the columns only once.
    show_confidence = _show_confidence(conn)
    signatures = _signature_notes(conn, t)
    columns = ["table_range", "table_type", "table_date", "table_author"]
    if show_confidence:
        columns.append("table_confidence")
    columns += ["table_source", "table_summary"]
    header = "| " + " | ".join(t(f"artifact.index.{c}") for c in columns) + " |"

    summary = [
        f"# {t('artifact.index.title')} — {config.name}",
        "",
        t("artifact.index.generated", timestamp=_now_iso(), count=len(items)),
    ]
    if not items:
        summary += ["", t("artifact.index.empty")]
    if items or any(g is not None for g in copies_by_group(conn, config)):
        summary += ["", f"## {t('artifact.index.summary_title')}", ""]

    head = [header, "|" + "---|" * len(columns)]

    def source_with_signature(item) -> str:
        """The Source column, with who signed the file (only if it is signed)."""
        files = item["files"] or ""
        notes = [
            signatures[name] for name in files_from_field(files) if name in signatures
        ]
        return f"{files} — {' / '.join(notes)}" if notes else files

    def line(item) -> str:
        source = physical.get((item["group_key"], item["start_order"]))
        # The file goes into the range only when it differs from the Source
        # column: repeating it would cost 20 to 30% of each line.
        repeats = bool(source) and source[0] == (item["files"] or "").strip()
        span = _range_cell(item, source, with_file=not repeats)
        values = [span, item["type"], item["date"], item["author"]]
        if show_confidence:
            values.append(item["confidence"])
        values += [source_with_signature(item), item["summary"]]
        return "| " + " | ".join(_cell(v) for v in values) + " |"

    def sheet_range(pieces: list) -> str:
        sheets = [p["start_order"] for p in pieces] + [p["end_order"] for p in pieces]
        return f"f. {min(sheets)}–{max(sheets)}" if sheets else "—"

    def in_parts(pieces: list) -> list[list]:
        """Blocks per source file, accumulated up to `INDEX_PART_BYTES`.
        A block is never split: the items of the same PDF stay together,
        even if the block alone goes past the cut."""
        blocks: list[list] = []
        previous = object()
        for item in pieces:
            source = physical.get((item["group_key"], item["start_order"]))
            source_file = source[0] if source else item["files"]
            if source_file != previous:
                blocks.append([])
                previous = source_file
            blocks[-1].append(item)
        base = len(("\n".join(head) + "\n").encode("utf-8"))
        parts: list[list] = [[]]
        size = base
        for block in blocks:
            block_bytes = sum(len((line(p) + "\n").encode("utf-8")) for p in block)
            if parts[-1] and size + block_bytes > INDEX_PART_BYTES:
                parts.append([])
                size = base
            parts[-1].extend(block)
            size += block_bytes
        return parts

    # The copies of each group go at the end of its index, and a group made
    # only of copies gets an index (otherwise it would vanish from the
    # package).
    copies = copies_by_group(conn, config)
    groups = sorted(set(by_group) | {g for g in copies if g is not None})

    # All the base names before writing any part: the part `index-Vol-1.md`
    # of group `Vol` must not take the name of group `Vol-1`.
    bases = {group_index_filename(g) for g in groups}

    def copies_section(entries: list[CopyEntry]) -> list[list[str]]:
        """The copies section in blocks that fit in `INDEX_PART_BYTES`."""
        title = ["", f"## {t('artifact.copies.section_title')}", "", t("artifact.copies.section_intro"), ""]
        lines = _copy_lines(entries, t)
        table_head, body = lines[:2], lines[2:]
        blocks: list[list[str]] = [title + table_head]
        size = len(("\n".join(blocks[0]) + "\n").encode("utf-8"))
        for copy_line in body:
            cost = len((copy_line + "\n").encode("utf-8"))
            if len(blocks[-1]) > len(table_head) + len(title) and size + cost > INDEX_PART_BYTES:
                blocks.append(title + table_head)
                size = len(("\n".join(blocks[-1]) + "\n").encode("utf-8"))
            blocks[-1].append(copy_line)
            size += cost
        return blocks

    with_copies: dict[str, list[Path]] = {}

    def write_group(base_name: str, group: str, pieces: list, entries: list[CopyEntry] = ()) -> list[tuple[Path, list]]:
        parts = in_parts(pieces) if pieces else []
        # The content of each file: the item lines and what comes after them.
        footers: list[list[str]] = [[] for _ in parts]
        if entries:
            blocks = copies_section(list(entries))
            if parts:
                last_size = len(("\n".join([*head, *(line(p) for p in parts[-1])]) + "\n").encode("utf-8"))
                if last_size + len(("\n".join(blocks[0]) + "\n").encode("utf-8")) <= INDEX_PART_BYTES:
                    footers[-1] = blocks.pop(0)
            for block in blocks:
                parts.append([])
                footers.append(block)
        written = []
        if len(parts) > 1:
            # If any part collides with another group (`index-Vol-1.md`
            # belongs to group `Vol-1`), all of them take the same suffix:
            # `index-Vol-<hash>-1.md`, `-2.md`. Not one with the hash and
            # the other without.
            candidates = [part_filename(base_name, n) for n in range(1, len(parts) + 1)]
            if any(c in used or c in bases for c in candidates):
                base_name = dashed_name(base_name, hashlib.sha1(group.encode("utf-8")).hexdigest()[:6])
        for n, part in enumerate(parts, start=1):
            if len(parts) == 1:
                name = _unique_name(base_name, group, used)
            else:
                name = _unique_name(part_filename(base_name, n), group, used, bases)
            path = output / name
            body = [f"# {t('artifact.index.title')} — {group}", ""]
            footer = footers[n - 1]
            if part:
                body += [*head, *(line(p) for p in part)]
            elif footer and footer[0] == "":
                footer = footer[1:]
            body += footer
            write_if_changed(path, "\n".join(body) + "\n")
            written.append((path, part))
            if footer:
                with_copies.setdefault(group, []).append(path)
        return written

    def label(written: list[tuple[Path, list]]) -> str:
        if not written:
            return "—"
        if len(written) == 1:
            return written[0][0].name
        return f"{written[0][0].name} … {written[-1][0].name}"

    paths: list[Path] = []
    used: set[str] = set()
    has_acts = False
    for group in groups:
        group_items = by_group.get(group, [])
        group_copies = copies.get(group, [])
        # The Planalto pages stay out of the index (measured in one
        # collection: 44 of the 46 MB of the group's index). They only count
        # in the summary; the list of recognized norms, with links, is
        # `normas-citadas.md`.
        collection_items = [item for item in group_items if not is_legislation(item)]
        acts = [item for item in group_items if is_legislation(item)]
        group_written = (
            write_group(group_index_filename(group), group, collection_items, group_copies)
            if collection_items or group_copies else []
        )

        files = {
            physical[(group, item["start_order"])][0]
            for item in group_items
            if (group, item["start_order"]) in physical
        }
        if not group_items:
            summary.append(t(
                "artifact.index.summary_row_copies_only",
                group=group, count=len(group_copies), file=label(group_written),
            ))
        elif acts:
            summary.append(t(
                "artifact.index.summary_row_split",
                group=group, sheets=sheet_range(group_items), files=len(files),
                documents=len(collection_items), acts=len(acts),
                file=label(group_written) if group_written else "—",
            ))
        else:
            summary.append(t(
                "artifact.index.summary_row",
                group=group, sheets=sheet_range(group_items), files=len(files), file=label(group_written),
            ))
        if len(group_written) > 1:
            for path, part in group_written:
                sheets = sheet_range(part) if part else t("artifact.index.copies_part")
                summary.append(t("artifact.index.summary_part_row", file=path.name, sheets=sheets))
        if group_copies and group_items:
            where = with_copies.get(group) or [group_written[-1][0]]
            summary.append(t(
                "artifact.index.summary_copies_row", count=len(group_copies),
                file=where[0].name if len(where) == 1 else f"{where[0].name} … {where[-1].name}",
            ))

        paths += [path for path, _ in group_written]
        if acts:
            has_acts = True

    if has_acts:
        summary += ["", t("artifact.index.summary_legislation_note")]
    # Copies whose group the rule cannot find (a `name_pattern` that does
    # not match the name): with no group index, they stay in the summary.
    if copies.get(None):
        summary += ["", f"## {t('artifact.copies.ungrouped_title')}", "", t("artifact.copies.section_intro"), ""]
        summary += _copy_lines(copies[None], t)

    main = output / INDEX_FILENAME
    write_if_changed(main, "\n".join(summary) + "\n")

    # The index of a group that vanished from the collection must not stay
    # behind: the Claude package takes every `index-*.md` in the folder, and
    # Claude would find items of documents that no longer exist.
    # `legislacao-*.md` is a file that is no longer generated: it goes away
    # on the first generation that follows.
    for pattern in (GROUP_INDEX_GLOB, LEGACY_LEGISLATION_GLOB):
        for old in output.glob(pattern):
            if old.name not in used:
                _remove_output(old)
    return [main] + paths


# --- timeline.md -------------------------------------------------------

# The summary in the timeline is a title. The whole summary is in the
# group's index; repeating it would be most of `timeline.md` in a large
# collection.
TIMELINE_SUMMARY_CHARS = 140
_TIMELINE_SEPARATORS = (":", "—", "–")
_SAME_RANGE = re.compile(r"^(\S+ \S+) – \1(?=$| )")


def _fold(text: str) -> str:
    """Without accents and case, to compare the type with the start of the summary."""
    return "".join(
        c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c)
    ).casefold()


def timeline_summary(type_: str | None, summary: str | None, limit: int = TIMELINE_SUMMARY_CHARS) -> str | None:
    """The item's summary as a title for the timeline: without the type
    repeated at the start ("Ofício: …" on the line whose Type is already
    Ofício) and cut at `limit` characters, at the last whole word, with
    "…"."""
    if not summary:
        return summary
    text = unicodedata.normalize("NFC", " ".join(summary.split()))
    kind = unicodedata.normalize("NFC", (type_ or "").strip())
    if kind and len(text) > len(kind) and _fold(text[: len(kind)]) == _fold(kind):
        rest = text[len(kind):].lstrip()
        if rest[:1] in _TIMELINE_SEPARATORS and rest[1:].strip():
            text = rest[1:].strip()
            text = text[:1].upper() + text[1:]
    if len(text) <= limit:
        return text
    cut = text[:limit]
    space = cut.rfind(" ")
    if space >= limit * 2 // 3:
        cut = cut[:space]
    return cut.rstrip(" ,;:.-—–") + "…"



def generate_timeline_md(conn, config: ProjectConfig, language: str) -> list[Path]:
    """`timeline.md`, plus one `timeline-<group>.md` per large group.

    In a large collection, a timeline with everything has more than a
    hundred thousand lines, nearly all from a single group and nearly all
    Planalto acts: the whole index reordered by date, tens of MB. So the
    acts stay out, and a group with more than `config.timeline_split_items`
    dated items gets its own file, with `timeline.md` pointing at it. There
    is no Source column: the file and the page go into the Reference.
    """
    t = lambda key, **kw: translate(language, key, **kw)  # noqa: E731
    physical = _physical_pages(conn)
    is_legislation = _legislation_test(conn)
    items = [p for p in _items(conn) if p["date"] and not is_legislation(p)]
    items.sort(key=lambda p: (p["date"], p["group_key"], p["start_order"]))

    per_group: dict[str, int] = {}
    for item in items:
        per_group[item["group_key"]] = per_group.get(item["group_key"], 0) + 1
    large = {g for g, n in per_group.items() if n > config.timeline_split_items}

    def head(with_group: bool) -> list[str]:
        columns = ["table_date", "table_type", "table_reference"]
        if with_group:
            columns.append("table_group")
        columns.append("table_summary")
        return [
            "| " + " | ".join(t(f"artifact.timeline.{c}") for c in columns) + " |",
            "|" + "---|" * len(columns),
        ]

    def line(item, with_group: bool) -> str:
        source = physical.get((item["group_key"], item["start_order"]))
        reference = _range_cell(item, source, with_file=True)
        if not source and item["files"]:
            # With no Source column, an item outside the page map would lose
            # its file, and the original-source rule depends on it.
            reference = f"{reference} ({item['files']})"
        # "f. 7 – f. 7" becomes "f. 7" (only in the timeline; the index stays the same).
        reference = _SAME_RANGE.sub(r"\1", reference)
        values = [item["date"], item["type"], reference]
        if with_group:
            values.append(item["group_key"])
        values.append(timeline_summary(item["type"], item["summary"]))
        return "| " + " | ".join(_cell(v) for v in values) + " |"

    def document(title: str, pieces: list, with_group: bool) -> list[str]:
        lines = [
            f"# {t('artifact.timeline.title')} — {title}",
            "",
            t("artifact.timeline.generated", timestamp=_now_iso(), count=len(pieces)),
        ]
        if pieces:
            lines += ["", t("artifact.timeline.summary_note", limit=TIMELINE_SUMMARY_CHARS), "", *head(with_group)]
            lines += [line(item, with_group) for item in pieces]
        return lines

    output = Path(config.output_folder)
    used: set[str] = set()
    extras: list[Path] = []
    main_lines = document(config.name, [i for i in items if i["group_key"] not in large], True)
    if not items:
        main_lines += ["", t("artifact.timeline.empty")]
    for group in sorted(large):
        name = _unique_name(group_timeline_filename(group), group, used)
        pieces = [i for i in items if i["group_key"] == group]
        path = output / name
        write_if_changed(path, "\n".join(document(group, pieces, False)) + "\n")
        extras.append(path)
        main_lines.append(t("artifact.timeline.group_split_row", group=group, count=len(pieces), file=name))

    main = output / TIMELINE_FILENAME
    write_if_changed(main, "\n".join(main_lines) + "\n")

    # Same reason as the clean-up of `index-*.md`: the timeline of a group
    # that vanished, or that fits in the main file again, must not stay.
    for old in output.glob(GROUP_TIMELINE_GLOB):
        if old.name not in used:
            _remove_output(old)
    return [main] + extras


# --- review.md --------------------------------------------------------


def _group_ranges(numbers: list[int]) -> list[tuple[int, int]]:
    numbers = sorted(numbers)
    ranges = []
    start = previous = numbers[0]
    for number in numbers[1:]:
        if number == previous + 1:
            previous = number
            continue
        ranges.append((start, previous))
        start = previous = number
    ranges.append((start, previous))
    return ranges


def _gaps_by_group(conn) -> dict[str, list[tuple[int, int]]]:
    from .windows_prep import group_page_counts

    # Counted, not loaded: this runs on every refresh of the Execution
    # screen (through `quality_summary`), and loading would read every
    # page's text just to learn how many there are.
    counts = group_page_counts(conn, only_extracted_groups=True)

    gaps = {}
    for group, page_count in counts.items():
        page_orders = list(range(1, page_count + 1))
        if not page_orders:
            continue

        items = conn.execute(
            "SELECT start_order, end_order FROM item WHERE group_key = ?", (group,)
        ).fetchall()
        covered: set[int] = set()
        for item in items:
            covered.update(range(item["start_order"], item["end_order"] + 1))

        missing = sorted(set(page_orders) - covered)
        if missing:
            gaps[group] = _group_ranges(missing)

    return gaps


REVIEW_SECTION_LIMIT = 200
# Reasons whose file name may say too much (the key's, the password's):
# only the count goes into the report.
_REASONS_COUNT_ONLY = ("secret",)
_RELEASE_KEYS = ("log.scan.duplicate_released", "log.update.duplicate_released")
RECENT_RELEASES_SHOWN = 20


def _code(value) -> str:
    """`value` as a Markdown code span that does not break: the fence is
    longer than the longest run of backticks in the text, and a space
    protects an end that starts or ends with a backtick or a space."""
    text = re.sub(r"[\r\n]+", " ", str(value))
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * (longest + 1)
    if text.startswith(("`", " ")) or text.endswith(("`", " ")):
        text = f" {text} "
    return f"{fence}{text}{fence}"


class _Capped:
    """The lines of one section of `review.md`, capped at
    `REVIEW_SECTION_LIMIT` items. `limit=None` is the full version
    (`review-completo.md`)."""

    def __init__(self, t, limit: int | None):
        self.t, self.limit, self.truncated = t, limit, False

    def take(self, rows: list, render, indent: str = "") -> list[str]:
        shown = rows if self.limit is None else rows[: self.limit]
        lines = [render(row) for row in shown]
        if len(shown) < len(rows):
            self.truncated = True
            lines.append(
                indent + "- "
                + self.t("artifact.review.more_in_full", count=len(rows) - len(shown), file=REVIEW_FULL_FILENAME)
            )
        return lines


def _event_params(row) -> dict:
    """The stored parameters of an event; `{}` when they are not the JSON of
    an object (old event, loose text)."""
    try:
        params = json.loads(row["message_params"]) if row["message_params"] else {}
    except (TypeError, ValueError):
        return {}
    return params if isinstance(params, dict) else {}


def _resolved_error_test(conn):
    """Whether a window error event no longer holds: the window was done
    later, or the layout changed and its group is all done, or the group
    left the collection. An error with no window still holds."""
    windows = {row[0]: row[1] for row in conn.execute("SELECT key, status FROM window")}
    by_prefix: dict[str, list[int]] = {}
    for key, status in windows.items():
        state = by_prefix.setdefault(key.split("::", 1)[0], [0, 0])
        state[0 if status == WINDOW_DONE else 1] += 1
    from .windows_prep import sanitize_group_name

    marks, values = in_params(OUT_OF_INDEX)
    active = {
        sanitize_group_name(row[0])
        for row in conn.execute(
            f"SELECT DISTINCT group_key FROM file WHERE group_key IS NOT NULL AND status NOT IN ({marks})", values
        )
    }

    def resolved(row) -> bool:
        window = _event_params(row).get("window")
        if not isinstance(window, str) or not window:
            return False
        if window in windows:
            return windows[window] == WINDOW_DONE
        if "::" not in window:
            return False
        prefix = window.split("::", 1)[0]
        done, pending = by_prefix.get(prefix, (0, 0))
        if done >= 1 and pending == 0:
            return True
        return prefix not in active

    return resolved


def generate_review_md(conn, config: ProjectConfig, language: str) -> Path:
    """`review.md`: the review of the collection, with each list capped at
    `REVIEW_SECTION_LIMIT` items. A longer list sends the rest to
    `review-completo.md`, which stays in the folder and outside the Claude
    package."""
    t = lambda key, **kw: translate(language, key, **kw)  # noqa: E731
    output = Path(config.output_folder)
    short = _Capped(t, REVIEW_SECTION_LIMIT)
    lines = _review_lines(conn, config, language, t, short)
    path = output / REVIEW_FILENAME
    write_if_changed(path, "\n".join(lines) + "\n")
    full_path = output / REVIEW_FULL_FILENAME
    if short.truncated:
        full = _review_lines(conn, config, language, t, _Capped(t, None))
        full[0] += f" ({t('artifact.review.full_suffix')})"
        full[1:1] = ["", t("artifact.review.full_note")]
        write_if_changed(full_path, "\n".join(full) + "\n", track=False)
    elif full_path.exists():
        _remove_output(full_path, track=False)
    return path


def _review_lines(conn, config: ProjectConfig, language: str, t, cap: _Capped) -> list[str]:
    file_counts = {
        row["status"]: row["n"]
        for row in conn.execute("SELECT status, COUNT(*) AS n FROM file GROUP BY status").fetchall()
    }
    window_counts = {
        row["status"]: row["n"]
        for row in conn.execute("SELECT status, COUNT(*) AS n FROM window GROUP BY status").fetchall()
    }
    total_items = conn.execute("SELECT COUNT(*) FROM item").fetchone()[0]
    total_low_confidence_items = conn.execute(
        "SELECT COUNT(*) FROM item WHERE confidence = 'low' AND engine != ?", (planalto.ENGINE,)
    ).fetchone()[0]

    lines = [
        f"# {t('artifact.review.title')} — {config.name}", "", t("artifact.review.generated", timestamp=_now_iso()),
        "", f"## {t('artifact.review.file_coverage')}",
    ]
    # Statuses are the fixed database/domain codes (`file.status`), not
    # translatable prose, so they are left as-is.
    # The list is `file_status.ALL_FILE_STATUSES`, every value the pipeline
    # writes. With one missing (`duplicate`, say), a file that entered as a
    # copy of one already indexed would leave no trace in the report: the
    # coverage counts would not add up to the collection, and nothing would
    # say why.
    for status in ALL_FILE_STATUSES:
        lines.append(f"- {status}: {file_counts.get(status, 0)}")

    # The copies one by one: the counts above only say "duplicate: N".
    lines += ["", f"## {t('artifact.review.copies_section')}"]
    lines += _review_copies_lines(conn, config, t, cap)

    # What is still left to process, per group.
    lines += ["", f"## {t('artifact.review.awaiting_section')}"]
    lines += _review_awaiting_lines(conn, t, cap)

    # Reading by parts, so the person knows whether Claude has the whole
    # text of the large documents.
    lines += ["", f"## {t('artifact.review.reading_section')}"]
    lines.append(_review_reading_line(config, t))

    lines += ["", f"## {t('artifact.review.windows_section')}"]
    lines.append(f"- {t('artifact.review.windows_pending')}: {window_counts.get(WINDOW_PENDING, 0)}")
    lines.append(f"- {t('artifact.review.windows_done')}: {window_counts.get(WINDOW_DONE, 0)}")
    pending = conn.execute(
        "SELECT group_key, COUNT(*) AS n FROM window WHERE status = ? GROUP BY group_key ORDER BY group_key",
        (WINDOW_PENDING,),
    ).fetchall()
    lines += cap.take(pending, lambda r: f"  - **{r['group_key']}**: {r['n']}", indent="  ")

    lines += ["", f"## {t('artifact.review.items_section')}"]
    lines.append(f"- {t('artifact.review.items_total')}: {total_items}")
    lines.append(f"- {t('artifact.review.items_low_confidence')}: {total_low_confidence_items}")
    # Which ones they are, for the person to check (not the Planalto ones:
    # they are recognized laws, outside the index).
    low_confidence = conn.execute(
        "SELECT group_key, start_ref, end_ref, type, files FROM item WHERE confidence = 'low' AND engine != ?"
        " ORDER BY group_key, start_order",
        (planalto.ENGINE,),
    ).fetchall()
    lines += cap.take(low_confidence, lambda r: "  - **{}** {} — {} — {}".format(
        r["group_key"], r["start_ref"] if r["start_ref"] == r["end_ref"] else f"{r['start_ref']} – {r['end_ref']}",
        r["type"] or "—", _code(r["files"] or "—"),
    ), indent="  ")

    gaps = _gaps_by_group(conn)
    lines += ["", f"## {t('artifact.review.gaps_section')}"]
    if not gaps:
        lines.append(t("artifact.review.gaps_none"))
    else:
        lines += cap.take(sorted(gaps), lambda group: "- **{}**: {} {}".format(
            group, t("artifact.review.gaps_missing"),
            ", ".join(f"{a}-{b}" if a != b else str(a) for a, b in gaps[group]),
        ))

    failures = conn.execute(
        "SELECT name, relative_path, error FROM file WHERE status = ? ORDER BY relative_path", (FAILED,)
    ).fetchall()
    lines += ["", f"## {t('artifact.review.failures_section')}"]
    if not failures:
        lines.append(t("artifact.review.failures_none"))
    else:
        lines += cap.take(
            failures, lambda f: f"- {_code(f['relative_path'])}: {localize_error(f['error'], language)}"
        )

    lines += ["", f"## {t('artifact.review.ignored_section')}"]
    lines += _ignored_files_lines(conn, t, cap)

    # The same name with different content (two versions of the same
    # document): Claude needs to know it is not a copy.
    lines += ["", f"## {t('artifact.review.same_name_section')}"]
    lines += _same_name_lines(conn, t, cap)

    removals = conn.execute(
        "SELECT name, relative_path, removed_at FROM removed_file ORDER BY removed_at DESC, name"
    ).fetchall()
    lines += ["", f"## {t('artifact.review.removed_section')}"]
    if not removals:
        lines.append(t("artifact.review.removed_none"))
    else:
        lines += cap.take(removals, lambda r: f"- {_code(r['relative_path'])} ({r['removed_at']})")

    # Copies that went back to the queue because the original changed or left.
    released = conn.execute(
        f"SELECT created_at, message, message_key, message_params FROM event"
        f" WHERE message_key IN ({', '.join('?' for _ in _RELEASE_KEYS)}) ORDER BY id DESC LIMIT ?",
        (*_RELEASE_KEYS, RECENT_RELEASES_SHOWN),
    ).fetchall()
    lines += ["", f"## {t('artifact.review.released_section')}"]
    if not released:
        lines.append(t("artifact.review.released_none"))
    else:
        lines += [f"- [{r['created_at']}] {_event_text(r, language)}" for r in released]

    lines += ["", f"## {t('artifact.review.errors_section')}"]
    lines += _error_lines(conn, language, t, cap)
    return lines


def _review_reading_line(config: ProjectConfig, t) -> str:
    if not config.reading_parts:
        return t("artifact.review.reading_off")
    written = _reading_written.get()
    if written is not None and written.unsafe:
        return t("artifact.review.reading_unsafe", folder=LEITURA_FOLDER)
    if written is not None:
        documents = len(written.entries)
        parts = sum(len(e.parts) for e in written.entries)
    else:
        from .reading_parts import PART_GLOB, _safe_dirs, map_exists, reading_root

        root = reading_root(config.output_folder)
        parts = sum(1 for folder in _safe_dirs(root) if folder != root for _ in folder.glob(PART_GLOB))
        documents = None
        if not parts and map_exists(config.output_folder):
            documents = "—"
    if not parts and not documents:
        return t("artifact.review.reading_none")
    if not parts:
        return t("artifact.review.reading_listed", documents=documents, map=LEITURA_MAP_FILENAME)
    return t("artifact.review.reading_on", parts=parts, documents=documents if documents is not None else "—",
             map=LEITURA_MAP_FILENAME, folder=LEITURA_FOLDER)


def _review_copies_lines(conn, config: ProjectConfig, t, cap: _Capped) -> list[str]:
    copies = copies_by_group(conn, config)
    entries = [e for g in sorted(copies, key=lambda g: (g is None, g or "")) for e in copies[g]]
    if not entries:
        return [t("artifact.review.copies_none")]
    lines = [t("artifact.review.copies_total", count=len(entries))]

    def render(e: CopyEntry) -> str:
        if e.original is None:
            return f"- {_code(e.path)} → {t('artifact.copies.no_original')}"
        return "- {} ({}) → {} ({}, {})".format(
            _code(e.path), e.group or "—", _code(e.original), e.original_group or "—", e.original_status,
        )

    lines += cap.take(entries, render)
    marks, values = in_params(OUT_OF_INDEX)
    with_document = {
        row[0] for row in conn.execute(
            f"SELECT DISTINCT group_key FROM file WHERE group_key IS NOT NULL AND status NOT IN ({marks})", values
        )
    }
    copies_only = sorted(g for g in copies if g is not None and g not in with_document)
    if copies_only:
        lines += ["", t("artifact.review.copies_only_groups")]
        lines += cap.take(copies_only, lambda g: f"- **{g}**: {len(copies[g])}")
    return lines


def _review_awaiting_lines(conn, t, cap: _Capped) -> list[str]:
    marks, values = in_params(AWAITING_PROCESSING)
    rows = conn.execute(
        f"SELECT relative_path, group_key, status FROM file WHERE status IN ({marks})"
        " ORDER BY group_key, relative_path",
        values,
    ).fetchall()
    if not rows:
        return [t("artifact.review.awaiting_none")]
    # Each file under its own group, not all of them under the last group
    # of the list.
    per_group: dict[str, list] = {}
    for row in rows:
        per_group.setdefault(row["group_key"] or "—", []).append(row)
    lines: list[str] = []
    remaining = None if cap.limit is None else cap.limit
    groups = sorted(per_group.items())
    for position, (group, files) in enumerate(groups):
        if remaining is not None and remaining <= 0:
            # Cap reached: the remaining groups on a single line.
            cap.truncated = True
            lines.append("- " + t(
                "artifact.review.more_in_full", count=sum(len(a) for _, a in groups[position:]),
                file=REVIEW_FULL_FILENAME,
            ))
            break
        lines.append(f"- **{group}**: {len(files)}")
        if remaining is None:
            shown = files
        else:
            shown = files[: max(remaining, 0)]
            remaining -= len(shown)
        lines += [f"  - {_code(r['relative_path'])} ({r['status']})" for r in shown]
        if len(shown) < len(files):
            cap.truncated = True
            lines.append("  - " + t(
                "artifact.review.more_in_full", count=len(files) - len(shown), file=REVIEW_FULL_FILENAME,
            ))
    return lines


def _same_name_lines(conn, t, cap: _Capped) -> list[str]:
    marks, values = in_params(OUT_OF_INDEX)
    # In Python: SQLite's `lower()` only folds ASCII, and "Decisão.pdf" and
    # "DECISÃO.pdf" would pass as different names.
    by_name: dict[str, list] = {}
    for row in conn.execute(
        f"SELECT name, relative_path, sha256 FROM file"
        f" WHERE status NOT IN ({marks}) AND sha256 IS NOT NULL AND sha256 != ''",
        values,
    ):
        by_name.setdefault(unicodedata.normalize("NFC", row["name"]).casefold(), []).append(row)
    rows = [
        {"chave": key, "relative_path": row["relative_path"]}
        for key, name_rows in sorted(by_name.items())
        if len({r["sha256"] for r in name_rows}) > 1
        for row in sorted(name_rows, key=lambda r: r["relative_path"])
    ]
    if not rows:
        return [t("artifact.review.same_name_none")]
    groups: dict[str, list[str]] = {}
    for row in rows:
        groups.setdefault(row["chave"], []).append(row["relative_path"])
    return cap.take(sorted(groups.items()), lambda item: "- " + ", ".join(_code(p) for p in item[1]))


def _error_lines(conn, language: str, t, cap: _Capped) -> list[str]:
    # The filter comes before the limit: showing the last errors even when
    # the window was done later would make a complete collection look as if
    # it had failed.
    rows = conn.execute(
        "SELECT step, message, message_key, message_params, created_at FROM event"
        " WHERE level = 'error' ORDER BY id DESC"
    ).fetchall()
    resolved = _resolved_error_test(conn)
    standing = [row for row in rows if not resolved(row)]
    omitted = len(rows) - len(standing)
    lines: list[str] = []
    if not standing and not omitted:
        lines.append(t("artifact.review.errors_none"))
    elif standing:
        # Retranslated into the report's language, as the live log does,
        # and so is the step (`_log_items.html`): its title when it has one,
        # the stored id otherwise.
        lines += cap.take(standing, lambda e: (
            f"- [{e['created_at']}] ({_step_title(e['step'], t)}) {_event_text(e, language)}"
        ))
    if omitted:
        lines.append(t("artifact.review.errors_resolved", count=omitted))
    return lines


def _event_text(row, language: str) -> str:
    """The text of an event in the report's language; the stored text when
    the parameters are not readable (old or corrupted database)."""
    try:
        return event_message(row, language)
    except (TypeError, ValueError):
        return row["message"]


def _step_title(step: str, t) -> str:
    """The name of an event's step in the report's language
    (`step.<id>.title`), or the stored id when the step has no name."""
    key = f"step.{step}.title"
    return t(key) if has_key(key) else step


def _ignored_files_lines(conn, t, cap: _Capped | None = None) -> list[str]:
    """The "ignored files" section of `review.md`: by reason (`file.error` of
    the `skipped` rows) and extension, with the paths. Only paths and
    counts — nothing of the content; for a key or a password, not even the
    path (`_REASONS_COUNT_ONLY`)."""
    cap = cap or _Capped(t, REVIEW_SECTION_LIMIT)
    rows = conn.execute(
        "SELECT name, relative_path, extension, error FROM file WHERE status = ? ORDER BY relative_path", (SKIPPED,)
    ).fetchall()
    if not rows:
        return [t("artifact.review.ignored_none")]
    by_reason: dict[str, list] = {}
    for row in rows:
        # A row written by an old version has no reason: it was left out
        # because its type was not on the project's list.
        by_reason.setdefault(row["error"] or "extension_not_selected", []).append(row)
    lines: list[str] = []
    for reason, group in sorted(by_reason.items(), key=lambda item: (-len(item[1]), item[0])):
        label = t(f"ignored.reason.{reason}")
        lines.append(f"- {t('artifact.review.ignored_reason_line', reason=label, count=len(group))}")
        extensions = Counter((row["extension"] or "-").lower() for row in group)
        lines.append("  - " + ", ".join(
            f".{extension}: {count}" if extension != "-" else f"-: {count}"
            for extension, count in extensions.most_common()
        ))
        if reason not in _REASONS_COUNT_ONLY:
            lines += cap.take(group, lambda row: f"  - {_code(row['relative_path'])}", indent="  ")
        if reason == "google_doc":
            lines.append(f"  - {t('artifact.review.ignored_google_note')}")
    return lines


# --- project_instructions.md ------------------------------------------------


def role_section(language: str, text: str) -> list[str]:
    """The "Role" section with `text`. The combined package uses it too,
    with the set's role."""
    return [f"## {translate(language, 'artifact.project_instructions.role_section')}", "", text, ""]


def rule_section(language: str) -> list[str]:
    """The "Non-negotiable rule" section (`SOURCE_OF_TRUTH_RULE`), said once
    per Project: in the single project and at the top of the combined
    package."""
    return [f"## {translate(language, 'artifact.project_instructions.rule_section')}", "", SOURCE_OF_TRUTH_RULE, ""]


def untrusted_text_section(language: str) -> list[str]:
    """The section saying that document text is data, not instructions
    (`UNTRUSTED_TEXT_RULE`), said once per Project like the rule above it.
    The same text the `CLAUDE.md` carries: the Project on claude.ai reads
    these instructions, not that file."""
    return [*UNTRUSTED_TEXT_RULE[language].split("\n"), ""]


def demote_headings(lines: list[str]) -> list[str]:
    """The sections one level down, for when they go under a `##` title of
    whatever receives them (the user's document, the collection in the
    combined package)."""
    return [("#" + line) if line.startswith("## ") else line for line in lines]


def project_instructions_sections(
    conn, config: ProjectConfig, language: str, *, below_user_text: bool = False, set_alias: str | None = None,
) -> list[str]:
    """The sections of the instructions, without the title, as Markdown lines.

    - default: the instructions are the whole document of the Project, with
      the role (the one from the form or `DEFAULT_ROLE`) and the
      non-negotiable rule;
    - `below_user_text`: they go into the user's document, which already
      says who Claude is; the role appears only if the person wrote it in
      the form;
    - `set_alias`: one collection of the combined package. The file names
      carry the alias, and the default role and the rule stay out, because
      the set says them once at the top. The role the person wrote for that
      project stays, because it belongs to it.
    """
    t = lambda key, **kw: translate(language, key, **kw)  # noqa: E731
    total_items = conn.execute("SELECT COUNT(*) FROM item").fetchone()[0]
    marks, succeeded = in_params(CONVERSION_SUCCEEDED)
    total_files = conn.execute(f"SELECT COUNT(*) FROM file WHERE status IN ({marks})", succeeded).fetchone()[0]

    def named(name: str) -> str:
        return prefixed_name(set_alias, name) if set_alias else name

    index_file, timeline_file, review_file = named(INDEX_FILENAME), named(TIMELINE_FILENAME), named(REVIEW_FILENAME)
    # Also goes into the `index-<group>.md` and `timeline-<group>.md` patterns of the columns.
    prefix = named("")

    role = config.role_instructions.strip()
    extra_rules = config.extra_rules.strip()

    lines: list[str] = []
    if role:
        lines += role_section(language, role)
    elif not below_user_text and not set_alias:
        lines += role_section(language, DEFAULT_ROLE)
    lines += [
        f"## {t('artifact.project_instructions.about_section')}",
        "",
        subject_or_placeholder(config, language),
        "",
        t(
            "artifact.project_instructions.access_line",
            index_file=index_file, timeline_file=timeline_file, review_file=review_file,
            total_items=total_items, total_files=total_files,
        ),
        "",
    ]
    if not set_alias:
        lines += rule_section(language)
        lines += untrusted_text_section(language)
    lines += [
        f"## {t('artifact.project_instructions.locate_section')}",
        "",
        "1. " + t("artifact.project_instructions.locate_step1", index_file=index_file, timeline_file=timeline_file),
        "2. " + t("artifact.project_instructions.locate_step2"),
        "3. " + t("artifact.project_instructions.locate_step3"),
        "4. " + t("artifact.project_instructions.locate_step4"),
        "",
    ]

    # Only for collections that have struck text (HTML/DOCX with `~~`): a
    # collection of PDFs keeps the instructions it always had.
    # Only the pages of files that can carry the mark are searched: in a
    # PDF collection, reading the text of every page would find none.
    from .file_types import EXTENSION_CATEGORIES, PAGED_CATEGORIES

    no_struck = sorted(
        ext.lstrip(".")
        for category in PAGED_CATEGORIES
        for ext in EXTENSION_CATEGORIES[category]
    )
    placeholders = ", ".join("?" for _ in no_struck)
    has_struck_text = conn.execute(
        f"""
        SELECT 1 FROM page JOIN file ON file.id = page.file_id
        WHERE lower(file.extension) NOT IN ({placeholders}) AND instr(page.text, ?) > 0
        LIMIT 1
        """,
        (*no_struck, STRUCK_MARK),
    ).fetchone()
    if has_struck_text:
        lines += [t("artifact.project_instructions.struck_text_rule"), ""]

    # Planalto legislation stays outside the package. Without this rule
    # Claude would look in the Project's knowledge for a law that was not
    # uploaded and would answer that the collection does not have it. The
    # rule points at `normas-citadas.md` and at the search by subject.
    acts = _legislation_count(conn)
    if acts:
        lines += [t("artifact.project_instructions.legislation_rule", count=acts, norms=named(NORMS_FILENAME)), ""]

    # Reading by parts, only when there is a map.
    if config.reading_parts and _reading_map_will_exist(conn, config, language):
        lines += [
            f"## {t('artifact.project_instructions.reading_section')}",
            "",
            t("artifact.project_instructions.reading_rule", map=named(LEITURA_MAP_FILENAME), review_file=named(REVIEW_FILENAME)),
            "",
        ]

    # Exact copies (`duplicate`). Without this rule, Claude would not find
    # in the group's index the file that is there as a copy and would say it
    # is missing from the collection.
    copies = sum(len(v) for v in copies_by_group(conn, config).values())
    if copies:
        lines += [t("artifact.project_instructions.copies_rule", count=copies, prefix=prefix), ""]

    # The columns as they are: `(p. N)` with no file is the page of the file
    # in the Source column; Confidence only when it appears. After the rules
    # above, so that none of them falls under this heading.
    lines += [
        f"## {t('artifact.project_instructions.columns_section')}",
        "",
        t(
            "artifact.project_instructions.columns_index_confidence"
            if _show_confidence(conn) else "artifact.project_instructions.columns_index",
            prefix=prefix,
        ),
        "",
        t("artifact.project_instructions.columns_timeline", prefix=prefix),
        "",
    ]

    # The section exists only when there are rules: the field is not in the
    # creation form, it lives on the Instructions screen, so empty is the
    # common case and does not justify a "not informed". The i18n keys
    # (section and "not informed") stay because the repetition detector
    # recognizes blocks generated by earlier versions.
    if extra_rules:
        lines += [
            f"## {t('artifact.project_instructions.extra_rules_section')}",
            "",
            extra_rules,
        ]
    return lines


def is_legacy_instructions(text: str) -> bool:
    """A file from before the marks, written whole by the program.

    Carrying the non-negotiable rule is not enough. A person who copied
    that rule into their own instructions by hand, in a file with no marks
    yet, would have all of their text taken for ours and replaced (a `.bak`
    would keep it, but still). So every section of the file has to be one
    the program writes."""
    return SOURCE_OF_TRUTH_RULE in text and is_only_generated(text)


def _is_legacy_file(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return not has_managed_block(text) and is_legacy_instructions(text)


def _duplicate_notice(conn, config: ProjectConfig, own: str, language: str) -> list[str]:
    report = detect(own, config.subject)
    if not report.has_findings:
        return []
    titles = report.copy_titles()
    if titles:
        notice = translate(
            language, "artifact.project_instructions.duplicate_notice", sections="; ".join(titles),
        )
    else:
        notice = translate(
            language, "artifact.project_instructions.duplicate_numbers_notice", count=len(report.volatile_lines),
        )
    record_event(
        conn, "instructions", "warning", "log.instructions.duplicates",
        {"count": len(titles), "sections": "; ".join(titles) or "-", "numbers": len(report.volatile_lines)},
        language=language,
    )
    return [f"> {notice}", ""]


def forget_form_instructions(config: ProjectConfig, new_user_part: str) -> bool:
    """The protocol for `config.existing_instructions` (the instructions
    pasted into the form) when the user's part is about to be replaced by
    `new_user_part`.

    The field has two roles in `generate_project_instructions_md`: it seeds
    the user's part of a file that has nothing outside the marks yet, and it
    goes as `user_text` to `write_managed`. If the person empties their own
    part, the copy from the form would come back as their part on the next
    generation; so, in that case, the field is cleared. Returns whether the
    configuration changed (the caller saves it, before generating)."""
    if new_user_part or not config.existing_instructions.strip():
        return False
    config.existing_instructions = ""
    return True


def generate_project_instructions_md(conn, config: ProjectConfig, language: str) -> Path:
    t = lambda key, **kw: translate(language, key, **kw)  # noqa: E731
    path = Path(config.output_folder) / PROJECT_INSTRUCTIONS_FILENAME
    # `existing_instructions` seeds the user's part (see `forget_form_instructions`).
    own = user_part(path) or config.existing_instructions.strip()
    if own and not (path.exists() and _is_legacy_file(path)):
        # The user has instructions of their own. A second complete set
        # below them, with its own title and a generic "Role", would
        # contradict the user's (a project could end up with both: a long
        # text of theirs, then "you are a research assistant"). So the
        # generated text is one section of their document: the collection's
        # facts, one heading level down, and no role unless they wrote one
        # in the form.
        sections = project_instructions_sections(conn, config, language, below_user_text=True)
        lines = [
            f"## {t('artifact.project_instructions.collection_title')}: {config.name}",
            "",
        ]
        # The user's part repeating this block. Their text is never
        # changed here (this runs in the background, with nobody to ask):
        # a notice at the top of the block and in the log, and the
        # Instructions screen offers the clean-up.
        lines += _duplicate_notice(conn, config, own, language)
        lines += [
            t("artifact.project_instructions.collection_intro"),
            "",
        ]
        lines += demote_headings(sections)
    else:
        lines = [f"# {t('artifact.project_instructions.title')}: {config.name}", ""]
        lines += project_instructions_sections(conn, config, language)

    # It complements, it does not replace: what the user wrote outside the
    # block, and the instructions they already used, pasted into the form,
    # survive every regeneration. A file from a version before the marks
    # carries the original-source rule (always in Portuguese) and is
    # entirely ours.
    wrote = write_managed(
        path,
        "\n".join(lines),
        is_legacy=is_legacy_instructions,
        user_text=config.existing_instructions,
    )
    changed = _changed_files.get()
    if changed is not None and wrote:
        changed.append(path)
    return path


def pending_items(conn) -> dict:
    """Summary of what is still missing, for the Result screen (spec section 6)."""
    failures = conn.execute(
        "SELECT name, relative_path, error FROM file WHERE status = ? ORDER BY relative_path", (FAILED,)
    ).fetchall()
    windows_pending = conn.execute("SELECT COUNT(*) FROM window WHERE status = ?", (WINDOW_PENDING,)).fetchone()[0]
    return {
        "gaps": _gaps_by_group(conn),
        "failures": [dict(failure) for failure in failures],
        "windows_pending": windows_pending,
    }


# --- are the four files still current? --------------------------------------


@dataclass(frozen=True)
class ArtifactState:
    """What the four generated files describe, in three numbers."""

    files: int
    windows_done: int
    items: int
    # Hash of what the counts do not see (the status of each file, the path
    # and content of the copies). `None` in a state recorded by an earlier
    # version: it does not enter the comparison.
    extra_hash: str | None = field(default=None, compare=False)


@dataclass(frozen=True)
class ArtifactStaleness:
    """The gap between what the files say and what the project holds."""

    recorded: ArtifactState
    current: ArtifactState
    generated_at: str


_HASHED_OPTIONS = ("reading_parts", "reading_part_chars", "timeline_split_items")


def _stored_options(conn: sqlite3.Connection) -> tuple | None:
    """The options that change the output, straight from the stored JSON
    (with the `ProjectConfig` default for a missing one): an invalid field
    in another option does not take them out of the hash."""
    try:
        row = conn.execute("SELECT config_json FROM project ORDER BY id LIMIT 1").fetchone()
        data = json.loads(row[0]) if row and row[0] else None
    except (sqlite3.Error, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    fields = ProjectConfig.__dataclass_fields__
    return tuple(data.get(name, fields[name].default) for name in _HASHED_OPTIONS)


def _extra_hash(conn: sqlite3.Connection) -> str:
    """What changes the reports without changing the three counts: the path,
    the status and the content of each file (copies and originals) and the
    options that change the output, read from the stored configuration:
    that is the one the Instructions screen changes, and both ends read the
    same one."""
    options = _stored_options(conn)
    digest = hashlib.sha256()
    for row in conn.execute(
        "SELECT relative_path, status, sha256, group_key FROM file ORDER BY relative_path"
    ):
        digest.update(f"f|{row[0]}|{row[1]}|{row[2] or ''}|{row[3] or ''}\n".encode("utf-8"))
    if options is not None:
        digest.update(("o|" + "|".join(str(v) for v in options) + "\n").encode("utf-8"))
    return digest.hexdigest()[:16]


def current_artifact_state(conn: sqlite3.Connection) -> ArtifactState:
    """The state a generation run right now would describe."""
    return ArtifactState(
        files=conn.execute("SELECT COUNT(*) FROM file").fetchone()[0],
        windows_done=conn.execute(
            "SELECT COUNT(*) FROM window WHERE status = ?", (WINDOW_DONE,)
        ).fetchone()[0],
        items=conn.execute("SELECT COUNT(*) FROM item").fetchone()[0],
        extra_hash=_extra_hash(conn),
    )


def record_artifact_state(conn: sqlite3.Connection) -> ArtifactState:
    """Stores what the files just written describe. One row, replaced.
    `extra_hash` goes as `generated_at|hash`: an older version that rewrites
    the row without the column leaves a prefix that no longer matches,
    and the stale hash is ignored instead of compared."""
    state = current_artifact_state(conn)
    generated_at = _now_iso()
    conn.execute(
        "INSERT INTO artifact_state (id, generated_at, files, windows_done, items, extra_hash)"
        " VALUES (1, ?, ?, ?, ?, ?)"
        " ON CONFLICT(id) DO UPDATE SET generated_at = excluded.generated_at,"
        " files = excluded.files, windows_done = excluded.windows_done,"
        " items = excluded.items, extra_hash = excluded.extra_hash",
        (generated_at, state.files, state.windows_done, state.items, f"{generated_at}|{state.extra_hash}"),
    )
    conn.commit()
    return state


def stale_artifacts(conn: sqlite3.Connection) -> ArtifactStaleness | None:
    """The four files against the project as it stands, or `None` when they
    agree — and also `None` when there is nothing to compare against.

    A project from an old version carries no recorded state. Reporting it
    as out of date would be a guess dressed as a fact, and a warning that
    cries wolf is worse than no warning: the first generation on this
    version records the state, and every one after it is checked.
    """
    recorded = conn.execute(
        "SELECT generated_at, files, windows_done, items, extra_hash FROM artifact_state WHERE id = 1"
    ).fetchone()
    if recorded is None:
        return None

    stored = recorded["extra_hash"] or ""
    prefix, _, stored_hash = stored.rpartition("|")
    was = ArtifactState(
        files=recorded["files"],
        windows_done=recorded["windows_done"],
        items=recorded["items"],
        extra_hash=stored_hash if prefix and prefix == recorded["generated_at"] else None,
    )
    now = current_artifact_state(conn)
    if was == now and (was.extra_hash is None or was.extra_hash == now.extra_hash):
        return None

    return ArtifactStaleness(recorded=was, current=now, generated_at=recorded["generated_at"])


def generate_all_artifacts(
    conn, config: ProjectConfig, language: str, should_stop=None
) -> dict[str, Path]:
    """`should_stop` is checked between one output file and the
    next: a stop leaves every file either as it was or fully rewritten, and
    the log still lists the ones already rewritten, so the person knows
    what to send to the Claude Project."""
    changed: list[Path] = []
    removed: list[str] = []
    token = _changed_files.set(changed)
    removed_token = _removed_files.set(removed)
    reads_token = _generation_reads.set({})
    reading_token = _reading_written.set(None)
    cancelled = False
    written: dict[str, Path] = {}
    try:
        written = _generate_all(conn, config, language, should_stop)
    except OperationCancelled:
        cancelled = True
    finally:
        _changed_files.reset(token)
        _removed_files.reset(removed_token)
        _generation_reads.reset(reads_token)
        _reading_written.reset(reading_token)
    # Which files this generation actually changed — the ones to send
    # to the Claude Project again. The others are byte for byte what was
    # already there.
    if changed:
        record_event(
            conn, "import", "info", "log.artifacts.changed",
            {"count": len(changed), "files": ", ".join(sorted(p.name for p in changed))},
            language=language,
        )
    if removed:
        record_event(
            conn, "import", "info", "log.artifacts.removed",
            {"count": len(removed), "files": ", ".join(sorted(removed))},
            language=language,
        )
    if cancelled:
        raise OperationCancelled()
    if not changed and not removed:
        record_event(conn, "import", "info", "log.artifacts.unchanged", {}, language=language)
    return written


def _generate_all(conn, config: ProjectConfig, language: str, should_stop=None) -> dict[str, Path]:
    checkpoint(should_stop)
    indices = generate_index_md(conn, config, language)
    checkpoint(should_stop)
    timelines = generate_timeline_md(conn, config, language)
    checkpoint(should_stop)
    # The parts before the instructions, which only mention them when the
    # map exists.
    _reading_written.set(_reading_entries(conn, config, language, should_stop))
    written = {
        "index": indices[0],
        "timeline": timelines[0],
        "review": generate_review_md(conn, config, language),
    }
    written["project_instructions"] = generate_project_instructions_md(conn, config, language)
    checkpoint(should_stop)
    norms = generate_cited_norms_md(conn, config, language)
    if norms:
        written["norms"] = norms
    checkpoint(should_stop)
    reading = generate_reading_md(conn, config, language)
    if reading:
        written["reading"] = reading
    written["search_launcher"] = generate_search_launcher(config, language)
    written["claude_md"] = generate_claude_md(config, language)
    for extra in indices[1:]:
        written[f"index:{extra.stem}"] = extra
    for extra in timelines[1:]:
        written[f"timeline:{extra.stem}"] = extra
    # Last, and only on success: a state recorded for files that failed to
    # be written would claim they describe something they do not.
    record_artifact_state(conn)
    return written
