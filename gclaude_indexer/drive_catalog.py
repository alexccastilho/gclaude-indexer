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

O arquivo, que depois de publicado é contrato entre versões:

    {"version": 1,
     "projects": [{"name": ..., "created_at": ..., "folder": "<relativo>"}],
     "removed":  ["<relativo>", ...],
     "moved":    [{"from": "<relativo>", "to": "<relativo>"}, ...]}

`moved` é a pasta que mudou de lugar dentro do mesmo "Meu Drive" (o programa
a moveu, ou o usuário a apontou em "Localizar"): o outro computador corrige
a entrada dele, com o mesmo id, em vez de ficar com uma quebrada e outra
nova. Chaves que esta versão não conhece são devolvidas como vieram.
"""

from __future__ import annotations

import os
import posixpath
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import catalog, json_store, paths
from .project import describe_project

CATALOG_FOLDER_NAME = ".gclaude-indexer"
CATALOG_FILE_NAME = "projects.json"
FORMAT_VERSION = 1
_KNOWN_KEYS = ("version", "projects", "removed", "moved")

# `off` desliga tudo: nenhuma unidade é procurada, nada é lido nem gravado
# fora da pasta local. A suíte de testes roda assim (`conftest.py` da raiz).
SWITCH_ENV = "GCLAUDE_INDEXER_DRIVE_CATALOG"

# Uma sincronização por vez no processo: duas abas abrindo a tela de
# Projetos fariam ler-alterar-gravar na mesma lista. As rotas que registram
# ou excluem um projeto seguram o mesmo cadeado (`exclusive`).
_LOCK = threading.RLock()
# Quanto uma tela espera por outra sincronização antes de seguir sem ela.
_LOCK_WAIT_SECONDS = 3.0
_state = threading.local()

_DETECTION_SECONDS = 120.0
# Sem nenhum "Meu Drive": o Drive pode ainda estar iniciando.
_EMPTY_DETECTION_SECONDS = 10.0
# Um projeto cuja pasta sumiu manda procurar os "Meu Drive" de novo, sem
# esperar os dois minutos; as sondagens da tela chegam em rajada.
_FORCED_DETECTION_SECONDS = 5.0
_last_forced_detection = float("-inf")
_detected: tuple[float, list[Path]] | None = None
# Destino de cada `Meu Drive.lnk`: cada leitura é um PowerShell. Vale
# enquanto a detecção valer.
_lnk_targets: dict[str, str] = {}

# Só unidade fixa: a do Google Drive para computador é uma (confira com
# `Win32_LogicalDisk`, `DriveType` 3). Pendrive, rede e CD ficam de fora: um
# `Meu Drive.lnk` plantado ali apontaria o programa para onde o dono do
# pendrive quisesse, e uma unidade de rede fora do ar trava a tela.
_DRIVE_FIXED = 3

# Projetos que o usuário registrou aqui e cuja marca de exclusão no Drive
# ainda precisa sair. Fica em arquivo: a gravação no Drive pode falhar agora
# e o programa ser fechado antes da próxima tentativa.
_PENDING_FILE_NAME = "drive_catalog_pending.json"

_UNREADABLE = object()

# Quem sabe se um projeto está aberto ou com etapa rodando, e como soltar o
# que o servidor segura pelo caminho antigo, é a interface (`web/state.py`).
_in_use_check = None
_before_relink = None


def enabled() -> bool:
    return os.environ.get(SWITCH_ENV, "").strip().lower() != "off"


def set_in_use_check(check) -> None:
    global _in_use_check
    _in_use_check = check


def set_before_relink(hook) -> None:
    """`hook(output_folder) -> bool`: solta leitor, trava e caches do caminho
    antigo; `False` se não dá agora (uma etapa rodando)."""
    global _before_relink
    _before_relink = hook


def _in_use(entry: catalog.CatalogEntry) -> bool:
    if _in_use_check is None:
        return False
    try:
        return bool(_in_use_check(entry.output_folder))
    except Exception:  # noqa: BLE001 - na dúvida está em uso: nada sai da lista
        return True


def _may_relink(entry: catalog.CatalogEntry) -> bool:
    if _before_relink is None:
        return not _in_use(entry)
    try:
        return bool(_before_relink(entry.output_folder))
    except Exception:  # noqa: BLE001 - na dúvida, fica para a tela "Localizar"
        return False


@contextmanager
def exclusive():
    """Para quem registra ou exclui um projeto: a sincronização de outra aba
    não entra no meio (entre gravar a lista local e acertar a do Drive)."""
    with _LOCK:
        yield


# --- onde ficam os "Meu Drive" ------------------------------------------------


def _logical_drives() -> list[str]:
    listdrives = getattr(os, "listdrives", None)  # Python 3.12
    if listdrives is not None:
        try:
            return list(listdrives())
        except OSError:
            return []
    import string

    return [f"{letter}:\\" for letter in string.ascii_uppercase if os.path.exists(f"{letter}:\\")]


def _drive_type(root: str) -> int:
    if os.name != "nt":
        return _DRIVE_FIXED
    try:
        import ctypes

        return int(ctypes.windll.kernel32.GetDriveTypeW(str(root)))
    except Exception:  # noqa: BLE001 - sem resposta do Windows, a unidade fica de fora
        return 0


def _drive_roots() -> list[Path]:
    if os.name != "nt":
        return []
    return [Path(drive) for drive in _logical_drives() if _drive_type(drive) == _DRIVE_FIXED]


_LOCAL_ABSOLUTE = re.compile(r"^[A-Za-z]:[\\/]")


def _acceptable_target(target: str) -> bool:
    r"""O destino de um `Meu Drive.lnk` só serve se for uma pasta comum de um
    disco fixo. Conferido pelo texto, antes de tocar no caminho: perguntar ao
    Windows por `\\servidor\pasta` já abre a conexão de rede."""
    if not _LOCAL_ABSOLUTE.match(target):
        return False  # rede (UNC) ou caminho relativo
    path = Path(os.path.normpath(target))  # `C:\pasta\..` é a raiz
    if len(path.parts) < 2:
        return False  # a raiz de uma unidade não é o "Meu Drive" de ninguém
    return _drive_type(path.anchor) == _DRIVE_FIXED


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
                if target and _acceptable_target(target) and Path(target).is_dir():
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
    # O atalho pode ter mudado de destino (outra conta, outra pasta
    # espelhada): o que se sabia dele vence junto.
    _lnk_targets.clear()
    folders = _detect_my_drive_folders()
    _detected = (now, folders)
    return list(folders)


def forget_detected_folders() -> None:
    global _detected, _last_forced_detection
    _detected = None
    _last_forced_detection = float("-inf")
    _lnk_targets.clear()


# --- o arquivo no Drive ---------------------------------------------------------


def _catalog_file(root: Path) -> Path:
    return Path(root) / CATALOG_FOLDER_NAME / CATALOG_FILE_NAME


def _fold(relative: str) -> str:
    """A chave de comparação de um caminho relativo, como o Windows compara:
    minúsculas, não `casefold` (`Straße` e `STRASSE` são pastas diferentes,
    ver `paths.folder_key`), e sem `//` nem `.` no meio. Vazio para o que
    não aponta para uma pasta dentro do "Meu Drive"."""
    text = posixpath.normpath(str(relative).replace("\\", "/")).strip("/")
    return "" if text in ("", ".") else text.lower()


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
    """A lista do Drive. Vazia se o arquivo não existe; `_UNREADABLE` se
    existe e não é o que gravamos (meio baixado, em conflito, de uma versão
    futura, de outro programa): esse ninguém toca."""
    path = _catalog_file(root)
    try:
        exists = path.exists()
    except OSError:
        return _UNREADABLE
    if not exists:
        return {"projects": [], "removed": [], "moved": [], "extra": {}}
    raw = json_store.read_json(path, _UNREADABLE)
    if not isinstance(raw, dict):
        return _UNREADABLE
    version = raw.get("version")
    # `type(...) is int`: `True` também é `int` em Python.
    if type(version) is not int or not 1 <= version <= FORMAT_VERSION:
        return _UNREADABLE
    projects, removed, moved = raw.get("projects", []), raw.get("removed", []), raw.get("moved", [])
    if not isinstance(projects, list) or not isinstance(removed, list) or not isinstance(moved, list):
        return _UNREADABLE
    return {
        "projects": [
            p for p in projects
            if isinstance(p, dict) and isinstance(p.get("folder"), str) and _fold(p["folder"])
        ],
        "removed": [r for r in removed if isinstance(r, str) and _fold(r)],
        "moved": [
            m for m in moved
            if isinstance(m, dict) and isinstance(m.get("from"), str) and isinstance(m.get("to"), str)
            and _fold(m["from"]) and _fold(m["to"]) and _fold(m["from"]) != _fold(m["to"])
        ],
        "extra": {key: value for key, value in raw.items() if key not in _KNOWN_KEYS},
    }


def _write(root: Path, document: dict) -> bool:
    path = _catalog_file(root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        json_store.write_json(path, {
            **document.get("extra", {}),
            "version": FORMAT_VERSION,
            "projects": document["projects"],
            "removed": document["removed"],
            "moved": document.get("moved", []),
        })
    except OSError:
        # Drive sem espaço, só leitura ou ainda montando: a lista local
        # segue valendo, e a próxima abertura tenta de novo.
        return False
    return True


def _has_project(folder) -> bool:
    """Há um `project.db` com conteúdo: o Drive cria o arquivo vazio antes
    de baixá-lo."""
    try:
        path = Path(folder) / paths.PROJECT_DB_NAME
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _recorded_folder(folder) -> str | None:
    """O caminho da saída gravado dentro do `project.db`, só lendo."""
    try:
        conn = sqlite3.connect(
            paths.sqlite_readonly_uri(Path(folder) / paths.PROJECT_DB_NAME), uri=True, timeout=10,
        )
    except sqlite3.Error:
        return None
    try:
        row = conn.execute("SELECT output_folder FROM project ORDER BY id LIMIT 1").fetchone()
        return str(row[0]) if row and row[0] else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _resolved_entries() -> list[catalog.CatalogEntry]:
    from dataclasses import replace

    folder = catalog.catalog_folder()
    return [replace(e, output_folder=e.resolved_output_folder(folder)) for e in catalog.list_projects()]


def _valid_date(value) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return value.strip()


# --- o que o usuário registrou aqui e ainda tem marca no Drive -----------------


def _pending_file() -> Path:
    return paths.machine_local_folder() / _PENDING_FILE_NAME


def _pending() -> list[str]:
    raw = json_store.read_json(_pending_file(), [])
    return [item for item in raw if isinstance(item, str)] if isinstance(raw, list) else []


def _set_pending(folders: list[str]) -> None:
    try:
        json_store.write_json(_pending_file(), folders)
    except OSError:
        pass


def _add_pending(output_folder) -> None:
    key = paths.folder_key(output_folder)
    folders = _pending()
    if key not in {paths.folder_key(f) for f in folders}:
        _set_pending(folders + [str(output_folder)])


def _drop_pending(keys: set[str]) -> None:
    if not keys:
        return
    folders = _pending()
    kept = [f for f in folders if paths.folder_key(f) not in keys]
    if len(kept) != len(folders):
        _set_pending(kept)


# --- publicar e adotar ----------------------------------------------------------


def _moved_target(document: dict, relative: str) -> str | None:
    """Para onde foi a pasta `relative`, seguindo os registros de mudança."""
    route = {_fold(m["from"]): m["to"] for m in document["moved"]}
    current, target = _fold(relative), None
    for _step in range(len(route) + 1):
        if current not in route:
            break
        target = route[current]
        current = _fold(target)
    return target


def _deferred() -> set[str]:
    """Pastas para onde um projeto da lista vai ser levado assim que der
    (uma etapa rodando agora): reservadas, para não entrarem como outro
    projeto enquanto isso."""
    if not hasattr(_state, "deferred"):
        _state.deferred = set()
    return _state.deferred


def _publish_and_adopt(root: Path, amend=None) -> bool:
    """Uma passada num "Meu Drive". Devolve se a lista local mudou.

    `amend(document) -> bool`: o que quem chama quer mudar na lista do
    Drive, aplicado sobre a leitura desta passada e gravado junto, numa
    gravação só."""
    # Daqui para dentro, quem corrige um caminho (`adopt_new_path`) não
    # volta a mexer na lista do Drive: esta passada grava o que leu.
    _state.depth = getattr(_state, "depth", 0) + 1
    try:
        return _publish_and_adopt_unguarded(root, amend)
    finally:
        _state.depth -= 1


def _publish_and_adopt_unguarded(root: Path, amend) -> bool:
    from . import relocation

    document = _read(root)
    if document is _UNREADABLE:
        return False

    local_changed = False
    drive_changed = bool(amend(document)) if amend is not None else False

    # 0. O que o usuário registrou aqui vale mais que a marca de exclusão e
    #    que o registro de mudança: os dois saem. Se a gravação falhar, a
    #    pendência fica e o projeto não sai da lista por causa da marca.
    kept_here: dict[str, str] = {}  # caminho relativo dobrado -> chave da pasta
    for folder in _pending():
        relative = _relative(folder, root)
        if relative is not None:
            kept_here[_fold(relative)] = paths.folder_key(folder)
    if kept_here:
        removed_before, moved_before = len(document["removed"]), len(document["moved"])
        document["removed"] = [r for r in document["removed"] if _fold(r) not in kept_here]
        document["moved"] = [m for m in document["moved"] if _fold(m["from"]) not in kept_here]
        if (len(document["removed"]), len(document["moved"])) != (removed_before, moved_before):
            drive_changed = True

    removed = {_fold(r) for r in document["removed"]}
    entries = _resolved_entries()
    known = {paths.folder_key(e.output_folder) for e in entries}

    # 1. A pasta que mudou de lugar dentro deste "Meu Drive" em outro
    #    computador: a entrada daqui acompanha, com o mesmo id.
    for entry in entries:
        relative = _relative(entry.output_folder, root)
        if relative is None or _has_project(entry.output_folder):
            continue
        target = _moved_target(document, relative)
        if target is None or _fold(target) in removed:
            continue
        try:
            folder = paths.resolve_within(root, target)
        except (ValueError, OSError):
            continue
        key = paths.folder_key(folder)
        if key == paths.folder_key(root) or key in known or describe_project(folder) is None:
            continue
        if (
            relocation.in_flight(entry.output_folder) or relocation.pending_for(entry.output_folder)
            or not _may_relink(entry)
        ):
            _deferred().add(key)
            continue
        relocation.adopt_new_path(entry.output_folder, folder)
        known.add(paths.folder_key(folder))
        local_changed = True

    # 2. O que outro computador excluiu sai da lista daqui. Nunca a pasta.
    removed_here = False
    leaving = []
    for entry in _resolved_entries() if local_changed else entries:
        relative = _relative(entry.output_folder, root)
        if relative is None or _in_use(entry):
            continue
        gone = _fold(relative) in removed
        if not gone and not _has_project(entry.output_folder):
            # Movido em outro computador e excluído lá depois: a marca ficou
            # na pasta nova, e a entrada daqui ainda aponta para a antiga.
            target = _moved_target(document, relative)
            gone = target is not None and _fold(target) in removed
        if gone:
            leaving.append(paths.folder_key(entry.output_folder))
    for key in leaving:
        # Pela pasta, relida a cada vez: com o catálogo compartilhado, tirar
        # uma entrada pode renumerar as outras.
        for entry in _resolved_entries():
            if paths.folder_key(entry.output_folder) == key:
                catalog.remove_project(entry.id)
                removed_here = True
                break
    local_changed = local_changed or removed_here
    if local_changed:
        entries = _resolved_entries()
    known = {paths.folder_key(e.output_folder) for e in entries}

    # 3. O que o Drive lista e esta máquina não conhece entra, se a pasta já
    #    chegou inteira. Enquanto o Drive não terminou de baixar, nada aparece.
    root_key = paths.folder_key(root)
    for project in document["projects"]:
        if _fold(project["folder"]) in removed:
            continue
        try:
            folder = paths.resolve_within(root, project["folder"])
        except (ValueError, OSError):
            continue  # caminho que sai do "Meu Drive": não é nosso
        key = paths.folder_key(folder)
        if key == root_key or key in known or key in _deferred() or not _has_project(folder):
            continue
        if relocation.in_flight(folder) or relocation.pending_for(folder):
            continue  # o programa está trazendo um projeto da lista para cá
        summary = describe_project(folder)
        if summary is None:
            continue  # o banco ainda não abre: meio baixado
        name = project.get("name")
        if not isinstance(name, str) or not name.strip():
            name = summary.name or folder.name
        catalog.register_project(name, str(folder), created_at=_valid_date(project.get("created_at")))
        known.add(key)
        local_changed = True

    # 4. O que esta máquina tem neste "Meu Drive" e o arquivo não cita.
    listed = {_fold(p["folder"]) for p in document["projects"]}
    for entry in entries:
        relative = _relative(entry.output_folder, root)
        if relative is None or _fold(relative) in removed or not _has_project(entry.output_folder):
            continue
        key = _fold(relative)
        stale = [m for m in document["moved"] if _fold(m["from"]) == key]
        if stale:
            # Há projeto de novo na pasta de onde outro saiu.
            document["moved"] = [m for m in document["moved"] if _fold(m["from"]) != key]
            drive_changed = True
        if key in listed:
            continue
        document["projects"].append({"name": entry.name, "created_at": entry.created_at, "folder": relative})
        listed.add(key)
        drive_changed = True

    if not drive_changed or _write(root, document):
        _drop_pending(set(kept_here.values()))
    return local_changed


# --- a pasta mudou de caminho ---------------------------------------------------


_MIRRORED = re.compile(
    r"^(?:%s) \(.+\)$" % "|".join(re.escape(name) for name in paths._MY_DRIVE_NAMES), re.IGNORECASE,
)


def _tail_inside_my_drive(old_folder: str) -> tuple[str, ...] | None:
    r"""O caminho de dentro do "Meu Drive", se o caminho antigo passava por
    um (`H:\Meu Drive\...` ou a pasta espelhada `...\Meu Drive (conta)\...`)."""
    parts = Path(os.path.normpath(str(old_folder))).parts
    names = {name.lower() for name in paths._MY_DRIVE_NAMES}
    for index in range(len(parts) - 2, 0, -1):
        if parts[index].lower() in names or _MIRRORED.match(parts[index]):
            return parts[index + 1:]
    return None


def _candidates(old_folder: str, roots: list[Path]) -> list[Path]:
    """Onde a pasta do caminho antigo pode estar agora.

    Se o caminho antigo passava por um "Meu Drive", só o mesmo caminho de
    dentro dele, nos "Meu Drive" de agora. Senão, as pastas que terminam
    como o caminho antigo e cujo banco guarda exatamente ele: a mesma pasta
    vista de outro lugar, não outro projeto com o mesmo nome."""
    inside = _tail_inside_my_drive(old_folder)
    found: list[Path] = []
    seen: set[str] = set()

    def consider(root: Path, tail) -> None:
        try:
            candidate = paths.resolve_within(root, "/".join(tail))
        except (ValueError, OSError):
            return
        key = paths.folder_key(candidate)
        if key != paths.folder_key(root) and key not in seen and _has_project(candidate):
            seen.add(key)
            found.append(candidate)

    if inside is not None:
        for root in roots:
            consider(root, inside)
        return found
    parts = Path(os.path.normpath(str(old_folder))).parts
    for start in range(1, len(parts)):
        for root in roots:
            consider(root, parts[start:])
    old_key = paths.folder_key(old_folder)
    return [c for c in found if (recorded := _recorded_folder(c)) and paths.folder_key(recorded) == old_key]


def _marked_removed(folder: Path, roots: list[Path]) -> bool:
    for root in roots:
        relative = _relative(folder, root)
        if relative is None:
            continue
        document = _read(root)
        if document is not _UNREADABLE and _fold(relative) in {_fold(r) for r in document["removed"]}:
            return True
    return False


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
        if any(_relative(entry.output_folder, root) is not None for root in roots):
            # O "Meu Drive" está onde estava; a pasta é que saiu de dentro
            # dele. Isso é com o registro de mudança ou com "Localizar".
            continue
        found = _candidates(entry.output_folder, roots)
        if len(found) != 1 or paths.folder_key(found[0]) in known or _marked_removed(found[0], roots):
            continue
        summary = describe_project(found[0])
        if summary is None or (summary.name or "").strip() != (entry.name or "").strip():
            continue
        if not _may_relink(entry):
            _deferred().add(paths.folder_key(found[0]))
            continue
        relocation.adopt_new_path(entry.output_folder, found[0])
        known.add(paths.folder_key(found[0]))
        changed = True
    return changed


# --- o que o resto do programa chama --------------------------------------------


def synchronize(fresh: bool = False) -> bool:
    """Reencontra as pastas que mudaram de caminho e acerta a lista local
    com a de cada "Meu Drive". Devolve se a lista local mudou. Nunca
    levanta: uma lista incompleta por um minuto se recupera; a tela de
    Projetos fora do ar, não.

    `fresh`: a pasta de um projeto sumiu, então os "Meu Drive" são
    procurados de novo em vez de valer o que se sabia há pouco."""
    global _last_forced_detection
    if not enabled():
        return False
    if not _LOCK.acquire(timeout=_LOCK_WAIT_SECONDS):
        return False  # outra aba está nisso (uma exclusão demorada, por exemplo)
    _state.depth = getattr(_state, "depth", 0) + 1
    _state.deferred = set()
    try:
        now = time.monotonic()
        if fresh and now - _last_forced_detection >= _FORCED_DETECTION_SECONDS:
            _last_forced_detection = now
            forget_detected_folders()
        roots = [root for root in my_drive_folders() if Path(root).is_dir()]
        changed = _relink_moved(roots)
        for root in roots:
            changed = _publish_and_adopt(root) or changed
        return changed
    except Exception:  # noqa: BLE001 - a lista do Drive nunca derruba uma tela
        return False
    finally:
        _state.depth -= 1
        _state.deferred = set()
        _LOCK.release()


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
    try:
        with _LOCK:
            _drop_pending({paths.folder_key(output_folder)})
            for root, relative in _roots_holding(output_folder):
                document = _read(root)
                if document is _UNREADABLE:
                    continue
                key = _fold(relative)
                document["projects"] = [p for p in document["projects"] if _fold(p["folder"]) != key]
                if key not in {_fold(r) for r in document["removed"]}:
                    document["removed"].append(relative)
                _write(root, document)
    except Exception:  # noqa: BLE001 - a lista do Drive nunca derruba uma tela
        pass


def mark_registered(output_folder) -> None:
    """O usuário criou, abriu ou localizou o projeto nesta pasta: uma marca
    de exclusão antiga deixa de valer, e ele é publicado na hora, numa
    gravação só. Se a gravação falhar, fica anotado nesta máquina."""
    if not enabled():
        return
    try:
        with _LOCK:
            _state.deferred = set()
            holding = _roots_holding(output_folder)
            if holding:
                _add_pending(output_folder)
            for root, _relative_path in holding:
                _publish_and_adopt(root)
    except Exception:  # noqa: BLE001 - a lista do Drive nunca derruba uma tela
        pass


def mark_relocated(old_folder, new_folder) -> None:
    """A pasta de um projeto passou de `old_folder` para `new_folder`
    (`relocation`). No mesmo "Meu Drive", fica o registro de mudança para os
    outros computadores; a pasta nova é publicada e perde a marca de
    exclusão que um projeto antigo tenha deixado nela. Uma gravação só por
    "Meu Drive"."""
    if not enabled() or getattr(_state, "depth", 0):
        return  # dentro de uma passada, é ela quem publica
    try:
        with _LOCK:
            _state.deferred = set()
            roots = my_drive_folders()
            if any(_relative(new_folder, root) is not None for root in roots):
                _add_pending(new_folder)
            for root in roots:
                old, new = _relative(old_folder, root), _relative(new_folder, root)
                if old is None and new is None:
                    continue

                def amend(document, old=old, new=new) -> bool:
                    if old is None:
                        return False
                    key = _fold(old)
                    before = (len(document["projects"]), list(document["moved"]))
                    document["projects"] = [p for p in document["projects"] if _fold(p["folder"]) != key]
                    if new is not None and _fold(new) != key:
                        document["moved"] = [
                            m for m in document["moved"] if _fold(m["from"]) not in (key, _fold(new))
                        ] + [{"from": old, "to": new}]
                    return before != (len(document["projects"]), document["moved"])

                _publish_and_adopt(Path(root), amend)
    except Exception:  # noqa: BLE001 - a lista do Drive nunca derruba uma tela
        pass
