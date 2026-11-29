"""2.1.7: o `review.md` diz o que o acervo tem e o que falta.

Até a 2.1.6 ele só contava as cópias ("duplicate: N"), mostrava os 50
últimos erros mesmo quando a janela tinha sido feita depois, e só 10 nomes
de cada motivo de arquivo ignorado.
"""

from __future__ import annotations

import json

from gclaude_indexer import artifacts
from gclaude_indexer.artifacts import _code, _cell, generate_review_md
from gclaude_indexer.claude_package import ARTIFACT_NAMES
from gclaude_indexer.events import record_event
from gclaude_indexer.output_names import REVIEW_FILENAME, REVIEW_FULL_FILENAME

from tests.test_217_copias_no_indice import _copia, _documento, _projeto


def _review(tmp_path) -> str:
    return (tmp_path / "saida" / REVIEW_FILENAME).read_text(encoding="utf-8")


def _janela(conn, key: str, grupo: str, status: str):
    conn.execute(
        "INSERT INTO window (key, group_key, start_ref, end_ref, status) VALUES (?, ?, 'f. 1', 'f. 1', ?)",
        (key, grupo, status),
    )


def test_copias_listadas_com_o_original(tmp_path):
    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/a.pdf", "G1", "A", range(1, 3))
    _copia(conn, "G2/a.pdf", "A")
    conn.commit()

    generate_review_md(conn, config, "pt")

    texto = _review(tmp_path)
    assert "## Cópias exatas" in texto
    assert "- `G2/a.pdf` (G2) → `G1/a.pdf` (G1, extracted)" in texto
    assert "Grupos formados só de cópias" in texto and "- **G2**: 1" in texto


def test_aguardando_e_janelas_pendentes_por_grupo(tmp_path):
    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/a.pdf", "G1", "A", range(1, 3), status="discovered")
    _janela(conn, "G1::000001-000008", "G1", "pending")
    conn.commit()

    generate_review_md(conn, config, "pt")

    texto = _review(tmp_path)
    assert "## Aguardando processamento\n- **G1**: 1\n  - `G1/a.pdf` (discovered)" in texto
    assert "- pendente: 1\n- feita: 0\n  - **G1**: 1" in texto


def test_erro_de_janela_feita_depois_sai_e_conta_como_resolvido(tmp_path):
    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/a.pdf", "G1", "A", range(1, 3))
    _documento(conn, "G2/b.pdf", "G2", "B", range(1, 3))
    _janela(conn, "G1::000001-000008", "G1", "done")
    _janela(conn, "G2::000001-000008", "G2", "pending")
    for janela in ("G1::000001-000008", "G2::000001-000008", "G1::000009-000016", "Sumiu::000001-000008"):
        record_event(conn, "classification", "error", "log.local_engine.window_skipped",
                     {"window": janela, "attempts": 3}, language="pt")
    record_event(conn, "conversion", "error", "texto solto sem chave", language="pt")
    # Parâmetros que não são JSON de um objeto não quebram o relatório.
    conn.execute(
        "INSERT INTO event (step, level, message, message_key, message_params, created_at)"
        " VALUES ('classification', 'error', 'x', 'log.local_engine.window_skipped', '[1, 2', '2026-01-01')"
    )
    conn.commit()

    generate_review_md(conn, config, "pt")

    erros = _review(tmp_path).split("## Últimos eventos de erro", 1)[1]
    # Valem: a janela pendente, o texto solto e o evento ilegível.
    assert "G2::000001-000008" in erros
    assert "texto solto sem chave" in erros
    # Resolvidos: a janela feita, a janela de um layout antigo de um grupo
    # todo feito, e a de um grupo que saiu do acervo.
    assert "G1::000001-000008" not in erros and "G1::000009-000016" not in erros and "Sumiu" not in erros
    assert "- 3 erro(s) já resolvido(s)" in erros


def test_ignorados_com_caminho_e_segredo_so_contagem(tmp_path):
    config, conn = _projeto(tmp_path)
    for caminho, motivo in (("G1/sub/a.zip", "archive"), ("G1/SEGREDO.key", "secret")):
        conn.execute(
            "INSERT INTO file (relative_path, name, extension, size, sha256, status, error)"
            " VALUES (?, ?, ?, 1, '', 'skipped', ?)",
            (caminho, caminho.rsplit("/", 1)[-1], "." + caminho.rsplit(".", 1)[-1], motivo),
        )
    conn.commit()

    generate_review_md(conn, config, "pt")

    texto = _review(tmp_path)
    assert "  - `G1/sub/a.zip`" in texto
    assert "chave ou senha: 1" in texto
    assert "SEGREDO" not in texto


def test_baixa_confianca_listada_sem_legislacao(tmp_path):
    from gclaude_indexer import planalto

    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/a.pdf", "G1", "A", range(1, 3))
    conn.execute("UPDATE item SET confidence = 'low'")
    conn.execute(
        "INSERT INTO item (group_key, start_ref, end_ref, start_order, end_order, type, engine, confidence, files)"
        " VALUES ('Leis', 'p. 1', 'p. 1', 1, 1, 'LEI', ?, 'low', 'lei.htm')",
        (planalto.ENGINE,),
    )
    conn.commit()

    generate_review_md(conn, config, "pt")

    texto = _review(tmp_path)
    assert "  - **G1** f. 1 – f. 2 — OFÍCIO — `a.pdf`" in texto
    assert "lei.htm" not in texto


def test_mesmo_nome_conteudo_diferente(tmp_path):
    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/Peca.pdf", "G1", "A", range(1, 2))
    _documento(conn, "G2/peca.pdf", "G2", "B", range(1, 2))
    _documento(conn, "G3/outro.pdf", "G3", "C", range(1, 2))
    _copia(conn, "G4/Peca.pdf", "A")  # cópia: mesmo conteúdo, não entra
    conn.commit()

    generate_review_md(conn, config, "pt")

    secao = _review(tmp_path).split("## Mesmo nome, conteúdo diferente", 1)[1].split("##", 1)[0]
    assert "- `G1/Peca.pdf`, `G2/peca.pdf`" in secao
    assert "G4" not in secao and "outro" not in secao


def test_copias_liberadas_aparecem(tmp_path):
    config, conn = _projeto(tmp_path)
    record_event(conn, "scan", "info", "log.scan.duplicate_released",
                 {"name": "a.pdf", "count": 1, "files": "G2/a.pdf", "files_list": ["G2/a.pdf"]}, language="pt")
    conn.commit()

    generate_review_md(conn, config, "pt")

    secao = _review(tmp_path).split("## Cópias liberadas recentemente", 1)[1].split("##", 1)[0]
    assert "G2/a.pdf" in secao
    row = conn.execute("SELECT message_params FROM event").fetchone()
    assert json.loads(row[0])["files_list"] == ["G2/a.pdf"]


def test_teto_por_secao_e_review_completo_fora_do_pacote(tmp_path, monkeypatch):
    monkeypatch.setattr(artifacts, "REVIEW_SECTION_LIMIT", 2)
    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/a.pdf", "G1", "A", range(1, 3))
    for n in range(5):
        _copia(conn, f"G2/c{n}.pdf", "A")
    conn.commit()

    generate_review_md(conn, config, "pt")

    curto = _review(tmp_path)
    assert curto.count("→ `G1/a.pdf`") == 2
    assert "… e mais 3: a lista inteira está em `review-completo.md`" in curto
    completo = (tmp_path / "saida" / REVIEW_FULL_FILENAME).read_text(encoding="utf-8")
    assert completo.count("→ `G1/a.pdf`") == 5
    assert completo.startswith("# Conferência — acervo (versão completa)")
    assert REVIEW_FULL_FILENAME not in ARTIFACT_NAMES

    # Abaixo do teto, o completo some.
    conn.execute("DELETE FROM file WHERE relative_path LIKE 'G2/c%' AND relative_path != 'G2/c0.pdf'")
    conn.commit()
    generate_review_md(conn, config, "pt")
    assert not (tmp_path / "saida" / REVIEW_FULL_FILENAME).exists()


def test_review_completo_nao_entra_no_relatorio_de_mudancas(tmp_path, monkeypatch):
    monkeypatch.setattr(artifacts, "REVIEW_SECTION_LIMIT", 1)
    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/a.pdf", "G1", "A", range(1, 3))
    for n in range(3):
        _copia(conn, f"G2/c{n}.pdf", "A")
    conn.commit()

    mudados: list = []
    token = artifacts._changed_files.set(mudados)
    try:
        generate_review_md(conn, config, "pt")
    finally:
        artifacts._changed_files.reset(token)

    assert [p.name for p in mudados] == [REVIEW_FILENAME]


def test_code_span_seguro_e_cell_sem_quebra():
    assert _code("a.pdf") == "`a.pdf`"
    assert _code("a`b.pdf") == "``a`b.pdf``"
    assert _code("`x`") == "`` `x` ``"
    assert _code(" lado.pdf") == "`  lado.pdf `"
    assert _code("a\r\nb") == "`a b`"
    assert _cell("a\r\nb|c") == "a b\\|c"
    assert _cell("a\rb") == "a b"
