"""2.1.7: o aviso de relatórios desatualizados vê o que as contagens não
veem, e o `review.md` diz se a leitura por partes está ligada."""

from __future__ import annotations

from dataclasses import replace

from gclaude_indexer.artifacts import generate_all_artifacts, record_artifact_state, stale_artifacts
from gclaude_indexer.output_names import REVIEW_FILENAME

from tests.test_217_copias_no_indice import _copia, _documento, _projeto
from tests.test_217_leitura_por_partes import _arquivo, _texto_da_pagina


def test_renomear_uma_copia_deixa_os_relatorios_desatualizados(tmp_path):
    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/a.pdf", "G1", "A", range(1, 3))
    _copia(conn, "G2/a.pdf", "A")
    conn.commit()
    record_artifact_state(conn)
    assert stale_artifacts(conn) is None

    conn.execute("UPDATE file SET relative_path = 'G3/a.pdf' WHERE relative_path = 'G2/a.pdf'")
    conn.commit()

    assert stale_artifacts(conn) is not None


def test_estado_gravado_antes_sem_hash_nao_acusa(tmp_path):
    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/a.pdf", "G1", "A", range(1, 3))
    conn.commit()
    record_artifact_state(conn)
    conn.execute("UPDATE artifact_state SET extra_hash = NULL")
    conn.execute("UPDATE file SET status = 'converted'")
    conn.commit()

    assert stale_artifacts(conn) is None


def test_review_diz_se_a_leitura_esta_ligada(tmp_path):
    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    _arquivo(conn, "G1/grande.pdf", "G1", [_texto_da_pagina(n, 3_500) for n in range(1, 9)])
    conn.commit()

    generate_all_artifacts(conn, config, "pt")
    texto = (tmp_path / "saida" / REVIEW_FILENAME).read_text(encoding="utf-8")
    assert "## Leitura por partes\nLigada: 1 documento(s) grande(s) em" in texto

    generate_all_artifacts(conn, replace(config, reading_parts=False), "pt")
    texto = (tmp_path / "saida" / REVIEW_FILENAME).read_text(encoding="utf-8")
    assert "## Leitura por partes\nDesligada (tela Instruções)" in texto
