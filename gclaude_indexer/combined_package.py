# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""The combined package of a set: several collections in one Project.

Each project keeps generating `index.md`, `index-<group>.md`, `timeline.md`,
`review.md`, `normas-citadas.md` and `project_instructions.md` in its own
output folder, under the usual names. Two of them in the same Project would
collide on every one of those names, and each `project_instructions.md` is
written to be **the** instructions of the Project.

The prefix comes in only here, at packaging: `atas__index.md`,
`atas__index-Atas.md`... (`prefixed_name`), with the links of the summary
and of the timeline rewritten to the prefixed names (`rewrite_links`).
Instead of each project's `project_instructions.md` there is a single one:
the person's own text outside the marks, and inside them the role and the
source-of-truth rule once, one section per collection and the "Em qual
acervo procurar" section. The output folders do not change, because
existing Projects, `CLAUDE.md` files and links stay valid, and because the
alias belongs to the set, not to the project.
"""

from __future__ import annotations

import io
import re
import sqlite3
import zipfile
from dataclasses import dataclass, field, replace
from pathlib import Path

from .artifacts import (
    CLAUDE_MD_SECURITY,
    demote_headings,
    untrusted_text_section,
    is_legacy_claude_md,
    is_legacy_instructions,
    project_instructions_sections,
    role_section,
    rule_section,
    subject_or_placeholder,
)
from .catalog import CatalogEntry, find_member
from .claude_package import GUIDE_FILENAME, RAG_THRESHOLD_TOKENS, BudgetEntry, budget, candidate_files, package_plan
from .config import ConfigError, ProjectConfig, default_value
from .error_texts import localize_error
from .i18n import _REFERENCE_LANGUAGE, DEFAULT_LANGUAGE, translate
from .managed_block import SOURCE_OF_TRUTH_RULE, merge_managed, write_managed
from .output_names import (
    CLAUDE_MD_FILENAME,
    COMBINED_STALE_PATTERNS,
    INDEX_FILENAME,
    NORMS_FILENAME,
    PROJECT_INSTRUCTIONS_FILENAME,
    REVIEW_FILENAME,
    SEARCH_LAUNCHER_FILENAME,
    TIMELINE_FILENAME,
    dashed_name,
    prefixed_name,
)
from .paths import OUTPUT_MARKER_NAME, PROJECT_DB_NAME, is_inside_folder, path_as_seen_from
from .project import read_project
from .sets import SetEntry, SetMember, member_label

# The only generated files that cite other generated files: the summary
# points at `index-<group>.md` (and parts) and at `normas-citadas.md`; the
# timeline points at `timeline-<group>.md`. The group indexes and the review
# cite nothing, and a group index can be 25 MB: rewriting only the files
# that need it avoids reading everything on each download.
_LINKED_FILES = frozenset({INDEX_FILENAME, TIMELINE_FILENAME})


@dataclass
class Member:
    """A member of the set as it is on this machine, right now."""

    member: SetMember
    catalog: CatalogEntry | None
    config: ProjectConfig | None
    available: bool
    reason: str = ""

    @property
    def alias(self) -> str:
        return self.member.alias

    @property
    def name(self) -> str:
        if self.catalog is not None:
            return self.catalog.name
        return member_label(self.member)


@dataclass
class CombinedFile:
    member: Member
    source: Path
    arcname: str
    # Bytes already rewritten (prefixed links); `None` copies the file as it is.
    content: bytes | None = None

    def read(self) -> bytes:
        return self.content if self.content is not None else self.source.read_bytes()


@dataclass
class CombinedPlan:
    files: list[CombinedFile]
    excluded: list[BudgetEntry]
    total_tokens: int
    level: str
    unavailable: list[Member]
    limit_tokens: int
    members: list[Member] = field(default_factory=list)
    # One `BudgetEntry` per included file, already with the prefixed name:
    # the set's screen shows the same table as the Result screen.
    entries: list[BudgetEntry] = field(default_factory=list)

    @property
    def included_members(self) -> list[Member]:
        return [m for m in self.members if m.available]


def rewrite_links(text: str, names: dict[str, str]) -> str:
    """Replaces `name.md` between backticks and `](name.md)` with the names
    in `names`.

    Only the exact, delimited name: `index-Atas.md.bak`,
    `meu-index-Atas.md` and the bare name in the text stay as they are. The
    summary cites the group indexes between backticks and the guide may
    cite them as links; the two cases are enough, and a raw `replace` would
    touch text that only looks like a file name.

    Inside a pair of backticks every word counts: an index in parts is
    cited as `index-G-1.md … index-G-3.md` in a single pair of backticks.
    Without this the combined summary would point at names with no prefix
    in exactly the large collections that need the parts.
    """
    if not names:
        return text

    def inside_backticks(m: re.Match) -> str:
        pieces = re.split(r"(\s+)", m.group(1))
        return "`" + "".join(names.get(p, p) for p in pieces) + "`"

    alternatives = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    text = re.sub(r"`([^`\n]+)`", inside_backticks, text)
    return re.sub(rf"\]\(({alternatives})\)", lambda m: f"]({names[m.group(1)]})", text)


def load_members(entry: SetEntry, language: str = DEFAULT_LANGUAGE) -> list[Member]:
    """Each member with its configuration, or with the reason it does not
    go in: not in the catalog, folder unreachable (the Drive of another
    computer), database that does not open, reports never generated. A
    member with a problem never brings the set down: the screen shows the
    reason and the package comes out without it."""
    t = lambda key, **kw: translate(language, key, **kw)  # noqa: E731
    members: list[Member] = []
    for member in entry.members:
        catalog = find_member(member.project_id, member.project_created_at)
        if catalog is None:
            members.append(Member(member, None, None, False, t("combined.reason_removed")))
            continue
        folder = Path(catalog.output_folder)
        if not folder.is_dir():
            members.append(Member(member, catalog, None, False, t("combined.reason_unavailable", folder=str(folder))))
            continue
        try:
            # Read-only: a set reads projects this machine may not hold the
            # lock of.
            config, conn = read_project(folder)
        except ConfigError as exc:
            detail = "; ".join(t(e.key, **e.params) for e in exc.errors)
            members.append(Member(member, catalog, None, False, t("combined.reason_unreadable", detail=detail)))
            continue
        except (sqlite3.Error, ValueError, OSError) as exc:
            members.append(Member(member, catalog, None, False, t("combined.reason_unreadable", detail=localize_error(str(exc), language))))
            continue
        conn.close()
        # The folder is the catalog's, which has already resolved this
        # machine's drive letter; `config_json` holds the path from when the
        # project was created, maybe on another computer.
        config = replace(config, output_folder=str(folder))
        if not (folder / INDEX_FILENAME).exists():
            members.append(Member(member, catalog, config, False, t("combined.reason_no_artifacts")))
            continue
        members.append(Member(member, catalog, config, True))
    return members


def _rename_map(member: Member) -> dict[str, str]:
    """Every name the single-project package would take, prefixed. It
    includes the ones left out for size: the link in the summary still
    points at the name the file would have, and the screen says it was left
    out."""
    assert member.config is not None
    return {
        path.name: prefixed_name(member.alias, path.name)
        for path in candidate_files(member.config) if path.name != PROJECT_INSTRUCTIONS_FILENAME
    }


def _default_limit() -> int:
    return default_value("package_token_limit")


def plan(entry: SetEntry, language: str = DEFAULT_LANGUAGE) -> CombinedPlan:
    """What the combined ZIP takes, with the budget added up. The limit is
    the lowest among the projects: they all go to the same Project, and the
    most conservative one is what the person tuned to fit."""
    members = load_members(entry, language)
    files: list[CombinedFile] = []
    excluded: list[BudgetEntry] = []
    entries: list[BudgetEntry] = []
    total = 0
    limits: list[int] = []
    for member in members:
        if not member.available or member.config is None:
            continue
        names = _rename_map(member)
        member_plan = package_plan(member.config)
        for path in member_plan.included:
            if path.name == PROJECT_INSTRUCTIONS_FILENAME:
                continue
            content = None
            if path.name in _LINKED_FILES:
                content = rewrite_links(path.read_text(encoding="utf-8"), names).encode("utf-8")
            files.append(CombinedFile(member, path, names[path.name], content))
        entries += [
            replace(e, name=prefixed_name(member.alias, e.name))
            for e in budget(member.config).entries if e.name != PROJECT_INSTRUCTIONS_FILENAME
        ]
        excluded += [replace(e, name=prefixed_name(member.alias, e.name)) for e in member_plan.excluded]
        limits.append(member.config.package_token_limit)
    total = sum(e.tokens for e in entries)
    limit = min(limits) if limits else _default_limit()
    if total > limit:
        level = "over"
    elif total > RAG_THRESHOLD_TOKENS:
        level = "rag"
    else:
        level = "ok"
    return CombinedPlan(
        files=files, excluded=excluded, total_tokens=total, level=level,
        unavailable=[m for m in members if not m.available], limit_tokens=limit, members=members,
        entries=entries,
    )


def _where_section(members: list[Member], language: str) -> list[str]:
    t = lambda key, **kw: translate(language, key, **kw)  # noqa: E731
    lines = [f"## {t('combined.where_section')}", "", t("combined.where_text"), ""]
    for member in members:
        assert member.config is not None
        subject = subject_or_placeholder(member.config, language)
        lines.append(t("combined.where_item", alias=member.alias, name=member.name, subject=subject))
    lines.append("")
    return lines


def _instructions_block(entry: SetEntry, members: list[Member], language: str) -> str:
    """What goes between the marks of the set's `project_instructions.md`."""
    t = lambda key, **kw: translate(language, key, **kw)  # noqa: E731
    available = [m for m in members if m.available and m.config is not None]
    lines = [f"# {t('combined.title', name=entry.name)}", ""]
    lines += role_section(language, t("combined.role", count=len(available)))
    lines += rule_section(language)
    lines += untrusted_text_section(language)
    lines += _where_section(available, language)
    for member in available:
        lines += [f"## {t('combined.collection_section', alias=member.alias, name=member.name)}", ""]
        config, conn = read_project(Path(member.config.output_folder))
        try:
            config = replace(config, output_folder=member.config.output_folder)
            sections = project_instructions_sections(conn, config, language, set_alias=member.alias)
        finally:
            conn.close()
        # One level down: the collection's title is the `##`.
        lines += demote_headings(sections)
        lines.append("")
    return "\n".join(lines)


def generate_instructions(
    entry: SetEntry, members: list[Member], language: str, existing: str | None = None,
) -> str:
    """The single `project_instructions.md` of the set. The person's own
    text stays outside the marks and is seeded only when there is nothing
    outside them yet (`merge_managed`): in a file already written to the
    folder, what the person wrote there is the truth and survives the
    regeneration."""
    return merge_managed(
        existing, _instructions_block(entry, members, language), user_text=entry.personal_instructions,
    )


def _guide(entry: SetEntry, combined: CombinedPlan, language: str) -> str:
    # An unknown language falls back to the reference one, as in the single
    # project (`claude_package`, `artifacts.generate_claude_md`).
    language = language if language in _GUIDE else _REFERENCE_LANGUAGE
    t = lambda key, **kw: translate(language, key, **kw)  # noqa: E731
    collections = "\n".join(
        t("combined.guide_collection", alias=m.alias, name=m.name) for m in combined.included_members
    )
    if combined.unavailable:
        left_out = "\n".join(
            t("combined.guide_left_out_item", alias=m.alias, name=m.name, reason=m.reason) for m in combined.unavailable
        )
    else:
        left_out = t("combined.guide_all_present")
    words = _PROSE_WORDS[language]
    return _GUIDE[language].format(
        name=entry.name, collections=collections, left_out=left_out,
        example_index=prefixed_name(words["example"], INDEX_FILENAME),
        example_group_index=prefixed_name(words["example"], dashed_name(INDEX_FILENAME, words["group"])),
        instructions=PROJECT_INSTRUCTIONS_FILENAME,
    )


def generate_zip(entry: SetEntry, language: str = DEFAULT_LANGUAGE) -> bytes:
    """The combined `.zip`, in memory: guide, prefixed files and the single
    `project_instructions.md`."""
    combined = plan(entry, language)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
        zip_file.writestr(GUIDE_FILENAME, _guide(entry, combined, language))
        for item in combined.files:
            zip_file.writestr(item.arcname, item.read())
        zip_file.writestr(
            PROJECT_INSTRUCTIONS_FILENAME, generate_instructions(entry, combined.members, language),
        )
    return buffer.getvalue()


def _claude_md(entry: SetEntry, combined: CombinedPlan, language: str, folder: Path | None = None) -> str:
    """The `CLAUDE.md` of the set. Written in `folder`, each collection's
    output folder is named as seen from there; with no folder to be read
    from, by its full path."""
    # An unknown language falls back to the reference one, as in the single project.
    language = language if language in _CLAUDE_MD else _REFERENCE_LANGUAGE
    t = lambda key, **kw: translate(language, key, **kw)  # noqa: E731
    collections = []
    for m in combined.included_members:
        assert m.config is not None
        subject = subject_or_placeholder(m.config, language)
        collections.append(_CLAUDE_MD_COLLECTION[language].format(
            alias=m.alias, name=m.name, subject=subject,
            output_folder=(
                m.config.output_folder if folder is None else path_as_seen_from(folder, m.config.output_folder)
            ),
            index=prefixed_name(m.alias, INDEX_FILENAME), timeline=prefixed_name(m.alias, TIMELINE_FILENAME),
            review=prefixed_name(m.alias, REVIEW_FILENAME), launcher=SEARCH_LAUNCHER_FILENAME,
        ))
    words = _PROSE_WORDS[language]
    return _CLAUDE_MD[language].format(
        name=entry.name, collections="\n".join(collections), where=t("combined.where_text"), rule=SOURCE_OF_TRUTH_RULE,
        security=CLAUDE_MD_SECURITY[language],
        alias_index=prefixed_name(words["alias"], INDEX_FILENAME),
        alias_group_index=prefixed_name(words["alias"], dashed_name(INDEX_FILENAME, words["group"])),
        alias_timeline=prefixed_name(words["alias"], TIMELINE_FILENAME),
        alias_review=prefixed_name(words["alias"], REVIEW_FILENAME),
        alias_norms=prefixed_name(words["alias"], NORMS_FILENAME),
    )


class ProtectedFolderError(ValueError):
    """The destination is a collection's folder (output or source)."""


def _is_protected_folder(folder: Path, members: list[Member]) -> bool:
    """The output folder of any project (it has `project.db`) or the
    source/output folder of a member of the set. Writing there would
    replace the project's `CLAUDE.md` and instructions with the combined
    ones and leave prefixed indexes where the project's clean-up does not
    reach them; in a source folder, the `.md` files would be indexed on the
    next scan."""
    try:
        destination = folder.resolve()
    except OSError:
        destination = folder
    if (destination / PROJECT_DB_NAME).exists():
        return True
    protected = set()
    sources = []
    for member in members:
        protected.add(Path(member.catalog.output_folder) if member.catalog else None)
        if member.config is not None:
            protected.add(Path(member.config.output_folder))
            protected.add(Path(member.config.source_folder))
            sources.append(Path(member.config.source_folder))
    for candidate in protected:
        if candidate is None or not str(candidate):
            continue
        try:
            if candidate.resolve() == destination:
                return True
        except OSError:
            continue
    # Destination inside a source folder: the files written there would be
    # read as documents of the collection on the next scan.
    for source in sources:
        if str(source) and is_inside_folder(destination, source):
            return True
    return False


def _remove_stale(folder: Path, keep: set[str]) -> None:
    """Alias changed, member taken out, group renamed or index that no
    longer has parts: the old name goes away, the same way the
    single-project generation deletes orphan `index-*.md` files. Without
    this Claude Code would read ghost indexes. Only what the combined write
    produces carries the separator in its name; the single-project
    generation never uses it, so deleting by these patterns does not reach
    anyone else's file."""
    for pattern in COMBINED_STALE_PATTERNS:
        for path in folder.glob(pattern):
            if path.name not in keep and path.is_file():
                path.unlink()


def write_folder(entry: SetEntry, folder: Path, language: str = DEFAULT_LANGUAGE) -> list[Path]:
    """The same files as the ZIP in a folder, plus a combined `CLAUDE.md`
    for Claude Code to work over several collections. The instructions and
    `CLAUDE.md` go through the marks: what the person wrote outside them
    stays. Raises `ProtectedFolderError` for a collection's folder."""
    folder = Path(folder)
    combined = plan(entry, language)
    if _is_protected_folder(folder, combined.members):
        raise ProtectedFolderError(str(folder))
    folder.mkdir(parents=True, exist_ok=True)
    # The marker tells any scan that this folder is generated output.
    (folder / OUTPUT_MARKER_NAME).write_text(
        "GClaude Indexer: pasta gerada, não é acervo.\n", encoding="utf-8"
    )
    _remove_stale(folder, {item.arcname for item in combined.files})
    written: list[Path] = []

    guide = folder / GUIDE_FILENAME
    guide.write_text(_guide(entry, combined, language), encoding="utf-8")
    written.append(guide)
    for item in combined.files:
        destination = folder / item.arcname
        destination.write_bytes(item.read())
        written.append(destination)

    # As in the single project (`write_managed`): a `.bak` copy the first
    # time a file with no marks is touched, a whole file from an earlier
    # version recognized, and an identical file left as it is.
    instructions = folder / PROJECT_INSTRUCTIONS_FILENAME
    write_managed(
        instructions, _instructions_block(entry, combined.members, language),
        is_legacy=is_legacy_instructions, user_text=entry.personal_instructions,
    )
    written.append(instructions)

    claude_md = folder / CLAUDE_MD_FILENAME
    write_managed(claude_md, _claude_md(entry, combined, language, folder), is_legacy=is_legacy_claude_md)
    written.append(claude_md)
    return written


# One whole guide per language, like the `_GUIDE` of `claude_package.py`:
# long prose with its own structure, not loose i18n keys.
_GUIDE: dict[str, str] = {
    "pt": """\
# Como configurar vários acervos num Claude Project

Este pacote reúne os arquivos gerados pelo GClaude Indexer para o conjunto
"{name}". Cada acervo entra com um apelido, e todo arquivo dele começa por
esse apelido seguido de dois sublinhados: `{example_index}` é o sumário do
acervo "atas", `{example_group_index}` o índice de um grupo dele, e assim
por diante. Os acervos nunca se misturam, e o Claude sabe de qual veio cada
informação.

## Acervos neste pacote

{collections}

## Acervos que ficaram fora

{left_out}

## Passo a passo

1. Em claude.ai, crie um Project novo (ou abra o que você já usa para esses
   acervos).
2. Abra `{instructions}` deste pacote e cole o arquivo inteiro no
   campo "Project instructions". O texto que você escreveu em "Instruções
   que você já usa no Project" já está no topo; o trecho entre as marcas
   `GCLAUDE-INDEXER` é o único que o programa refaz quando você gera o
   pacote de novo.
3. Em "Project knowledge", envie todos os arquivos `.md` deste pacote. Se o
   Project já tinha os arquivos de uma versão anterior, substitua os de
   mesmo nome.
4. Mantenha as pastas de origem de cada acervo acessíveis: o índice e a
   cronologia servem para achar a peça, e qualquer valor, data ou conteúdo
   de tabela citado numa resposta precisa ser confirmado no arquivo
   original.

## Arquivos que ficaram fora por tamanho

Um Project aceita até 30 MB por arquivo. Um índice acima disso fica fora
deste pacote; a tela do conjunto o lista em vermelho. Gere os relatórios
daquele acervo de novo para o índice sair em partes menores.

## Se um acervo crescer ou mudar

Gere os relatórios daquele acervo na tela "Resultado" dele, volte à tela do
conjunto e baixe este pacote de novo. Só os arquivos daquele acervo mudam;
o seu texto pessoal nas instruções continua no lugar.
""",
    "en": """\
# How to set up several collections in one Claude Project

This package gathers the files GClaude Indexer generated for the set
"{name}". Each collection comes in under an alias, and every file of that
collection starts with the alias followed by two underscores:
`{example_index}` is the summary of the "minutes" collection,
`{example_group_index}` the index of one of its groups, and so on.
Collections never mix, and Claude knows which one each piece of
information came from.

## Collections in this package

{collections}

## Collections left out

{left_out}

## Step by step

1. In claude.ai, create a new Project (or open the one you already use for
   these collections).
2. Open `{instructions}` in this package and paste the whole file
   into the "Project instructions" field. The text you wrote under
   "Instructions you already use in the Project" is already at the top;
   the part between the `GCLAUDE-INDEXER` marks is the only one the program
   rewrites when you generate the package again.
3. Under "Project knowledge", upload every `.md` file in this package. If
   the Project already had the files from an earlier version, replace the
   ones with the same name.
4. Keep each collection's source folder reachable: the index and the
   timeline find the item, and any value, date or table content quoted in
   an answer must be confirmed in the original file.

## Files left out for size

A Project accepts up to 30 MB per file. An index above that stays out of
this package; the set's screen lists it in red. Generate that collection's
reports again so the index comes out in smaller parts.

## If a collection grows or changes

Generate that collection's reports on its "Result" screen, go back to the
set's screen and download this package again. Only that collection's files
change; your personal text in the instructions stays where it is.
""",
    "es": """\
# Cómo configurar varias colecciones en un Claude Project

Este paquete reúne los archivos que GClaude Indexer generó para el conjunto
"{name}". Cada colección entra con un alias, y todo archivo suyo empieza
por ese alias seguido de dos guiones bajos: `{example_index}` es el sumario
de la colección "actas", `{example_group_index}` el índice de uno de sus
grupos, y así sucesivamente. Las colecciones nunca se mezclan, y Claude
sabe de cuál vino cada información.

## Colecciones en este paquete

{collections}

## Colecciones que quedaron fuera

{left_out}

## Paso a paso

1. En claude.ai, cree un Project nuevo (o abra el que ya usa para estas
   colecciones).
2. Abra `{instructions}` de este paquete y pegue el archivo entero
   en el campo "Project instructions". El texto que escribió en
   "Instrucciones que ya usa en el Project" ya está arriba; el tramo entre
   las marcas `GCLAUDE-INDEXER` es el único que el programa rehace cuando
   genera el paquete de nuevo.
3. En "Project knowledge", suba todos los archivos `.md` de este paquete.
   Si el Project ya tenía los archivos de una versión anterior, reemplace
   los del mismo nombre.
4. Mantenga accesibles las carpetas de origen de cada colección: el índice
   y la cronología sirven para encontrar la pieza, y cualquier valor, fecha
   o contenido de tabla citado en una respuesta debe confirmarse en el
   archivo original.

## Archivos que quedaron fuera por tamaño

Un Project acepta hasta 30 MB por archivo. Un índice mayor queda fuera de
este paquete; la pantalla del conjunto lo lista en rojo. Genere de nuevo
los informes de esa colección para que el índice salga en partes menores.

## Si una colección crece o cambia

Genere los informes de esa colección en su pantalla "Resultado", vuelva a
la pantalla del conjunto y descargue este paquete de nuevo. Solo cambian
los archivos de esa colección; su texto personal en las instrucciones sigue
en su lugar.
""",
}

# The `CLAUDE.md` of the combined folder is not the one of
# `artifacts.generate_claude_md` (lookup of a single collection): this one
# tells Claude Code where each collection is, with which prefix, and where
# each one's `buscar.bat` is (the search by subject stays in each project's
# output folder, which has the database).
_CLAUDE_MD: dict[str, str] = {
    "pt": """\
# Vários acervos do GClaude Indexer: {name}

Esta pasta reúne os relatórios de mais de um acervo. Os arquivos de cada
acervo começam pelo apelido dele e dois sublinhados (`{alias_index}`,
`{alias_group_index}`, `{alias_timeline}`,
`{alias_review}`, `{alias_norms}` quando há normas).

{security}

## Em qual acervo procurar

{where}

{collections}
## Regra inegociável

{rule}
""",
    "en": """\
# Several GClaude Indexer collections: {name}

This folder gathers the reports of more than one collection. Each
collection's files start with its alias and two underscores
(`{alias_index}`, `{alias_group_index}`, `{alias_timeline}`,
`{alias_review}`, `{alias_norms}` when there are norms).

{security}

## Which collection to search

{where}

{collections}
## Non-negotiable rule

{rule}
""",
    "es": """\
# Varias colecciones de GClaude Indexer: {name}

Esta carpeta reúne los informes de más de una colección. Los archivos de
cada colección empiezan por su alias y dos guiones bajos
(`{alias_index}`, `{alias_group_index}`, `{alias_timeline}`,
`{alias_review}`, `{alias_norms}` cuando hay normas).

{security}

## En qué colección buscar

{where}

{collections}
## Regla innegociable

{rule}
""",
}

# The words the prose uses in the name examples: the guide's example alias,
# and the alias placeholder and the group placeholder of `CLAUDE.md`.
_PROSE_WORDS = {
    "pt": {"example": "atas", "alias": "<apelido>", "group": "<grupo>"},
    "en": {"example": "minutes", "alias": "<alias>", "group": "<group>"},
    "es": {"example": "actas", "alias": "<alias>", "group": "<grupo>"},
}

_CLAUDE_MD_COLLECTION: dict[str, str] = {
    "pt": """\
## Acervo {alias}: {name}

{subject}

Sumário: `{index}`. Cronologia: `{timeline}`. Conferência:
`{review}`. Para achar onde um assunto aparece neste acervo, rode
o `{launcher}` da pasta de saída dele: `{output_folder}`.
""",
    "en": """\
## Collection {alias}: {name}

{subject}

Summary: `{index}`. Timeline: `{timeline}`. Coverage:
`{review}`. To find where a subject appears in this collection,
run the `{launcher}` in its output folder: `{output_folder}`.
""",
    "es": """\
## Colección {alias}: {name}

{subject}

Sumario: `{index}`. Cronología: `{timeline}`. Revisión:
`{review}`. Para encontrar dónde aparece un tema en esta
colección, ejecute el `{launcher}` de su carpeta de salida: `{output_folder}`.
""",
}
