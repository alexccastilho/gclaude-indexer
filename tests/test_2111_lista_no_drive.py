"""2.1.11: a lista de projetos acompanha o Google Drive sozinha, e um projeto
cuja pasta mudou de caminho é reencontrado em vez de dar erro 500.

O caso real: num computador o "Meu Drive" deixou de ser `H:\\Meu Drive` e
passou a ser espelhado numa pasta local; a entrada da lista ficou apontando
para um caminho que não existe, a tela do projeto respondeu 500 e o projeto
acabou excluído da lista e refeito do zero. No outro computador ele seguia
aparecendo. As duas listas eram por máquina."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from gclaude_indexer import catalog, drive_catalog, paths, sync, workdir
from gclaude_indexer.config import load_config
from gclaude_indexer.project import create_project
from gclaude_indexer.web.app import app

HEADERS = {"Origin": "http://testserver", "HX-Request": "true"}


def _criar(saida: Path, nome: str = "Acervo", origem: Path | None = None) -> Path:
    origem = origem or saida.parent / f"{saida.name}-origem"
    origem.mkdir(parents=True, exist_ok=True)
    config = load_config({
        "name": nome, "source_folder": str(origem), "output_folder": str(saida), "extensions": ["pdf"],
    })
    conn, _ = create_project(config)
    conn.close()
    return saida


@pytest.fixture
def drive(tmp_path, monkeypatch):
    """Um "Meu Drive" de mentira, visto pelos dois computadores."""
    raiz = tmp_path / "Meu Drive"
    raiz.mkdir()
    monkeypatch.delenv(drive_catalog.SWITCH_ENV, raising=False)
    monkeypatch.setattr(drive_catalog, "my_drive_folders", lambda: [raiz])
    return raiz


@pytest.fixture
def maquinas(tmp_path, monkeypatch):
    """Troca de computador: cada um com a sua pasta local (a lista, o
    registro de sincronização e a pasta de trabalho são por máquina)."""
    def usar(nome: str) -> Path:
        pasta = tmp_path / f"local-{nome}"
        pasta.mkdir(exist_ok=True)
        monkeypatch.setenv(paths.LOCAL_FOLDER_ENV, str(pasta))
        monkeypatch.setenv(workdir.WORK_FOLDER_ENV, str(pasta / "work"))
        return pasta

    return usar


def _pastas_da_lista() -> set[str]:
    return {paths.folder_key(e.output_folder) for e in catalog.list_projects()}


def _lista_do_drive(raiz: Path) -> dict:
    return json.loads((raiz / drive_catalog.CATALOG_FOLDER_NAME / drive_catalog.CATALOG_FILE_NAME).read_text("utf-8"))


# --- desligado ----------------------------------------------------------------


def test_desligado_pela_variavel_nada_e_lido_nem_gravado(tmp_path, monkeypatch):
    raiz = tmp_path / "Meu Drive"
    raiz.mkdir()
    monkeypatch.setattr(drive_catalog, "my_drive_folders", lambda: [raiz])
    monkeypatch.setenv(drive_catalog.SWITCH_ENV, "off")
    catalog.register_project("Acervo", str(_criar(raiz / "Saidas" / "Acervo")))

    assert drive_catalog.synchronize() is False
    assert not (raiz / drive_catalog.CATALOG_FOLDER_NAME).exists()


def test_a_suite_roda_com_a_lista_no_drive_desligada():
    assert drive_catalog.enabled() is False


# --- o que aparece num computador aparece no outro -----------------------------


def test_projeto_registrado_num_computador_aparece_no_outro(drive, maquinas):
    saida = _criar(drive / "GClaude Indexer Files" / "Acervo")
    maquinas("trabalho")
    catalog.register_project("Acervo", str(saida))
    drive_catalog.synchronize()

    gravado = _lista_do_drive(drive)
    assert [p["folder"] for p in gravado["projects"]] == ["GClaude Indexer Files/Acervo"]

    maquinas("casa")
    assert catalog.list_projects() == []
    assert drive_catalog.synchronize() is True
    assert _pastas_da_lista() == {paths.folder_key(saida)}
    assert catalog.list_projects()[0].name == "Acervo"
    # Segunda passada: nada novo, nada regravado.
    assert drive_catalog.synchronize() is False
    assert len(catalog.list_projects()) == 1


def test_projeto_fora_do_drive_fica_so_na_lista_local(drive, maquinas, tmp_path):
    maquinas("trabalho")
    catalog.register_project("Local", str(_criar(tmp_path / "disco" / "Local")))
    drive_catalog.synchronize()

    arquivo = drive / drive_catalog.CATALOG_FOLDER_NAME / drive_catalog.CATALOG_FILE_NAME
    assert not arquivo.exists() or _lista_do_drive(drive)["projects"] == []
    assert len(catalog.list_projects()) == 1


def test_pasta_que_ainda_nao_sincronizou_nao_entra_na_lista(drive, maquinas):
    saida = _criar(drive / "Acervo")
    maquinas("trabalho")
    catalog.register_project("Acervo", str(saida))
    drive_catalog.synchronize()
    guardada = saida.with_name("Acervo-ainda-subindo")
    saida.rename(guardada)

    maquinas("casa")
    assert drive_catalog.synchronize() is False
    assert catalog.list_projects() == []

    guardada.rename(saida)  # o Drive terminou de baixar
    assert drive_catalog.synchronize() is True
    assert len(catalog.list_projects()) == 1


def test_lista_do_drive_ilegivel_nao_e_sobrescrita(drive, maquinas):
    maquinas("trabalho")
    catalog.register_project("Acervo", str(_criar(drive / "Acervo")))
    pasta = drive / drive_catalog.CATALOG_FOLDER_NAME
    pasta.mkdir()
    (pasta / drive_catalog.CATALOG_FILE_NAME).write_text("{ pela metade", encoding="utf-8")

    drive_catalog.synchronize()

    assert (pasta / drive_catalog.CATALOG_FILE_NAME).read_text("utf-8") == "{ pela metade"
    assert len(catalog.list_projects()) == 1


# --- exclusão -----------------------------------------------------------------


def test_exclusao_num_computador_tira_da_lista_do_outro(drive, maquinas):
    saida = _criar(drive / "Acervo")
    maquinas("trabalho")
    catalog.register_project("Acervo", str(saida))
    drive_catalog.synchronize()
    maquinas("casa")
    drive_catalog.synchronize()
    assert len(catalog.list_projects()) == 1

    maquinas("trabalho")
    entrada = catalog.list_projects()[0]
    drive_catalog.mark_removed(entrada.output_folder)
    catalog.remove_project(entrada.id)
    drive_catalog.synchronize()
    assert catalog.list_projects() == []

    maquinas("casa")
    assert drive_catalog.synchronize() is True
    assert catalog.list_projects() == []
    assert (saida / paths.PROJECT_DB_NAME).is_file()  # só a lista; a pasta fica


def test_registrar_de_novo_desfaz_a_marca_de_exclusao(drive, maquinas):
    saida = _criar(drive / "Acervo")
    maquinas("trabalho")
    entrada = catalog.register_project("Acervo", str(saida))
    drive_catalog.synchronize()
    drive_catalog.mark_removed(entrada.output_folder)
    catalog.remove_project(entrada.id)

    maquinas("casa")
    drive_catalog.synchronize()
    assert catalog.list_projects() == []
    catalog.register_project("Acervo", str(saida))  # "Abrir projeto existente"
    drive_catalog.mark_registered(str(saida))
    drive_catalog.synchronize()
    assert _lista_do_drive(drive)["removed"] == []

    maquinas("trabalho")
    assert drive_catalog.synchronize() is True
    assert len(catalog.list_projects()) == 1


def test_marca_de_exclusao_nao_tira_projeto_em_uso(drive, maquinas, monkeypatch):
    saida = _criar(drive / "Acervo")
    maquinas("casa")
    catalog.register_project("Acervo", str(saida))
    drive_catalog.synchronize()
    drive_catalog.mark_removed(str(saida))  # como se o outro computador tivesse excluído

    monkeypatch.setattr(drive_catalog, "_in_use", lambda entry: True)
    drive_catalog.synchronize()
    assert len(catalog.list_projects()) == 1

    monkeypatch.setattr(drive_catalog, "_in_use", lambda entry: False)
    drive_catalog.synchronize()
    assert catalog.list_projects() == []


def test_sem_marca_de_exclusao_nada_sai_da_lista(drive, maquinas):
    """A lista do Drive voltou a uma versão antiga (conflito de sincronização):
    o projeto que ela não cita continua na lista e é publicado de novo."""
    saida = _criar(drive / "Acervo")
    maquinas("casa")
    catalog.register_project("Acervo", str(saida))
    drive_catalog.synchronize()
    arquivo = drive / drive_catalog.CATALOG_FOLDER_NAME / drive_catalog.CATALOG_FILE_NAME
    arquivo.write_text(json.dumps({"version": 1, "projects": [], "removed": []}), encoding="utf-8")

    drive_catalog.synchronize()

    assert len(catalog.list_projects()) == 1
    assert [p["folder"] for p in _lista_do_drive(drive)["projects"]] == ["Acervo"]


# --- a pasta mudou de caminho ---------------------------------------------------


def test_meu_drive_que_mudou_de_lugar_e_reencontrado(tmp_path, maquinas, monkeypatch):
    """`H:\\Meu Drive\\...` virou `C:\\Users\\...\\Meu Drive (conta)\\...`: a
    entrada é corrigida no lugar, com o mesmo id, e o que a máquina guarda
    pela pasta (sincronização, pasta de trabalho) acompanha."""
    maquinas("casa")
    antigo = tmp_path / "unidade" / "Meu Drive"
    saida = _criar(antigo / "GClaude Indexer Files" / "Acervo")
    entrada = catalog.register_project("Acervo", str(saida))
    sync.mark_synced(saida)
    trabalho_antigo = workdir.ensure_work_folder(saida)
    (trabalho_antigo / "marcador.txt").write_text("ocr feito", encoding="utf-8")

    novo = tmp_path / "usuario" / "Meu Drive (conta)"
    novo.parent.mkdir()
    shutil.move(str(antigo), str(novo))
    monkeypatch.delenv(drive_catalog.SWITCH_ENV, raising=False)
    monkeypatch.setattr(drive_catalog, "my_drive_folders", lambda: [novo])

    assert drive_catalog.synchronize() is True

    achada = catalog.find_project(entrada.id)
    nova_saida = novo / "GClaude Indexer Files" / "Acervo"
    assert paths.folder_key(achada.output_folder) == paths.folder_key(nova_saida)
    assert len(catalog.list_projects()) == 1
    assert (workdir.work_folder(nova_saida) / "marcador.txt").read_text("utf-8") == "ocr feito"
    assert sync.check_sync(nova_saida).ok


def test_dois_candidatos_com_o_mesmo_caminho_nao_sao_adivinhados(tmp_path, maquinas, monkeypatch):
    maquinas("casa")
    antigo = tmp_path / "unidade" / "Meu Drive"
    saida = _criar(antigo / "Acervo")
    entrada = catalog.register_project("Acervo", str(saida))
    conta_a, conta_b = tmp_path / "Meu Drive (a)", tmp_path / "Meu Drive (b)"
    shutil.copytree(antigo, conta_a)
    shutil.move(str(antigo), str(conta_b))
    monkeypatch.delenv(drive_catalog.SWITCH_ENV, raising=False)
    monkeypatch.setattr(drive_catalog, "my_drive_folders", lambda: [conta_a, conta_b])

    drive_catalog.synchronize()

    # A entrada antiga fica como está; as duas pastas não viram o projeto
    # dela por adivinhação.
    assert paths.folder_key(catalog.find_project(entrada.id).output_folder) == paths.folder_key(saida)


def test_candidato_com_outro_nome_de_projeto_nao_serve(tmp_path, maquinas, monkeypatch):
    maquinas("casa")
    antigo = tmp_path / "unidade" / "Meu Drive"
    saida = _criar(antigo / "Acervo", nome="Acervo A")
    entrada = catalog.register_project("Acervo A", str(saida))
    shutil.rmtree(antigo)
    novo = tmp_path / "Meu Drive (conta)"
    _criar(novo / "Acervo", nome="Outro projeto na pasta de mesmo nome")
    monkeypatch.delenv(drive_catalog.SWITCH_ENV, raising=False)
    monkeypatch.setattr(drive_catalog, "my_drive_folders", lambda: [novo])
    monkeypatch.setattr(drive_catalog, "_publish_and_adopt", lambda *a, **k: False)

    drive_catalog.synchronize()

    assert paths.folder_key(catalog.find_project(entrada.id).output_folder) == paths.folder_key(saida)


# --- telas ----------------------------------------------------------------------


@pytest.fixture
def cliente():
    return TestClient(app, raise_server_exceptions=False)


TELAS = ("/run", "/run/log", "/run/steps", "/run/progress", "/update/banner", "/update", "/result", "/search",
         "/instructions")


def test_pasta_que_sumiu_nao_da_erro_500(cliente, tmp_path):
    saida = _criar(tmp_path / "saidas" / "Acervo")
    entrada = catalog.register_project("Acervo", str(saida))
    shutil.rmtree(saida)

    assert cliente.get("/projects").status_code == 200
    for tela in TELAS:
        resposta = cliente.get(f"/projects/{entrada.id}{tela}")
        assert resposta.status_code == 404, (tela, resposta.status_code)
        assert "Indique onde a pasta está agora" in resposta.text, tela
        assert str(saida) in resposta.text, tela
    # As sondagens da tela de Execução guardam o que já mostram.
    sondagem = cliente.get(f"/projects/{entrada.id}/run/steps", headers={"HX-Request": "true"})
    assert sondagem.status_code == 204
    # O que não lê a pasta segue abrindo: a atividade e a tela de excluir.
    assert cliente.get(f"/projects/{entrada.id}/activity").status_code == 200
    assert cliente.get(f"/projects/{entrada.id}/delete").status_code == 200


def test_projeto_do_meu_drive_que_mudou_de_lugar_abre_sozinho(cliente, tmp_path, maquinas, monkeypatch):
    """O caso que motivou a versão, de ponta a ponta: a entrada aponta para
    o "Meu Drive" antigo, a pasta já está no novo, e a tela do projeto abre
    no mesmo endereço, sem passar pela tela de Projetos."""
    maquinas("casa")
    antigo = tmp_path / "unidade" / "Meu Drive"
    saida = _criar(antigo / "GClaude Indexer Files" / "Acervo")
    entrada = catalog.register_project("Acervo", str(saida))
    novo = tmp_path / "usuario" / "Meu Drive (conta)"
    novo.parent.mkdir()
    shutil.move(str(antigo), str(novo))
    monkeypatch.delenv(drive_catalog.SWITCH_ENV, raising=False)
    monkeypatch.setattr(drive_catalog, "my_drive_folders", lambda: [novo])

    for tela in ("/run", "/run/steps", "/run/progress"):
        assert cliente.get(f"/projects/{entrada.id}{tela}").status_code == 200, tela

    achada = catalog.find_project(entrada.id)
    assert paths.folder_key(achada.output_folder) == paths.folder_key(novo / "GClaude Indexer Files" / "Acervo")
    assert len(catalog.list_projects()) == 1


def test_caminho_ja_corrigido_por_outro_pedido_nao_cai_na_tela_de_pasta_ausente(tmp_path, monkeypatch):
    from gclaude_indexer.web import project_access

    saida = _criar(tmp_path / "saidas" / "Acervo")
    entrada = catalog.register_project("Acervo", str(saida))
    nova = tmp_path / "saidas" / "Acervo no lugar novo"
    saida.rename(nova)
    velha = catalog.find_project(entrada.id)

    def outro_pedido_ja_corrigiu():
        catalog.relocate_project(str(saida), str(nova))
        return False  # esta chamada não mudou nada: a lista já estava certa

    monkeypatch.setattr(project_access.drive_catalog, "synchronize", outro_pedido_ja_corrigiu)

    achada = project_access._entry_with_folder(entrada.id, velha)

    assert paths.folder_key(achada.output_folder) == paths.folder_key(nova)


def test_lista_oferece_localizar_ao_projeto_fora_do_ar(cliente, tmp_path):
    saida = _criar(tmp_path / "saidas" / "Acervo")
    entrada = catalog.register_project("Acervo", str(saida))
    shutil.rmtree(saida)

    lista = cliente.get("/projects")

    assert f'href="/projects/{entrada.id}/locate"' in lista.text
    assert cliente.get(f"/projects/{entrada.id}/locate").status_code == 200


def test_localizar_troca_o_caminho_e_mantem_o_id(cliente, tmp_path):
    saida = _criar(tmp_path / "saidas" / "Acervo")
    entrada = catalog.register_project("Acervo", str(saida))
    nova = tmp_path / "outro lugar" / "Acervo"
    nova.parent.mkdir()
    shutil.move(str(saida), str(nova))

    resposta = cliente.post(
        f"/projects/{entrada.id}/locate", data={"located_output_folder": str(nova)},
        headers=HEADERS, follow_redirects=False,
    )

    assert resposta.status_code == 303 and resposta.headers["location"] == f"/projects/{entrada.id}/run"
    assert paths.folder_key(catalog.find_project(entrada.id).output_folder) == paths.folder_key(nova)
    assert len(catalog.list_projects()) == 1
    assert cliente.get(f"/projects/{entrada.id}/run").status_code == 200


def test_localizar_recusa_pasta_sem_projeto(cliente, tmp_path):
    saida = _criar(tmp_path / "saidas" / "Acervo")
    entrada = catalog.register_project("Acervo", str(saida))
    shutil.rmtree(saida)
    vazia = tmp_path / "vazia"
    vazia.mkdir()

    resposta = cliente.post(
        f"/projects/{entrada.id}/locate", data={"located_output_folder": str(vazia)},
        headers=HEADERS, follow_redirects=False,
    )

    assert resposta.status_code == 400
    assert paths.folder_key(catalog.find_project(entrada.id).output_folder) == paths.folder_key(saida)


def test_localizar_recusa_pasta_que_ja_e_outro_projeto_da_lista(cliente, tmp_path):
    saida = _criar(tmp_path / "saidas" / "Acervo")
    entrada = catalog.register_project("Acervo", str(saida))
    outra = _criar(tmp_path / "saidas" / "Outro", nome="Outro")
    catalog.register_project("Outro", str(outra))
    shutil.rmtree(saida)

    resposta = cliente.post(
        f"/projects/{entrada.id}/locate", data={"located_output_folder": str(outra)},
        headers=HEADERS, follow_redirects=False,
    )

    assert resposta.status_code == 400
    assert len(catalog.list_projects()) == 2


def test_tela_de_projetos_sincroniza_com_o_drive(cliente, drive, maquinas):
    saida = _criar(drive / "Acervo", nome="Acervo do trabalho")
    maquinas("trabalho")
    catalog.register_project("Acervo do trabalho", str(saida))
    drive_catalog.synchronize()

    maquinas("casa")
    lista = cliente.get("/projects")

    assert lista.status_code == 200 and "Acervo do trabalho" in lista.text


def test_excluir_pela_tela_grava_a_marca_no_drive(cliente, drive, maquinas):
    saida = _criar(drive / "Acervo")
    maquinas("casa")
    entrada = catalog.register_project("Acervo", str(saida))
    drive_catalog.synchronize()

    resposta = cliente.post(f"/projects/{entrada.id}/delete", data={}, headers=HEADERS, follow_redirects=False)

    assert resposta.status_code == 303
    assert _lista_do_drive(drive)["removed"] == ["Acervo"]
    # A tela de Projetos, aberta em seguida, não traz o projeto de volta.
    assert "Acervo" not in cliente.get("/projects").text.split("<table", 1)[1].split("</table>", 1)[0]


def test_abrir_projeto_existente_publica_no_drive(cliente, drive, maquinas):
    saida = _criar(drive / "Acervo")
    maquinas("casa")

    resposta = cliente.post(
        "/projects/open", data={"existing_output_folder": str(saida), "confirm": "1"},
        headers=HEADERS, follow_redirects=False,
    )

    assert resposta.status_code == 303
    assert [p["folder"] for p in _lista_do_drive(drive)["projects"]] == ["Acervo"]


# --- onde ficam os "Meu Drive" --------------------------------------------------


def test_meu_drive_direto_na_unidade_e_espelhado_por_atalho(tmp_path, monkeypatch):
    unidade_g, unidade_h = tmp_path / "G", tmp_path / "H"
    (unidade_g / "Meu Drive").mkdir(parents=True)
    unidade_h.mkdir()
    (unidade_h / "Meu Drive.lnk").write_bytes(b"")
    espelho = tmp_path / "usuario" / "Meu Drive (conta)"
    espelho.mkdir(parents=True)
    monkeypatch.setattr(drive_catalog, "_drive_roots", lambda: [unidade_g, unidade_h, tmp_path / "nao-existe"])
    monkeypatch.setattr(paths, "_shortcut_target", lambda lnk: str(espelho))
    drive_catalog.forget_detected_folders()

    achadas = drive_catalog._detect_my_drive_folders()

    assert achadas == [unidade_g / "Meu Drive", espelho]
