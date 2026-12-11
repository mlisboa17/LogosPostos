import re
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from apps.match import acesso, auditoria_banco as ab, auditoria_semana as aud, banco
from apps.match.acesso import Perfil
from apps.match.extratos import entrada
from apps.match.painel import criar_app
from src.modules.cash_reconciliation import config as cfg
from src.modules.cash_reconciliation.adapters.extrato_reader import ler_ofx
from src.shared import segredos

SENHA = "senha-forte-1"
INI, FIM = date(2026, 11, 30), date(2026, 12, 6)


@pytest.fixture(autouse=True)
def _limpa(monkeypatch):
    monkeypatch.setattr(entrada.time, "sleep", lambda _: None)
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


def ofx_bb(transacoes, conta="56818-3", encoding="iso-8859-1", inicio="20261130", fim="20261207") -> bytes:
    """Extrato do Banco do Brasil no formato SGML 1.02 (como o internet banking exporta)."""
    corpo = "".join(
        f"<STMTTRN>\n<TRNTYPE>{'CREDIT' if Decimal(v) > 0 else 'DEBIT'}\n<DTPOSTED>{d}120000[-3:BRT]\n<TRNAMT>{v}\n"
        f"<FITID>{fit}\n<NAME>{nome}\n<MEMO>{memo}\n</STMTTRN>\n"
        for d, v, fit, nome, memo in transacoes)
    texto = (f"OFXHEADER:100\nDATA:OFXSGML\nVERSION:102\nENCODING:USASCII\nCHARSET:1252\n\n<OFX>\n<BANKMSGSRSV1><STMTTRNRS><STMTRS>"
             f"\n<BANKACCTFROM>\n<BANKID>1\n<BRANCHID>3355-2\n<ACCTID>{conta}\n<ACCTTYPE>CHECKING\n</BANKACCTFROM>\n"
             f"<BANKTRANLIST>\n<DTSTART>{inicio}\n<DTEND>{fim}\n{corpo}</BANKTRANLIST>\n<LEDGERBAL>\n<BALAMT>1000.00\n"
             f"<DTASOF>{fim}\n</LEDGERBAL>\n<AVAILBAL>\n<BALAMT>950.00\n<DTASOF>{fim}\n</AVAILBAL>\n</STMTRS></STMTTRNRS></BANKMSGSRSV1>\n</OFX>\n")
    return texto.encode(encoding)


TRANSACOES_OK = [
    ("20261201", "1000.00", "f1", "Dep dinheiro Bco 24h", "01/12 08:30 POSTO BR SHOPPING ATMR"),   # sangrias de 30/11
    ("20261202", "500.00", "f2", "Dep dinheiro ATM", "02/12 09:10 AG 3355"),                         # sangrias de 01/12
    ("20261203", "2500.00", "f3", "PagSeguro Internet", "Transferência recebida"),
    ("20261203", "-35.90", "f4", "Tarifa Pacote Serviços", "Cesta"),
    ("20261204", "-12.37", "f5", "Juros Saldo Devedor", "Juros"),
    ("20261205", "-300.00", "f6", "Transferência enviada", "para conta 2"),
    ("20261207", "250.00", "f7", "Dep dinheiro Bco 24h", "07/12 10:00 POSTO BR SHOPPING ATMR"),  # sangrias do domingo
]
SANGRIAS = {"2026-11-30": Decimal("1000"), "2026-12-01": Decimal("500"), "2026-12-06": Decimal("250")}


def _posto_com_conta(con):
    pid = banco.inserir_posto(con, "AP Casa Caiada", "Casa Caiada", None, 5555)
    con.execute("INSERT INTO conta_bancaria(posto_id, banco, agencia, conta_sufixo, cd_conta_webposto) VALUES (?,?,?,?,?)",
                (pid, "BB", "3355-2", "6818-3", 17837))
    con.commit()
    return pid


def _importar(con, conteudo: bytes, nome="bb.ofx"):
    from datetime import datetime
    from apps.match import caminhos
    pasta = caminhos.extratos(con) / "Entrada"
    pasta.mkdir(parents=True, exist_ok=True)
    (pasta / nome).write_bytes(conteudo)
    return entrada.processar_pasta(con, datetime(2026, 12, 8, 9, 0))


def test_ofx_bb_encodings_e_campos():
    for enc in ("iso-8859-1", "cp1252", "utf-8"):
        e = ler_ofx(ofx_bb([("20261201", "10.00", "a", "Dep dinheiro", "Transferência çã")], encoding=enc))
        assert e.banco == "BB" and e.agencia == "3355-2" and e.conta_sufixo == "6818-3"
        assert e.inicio == date(2026, 11, 30) and e.fim == date(2026, 12, 7)
        assert e.lancamentos[0].fitid == "a" and "çã" in e.lancamentos[0].descricao
        assert e.saldo == Decimal("1000.00") and e.saldo_em == date(2026, 12, 7) and e.saldo_disponivel == Decimal("950.00")


def test_importacao_idempotente_por_fitid(con):
    _posto_com_conta(con)
    _importar(con, ofx_bb(TRANSACOES_OK))
    _importar(con, ofx_bb(TRANSACOES_OK + [("20261206", "-1.00", "f8", "Tarifa", "x")]), "bb2.ofx")  # repete 7 e traz 1 nova
    assert con.execute("SELECT COUNT(*) FROM extrato_linha").fetchone()[0] == 8


def test_cruzamento_tudo_certo(con):
    pid = _posto_com_conta(con)
    _importar(con, ofx_bb(TRANSACOES_OK))
    b = ab.montar_banco(con, pid, INI, FIM, SANGRIAS, usa_pagbank=True)
    assert b["dinheiro"]["status"] == ab.TUDO_CERTO and b["dinheiro"]["diferenca"] == 0
    assert b["dinheiro"]["depositado"] == Decimal("1750")  # inclui o depósito de segunda (D+1 do domingo)
    assert b["pagbank"]["total"] == Decimal("2500") and b["pagbank"]["status"] == ab.INFORMATIVO
    assert b["tarifas"]["total"] == Decimal("48.27") and len(b["tarifas"]["lancamentos"]) == 2
    assert b["contas"][0]["saldo"] == Decimal("1000.00") and b["contas"][0]["saldo_em"] == "2026-12-07"
    estados = {v["nome"]: v["estado"] for v in ab.verificacoes(b)}
    assert set(estados.values()) == {"ok"}


def test_cruzamento_divergencia_e_sem_extrato(con):
    pid = _posto_com_conta(con)
    assert ab.montar_banco(con, pid, INI, FIM, SANGRIAS, True)["dinheiro"]["status"] == ab.SEM_EXTRATO
    _importar(con, ofx_bb([t for t in TRANSACOES_OK if t[2] not in ("f2", "f3")]))  # sem o depósito de 02/12 e sem PagBank
    b = ab.montar_banco(con, pid, INI, FIM, SANGRIAS, usa_pagbank=True)
    assert b["dinheiro"]["status"] == ab.DIVERGENCIA and b["dinheiro"]["diferenca"] == Decimal("-500")
    assert "sem depósito" in b["dinheiro"]["motivo"]
    assert [x["dia"] for x in b["dinheiro"]["dias"] if x["diferenca"]] == ["2026-12-01"]
    assert b["pagbank"]["status"] == ab.DIVERGENCIA
    estados = {v["nome"]: v["estado"] for v in ab.verificacoes(b)}
    assert estados["Banco: dinheiro das sangrias depositado (D+1)"] == "erro"
    assert estados["Banco: transferências do PagBank"] == "alerta"


def test_deposito_a_mais_e_transferencia_entre_contas(con):
    pid = _posto_com_conta(con)
    con.execute("INSERT INTO conta_bancaria(posto_id, banco, agencia, conta_sufixo, cd_conta_webposto) VALUES (?,?,?,?,?)",
                (pid, "BB", "3355-2", "9999-9", 1))
    con.commit()
    _importar(con, ofx_bb(TRANSACOES_OK + [("20261203", "800.00", "f9", "Dep dinheiro ATM", "cofre")]))
    _importar(con, ofx_bb([("20261205", "300.00", "g1", "Transferência recebida", "da conta 1")], conta="9999-9"), "bb_conta2.ofx")
    b = ab.montar_banco(con, pid, INI, FIM, SANGRIAS, usa_pagbank=True)
    assert b["dinheiro"]["diferenca"] == Decimal("800") and "a mais" in b["dinheiro"]["motivo"]
    assert {v["nome"]: v["estado"] for v in ab.verificacoes(b)}["Banco: dinheiro das sangrias depositado (D+1)"] == "alerta"
    assert sorted(l["valor"] for l in b["internas"]) == [Decimal("-300"), Decimal("300")]


def test_notas_de_saida():
    bruto = {"nfce": [{"vendaCodigo": 1, "protocoloAutorizacao": "p", "situacao": "Autorizada", "numeroDocumento": 10},
                      {"vendaCodigo": 2, "protocoloAutorizacao": "p", "situacao": "Autorizada", "numeroDocumento": 11},
                      {"vendaCodigo": 9, "protocoloCancelamento": "c", "situacao": "Cancelada", "numeroDocumento": 12}],
             "vendas": [{"vendaCodigo": 1, "totalVenda": 100.0, "cancelada": "N", "modeloDocumento": "65"},
                        {"vendaCodigo": 2, "totalVenda": 50.5, "cancelada": "N", "modeloDocumento": "65"}],
             "nfe": [{"numeroDocumento": 77, "serieDocumento": 1, "dataEmissao": "2026-12-02", "totalNota": 1500.0,
                      "statusDocumento": "Autorizada"}]}
    s = aud.montar_saida(bruto)
    assert s["nfce_autorizadas"] == 2 and s["nfce_valor"] == Decimal("150.5") and s["vendas_sem_nfce"] == 0
    assert s["por_situacao"] == {"Autorizada": 2, "Cancelada": 1} and s["nfe_valor"] == Decimal("1500")
    verif = {v["nome"]: v["estado"] for v in s["verificacoes"]}
    assert verif == {"Toda venda com NFC-e autorizada": "ok", "NFC-e canceladas ou inutilizadas": "alerta"}
    bruto["vendas"].append({"vendaCodigo": 3, "totalVenda": 30.0, "cancelada": "N", "modeloDocumento": "65"})
    s = aud.montar_saida(bruto)
    assert s["vendas_sem_nfce"] == 1 and {v["nome"]: v["estado"] for v in s["verificacoes"]}["Toda venda com NFC-e autorizada"] == "erro"


def test_tela_envia_ofx_e_cruza_a_semana(fab, con, monkeypatch):
    from tests.unit.match.test_auditoria_semana import _agua, _estoque, _semana
    acesso.criar_usuario(con, "Diretor", "admin", SENHA, Perfil.ADMINISTRADOR, [])
    pid = _posto_com_conta(con)

    async def falso(*a):
        return _semana()

    async def est(*a):
        return _estoque()

    async def agua(*a):
        return _agua()

    async def saida(*a):
        return {"nfce": [], "vendas": [], "nfe": []}
    for nome, f in (("_coletar", falso), ("_coletar_estoque", est), ("_coletar_agua", agua), ("_coletar_saida", saida)):
        monkeypatch.setattr(aud, nome, f)
    aud.gerar(con, banco.obter_posto(con, pid), INI, FIM)
    assert aud.ler(con, pid, INI).dados["banco"]["dinheiro"]["status"] == ab.SEM_EXTRATO
    cli = TestClient(criar_app(fab), base_url="http://127.0.0.1", follow_redirects=False)
    tok = re.search(r'name="csrf" value="([^"]+)"', cli.get("/entrar").text).group(1)
    cli.post("/entrar", data={"login": "admin", "senha": SENHA, "csrf": tok})
    html = cli.get(f"/auditoria-semana?posto_id={pid}&inicio=2026-11-30").text
    assert "BANCO (EXTRATO OFX)" in html and "Enviar extrato OFX" in html and "NOTAS DE SAÍDA" in html
    csrf = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    r = cli.post("/auditoria-semana/extrato", data={"csrf": csrf, "posto_id": pid, "inicio": "2026-11-30"},
                 files={"ofx": ("extrato bb.ofx", ofx_bb(TRANSACOES_OK), "application/octet-stream")})
    assert r.headers["location"].endswith("ok=extrato_ok"), r.text[:300]
    dados = aud.ler(con, pid, INI).dados
    assert dados["banco"]["pagbank"]["total"] == Decimal("2500")
    assert any(v["nome"].startswith("Banco:") for v in dados["verificacoes"])
    r = cli.post("/auditoria-semana/extrato", data={"csrf": csrf, "posto_id": pid, "inicio": "2026-11-30"},
                 files={"ofx": ("x.ofx", b"isto nao e ofx", "application/octet-stream")})
    assert r.status_code == 400
