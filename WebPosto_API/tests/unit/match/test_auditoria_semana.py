import re
from datetime import date
from decimal import Decimal
from decimal import Decimal as D
from types import SimpleNamespace as N

import pytest
from fastapi.testclient import TestClient

from apps.match import acesso, auditoria_semana as aud, banco
from apps.match.acesso import Perfil
from apps.match.painel import criar_app
from src.modules.cash_reconciliation import config as cfg
from src.shared import segredos

SENHA = "senha-forte-1"
INI, FIM = date(2026, 11, 30), date(2026, 12, 6)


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


def _mod(rotulo, prefixo, apres, apur):
    return N(rotulo=rotulo, modalidade=prefixo, apresentado=D(apres), apurado=D(apur), diferenca=D(apres) - D(apur))


def _caixa(cod, dia, operador, consolidado, dinheiro, sangrias, vales=(), despesas=(), alertas=()):
    c = N(codigo=cod, data=dia, turno="1", centro_custo=None, funcionario_codigo=operador, fechado=True,
          consolidado=consolidado)
    mods = (_mod("Dinheiro", "dinheiro", *dinheiro), _mod("Cartão", "cartao", "500", "500"))
    return N(caixa=c, modalidades=mods, quebra=sum((m.diferenca for m in mods), D(0)),
             sangrias=tuple(N(codigo=cod * 10 + i, caixa_codigo=cod, valor=D(v)) for i, v in enumerate(sangrias)),
             vales=tuple(vales), vales_falta=(), despesas=tuple(despesas),
             alertas=tuple(N(codigo=a, severidade=N(value="vermelho"), mensagem=a) for a in alertas))


def _semana():
    desp = [N(codigo=1, plano_conta_nome="DESPESAS DONA ELIANE", descricao="ref pilates eliane", valor=D("200")),
            N(codigo=2, plano_conta_nome="PEDREIRO", descricao="oleo moto pedreiro", valor=D("42")),
            N(codigo=3, plano_conta_nome=None, descricao="gelo", valor=D("30")),
            N(codigo=4, plano_conta_nome="MATERIAL ESCRITORIO", descricao="bobina", valor=D("135"))]
    vales = [N(codigo=1, funcionario_codigo=7, caixa_codigo=1, origem="Vale", valor=D("-300")),
             N(codigo=2, funcionario_codigo=7, caixa_codigo=1, origem="Falta de Caixa", valor=D("-5"))]
    caixas = [_caixa(1, INI, 7, True, ("1000", "1000"), ["600", "400"], vales, desp),
              _caixa(2, date(2026, 12, 1), 9, False, ("770", "800"), ["770"], alertas=["SANGRIA_ALTERADA"])]
    abast = [N(valor=D("2000"), frentista=7), N(valor=D("6000"), frentista=9)]
    return N(caixas=caixas), abast, {7: "HENRIQUE", 9: "MARIA"}


def test_monta_checklist_frentistas_e_despesas():
    d = aud.montar(*_semana(), [p.strip() for p in aud.SOCIOS_PADRAO.split(",")])
    verif = {v["nome"]: v["estado"] for v in d["verificacoes"]}
    assert verif["Caixas consolidados"] == "erro"
    assert verif["Dinheiro apurado × sangrias"] == "erro"           # esperado 1.800, sangrias 1.770
    assert verif["Despesas do caixa (sem sócios) até 1,0% das vendas"] == "erro"  # 207 / 8.000 = 2,6% (sócios 200 à parte)
    assert verif["Despesas dentro do padrão do posto"] == "ok"  # sem histórico ainda
    assert verif["Despesas sem categoria"] == "erro"
    assert verif["Vales até 10% das vendas do frentista"] == "erro"  # HENRIQUE 300/2.000 = 15%
    assert verif["Sangrias alteradas depois de lançadas"] == "alerta"
    grupos = {g["nome"]: g["total"] for g in d["despesas"]["grupos"]}
    assert grupos == {"Sócios": D("200"), "Veículos e combustível de funcionários": D("42"), "Sem categoria": D("30"),
                      "Operacionais": D("135")}
    henrique = next(f for f in d["frentistas"] if f["nome"] == "HENRIQUE (7)")
    assert henrique["vale"] == D("300") and henrique["falta"] == D("5") and henrique["alerta_vale"]
    assert [x["sangrias"] - x["apurado"] for x in d["dinheiro"]["por_dia"]] == [D(0), D(-30)]


def test_grupo_despesa_respeita_as_palavras_dos_socios():
    socios = ["MARCIO", "MOISES"]
    assert aud.grupo_despesa("MARCIO CARRO", "REF. ABASTECIMENTO MARCIO", socios) == "Sócios"  # sócio antes de veículo
    assert aud.grupo_despesa("SR. MOISES", "cota", socios) == "Sócios"
    assert aud.grupo_despesa("DESPESA POSTO", "REF GASOLINA BRUNO", socios) == "Veículos e combustível de funcionários"
    assert aud.grupo_despesa("AGUA PARA CONSUMO", "agua loja", socios) == "Operacionais"


def test_tela_gera_aprova_e_telegram(fab, con, monkeypatch):
    acesso.criar_usuario(con, "Diretor", "admin", SENHA, Perfil.ADMINISTRADOR, [])
    pid = banco.inserir_posto(con, "AP Casa Caiada", "Casa Caiada", None, 5555)

    async def falso(cod, i, f):
        assert (cod, i, f) == (5555, INI, FIM)
        return _semana()
    monkeypatch.setattr(aud, "_coletar", falso)

    async def estoque_falso(cod, i, f):
        return _estoque()
    monkeypatch.setattr(aud, "_coletar_estoque", estoque_falso)

    async def agua_falsa(cod, i, f):
        return _agua()
    monkeypatch.setattr(aud, "_coletar_agua", agua_falsa)
    monkeypatch.setattr(aud, "_coletar_saida", _saida_falsa)
    cli = TestClient(criar_app(fab), base_url="http://127.0.0.1", follow_redirects=False)
    tok = re.search(r'name="csrf" value="([^"]+)"', cli.get("/entrar").text).group(1)
    cli.post("/entrar", data={"login": "admin", "senha": SENHA, "csrf": tok})
    html = cli.get(f"/auditoria-semana?posto_id={pid}&inicio=2026-12-02").text
    assert 'href="/auditoria-semana"' in html and "ainda não foi gerada" in html and "30/11 a 06/12/2026" in html
    csrf = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    r = cli.post("/auditoria-semana/gerar", data={"csrf": csrf, "posto_id": pid, "inicio": "2026-11-30"})
    assert r.headers["location"].endswith("ok=gerada")
    html = cli.get(f"/auditoria-semana?posto_id={pid}&inicio=2026-11-30").text
    for trecho in ("CHECKLIST DA SEMANA", "Caixas consolidados", "não confere", "HENRIQUE (7)", "Sócios",
                   "DESPESAS DONA ELIANE", "TANQUES E NOTAS FISCAIS", "GASOLINA COMUM", "DISTRIBUIDORA",
                   "ÁGUA PARA REVENDA", "AGUA INDAIA 20LT", "estoque negativo",
                   "Aprovar a semana"):
        assert trecho in html, trecho
    cli.post("/auditoria-semana/aprovar", data={"csrf": csrf, "posto_id": pid, "inicio": "2026-11-30",
                                                 "observacao": "Caixas 05 e 06 consolidados na segunda."})
    reg = aud.ler(con, pid, INI)
    assert reg.aprovado_por == "Diretor" and reg.observacao.startswith("Caixas 05")
    banco.inserir_canal(con, "telegram", {"chat_ids": [1]})
    from apps.match.canais import envio
    enviados = []
    monkeypatch.setattr(envio, "_despachar", lambda canal, assunto, texto, anexo: enviados.append(texto))
    assert aud.enviar_semana(con, date(2026, 12, 7)) and not aud.enviar_semana(con, date(2026, 12, 7))
    assert "Auditoria da semana — Casa Caiada — 30/11 a 06/12/2026" in enviados[0] and "Despesas dos sócios" in enviados[0]
    assert aud.ler(con, pid, INI).aprovado_por == "Diretor"  # regerar mantém a aprovação


def test_limite_sem_socios_e_historico_do_posto():
    sem = aud.montar(*_semana(), ["ELIANE"], limite=Decimal("0.03"), historico=[Decimal("0.01"), Decimal("0.012")])
    verif = {v["nome"]: v for v in sem["verificacoes"]}
    assert verif["Despesas do caixa (sem sócios) até 3,0% das vendas"]["estado"] == "ok"   # 2,6% < 3%
    assert "Sócios à parte: R$ 200,00" in verif["Despesas do caixa (sem sócios) até 3,0% das vendas"]["detalhe"]
    assert verif["Despesas dentro do padrão do posto"]["estado"] == "alerta"              # 2,6% > 1,1% × 1,3
    assert sem["despesas"]["sem_socios"] == Decimal("207")


def _estoque():
    lmc = [{"lmcCodigo": n, "produtoLmcCodigo": 1, "produtoCodigo": [77], "lmcTanque": [{"tanqueCodigo": 9}], "dataMovimento": f"2026-12-0{n}", "abertura": 8000 - n * 1000,
            "entrada": 0, "saida": 1000, "perdaSobra": -10 if n == 2 else 0, "escritural": 7000 - n * 1000,
            "fechamento": 7000 - n * 1000} for n in range(1, 4)]
    return {"lmc": lmc + lmc[:1], "tanques": [{"produtoCodigo": 77, "nome": "GASOLINA COMUM", "tanqueCodigo": 9}],
            "manifestacoes": [{"chaveDocumento": "A", "tipoProduto": "Combustível", "valor": 19137.15, "dataEmissao": "2026-12-01",
                               "razaoSocialFornecedor": "DISTRIBUIDORA", "cnpjFornecedor": "1" * 14, "situacaoManifestacao": 1},
                              {"chaveDocumento": "B", "tipoProduto": "Produto", "valor": 75.0, "dataEmissao": "2026-11-17",
                               "razaoSocialFornecedor": "BEBIDAS", "cnpjFornecedor": "2" * 14, "situacaoManifestacao": 0},
                              {"chaveDocumento": "C", "tipoProduto": "Combustível", "valor": 5.0, "dataEmissao": "2026-11-20"}],
            "chaves_entrada": {"C"}}


def test_estoque_tanque_e_notas_sem_entrada():
    e = aud.montar_estoque(_estoque())
    t = e["tanques"][0]
    assert t["produto"] == "GASOLINA COMUM" and t["saidas"] == Decimal(3000) and t["perda_sobra"] == Decimal(-10)
    assert t["abertura"] == Decimal(7000) and t["medido"] == Decimal(4000)  # linha repetida da rota não conta 2 vezes
    assert t["fora"] is False                                                # 10 L de 3.000 = 0,33%
    verif = {v["nome"]: v["estado"] for v in e["verificacoes"]}
    assert verif["NF-e de combustível com entrada no webPosto"] == "erro"
    assert verif["NF-e de produtos com entrada no webPosto"] == "alerta"
    assert verif["Tanques: perdas e sobras até 0,6% do vendido"] == "ok"
    assert [n["chave"] for n in e["notas_sem_entrada"]] == ["A", "B"]       # combustível primeiro


def _agua():
    return {"produtos": {1: "AGUA SANTA CLARA 20LT", 2: "AGUA INDAIA 20LT"},
            "saldos": {"2026-11-29": {1: 10, 2: 1}, "2026-11-30": {1: 5, 2: -1}, "2026-12-01": {1: 0, 2: 0}},
            "compras": [{"produtoCodigo": 1, "dataEntrada": "2026-11-27", "quantidade": 20, "totalCompra": 120.0},
                        {"produtoCodigo": 2, "dataEntrada": "2026-12-01", "quantidade": 1, "totalCompra": 6.0}],
            "vendas": [{"produtoCodigo": 1, "dataMovimento": "2026-12-01", "quantidade": 5, "totalVenda": 45.0, "totalCusto": 30.0},
                       {"produtoCodigo": 2, "dataMovimento": "2026-11-30", "quantidade": 2, "totalVenda": 18.0, "totalCusto": 12.0}]}


def test_produtos_agua_pega_o_grupo_dos_galoes():
    prods = [{"produtoCodigo": 1, "nome": "AGUA SANTA CLARA 20LT", "grupoCodigo": 5},
             {"produtoCodigo": 2, "nome": "AGUA INDAIA 10LT", "grupoCodigo": 5},
             {"produtoCodigo": 3, "nome": "AGUA DESTILADA", "grupoCodigo": 9},
             {"produtoCodigo": 4, "nome": "AGUA SANITARIA CLORITO 1LT", "grupoCodigo": 9},
             {"produtoCodigo": 5, "nome": "OLEO 1LT", "grupoCodigo": 5},
             {"produtoCodigo": 6, "nome": "AGUA MINERAL CRYSTAL 1,5L", "grupoCodigo": 5}]
    assert aud.produtos_agua(prods) == {1: "AGUA SANTA CLARA 20LT", 2: "AGUA INDAIA 10LT"}
    assert aud.marca("AGUA PRATA DO VALE 20LT") == "PRATA DO VALE" and aud.marca("AGUA SANTA CLARA 20LT PET") == "SANTA CLARA"


def test_agua_pago_sem_nota_e_estoque_negativo():
    despesas = [{"dia": "2026-11-30", "plano": "COMPRA DE AGUA RETORNAVEL PARA REVENDA", "descricao": "pagamento santa clara", "valor": Decimal("120")},
                {"dia": "2026-12-01", "plano": "LUBRIFICANTES / PRODUTOS PISTA", "descricao": "ref pagamento indaia", "valor": Decimal("50")},
                {"dia": "2026-12-01", "plano": "AGUA PARA CONSUMO", "descricao": "agua loja", "valor": Decimal("9")}]
    a = aud.montar_agua(_agua(), despesas, INI)
    marcas = {m["marca"]: m for m in a["marcas"]}
    assert not marcas["SANTA CLARA"]["sem_nota"] and marcas["INDAIA"]["sem_nota"]  # 50 pagos, nota de 6
    indaia = next(p for p in a["produtos"] if p["produto"] == "AGUA INDAIA 20LT")
    assert indaia["negativos"] == ["2026-11-30"] and indaia["compras"] == 1 and indaia["vendas"] == 2
    santa = next(p for p in a["produtos"] if p["produto"] == "AGUA SANTA CLARA 20LT")
    assert santa["compras"] == 0 and santa["zerados_com_venda"] == ["2026-12-01"]  # nota de 27/11 é de antes da semana
    verif = {v["nome"]: v["estado"] for v in a["verificacoes"]}
    assert verif == {"Água paga no caixa com nota de entrada": "erro", "Água sem estoque negativo": "erro",
                     "Água sem ajuste manual de estoque": "alerta"}  # santa clara: 10 - 5 vendidos = 5, mas fechou em 0
    assert santa["ajuste"] == -5


def test_contagem_fisica_dos_galoes(fab, con, monkeypatch):
    acesso.criar_usuario(con, "Diretor", "admin", SENHA, Perfil.ADMINISTRADOR, [])
    pid = banco.inserir_posto(con, "AP Casa Caiada", "Casa Caiada", None, 5555)
    acesso.criar_usuario(con, "Gerente", "gerente", SENHA, Perfil.GERENTE, [pid])

    async def falso(cod, i, f):
        return _semana()

    async def estoque_falso(cod, i, f):
        return _estoque()

    async def agua_falsa(cod, i, f):
        return _agua()
    monkeypatch.setattr(aud, "_coletar", falso)
    monkeypatch.setattr(aud, "_coletar_estoque", estoque_falso)
    monkeypatch.setattr(aud, "_coletar_agua", agua_falsa)
    monkeypatch.setattr(aud, "_coletar_saida", _saida_falsa)
    aud.gerar(con, banco.obter_posto(con, pid), INI, FIM)
    verif = {v["nome"]: v["estado"] for v in aud.ler(con, pid, INI).dados["verificacoes"]}
    assert verif["Contagem física dos galões"] == "alerta"  # ainda não contado
    cli = TestClient(criar_app(fab), base_url="http://127.0.0.1", follow_redirects=False)
    tok = re.search(r'name="csrf" value="([^"]+)"', cli.get("/entrar").text).group(1)
    cli.post("/entrar", data={"login": "gerente", "senha": SENHA, "csrf": tok})
    html = cli.get(f"/auditoria-semana?posto_id={pid}&inicio=2026-11-30").text
    assert "Contagem física dos galões em 06/12/2026" in html and 'name="galao_1"' in html
    csrf = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    r = cli.post("/auditoria-semana/contagem", data={"csrf": csrf, "posto_id": pid, "inicio": "2026-11-30",
                                                     "galao_1": "0", "galao_2": "3"})
    assert r.headers["location"].endswith("ok=contagem")
    dados = aud.ler(con, pid, INI).dados
    santa = next(p for p in dados["agua"]["produtos"] if p["codigo"] == 1)
    indaia = next(p for p in dados["agua"]["produtos"] if p["codigo"] == 2)
    assert santa["contado"] == 0 and not santa["diferenca_contagem"]
    assert indaia["contado"] == 3 and indaia["diferenca_contagem"] == 3   # sistema 0, contou 3
    verif = {v["nome"]: v for v in dados["verificacoes"]}
    assert verif["Contagem física dos galões"]["estado"] == "erro" and "AGUA INDAIA 20LT: contado 3, sistema 0 (+3)" in verif["Contagem física dos galões"]["detalhe"]
    assert sum(v["nome"] == "Contagem física dos galões" for v in dados["verificacoes"]) == 1
    aud.gerar(con, banco.obter_posto(con, pid), INI, FIM)  # atualizar mantém a contagem
    assert next(p for p in aud.ler(con, pid, INI).dados["agua"]["produtos"] if p["codigo"] == 2)["contado"] == 3
    r = cli.post("/auditoria-semana/contagem", data={"csrf": csrf, "posto_id": pid, "inicio": "2026-11-30", "galao_1": "abc"})
    assert r.status_code == 400


async def _saida_falsa(*a):
    return {"nfce": [], "vendas": [], "nfe": []}
