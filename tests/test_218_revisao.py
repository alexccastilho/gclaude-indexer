"""2.1.8: o que a revisão cruzada da 2.1.7 achou e se confirmou no código."""

from __future__ import annotations

import json
import os
from dataclasses import replace

import pytest

from gclaude_indexer import reading_parts as rp
from gclaude_indexer.artifacts import (
    generate_all_artifacts, generate_index_md, generate_review_md, record_artifact_state, stale_artifacts,
    timeline_summary,
)
from gclaude_indexer.config import config_to_json
from gclaude_indexer.output_names import INDEX_FILENAME, LEITURA_FOLDER, LEITURA_MAP_FILENAME, REVIEW_FILENAME

from tests.test_217_copias_no_indice import _copia, _documento, _projeto
from tests.test_217_leitura_por_partes import _arquivo, _partes, _texto_da_pagina, t


def _com_projeto(conn, config):
    conn.execute(
        "INSERT INTO project (name, subject, source_folder, output_folder, config_json, created_at)"
        " VALUES (?, '', ?, ?, ?, '2026-11-29T00:00:00')",
        (config.name, config.source_folder, config.output_folder, config_to_json(config)),
    )
    conn.commit()


# --- partes de leitura ---------------------------------------------------


def test_paginas_iguais_longas_a_primeira_vai_inteira_e_volta(tmp_path):
    """Item 1: a primeira das páginas iguais ia cortada em 200 caracteres."""
    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    igual = _texto_da_pagina(3, 2_000)
    paginas = [_texto_da_pagina(1, 4_000), igual, igual, igual, _texto_da_pagina(5, 4_000)]
    _arquivo(conn, "G1/vias.pdf", "G1", paginas, tabela=(3,))
    conn.commit()

    ((entrada, textos),) = rp.plan_entries(conn, config, "pt")

    volta = rp.reassemble(textos)
    assert volta[2] == igual
    junto = "".join(textos)
    assert "--- p. 3–4 (f. 12–f. 13) --- [2 página(s) com o mesmo texto da p. 2, que está inteira acima; tem tabela; conferir no original]" in junto
    assert all(len(texto) <= 10_000 for texto in textos)


@pytest.mark.parametrize("primeira, ultima, esperado", [
    (rp.Page(1, "p. 1"), rp.Page(50, "p. 50"), "p. 1–50"),
    (rp.Page(1, ""), rp.Page(50, ""), "p. 1–50"),
    (rp.Page(1, "f. 5"), rp.Page(2, "f. 5"), "p. 1–2 (f. 5)"),
    (rp.Page(1, "f. 5"), rp.Page(2, ""), "p. 1–2 (f. 5)"),
    (rp.Page(3, "f. 12"), rp.Page(9, "f. 18"), "p. 3–9 (f. 12–f. 18)"),
    (rp.Page(7, "p. 7"), None, "p. 7"),
    (rp.Page(7, "f. 30"), None, "p. 7 (f. 30)"),
])
def test_faixa_de_paginas_nos_modos(primeira, ultima, esperado):
    """Item 2: modo biblioteca, referência vazia e igual nas duas pontas."""
    assert rp.page_range(primeira, ultima) == esperado


def test_referencia_repetida_no_mesmo_arquivo_vira_desatualizado(tmp_path):
    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    file_id = _arquivo(conn, "G1/a.pdf", "G1", [_texto_da_pagina(n, 4_000) for n in range(1, 5)])
    # A página 2 com a mesma folha da 1, e as passagens dela também.
    conn.execute("UPDATE page SET reference = 'f. 10' WHERE file_id = ? AND number = 2", (file_id,))
    conn.execute("UPDATE fulltext SET locator = 'f. 10' WHERE file_id = ? AND locator = 'f. 11'", (file_id,))
    conn.commit()

    ((entrada, textos),) = rp.plan_entries(conn, config, "pt")

    assert entrada.kind == "stale" and textos == []


def test_retorno_de_carro_nao_forja_marcador(tmp_path):
    """Item 23: um `\\r` isolado deixava passar sem escape uma linha que
    imita marcador ou cabeçalho."""
    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    falso = "texto\r--- p. 999 ---\r> GClaude Indexer · falso"
    _arquivo(conn, "G1/a.pdf", "G1", [falso + " " + _texto_da_pagina(1, 4_000)] + [_texto_da_pagina(n, 4_000) for n in range(2, 5)])
    conn.commit()

    ((_, textos),) = rp.plan_entries(conn, config, "pt")

    junto = "".join(textos)
    assert "\r" not in junto
    assert "\n›--- p. 999 ---\n›> GClaude Indexer · falso" in junto


def test_texto_de_outro_arquivo_no_meio_da_faixa_fica_de_fora(tmp_path):
    """Item 7: a faixa de rowid sem `file_id` pegava passagem de outro arquivo."""
    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    file_id = _arquivo(conn, "G1/a.pdf", "G1", [_texto_da_pagina(n, 4_000) for n in range(1, 5)])
    primeiro, ultimo = conn.execute(
        "SELECT first_rowid, last_rowid FROM fulltext_file WHERE file_id = ?", (file_id,)
    ).fetchone()
    conn.execute(
        "INSERT INTO fulltext (rowid, text, file_id, locator, line) VALUES (?, 'INTRUSO', 999, 'f. 10', 0)",
        (ultimo + 1,),
    )
    conn.execute("UPDATE fulltext_file SET last_rowid = ? WHERE file_id = ?", (ultimo + 1, file_id))
    conn.commit()

    ((_, textos),) = rp.plan_entries(conn, config, "pt")

    assert "INTRUSO" not in "".join(textos)


def test_ocr_falho_avisado_no_mapa(tmp_path):
    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    file_id = _arquivo(conn, "G1/a.pdf", "G1", [_texto_da_pagina(n, 4_000) for n in range(1, 5)])
    conn.execute("UPDATE file SET ocr_failed = 1 WHERE id = ?", (file_id,))
    conn.commit()

    generate_all_artifacts(conn, config, "pt")

    mapa = (tmp_path / "saida" / LEITURA_MAP_FILENAME).read_text(encoding="utf-8")
    assert t("artifact.reading.ocr_failed") in mapa


def test_mapa_mostra_so_o_nome_da_parte(tmp_path):
    """Item 42: a regra manda buscar pelo nome; o mapa trazia a pasta junto."""
    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    _arquivo(conn, "G1/a.pdf", "G1", [_texto_da_pagina(n, 4_000) for n in range(1, 5)])
    conn.commit()

    generate_all_artifacts(conn, config, "pt")

    mapa = (tmp_path / "saida" / LEITURA_MAP_FILENAME).read_text(encoding="utf-8")
    nome = _partes(tmp_path)[0].name
    assert f"  - `{nome}`: p. " in mapa
    assert f"{LEITURA_FOLDER}/" not in mapa.split("\n## ", 1)[1]


def test_sem_documento_grande_sai_o_marcador_e_a_pasta(tmp_path):
    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    _arquivo(conn, "G1/a.pdf", "G1", [_texto_da_pagina(n, 4_000) for n in range(1, 5)])
    conn.commit()
    generate_all_artifacts(conn, config, "pt")
    assert (tmp_path / "saida" / LEITURA_FOLDER / rp.FOLDER_MARKER).exists()

    conn.execute("DELETE FROM fulltext")
    conn.execute("DELETE FROM fulltext_file")
    conn.execute("DELETE FROM page")
    conn.execute("DELETE FROM file")
    conn.commit()
    generate_all_artifacts(conn, config, "pt")

    assert not (tmp_path / "saida" / LEITURA_FOLDER).exists()
    assert not (tmp_path / "saida" / LEITURA_MAP_FILENAME).exists()


def test_desligar_na_geracao_lista_o_mapa_como_removido(tmp_path):
    """Item 5: o mapa saía antes de `generate_reading_md` e não entrava no
    aviso do que tirar do Projeto."""
    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    _arquivo(conn, "G1/a.pdf", "G1", [_texto_da_pagina(n, 4_000) for n in range(1, 5)])
    conn.commit()
    generate_all_artifacts(conn, config, "pt")

    generate_all_artifacts(conn, replace(config, reading_parts=False), "pt")

    eventos = [r[0] for r in conn.execute(
        "SELECT message_params FROM event WHERE message_key = 'log.artifacts.removed'"
    )]
    assert eventos and LEITURA_MAP_FILENAME in json.loads(eventos[-1])["files"]
    assert not (tmp_path / "saida" / LEITURA_FOLDER).exists()


def test_limpeza_de_um_documento_nao_apaga_outro_com_o_mesmo_hash_curto(tmp_path):
    """Item 11: a limpeza casava só pelo hash de 6 caracteres do caminho."""
    raiz = tmp_path / "saida" / LEITURA_FOLDER / "G1-abcdef"
    raiz.mkdir(parents=True)
    h = rp.path_hash("G1/pequeno.pdf")
    do_removido = raiz / f"aaaaaa-pequeno-{h}-parte-001.md"
    de_outro = raiz / f"aaaaaa-grande-{h}-parte-001.md"
    do_removido.write_text("x", encoding="utf-8")
    de_outro.write_text("x", encoding="utf-8")

    rp.remove_parts_of(tmp_path / "saida", ["G1/pequeno.pdf"])

    assert not do_removido.exists() and de_outro.exists()


def test_nome_curto_cabe_no_limite_do_windows():
    nome = rp.part_name("abcdef", "G" * 80 + "/" + "N" * 200 + ".pdf", 123)
    pasta = rp.part_folder("G" * 80)
    assert len(f"{LEITURA_FOLDER}/{pasta}/{nome}") <= 110


@pytest.mark.skipif(os.name != "nt", reason="junção é do NTFS")
def test_gravacao_nao_segue_juncao(tmp_path):
    """Item 22: a limpeza recusava junção, mas a gravação seguia o link."""
    import subprocess

    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    _arquivo(conn, "G1/a.pdf", "G1", [_texto_da_pagina(n, 4_000) for n in range(1, 5)])
    conn.commit()
    fora = tmp_path / "fora"
    fora.mkdir()
    raiz = tmp_path / "saida" / LEITURA_FOLDER
    raiz.mkdir(parents=True)
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(raiz / rp.part_folder("G1")), str(fora)], check=True, capture_output=True,
    )

    generate_all_artifacts(conn, config, "pt")

    assert list(fora.iterdir()) == []
    assert conn.execute("SELECT COUNT(*) FROM event WHERE message_key = 'log.reading.unsafe_folder'").fetchone()[0] == 1
    assert not (tmp_path / "saida" / LEITURA_MAP_FILENAME).exists()


# --- estado dos relatórios ----------------------------------------------


def test_mudar_a_leitura_na_configuracao_deixa_os_relatorios_desatualizados(tmp_path):
    """Item 3: ligar ou desligar a leitura não mudava contagem nenhuma."""
    config, conn = _projeto(tmp_path)
    _com_projeto(conn, config)
    _documento(conn, "G1/a.pdf", "G1", "A", range(1, 3))
    conn.commit()
    record_artifact_state(conn)
    assert stale_artifacts(conn) is None

    conn.execute("UPDATE project SET config_json = ?", (config_to_json(replace(config, reading_parts=False)),))
    conn.commit()

    assert stale_artifacts(conn) is not None


def test_mover_o_original_de_uma_copia_deixa_desatualizado(tmp_path):
    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/a.pdf", "G1", "A", range(1, 3))
    _copia(conn, "G2/a.pdf", "A")
    conn.commit()
    record_artifact_state(conn)

    conn.execute("UPDATE file SET relative_path = 'G3/a.pdf' WHERE relative_path = 'G1/a.pdf'")
    conn.commit()

    assert stale_artifacts(conn) is not None


def test_hash_de_outra_geracao_nao_e_comparado(tmp_path):
    """Uma versão sem a coluna (2.1.6) regrava a linha e deixa o hash
    velho: o prefixo `generated_at` já não bate e o hash é ignorado."""
    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/a.pdf", "G1", "A", range(1, 3))
    conn.commit()
    record_artifact_state(conn)
    conn.execute("UPDATE artifact_state SET generated_at = '2026-12-01T00:00:00'")
    conn.execute("UPDATE file SET status = 'converted'")
    conn.commit()

    assert stale_artifacts(conn) is None


# --- review.md ------------------------------------------------------------


def test_aguardando_cada_arquivo_debaixo_do_seu_grupo(tmp_path):
    config, conn = _projeto(tmp_path)
    _documento(conn, "GA/a1.pdf", "GA", "1", range(1, 2), status="discovered")
    _documento(conn, "GA/a2.pdf", "GA", "2", range(1, 2), status="discovered")
    _documento(conn, "GB/b1.pdf", "GB", "3", range(1, 2), status="converted")
    conn.commit()

    generate_review_md(conn, config, "pt")

    texto = (tmp_path / "saida" / REVIEW_FILENAME).read_text(encoding="utf-8")
    assert "- **GA**: 2\n  - `GA/a1.pdf` (discovered)\n  - `GA/a2.pdf` (discovered)\n- **GB**: 1\n  - `GB/b1.pdf` (converted)" in texto


def test_erro_de_janela_sem_separador_continua_valendo(tmp_path):
    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/a.pdf", "G1", "A", range(1, 3))
    conn.execute(
        "INSERT INTO event (step, level, message, message_key, message_params, created_at)"
        " VALUES ('classification', 'error', 'ERRO-XYZ-UNICO', NULL, ?, '2026-11-29T00:00:00')",
        (json.dumps({"window": "janela-antiga"}),),
    )
    conn.commit()

    generate_review_md(conn, config, "pt")

    texto = (tmp_path / "saida" / REVIEW_FILENAME).read_text(encoding="utf-8")
    assert "ERRO-XYZ-UNICO" in texto


def test_mesmo_nome_com_acento_e_caixa_diferentes(tmp_path):
    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/Decisão.pdf", "G1", "A", range(1, 2))
    _documento(conn, "G2/DECISÃO.pdf", "G2", "B", range(1, 2))
    conn.commit()

    generate_review_md(conn, config, "pt")

    texto = (tmp_path / "saida" / REVIEW_FILENAME).read_text(encoding="utf-8")
    assert "- `G1/Decisão.pdf`, `G2/DECISÃO.pdf`" in texto


def test_contador_de_confianca_baixa_bate_com_a_lista(tmp_path):
    from gclaude_indexer import planalto

    config, conn = _projeto(tmp_path)
    for engine in ("rules", planalto.ENGINE):
        conn.execute(
            "INSERT INTO item (group_key, start_ref, end_ref, start_order, end_order, type, engine, confidence, files)"
            " VALUES ('G1', 'f. 1', 'f. 1', 1, 1, 'X', ?, 'low', 'a.pdf')",
            (engine,),
        )
    conn.commit()

    generate_review_md(conn, config, "pt")

    texto = (tmp_path / "saida" / REVIEW_FILENAME).read_text(encoding="utf-8")
    assert f"{t('artifact.review.items_low_confidence')}: 1" in texto


def test_leitura_ligada_sem_nenhuma_parte(tmp_path):
    """Item 47: documento grande sem texto dizia "em 0 parte(s)"."""
    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    _arquivo(conn, "G1/escaneado.pdf", "G1", [None] * 120)
    conn.commit()

    generate_all_artifacts(conn, config, "pt")

    texto = (tmp_path / "saida" / REVIEW_FILENAME).read_text(encoding="utf-8")
    assert "Ligada: 1 documento(s) grande(s) listado(s) em `leitura.md`, nenhum com partes" in texto


# --- índice e cronologia --------------------------------------------------


def test_sumario_aponta_todos_os_arquivos_com_copias(tmp_path, monkeypatch):
    import gclaude_indexer.artifacts as artifacts

    monkeypatch.setattr(artifacts, "INDEX_PART_BYTES", 900)
    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/a.pdf", "G1", "A", range(1, 3))
    for n in range(12):
        _documento(conn, f"G9/o{n:02d}.pdf", "G9", f"O{n}", range(1, 2))
        _copia(conn, f"G1/c{n:02d}.pdf", f"O{n}")
    conn.commit()

    generate_index_md(conn, config, "pt")

    resumo = (tmp_path / "saida" / INDEX_FILENAME).read_text(encoding="utf-8")
    linha = next(linha for linha in resumo.splitlines() if "12 cópia" in linha or "cópia(s)" in linha)
    assert "…" in linha


def test_resumo_da_cronologia_com_texto_decomposto():
    assert timeline_summary("Ofício", "Ofício: encaminha autos") == "Encaminha autos"


@pytest.mark.parametrize("idioma", ["en", "es"])
def test_geracao_nos_outros_idiomas(tmp_path, idioma):
    """Item 59: os textos novos com os parâmetros reais, fora do português."""
    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    _arquivo(conn, "G1/a.pdf", "G1", [_texto_da_pagina(n, 4_000) for n in range(1, 5)] + [None])
    _documento(conn, "G2/b.pdf", "G2", "B", range(1, 3))
    _copia(conn, "G3/b.pdf", "B")
    conn.commit()

    generate_all_artifacts(conn, config, idioma)

    saida = tmp_path / "saida"
    for nome in (LEITURA_MAP_FILENAME, REVIEW_FILENAME, INDEX_FILENAME, "project_instructions.md"):
        texto = (saida / nome).read_text(encoding="utf-8")
        assert "{" not in texto.replace("{{", ""), nome


# --- mudança de pasta -----------------------------------------------------


def test_pasta_leitura_sem_marcador_nao_e_nossa(tmp_path):
    from gclaude_indexer.relocation import _reading_folder_is_ours

    pasta = tmp_path / "leitura"
    (pasta / "minhas-notas").mkdir(parents=True)
    assert not _reading_folder_is_ours(pasta)

    (pasta / rp.FOLDER_MARKER).write_text("x", encoding="utf-8")
    assert _reading_folder_is_ours(pasta)


# --- rodada 2 da revisão --------------------------------------------------


def test_duas_paginas_iguais_a_marca_fica_na_linha_do_marcador():
    """Com só duas páginas iguais, a marca caía na linha de baixo e a volta
    a lia como texto da segunda página."""
    paginas = [rp.Page(1, "f. 1", "AAA", True), rp.Page(2, "f. 2", "AAA", True)]
    partes = rp.build_parts(paginas, 10_000, t)
    texto = "".join(pedaco for _, _, pedacos in partes for pedaco in pedacos)

    assert "--- p. 2 (f. 2) --- [1 página(s) com o mesmo texto da p. 1, que está inteira acima]" in texto
    assert rp.reassemble([texto]).get(2, "") in ("", "AAA")


def test_i18n_sem_escape_invalido():
    import warnings
    from pathlib import Path

    import gclaude_indexer.i18n as i18n

    fonte = Path(i18n.__file__).read_text(encoding="utf-8")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        compile(fonte, "i18n.py", "exec")


def test_espanhol_sem_conferir():
    from gclaude_indexer.i18n import translate

    for chave in ("reading.mark.same_text_table", "artifact.reading.ocr_failed",
                  "artifact.project_instructions.reading_rule"):
        assert "confer" not in translate("es", chave, map="m", review_file="r").lower(), chave


@pytest.mark.skipif(os.name != "nt", reason="link simbólico de arquivo, no NTFS")
def test_marcador_quebrado_nao_grava_fora(tmp_path):
    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    _arquivo(conn, "G1/a.pdf", "G1", [_texto_da_pagina(n, 4_000) for n in range(1, 5)])
    conn.commit()
    fora = tmp_path / "fora"
    fora.mkdir()
    raiz = tmp_path / "saida" / LEITURA_FOLDER
    raiz.mkdir(parents=True)
    try:
        (raiz / rp.FOLDER_MARKER).symlink_to(fora / "criado.txt")
    except OSError:
        pytest.skip("sem permissão para criar link simbólico")

    generate_all_artifacts(conn, config, "pt")

    assert not (fora / "criado.txt").exists()


def test_teto_das_sublistas_fica_recuado(tmp_path, monkeypatch):
    import gclaude_indexer.artifacts as artifacts

    monkeypatch.setattr(artifacts, "REVIEW_SECTION_LIMIT", 2)
    config, conn = _projeto(tmp_path)
    for n in range(3):
        conn.execute(
            "INSERT INTO file (relative_path, name, extension, size, sha256, status, error)"
            " VALUES (?, ?, 'zip', 1, ?, 'skipped', 'archive')",
            (f"G1/x{n}.zip", f"x{n}.zip", f"h{n}"),
        )
    for n in range(3):
        _janela_pendente = ("INSERT INTO window (key, group_key, start_ref, end_ref, status)"
                            " VALUES (?, ?, 'f. 1', 'f. 1', 'pending')")
        conn.execute(_janela_pendente, (f"G{n}::1", f"G{n}"))
    conn.commit()

    generate_review_md(conn, config, "pt")

    texto = (tmp_path / "saida" / REVIEW_FILENAME).read_text(encoding="utf-8")
    soltas = [linha for linha in texto.splitlines() if linha.startswith("- ") and "review-completo" in linha]
    assert soltas == [], soltas


def test_aguardando_com_muitos_grupos_respeita_o_teto(tmp_path, monkeypatch):
    import gclaude_indexer.artifacts as artifacts

    monkeypatch.setattr(artifacts, "REVIEW_SECTION_LIMIT", 2)
    config, conn = _projeto(tmp_path)
    for n in range(10):
        _documento(conn, f"G{n:02d}/a.pdf", f"G{n:02d}", str(n), range(1, 2), status="discovered")
    conn.commit()

    generate_review_md(conn, config, "pt")

    texto = (tmp_path / "saida" / REVIEW_FILENAME).read_text(encoding="utf-8")
    assert texto.count("- **G0") <= 3


def test_mudar_o_grupo_deixa_desatualizado(tmp_path):
    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/a.pdf", "G1", "A", range(1, 3))
    conn.commit()
    record_artifact_state(conn)

    conn.execute("UPDATE file SET group_key = 'G9'")
    conn.commit()

    assert stale_artifacts(conn) is not None


@pytest.mark.skipif(os.name != "nt", reason="junção é do NTFS")
def test_pasta_insegura_aparece_no_review(tmp_path):
    import subprocess

    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    _arquivo(conn, "G1/a.pdf", "G1", [_texto_da_pagina(n, 4_000) for n in range(1, 5)])
    conn.commit()
    fora = tmp_path / "fora"
    fora.mkdir()
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(tmp_path / "saida" / LEITURA_FOLDER), str(fora)],
        check=True, capture_output=True,
    )

    generate_all_artifacts(conn, config, "pt")

    texto = (tmp_path / "saida" / REVIEW_FILENAME).read_text(encoding="utf-8")
    assert "nenhum documento grande" not in texto
    assert "atalho ou junção" in texto


def test_copia_de_norma_reconhecida_aponta_para_normas_citadas(tmp_path):
    from gclaude_indexer import planalto
    from gclaude_indexer.artifacts import _copy_lines, copies_by_group
    from gclaude_indexer.output_names import NORMS_FILENAME

    config, conn = _projeto(tmp_path)
    _documento(conn, "LEG/lei.pdf", "LEG", "LEI", range(1, 3))
    conn.execute("UPDATE item SET engine = ? WHERE group_key = 'LEG'", (planalto.ENGINE,))
    _copia(conn, "G1/lei.pdf", "LEI")
    conn.commit()

    ((entrada,),) = [v for g, v in copies_by_group(conn, config).items() if g == "G1"]

    assert entrada.legislation == "norms"
    assert NORMS_FILENAME in "\n".join(_copy_lines([entrada], t))


@pytest.mark.skipif(os.name != "nt", reason="junção é do NTFS")
def test_saida_que_e_juncao_continua_valendo(tmp_path):
    """A pasta de saída escolhida pode ser junção; só `leitura/` e o que
    está dentro dela não podem."""
    import subprocess

    real = tmp_path / "real"
    real.mkdir()
    saida = tmp_path / "saida-juncao"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(saida), str(real)], check=True, capture_output=True)

    assert rp._safe_to_write(saida, saida / LEITURA_FOLDER / "G1-abc")
