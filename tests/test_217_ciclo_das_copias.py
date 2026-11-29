"""2.1.7: o ciclo das cópias exatas (`duplicate`) contra o oráculo.

Cada teste leva o acervo por um caminho real do programa — a execução
comum (`pipeline._scan_step` e as etapas seguintes) ou a tela Atualizar
(`apply_update_plan`) seguida da execução — e compara o resultado com o
mesmo acervo indexado do zero. As folhas vêm de `page.reference`, e o
estado de cada arquivo de `file.status`/`file.group_key`.

As cópias ficam em subpastas diferentes do original (`group_mode =
subfolder`): é o caso em que uma cópia liberada tarde demais sai do índice
do grupo dela.
"""

from __future__ import annotations

import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from gclaude_indexer import db
from gclaude_indexer.invalidation import apply_update_plan
from gclaude_indexer.pipeline import _scan_step
from gclaude_indexer.update_plan import build_update_plan

from tests.test_phase17 import _config_do_oraculo, _etapas_depois_do_scan, _pdf_de_paginas


def _config(origem: Path, saida: Path):
    return replace(_config_do_oraculo(origem, saida), group_mode="subfolder")


def _do_zero(origem: Path, saida: Path):
    from gclaude_indexer.scanning import scan

    saida.mkdir(parents=True, exist_ok=True)
    config = _config(origem, saida)
    conn = db.connect(saida / "project.db")
    db.init_schema(conn)
    scan(conn, config)
    _etapas_depois_do_scan(conn, config)
    return conn, config


def _execucao(conn, config) -> None:
    """O botão Executar: a varredura com a atualização automática, depois o resto."""
    _scan_step(conn, config, language="pt", resolve_settings=False)
    _etapas_depois_do_scan(conn, config)


def _atualizar_e_executar(conn, config) -> None:
    """A tela Atualizar (com removidos) e o redirecionamento para a execução."""
    apply_update_plan(conn, config, build_update_plan(conn, config), language="pt")
    _execucao(conn, config)


def _status(conn, caminho: str) -> str | None:
    for r in conn.execute("SELECT relative_path, status FROM file"):
        if r["relative_path"].replace("\\", "/") == caminho:
            return r["status"]
    return None


def _estado(conn) -> dict:
    arquivos = {
        r["relative_path"].replace("\\", "/"): (r["status"], r["group_key"])
        for r in conn.execute("SELECT relative_path, status, group_key FROM file")
    }
    folhas: dict[str, list[str]] = {}
    for r in conn.execute(
        "SELECT file.relative_path AS caminho, page.reference AS ref FROM file"
        " JOIN page ON page.file_id = file.id ORDER BY file.relative_path, page.number"
    ):
        folhas.setdefault(r["caminho"].replace("\\", "/"), []).append(r["ref"])
    itens = sorted(
        (r["group_key"], r["start_ref"], r["end_ref"])
        for r in conn.execute("SELECT group_key, start_ref, end_ref FROM item")
    )
    return {"arquivos": arquivos, "folhas": folhas, "itens": itens}


def _comparar_com_o_zero(conn, origem: Path, tmp_path: Path) -> None:
    obtido = _estado(conn)
    zero_conn, _ = _do_zero(origem, tmp_path / "saida-zero")
    try:
        esperado = _estado(zero_conn)
    finally:
        zero_conn.close()
    assert obtido["arquivos"] == esperado["arquivos"]
    assert obtido["folhas"] == esperado["folhas"]
    assert obtido["itens"] == esperado["itens"]


@pytest.mark.parametrize("nome_da_copia", ["0-copia.pdf", "z-copia.pdf"])
def test_original_modificado_a_copia_entra_na_mesma_execucao(tmp_path, nome_da_copia):
    """Crítica 3 do debate: a cópia de um original que mudou de conteúdo
    era liberada na varredura e só entrava no índice na execução seguinte."""
    origem = tmp_path / "origem"
    (origem / "G1").mkdir(parents=True)
    (origem / "G2").mkdir()
    _pdf_de_paginas(origem / "G1" / "b.pdf", "B", 6)
    _pdf_de_paginas(origem / "G2" / "a.pdf", "A", 5)
    shutil.copyfile(origem / "G1" / "b.pdf", origem / "G2" / nome_da_copia)
    conn, config = _do_zero(origem, tmp_path / "saida")
    assert _status(conn, f"G2/{nome_da_copia}") == "duplicate"

    _pdf_de_paginas(origem / "G1" / "b.pdf", "B-segunda-versao", 7)
    _execucao(conn, config)

    try:
        _comparar_com_o_zero(conn, origem, tmp_path)
    finally:
        conn.close()


def test_remover_uma_de_duas_copias_nao_mexe_na_outra(tmp_path):
    """Crítica 4.1 do debate: remover uma cópia liberava todas as cópias do
    mesmo conteúdo, como se o original tivesse saído."""
    origem = tmp_path / "origem"
    (origem / "G1").mkdir(parents=True)
    (origem / "G2").mkdir()
    (origem / "G3").mkdir()
    _pdf_de_paginas(origem / "G1" / "a.pdf", "A", 5)
    shutil.copyfile(origem / "G1" / "a.pdf", origem / "G2" / "c1.pdf")
    shutil.copyfile(origem / "G1" / "a.pdf", origem / "G3" / "c2.pdf")
    conn, config = _do_zero(origem, tmp_path / "saida")

    (origem / "G2" / "c1.pdf").unlink()
    apply_update_plan(conn, config, build_update_plan(conn, config), language="pt")

    try:
        assert _status(conn, "G3/c2.pdf") == "duplicate"
        _execucao(conn, config)
        _comparar_com_o_zero(conn, origem, tmp_path)
    finally:
        conn.close()


def test_mover_o_original_para_outro_grupo_havendo_copia(tmp_path):
    """Crítica 4.2 do debate: o plano semeava os hashes conhecidos com a
    linha da cópia. Movido o original, o caminho novo parecia cópia da cópia."""
    origem = tmp_path / "origem"
    for g in ("G1", "G2", "G3"):
        (origem / g).mkdir(parents=True)
    _pdf_de_paginas(origem / "G1" / "a.pdf", "A", 5)
    _pdf_de_paginas(origem / "G1" / "x.pdf", "X", 3)
    _pdf_de_paginas(origem / "G3" / "y.pdf", "Y", 3)
    shutil.copyfile(origem / "G1" / "a.pdf", origem / "G2" / "b.pdf")
    conn, config = _do_zero(origem, tmp_path / "saida")

    shutil.move(origem / "G1" / "a.pdf", origem / "G3" / "a.pdf")
    _atualizar_e_executar(conn, config)

    try:
        _comparar_com_o_zero(conn, origem, tmp_path)
    finally:
        conn.close()


def test_remover_o_original_pela_tela_atualizar(tmp_path):
    """O caso que já funcionava (fato P1 do debate), como contraprova."""
    origem = tmp_path / "origem"
    (origem / "G1").mkdir(parents=True)
    (origem / "G2").mkdir()
    _pdf_de_paginas(origem / "G1" / "a.pdf", "A", 5)
    _pdf_de_paginas(origem / "G1" / "b.pdf", "B", 4)
    shutil.copyfile(origem / "G1" / "a.pdf", origem / "G2" / "c.pdf")
    conn, config = _do_zero(origem, tmp_path / "saida")

    (origem / "G1" / "a.pdf").unlink()
    _atualizar_e_executar(conn, config)

    try:
        _comparar_com_o_zero(conn, origem, tmp_path)
    finally:
        conn.close()


@pytest.mark.parametrize("nome_da_copia", ["0-copia.pdf", "zz-copia.pdf"])
def test_remover_o_original_com_peca_ja_classificada_no_grupo_da_copia(tmp_path, nome_da_copia):
    """Revisão cruzada da 2.1.7 (item 52): o grupo da cópia já tem um
    arquivo classificado, e a cópia entra antes ou depois dele."""
    origem = tmp_path / "origem"
    (origem / "G1").mkdir(parents=True)
    (origem / "G2").mkdir()
    _pdf_de_paginas(origem / "G1" / "a.pdf", "A", 5)
    _pdf_de_paginas(origem / "G1" / "b.pdf", "B", 4)
    _pdf_de_paginas(origem / "G2" / "m.pdf", "M", 5)
    shutil.copyfile(origem / "G1" / "a.pdf", origem / "G2" / nome_da_copia)
    conn, config = _do_zero(origem, tmp_path / "saida")
    assert _status(conn, f"G2/{nome_da_copia}") == "duplicate"

    (origem / "G1" / "a.pdf").unlink()
    _atualizar_e_executar(conn, config)

    try:
        _comparar_com_o_zero(conn, origem, tmp_path)
    finally:
        conn.close()
