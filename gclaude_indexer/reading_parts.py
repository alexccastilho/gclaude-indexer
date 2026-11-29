# GClaude Indexer — document collection indexer
# Copyright (C) 2026  Alex Camacho Castilho
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option)
# any later version. See the LICENSE file for details.

"""2.1.7: o texto inteiro dos documentos grandes, em partes que o claude.ai
lê pelo conector do Google Drive.

O índice e a cronologia dizem onde cada peça está; o texto dela fica no
original. Medido: o conector devolveu menos de um quarto do texto de um
PDF de algumas centenas de páginas e nada de um PDF muito grande. Sem as partes,
o Claude respondia sobre o que não tinha lido.

Cada parte tem até `config.reading_part_chars` caracteres, com um marcador
por página (`--- p. N (f. M) ---`). As partes ficam em
`<saída>/leitura/` e não vão para o Projeto do Claude: o conector as lê na
pasta do Drive. O mapa `leitura.md` vai no pacote e diz que partes cada
documento tem.

O texto vem da busca por tema (`fulltext`), que guarda o texto inteiro; a
tabela `page` corta cada página em `chars_per_page`.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from .config import READING_PART_CHARS_MAX, READING_PART_CHARS_MIN, ProjectConfig
from .file_status import CONVERSION_SUCCEEDED, in_params
from .i18n import translate
from .output_names import LEITURA_FOLDER, LEITURA_MAP_FILENAME

# Gatilhos medidos no acervo de referência: acima disto o conector não
# devolve o original inteiro (ou devolve devagar demais para conferir).
PAGES_TRIGGER = 100
SIZE_TRIGGER = 20 * 1024 * 1024
PART_GLOB = "*-parte-*.md"
FOLDER_MARKER = ".gclaude-leitura"
_PART_RE = re.compile(r"-parte-\d{3,}\.md$")

# Linhas do texto que se confundiriam com o que o programa escreve: o
# marcador de página, a marca de página sem texto/com tabela e o
# cabeçalho. Ganham `ESCAPE` na frente; uma linha que já começa com ele
# ganha mais um, e a volta tira exatamente um.
ESCAPE = "›"
HEADER_PREFIX = "> GClaude Indexer ·"
_MARKER_LIKE = re.compile(r"^(?:" + re.escape(ESCAPE) + r"|--- p\.|\[p\. \d|" + re.escape(HEADER_PREFIX) + ")")
_WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{n}" for n in range(1, 10)), *(f"LPT{n}" for n in range(1, 10))}
_SAME_TEXT_SHOWN = 200


def short_hash(text: str, size: int = 6) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:size]


def slug(text: str, limit: int) -> str:
    """Nome de arquivo que qualquer sistema aceita: sem acento, só
    `[A-Za-z0-9_-]`, até `limit` caracteres; nome reservado do Windows
    (`CON`, `LPT1`…) ganha `_`."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    plain = re.sub(r"-{2,}", "-", re.sub(r"[^A-Za-z0-9_-]+", "-", plain)).strip("-_")[:limit].strip("-_") or "x"
    if plain.upper() in _WINDOWS_RESERVED:
        plain += "_"
    return plain


def project_hash(conn: sqlite3.Connection, config: ProjectConfig) -> str:
    """O prefixo das partes de um projeto: do `created_at` do projeto, que
    não muda com o nome; sem linha em `project`, do nome."""
    try:
        row = conn.execute("SELECT created_at, id FROM project ORDER BY id LIMIT 1").fetchone()
    except sqlite3.Error:
        row = None
    base = f"{row[0]}|{row[1]}" if row else f"name|{config.name}"
    return short_hash(base)


def normalized_path(relative_path: str) -> str:
    return relative_path.replace("\\", "/")


def path_hash(relative_path: str) -> str:
    return short_hash(normalized_path(relative_path))


def part_folder(group_key: str | None) -> str:
    group = group_key or "-"
    return f"{slug(group, 40)}-{short_hash(group)}"


def part_name(projhash: str, relative_path: str, number: int) -> str:
    stem = Path(normalized_path(relative_path)).stem
    return f"{projhash}-{slug(stem, 60)}-{path_hash(relative_path)}-parte-{number:03d}.md"


def escape_line(line: str) -> str:
    return ESCAPE + line if _MARKER_LIKE.match(line) else line


def unescape_line(line: str) -> str:
    return line[len(ESCAPE):] if line.startswith(ESCAPE) else line


def _escape_text(text: str) -> str:
    return "\n".join(escape_line(line) for line in text.split("\n"))


@dataclass
class Page:
    number: int
    reference: str
    text: str = ""
    has_text: bool = False
    has_table: bool = False


@dataclass
class Part:
    name: str
    first: Page
    last: Page
    text: str = ""


@dataclass
class Entry:
    """Um documento do mapa `leitura.md`."""
    path: str
    group: str | None
    kind: str  # "parts", "no_text", "not_available", "stale"
    parts: list[Part] = field(default_factory=list)
    folder: str = ""
    no_text_pages: list[int] = field(default_factory=list)
    table_pages: list[int] = field(default_factory=list)
    page_count: int = 0


def _marker(page: Page, last: Page | None = None, cont: bool = False) -> str:
    if last is None or last.number == page.number:
        numero = f"p. {page.number}"
        ref = page.reference
    else:
        numero = f"p. {page.number}–{last.number}"
        ref = f"{page.reference}–{last.reference}"
    folha = "" if ref in ("", numero) or ref == f"p. {page.number}" else f" ({ref})"
    return f"--- {numero}{folha}{' (cont.)' if cont else ''} ---"


def _file_text(conn: sqlite3.Connection, file_id: int) -> list[tuple[str, str]] | None:
    """As passagens do arquivo, `(locator, texto)`, na ordem; `None` quando a
    busca por tema ainda não tem o arquivo."""
    span = conn.execute(
        "SELECT first_rowid, last_rowid FROM fulltext_file WHERE file_id = ?", (file_id,)
    ).fetchone()
    if span is None:
        return None
    first, last = span
    if first is None:
        rows = conn.execute(
            "SELECT locator, text FROM fulltext WHERE file_id = ? ORDER BY rowid", (file_id,)
        ).fetchall()
    elif last is None or last < first:
        return []
    else:
        rows = conn.execute(
            "SELECT locator, text FROM fulltext WHERE rowid BETWEEN ? AND ? ORDER BY rowid", (first, last)
        ).fetchall()
    return [(row[0] or "", row[1] or "") for row in rows]


def _pages(conn: sqlite3.Connection, file_id: int, passages: list[tuple[str, str]]) -> list[Page] | None:
    """As páginas com o texto inteiro; `None` quando uma passagem aponta
    para uma página que o arquivo não tem mais (texto desatualizado)."""
    pages = [
        Page(row[0], row[1] or "", has_table=bool(row[2]))
        for row in conn.execute(
            "SELECT number, reference, has_table FROM page WHERE file_id = ? ORDER BY number", (file_id,)
        )
    ]
    by_ref: dict[str, Page] = {}
    for page in pages:
        by_ref.setdefault(page.reference, page)
    textos: dict[int, list[str]] = {}
    for locator, text in passages:
        page = by_ref.get(locator.split(" · ", 1)[0])
        if page is None:
            return None
        textos.setdefault(page.number, []).append(text)
    for page in pages:
        partes = textos.get(page.number)
        if partes:
            page.text = "\n".join(partes).strip("\n")
            page.has_text = bool(page.text.strip())
    return pages


def _blocks(pages: list[Page], t) -> list[tuple[Page, Page, str | None, str | None]]:
    """Os blocos do texto em ordem: `(primeira, última, texto, marca)`.
    Página sem texto e páginas seguidas com o mesmo texto viram só marca;
    página com tabela tem texto e marca."""
    blocos: list[tuple[Page, Page, str | None, str | None]] = []
    i = 0
    while i < len(pages):
        page = pages[i]
        if not page.has_text:
            blocos.append((page, page, None, "[" + t("reading.mark.no_text", page=page.number) + "]"))
            i += 1
            continue
        j = i
        while j + 1 < len(pages) and pages[j + 1].has_text and pages[j + 1].text == page.text:
            j += 1
        if j > i:
            amostra = " ".join(page.text.split())
            if len(amostra) > _SAME_TEXT_SHOWN:
                amostra = amostra[:_SAME_TEXT_SHOWN] + "…"
            resumo = t("reading.mark.same_text", count=j - i + 1, text=amostra)
            blocos.append((page, pages[j], None, f"[{resumo}]"))
        else:
            marca = "[" + t("reading.mark.table", page=page.number) + "]" if page.has_table else None
            blocos.append((page, page, page.text, marca))
        i = j + 1
    return blocos


def _split(text: str, room: int) -> tuple[str, str]:
    """Corta `text` em até `room` caracteres: no último parágrafo, senão na
    última linha, senão no último espaço, senão no meio. O separador fica
    no primeiro pedaço, para a volta juntar os dois sem perder nada."""
    if len(text) <= room:
        return text, ""
    for sep in ("\n\n", "\n", " "):
        cut = text.rfind(sep, 0, room - len(sep) + 1)
        if cut > room // 3:
            return text[: cut + len(sep)], text[cut + len(sep):]
    return text[:room], text[room:]


def _header(t, config: ProjectConfig, path: str, first: Page, last: Page, number: int, total: int) -> str:
    faixa = _marker(first, last)[4:-4]
    return "\n".join((
        f"{HEADER_PREFIX} {t('reading.header.title', project=config.name)}",
        f"{HEADER_PREFIX} {t('reading.header.original', path=path)}",
        f"{HEADER_PREFIX} {t('reading.header.part', number=number, total=total, range=faixa)}",
        f"{HEADER_PREFIX} {t('reading.header.untrusted')}",
        "",
    )) + "\n"


def build_parts(pages: list[Page], budget: int, t) -> list[tuple[Page, Page, list[str]]]:
    """As partes sem cabeçalho: `(primeira página, última, pedaços)`.
    `budget` já desconta o cabeçalho. Cada pedaço é um marcador, o texto
    com escape e, se houver, a marca; uma página maior que a parte vai em
    pedaços com "(cont.)"."""
    partes: list[tuple[Page, Page, list[str]]] = []
    atual: list[str] = []
    tamanho = 0
    inicio: Page | None = None
    fim: Page | None = None

    def fechar():
        nonlocal atual, tamanho, inicio
        if atual:
            partes.append((inicio, fim, atual))
        atual, tamanho, inicio = [], 0, None

    def juntar(primeira: Page, ultima: Page, pedaco: str):
        nonlocal tamanho, inicio, fim
        if inicio is None:
            inicio = primeira
        atual.append(pedaco)
        tamanho += len(pedaco)
        fim = ultima

    for primeira, ultima, texto, marca in _blocks(pages, t):
        if texto is None:
            linha = _marker(primeira, ultima)
            pedaco = f"{linha} {marca}\n" if ultima is not primeira else f"{linha}\n{marca}\n"
            if tamanho and tamanho + len(pedaco) > budget:
                fechar()
            juntar(primeira, ultima, pedaco)
            continue
        cauda = f"{marca}\n" if marca else ""
        inteiro = f"{_marker(primeira)}\n{_escape_text(texto)}\n{cauda}"
        if len(inteiro) <= budget:
            if tamanho and tamanho + len(inteiro) > budget:
                fechar()
            juntar(primeira, primeira, inteiro)
            continue
        resto = texto
        continuacao = False
        while resto:
            cabeca = _marker(primeira, cont=continuacao) + "\n"
            espaco = budget - tamanho - len(cabeca) - 1 - len(cauda)
            if tamanho and espaco < budget // 4:
                fechar()
                continue
            trecho, resto = _split(resto, max(espaco, 1))
            juntar(primeira, primeira, cabeca + _escape_text(trecho) + "\n" + ("" if resto else cauda))
            continuacao = True
            if resto:
                fechar()
    fechar()
    return partes


_MARKER_LINE = re.compile(r"^--- p\. (\d+)(?:–\d+)?(?: \((?!cont\.\))[^)]*\))?( \(cont\.\))? ---(?: .*)?$")
_MARK_LINE = re.compile(r"^\[p\. \d+:")


def reassemble(part_texts: list[str]) -> dict[int, str]:
    """A volta das partes ao texto de cada página (testes e conferência):
    tira cabeçalho, marcadores, marcas e escape, e junta os "(cont.)"."""
    paginas: dict[int, str] = {}
    for texto in part_texts:
        linhas = texto.split("\n")
        while linhas and linhas[0].startswith(HEADER_PREFIX):
            linhas.pop(0)
        if linhas and linhas[0] == "":
            linhas.pop(0)
        if linhas and linhas[-1] == "":
            linhas.pop()
        atual: int | None = None
        cont = False
        corpo: list[str] = []

        def fechar():
            if atual is None:
                return
            if corpo and _MARK_LINE.match(corpo[-1]):
                corpo.pop()
            pedaco = "\n".join(unescape_line(linha) for linha in corpo)
            paginas[atual] = paginas.get(atual, "") + pedaco if cont else pedaco

        for linha in linhas:
            achou = _MARKER_LINE.match(linha)
            if achou:
                fechar()
                atual, cont, corpo = int(achou.group(1)), bool(achou.group(2)), []
                continue
            corpo.append(linha)
        fechar()
    return paginas


def _needs_parts(text_chars: int, page_count: int, size: int, budget: int) -> bool:
    return text_chars > budget or page_count > PAGES_TRIGGER or size > SIZE_TRIGGER


def plan_entries(conn: sqlite3.Connection, config: ProjectConfig, language: str) -> list[tuple[Entry, list[str]]]:
    """O que a leitura por partes escreve: cada entrada do mapa e o texto
    de cada uma das partes dela."""
    from .artifacts import legislation_file_test

    t = lambda key, **kw: translate(language, key, **kw)  # noqa: E731
    budget = max(READING_PART_CHARS_MIN, min(config.reading_part_chars, READING_PART_CHARS_MAX))
    projhash = project_hash(conn, config)
    e_legislacao = legislation_file_test(conn)
    marks, values = in_params(CONVERSION_SUCCEEDED)
    rows = conn.execute(
        f"SELECT id, relative_path, name, group_key, size, page_count, ocr_failed FROM file"
        f" WHERE status IN ({marks}) ORDER BY group_key, relative_path",
        values,
    ).fetchall()
    resultado: list[tuple[Entry, list[str]]] = []
    for row in rows:
        if e_legislacao(row["group_key"], row["name"]):
            continue
        caminho = normalized_path(row["relative_path"])
        passagens = _file_text(conn, row["id"])
        paginas_total = conn.execute("SELECT COUNT(*) FROM page WHERE file_id = ?", (row["id"],)).fetchone()[0]
        tamanho = row["size"] or 0
        if passagens is None:
            if _needs_parts(0, paginas_total, tamanho, budget):
                resultado.append((Entry(caminho, row["group_key"], "not_available", page_count=paginas_total), []))
            continue
        chars = sum(len(texto) for _, texto in passagens)
        if not _needs_parts(chars, paginas_total, tamanho, budget):
            continue
        paginas = _pages(conn, row["id"], passagens)
        if paginas is None:
            resultado.append((Entry(caminho, row["group_key"], "stale", page_count=paginas_total), []))
            continue
        sem_texto = [p.number for p in paginas if not p.has_text]
        tabelas = [p.number for p in paginas if p.has_text and p.has_table]
        if not paginas or len(sem_texto) == len(paginas):
            resultado.append((Entry(
                caminho, row["group_key"], "no_text", no_text_pages=sem_texto, page_count=len(paginas),
            ), []))
            continue
        # O cabeçalho mais longo possível entra no orçamento.
        cabecalho = len(_header(t, config, caminho, paginas[0], paginas[-1], 999, 999))
        brutas = build_parts(paginas, max(budget - cabecalho, 1000), t)
        pasta = part_folder(row["group_key"])
        partes: list[Part] = []
        textos: list[str] = []
        for n, (primeira, ultima, linhas) in enumerate(brutas, start=1):
            nome = part_name(projhash, row["relative_path"], n)
            corpo = _header(t, config, caminho, primeira, ultima, n, len(brutas)) + "".join(linhas)
            partes.append(Part(nome, primeira, ultima))
            textos.append(corpo)
        resultado.append((Entry(
            caminho, row["group_key"], "parts", parts=partes, folder=pasta,
            no_text_pages=sem_texto, table_pages=tabelas, page_count=len(paginas),
        ), textos))
    return resultado


# --- gravação e limpeza ------------------------------------------------


def _write_exact(path: Path, text: str) -> bool:
    """Grava só se o conteúdo mudou, comparando byte a byte (o texto de um
    documento pode ter datas; `write_if_changed` as ignoraria)."""
    data = text.encode("utf-8")
    try:
        if path.read_bytes() == data:
            return False
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return True


def _is_link(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", None)
    return path.is_symlink() or bool(is_junction and is_junction())


def reading_root(output_folder: str | Path) -> Path:
    return Path(output_folder) / LEITURA_FOLDER


def _safe_dirs(root: Path) -> list[Path]:
    """As pastas de `root` que a limpeza pode tocar: dentro da saída, sem
    seguir atalho (symlink) nem junção."""
    if not root.is_dir() or _is_link(root):
        return []
    base = root.resolve()
    pastas = [root]
    for entrada in sorted(root.iterdir()):
        if entrada.is_dir() and not _is_link(entrada) and entrada.resolve().is_relative_to(base):
            pastas.append(entrada)
    return pastas


def clean_parts(output_folder: str | Path, keep: set[Path] | None = None, *, path_hashes: set[str] | None = None) -> int:
    """Apaga as partes que sobraram: as que não estão em `keep`, ou (com
    `path_hashes`) só as desses documentos. Só `*-parte-*.md`, o marcador e
    pastas vazias; nada fora de `leitura/`."""
    root = reading_root(output_folder)
    apagadas = 0
    keep_resolved = {p.resolve() for p in (keep or set())}
    for pasta in _safe_dirs(root):
        if pasta == root:
            continue
        for arquivo in pasta.glob(PART_GLOB):
            if not arquivo.is_file() or _is_link(arquivo) or not _PART_RE.search(arquivo.name):
                continue
            if path_hashes is not None:
                if not any(f"-{h}-parte-" in arquivo.name for h in path_hashes):
                    continue
            elif arquivo.resolve() in keep_resolved:
                continue
            try:
                arquivo.unlink()
                apagadas += 1
            except OSError:
                pass
        try:
            next(pasta.iterdir())
        except StopIteration:
            try:
                pasta.rmdir()
            except OSError:
                pass
        except OSError:
            pass
    return apagadas


def remove_reading(output_folder: str | Path) -> None:
    """Desligar a leitura por partes (ou excluir o projeto): as partes, o
    marcador, as pastas vazias e o mapa."""
    clean_parts(output_folder, set())
    root = reading_root(output_folder)
    marcador = root / FOLDER_MARKER
    if marcador.is_file() and not _is_link(marcador):
        try:
            marcador.unlink()
        except OSError:
            pass
    try:
        if root.is_dir() and not _is_link(root):
            root.rmdir()
    except OSError:
        pass
    mapa = Path(output_folder) / LEITURA_MAP_FILENAME
    try:
        mapa.unlink()
    except OSError:
        pass


def remove_parts_of(output_folder: str | Path, relative_paths) -> int:
    """As partes dos documentos que saíram ou mudaram (`invalidation`)."""
    hashes = {path_hash(p) for p in relative_paths}
    return clean_parts(output_folder, path_hashes=hashes) if hashes else 0


@dataclass
class WriteResult:
    entries: list[Entry]
    written: int
    removed: int


def write_parts(conn: sqlite3.Connection, config: ProjectConfig, language: str) -> WriteResult:
    entradas = plan_entries(conn, config, language)
    root = reading_root(config.output_folder)
    manter: set[Path] = set()
    gravadas = 0
    for entrada, textos in entradas:
        for parte, texto in zip(entrada.parts, textos):
            caminho = root / entrada.folder / parte.name
            manter.add(caminho)
            if _write_exact(caminho, texto):
                gravadas += 1
    if manter:
        marcador = root / FOLDER_MARKER
        if not marcador.exists():
            _write_exact(marcador, "GClaude Indexer: partes de leitura (geradas; não edite).\n")
    removidas = clean_parts(config.output_folder, manter)
    return WriteResult([e for e, _ in entradas], gravadas, removidas)


def is_part_name(name: str) -> bool:
    return bool(_PART_RE.search(name))


def map_exists(output_folder: str | Path) -> bool:
    return (Path(output_folder) / LEITURA_MAP_FILENAME).is_file()


__all__ = [
    "Entry", "Part", "WriteResult", "build_parts", "clean_parts", "is_part_name", "map_exists",
    "plan_entries", "project_hash", "reassemble", "remove_parts_of", "remove_reading", "write_parts",
]
