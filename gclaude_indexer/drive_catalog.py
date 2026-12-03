# GClaude Indexer — document collection indexer
# Copyright (C) 2026  Alex Camacho Castilho
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option)
# any later version. See the LICENSE file for details.

r"""2.1.11: a lista de projetos acompanha o Google Drive sem configuração.

Os projetos ficam no Drive e sincronizam; a lista deles (`catalog.py`)
ficava em cada máquina. O catálogo compartilhado resolve isso para quem o
configura nos dois computadores, e quase ninguém configura: o projeto
aparecia num computador e não no outro. Pior, a lista guarda o caminho
absoluto, e o Drive muda de caminho sozinho (outra letra de unidade, ou o
"Meu Drive" passa a ser espelhado em `C:\Users\...\Meu Drive (conta)` e na
unidade fica só `Meu Drive.lnk`): a entrada passava a apontar para um lugar
que não existe.

Este módulo faz duas coisas, as duas sem perguntar nada:

1. **Lista dentro de cada "Meu Drive".** Em `<Meu Drive>/.gclaude-indexer/
   projects.json` ficam os projetos daquela conta, com o caminho relativo ao
   "Meu Drive" (igual em todo computador). Cada máquina publica ali os
   projetos que tem e adota os que ainda não conhece. A lista local continua
   sendo a que o resto do programa lê, e o id continua sendo de cada máquina.

2. **Reencontrar a pasta que mudou de caminho.** A entrada cuja pasta não
   existe mais é procurada, pelo fim do caminho, dentro dos "Meu Drive" de
   agora. Só vale um candidato único, com `project.db`, com o mesmo nome de
   projeto e que não seja outro projeto da lista; qualquer dúvida fica para a
   tela "Localizar".

**Na dúvida, o projeto aparece.** Nada sai da lista por estar ausente do
arquivo do Drive (ele pode ter voltado a uma versão antiga num conflito de
sincronização): só sai o que tem marca de exclusão, gravada quando alguém
exclui o projeto. A marca não tem data, porque os relógios de duas máquinas
não se comparam: registrar o projeto de novo é o que a apaga. Um arquivo
ilegível nunca é sobrescrito, e daqui nenhuma pasta de projeto é apagada.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from . import catalog, json_store, paths
from .project import describe_project

CATALOG_FOLDER_NAME = ".gclaude-indexer"
CATALOG_FILE_NAME = "projects.json"
FORMAT_VERSION = 1

# `off` desliga tudo: nenhuma unidade é procurada, nada é lido nem gravado
# fora da pasta local. A suíte de testes roda assim (`conftest.py` da raiz).
SWITCH_ENV = "GCLAUDE_INDEXER_DRIVE_CATALOG"

# Uma sincronização por vez no processo: duas abas abrindo a tela de
# Projetos fariam ler-alterar-gravar na mesma lista.
_LOCK = threading.RLock()

_DETECTION_SECONDS = 120.0
# Sem nenhum "Meu Drive": o Drive pode ainda estar iniciando.
_EMPTY_DETECTION_SECONDS = 10.0
_detected: tuple[float, list[Path]] | None = None
# Destino de cada `Meu Drive.lnk`: cada leitura é um PowerShell.
_lnk_targets: dict[str, str | None] = {}

_UNREADABLE = object()

# Quem sabe se um projeto está aberto ou com etapa rodando é a interface
# (`web/state.py`), que se registra aqui.
_in_use_check = None


def enabled() -> bool:
    return os.environ.get(SWITCH_ENV, "").strip().lower() != "off"


def set_in_use_check(check) -> None:
    global _in_use_check
    _in_use_check = check


def _in_use(entry: catalog.CatalogEntry) -> bool:
    if _in_use_check is None:
        return False
    try:
        return bool(_in_use_check(entry.output_folder))
    except Exception:  # noqa: BLE001 - na dúvida está em uso: nada sai da lista
        return True


# --- onde ficam os "Meu Drive" ------------------------------------------------


def _drive_roots() -> list[Path]:
    if os.name != "nt":
        return []
    listdrives = getattr(os, "listdrives", None)  # Python 3.12
    if listdrives is not None:
        try:
            return [Path(drive) for drive in listdrives()]
        except OSError:
            return []
    import string

    return [Path(f"{letter}:\\") for letter in string.ascii_uppercase if os.path.exists(f"{letter}:\\")]


def _lnk_target(lnk: Path) -> str | None:
    key = str(lnk)
    if key not in _lnk_targets:
        target = paths._shortcut_target(lnk)
        if not target:
            # Sem resposta (o Drive ainda iniciando): não guarda a falha, ou o
            # "Meu Drive" ficaria invisível até o programa ser reaberto.
            return None
        _lnk_targets[key] = target
    return _lnk_targets[key]


def _my_drive_in(root: Path) -> Path | None:
    """O "Meu Drive" de uma unidade: a pasta, ou o destino do atalho que o
    Drive deixa no lugar dela quando espelha a conta numa pasta local."""
    for name in paths._MY_DRIVE_NAMES:
        try:
            direct = root / name
            if direct.is_dir():
                return direct
            lnk = root / f"{name}.lnk"
            if lnk.exists():
                target = _lnk_target(lnk)
                if target and Path(target).is_dir():
                    return Path(target)
        except OSError:
            continue
    return None


def _detect_my_drive_folders() -> list[Path]:
    found: list[Path] = []
    seen: set[str] = set()
    for root in _drive_roots():
        folder = _my_drive_in(root)
        if folder is None:
            continue
        key = paths.folder_key(folder)
        if key not in seen:
            seen.add(key)
            found.append(folder)
    return found


def my_drive_folders() -> list[Path]:
    """Os "Meu Drive" desta máquina, um por conta. Guardado por pouco tempo:
    a tela de Projetos pergunta a cada abertura."""
    global _detected
    now = time.monotonic()
    if _detected is not None:
        when, folders = _detected
        if now - when < (_DETECTION_SECONDS if folders else _EMPTY_DETECTION_SECONDS):
            return list(folders)
    folders = _detect_my_drive_folders()
    _detected = (now, folders)
    return list(folders)


def forget_detected_folders() -> None:
    global _detected
    _detected = None
    _lnk_targets.clear()


# --- o arquivo no Drive ---------------------------------------------------------


def _catalog_file(root: Path) -> Path:
    return Path(root) / CATALOG_FOLDER_NAME / CATALOG_FILE_NAME


def _fold(relative: str) -> str:
    return relative.replace("\\", "/").strip("/").casefold()


def _relative(folder, root: Path) -> str | None:
    """`folder` relativo ao "Meu Drive" `root`, com `/`, ou `None` se não
    está dentro dele. A comparação é pela chave da pasta (sem maiúsculas);
    o texto devolvido guarda a grafia do disco. `normcase` não muda o
    comprimento, então o corte vale para os dois."""
    folder_key, root_key = paths.folder_key(folder), paths.folder_key(root)
    prefix = root_key.rstrip("\\/") + os.sep
    if not folder_key.startswith(prefix):
        return None
    try:
        spelled = str(Path(os.path.abspath(str(folder))).resolve(strict=False))
    except (OSError, RuntimeError):
        spelled = os.path.abspath(str(folder))
    if len(spelled) != len(folder_key):
        spelled = folder_key
    return spelled[len(prefix):].replace("\\", "/").strip("/") or None


def _read(root: Path):
    """A lista do Drive: `{"projects": [...], "removed": [...]}`. Vazia se o
    arquivo não existe; `_UNREADABLE` se existe e não é o que gravamos (meio
    baixado, em conflito, de uma versão futura): esse ninguém toca."""
    path = _catalog_file(root)
    try:
        exists = path.exists()
    except OSError:
        return _UNREADABLE
    if not exists:
        return {"projects": [], "removed": []}
    raw = json_store.read_json(path, _UNREADABLE)
    if not isinstance(raw, dict):
        return _UNREADABLE
    projects, removed = raw.get("projects", []), raw.get("removed", [])
    if not isinstance(projects, list) or not isinstance(removed, list):
        return _UNREADABLE
    version = raw.get("version", FORMAT_VERSION)
    if not isinstance(version, int) or version > FORMAT_VERSION:
        return _UNREADABLE
    return {
        "projects": [
            p for p in projects
            if isinstance(p, dict) and isinstance(p.get("folder"), str) and p["folder"].strip()
        ],
        "removed": [r for r in removed if isinstance(r, str) and r.strip()],
    }


def _write(root: Path, document: dict) -> bool:
    path = _catalog_file(root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        json_store.write_json(path, {
            "version": FORMAT_VERSION,
            "projects": document["projects"],
            "removed": document["removed"],
        })
    except OSError:
        # Drive sem espaço, só leitura ou ainda montando: a lista local
        # segue valendo, e a próxima abertura tenta de novo.
        return False
    return True


def _has_project(folder) -> bool:
    try:
        return (Path(folder) / paths.PROJECT_DB_NAME).is_file()
    except OSError:
        return False


def _resolved_entries() -> list[catalog.CatalogEntry]:
    from dataclasses import replace

    folder = catalog.catalog_folder()
    return [replace(e, output_folder=e.resolved_output_folder(folder)) for e in catalog.list_projects()]


# --- publicar e adotar ----------------------------------------------------------


def _publish_and_adopt(root: Path) -> bool:
    """Uma passada num "Meu Drive". Devolve se a lista local mudou."""
    document = _read(root)
    if document is _UNREADABLE:
        return False

    removed = {_fold(r) for r in document["removed"]}
    listed = {_fold(p["folder"]) for p in document["projects"]}
    local_changed = False
    drive_changed = False

    # 1. O que outro computador excluiu sai da lista daqui. Nunca a pasta.
    entries = _resolved_entries()
    for entry in entries:
        relative = _relative(entry.output_folder, root)
        if relative is None or _fold(relative) not in removed or _in_use(entry):
            continue
        catalog.remove_project(entry.id)
        local_changed = True
    if local_changed:
        entries = _resolved_entries()
    known = {paths.folder_key(e.output_folder) for e in entries}

    # 2. O que o Drive lista e esta máquina não conhece entra, se a pasta já
    #    chegou. Enquanto o Drive não terminou de baixar, nada aparece.
    for project in document["projects"]:
        if _fold(project["folder"]) in removed:
            continue
        try:
            folder = paths.resolve_within(root, project["folder"])
        except (ValueError, OSError):
            continue  # caminho que sai do "Meu Drive": não é nosso
        if paths.folder_key(folder) in known or not _has_project(folder):
            continue
        name = project.get("name")
        catalog.register_project(name if isinstance(name, str) and name.strip() else folder.name, str(folder))
        known.add(paths.folder_key(folder))
        local_changed = True

    # 3. O que esta máquina tem neste "Meu Drive" e o arquivo não cita.
    for entry in entries:
        relative = _relative(entry.output_folder, root)
        if relative is None or _fold(relative) in removed or _fold(relative) in listed:
            continue
        if not _has_project(entry.output_folder):
            continue
        document["projects"].append({"name": entry.name, "created_at": entry.created_at, "folder": relative})
        listed.add(_fold(relative))
        drive_changed = True

    if drive_changed:
        _write(root, document)
    return local_changed


# --- a pasta mudou de caminho ---------------------------------------------------


def _candidates(old_folder: str, roots: list[Path]) -> list[Path]:
    """Pastas com projeto que terminam como o caminho antigo, dentro dos
    "Meu Drive" de agora. Do fim mais longo para o mais curto; o primeiro
    comprimento que achar alguma coisa decide."""
    parts = Path(old_folder).parts
    for start in range(1, len(parts)):
        tail = parts[start:]
        found: list[Path] = []
        seen: set[str] = set()
        for root in roots:
            candidate = Path(root).joinpath(*tail)
            key = paths.folder_key(candidate)
            if key not in seen and _has_project(candidate):
                seen.add(key)
                found.append(candidate)
        if found:
            return found
    return []


def _relink_moved(roots: list[Path]) -> bool:
    from . import relocation

    if not roots:
        return False
    changed = False
    entries = _resolved_entries()
    known = {paths.folder_key(e.output_folder) for e in entries}
    for entry in entries:
        if _has_project(entry.output_folder):
            continue
        if relocation.in_flight(entry.output_folder) or relocation.pending_for(entry.output_folder):
            continue  # mudança de pasta feita pelo programa: ela mesma se resolve
        found = _candidates(entry.output_folder, roots)
        if len(found) != 1 or paths.folder_key(found[0]) in known:
            continue
        summary = describe_project(found[0])
        if summary is None or (summary.name or "").strip() != (entry.name or "").strip():
            continue
        relocation.adopt_new_path(entry.output_folder, found[0])
        known.add(paths.folder_key(found[0]))
        changed = True
    return changed


# --- o que o resto do programa chama --------------------------------------------


def synchronize() -> bool:
    """Reencontra as pastas que mudaram de caminho e acerta a lista local
    com a de cada "Meu Drive". Devolve se a lista local mudou. Nunca
    levanta: uma lista incompleta por um minuto se recupera; a tela de
    Projetos fora do ar, não."""
    if not enabled():
        return False
    with _LOCK:
        try:
            roots = [root for root in my_drive_folders() if Path(root).is_dir()]
            changed = _relink_moved(roots)
            for root in roots:
                changed = _publish_and_adopt(root) or changed
            return changed
        except Exception:  # noqa: BLE001 - a lista do Drive nunca derruba uma tela
            return False


def _roots_holding(output_folder) -> list[tuple[Path, str]]:
    found = []
    for root in my_drive_folders():
        relative = _relative(output_folder, root)
        if relative is not None:
            found.append((Path(root), relative))
    return found


def mark_removed(output_folder) -> None:
    """O usuário excluiu o projeto: os outros computadores tiram da lista."""
    if not enabled():
        return
    with _LOCK:
        for root, relative in _roots_holding(output_folder):
            document = _read(root)
            if document is _UNREADABLE:
                continue
            key = _fold(relative)
            document["projects"] = [p for p in document["projects"] if _fold(p["folder"]) != key]
            if key not in {_fold(r) for r in document["removed"]}:
                document["removed"].append(relative)
            _write(root, document)


def mark_registered(output_folder) -> None:
    """O usuário criou ou abriu o projeto nesta pasta: uma marca de exclusão
    antiga deixa de valer, e ele é publicado na hora."""
    if not enabled():
        return
    with _LOCK:
        for root, relative in _roots_holding(output_folder):
            document = _read(root)
            if document is _UNREADABLE:
                continue
            key = _fold(relative)
            kept = [r for r in document["removed"] if _fold(r) != key]
            if len(kept) != len(document["removed"]):
                document["removed"] = kept
                _write(root, document)
            _publish_and_adopt(root)
