"""The names of the files the system writes to the output folder.

Base module (it depends only on `paths`, which imports nothing from the
package). The generator (`artifacts`), the packagers (`claude_package`,
`combined_package`), the modules that delete and move the folder
(`deletion`, `relocation`), the detector of copied instructions
(`instructions_dedup`) and the screen all read from here. The names are
fixed and independent of the interface language: a name that changed with
the language would break any link or script that points at it.

Written file names are a contract (old projects, the Claude Project of
whoever already uploaded the files): changing one here changes what exists
on disk.
"""

from __future__ import annotations

# `PROJECT_DB_NAME` lives in `paths`, not here: `paths.py` is copied alone
# to the elevated sensor reader (`sensor_service.HELPER_MODULES`) and must
# not start importing another module of the package.
from .paths import PROJECT_DB_NAME

# The auxiliary files SQLite creates next to the database.
_JOURNAL_SUFFIX = "-journal"
SQLITE_SIDECAR_SUFFIXES = (_JOURNAL_SUFFIX, "-wal", "-shm")
PROJECT_DB_SIDECARS = tuple(f"{PROJECT_DB_NAME}{suffix}" for suffix in SQLITE_SIDECAR_SUFFIXES)
# The journal of TRUNCATE mode (`db.connect`): it is left with zero bytes
# after each commit, and the folder move reads its size as "database busy".
PROJECT_DB_JOURNAL = f"{PROJECT_DB_NAME}{_JOURNAL_SUFFIX}"

INDEX_FILENAME = "index.md"
TIMELINE_FILENAME = "timeline.md"
REVIEW_FILENAME = "review.md"
# The whole review, when a list of `review.md` goes past the cap. It stays
# in the folder, outside the Claude package.
REVIEW_FULL_FILENAME = "review-completo.md"
# The whole text of the large documents, in parts that claude.ai reads
# through the Drive connector (`reading_parts`). The folder stays outside
# the package; the map goes in it.
LEITURA_FOLDER = "leitura"
LEITURA_MAP_FILENAME = "leitura.md"
PROJECT_INSTRUCTIONS_FILENAME = "project_instructions.md"
# One line per federal norm recognized in the collection, with a link. A
# few KB that fit in any Project, where a file with the full legislation
# (`legislacao-<grupo>.md`) takes tens of MB in a large collection and is
# refused by claude.ai.
NORMS_FILENAME = "normas-citadas.md"
# The launcher of the search by subject (`search_cli`) in the output folder.
# It stays in the folder, not in the package: it is for Claude Code, which
# reads the folder.
SEARCH_LAUNCHER_FILENAME = "buscar.bat"
# The `CLAUDE.md` of the output folder only guides the lookup (read the
# index, use `buscar.bat`).
CLAUDE_MD_FILENAME = "CLAUDE.md"

_MD = ".md"


def dashed_name(name: str, tag: str) -> str:
    """`index.md` + `Vol` → `index-Vol.md`. This is the format of the
    per-group indexes and timelines, of the numbered parts
    (`index-Vol-1.md`) and of the tie-break suffix (`index-Vol-<hash>.md`).
    `tag` goes in as it is: `*` gives the glob, `<grupo>` gives the pattern
    quoted in the prose."""
    return f"{name.removesuffix(_MD)}-{tag}{_MD}"


def part_filename(name: str, number: int) -> str:
    """Part `number` of a split index: `index-Vol.md` → `index-Vol-1.md`."""
    return dashed_name(name, str(number))


def _safe_group_name(group_key: str) -> str:
    safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in group_key)
    safe = "-".join(part for part in safe.split("-") if part)
    return safe or "grupo"


def group_index_filename(group_key: str) -> str:
    """`index-<group>.md`, with the group name reduced to characters that
    are safe in a file name on any system."""
    return dashed_name(INDEX_FILENAME, _safe_group_name(group_key))


def group_timeline_filename(group_key: str) -> str:
    """`timeline-<group>.md`: the timeline of a group with more dated items
    than `config.timeline_split_items`, so it does not inflate
    `timeline.md`."""
    return dashed_name(TIMELINE_FILENAME, _safe_group_name(group_key))


GROUP_INDEX_GLOB = dashed_name(INDEX_FILENAME, "*")
GROUP_TIMELINE_GLOB = dashed_name(TIMELINE_FILENAME, "*")
# `legislacao-<grupo>.md` is no longer generated. The pattern is kept only
# to delete what old versions left behind.
LEGACY_LEGISLATION_GLOB = "legislacao-*.md"


# Combined package: each file of a collection carries the collection's
# alias and this separator in front. The single-project generation never
# uses the separator.
COMBINED_SEPARATOR = "__"


def prefixed_name(alias: str, name: str) -> str:
    return f"{alias}{COMBINED_SEPARATOR}{name}"


# What the combined write may have left in a folder: the prefixed names of
# index and timeline (with the per-group ones and the parts) and of the
# review and the norms.
COMBINED_STALE_PATTERNS = (
    prefixed_name("*", f"{INDEX_FILENAME.removesuffix(_MD)}*{_MD}"),
    prefixed_name("*", f"{TIMELINE_FILENAME.removesuffix(_MD)}*{_MD}"),
    prefixed_name("*", REVIEW_FILENAME),
    prefixed_name("*", NORMS_FILENAME),
    prefixed_name("*", LEITURA_MAP_FILENAME),
)
