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

    def outro_pedido_ja_corrigiu(**_):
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


# --- revisão cruzada da 2.1.11 ---------------------------------------------------


@pytest.fixture(autouse=True)
def _nenhuma_unidade_de_verdade(monkeypatch):
    """Rede de segurança: um teste que ligue a lista do Drive e esqueça de
    trocar as pastas não alcança as unidades desta máquina."""
    monkeypatch.setattr(drive_catalog, "_logical_drives", lambda: [])
    yield
    drive_catalog.forget_detected_folders()


def test_gravacao_que_falha_nao_tira_o_projeto_recem_aberto(drive, maquinas, monkeypatch):
    """A marca de exclusão ficou no Drive porque a gravação falhou: o projeto
    que o usuário acabou de abrir não pode sair da lista por causa dela."""
    saida = _criar(drive / "Acervo")
    maquinas("casa")
    drive_catalog.mark_removed(str(saida))
    gravar = drive_catalog._write
    drive_fora = [True]
    monkeypatch.setattr(
        drive_catalog, "_write", lambda root, document: False if drive_fora[0] else gravar(root, document),
    )

    entrada = catalog.register_project("Acervo", str(saida))
    drive_catalog.mark_registered(str(saida))
    assert catalog.find_project(entrada.id) is not None

    # A marca continua no Drive: nem a próxima abertura da tela de Projetos,
    # nem o programa reaberto, tiram o projeto da lista.
    drive_catalog.synchronize()
    assert catalog.find_project(entrada.id) is not None

    drive_fora[0] = False
    drive_catalog.synchronize()  # o Drive voltou a aceitar gravação
    assert catalog.find_project(entrada.id) is not None
    assert _lista_do_drive(drive)["removed"] == []
    assert [p["folder"] for p in _lista_do_drive(drive)["projects"]] == ["Acervo"]


def test_mudanca_para_pasta_que_ja_teve_projeto_excluido_nao_some(drive, maquinas):
    from gclaude_indexer import relocation

    maquinas("casa")
    destino = drive / "Acervo-AI"
    drive_catalog.mark_removed(str(_criar(destino)))  # um projeto antigo, excluído
    shutil.rmtree(destino)
    antiga = _criar(drive / "Acervo" / "saida")
    entrada = catalog.register_project("Acervo", str(antiga))
    drive_catalog.synchronize()

    shutil.move(str(antiga), str(destino))
    relocation.adopt_new_path(antiga, destino)
    drive_catalog.synchronize()

    assert paths.folder_key(catalog.find_project(entrada.id).output_folder) == paths.folder_key(destino)
    assert _lista_do_drive(drive)["removed"] == []


def test_pasta_movida_dentro_do_drive_nao_duplica_no_outro_computador(drive, maquinas):
    from gclaude_indexer import relocation

    antiga = _criar(drive / "Pasta A" / "Acervo")
    for nome in ("trabalho", "casa"):
        maquinas(nome)
        catalog.register_project("Acervo", str(antiga)) if nome == "trabalho" else None
        drive_catalog.synchronize()
    maquinas("casa")
    id_em_casa = catalog.list_projects()[0].id

    maquinas("trabalho")
    nova = drive / "Pasta B" / "Acervo"
    nova.parent.mkdir()
    shutil.move(str(antiga), str(nova))
    relocation.adopt_new_path(antiga, nova)  # o que "Localizar" faz
    assert [p["folder"] for p in _lista_do_drive(drive)["projects"]] == ["Pasta B/Acervo"]

    maquinas("casa")
    assert drive_catalog.synchronize() is True
    assert len(catalog.list_projects()) == 1
    assert paths.folder_key(catalog.find_project(id_em_casa).output_folder) == paths.folder_key(nova)


def test_projeto_de_outro_disco_nao_vira_o_do_drive_com_o_mesmo_nome(drive, maquinas, tmp_path):
    """Pendrive tirado, e no Drive chegou outro projeto com o mesmo nome e a
    mesma pasta final: são dois projetos, não o mesmo que mudou de lugar."""
    maquinas("casa")
    pendrive = _criar(tmp_path / "pendrive" / "Acervo")
    entrada = catalog.register_project("Acervo", str(pendrive))
    shutil.rmtree(tmp_path / "pendrive")
    _criar(drive / "Acervo")

    drive_catalog.synchronize()

    assert paths.folder_key(catalog.find_project(entrada.id).output_folder) == paths.folder_key(pendrive)


def test_pasta_fora_do_drive_e_reencontrada_quando_o_banco_diz_o_mesmo_caminho(drive, maquinas, tmp_path):
    """Sem "Meu Drive" no caminho antigo, só vale a pasta cujo banco guarda
    exatamente aquele caminho: é a mesma pasta, vista de outro lugar."""
    maquinas("casa")
    antiga = _criar(tmp_path / "disco" / "Saidas" / "Acervo")
    entrada = catalog.register_project("Acervo", str(antiga))
    nova = drive / "Saidas" / "Acervo"
    nova.parent.mkdir()
    shutil.move(str(antiga), str(nova))

    assert drive_catalog.synchronize() is True

    assert paths.folder_key(catalog.find_project(entrada.id).output_folder) == paths.folder_key(nova)


def test_drive_que_mudou_com_o_programa_aberto_e_procurado_de_novo(tmp_path, maquinas, monkeypatch):
    from gclaude_indexer.web import project_access

    maquinas("casa")
    antigo = tmp_path / "unidade" / "Meu Drive"
    saida = _criar(antigo / "Acervo")
    entrada = catalog.register_project("Acervo", str(saida))
    monkeypatch.delenv(drive_catalog.SWITCH_ENV, raising=False)
    raizes = [antigo]
    monkeypatch.setattr(drive_catalog, "_detect_my_drive_folders", lambda: list(raizes))
    drive_catalog.forget_detected_folders()
    assert drive_catalog.my_drive_folders() == [antigo]  # guardado por dois minutos

    novo = tmp_path / "usuario" / "Meu Drive (conta)"
    novo.parent.mkdir()
    shutil.move(str(antigo), str(novo))
    raizes[:] = [novo]
    monkeypatch.setattr(drive_catalog, "_last_forced_detection", 0.0)

    achada = project_access._entry_with_folder(entrada.id, catalog.find_project(entrada.id))

    assert paths.folder_key(achada.output_folder) == paths.folder_key(novo / "Acervo")


def test_atalho_para_rede_ou_raiz_de_unidade_nao_e_meu_drive(tmp_path, monkeypatch):
    unidade = tmp_path / "H"
    unidade.mkdir()
    (unidade / "Meu Drive.lnk").write_bytes(b"")
    monkeypatch.setattr(drive_catalog, "_drive_roots", lambda: [unidade])

    for destino in (r"\\servidor\compartilhamento\Meu Drive", "C:\\", "pasta relativa"):
        monkeypatch.setattr(paths, "_shortcut_target", lambda lnk, destino=destino: destino)
        drive_catalog.forget_detected_folders()
        assert drive_catalog._detect_my_drive_folders() == [], destino


def test_so_unidade_fixa_e_procurada(monkeypatch):
    if not hasattr(drive_catalog, "_DRIVE_FIXED"):
        pytest.fail("falta o filtro de tipo de unidade")
    monkeypatch.setattr(drive_catalog.os, "name", "nt")
    monkeypatch.setattr(drive_catalog, "_logical_drives", lambda: ["C:\\", "E:\\", "Z:\\"])
    tipos = {"C:\\": drive_catalog._DRIVE_FIXED, "E:\\": 2, "Z:\\": 4}  # pendrive, rede
    monkeypatch.setattr(drive_catalog, "_drive_type", lambda raiz: tipos[raiz])

    assert drive_catalog._drive_roots() == [Path("C:\\")]


@pytest.mark.parametrize("conteudo", [
    {"version": True, "projects": [], "removed": []},
    {"version": 0, "projects": [], "removed": []},
    {"version": 2, "projects": [], "removed": []},
    {"version": 1, "projects": "x", "removed": []},
    [],
])
def test_lista_do_drive_de_outro_formato_nao_e_tocada(drive, maquinas, conteudo):
    maquinas("casa")
    catalog.register_project("Acervo", str(_criar(drive / "Acervo")))
    arquivo = drive / drive_catalog.CATALOG_FOLDER_NAME / drive_catalog.CATALOG_FILE_NAME
    arquivo.parent.mkdir()
    texto = json.dumps(conteudo)
    arquivo.write_text(texto, encoding="utf-8")

    drive_catalog.synchronize()

    assert arquivo.read_text("utf-8") == texto


def test_chave_desconhecida_da_lista_do_drive_e_preservada(drive, maquinas):
    maquinas("casa")
    catalog.register_project("Acervo", str(_criar(drive / "Acervo")))
    arquivo = drive / drive_catalog.CATALOG_FOLDER_NAME / drive_catalog.CATALOG_FILE_NAME
    arquivo.parent.mkdir()
    arquivo.write_text(json.dumps({"version": 1, "projects": [], "removed": [], "nota": "de outra versão"}), "utf-8")

    drive_catalog.synchronize()

    assert _lista_do_drive(drive)["nota"] == "de outra versão"
    assert [p["folder"] for p in _lista_do_drive(drive)["projects"]] == ["Acervo"]


@pytest.mark.parametrize("pasta", [".", "./", "../fora/Acervo", "Sub/../../fora/Acervo"])
def test_caminho_que_nao_e_uma_pasta_dentro_do_drive_nao_e_adotado(drive, maquinas, tmp_path, pasta):
    maquinas("casa")
    _criar(drive, nome="Na raiz")           # um project.db na raiz do "Meu Drive"
    _criar(tmp_path / "fora" / "Acervo")
    arquivo = drive / drive_catalog.CATALOG_FOLDER_NAME / drive_catalog.CATALOG_FILE_NAME
    arquivo.parent.mkdir()
    arquivo.write_text(json.dumps({"version": 1, "projects": [{"name": "X", "folder": pasta}], "removed": []}), "utf-8")

    drive_catalog.synchronize()

    assert catalog.list_projects() == []


def test_comparacao_de_caminho_como_o_windows_faz():
    assert drive_catalog._fold("Straße/Acervo") != drive_catalog._fold("STRASSE/Acervo")
    assert drive_catalog._fold("Pasta/Acervo") == drive_catalog._fold("pasta\\ACERVO/")
    assert drive_catalog._fold("a//b/./c") == drive_catalog._fold("a/b/c")


def test_banco_ainda_vazio_nao_e_adotado(drive, maquinas):
    saida = _criar(drive / "Acervo")
    maquinas("trabalho")
    catalog.register_project("Acervo", str(saida))
    drive_catalog.synchronize()
    banco = saida / paths.PROJECT_DB_NAME
    inteiro = banco.read_bytes()
    banco.write_bytes(b"")  # o Drive criou o arquivo e ainda não o encheu

    maquinas("casa")
    drive_catalog.synchronize()
    assert catalog.list_projects() == []

    banco.write_bytes(inteiro)
    drive_catalog.synchronize()
    assert len(catalog.list_projects()) == 1


def test_projeto_adotado_guarda_a_data_de_criacao(drive, maquinas):
    saida = _criar(drive / "Acervo")
    maquinas("trabalho")
    catalog.register_project("Acervo", str(saida))
    drive_catalog.synchronize()
    arquivo = drive / drive_catalog.CATALOG_FOLDER_NAME / drive_catalog.CATALOG_FILE_NAME
    lista = _lista_do_drive(drive)
    lista["projects"][0]["created_at"] = "2025-03-04T05:06:07"
    arquivo.write_text(json.dumps(lista), encoding="utf-8")

    maquinas("casa")
    drive_catalog.synchronize()

    assert catalog.list_projects()[0].created_at == "2025-03-04T05:06:07"


def test_mudar_o_caminho_nao_para_no_registro_de_sincronizacao(tmp_path, maquinas, monkeypatch):
    from gclaude_indexer import relocation

    maquinas("casa")
    antiga = _criar(tmp_path / "a" / "Acervo")
    entrada = catalog.register_project("Acervo", str(antiga))
    trabalho = workdir.ensure_work_folder(antiga)
    (trabalho / "marcador.txt").write_text("ocr feito", encoding="utf-8")
    nova = tmp_path / "b" / "Acervo"
    nova.parent.mkdir()
    shutil.move(str(antiga), str(nova))

    def unidade_fora_do_ar(old, new):
        raise OSError("WinError 21")

    monkeypatch.setattr(sync, "rename_key", unidade_fora_do_ar)
    relocation.adopt_new_path(antiga, nova)

    assert paths.folder_key(catalog.find_project(entrada.id).output_folder) == paths.folder_key(nova)
    assert (workdir.work_folder(nova) / "marcador.txt").is_file()


def test_pasta_sem_banco_mostra_localizar_e_nao_abrir(cliente, tmp_path):
    saida = _criar(tmp_path / "saidas" / "Acervo")
    entrada = catalog.register_project("Acervo", str(saida))
    (saida / paths.PROJECT_DB_NAME).unlink()

    lista = cliente.get("/projects").text

    assert f'href="/projects/{entrada.id}/locate"' in lista
    assert 'class="project-unavailable"' in lista


def test_procurar_da_tela_de_localizar_devolve_o_campo_certo(cliente, tmp_path, monkeypatch):
    from gclaude_indexer.web import routes_projects

    monkeypatch.setattr(routes_projects, "choose_folder", lambda **_: str(tmp_path))
    resposta = cliente.post("/select-folder", data={"field": "located_output_folder"}, headers=HEADERS)

    assert resposta.status_code == 200
    assert 'name="located_output_folder"' in resposta.text and str(tmp_path) in resposta.text


def test_acao_do_usuario_em_projeto_sem_pasta_leva_a_localizar(cliente, tmp_path):
    saida = _criar(tmp_path / "saidas" / "Acervo")
    entrada = catalog.register_project("Acervo", str(saida))
    shutil.rmtree(saida)

    resposta = cliente.post(f"/projects/{entrada.id}/run-all", data={}, headers=HEADERS, follow_redirects=False)

    assert resposta.status_code != 500
    assert resposta.headers.get("hx-redirect") == f"/projects/{entrada.id}/locate"


def test_pasta_que_some_com_o_projeto_aberto_nao_da_erro_500(cliente, tmp_path, monkeypatch):
    from gclaude_indexer.web import project_access

    saida = _criar(tmp_path / "saidas" / "Acervo")
    entrada = catalog.register_project("Acervo", str(saida))
    assert cliente.get(f"/projects/{entrada.id}/run").status_code == 200
    assert cliente.get(f"/projects/{entrada.id}/result").status_code == 200

    monkeypatch.setattr(project_access, "_has_database", lambda folder: False)  # o Drive saiu do ar

    assert cliente.get(f"/projects/{entrada.id}/result").status_code == 404


def test_localizar_pede_confirmacao_quando_o_nome_do_projeto_e_outro(cliente, tmp_path):
    saida = _criar(tmp_path / "saidas" / "Acervo")
    entrada = catalog.register_project("Acervo", str(saida))
    shutil.rmtree(saida)
    outra = _criar(tmp_path / "outro lugar" / "Pasta", nome="Projeto de outro nome")
    dados = {"located_output_folder": str(outra)}

    primeira = cliente.post(f"/projects/{entrada.id}/locate", data=dados, headers=HEADERS, follow_redirects=False)
    assert primeira.status_code == 200 and "Projeto de outro nome" in primeira.text
    assert paths.folder_key(catalog.find_project(entrada.id).output_folder) == paths.folder_key(saida)

    segunda = cliente.post(
        f"/projects/{entrada.id}/locate", data={**dados, "confirm_folder": str(outra)}, headers=HEADERS, follow_redirects=False,
    )
    assert segunda.status_code == 303
    assert paths.folder_key(catalog.find_project(entrada.id).output_folder) == paths.folder_key(outra)


def test_localizar_recusa_caminho_relativo(cliente, tmp_path, monkeypatch):
    saida = _criar(tmp_path / "saidas" / "Acervo")
    entrada = catalog.register_project("Acervo", str(saida))
    nova = tmp_path / "outro" / "Acervo"
    nova.parent.mkdir()
    shutil.move(str(saida), str(nova))
    monkeypatch.chdir(nova.parent)

    resposta = cliente.post(
        f"/projects/{entrada.id}/locate", data={"located_output_folder": "Acervo"},
        headers=HEADERS, follow_redirects=False,
    )

    assert resposta.status_code == 400


def test_localizar_com_a_lista_do_drive_ligada_aparece_no_outro_computador(cliente, drive, maquinas):
    antiga = _criar(drive / "Acervo")
    maquinas("trabalho")
    catalog.register_project("Acervo", str(antiga))
    drive_catalog.synchronize()
    maquinas("casa")
    drive_catalog.synchronize()

    maquinas("trabalho")
    entrada = catalog.list_projects()[0]
    nova = drive / "Acervo renomeado"
    antiga.rename(nova)
    resposta = cliente.post(
        f"/projects/{entrada.id}/locate", data={"located_output_folder": str(nova)},
        headers=HEADERS, follow_redirects=False,
    )
    assert resposta.status_code == 303

    maquinas("casa")
    lista = cliente.get("/projects").text
    assert len(catalog.list_projects()) == 1
    assert paths.folder_key(catalog.list_projects()[0].output_folder) == paths.folder_key(nova)
    assert "/locate" not in lista


def test_mudanca_feita_pelo_programa_avisa_a_lista_do_drive(drive, maquinas):
    """A saída dentro da origem, levada pelo programa para uma pasta onde um
    projeto antigo foi excluído: a marca antiga não tira o projeto novo."""
    from gclaude_indexer import relocation

    maquinas("casa")
    origem = drive / "Acervo"
    destino = drive / "Acervo-AI"
    drive_catalog.mark_removed(str(_criar(destino)))
    shutil.rmtree(destino)
    saida = _criar(origem / "saida", origem=origem)
    entrada = catalog.register_project("Acervo", str(saida))
    drive_catalog.synchronize()

    plano = relocation.build_plan(str(origem), str(saida), str(destino))
    relocation.execute(plano)
    drive_catalog.synchronize()

    achada = catalog.find_project(entrada.id)
    assert achada is not None and paths.folder_key(achada.output_folder) == paths.folder_key(destino)
    lista = _lista_do_drive(drive)
    assert lista["removed"] == []
    assert [p["folder"] for p in lista["projects"]] == ["Acervo-AI"]
    assert lista["moved"] == [{"from": "Acervo/saida", "to": "Acervo-AI"}]


def test_registro_de_mudanca_some_quando_ha_projeto_de_novo_na_pasta_antiga(drive, maquinas):
    from gclaude_indexer import relocation

    maquinas("casa")
    antiga = _criar(drive / "Acervo")
    catalog.register_project("Acervo", str(antiga))
    drive_catalog.synchronize()
    nova = drive / "Acervo 2"
    antiga.rename(nova)
    relocation.adopt_new_path(antiga, nova)
    assert _lista_do_drive(drive)["moved"] == [{"from": "Acervo", "to": "Acervo 2"}]

    outro = catalog.register_project("Outro", str(_criar(drive / "Acervo", nome="Outro")))
    drive_catalog.mark_registered(str(drive / "Acervo"))

    assert _lista_do_drive(drive)["moved"] == []
    drive_catalog.synchronize()
    assert {p.id for p in catalog.list_projects()} >= {outro.id}
    assert len(catalog.list_projects()) == 2


def test_projeto_aberto_e_solto_antes_de_ser_reencontrado(tmp_path, maquinas, monkeypatch):
    maquinas("casa")
    antigo = tmp_path / "unidade" / "Meu Drive"
    saida = _criar(antigo / "Acervo")
    entrada = catalog.register_project("Acervo", str(saida))
    novo = tmp_path / "usuario" / "Meu Drive (conta)"
    novo.parent.mkdir()
    shutil.move(str(antigo), str(novo))
    monkeypatch.delenv(drive_catalog.SWITCH_ENV, raising=False)
    monkeypatch.setattr(drive_catalog, "my_drive_folders", lambda: [novo])
    soltos = []

    monkeypatch.setattr(drive_catalog, "_before_relink", lambda pasta: soltos.append(pasta) or False)
    drive_catalog.synchronize()  # uma etapa rodando: não agora
    assert paths.folder_key(catalog.find_project(entrada.id).output_folder) == paths.folder_key(saida)

    monkeypatch.setattr(drive_catalog, "_before_relink", lambda pasta: soltos.append(pasta) or True)
    assert drive_catalog.synchronize() is True
    assert paths.folder_key(catalog.find_project(entrada.id).output_folder) == paths.folder_key(novo / "Acervo")
    assert len(soltos) == 2


def test_sondagem_de_projeto_sem_pasta_continua_sem_resposta(cliente, tmp_path):
    saida = _criar(tmp_path / "saidas" / "Acervo")
    entrada = catalog.register_project("Acervo", str(saida))
    shutil.rmtree(saida)

    resposta = cliente.get(f"/projects/{entrada.id}/run/steps", headers=HEADERS)

    assert resposta.status_code == 204 and "hx-redirect" not in resposta.headers
    assert cliente.post(f"/projects/{entrada.id}/alive", headers=HEADERS).status_code == 204


# --- revisão cruzada, rodada 2 -----------------------------------------------------


def test_registrar_um_projeto_nao_desfaz_a_mudanca_de_outro(drive, maquinas):
    """Registrar P1 passa pela lista do Drive, que manda corrigir P2 (movido
    em outro computador): a gravação de fora não pode valer por cima."""
    from gclaude_indexer import relocation

    antiga = _criar(drive / "P2 antigo", nome="P2")
    for nome in ("trabalho", "casa"):
        maquinas(nome)
        catalog.register_project("P2", str(antiga))
        drive_catalog.synchronize()
    maquinas("trabalho")
    nova = drive / "P2 novo"
    antiga.rename(nova)
    relocation.adopt_new_path(antiga, nova)

    maquinas("casa")
    p1 = _criar(drive / "P1", nome="P1")
    catalog.register_project("P1", str(p1))
    drive_catalog.mark_registered(str(p1))

    lista = _lista_do_drive(drive)
    assert sorted(p["folder"] for p in lista["projects"]) == ["P1", "P2 novo"]
    assert lista["moved"] == [{"from": "P2 antigo", "to": "P2 novo"}]
    assert len(catalog.list_projects()) == 2


def test_reencontro_adiado_nao_vira_segundo_projeto(tmp_path, maquinas, monkeypatch):
    maquinas("casa")
    antigo = tmp_path / "unidade" / "Meu Drive"
    saida = _criar(antigo / "Acervo")
    entrada = catalog.register_project("Acervo", str(saida))
    monkeypatch.delenv(drive_catalog.SWITCH_ENV, raising=False)
    raizes = [antigo]
    monkeypatch.setattr(drive_catalog, "my_drive_folders", lambda: list(raizes))
    drive_catalog.synchronize()  # a lista do Drive já existe, como no uso real
    novo = tmp_path / "usuario" / "Meu Drive (conta)"
    novo.parent.mkdir()
    shutil.move(str(antigo), str(novo))
    raizes[:] = [novo]

    monkeypatch.setattr(drive_catalog, "_before_relink", lambda pasta: False)  # etapa rodando
    drive_catalog.synchronize()
    assert [p.id for p in catalog.list_projects()] == [entrada.id]

    monkeypatch.setattr(drive_catalog, "_before_relink", lambda pasta: True)
    drive_catalog.synchronize()
    assert [p.id for p in catalog.list_projects()] == [entrada.id]
    assert paths.folder_key(catalog.find_project(entrada.id).output_folder) == paths.folder_key(novo / "Acervo")


def test_projeto_movido_e_depois_excluido_sai_da_lista_do_outro_computador(drive, maquinas):
    from gclaude_indexer import relocation

    antiga = _criar(drive / "A")
    for nome in ("trabalho", "casa"):
        maquinas(nome)
        catalog.register_project("Acervo", str(antiga))
        drive_catalog.synchronize()
    maquinas("trabalho")
    nova = drive / "B"
    antiga.rename(nova)
    relocation.adopt_new_path(antiga, nova)
    drive_catalog.mark_removed(str(nova))
    catalog.remove_project(catalog.list_projects()[0].id)

    maquinas("casa")
    drive_catalog.synchronize()

    assert catalog.list_projects() == []
    assert nova.is_dir()


def test_confirmacao_do_localizar_vale_so_para_a_pasta_confirmada(cliente, tmp_path):
    saida = _criar(tmp_path / "saidas" / "Acervo")
    entrada = catalog.register_project("Acervo", str(saida))
    shutil.rmtree(saida)
    pasta_b = _criar(tmp_path / "b" / "Pasta", nome="Projeto B")
    pasta_c = _criar(tmp_path / "c" / "Pasta", nome="Projeto C")
    url = f"/projects/{entrada.id}/locate"

    primeira = cliente.post(url, data={"located_output_folder": str(pasta_b)}, headers=HEADERS, follow_redirects=False)
    assert primeira.status_code == 200 and 'name="confirm_folder"' in primeira.text

    # Trocou a pasta pelo Procurar; o campo oculto da confirmação ficou.
    troca = cliente.post(
        url, data={"located_output_folder": str(pasta_c), "confirm_folder": str(pasta_b)},
        headers=HEADERS, follow_redirects=False,
    )
    assert troca.status_code == 200 and "Projeto C" in troca.text
    assert paths.folder_key(catalog.find_project(entrada.id).output_folder) == paths.folder_key(saida)

    certa = cliente.post(
        url, data={"located_output_folder": str(pasta_c), "confirm_folder": str(pasta_c)},
        headers=HEADERS, follow_redirects=False,
    )
    assert certa.status_code == 303


def test_atalho_que_volta_para_a_raiz_da_unidade_nao_serve():
    assert drive_catalog._acceptable_target(r"C:\qualquer\..") is False
    assert drive_catalog._acceptable_target(r"C:\qualquer\..\..") is False


def test_banco_vazio_e_pasta_sem_projeto_para_as_telas(tmp_path):
    from gclaude_indexer.web import project_access

    saida = _criar(tmp_path / "saidas" / "Acervo")
    assert project_access._has_database(saida) is True
    (saida / paths.PROJECT_DB_NAME).write_bytes(b"")
    assert project_access._has_database(saida) is False


def test_mudanca_do_programa_segura_a_lista_do_drive_ate_avisar(monkeypatch):
    """Entre trocar o caminho na lista local e avisar a lista do Drive, a
    sincronização de outra aba não pode entrar (tiraria o projeto por causa
    de uma marca antiga na pasta de destino)."""
    from gclaude_indexer import relocation

    visto = []
    monkeypatch.setattr(relocation, "relocate_catalog_entry", lambda old, new: visto.append(drive_catalog._LOCK._is_owned()))
    monkeypatch.setattr(relocation.sync, "rename_key", lambda old, new: None)
    monkeypatch.setattr(relocation, "_rename_work_folder", lambda old, new: None)
    monkeypatch.setattr(relocation, "_forget_postponement", lambda old: None)
    monkeypatch.setattr(relocation, "_tell_drive_catalog", lambda old, new: visto.append(drive_catalog._LOCK._is_owned()))

    relocation.adopt_new_path(r"C:\a", r"C:\b")

    assert visto == [True, True]
