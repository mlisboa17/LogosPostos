import asyncio
import io
import re
from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from apps.match import acesso, automacao, banco, rotina
from apps.match.acesso import Perfil
from apps.match.canais import email_smtp, envio
from apps.match.fiscal import repositorio as repo
from apps.match.painel import criar_app
from src.modules.cash_reconciliation import config as cfg
from src.modules.cash_reconciliation.domain.tempo import ontem
from src.shared import segredos

SENHA = "senha-forte-1"


@pytest.fixture(autouse=True)
def _limpa():
    yield
    segredos.definir_resolvedor(None)
    cfg.definir_provedor_unidades(None)


@pytest.fixture
def fab(tmp_path, monkeypatch):
    monkeypatch.setenv("LOGOS_MATCH_DIR", str(tmp_path))
    caminho = tmp_path / "m.db"
    banco.conectar(caminho).close()
    return lambda: banco.conectar(caminho)


@pytest.fixture
def con(fab):
    c = fab()
    yield c
    c.close()


@pytest.fixture
def doze(con):
    pid = banco.inserir_posto(con, "Posto Doze", "Doze", None, 74014)
    return {"pid": pid, "premmia": banco.salvar_fonte(con, pid, "premmia", True, {}),
            "pagbank": banco.salvar_fonte(con, pid, "pagbank_edi", True, {})}


def _coleta(con, fonte, site, webposto, dia=None):
    cid = banco.registrar_coleta(con, fonte, dia or ontem(), "ok", 10, Decimal(site), None)
    banco.salvar_total_webposto(con, cid, Decimal(webposto))


# ---------------------------------------------------------------- 1. aprovação automática

def test_aprova_sozinho_so_o_que_confere_e_so_com_o_posto_ligado(con, doze):
    _coleta(con, doze["premmia"], "500.00", "500.00")
    _coleta(con, doze["pagbank"], "900.00", "899.99")  # R$ 0,01 de diferença
    assert banco.obter_posto(con, doze["pid"])["aprovar_auto"] == 1  # Fase 1: ligado por padrão
    banco.definir_aprovar_auto(con, doze["pid"], False)
    assert automacao.aprovar_automatico(con, doze["pid"], ontem()) == 0
    banco.definir_aprovar_auto(con, doze["pid"], True)
    assert automacao.aprovar_automatico(con, doze["pid"], ontem()) == 1
    assert set(banco.aprovacoes(con, doze["pid"], ontem(), ontem())) == {("premmia", ontem().isoformat())}
    ap = banco.aprovacoes(con, doze["pid"], ontem(), ontem())[("premmia", ontem().isoformat())]
    assert ap["aprovado_por"] is None


def test_rotina_aprova_depois_de_coletar(con, doze, monkeypatch):
    banco.definir_aprovar_auto(con, doze["pid"], True)
    _coleta(con, doze["premmia"], "500.00", "500.00")

    async def posto(c, p, dia, **_):
        from apps.match import coletas
        return [coletas.ResultadoFonte(p, "premmia", dia, "ok", 1, Decimal("500"), "ok", [])]

    from apps.match import coletas
    monkeypatch.setattr(coletas, "coletar_posto", posto)
    monkeypatch.setattr(rotina.unidades, "ativar", lambda c: None)
    monkeypatch.setattr(envio, "enviar_dia", lambda *a, **k: None)
    asyncio.run(rotina.executar(con, dia=ontem(), posto_id=doze["pid"]))
    assert ("premmia", ontem().isoformat()) in banco.aprovacoes(con, doze["pid"], ontem(), ontem())


# ---------------------------------------------------------------- 2. dias que ficaram sem coleta

def test_acha_e_busca_os_dias_sem_coleta(con, doze, monkeypatch):
    ref = ontem()
    for n in range(1, 8):
        d = ref - timedelta(days=n)
        if n not in (2, 5):
            _coleta(con, doze["premmia"], "1", "1", d)
            _coleta(con, doze["pagbank"], "1", "1", d)
    banco.registrar_coleta(con, doze["pagbank"], ref - timedelta(days=5), "erro", 0, Decimal(0), "falhou")
    faltam = automacao.dias_sem_coleta(con, doze["pid"], ref)
    assert faltam == [ref - timedelta(days=5), ref - timedelta(days=2)]
    chamadas = []

    async def dias(c, pid, ds, **kw):
        chamadas.append((pid, ds))
        return []

    monkeypatch.setattr(rotina, "executar_dias", dias)
    assert asyncio.run(automacao.recuperar_buracos(con, ref)) == {doze["pid"]: faltam}
    assert chamadas == [(doze["pid"], faltam)]


# ---------------------------------------------------------------- 3. aviso só quando há algo a fazer

def test_aviso_do_dia_so_quando_ha_algo_a_fazer(con, doze):
    posto = banco.obter_posto(con, doze["pid"])
    _coleta(con, doze["premmia"], "500.00", "500.00")
    _coleta(con, doze["pagbank"], "900.00", "900.00")
    assert envio.precisa_avisar(con, posto, ontem()) is False
    banco.definir_avisar_todo_dia(con, True)
    assert envio.precisa_avisar(con, posto, ontem()) is True
    banco.definir_avisar_todo_dia(con, False)
    _coleta(con, doze["pagbank"], "900.00", "899.99")
    assert envio.precisa_avisar(con, posto, ontem()) is True


def test_resumo_semanal_uma_vez_por_semana(con, doze, monkeypatch):
    banco.inserir_canal(con, "telegram", {"chat_ids": [1]})
    segunda = date(2026, 11, 30)
    for n in range(7):
        d = date(2026, 11, 23) + timedelta(days=n)
        _coleta(con, doze["premmia"], "500.00", "500.00" if n else "480.00", d)
        _coleta(con, doze["pagbank"], "900.00", "900.00", d)
    enviados = []
    monkeypatch.setattr(envio, "_despachar", lambda canal, assunto, texto, anexo: enviados.append(texto))
    assert automacao.enviar_semanal(con, segunda) is True
    assert automacao.enviar_semanal(con, segunda) is False  # não repete
    [texto] = enviados
    assert texto.startswith("Logos Match — semana de 23/11 a 29/11/2026")
    assert "❌ Doze: PREMMIA 6/7 dias ok, 1 divergente(s) (-R$ 20,00)" in texto and "PAGBANK 7/7 dias ok" in texto


# ---------------------------------------------------------------- 6. planilha mensal

def test_planilha_mensal_para_o_diretor_e_a_contabilidade(con, doze, monkeypatch):
    _coleta(con, doze["premmia"], "500.00", "500.00", date(2026, 11, 10))
    banco.inserir_canal(con, "email", {"servidor": "s", "usuario": "u@x", "destinatarios": ["diretor@x.com"]})
    eid = repo.salvar_empresa(con, "52308604000284", "POSTO DOZE", "Doze", None, "PE", doze["pid"])
    repo.salvar_escritorio(con, "Contab", ["contadora@x.com"], 5, "enviar", "ambos", [eid])
    canais, contab = [], []
    monkeypatch.setattr(envio, "_despachar", lambda canal, assunto, texto, anexo: canais.append((assunto, anexo)))
    monkeypatch.setattr(email_smtp, "enviar_arquivos",
                        lambda canal, dest, assunto, texto, anexos: contab.append((dest, anexos)))
    [arquivo] = automacao.enviar_mensal(con, date(2026, 12, 1))
    assert arquivo.name == "Conferencia_Doze_2026-11.xlsx" and arquivo.exists()
    assert canais[0][0].startswith("Logos Match — conferência de 11/2026 — Doze") and canais[0][1] == arquivo
    assert contab == [(["contadora@x.com"], [arquivo])]
    assert automacao.enviar_mensal(con, date(2026, 12, 1)) == []  # uma vez só
    wb = load_workbook(arquivo)
    assert wb.sheetnames == ["Resumo", "Dia a dia", "Divergências", "Reincidência"]


def test_tela_liga_automacao_e_baixa_planilha(fab, con, doze):
    acesso.criar_usuario(con, "Admin", "admin", SENHA, Perfil.ADMINISTRADOR, [])
    _coleta(con, doze["premmia"], "500.00", "500.00")
    cli = TestClient(criar_app(fab), base_url="http://127.0.0.1", follow_redirects=False)
    tok = re.search(r'name="csrf" value="([^"]+)"', cli.get("/entrar").text).group(1)
    cli.post("/entrar", data={"login": "admin", "senha": SENHA, "csrf": tok})
    html = cli.get(f"/conferencia?posto_id={doze['pid']}").text
    assert "Aprovar sozinho" in html and "Baixar planilha do período" in html
    csrf = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    r = cli.post(f"/conferencia/automacao?posto_id={doze['pid']}", data={"csrf": csrf, "aprovar_auto": "1"})
    assert r.status_code == 303 and banco.obter_posto(con, doze["pid"])["aprovar_auto"] == 1
    x = cli.get(f"/conferencia/planilha?posto_id={doze['pid']}&atalho=7d")
    assert x.status_code == 200 and load_workbook(io.BytesIO(x.content)).sheetnames[0] == "Resumo"



# ---------------------------------------------------------------- Fase 1: re-conferência e correções

def _div(tipo="falta_no_webposto", ref="Premmia NSU 1", valor="30.00", correcao="Lançar no caixa de CAIO (299245)."):
    return {"tipo": tipo, "valor_esperado": Decimal(valor), "valor_encontrado": Decimal(0), "referencia": ref,
            "acao": "incluir", "correcao_pt": correcao, "dados": [{"lado": "Premmia", "nsu": ref.split()[-1]}]}


def test_ocorrencia_que_some_na_nova_conferencia_fica_como_corrigida(con, doze):
    banco.gravar_divergencias(con, doze["pid"], ontem(), "premmia", [_div(ref="Premmia NSU 1"), _div(ref="Premmia NSU 2")])
    banco.gravar_divergencias(con, doze["pid"], ontem(), "premmia", [_div(ref="Premmia NSU 2")])  # NSU 1 foi corrigido
    rows = {r["referencia"]: r for r in con.execute("SELECT * FROM divergencia")}
    assert rows["Premmia NSU 2"]["situacao"] == "aberta"
    assert rows["Premmia NSU 1"]["situacao"] == "resolvida" and rows["Premmia NSU 1"]["resolvida_por"] is None
    assert rows["Premmia NSU 1"]["resolucao_motivo"].startswith("Corrigido no webPosto")
    banco.gravar_divergencias(con, doze["pid"], ontem(), "premmia", [_div(ref="Premmia NSU 2")])
    assert con.execute("SELECT COUNT(*) FROM divergencia").fetchone()[0] == 2  # histórico não duplica
    banco.gravar_divergencias(con, doze["pid"], ontem(), "premmia", [], conferido=False)  # coleta com erro
    assert con.execute("SELECT COUNT(*) FROM divergencia").fetchone()[0] == 0


def test_reconfere_os_dias_com_ocorrencia_aberta(con, doze, monkeypatch):
    d1, d2 = ontem() - timedelta(days=3), ontem() - timedelta(days=20)
    banco.gravar_divergencias(con, doze["pid"], d1, "premmia", [_div()])
    banco.gravar_divergencias(con, doze["pid"], d2, "premmia", [_div()])  # fora dos 15 dias
    chamadas = []

    async def dias(c, pid, ds, **kw):
        chamadas.append((pid, ds))
        return []

    monkeypatch.setattr(rotina, "executar_dias", dias)
    assert asyncio.run(automacao.reconferir(con, ontem())) == {doze["pid"]: [d1]}


def test_lista_de_correcoes_para_o_gerente(con, doze, monkeypatch):
    banco.inserir_canal(con, "telegram", {"chat_ids": [1], "postos": [doze["pid"]]})
    d1 = ontem() - timedelta(days=1)
    banco.gravar_divergencias(con, doze["pid"], d1, "premmia", [_div(ref="Premmia NSU 6F3PFVP5")])
    enviados = []
    monkeypatch.setattr(envio, "_despachar", lambda canal, assunto, texto, anexo: enviados.append(texto))
    hoje = ontem() + timedelta(days=1)
    assert automacao.enviar_correcoes(con, hoje) == 1 and automacao.enviar_correcoes(con, hoje) == 0
    texto = enviados[0]
    assert texto.startswith("Logos Match — correções pendentes — Doze") and "1 incluir no webposto" in texto
    assert f"{d1:%d/%m} PREMMIA NSU 6F3PFVP5: Lançar no caixa de CAIO (299245)." in texto
    assert "fecha sozinho" in texto
