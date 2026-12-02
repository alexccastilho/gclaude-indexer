# GClaude Indexer - document collection indexer
# Copyright (C) 2026  Alex Camacho Castilho
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option)
# any later version. See the LICENSE file for details.

"""2.1.10: o que saiu da pasta de origem sai do índice sozinho.

Até a 2.1.9 um documento apagado só saía pela tela "Atualizar acervo".
"Importar e gerar relatórios" e a execução seguiam com ele, e os
relatórios listavam arquivo que não existia mais. Agora a execução e a
geração tiram o que saiu, sem classificar de novo o que não foi tocado, e
uma pasta que não pôde ser lida nunca vira "removido".
"""

from __future__ import annotations

import os
from dataclasses import replace

import pytest

from gclaude_indexer import source_folder, update_plan
from gclaude_indexer.config import load_config
from gclaude_indexer.db import connect, init_schema
from gclaude_indexer.invalidation import apply_removed_files
from gclaude_indexer.pipeline import STEP_FUNCTIONS
from gclaude_indexer.update_plan import SourceFolderUnavailable, build_update_plan
from gclaude_indexer.web import routes_run


def _projeto(tmp_path):
    origem = tmp_path / "origem"
    for pasta in ("atas", "normas"):
        (origem / pasta).mkdir(parents=True)
    saida = tmp_path / "saida"
    config = load_config({
        "name": "Removidos",
        "source_folder": str(origem),
        "output_folder": str(saida),
        "extensions": ["text"],
        "collection_type": "biblioteca",
        "classification_engine": "rules",
    })
    config = replace(config, pages_per_window=2, overlap=0)
    conn = connect(saida / "project.db")
    init_schema(conn)
    for pasta in ("atas", "normas"):
        for numero in range(1, 5):
            (origem / pasta / f"{numero:02d}.txt").write_text(
                f"Documento {numero} de {pasta}.", encoding="utf-8",
            )
    _executar(conn, config)
    conn.execute("UPDATE window SET status = 'done'")
    conn.commit()
    return origem, config, conn


def _executar(conn, config):
    for nome in ("scan", "conversion", "extraction", "windows"):
        STEP_FUNCTIONS[nome](conn, config, should_stop=None, language=None)


def _janelas(conn):
    return {
        (row[0], row[1]) for row in conn.execute("SELECT key, status FROM window")
    }


def _arquivos(conn):
    return {row[0] for row in conn.execute("SELECT relative_path FROM file")}


def _eventos(conn, chave):
    return conn.execute("SELECT COUNT(*) FROM event WHERE message_key = ?", (chave,)).fetchone()[0]


def test_execucao_tira_o_removido_e_nao_toca_no_outro_grupo(tmp_path):
    origem, config, conn = _projeto(tmp_path)
    antes = _janelas(conn)
    do_outro_grupo = {janela for janela in antes if "normas" in janela[0].lower()}
    assert do_outro_grupo and all(status == "done" for _chave, status in do_outro_grupo)

    for arquivo in (origem / "atas").iterdir():
        arquivo.unlink()
    STEP_FUNCTIONS["scan"](conn, config, should_stop=None, language=None)

    assert _arquivos(conn) == {f"normas/{n:02d}.txt" for n in range(1, 5)}
    assert conn.execute("SELECT COUNT(*) FROM removed_file").fetchone()[0] == 4
    # O que já estava classificado e não foi tocado continua classificado.
    assert {janela for janela in _janelas(conn) if "normas" in janela[0].lower()} == do_outro_grupo
    assert not [janela for janela in _janelas(conn) if "atas" in janela[0].lower()]


def test_pasta_que_nao_listou_nao_vira_removido(tmp_path, monkeypatch):
    origem, config, conn = _projeto(tmp_path)
    listar = source_folder._list_folder

    def falha_em_atas(pasta):
        if pasta.name == "atas":
            raise OSError("pasta sem resposta")
        return listar(pasta)

    monkeypatch.setattr(source_folder, "_list_folder", falha_em_atas)
    plano = build_update_plan(conn, config, record_warnings=False)

    assert plano.removed == ()
    assert sorted(plano.unverified) == [f"atas/{n:02d}.txt" for n in range(1, 5)]

    janelas = _janelas(conn)
    STEP_FUNCTIONS["scan"](conn, config, should_stop=None, language=None)
    assert len(_arquivos(conn)) == 8
    assert _janelas(conn) == janelas
    assert conn.execute("SELECT COUNT(*) FROM removed_file").fetchone()[0] == 0


def test_arquivo_cujo_tamanho_nao_pode_ser_lido_nao_vira_removido(tmp_path):
    origem, config, conn = _projeto(tmp_path)
    listagem = source_folder.walk_source_stats(origem.resolve(), (tmp_path / "saida").resolve())
    sem_um = source_folder.SourceListing(
        [item for item in listagem if item.path.name != "01.txt" or item.path.parent.name != "atas"],
        unread_files=["atas/01.txt"],
    )

    plano = build_update_plan(conn, config, record_warnings=False, listed=sem_um)

    assert plano.removed == ()
    assert plano.unverified == ("atas/01.txt",)


def test_pasta_de_origem_ausente_nao_remove_nada(tmp_path):
    origem, config, conn = _projeto(tmp_path)
    os.rename(origem, tmp_path / "desconectada")

    with pytest.raises(SourceFolderUnavailable):
        apply_removed_files(conn, config)
    routes_run._drop_removed_documents(conn, config, "pt", None)

    assert len(_arquivos(conn)) == 8
    assert _eventos(conn, "log.update.source_unavailable") == 1


def test_pasta_de_origem_vazia_nao_remove_nada(tmp_path):
    origem, config, conn = _projeto(tmp_path)
    for pasta in ("atas", "normas"):
        for arquivo in (origem / pasta).iterdir():
            arquivo.unlink()

    with pytest.raises(SourceFolderUnavailable):
        apply_removed_files(conn, config)
    assert len(_arquivos(conn)) == 8


def test_geracao_tira_so_o_removido_e_avisa_do_que_falta_ler(tmp_path):
    origem, config, conn = _projeto(tmp_path)
    (origem / "atas" / "04.txt").unlink()
    alterado = origem / "normas" / "01.txt"
    alterado.write_text("Documento 1 de normas, com outra redação.", encoding="utf-8")
    instante = alterado.stat().st_mtime + 10
    os.utime(alterado, (instante, instante))
    (origem / "normas" / "05.txt").write_text("Documento novo.", encoding="utf-8")
    paginas_do_alterado = conn.execute(
        "SELECT page.text FROM page JOIN file ON file.id = page.file_id WHERE file.relative_path = 'normas/01.txt'"
    ).fetchall()
    janelas_normas = {janela for janela in _janelas(conn) if "normas" in janela[0].lower()}

    routes_run._drop_removed_documents(conn, config, "pt", None)

    assert "atas/04.txt" not in _arquivos(conn)
    assert len(_arquivos(conn)) == 7  # o novo ainda não entrou: quem lê é a execução
    # O alterado continua nos relatórios com o texto que já tinha, até ser relido.
    assert conn.execute(
        "SELECT page.text FROM page JOIN file ON file.id = page.file_id WHERE file.relative_path = 'normas/01.txt'"
    ).fetchall() == paginas_do_alterado
    assert {janela for janela in _janelas(conn) if "normas" in janela[0].lower()} == janelas_normas
    assert _eventos(conn, "log.update.waiting_run") == 1


def test_nada_removido_nao_grava_nada(tmp_path):
    _origem, config, conn = _projeto(tmp_path)
    eventos = conn.execute("SELECT COUNT(*) FROM event").fetchone()[0]

    assert apply_removed_files(conn, config) == (None, 0)
    routes_run._drop_removed_documents(conn, config, "pt", None)

    assert conn.execute("SELECT COUNT(*) FROM event").fetchone()[0] == eventos


class _EntradaQueFalha:
    """Uma entrada de pasta que não diz se é arquivo ou pasta (Drive sem
    resposta naquele item)."""

    def __init__(self, entrada):
        self.name = entrada.name
        self.path = entrada.path

    def is_dir(self, follow_symlinks=True):
        raise OSError("sem resposta")

    def is_file(self):
        raise OSError("sem resposta")

    def stat(self):
        raise OSError("sem resposta")


def test_subpasta_que_nao_respondeu_se_e_pasta_nao_vira_removido(tmp_path, monkeypatch):
    origem, config, conn = _projeto(tmp_path)
    listar = source_folder._list_folder

    def atas_sem_resposta(pasta):
        return [
            _EntradaQueFalha(entrada) if entrada.name == "atas" else entrada
            for entrada in listar(pasta)
        ]

    monkeypatch.setattr(source_folder, "_list_folder", atas_sem_resposta)
    janelas = _janelas(conn)
    STEP_FUNCTIONS["scan"](conn, config, should_stop=None, language=None)

    assert len(_arquivos(conn)) == 8
    assert _janelas(conn) == janelas
    assert _eventos(conn, "log.update.unverified") == 1


def test_listagem_que_veio_vazia_uma_vez_nao_remove(tmp_path, monkeypatch):
    """O Drive que "pisca": a pasta lista sem erro e sem os arquivos, e na
    conferência seguinte eles estão lá."""
    origem, config, conn = _projeto(tmp_path)
    listar = source_folder._list_folder
    vezes = {"atas": 0}

    def atas_vazia_na_primeira(pasta):
        if pasta.name == "atas":
            vezes["atas"] += 1
            if vezes["atas"] == 1:
                return []
        return listar(pasta)

    monkeypatch.setattr(source_folder, "_list_folder", atas_vazia_na_primeira)
    monkeypatch.setattr(update_plan, "_list_folder", atas_vazia_na_primeira)
    janelas = _janelas(conn)

    assert apply_removed_files(conn, config)[0] is None

    assert len(_arquivos(conn)) == 8
    assert _janelas(conn) == janelas
    assert conn.execute("SELECT COUNT(*) FROM removed_file").fetchone()[0] == 0
    assert _eventos(conn, "log.update.unverified") == 1


def test_pasta_inteira_apagada_e_removida_de_verdade(tmp_path):
    origem, config, conn = _projeto(tmp_path)
    for arquivo in (origem / "atas").iterdir():
        arquivo.unlink()
    (origem / "atas").rmdir()

    resultado, esperando = apply_removed_files(conn, config)

    assert resultado is not None and esperando == 0
    assert _arquivos(conn) == {f"normas/{n:02d}.txt" for n in range(1, 5)}


def test_pasta_nao_lida_nao_segura_a_remocao_de_outra_de_nome_parecido(tmp_path):
    origem, config, conn = _projeto(tmp_path)
    (origem / "atas" / "01.txt").unlink()
    (origem / "normas" / "01.txt").unlink()
    listagem = source_folder.walk_source_stats(origem.resolve(), (tmp_path / "saida").resolve())

    # "ATA" não é a pasta "atas": o removido de "atas" sai. "NORMAS/" é.
    plano = build_update_plan(conn, config, record_warnings=False, listed=source_folder.SourceListing(
        listagem, unread_folders=["ATA", "NORMAS/"],
    ))

    assert [mudanca.relative_path for mudanca in plano.removed] == ["atas/01.txt"]
    assert plano.unverified == ("normas/01.txt",)


def test_listagem_interrompida_nao_serve_de_prova(tmp_path):
    origem, config, conn = _projeto(tmp_path)
    parcial = source_folder.SourceListing([], incomplete=True)

    with pytest.raises(SourceFolderUnavailable):
        build_update_plan(conn, config, record_warnings=False, listed=parcial)
    assert len(_arquivos(conn)) == 8


def test_removido_do_meio_do_grupo_avisa_dos_trechos_a_classificar(tmp_path):
    origem, config, conn = _projeto(tmp_path)
    (origem / "atas" / "01.txt").unlink()
    normas = {janela for janela in _janelas(conn) if "normas" in janela[0].lower()}

    routes_run._drop_removed_documents(conn, config, "pt", None)

    assert "atas/01.txt" not in _arquivos(conn)
    assert {janela for janela in _janelas(conn) if "normas" in janela[0].lower()} == normas
    assert _eventos(conn, "log.update.windows_waiting") == 1


def test_original_removido_com_copia_em_grupo_ja_classificado(tmp_path):
    """A cópia é liberada pela remoção e entra no grupo dela na mesma
    varredura, que descarta os trechos dali em diante."""
    origem, config, conn = _projeto(tmp_path)
    for pasta in ("atas", "normas"):
        (origem / pasta / "00.txt").write_text("Texto que existe em dois lugares.", encoding="utf-8")
    _executar(conn, config)
    _executar(conn, config)
    conn.execute("UPDATE window SET status = 'done'")
    conn.commit()
    estados = dict(conn.execute("SELECT relative_path, status FROM file").fetchall())
    assert "duplicate" in (estados["atas/00.txt"], estados["normas/00.txt"])
    original = "atas/00.txt" if estados["normas/00.txt"] == "duplicate" else "normas/00.txt"
    copia = "normas/00.txt" if original == "atas/00.txt" else "atas/00.txt"

    (origem / original).unlink()
    _executar(conn, config)

    estados = dict(conn.execute("SELECT relative_path, status FROM file").fetchall())
    assert original not in estados
    assert estados[copia] == "extracted"
    grupo = copia.split("/")[0]
    paginas = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT page.file_id) FROM page JOIN file ON file.id = page.file_id"
        " WHERE file.relative_path LIKE ?", (grupo + "/%",),
    ).fetchone()
    assert tuple(paginas) == (5, 5)
    # A cópia é o primeiro arquivo do grupo: nenhum trecho antigo vale mais.
    assert not [janela for janela in _janelas(conn) if grupo in janela[0].lower() and janela[1] == "done"]


def test_pasta_que_nao_responde_na_conferencia_nao_remove(tmp_path, monkeypatch):
    origem, config, conn = _projeto(tmp_path)
    (origem / "atas" / "01.txt").unlink()
    listar = source_folder._list_folder

    def atas_travada(pasta):
        if pasta.name == "atas":
            raise source_folder.SourceFolderStalled(pasta)
        return listar(pasta)

    listagem = source_folder.walk_source_stats(origem.resolve(), (tmp_path / "saida").resolve())
    monkeypatch.setattr(update_plan, "_list_folder", atas_travada)
    plano = build_update_plan(conn, config, record_warnings=False, listed=listagem)

    assert plano.removed == ()
    assert plano.unverified == ("atas/01.txt",)


def test_relatorios_saem_sem_o_removido_e_tambem_com_a_origem_ausente(tmp_path):
    from gclaude_indexer.artifacts import generate_all_artifacts
    from gclaude_indexer.import_items import import_and_consolidate

    origem, config, conn = _projeto(tmp_path)
    (origem / "normas" / "03.txt").unlink()

    def gerar():
        routes_run._drop_removed_documents(conn, config, "pt", None)
        import_and_consolidate(conn, config, language="pt")
        generate_all_artifacts(conn, config, "pt")
        return {
            arquivo.name: arquivo.read_text(encoding="utf-8", errors="replace")
            for arquivo in (tmp_path / "saida").glob("*.md")
        }

    gerado = gerar()
    assert "normas/03.txt" not in _arquivos(conn)
    for nome, texto in gerado.items():
        if nome != "review.md":
            assert "normas/03.txt" not in texto, nome
    assert "normas/03.txt" in gerado["review.md"]  # registrado como removido

    os.rename(origem, tmp_path / "desconectada")
    assert gerar()
    assert len(_arquivos(conn)) == 7
    assert _eventos(conn, "log.update.source_unavailable") == 1


def test_remocao_procura_copias_pelo_indice(tmp_path):
    """Sem índice em `file.sha256`, cada documento removido lia a tabela de
    arquivos inteira: tirar uma pasta grande do acervo levava dias."""
    _origem, _config, conn = _projeto(tmp_path)
    for consulta in (
        "SELECT 1 FROM file WHERE sha256 = ? AND status NOT IN (?, ?) LIMIT 1",
        "SELECT id, relative_path FROM file WHERE status = ? AND sha256 = ?",
    ):
        plano = " ".join(
            row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + consulta, ("x",) * consulta.count("?"))
        )
        assert "idx_file_sha256" in plano, plano
    plano = " ".join(
        row[3] for row in conn.execute("EXPLAIN QUERY PLAN DELETE FROM removed_file WHERE relative_path = ?", ("x",))
    )
    assert "idx_removed_file_path" in plano, plano
