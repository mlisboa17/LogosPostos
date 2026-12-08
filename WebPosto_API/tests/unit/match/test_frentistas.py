import re
from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from apps.match import acesso, banco, frentistas
from apps.match.acesso import Perfil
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
    monkeypatch.setenv("LOGOS_MATCH_DIR", str(tmp_path / "dados"))
    caminho = tmp_path / "m.db"
    banco.conectar(caminho).close()
    return lambda: banco.conectar(caminho)


@pytest.fixture
def con(fab):
    c = fab()
    yield c
    c.close()


def _div(quem, acao, valor="40.00", ref="cartão 1", alterar=()):
    dados = [{"lado": "Alterar", "campo": c, "de": de, "para": para} for c, de, para in alterar]
    return {"tipo": "sobra_no_webposto" if acao == "excluir" else "falta_no_webposto", "responsavel": quem, "acao": acao,
            "valor_esperado": Decimal(0) if acao == "excluir" else Decimal(valor),
            "valor_encontrado": Decimal(valor) if acao == "excluir" else Decimal(0), "referencia": ref, "dados": dados}


@pytest.fixture
def doze(con):
    pid = banco.inserir_posto(con, "Posto Doze", "Doze", None, 74014)
    d = ontem()
    banco.gravar_divergencias(con, pid, d, "pagbank_edi", [
        _div("MARIA (9)", "excluir", "69.99", "cartão 1"),
        _div("MARIA (9)", "excluir", "30.11", "cartão 2"),
        _div("JOSÉ (7)", "alterar", "100.00", "cartão 3", [("Autorização", "3123123", "291347"), ("Hora", "01:00", "08:16")]),
        _div("JOSÉ (7)", "alterar", "160.00", "cartão 4", [("Autorização", "12312321", "455848"), ("Hora", "00:00", "13:13")]),
        _div("JOSÉ (7)", "alterar", "35.00", "cartão 5", [("Hora", "12:00", "11:48")]),
        _div("funcionário não identificado", "analisar", "80.00", "cartão 6"),
        _div("CAIO (5)", "vincular", "200.00", "cartão 7")])  # mesma venda: não conta
    return pid


def test_autorizacao_inventada():
    assert all(frentistas.autorizacao_inventada(x) for x in ("3123123", "12312321", "321321312", "02112026A", "999999"))
    assert not any(frentistas.autorizacao_inventada(x) for x in ("576343", "855995", "M27873", "291347", "—", None))


def test_painel_por_frentista_e_padroes(con, doze):
    p = frentistas.montar(con, [doze], ontem() - timedelta(days=6), ontem())
    por = {f.nome: f for f in p.frentistas}
    assert set(por) == {"MARIA (9)", "JOSÉ (7)"} and p.sem_frentista == 1
    assert por["MARIA (9)"].por_acao == {"excluir": 2} and por["MARIA (9)"].valor == Decimal("100.10")
    assert por["JOSÉ (7)"].erros == {"Autorização": 2, "Hora": 3} and por["JOSÉ (7)"].autorizacoes_inventadas == 2
    titulos = {(pd.frentista, pd.titulo, pd.gravidade) for pd in p.padroes}
    assert ("MARIA (9)", "Lançamentos sem venda na maquininha", "alto") in titulos
    assert ("JOSÉ (7)", "Autorização digitada sem conferir", "medio") in titulos
    assert ("JOSÉ (7)", "Lançamentos manuais com a hora errada", "medio") in titulos
    assert p.padroes[0].gravidade == "alto"


def test_tela_frentistas_com_filtros(fab, con, doze):
    acesso.criar_usuario(con, "Admin", "admin", SENHA, Perfil.ADMINISTRADOR, [])
    cli = TestClient(criar_app(fab), base_url="http://127.0.0.1", follow_redirects=False)
    tok = re.search(r'name="csrf" value="([^"]+)"', cli.get("/entrar").text).group(1)
    cli.post("/entrar", data={"login": "admin", "senha": SENHA, "csrf": tok})
    html = cli.get(f"/frentistas?posto_id={doze}&atalho=7d").text
    for trecho in ('href="/frentistas"', "PADRÕES A CONFERIR", "Lançamentos sem venda na maquininha", "MARIA (9)",
                   "JOSÉ (7)", "autorização inventada · 2", "Período:", "Últimos 7 dias"):
        assert trecho in html, trecho
    vazio = cli.get(f"/frentistas?inicio={(ontem() - timedelta(days=60)).isoformat()}&fim={(ontem() - timedelta(days=50)).isoformat()}").text
    assert "Nenhuma ocorrência com frentista identificado" in vazio


def test_resumo_semanal_traz_os_padroes(con, doze, monkeypatch):
    from apps.match import automacao
    from apps.match.canais import envio
    banco.inserir_canal(con, "telegram", {"chat_ids": [1]})
    enviados = []
    monkeypatch.setattr(envio, "_despachar", lambda canal, assunto, texto, anexo: enviados.append(texto))
    segunda = ontem() + timedelta(days=7 - ontem().weekday())
    automacao.enviar_semanal(con, segunda)
    assert "Padrões a conferir" in enviados[0] and "MARIA (9): Lançamentos sem venda na maquininha" in enviados[0]
