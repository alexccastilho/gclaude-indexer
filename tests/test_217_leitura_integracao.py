"""2.1.7: a leitura por partes na tela Instruções, na exclusão do projeto, na
mudança de pasta e na atualização."""

from __future__ import annotations

from pathlib import Path

from gclaude_indexer import reading_parts as rp
from gclaude_indexer.config import ProjectConfig, config_to_json, load_config
from gclaude_indexer.i18n import translate
from gclaude_indexer.output_names import LEITURA_FOLDER, LEITURA_MAP_FILENAME
from gclaude_indexer.project import load_project

from tests.test_phase42 import _web

HEADERS = {"Origin": "http://testserver"}


def _partes_falsas(saida, nomes=("aaaaaa-doc-bbbbbb-parte-001.md",)):
    pasta = saida / LEITURA_FOLDER / "G1-cccccc"
    pasta.mkdir(parents=True, exist_ok=True)
    for nome in nomes:
        (pasta / nome).write_text("parte", encoding="utf-8")
    (saida / LEITURA_FOLDER / rp.FOLDER_MARKER).write_text("x", encoding="utf-8")
    (saida / LEITURA_MAP_FILENAME).write_text("# mapa", encoding="utf-8")
    return pasta


def test_padrao_ligado_e_projeto_antigo_carrega_ligado(tmp_path):
    import json

    config = ProjectConfig(name="a", source_folder=str(tmp_path), output_folder=str(tmp_path))
    assert config.reading_parts is True and config.reading_part_chars == 100_000
    # Um config_json da 2.1.6 não tem os campos: entram os padrões.
    dados = json.loads(config_to_json(config))
    dados.pop("reading_parts")
    dados.pop("reading_part_chars")
    carregado = load_config(dados)
    assert carregado.reading_parts is True and carregado.reading_part_chars == 100_000


def test_tamanho_da_parte_fora_dos_limites_e_recusado(tmp_path):
    from gclaude_indexer.config import _validate

    for valor, erros in ((9_999, 1), (10_000, 0), (1_000_000, 0), (1_000_001, 1)):
        config = ProjectConfig(
            name="a", source_folder=str(tmp_path), output_folder=str(tmp_path), reading_part_chars=valor,
        )
        chaves = [e.key for e in _validate(config, check_source=False)]
        assert chaves.count("config_error.reading_part_chars_range") == erros, valor


def test_tela_desliga_apaga_e_liga_de_novo(tmp_path, monkeypatch):
    cliente, pid, pasta = _web(tmp_path, monkeypatch)
    pasta = Path(pasta)
    tela = cliente.get(f"/projects/{pid}/instructions")
    assert 'name="reading_parts" checked' in tela.text
    partes = _partes_falsas(pasta)

    resposta = cliente.post(f"/projects/{pid}/instructions/reading", data={}, headers=HEADERS)

    assert resposta.status_code == 200
    assert translate("pt", "instructions.reading.saved_off") in resposta.text
    assert not partes.exists() and not (pasta / LEITURA_MAP_FILENAME).exists()
    config, conn = load_project(pasta)
    conn.close()
    assert config.reading_parts is False

    resposta = cliente.post(f"/projects/{pid}/instructions/reading", data={"reading_parts": "on"}, headers=HEADERS)
    assert translate("pt", "instructions.reading.saved_on") in resposta.text
    config, conn = load_project(pasta)
    conn.close()
    assert config.reading_parts is True


def test_tela_exige_origem(tmp_path, monkeypatch):
    cliente, pid, pasta = _web(tmp_path, monkeypatch)
    resposta = cliente.post(
        f"/projects/{pid}/instructions/reading", data={}, headers={"Origin": "http://outro-site.example"},
    )
    assert resposta.status_code == 403
    config, conn = load_project(pasta)
    conn.close()
    assert config.reading_parts is True


def test_excluir_projeto_com_arquivos_apaga_as_partes_e_mais_nada(tmp_path):
    from gclaude_indexer.catalog import CatalogEntry
    from gclaude_indexer.deletion import delete_project
    from gclaude_indexer.paths import PROJECT_DB_NAME

    saida = tmp_path / "saida"
    saida.mkdir()
    (saida / PROJECT_DB_NAME).write_bytes(b"")
    pasta = _partes_falsas(saida)
    meu = pasta / "anotacao.txt"
    meu.write_text("do usuário", encoding="utf-8")
    entrada = CatalogEntry(id=999, name="x", output_folder=str(saida), created_at="2026-01-01")

    delete_project(entrada, delete_files=True)

    assert meu.exists()
    assert list(pasta.glob("*-parte-*.md")) == []
    assert not (saida / LEITURA_MAP_FILENAME).exists()


def test_mudanca_de_pasta_leva_leitura_so_com_partes(tmp_path):
    from gclaude_indexer.relocation import _folder_is_ours

    saida = tmp_path / "saida"
    saida.mkdir()
    pasta = _partes_falsas(saida)
    assert _folder_is_ours(saida, saida / LEITURA_FOLDER)

    (pasta / "anotacao.txt").write_text("do usuário", encoding="utf-8")
    assert not _folder_is_ours(saida, saida / LEITURA_FOLDER)


def test_atualizacao_apaga_as_partes_do_documento_removido(tmp_path):
    """Remoção pela tela Atualizar: as partes do documento saem na hora."""
    from gclaude_indexer.invalidation import apply_update_plan
    from gclaude_indexer.update_plan import build_update_plan
    from tests.test_217_ciclo_das_copias import _do_zero, _pdf_de_paginas

    origem = tmp_path / "origem"
    saida = tmp_path / "saida"
    (origem / "G1").mkdir(parents=True)
    _pdf_de_paginas(origem / "G1" / "a.pdf", "A", 3)
    _pdf_de_paginas(origem / "G1" / "b.pdf", "B", 3)
    conn, config = _do_zero(origem, saida)
    pasta = saida / LEITURA_FOLDER / "G1-cccccc"
    pasta.mkdir(parents=True, exist_ok=True)
    alvo = pasta / f"p-a-{rp.path_hash('G1/a.pdf')}-parte-001.md"
    outro = pasta / f"p-b-{rp.path_hash('G1/b.pdf')}-parte-001.md"
    alvo.write_text("x", encoding="utf-8")
    outro.write_text("x", encoding="utf-8")

    (origem / "G1" / "a.pdf").unlink()
    try:
        apply_update_plan(conn, config, build_update_plan(conn, config), language="pt")
    finally:
        conn.close()

    assert not alvo.exists() and outro.exists()
