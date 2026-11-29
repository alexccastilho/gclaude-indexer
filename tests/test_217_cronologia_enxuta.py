"""2.1.7: a cronologia com o resumo como título.

O resumo inteiro está no índice do grupo; na cronologia ele era a maior
parte do `timeline.md` de um acervo grande.
"""

from __future__ import annotations

from dataclasses import replace

from gclaude_indexer.artifacts import TIMELINE_SUMMARY_CHARS, generate_timeline_md, timeline_summary
from gclaude_indexer.output_names import TIMELINE_FILENAME, group_timeline_filename

from tests.test_217_copias_no_indice import _documento, _projeto


def test_tira_o_tipo_repetido_sem_caixa_nem_acento():
    assert timeline_summary("OFÍCIO", "Ofício: pedido de vista dos autos") == "Pedido de vista dos autos"
    assert timeline_summary("Certidão", "CERTIDAO — de distribuição") == "De distribuição"
    # Só com separador: "Ofício circular" não é o tipo repetido.
    assert timeline_summary("Ofício", "Ofício circular nº 3") == "Ofício circular nº 3"
    # Nada depois do separador: fica como está.
    assert timeline_summary("Ofício", "Ofício:") == "Ofício:"
    assert timeline_summary(None, None) is None


def test_corta_na_palavra_com_reticencias():
    texto = "palavra " * 40
    titulo = timeline_summary("X", texto)
    assert len(titulo) <= TIMELINE_SUMMARY_CHARS + 1
    assert titulo.endswith("palavra…")
    curto = "Resumo curto."
    assert timeline_summary("X", curto) == curto
    corrido = "a" * 300
    assert timeline_summary("X", corrido) == "a" * TIMELINE_SUMMARY_CHARS + "…"


def test_principal_com_agrupador_e_de_grupo_sem(tmp_path):
    config, conn = _projeto(tmp_path)
    config = replace(config, timeline_split_items=1)
    _documento(conn, "G1/a.pdf", "G1", "A", range(1, 3))
    _documento(conn, "G1/b.pdf", "G1", "B", range(3, 5))
    _documento(conn, "G2/c.pdf", "G2", "C", range(1, 2))
    conn.execute("UPDATE item SET date = '2026-01-0' || id, summary = 'Ofício: ' || group_key || ' ' || id")
    conn.commit()

    generate_timeline_md(conn, config, "pt")

    saida = tmp_path / "saida"
    principal = (saida / TIMELINE_FILENAME).read_text(encoding="utf-8")
    assert "| Data | Tipo | Referência | Agrupador | Resumo |" in principal
    assert "O resumo inteiro de cada peça está no `index-<grupo>.md`" in principal
    assert "| G2 | G2 3 |" in principal
    grupo = (saida / group_timeline_filename("G1")).read_text(encoding="utf-8")
    assert "| Data | Tipo | Referência | Resumo |" in grupo and "Agrupador" not in grupo
    # A folha única não se repete ("f. 1 – f. 2" fica; "f. 3 – f. 3" não existe aqui).
    assert "| f. 1 – f. 2 (a.pdf, p. 1) | G1 1 |" in grupo or "| f. 1 – f. 2 | G1 1 |" in grupo


def test_folha_unica_nao_se_repete_na_referencia(tmp_path):
    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/a.pdf", "G1", "A", range(7, 8))
    conn.execute("UPDATE item SET date = '2026-01-01', summary = 'x'")
    conn.commit()

    generate_timeline_md(conn, config, "pt")

    texto = (tmp_path / "saida" / TIMELINE_FILENAME).read_text(encoding="utf-8")
    assert "f. 7 – f. 7" not in texto and "| f. 7" in texto
