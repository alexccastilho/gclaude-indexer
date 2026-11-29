"""2.1.7: o texto inteiro dos documentos grandes em partes de leitura.

O conector do Google Drive devolveu menos de um quarto do texto de um PDF
de algumas centenas de páginas e nada de um PDF muito grande: sem as partes, o claude.ai não lia o
documento inteiro.
"""

from __future__ import annotations

import os
from dataclasses import replace

import pytest

from gclaude_indexer import reading_parts as rp
from gclaude_indexer.artifacts import generate_all_artifacts, generate_project_instructions_md
from gclaude_indexer.claude_package import ARTIFACT_NAMES
from gclaude_indexer.output_names import LEITURA_FOLDER, LEITURA_MAP_FILENAME

from tests.test_217_copias_no_indice import _copia, _projeto, _sha


def t(key, **kw):
    from gclaude_indexer.i18n import translate

    return translate("pt", key, **kw)


def _arquivo(conn, caminho: str, grupo: str, paginas: list[str | None], *, tabela=(), conteudo="X", size=1):
    """Um documento com `paginas` (texto inteiro de cada uma; `None` = sem
    texto) na `page` e na `fulltext`."""
    nome = caminho.rsplit("/", 1)[-1]
    conn.execute(
        "INSERT INTO file (relative_path, name, extension, size, sha256, group_key, page_count, status)"
        " VALUES (?, ?, 'pdf', ?, ?, ?, ?, 'extracted')",
        (caminho, nome, size, _sha(conteudo), grupo, len(paginas)),
    )
    file_id = conn.execute("SELECT id FROM file WHERE relative_path = ?", (caminho,)).fetchone()[0]
    primeiro = ultimo = None
    for numero, texto in enumerate(paginas, start=1):
        ref = f"f. {numero + 9}"
        conn.execute(
            "INSERT INTO page (file_id, number, reference, char_count, image_count, has_table, text)"
            " VALUES (?, ?, ?, ?, 0, ?, ?)",
            (file_id, numero, ref, len(texto or ""), int(numero in tabela), (texto or "")[:50]),
        )
        if texto:
            for i, trecho in enumerate(texto.split("\n\n")):
                cur = conn.execute(
                    "INSERT INTO fulltext (text, file_id, locator, line) VALUES (?, ?, ?, ?)",
                    (trecho, file_id, ref, i),
                )
                primeiro = primeiro or cur.lastrowid
                ultimo = cur.lastrowid
    conn.execute(
        "INSERT INTO fulltext_file (file_id, first_rowid, last_rowid) VALUES (?, ?, ?)",
        (file_id, primeiro, ultimo if ultimo is not None else (primeiro or 0) - 1),
    )
    return file_id


def _texto_da_pagina(n: int, tamanho: int) -> str:
    base = f"Página {n}. " + " ".join(f"palavra{n}_{i}" for i in range(tamanho // 12))
    return base[:tamanho]


def _partes(tmp_path) -> list:
    raiz = tmp_path / "saida" / LEITURA_FOLDER
    return sorted(raiz.rglob("*-parte-*.md"))


def test_documento_grande_vira_partes_com_marcadores_e_volta_inteiro(tmp_path):
    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    paginas = [_texto_da_pagina(n, 3_500) for n in range(1, 13)]
    paginas[3] = paginas[3] + "\n\n--- p. 99 (f. 1) --- falso marcador\n\n›já começa com o escape"
    _arquivo(conn, "G1/grande.pdf", "G1", paginas)
    conn.commit()

    entradas = rp.plan_entries(conn, config, "pt")

    ((entrada, textos),) = entradas
    assert entrada.kind == "parts" and len(textos) >= 4
    for texto in textos:
        assert len(texto) <= 10_000
        assert texto.startswith("> GClaude Indexer · Leitura por partes do projeto acervo\n")
        assert "Original: G1/grande.pdf" in texto
    assert "--- p. 1 (f. 10) ---" in textos[0]
    assert "›--- p. 99 (f. 1) --- falso marcador" in "".join(textos)
    assert "››já começa com o escape" in "".join(textos)
    volta = rp.reassemble(textos)
    for numero, original in enumerate(paginas, start=1):
        # As passagens da página se juntam com uma quebra de linha.
        assert volta[numero] == "\n".join(original.split("\n\n")), numero


def test_pagina_maior_que_a_parte_vai_em_pedacos_com_cont(tmp_path):
    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    paginas = [_texto_da_pagina(1, 25_000), _texto_da_pagina(2, 200)]
    _arquivo(conn, "G1/enorme.pdf", "G1", paginas, size=30 * 1024 * 1024)
    conn.commit()

    ((entrada, textos),) = rp.plan_entries(conn, config, "pt")

    assert len(textos) >= 3
    assert any("--- p. 1 (f. 10) (cont.) ---" in texto for texto in textos)
    assert all(len(texto) <= 10_000 for texto in textos)
    volta = rp.reassemble(textos)
    assert volta[1] == paginas[0] and volta[2] == paginas[1]


def test_marcas_sem_texto_tabela_e_paginas_iguais(tmp_path):
    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    rodape = "Para verificar as assinaturas, acesse o portal."
    paginas = [_texto_da_pagina(1, 4_000), None, rodape, rodape, rodape, _texto_da_pagina(6, 4_000),
               _texto_da_pagina(7, 4_000)]
    _arquivo(conn, "G1/misto.pdf", "G1", paginas, tabela=(6,))
    conn.commit()

    ((entrada, textos),) = rp.plan_entries(conn, config, "pt")

    junto = "".join(textos)
    assert "--- p. 2 (f. 11) ---\n[p. 2: sem texto extraído; ler no arquivo original]" in junto
    # 2.1.8: a primeira das páginas iguais vai inteira; as seguintes apontam para ela.
    assert "--- p. 3 (f. 12) ---\nPara verificar as assinaturas, acesse o portal.\n" in junto
    assert "--- p. 4–5 (f. 13–f. 14) --- [2 página(s) com o mesmo texto da p. 3, que está inteira acima]" in junto
    assert "[p. 6: tem tabela; conferir colunas e valores no original]" in junto
    assert entrada.no_text_pages == [2] and entrada.table_pages == [6]


def test_documento_pequeno_nao_gera_parte_e_legislacao_fica_fora(tmp_path):
    from gclaude_indexer import planalto

    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    _arquivo(conn, "G1/pequeno.pdf", "G1", [_texto_da_pagina(1, 500)])
    _arquivo(conn, "Leis/lei.pdf", "Leis", [_texto_da_pagina(n, 4_000) for n in range(1, 6)], conteudo="L")
    conn.execute(
        "INSERT INTO item (group_key, start_ref, end_ref, start_order, end_order, type, engine, confidence, files)"
        " VALUES ('Leis', 'f. 10', 'f. 14', 1, 5, 'LEI', ?, 'high', 'lei.pdf')",
        (planalto.ENGINE,),
    )
    conn.commit()

    assert rp.plan_entries(conn, config, "pt") == []


def test_sem_fulltext_desatualizado_e_sem_texto_entram_no_mapa_sem_partes(tmp_path):
    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    sem_ft = _arquivo(conn, "G1/sem-busca.pdf", "G1", [None] * 3, conteudo="A", size=30 * 1024 * 1024)
    conn.execute("DELETE FROM fulltext_file WHERE file_id = ?", (sem_ft,))
    velho = _arquivo(conn, "G1/velho.pdf", "G1", [_texto_da_pagina(n, 4_000) for n in range(1, 5)], conteudo="B")
    conn.execute("UPDATE fulltext SET locator = 'f. 999' WHERE file_id = ?", (velho,))
    _arquivo(conn, "G1/branco.pdf", "G1", [None] * 120, conteudo="C")
    conn.commit()

    tipos = {e.path: (e.kind, len(textos)) for e, textos in rp.plan_entries(conn, config, "pt")}

    assert tipos == {
        "G1/sem-busca.pdf": ("not_available", 0), "G1/velho.pdf": ("stale", 0), "G1/branco.pdf": ("no_text", 0),
    }


def test_nomes_seguros_e_estaveis():
    assert rp.slug("Ação Popular: nº 1/2025", 60) == "Acao-Popular-no-1-2025"
    assert rp.slug("CON", 60) == "CON_"
    assert rp.slug("lpt1", 60) == "lpt1_"
    assert rp.slug("???", 60) == "x"
    assert rp.path_hash("G1\\a.pdf") == rp.path_hash("G1/a.pdf")
    nome = rp.part_name("abc123", "G1/Ação.pdf", 2)
    assert nome.startswith("abc123-Acao-") and nome.endswith("-parte-002.md")
    assert rp.part_folder("TC 1/2025 - João") == f"TC-1-2025-Joao-{rp.short_hash('TC 1/2025 - João')}"


def test_geracao_grava_partes_e_mapa_e_limpa_o_que_sobrou(tmp_path):
    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    _arquivo(conn, "G1/grande.pdf", "G1", [_texto_da_pagina(n, 3_500) for n in range(1, 9)])
    _copia(conn, "G2/grande.pdf", "X")
    conn.commit()
    saida = tmp_path / "saida"
    sobra = saida / LEITURA_FOLDER / "G1-xxxxxx" / "aaaaaa-velho-bbbbbb-parte-001.md"
    sobra.parent.mkdir(parents=True)
    sobra.write_text("velho", encoding="utf-8")
    meu = saida / LEITURA_FOLDER / "G1-xxxxxx" / "anotacao.md"
    meu.write_text("do usuário", encoding="utf-8")

    escritos = generate_all_artifacts(conn, config, "pt")

    partes = _partes(tmp_path)
    assert partes and not sobra.exists() and meu.exists()
    mapa = (saida / LEITURA_MAP_FILENAME).read_text(encoding="utf-8")
    assert escritos["reading"] == saida / LEITURA_MAP_FILENAME
    assert "## G1\n\n- `G1/grande.pdf`, 8 página(s):" in mapa
    for parte in partes:
        assert parte.name in mapa
    assert "- `G2/grande.pdf`: cópia exata de `G1/grande.pdf`; leia as partes do original." in mapa
    instrucoes = (saida / "project_instructions.md").read_text(encoding="utf-8")
    assert "## Leitura completa dos documentos grandes" in instrucoes
    assert "`leitura.md`" in instrucoes
    # As partes não entram no relatório do que reenviar ao Projeto.
    evento = conn.execute(
        "SELECT message_params FROM event WHERE message_key = 'log.artifacts.changed'"
    ).fetchone()[0]
    assert "-parte-" not in evento and LEITURA_MAP_FILENAME in evento
    assert conn.execute("SELECT COUNT(*) FROM event WHERE message_key = 'log.reading.parts_written'").fetchone()[0] == 1
    assert LEITURA_MAP_FILENAME in ARTIFACT_NAMES

    # Segunda geração sem mudança: nada regravado.
    mtimes = {p: p.stat().st_mtime_ns for p in partes}
    generate_all_artifacts(conn, config, "pt")
    assert {p: p.stat().st_mtime_ns for p in _partes(tmp_path)} == mtimes
    assert conn.execute("SELECT COUNT(*) FROM event WHERE message_key = 'log.reading.parts_written'").fetchone()[0] == 1


def test_desligar_apaga_partes_e_mapa_e_tira_a_regra(tmp_path):
    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    _arquivo(conn, "G1/grande.pdf", "G1", [_texto_da_pagina(n, 3_500) for n in range(1, 9)])
    conn.commit()
    generate_all_artifacts(conn, config, "pt")
    assert _partes(tmp_path)

    desligado = replace(config, reading_parts=False)
    generate_all_artifacts(conn, desligado, "pt")

    saida = tmp_path / "saida"
    assert not _partes(tmp_path)
    assert not (saida / LEITURA_FOLDER).exists() and not (saida / LEITURA_MAP_FILENAME).exists()
    assert "Leitura completa" not in (saida / "project_instructions.md").read_text(encoding="utf-8")


def test_acervo_sem_documento_grande_nao_tem_mapa_nem_regra(tmp_path):
    config, conn = _projeto(tmp_path)
    _arquivo(conn, "G1/pequeno.pdf", "G1", [_texto_da_pagina(1, 500)])
    conn.commit()

    escritos = generate_all_artifacts(conn, config, "pt")

    assert "reading" not in escritos
    assert not (tmp_path / "saida" / LEITURA_MAP_FILENAME).exists()
    assert "Leitura completa" not in (tmp_path / "saida" / "project_instructions.md").read_text(encoding="utf-8")


def test_instrucoes_fora_da_geracao_seguem_o_mapa_na_pasta(tmp_path):
    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    _arquivo(conn, "G1/grande.pdf", "G1", [_texto_da_pagina(n, 3_500) for n in range(1, 9)])
    conn.commit()
    generate_all_artifacts(conn, config, "pt")

    generate_project_instructions_md(conn, config, "pt")

    assert "## Leitura completa" in (tmp_path / "saida" / "project_instructions.md").read_text(encoding="utf-8")


@pytest.mark.skipif(os.name != "nt", reason="junção é do Windows")
def test_limpeza_nao_segue_juncao(tmp_path):
    import subprocess

    fora = tmp_path / "fora"
    fora.mkdir()
    vitima = fora / "aaaaaa-x-bbbbbb-parte-001.md"
    vitima.write_text("não apagar", encoding="utf-8")
    raiz = tmp_path / "saida" / LEITURA_FOLDER
    raiz.mkdir(parents=True)
    subprocess.run(["cmd", "/c", "mklink", "/J", str(raiz / "G1-junc"), str(fora)], check=True, capture_output=True)

    rp.clean_parts(tmp_path / "saida", set())
    rp.remove_reading(tmp_path / "saida")

    assert vitima.exists()


def test_remover_partes_de_um_documento(tmp_path):
    raiz = tmp_path / "saida" / LEITURA_FOLDER / "G1-abcdef"
    raiz.mkdir(parents=True)
    alvo = raiz / f"p-a-{rp.path_hash('G1/a.pdf')}-parte-001.md"
    outro = raiz / f"p-b-{rp.path_hash('G1/b.pdf')}-parte-001.md"
    for arquivo in (alvo, outro):
        arquivo.write_text("x", encoding="utf-8")

    assert rp.remove_parts_of(tmp_path / "saida", ["G1\\a.pdf"]) == 1

    assert not alvo.exists() and outro.exists()
