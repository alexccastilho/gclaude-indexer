# GClaude Indexer — document collection indexer
# Copyright (C) 2026  Alex Camacho Castilho
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option)
# any later version. See the LICENSE file for details.

"""Loading and validation of the project configuration (spec section 6).

`ConfigError.errors` carries `(key, params)` pairs — translation keys plus
their format parameters, not rendered text — resolved to screen text by
whoever *displays* them (the web screens, via `i18n.translate`), not by
whoever *raises* them. Before this, `_validate()` built
plain Portuguese sentences directly (`f"{field} inválido: ..."`), which
`new_project.html` then showed verbatim under an otherwise-translated "Fix
before continuing" box, regardless of the interface's language. Keys, not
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
from .engine_names import ENGINE_AUTOMATIC, ENGINE_LOCAL, ENGINE_RULES
from .file_types import valid_categories
from .i18n import translate, DEFAULT_LANGUAGE

COLLECTION_TYPES = {"processo", "biblioteca"}
GROUP_MODES = {"subfolder", "name_pattern", "all_together"}
# "claude_code" (manual) saiu na 2.0.0: `project.load_project` converte um
# projeto salvo com ele para "automatic" antes de validar.
CLASSIFICATION_ENGINES = {ENGINE_AUTOMATIC, ENGINE_RULES, ENGINE_LOCAL}

_log = logging.getLogger(__name__)
# Campos desconhecidos já avisados neste processo: `load_project` roda a
# cada pedido, e o aviso não pode virar uma parede de linhas iguais.
_warned_unknown_fields: set[str] = set()
# Explicit user request: an option to force CPU/RAM even with a GPU
# available, in addition to the automatic default (uses the GPU to the
# max, overflows to RAM). Only affects the 'local' engine — see
# `engine_local.py:_num_gpu_for`.
PROCESSING_MODES = {"automatic", "gpu", "cpu"}

# Teto do que a caixa "Regras extras do projeto" aceita. As regras vão para
# as instruções do Claude; o prompt por página do modelo local (2.1.0) não
# leva o bloco do projeto, então o modelo não as lê. Texto acima do teto é
# recusado, nunca cortado em silêncio.
EXTRA_RULES_MAX_LENGTH = 4000

# Campos do formulário Novo projeto, na ordem em que o POST é lido.
# Janelas, sobreposição, caracteres por página e idioma do OCR não estão aqui
# (2.0.0): `auto_settings.py` decide depois da varredura. As regras extras têm
# tela própria (Instruções) e os limites do pacote e da linha do tempo não têm
# tela. Ficam fora de propósito, para um POST forjado com eles ser ignorado.
FORM_FIELDS = (
    "name", "subject", "source_folder", "output_folder", "collection_type", "group_mode",
    "group_pattern", "classification_engine", "local_model", "processing_mode",
    "parallelism", "role_instructions", "existing_instructions", "extensions",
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


# 2.1.7: o tamanho de cada parte de leitura (`reading_parts`). Abaixo do
# piso, um documento grande viraria centenas de partes; acima do teto, a
# parte não caberia na resposta do conector do Drive.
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
    processing_mode: str = "automatic"
    parallelism: str = "automatic"
    role_instructions: str = ""
    extra_rules: str = ""
    # Instruções que o usuário já usa no Projeto do Claude: entram acima do
    # bloco gerado em `project_instructions.md`, nunca no lugar dele.
    existing_instructions: str = ""
    # Acima disto o Projeto do Claude deixa de responder bem (a busca
    # automática já entra perto de 500 mil). Só avisa; nunca bloqueia.
    package_token_limit: int = 2_000_000
    # Um grupo com mais peças datadas do que isto ganha `timeline-<grupo>.md`
    # próprio, em vez de inflar o `timeline.md` (num acervo grande, quase
    # todas as linhas podem vir de um único grupo).
    timeline_split_items: int = 2000
    # 2.1.7: o texto inteiro dos documentos grandes em partes de leitura
    # (`reading_parts`), para o claude.ai ler pelo conector do Drive. Ligado
    # em todo projeto, novo ou antigo.
    reading_parts: bool = True
    reading_part_chars: int = 100_000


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
        # used to surface only in the scan. A saved project keeps loading.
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


# Chaves que já foram campo e não são mais. `planalto_in_package` (fases
# 31 a 37) ficou gravada no `config_json` de todo projeto criado até a
# 1.7.5; sem isto, esses projetos não abririam mais. `pages_per_block` não
# tinha efeito desde que a janela passou a ser o corte; está gravada em todo
# projeto criado até a 2.1.
_RETIRED_FIELDS = frozenset({"planalto_in_package", "review_low_confidence", "pages_per_block"})


@cache
def _field_kinds() -> dict[str, type]:
    """O tipo declarado de cada campo, lido das anotações do dataclass (com
    `from __future__ import annotations`, `Field.type` é texto): `str`,
    `int`, `bool` ou `list` (as listas são de `str`)."""
    hints = typing.get_type_hints(ProjectConfig)
    return {name: typing.get_origin(hint) or hint for name, hint in hints.items()}


def field_kind(name: str) -> type:
    return _field_kinds()[name]


def defaults() -> dict[str, object]:
    """Os padrões da seção 6, por campo que tem um (os obrigatórios ficam de
    fora). Uma lista padrão é nova a cada chamada."""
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
    """O teto das regras extras vale para o que muda: um texto igual ao já
    gravado passa, para um projeto que ficou acima do teto (gravado antes de
    toda gravação conferir) seguir abrindo e sendo regravado."""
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
    """`(ok, valor)`: o valor no tipo do campo, convertido só quando não há
    perda (texto de inteiro para `int`; texto ou 0/1 para `bool`, nunca
    `bool(texto)`, que faz de "false" verdadeiro). `ok=False` quando não é do
    tipo nem conversível; aí o valor volta como veio."""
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
    data = {chave: valor for chave, valor in data.items() if chave not in _RETIRED_FIELDS}
    # Campo desconhecido: na entrada do usuário, recusa; na configuração
    # gravada (por exemplo, por uma versão mais nova), é ignorado com um
    # aviso no log do app, e o projeto abre normalmente.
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
        data = {chave: valor for chave, valor in data.items() if chave not in unknown_fields}

    # Tipo errado: a entrada do usuário (`check_source`) é recusada; a
    # configuração gravada é convertida quando dá e, quando não dá, fica como
    # veio, como sempre ficou: nenhum projeto que abria deixa de abrir.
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
    """O texto de `project.config_json`: o mesmo formato para quem grava a
    configuração inteira e para quem mescla chaves no JSON cru."""
    return json.dumps(data, ensure_ascii=False)
