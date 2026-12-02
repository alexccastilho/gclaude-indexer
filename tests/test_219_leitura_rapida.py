"""2.1.9: a leitura por partes não relê a busca inteira.

`file_id` é coluna UNINDEXED da `fulltext`: achar o texto de um arquivo sem
a faixa de rowids (`fulltext_file.first_rowid` NULL, de um índice anterior à
1.5.9) lê a tabela inteira. A geração fazia isso uma vez por arquivo sem
faixa, e lia o texto de todos os arquivos só para contar os caracteres.
"""

from __future__ import annotations

import pytest

from gclaude_indexer import fulltext
from gclaude_indexer import reading_parts as rp
from gclaude_indexer.artifacts import generate_all_artifacts
from gclaude_indexer.db import init_schema
from gclaude_indexer.run_control import OperationCancelled

from tests.test_217_copias_no_indice import _projeto, _sha
from tests.test_217_leitura_por_partes import _arquivo, _partes, _texto_da_pagina


def _sem_faixa(conn, *file_ids: int) -> None:
    conn.executemany(
        "UPDATE fulltext_file SET first_rowid = NULL, last_rowid = NULL WHERE file_id = ?",
        [(file_id,) for file_id in file_ids],
    )


def _entrelacados(conn, grupo: str, paginas_a: list[str], paginas_b: list[str]) -> tuple[int, int]:
    """Dois documentos cujos trechos se alternam na `fulltext`, sem faixa."""
    ids = []
    for nome, paginas in (("a.pdf", paginas_a), ("b.pdf", paginas_b)):
        caminho = f"{grupo}/{nome}"
        conn.execute(
            "INSERT INTO file (relative_path, name, extension, size, sha256, group_key, page_count, status)"
            " VALUES (?, ?, 'pdf', 1, ?, ?, ?, 'extracted')",
            (caminho, nome, _sha(caminho), grupo, len(paginas)),
        )
        file_id = conn.execute("SELECT id FROM file WHERE relative_path = ?", (caminho,)).fetchone()[0]
        for numero, texto in enumerate(paginas, start=1):
            conn.execute(
                "INSERT INTO page (file_id, number, reference, char_count, image_count, has_table, text)"
                " VALUES (?, ?, ?, ?, 0, 0, ?)",
                (file_id, numero, f"f. {numero}", len(texto), texto[:50]),
            )
        conn.execute("INSERT INTO fulltext_file (file_id, first_rowid, last_rowid) VALUES (?, NULL, NULL)", (file_id,))
        ids.append(file_id)
    for numero in range(1, max(len(paginas_a), len(paginas_b)) + 1):
        for file_id, paginas in zip(ids, (paginas_a, paginas_b)):
            if numero <= len(paginas):
                conn.execute(
                    "INSERT INTO fulltext (text, file_id, locator, line) VALUES (?, ?, ?, 0)",
                    (paginas[numero - 1], file_id, f"f. {numero}"),
                )
    return ids[0], ids[1]


def _plano(conn, config):
    return [(entrada, textos) for entrada, textos in rp.plan_entries(conn, config, "pt")]


class _Consultas:
    """As consultas feitas na conexão enquanto o bloco roda."""

    def __init__(self, conn):
        self.conn = conn
        self.sql: list[str] = []

    def __enter__(self):
        self.conn.set_trace_callback(self.sql.append)
        return self

    def __exit__(self, *exc):
        self.conn.set_trace_callback(None)

    def contendo(self, trecho: str) -> list[str]:
        return [sql for sql in self.sql if trecho in " ".join(sql.split())]


def _acervo(tmp_path):
    config, conn = _projeto(tmp_path, reading_part_chars=10_000)
    grande = _arquivo(conn, "G1/grande.pdf", "G1", [_texto_da_pagina(n, 3_500) for n in range(1, 9)])
    pequeno = _arquivo(conn, "G1/pequeno.pdf", "G1", [_texto_da_pagina(1, 300)])
    antigo = _arquivo(conn, "G2/antigo.pdf", "G2", [_texto_da_pagina(n, 3_500) for n in range(1, 7)])
    vazio = _arquivo(conn, "G2/vazio.pdf", "G2", [None, None])
    a, b = _entrelacados(
        conn, "G3",
        [_texto_da_pagina(n, 3_500) for n in range(1, 6)],
        [_texto_da_pagina(n, 400) for n in range(1, 4)],
    )
    conn.commit()
    return config, conn, {"grande": grande, "pequeno": pequeno, "antigo": antigo, "vazio": vazio, "a": a, "b": b}


def test_plano_igual_com_e_sem_faixa_e_uma_leitura_inteira_no_maximo(tmp_path):
    config, conn, ids = _acervo(tmp_path)
    esperado = _plano(conn, config)
    assert [e.path for e, _ in esperado] == ["G1/grande.pdf", "G2/antigo.pdf", "G3/a.pdf"]
    assert all(e.kind == "parts" for e, _ in esperado)

    conn.execute("UPDATE fulltext_file SET text_chars = NULL")
    _sem_faixa(conn, ids["grande"], ids["pequeno"], ids["antigo"], ids["vazio"])
    conn.commit()

    with _Consultas(conn) as consultas:
        obtido = _plano(conn, config)

    assert obtido == esperado
    inteiras = [sql for sql in consultas.contendo("FROM fulltext WHERE") if "rowid BETWEEN" not in sql]
    assert len(inteiras) <= 1, inteiras


def test_faixas_preenchidas_so_quando_os_trechos_sao_seguidos(tmp_path):
    config, conn, ids = _acervo(tmp_path)
    esperado = _plano(conn, config)
    faixas = dict(
        (row[0], (row[1], row[2])) for row in conn.execute("SELECT file_id, first_rowid, last_rowid FROM fulltext_file")
    )
    _sem_faixa(conn, ids["grande"], ids["antigo"], ids["vazio"])
    conn.commit()

    with _Consultas(conn) as consultas:
        preenchidos = fulltext.backfill_ranges(conn)

    assert preenchidos == 3
    assert len([sql for sql in consultas.contendo("FROM fulltext") if "fulltext_file" not in sql]) == 1
    depois = dict(
        (row[0], (row[1], row[2])) for row in conn.execute("SELECT file_id, first_rowid, last_rowid FROM fulltext_file")
    )
    assert depois[ids["grande"]] == faixas[ids["grande"]]
    assert depois[ids["antigo"]] == faixas[ids["antigo"]]
    # Sem trecho nenhum: faixa vazia, como a de um arquivo indexado sem texto.
    primeiro, ultimo = depois[ids["vazio"]]
    assert primeiro is not None and ultimo < primeiro
    # Entrelaçados: a faixa de um cobriria trechos do outro; ficam como estavam.
    assert depois[ids["a"]] == (None, None) and depois[ids["b"]] == (None, None)
    assert fulltext.backfill_ranges(conn) == 0
    assert _plano(conn, config) == esperado


def test_remover_arquivo_com_faixa_preenchida_nao_apaga_o_texto_de_outro(tmp_path):
    config, conn, ids = _acervo(tmp_path)
    _sem_faixa(conn, ids["grande"], ids["antigo"])
    conn.commit()
    fulltext.backfill_ranges(conn)
    antes = conn.execute("SELECT COUNT(*) FROM fulltext WHERE file_id != ?", (ids["antigo"],)).fetchone()[0]

    fulltext.remove_file(conn, ids["antigo"])
    fulltext.remove_file(conn, ids["a"])
    conn.commit()

    assert conn.execute("SELECT COUNT(*) FROM fulltext WHERE file_id = ?", (ids["antigo"],)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM fulltext WHERE file_id = ?", (ids["a"],)).fetchone()[0] == 0
    restantes = conn.execute("SELECT COUNT(*) FROM fulltext").fetchone()[0]
    assert restantes == antes - 5
    assert conn.execute("SELECT COUNT(*) FROM fulltext WHERE file_id = ?", (ids["b"],)).fetchone()[0] == 3


def test_segunda_geracao_nao_le_o_texto_de_quem_nao_tem_partes(tmp_path):
    config, conn, ids = _acervo(tmp_path)
    esperado = _plano(conn, config)
    conn.commit()
    guardado = dict(conn.execute("SELECT file_id, text_chars FROM fulltext_file"))
    assert guardado[ids["pequeno"]] == len(_texto_da_pagina(1, 300)) and guardado[ids["vazio"]] == 0
    assert guardado[ids["b"]] == sum(len(_texto_da_pagina(n, 400)) for n in range(1, 4))

    with _Consultas(conn) as consultas:
        obtido = _plano(conn, config)

    assert obtido == esperado
    lidas = consultas.contendo("FROM fulltext WHERE")
    # Só os três documentos com partes: dois pela faixa, um (entrelaçado) pela leitura inteira.
    assert len(lidas) == 3, lidas
    assert not consultas.contendo("COUNT(*) FROM page WHERE file_id")


def test_arquivo_indexado_de_novo_tem_o_tamanho_contado_de_novo(tmp_path):
    config, conn, ids = _acervo(tmp_path)
    _plano(conn, config)
    conn.commit()
    row = conn.execute("SELECT * FROM file WHERE id = ?", (ids["pequeno"],)).fetchone()
    novas = [fulltext.Passage(_texto_da_pagina(1, 12_000), "f. 10", 0)]

    fulltext._store_passages(conn, row, novas)
    conn.commit()

    assert conn.execute(
        "SELECT text_chars FROM fulltext_file WHERE file_id = ?", (ids["pequeno"],)
    ).fetchone()[0] is None
    caminhos = [e.path for e, _ in _plano(conn, config)]
    assert "G1/pequeno.pdf" in caminhos


def test_parar_interrompe_o_plano_das_partes(tmp_path):
    config, conn, _ids = _acervo(tmp_path)

    with pytest.raises(OperationCancelled):
        rp.plan_entries(conn, config, "pt", should_stop=lambda: True)


def test_geracao_inteira_igual_com_faixas_antigas_e_avisa_do_preenchimento(tmp_path):
    config, conn, ids = _acervo(tmp_path)
    generate_all_artifacts(conn, config, "pt")
    saida = tmp_path / "saida"
    antes = {p.relative_to(saida).as_posix(): p.read_bytes() for p in _partes(tmp_path)}
    mapa = (saida / "leitura.md").read_bytes()
    assert antes
    avisos = "SELECT COUNT(*) FROM event WHERE message_key = 'log.fulltext.ranges_backfilled'"
    avisos_antes = conn.execute(avisos).fetchone()[0]

    conn.execute("UPDATE fulltext_file SET text_chars = NULL")
    _sem_faixa(conn, ids["grande"], ids["antigo"], ids["pequeno"])
    conn.commit()
    generate_all_artifacts(conn, config, "pt")

    assert {p.relative_to(saida).as_posix(): p.read_bytes() for p in _partes(tmp_path)} == antes
    assert (saida / "leitura.md").read_bytes() == mapa
    assert conn.execute(
        "SELECT COUNT(*) FROM fulltext_file WHERE first_rowid IS NULL AND file_id IN (?, ?, ?)",
        (ids["grande"], ids["antigo"], ids["pequeno"]),
    ).fetchone()[0] == 0
    assert conn.execute(avisos).fetchone()[0] == avisos_antes + 1
    # Nada mais a preencher: a geração seguinte não avisa de novo.
    generate_all_artifacts(conn, config, "pt")
    assert conn.execute(avisos).fetchone()[0] == avisos_antes + 1


def test_banco_antigo_ganha_a_coluna_do_tamanho(tmp_path):
    config, conn, _ids = _acervo(tmp_path)
    faixas = [tuple(row) for row in conn.execute("SELECT file_id, first_rowid, last_rowid FROM fulltext_file")]
    conn.execute("DROP TABLE fulltext_file")
    conn.execute("CREATE TABLE fulltext_file (file_id INTEGER PRIMARY KEY, first_rowid INTEGER, last_rowid INTEGER)")
    conn.executemany("INSERT INTO fulltext_file (file_id, first_rowid, last_rowid) VALUES (?, ?, ?)", faixas)
    conn.commit()

    init_schema(conn)
    init_schema(conn)

    colunas = {row[1] for row in conn.execute("PRAGMA table_info(fulltext_file)")}
    assert "text_chars" in colunas
    assert [e.path for e, _ in _plano(conn, config)] == ["G1/grande.pdf", "G2/antigo.pdf", "G3/a.pdf"]
