"""2.1.7: as cópias exatas (`duplicate`) aparecem no índice do grupo delas.

Até a 2.1.6 a cópia só aparecia como "duplicate: N" no `review.md`. O
claude.ai procurava no índice do grupo um arquivo que estava ali como cópia,
não achava, e dizia que ele estava "fora do índice"; um grupo formado só de
cópias nem ganhava índice.
"""

from __future__ import annotations

import hashlib
from dataclasses import replace

from gclaude_indexer.artifacts import copies_by_group, generate_index_md, project_instructions_sections
from gclaude_indexer.config import ProjectConfig
from gclaude_indexer.output_names import INDEX_FILENAME, group_index_filename

from tests.test_phase17 import _conn


def _projeto(tmp_path, **extra):
    origem = tmp_path / "origem"
    origem.mkdir()
    saida = tmp_path / "saida"
    saida.mkdir()
    config = ProjectConfig(
        name="acervo", source_folder=str(origem), output_folder=str(saida),
        group_mode="subfolder", extensions=["pdf"], **extra,
    )
    return config, _conn(saida)


def _sha(texto: str) -> str:
    return hashlib.sha256(texto.encode()).hexdigest()


def _documento(conn, caminho: str, grupo: str, conteudo: str, folhas: range, status="extracted"):
    nome = caminho.rsplit("/", 1)[-1]
    conn.execute(
        "INSERT INTO file (relative_path, name, extension, size, sha256, group_key, page_count, status)"
        " VALUES (?, ?, 'pdf', 1, ?, ?, ?, ?)",
        (caminho, nome, _sha(conteudo), grupo, len(folhas), status),
    )
    file_id = conn.execute("SELECT id FROM file WHERE relative_path = ?", (caminho,)).fetchone()[0]
    for numero, folha in enumerate(folhas, start=1):
        conn.execute(
            "INSERT INTO page (file_id, number, reference, char_count, image_count, has_table, text)"
            " VALUES (?, ?, ?, 1, 0, 0, 'x')",
            (file_id, numero, f"f. {folha}"),
        )
    if folhas:
        conn.execute(
            "INSERT INTO item (group_key, start_ref, end_ref, start_order, end_order, type, engine, confidence, files)"
            " VALUES (?, ?, ?, ?, ?, 'OFÍCIO', 'rules', 'high', ?)",
            (grupo, f"f. {folhas[0]}", f"f. {folhas[-1]}", folhas[0], folhas[-1], nome),
        )


def _copia(conn, caminho: str, conteudo: str):
    nome = caminho.rsplit("/", 1)[-1]
    conn.execute(
        "INSERT INTO file (relative_path, name, extension, size, sha256, status)"
        " VALUES (?, ?, 'pdf', 1, ?, 'duplicate')",
        (caminho, nome, _sha(conteudo)),
    )


def test_copia_em_outro_grupo_aparece_no_indice_do_grupo_dela(tmp_path):
    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/a.pdf", "G1", "A", range(1, 4))
    _documento(conn, "G1/b.pdf", "G1", "B", range(4, 9))
    _documento(conn, "G2/c.pdf", "G2", "C", range(1, 3))
    _copia(conn, "G2/copia-de-b.pdf", "B")
    conn.commit()

    generate_index_md(conn, config, "pt")

    saida = tmp_path / "saida"
    g2 = (saida / group_index_filename("G2")).read_text(encoding="utf-8")
    assert "## Cópias de documentos indexados em outro lugar" in g2
    assert "| G2/copia-de-b.pdf | G1/b.pdf | G1 | f. 4 – f. 8 | extracted |" in g2
    # A tabela de peças vem antes e não muda.
    assert g2.index("| Intervalo |") < g2.index("## Cópias")
    g1 = (saida / group_index_filename("G1")).read_text(encoding="utf-8")
    assert "Cópias" not in g1
    resumo = (saida / INDEX_FILENAME).read_text(encoding="utf-8")
    assert "1 cópia(s) de documentos indexados em outro lugar, listadas no fim de `index-G2.md`" in resumo


def test_grupo_so_de_copias_ganha_indice(tmp_path):
    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/a.pdf", "G1", "A", range(1, 4))
    _copia(conn, "Copias/a.pdf", "A")
    _copia(conn, "Copias/a-de-novo.pdf", "A")
    conn.commit()

    caminhos = generate_index_md(conn, config, "pt")

    arquivo = tmp_path / "saida" / group_index_filename("Copias")
    assert arquivo in caminhos
    texto = arquivo.read_text(encoding="utf-8")
    assert texto.startswith("# Índice — Copias\n\n## Cópias de documentos indexados em outro lugar")
    assert "| Copias/a.pdf | G1/a.pdf | G1 | f. 1 – f. 3 | extracted |" in texto
    assert "| Intervalo |" not in texto
    resumo = (tmp_path / "saida" / INDEX_FILENAME).read_text(encoding="utf-8")
    assert "- **Copias** — 2 cópia(s) de documentos indexados em outro lugar, sem documento próprio" in resumo
    # E a geração seguinte não apaga o índice do grupo como se ele tivesse sumido.
    generate_index_md(conn, config, "pt")
    assert arquivo.exists()


def test_copia_sem_original_diz_que_espera_a_proxima_atualizacao(tmp_path):
    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/a.pdf", "G1", "A", range(1, 4))
    _copia(conn, "G1/orfa.pdf", "conteudo-que-nao-esta-no-indice")
    conn.commit()

    generate_index_md(conn, config, "pt")

    texto = (tmp_path / "saida" / group_index_filename("G1")).read_text(encoding="utf-8")
    assert "| G1/orfa.pdf | (o original saiu; a cópia entra na próxima atualização) | — | — | — |" in texto


def test_original_ignorado_aparece_com_o_status(tmp_path):
    """Original que a conversão recusou depois (`skipped`): a cópia não fica
    sem original, e o status diz por que o documento não está no índice."""
    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/a.pdf", "G1", "A", range(1, 4))
    _documento(conn, "G1/b.pdf", "G1", "B", range(0), status="skipped")
    _copia(conn, "G2/b.pdf", "B")
    conn.commit()

    entradas = copies_by_group(conn, config)["G2"]

    assert [(e.original, e.original_status, e.sheets) for e in entradas] == [("G1/b.pdf", "skipped", "—")]


def test_original_no_indice_vence_o_ignorado(tmp_path):
    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/a.pdf", "G1", "B", range(0), status="skipped")
    _documento(conn, "G1/z.pdf", "G1", "B", range(1, 3))
    _copia(conn, "G2/b.pdf", "B")
    conn.commit()

    (entrada,) = copies_by_group(conn, config)["G2"]

    assert (entrada.original, entrada.original_status) == ("G1/z.pdf", "extracted")


def test_copias_sem_grupo_ficam_no_sumario(tmp_path):
    """`name_pattern` que não casa com o nome da cópia: sem grupo, ela vai
    para uma seção do `index.md`."""
    config, conn = _projeto(tmp_path)
    config = replace(config, group_mode="name_pattern", group_pattern=r"^(P\d+)")
    _documento(conn, "P1-a.pdf", "P1", "A", range(1, 3))
    _copia(conn, "solto.pdf", "A")
    conn.commit()

    generate_index_md(conn, config, "pt")

    resumo = (tmp_path / "saida" / INDEX_FILENAME).read_text(encoding="utf-8")
    assert "## Cópias sem grupo" in resumo
    assert "| solto.pdf | P1-a.pdf | P1 | f. 1 – f. 2 | extracted |" in resumo


def test_regra_das_copias_nas_instrucoes_so_quando_ha_copias(tmp_path):
    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/a.pdf", "G1", "A", range(1, 3))
    conn.commit()
    assert not any("Cópias:" in linha for linha in project_instructions_sections(conn, config, "pt"))

    _copia(conn, "G2/a.pdf", "A")
    conn.commit()
    linhas = project_instructions_sections(conn, config, "pt")
    regra = next(linha for linha in linhas if linha.startswith("Cópias:"))
    assert "1 arquivo(s)" in regra
    assert "nunca diga que ele falta" in regra


def test_os_tres_idiomas_tem_os_textos_das_copias():
    from gclaude_indexer.i18n import translate

    for idioma in ("pt", "en", "es"):
        for chave in (
            "artifact.copies.section_title", "artifact.copies.section_intro", "artifact.copies.no_original",
            "artifact.index.summary_copies_row", "artifact.index.summary_row_copies_only",
            "artifact.project_instructions.copies_rule",
        ):
            texto = translate(idioma, chave, count=2, file="x.md", group="G", path="p", prefix="")
            assert texto and "{" not in texto, (idioma, chave)


def test_grupo_so_de_atos_e_copias(tmp_path):
    """Grupo cujas peças são todas do Planalto e que tem cópias: o índice do
    grupo existe só com a seção de cópias."""
    from gclaude_indexer import planalto

    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/a.pdf", "G1", "A", range(1, 3))
    _documento(conn, "Leis/l1.htm", "Leis", "L", range(1, 2))
    conn.execute("UPDATE item SET engine = ? WHERE group_key = 'Leis'", (planalto.ENGINE,))
    _copia(conn, "Leis/a.pdf", "A")
    conn.commit()

    generate_index_md(conn, config, "pt")

    texto = (tmp_path / "saida" / group_index_filename("Leis")).read_text(encoding="utf-8")
    assert "| Leis/a.pdf | G1/a.pdf | G1 |" in texto
    resumo = (tmp_path / "saida" / INDEX_FILENAME).read_text(encoding="utf-8")
    assert "listadas no fim de `index-Leis.md`" in resumo


def test_acervo_sem_pecas_com_copias_tem_sumario(tmp_path):
    config, conn = _projeto(tmp_path)
    _documento(conn, "G1/a.pdf", "G1", "A", range(0), status="skipped")
    _copia(conn, "G2/a.pdf", "A")
    conn.commit()

    generate_index_md(conn, config, "pt")

    resumo = (tmp_path / "saida" / INDEX_FILENAME).read_text(encoding="utf-8")
    assert "## Índice por grupo" in resumo
    assert "- **G2** — 1 cópia(s)" in resumo
