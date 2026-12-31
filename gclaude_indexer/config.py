# GClaude Indexer — document collection indexer
#
# SPDX-License-Identifier: MIT
# See the LICENSE file for details.

"""Loading and validation of the project configuration (spec section 6).

`ConfigError.errors` carries `(key, params)` pairs — translation keys plus
their format parameters, not rendered text — resolved to screen text by
whoever *displays* them (the web screens, via `i18n.translate`), not by
whoever *raises* them. If `_validate()` built plain Portuguese sentences
directly (`f"{field} inválido: ..."`), `new_project.html` would show them
verbatim under an otherwise-translated "Fix before continuing" box,
regardless of the interface's language. Keys, not
rendered text, because this module has no request-scoped language of its
own to render with — `load_config()`/`_validate()` run from CLI-style
callers too (see the tests), not only from a web request that has already
resolved a `language` cookie; only the display layer knows which of the
three to use. Same reasoning `events.py` documents for `record_event`;
this is that same pattern applied to validation errors.
`i18n.py` is core, not `web/`, so importing it here does not invert the
core → web dependency direction."""

from __future__ import annotations

import json
import logging
import re
import typing
from dataclasses import MISSING, asdict, dataclass, field, fields
from functools import cache
from pathlib import Path

from .parallelism import MODES as PARALLELISM_MODES
from .cloud_models import AUTOMATIC, CARD_A100, CLOUD_MODELS, COLAB_CARDS, cloud_model, fits_card
from .engine_names import CLOUD_ENGINES, ENGINE_AUTOMATIC, ENGINE_COLAB, ENGINE_LOCAL, ENGINE_RULES
from .file_types import valid_categories
from .i18n import translate, DEFAULT_LANGUAGE

COLLECTION_TYPES = {"processo", "biblioteca"}
GROUP_MODES = {"subfolder", "name_pattern", "all_together"}
# "claude_code" (manual) is no longer an engine: `project.load_project`
# converts a project saved with it to "automatic" before validating.
CLASSIFICATION_ENGINES = {ENGINE_AUTOMATIC, ENGINE_RULES, ENGINE_LOCAL, *CLOUD_ENGINES}

_log = logging.getLogger(__name__)
# Unknown fields already warned about in this process: `load_project` runs
# on every request, and the warning must not become a wall of equal lines.
_warned_unknown_fields: set[str] = set()
# An option to force CPU/RAM even with a GPU
# available, in addition to the automatic default (uses the GPU to the
# max, overflows to RAM). Only affects the 'local' engine — see
# `engine_local.py:_num_gpu_for`.
PROCESSING_MODES = {"automatic", "gpu", "cpu"}

# Ceiling of what the project's "Extra rules" box accepts. The rules go
# into Claude's instructions; the local model's per-page prompt does not
# carry the project block, so the model does not read them. Text above the
# ceiling is refused, never cut silently.
EXTRA_RULES_MAX_LENGTH = 4000

# Fields of the New project form, in the order the POST is read.
# The local model is the card's (`local_models.recommended_local_model`); a
# saved project that names another one keeps it.
# Windows, overlap, characters per page and OCR language are not here:
# `auto_settings.py` decides after the scan. The extra rules have their own
# screen (Instructions) and the package and timeline limits have no screen.
# They are left out on purpose, so that a forged POST with them is ignored.
FORM_FIELDS = (
    "name", "subject", "source_folder", "output_folder", "collection_type", "group_mode",
    "group_pattern", "classification_engine", "processing_mode",
    "parallelism", "role_instructions", "existing_instructions", "extensions",
    "cloud_model", "colab_card", "cloud_consent",
)


@dataclass
class ConfigErrorMessage:
    """One validation problem: a `config_error.*` translation key plus its
    format parameters — not rendered text (see this module's docstring)."""

    key: str
    params: dict[str, object] = field(default_factory=dict)


class ConfigError(Exception):
    """Invalid project configuration. `errors` carries `ConfigErrorMessage`
    entries (key + params), rendered by the caller in its own language —
    see this module's docstring."""

    def __init__(self, errors: list[ConfigErrorMessage]):
        self.errors = errors
        # `str(exc)` is for logs/tracebacks, not the screen — rendered in
        # `DEFAULT_LANGUAGE` since there is no request-scoped language here.
        super().__init__(
            "; ".join(translate(DEFAULT_LANGUAGE, error.key, **error.params) for error in errors)
        )


# The size of each reading part (`reading_parts`). Below the floor, a large
# document would become hundreds of parts; above the ceiling, the part would
# not fit in the answer of the Drive connector.
READING_PART_CHARS_MIN = 10_000
READING_PART_CHARS_MAX = 1_000_000


@dataclass
class ProjectConfig:
    name: str
    source_folder: str
    output_folder: str
    subject: str = ""
    collection_type: str = "processo"
    group_mode: str = "subfolder"
    group_pattern: str = ""
    extensions: list[str] = field(default_factory=lambda: ["all"])
    pages_per_window: int = 16
    overlap: int = 2
    chars_per_page: int = 2000
    ocr_language: str = "por"
    classification_engine: str = ENGINE_AUTOMATIC
    local_model: str = "automatic"
    # Cloud engines only (`engine_cloud`): the model, the Colab card and the
    # person's agreement to send this project's text out of the computer.
    cloud_model: str = AUTOMATIC
    colab_card: str = CARD_A100
    cloud_consent: bool = False
    processing_mode: str = "automatic"
    parallelism: str = "automatic"
    role_instructions: str = ""
    extra_rules: str = ""
    # Instructions the user already uses in the Claude Project: they go above
    # the block generated in `project_instructions.md`, never in its place.
    existing_instructions: str = ""
    # Above this the Claude Project stops answering well (the automatic
    # search already kicks in near 500 thousand). Only warns; never blocks.
    package_token_limit: int = 2_000_000
    # A group with more dated items than this gets its own
    # `timeline-<group>.md`, instead of bloating `timeline.md` (in a large
    # collection, almost every line may come from a single group).
    timeline_split_items: int = 2000
    # The whole text of the large documents in reading parts
    # (`reading_parts`), for claude.ai to read through the Drive connector.
    # On in every project, new or old.
    reading_parts: bool = True
    reading_part_chars: int = 100_000


def _cloud_errors(config: ProjectConfig, *, check_source: bool) -> list[ConfigErrorMessage]:
    """The choices of a cloud engine, checked on creation only. A saved
    project always opens, even after a model leaves the list: the run falls
    back to the engine's first model (`cloud_models.cloud_model`) and refuses
    without the agreement (`engine_cloud`)."""
    errors: list[ConfigErrorMessage] = []
    if not check_source:
        return errors
    engine = config.classification_engine
    if config.cloud_model not in (AUTOMATIC, *CLOUD_MODELS[engine]):
        errors.append(ConfigErrorMessage(
            "config_error.cloud_model_invalid",
            {"value": config.cloud_model, "options": ", ".join(CLOUD_MODELS[engine])},
        ))
    elif engine == ENGINE_COLAB:
        model = cloud_model(engine, config.cloud_model)
        if config.colab_card not in COLAB_CARDS:
            errors.append(ConfigErrorMessage(
                "config_error.colab_card_invalid", {"value": config.colab_card, "options": ", ".join(COLAB_CARDS)},
            ))
        elif not fits_card(config.colab_card, model):
            errors.append(ConfigErrorMessage(
                "config_error.colab_does_not_fit", {"model": model, "card": config.colab_card},
            ))
    if not config.cloud_consent:
        errors.append(ConfigErrorMessage("config_error.cloud_consent_required"))
    return errors


def _validate(config: ProjectConfig, *, check_source: bool) -> list[ConfigErrorMessage]:
    errors: list[ConfigErrorMessage] = []

    if not config.name or not config.name.strip():
        errors.append(ConfigErrorMessage("config_error.name_required"))

    if not config.source_folder or not config.source_folder.strip():
        errors.append(ConfigErrorMessage("config_error.source_folder_required"))
    elif check_source:
        folder = Path(config.source_folder)
        if not folder.exists():
            errors.append(
                ConfigErrorMessage("config_error.source_folder_not_found", {"path": config.source_folder})
            )
        elif not folder.is_dir():
            errors.append(
                ConfigErrorMessage(
                    "config_error.source_folder_not_a_directory", {"path": config.source_folder}
                )
            )

    if not config.output_folder or not config.output_folder.strip():
        errors.append(ConfigErrorMessage("config_error.output_folder_required"))

    if config.collection_type not in COLLECTION_TYPES:
        errors.append(
            ConfigErrorMessage(
                "config_error.collection_type_invalid",
                {"value": config.collection_type, "options": sorted(COLLECTION_TYPES)},
            )
        )

    if config.group_mode not in GROUP_MODES:
        errors.append(
            ConfigErrorMessage(
                "config_error.group_mode_invalid",
                {"value": config.group_mode, "options": sorted(GROUP_MODES)},
            )
        )

    if not config.extensions:
        errors.append(ConfigErrorMessage("config_error.extensions_empty"))
    else:
        unknown = set(config.extensions) - valid_categories()
        if unknown:
            errors.append(
                ConfigErrorMessage(
                    "config_error.extensions_unknown_category",
                    {"unknown": sorted(unknown), "options": sorted(valid_categories())},
                )
            )

    if config.group_mode == "name_pattern" and not config.group_pattern.strip():
        errors.append(ConfigErrorMessage("config_error.group_pattern_required"))
    elif config.group_mode == "name_pattern" and check_source:
        # Only on creation: the field cannot be edited afterwards, and a typo
        # would otherwise surface only in the scan. A saved project keeps
        # loading.
        try:
            re.compile(config.group_pattern)
        except re.error as exc:
            errors.append(
                ConfigErrorMessage(
                    "config_error.group_pattern_invalid",
                    {"value": config.group_pattern, "detail": str(exc)},
                )
            )

    if config.pages_per_window <= 0:
        errors.append(ConfigErrorMessage("config_error.pages_per_window_positive"))

    if not READING_PART_CHARS_MIN <= config.reading_part_chars <= READING_PART_CHARS_MAX:
        errors.append(ConfigErrorMessage(
            "config_error.reading_part_chars_range",
            {"value": config.reading_part_chars, "min": READING_PART_CHARS_MIN, "max": READING_PART_CHARS_MAX},
        ))

    if config.overlap < 0 or (
        config.pages_per_window > 0 and config.overlap >= config.pages_per_window
    ):
        errors.append(ConfigErrorMessage("config_error.overlap_invalid"))

    if config.chars_per_page <= 0:
        errors.append(ConfigErrorMessage("config_error.chars_per_page_positive"))

    if config.package_token_limit <= 0:
        errors.append(ConfigErrorMessage("config_error.package_token_limit_positive"))

    if config.timeline_split_items <= 0:
        errors.append(ConfigErrorMessage("config_error.timeline_split_items_positive"))

    if config.classification_engine in CLOUD_ENGINES:
        errors += _cloud_errors(config, check_source=check_source)
    if config.classification_engine not in CLASSIFICATION_ENGINES:
        errors.append(
            ConfigErrorMessage(
                "config_error.classification_engine_invalid",
                {"value": config.classification_engine, "options": sorted(CLASSIFICATION_ENGINES)},
            )
        )

    if config.processing_mode not in PROCESSING_MODES:
        errors.append(
            ConfigErrorMessage(
                "config_error.processing_mode_invalid",
                {"value": config.processing_mode, "options": sorted(PROCESSING_MODES)},
            )
        )

    if config.parallelism not in PARALLELISM_MODES:
        errors.append(
            ConfigErrorMessage(
                "config_error.parallelism_invalid",
                {"value": config.parallelism, "options": sorted(PARALLELISM_MODES)},
            )
        )

    return errors


# Keys that may be stored in a `config_json` and are not fields: accepted
# and dropped, so that the project still opens.
_RETIRED_FIELDS = frozenset({"planalto_in_package", "review_low_confidence", "pages_per_block"})


@cache
def _field_kinds() -> dict[str, type]:
    """The declared type of each field, read from the dataclass annotations
    (with `from __future__ import annotations`, `Field.type` is text): `str`,
    `int`, `bool` or `list` (the lists are of `str`)."""
    hints = typing.get_type_hints(ProjectConfig)
    return {name: typing.get_origin(hint) or hint for name, hint in hints.items()}


def field_kind(name: str) -> type:
    return _field_kinds()[name]


def defaults() -> dict[str, object]:
    """The defaults of section 6, for each field that has one (the required
    ones are left out). A default list is new on every call."""
    values: dict[str, object] = {}
    for item in fields(ProjectConfig):
        if item.default is not MISSING:
            values[item.name] = item.default
        elif item.default_factory is not MISSING:
            values[item.name] = item.default_factory()
    return values


def default_value(name: str) -> object:
    return defaults()[name]


def extra_rules_errors(text: str, previous: str = "") -> list[ConfigErrorMessage]:
    """The ceiling of the extra rules applies to what changes: a text equal
    to the one already stored passes, so that a project left above the
    ceiling (stored before every save checked it) keeps opening and being
    saved again."""
    if text == previous or len(text) <= EXTRA_RULES_MAX_LENGTH:
        return []
    return [
        ConfigErrorMessage(
            "instructions.extra_rules.too_long", {"size": len(text), "limit": EXTRA_RULES_MAX_LENGTH}
        )
    ]


_INTEGER_TEXT = re.compile(r"[+-]?\d+")
_TRUE_TEXTS = frozenset({"true", "1", "on", "yes"})
_FALSE_TEXTS = frozenset({"false", "0", "off", "no", ""})


def _coerce(kind: type, value: object) -> tuple[bool, object]:
    """`(ok, value)`: the value in the field's type, converted only when
    nothing is lost (text of an integer to `int`; text or 0/1 to `bool`,
    never `bool(text)`, which makes "false" true). `ok=False` when it is
    neither of the type nor convertible; the value then comes back as it
    came."""
    if kind is bool:
        if isinstance(value, bool):
            return True, value
        if isinstance(value, int) and value in (0, 1):
            return True, bool(value)
        if isinstance(value, str) and value.strip().lower() in _TRUE_TEXTS | _FALSE_TEXTS:
            return True, value.strip().lower() in _TRUE_TEXTS
        return False, value
    if kind is int:
        if isinstance(value, int) and not isinstance(value, bool):
            return True, value
        if isinstance(value, str) and _INTEGER_TEXT.fullmatch(value.strip()):
            return True, int(value.strip())
        return False, value
    if kind is list:
        return isinstance(value, list) and all(isinstance(item, str) for item in value), value
    return isinstance(value, kind), value


def load_config(data: dict) -> ProjectConfig:
    """Rebuilds a *saved* configuration (`project.config_json`): merges
    `data` with section 6's defaults, validates and returns it.

    Does not check that the source folder exists: a pen drive, a network
    share or another computer's Drive may be out of reach right now, and
    that must not lock the project (its database lives in the output
    folder). Whoever reads the source reports it there (`SourceFolderUnavailable`).
    New projects go through `config_from_input`, which does check.

    Raises `ConfigError` with the full list of problems found.
    """
    return _build(data, check_source=False)


def config_from_input(data: dict) -> ProjectConfig:
    """Builds a configuration typed by the user (the New project form, the
    command-line script): the same rules as `load_config`, plus the source
    folder has to exist and be a folder, and each value has to be of its
    field's type (text of an integer counts as an integer)."""
    return _build(data, check_source=True)


def _build(data: dict, *, check_source: bool) -> ProjectConfig:
    data = {key: item for key, item in data.items() if key not in _RETIRED_FIELDS}
    # Unknown field: in the user's input, it is refused; in the stored
    # configuration (written by a newer version, for example), it is ignored
    # with a warning in the app's log, and the project opens normally.
    unknown_fields = set(data) - set(_field_kinds())
    if unknown_fields:
        if check_source:
            raise ConfigError(
                [ConfigErrorMessage("config_error.unknown_field", {"field": c}) for c in sorted(unknown_fields)]
            )
        if not unknown_fields <= _warned_unknown_fields:
            _warned_unknown_fields.update(unknown_fields)
            _log.warning(
                "config_json com campo(s) desconhecido(s), ignorado(s): %s", ", ".join(sorted(unknown_fields))
            )
        data = {key: item for key, item in data.items() if key not in unknown_fields}

    # Wrong type: the user's input (`check_source`) is refused; the stored
    # configuration is converted when possible and, when it is not, stays as
    # it came: no project that opened stops opening.
    type_errors = []
    for name, value in list(data.items()):
        ok, data[name] = _coerce(field_kind(name), value)
        if not ok and check_source:
            type_errors.append(ConfigErrorMessage("config_error.type_error", {"detail": f"{name}: {value!r}"}))
    if type_errors:
        raise ConfigError(type_errors)

    try:
        config = ProjectConfig(**data)
    except TypeError as exc:
        # `str(exc)` is Python's own dataclass-constructor error text — always
        # in English regardless of the interface's language (it names a
        # keyword argument, not user-facing prose) — wrapped as the `detail`
        # parameter of a translated key rather than left as a bare string.
        raise ConfigError([ConfigErrorMessage("config_error.type_error", {"detail": str(exc)})])

    errors = _validate(config, check_source=check_source)
    if check_source and isinstance(config.extra_rules, str):
        errors += extra_rules_errors(config.extra_rules)
    if errors:
        raise ConfigError(errors)

    return config


def config_to_json(config: ProjectConfig) -> str:
    return config_data_to_json(asdict(config))


def unknown_fields_of(data: dict) -> dict:
    """The keys of a saved `config_json` this version does not know (written
    by a newer one), with their values. Retired keys are known: not here."""
    known = set(_field_kinds()) | _RETIRED_FIELDS
    return {key: value for key, value in data.items() if key not in known}


def config_data_to_json(data: dict) -> str:
    """The text of `project.config_json`: the same format for whoever stores
    the whole configuration and for whoever merges keys into the raw JSON."""
    return json.dumps(data, ensure_ascii=False)
