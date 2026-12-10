"""Auditoria da semana (segunda a domingo), por posto, no lugar da Prestação de Contas conferida à mão.

Só leitura do webPosto: caixas (consolidados?), apresentado × apurado por modalidade, sangrias, vales,
despesas e abastecimentos. As regras de cada caixa são as da auditoria de fechamento (FECHAMENTO_V4);
aqui elas são somadas na semana e ganham as visões por frentista e por tipo de despesa.
A foto da semana fica guardada (dados_json) para a tela abrir rápido e para a aprovação do Diretor.
"""
from __future__ import annotations

import asyncio
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from apps.match import banco

SOCIOS_PADRAO = "DONA ELIANE, MARCIO, MOISES, PROLABORE, SOCIO"
LIMITE_DESPESAS = Decimal("0.01")    # despesas do caixa, sem as dos sócios, acima de 1% das vendas (ajustável)
ACIMA_DO_HISTORICO = Decimal("1.3")   # 30% acima da média das últimas semanas do mesmo posto
SEMANAS_HISTORICO = 8
TOLERANCIA_TANQUE = Decimal("0.006")  # perda/sobra até 0,6% do volume vendido (referência ANP)
DIAS_NOTAS = 60                       # NF-e emitidas contra o CNPJ nos últimos 60 dias
LIMITE_VALES = Decimal("0.10")       # vales acima de 10% das vendas do frentista
LIMITE_QUEBRA = Decimal("10")
GRUPOS_DESPESA = ("Sócios", "Veículos e combustível de funcionários", "Sem categoria", "Operacionais")
_VEICULO = re.compile(r"\bMOTO\b|COMBUST|GASOLINA|ABASTEC", re.I)


def semana_de(d: date) -> tuple[date, date]:
    inicio = d - timedelta(days=d.weekday())
    return inicio, inicio + timedelta(days=6)


def semana_passada(hoje: date) -> tuple[date, date]:
    return semana_de(hoje - timedelta(days=7))


def palavras_socios(con) -> list[str]:
    r = con.execute("SELECT palavras_socios FROM instalacao LIMIT 1").fetchone()
    texto = (r[0] if r and r[0] is not None else SOCIOS_PADRAO)
    return [p.strip().upper() for p in texto.split(",") if p.strip()]


def limite_despesas(con) -> Decimal:
    r = con.execute("SELECT limite_despesas FROM instalacao LIMIT 1").fetchone()
    try:
        return Decimal(r[0]) if r and r[0] else LIMITE_DESPESAS
    except ArithmeticError:
        return LIMITE_DESPESAS


def _pct_operacional_anteriores(con, posto_id: int, inicio: date) -> list[Decimal]:
    linhas = con.execute("SELECT dados_json FROM auditoria_semana WHERE posto_id=? AND inicio<? ORDER BY inicio DESC LIMIT ?",
                         (posto_id, inicio.isoformat(), SEMANAS_HISTORICO)).fetchall()
    saida = []
    for r in linhas:
        dados = json.loads(r[0], parse_float=Decimal)
        if "pct_sem_socios" in dados.get("despesas", {}):
            saida.append(Decimal(dados["despesas"]["pct_sem_socios"]))
    return saida


def grupo_despesa(plano: str | None, descricao: str | None, socios: list[str]) -> str:
    texto = f"{plano or ''} {descricao or ''}".upper()
    if any(re.search(rf"\b{re.escape(p)}\b", texto) for p in socios):
        return "Sócios"
    if _VEICULO.search(texto):
        return "Veículos e combustível de funcionários"
    if not (plano or "").strip():
        return "Sem categoria"
    return "Operacionais"


# ---------------------------------------------------------------- coleta (webPosto, só leitura)

async def _coletar(empresa_codigo: int, inicio: date, fim: date):
    from src.modules.cash_reconciliation.adapters.webposto_cartoes import buscar_abastecimentos
    from src.modules.cash_reconciliation.application.auditar_fechamento import auditar_unidade
    from src.modules.cash_reconciliation.config import carregar_unidades
    from src.modules.webposto_integration.funcionarios import buscar_nomes_funcionarios
    unidade = carregar_unidades()[empresa_codigo]
    resultado = await auditar_unidade(empresa_codigo, inicio, fim)
    abastecimentos = await buscar_abastecimentos(unidade, inicio, fim)
    try:
        nomes = await buscar_nomes_funcionarios(unidade, inicio - timedelta(days=60), fim)
    except Exception:  # noqa: BLE001  (sem nomes, mostra só o código)
        nomes = {}
    return resultado, abastecimentos, nomes


async def _coletar_estoque(empresa_codigo: int, inicio: date, fim: date) -> dict:
    """LMC da semana, tanques e NF-e da SEFAZ (manifestação) × notas que deram entrada no webPosto."""
    from src.modules.cash_reconciliation.adapters.webposto_http import paginar
    from src.modules.cash_reconciliation.config import carregar_unidades
    unidades = carregar_unidades()
    unidade = unidades[empresa_codigo]
    semana = {"dataInicial": inicio.isoformat(), "dataFinal": fim.isoformat(), "empresaCodigo": empresa_codigo}
    lmc = [r for r in await paginar(unidade, "/INTEGRACAO/LMC", semana) if r.get("empresaCodigo") == empresa_codigo]
    tanques = [r for r in await paginar(unidade, "/INTEGRACAO/TANQUE", {"empresaCodigo": empresa_codigo})
               if r.get("empresaCodigo") == empresa_codigo]
    janela = {"dataInicial": (fim - timedelta(days=DIAS_NOTAS)).isoformat(), "dataFinal": fim.isoformat()}
    manif = [r for r in await paginar(unidade, "/INTEGRACAO/V1/NOTAS_MANIFESTACAO", {**janela, "empresaCodigo": empresa_codigo})
             if r.get("empresaCodigo") == empresa_codigo]
    # a nota pode ter entrado numa empresa ligada (ex.: conveniência que repassa ao posto)
    ligadas = {empresa_codigo, *(c for c, u in unidades.items() if u.repasse_sangria_para == empresa_codigo)}
    if unidade.repasse_sangria_para:
        ligadas.add(unidade.repasse_sangria_para)
    chaves = set()
    for cod in ligadas:
        chaves |= {r.get("chaveDocumento") for r in await paginar(unidades[cod], "/INTEGRACAO/V1/NOTAS_ENTRADA",
                                                                  {**janela, "empresaCodigo": cod})}
    return {"lmc": lmc, "tanques": tanques, "manifestacoes": manif, "chaves_entrada": chaves}


def montar_estoque(bruto: dict, dias_semana: int = 7) -> dict:
    """Tanques (LMC) e notas sem entrada, com as verificações correspondentes."""
    nome_tanque = {t.get("tanqueCodigo"): t.get("nome") for t in bruto["tanques"] if t.get("nome")}
    nome_produto = {t.get("produtoCodigo"): t.get("nome") for t in bruto["tanques"] if t.get("nome")}

    def nome_de(r) -> str | None:
        tanques = [nome_tanque.get(x.get("tanqueCodigo")) for x in r.get("lmcTanque") or []]
        produtos = r.get("produtoCodigo") or []
        produtos = produtos if isinstance(produtos, list) else [produtos]
        nomes = [n for n in tanques if n] or [nome_produto[c] for c in produtos if c in nome_produto]
        return " + ".join(dict.fromkeys(nomes)) or None
    por: dict = {}
    for r in {r["lmcCodigo"]: r for r in bruto["lmc"]}.values():  # a rota repete linhas: uma por LMC
        x = por.setdefault(r["produtoLmcCodigo"], {"dias": [], "nome": None})
        x["dias"].append(r)
        x["nome"] = x["nome"] or nome_de(r)
    tanques = []
    for cod, x in por.items():
        dias = sorted(x["dias"], key=lambda r: r["dataMovimento"])
        saidas = sum(Decimal(str(r["saida"] or 0)) for r in dias)
        perda = sum(Decimal(str(r["perdaSobra"] or 0)) for r in dias)
        tanques.append({"produto": x["nome"] or f"Produto LMC {cod}",
                        "abertura": Decimal(str(dias[0]["abertura"] or 0)),
                        "entradas": sum(Decimal(str(r["entrada"] or 0)) for r in dias), "saidas": saidas,
                        "escritural": Decimal(str(dias[-1]["escritural"] or 0)),
                        "medido": Decimal(str(dias[-1]["fechamento"] or 0)), "perda_sobra": perda,
                        "pct": (perda / saidas) if saidas else Decimal(0),
                        "fora": bool(saidas) and abs(perda) > saidas * TOLERANCIA_TANQUE,
                        "dias_sem_lmc": dias_semana - len(dias)})
    sem = [r for r in bruto["manifestacoes"] if r.get("chaveDocumento") not in bruto["chaves_entrada"]]
    notas = sorted(({"emissao": r.get("dataEmissao"), "fornecedor": r.get("razaoSocialFornecedor") or "—",
                     "cnpj": r.get("cnpjFornecedor"), "valor": Decimal(str(r.get("valor") or 0)),
                     "tipo": r.get("tipoProduto") or "Não informado",
                     "manifestada": r.get("situacaoManifestacao") == 1, "chave": r.get("chaveDocumento")}
                    for r in sem), key=lambda n: (n["tipo"] != "Combustível", n["emissao"] or ""))
    comb = [n for n in notas if n["tipo"] == "Combustível"]
    outras = [n for n in notas if n["tipo"] != "Combustível"]
    fora = [t for t in tanques if t["fora"]]
    verificacoes = [
        _verif("NF-e de combustível com entrada no webPosto", not comb,
               "Todas as notas de combustível da SEFAZ deram entrada." if not comb else
               f"{len(comb)} nota(s) de combustível sem entrada: {_brl(sum((n['valor'] for n in comb), Decimal(0)))}."),
        _verif("Tanques: perdas e sobras até 0,6% do vendido", not fora and bool(tanques),
               ("Sem LMC na semana." if not tanques else
                "; ".join(f"{t['produto']}: {t['perda_sobra']:+.2f} L ({_pct(t['pct'])})".replace(".", ",") for t in tanques))),
        _verif("LMC lançado todos os dias", all(t["dias_sem_lmc"] <= 0 for t in tanques),
               "LMC completo na semana." if all(t["dias_sem_lmc"] <= 0 for t in tanques) else
               f"Faltam {max(t['dias_sem_lmc'] for t in tanques)} dia(s) de LMC: perdas e sobras da semana ficam incompletas."),
        _verif("NF-e de produtos com entrada no webPosto", not outras,
               "Todas deram entrada." if not outras else
               f"{len(outras)} nota(s) sem entrada no webPosto ({_brl(sum((n['valor'] for n in outras), Decimal(0)))})."
               " Podem ser da loja (Linx): conferir.", grave=False),
    ]
    return {"tanques": tanques, "notas_sem_entrada": notas, "verificacoes": verificacoes, "dias_notas": DIAS_NOTAS}


# ---------------------------------------------------------------- água para revenda

_GALAO = re.compile(r"^AGUA\b.*\b[1-9]\d\s*LT?\b", re.I)     # galões de 10 a 99 L: AGUA SANTA CLARA 20LT, CRYSTAL 20L
_TAMANHO = re.compile(r"\b\d+\s*(LT|L|LITROS?)\b|\bPET\b|\bAGUA\b", re.I)
_CONSUMO = re.compile(r"CONSUMO", re.I)
TOLERANCIA_PAGAMENTO = Decimal("1.00")
DIAS_ANTES_NOTA = 7  # a nota pode chegar alguns dias antes do pagamento no caixa


def produtos_agua(produtos: list[dict]) -> dict[int, str]:
    """Os galões de água para revenda: o grupo de produtos onde estão os 'AGUA ... 20LT' (fica de fora a destilada)."""
    from collections import Counter
    grupos = Counter(p.get("grupoCodigo") for p in produtos if _GALAO.search(p.get("nome") or ""))
    if not grupos:
        return {}
    grupo = grupos.most_common(1)[0][0]
    return {p["produtoCodigo"]: (p.get("nome") or "").strip() for p in produtos
            if p.get("grupoCodigo") == grupo and _GALAO.search(p.get("nome") or "")}


def marca(nome: str) -> str:
    return " ".join(_TAMANHO.sub(" ", nome.upper()).split())


async def _coletar_agua(empresa_codigo: int, inicio: date, fim: date) -> dict:
    from src.modules.cash_reconciliation.adapters.webposto_http import paginar
    from src.modules.cash_reconciliation.config import carregar_unidades
    unidade = carregar_unidades()[empresa_codigo]
    emp = {"empresaCodigo": empresa_codigo}
    agua = produtos_agua([p for p in await paginar(unidade, "/INTEGRACAO/PRODUTO", emp)])
    if not agua:
        return {"produtos": {}}

    async def estoque(d: date) -> dict[int, Decimal]:
        linhas = await paginar(unidade, "/INTEGRACAO/ESTOQUE_PERIODO", {**emp, "dataInicial": d.isoformat(), "dataFinal": d.isoformat()})
        return {r["codigoProduto"]: Decimal(str(r.get("quatidadeEstoque") or 0)) for r in linhas if r.get("codigoProduto") in agua}

    dias = [inicio + timedelta(days=n) for n in range((fim - inicio).days + 1) if inicio + timedelta(days=n) < date.today()]
    saldos = {d.isoformat(): await estoque(d) for d in [inicio - timedelta(days=1), *dias]}
    janela = {**emp, "dataInicial": (inicio - timedelta(days=DIAS_ANTES_NOTA)).isoformat(), "dataFinal": fim.isoformat()}
    compras = [r for r in await paginar(unidade, "/INTEGRACAO/V1/NOTAS_ENTRADA/ITENS", janela)
               if r.get("empresaCodigo") == empresa_codigo and r.get("produtoCodigo") in agua]
    semana = {**emp, "dataInicial": inicio.isoformat(), "dataFinal": fim.isoformat()}
    vendas = [r for r in await paginar(unidade, "/INTEGRACAO/V1/VENDAS/ITENS", semana)
              if r.get("empresaCodigo") == empresa_codigo and r.get("produtoCodigo") in agua]
    return {"produtos": agua, "saldos": saldos, "compras": compras, "vendas": vendas}


def montar_agua(bruto: dict, despesas: list[dict], inicio: date) -> dict:
    """Por produto: estoque inicial, compras, vendas, estoque final, dias zerados; por marca: nota × pago no caixa."""
    agua = {int(k): v for k, v in bruto.get("produtos", {}).items()}
    if not agua:
        return {"produtos": [], "marcas": [], "verificacoes": [], "sem_produtos": True}
    d0 = (inicio - timedelta(days=1)).isoformat()
    saldos = {d: {int(k): Decimal(v) for k, v in s.items()} for d, s in bruto["saldos"].items()}
    dias = sorted(d for d in saldos if d != d0)
    fim_d = dias[-1] if dias else d0
    produtos, por_marca = [], {}
    for cod, nome in sorted(agua.items(), key=lambda x: x[1]):
        c_sem = [r for r in bruto["compras"] if r["produtoCodigo"] == cod and (r.get("dataEntrada") or "")[:10] >= inicio.isoformat()]
        v = [r for r in bruto["vendas"] if r["produtoCodigo"] == cod]
        q_c = sum(Decimal(str(r.get("quantidade") or 0)) for r in c_sem)
        q_v = sum(Decimal(str(r.get("quantidade") or 0)) for r in v)
        ini = saldos.get(d0, {}).get(cod, Decimal(0))
        fim = saldos.get(fim_d, {}).get(cod, Decimal(0))
        zerados = [d for d in dias if saldos[d].get(cod, Decimal(0)) <= 0 and any(
            r["produtoCodigo"] == cod and r.get("dataMovimento", "")[:10] == d for r in bruto["vendas"])]
        negativos = [d for d in dias if saldos[d].get(cod, Decimal(0)) < 0]
        if not (q_c or q_v or ini or fim):
            continue
        valor_v = sum(Decimal(str(r.get("totalVenda") or 0)) for r in v)
        custo_v = sum(Decimal(str(r.get("totalCusto") or 0)) for r in v)
        produtos.append({"codigo": cod, "produto": nome, "inicial": ini, "compras": q_c, "vendas": q_v, "final": fim,
                         "esperado": ini + q_c - q_v, "ajuste": fim - (ini + q_c - q_v), "valor_vendas": valor_v, "margem": valor_v - custo_v,
                         "negativos": negativos, "zerados_com_venda": zerados})
        m = por_marca.setdefault(marca(nome), {"marca": marca(nome), "notas": Decimal(0), "qtd_notas": Decimal(0), "pago_caixa": Decimal(0),
                                                "pagamentos": []})
        m["notas"] += sum(Decimal(str(r.get("totalCompra") or 0)) for r in bruto["compras"] if r["produtoCodigo"] == cod)
        m["qtd_notas"] += sum(Decimal(str(r.get("quantidade") or 0)) for r in bruto["compras"] if r["produtoCodigo"] == cod)
    for x in despesas:
        texto = f"{x.get('plano') or ''} {x.get('descricao') or ''}".upper()
        if _CONSUMO.search(texto):
            continue  # água para consumo da loja/escritório não é compra para revenda
        alvo = next((m for k, m in por_marca.items() if k and k in texto), None)
        if alvo is None and "AGUA" in texto and re.search(r"REVENDA|PAGAMENTO|COMPRA", texto):
            alvo = por_marca.setdefault("NÃO IDENTIFICADA", {"marca": "NÃO IDENTIFICADA", "notas": Decimal(0), "qtd_notas": Decimal(0),
                                                              "pago_caixa": Decimal(0), "pagamentos": []})
        if alvo is not None:
            alvo["pago_caixa"] += Decimal(x["valor"])
            alvo["pagamentos"].append(x)
    marcas = sorted(por_marca.values(), key=lambda m: m["marca"])
    for m in marcas:
        m["sem_nota"] = m["pago_caixa"] > m["notas"] + TOLERANCIA_PAGAMENTO
    sem_nota = [m for m in marcas if m["sem_nota"]]
    negativos = [p for p in produtos if p["negativos"]]
    ajustados = [p for p in produtos if p["ajuste"]]
    verificacoes = [
        _verif("Água paga no caixa com nota de entrada", not sem_nota,
               "Todo pagamento de água no caixa tem nota de entrada." if not sem_nota else
               "; ".join(f"{m['marca']}: pago {_brl(m['pago_caixa'])}, notas {_brl(m['notas'])}" for m in sem_nota)),
        _verif("Água sem estoque negativo", not negativos,
               "Nenhum galão vendido sem estoque." if not negativos else
               "; ".join(f"{p['produto']} negativo em {', '.join(date.fromisoformat(d).strftime('%d/%m') for d in p['negativos'])}"
                         for p in negativos) + ": venda sem entrada (compra sem nota?)"),
        _verif("Água sem ajuste manual de estoque", not ajustados,
               "O estoque andou só com notas e vendas." if not ajustados else
               "; ".join(f"{p['produto']}: {p['ajuste']:+.0f} galão(ões) fora de nota e venda" for p in ajustados), grave=False),
    ]
    return {"produtos": produtos, "marcas": marcas, "verificacoes": verificacoes,
            "vendas_total": sum((p["vendas"] for p in produtos), Decimal(0)),
            "compras_total": sum((p["compras"] for p in produtos), Decimal(0))}


# ---------------------------------------------------------------- notas de saída (NFC-e e NF-e)

async def _coletar_saida(empresa_codigo: int, inicio: date, fim: date) -> dict:
    from src.modules.cash_reconciliation.adapters.webposto_http import paginar
    from src.modules.cash_reconciliation.config import carregar_unidades
    unidade = carregar_unidades()[empresa_codigo]
    p = {"dataInicial": inicio.isoformat(), "dataFinal": fim.isoformat(), "empresaCodigo": empresa_codigo}

    async def rota(path):
        return [r for r in await paginar(unidade, path, p) if r.get("empresaCodigo") == empresa_codigo]
    return {"nfce": await rota("/INTEGRACAO/NFCE"), "vendas": await rota("/INTEGRACAO/V1/VENDAS"),
            "nfe": await rota("/INTEGRACAO/NFE_SAIDA")}


def montar_saida(bruto: dict) -> dict:
    """NFC-e da semana (autorizadas, canceladas, inutilizadas), vendas sem NFC-e e NF-e de saída."""
    nfce = bruto["nfce"]
    vendas = [v for v in bruto["vendas"] if (v.get("cancelada") or "N") != "S"]
    valor_venda = {v.get("vendaCodigo"): _dec(v.get("totalVenda")) for v in vendas}

    def situacao(n) -> str:
        if n.get("protocoloInutilizacao"):
            return "Inutilizada"
        if n.get("protocoloCancelamento") or (n.get("situacao") or "").lower().startswith("cancel"):
            return "Cancelada"
        if n.get("protocoloAutorizacao") or (n.get("situacao") or "").lower().startswith("autoriz"):
            return "Autorizada"
        return n.get("situacao") or "Sem autorização"
    por_sit: dict[str, list] = {}
    for n in nfce:
        por_sit.setdefault(situacao(n), []).append(n)
    autorizadas = por_sit.get("Autorizada", [])
    com_nfce = {n.get("vendaCodigo") for n in autorizadas}
    sem_nfce = [v for v in vendas if v.get("vendaCodigo") not in com_nfce and str(v.get("modeloDocumento") or "65") == "65"]
    problemas = [n for k, lst in por_sit.items() if k not in ("Autorizada", "Cancelada", "Inutilizada") for n in lst]
    canceladas = por_sit.get("Cancelada", []) + por_sit.get("Inutilizada", [])
    nfe = [{"numero": n.get("numeroDocumento"), "serie": n.get("serieDocumento"), "emissao": (n.get("dataEmissao") or "")[:10],
            "valor": _dec(n.get("totalNota")), "status": n.get("statusDocumento") or "—", "finalidade": n.get("finalidade")}
           for n in bruto["nfe"]]
    resumo = {
        "nfce_qtd": len(nfce), "nfce_autorizadas": len(autorizadas),
        "nfce_valor": sum((valor_venda.get(n.get("vendaCodigo"), Decimal(0)) for n in autorizadas), Decimal(0)),
        "por_situacao": {k: len(v) for k, v in sorted(por_sit.items())},
        "canceladas": [{"numero": n.get("numeroDocumento"), "serie": n.get("serieDocumento"), "emissao": (n.get("dataEmissao") or "")[:10],
                        "situacao": situacao(n), "valor": valor_venda.get(n.get("vendaCodigo"))} for n in canceladas],
        "vendas_total": sum(valor_venda.values(), Decimal(0)),
        "vendas_sem_nfce": len(sem_nfce), "valor_sem_nfce": sum((_dec(v.get("totalVenda")) for v in sem_nfce), Decimal(0)),
        "nfe": nfe, "nfe_valor": sum((n["valor"] for n in nfe), Decimal(0)),
    }
    resumo["verificacoes"] = [
        _verif("Toda venda com NFC-e autorizada", not sem_nfce and not problemas,
               "Todas as vendas da semana têm NFC-e autorizada." if not sem_nfce and not problemas else
               f"{len(sem_nfce)} venda(s) sem NFC-e ({_brl(resumo['valor_sem_nfce'])}); {len(problemas)} NFC-e sem autorização."),
        _verif("NFC-e canceladas ou inutilizadas", not canceladas,
               "Nenhuma." if not canceladas else f"{len(canceladas)} na semana: conferir o motivo com o gerente.", grave=False),
    ]
    return resumo


def _dec(v) -> Decimal:
    return Decimal(str(v or 0))


def aplicar_banco(con, posto, inicio: date, fim: date, dados: dict) -> None:
    """Põe (ou refaz) o cruzamento com o extrato importado. Só lê o banco local do Match."""
    from apps.match import auditoria_banco
    sangrias = {x["dia"]: Decimal(str(x["sangrias"])) for x in (dados.get("dinheiro") or {}).get("por_dia", [])}
    usa_pagbank = any(f["tipo"] == "pagbank_edi" and f["ativo"] for f in banco.fontes_do_posto(con, posto["id"]))
    dados["banco"] = auditoria_banco.montar_banco(con, posto["id"], inicio, fim, sangrias, usa_pagbank)
    dados["verificacoes"] = ([v for v in dados["verificacoes"] if not v["nome"].startswith("Banco:")]
                             + auditoria_banco.verificacoes(dados["banco"]))


def montar(resultado, abastecimentos, nomes: dict[int, str], socios: list[str], limite: Decimal = LIMITE_DESPESAS,
           historico: list[Decimal] | None = None) -> dict:
    """A semana em números e verificações, pronta para guardar em JSON."""
    def quem(codigo) -> str:
        return f"{nomes.get(codigo, 'funcionário')} ({codigo})" if codigo is not None else "não identificado"

    caixas, alertas = [], []
    modal: dict[str, list[Decimal]] = defaultdict(lambda: [Decimal(0)] * 3)
    sangrias, vales, despesas = {}, {}, {}
    por_dia: dict[str, dict] = defaultdict(lambda: {"apurado": Decimal(0), "sangrias": Decimal(0)})
    operador_do_caixa = {}
    for a in resultado.caixas:
        c = a.caixa
        operador_do_caixa[c.codigo] = c.funcionario_codigo
        for m in a.modalidades:
            x = modal[m.rotulo]
            x[0] += m.apresentado; x[1] += m.apurado; x[2] += m.diferenca
            if m.modalidade == "dinheiro":
                por_dia[c.data.isoformat()]["apurado"] += m.apurado
        for s in a.sangrias:
            if s.caixa_codigo == c.codigo and s.codigo not in sangrias:
                sangrias[s.codigo] = s
                por_dia[c.data.isoformat()]["sangrias"] += s.valor
        for v in (*a.vales, *a.vales_falta):
            vales.setdefault(v.codigo, v)
        for d in a.despesas:
            despesas.setdefault(d.codigo, (d, c))
        caixas.append({"codigo": c.codigo, "dia": c.data.isoformat(), "turno": c.turno, "centro_custo": c.centro_custo,
                       "operador": quem(c.funcionario_codigo), "fechado": c.fechado, "consolidado": c.consolidado,
                       "quebra": a.quebra, "alertas": [{"codigo": x.codigo, "severidade": x.severidade.value,
                                                        "mensagem": x.mensagem} for x in a.alertas]})
        for x in a.alertas:
            alertas.append({"codigo": x.codigo, "severidade": x.severidade.value, "dia": c.data.isoformat(),
                            "caixa": c.codigo, "operador": quem(c.funcionario_codigo), "mensagem": x.mensagem})

    vendas = sum((a.valor for a in abastecimentos), Decimal(0))
    venda_frentista: dict[int | None, Decimal] = defaultdict(Decimal)
    for a in abastecimentos:
        venda_frentista[a.frentista] += a.valor
    fr: dict = defaultdict(lambda: {"vendas": Decimal(0), "vale": Decimal(0), "falta": Decimal(0), "sobra": Decimal(0),
                                    "abastecimentos": 0})
    for a in abastecimentos:
        fr[a.frentista]["vendas"] += a.valor
        fr[a.frentista]["abastecimentos"] += 1
    for v in vales.values():
        cod = v.funcionario_codigo if v.funcionario_codigo is not None else operador_do_caixa.get(v.caixa_codigo)
        origem = v.origem.lower()
        chave = "falta" if "falta" in origem else ("sobra" if "sobra" in origem else "vale")
        fr[cod][chave] += abs(v.valor)
    frentistas = []
    for cod, f in fr.items():
        pct = (f["vale"] / f["vendas"]) if f["vendas"] else Decimal(0)
        frentistas.append({"nome": quem(cod), **f, "pct_vale": pct, "alerta_vale": pct > LIMITE_VALES})
    frentistas.sort(key=lambda f: -f["vendas"])

    grupos: dict[str, list] = {g: [] for g in GRUPOS_DESPESA}
    for d, c in despesas.values():
        grupos[grupo_despesa(d.plano_conta_nome, d.descricao, socios)].append(
            {"dia": c.data.isoformat(), "plano": d.plano_conta_nome or "—", "descricao": d.descricao or "—",
             "valor": d.valor, "operador": quem(c.funcionario_codigo)})
    total_despesas = sum((d.valor for d, _ in despesas.values()), Decimal(0))
    total_socios = sum((x["valor"] for x in grupos["Sócios"]), Decimal(0))
    sem_socios = total_despesas - total_socios
    pct_sem = sem_socios / vendas if vendas else Decimal(0)
    media = (sum(historico, Decimal(0)) / len(historico)) if historico else None

    dinheiro = modal.get("Dinheiro", [Decimal(0)] * 3)
    total_sangrias = sum((s.valor for s in sangrias.values()), Decimal(0))
    nao_consolidados = [c for c in caixas if not c["consolidado"]]
    verificacoes = [
        _verif("Caixas consolidados", not nao_consolidados,
               "Todos os caixas da semana estão consolidados." if not nao_consolidados else
               f"{len(nao_consolidados)} caixa(s) sem consolidar: " +
               ", ".join(f"{date.fromisoformat(c['dia']):%d/%m} ({c['operador']})" for c in nao_consolidados)),
        _verif("Dinheiro apurado × sangrias", abs(dinheiro[1] - total_sangrias) <= LIMITE_QUEBRA,
               f"Dinheiro que o sistema esperava {_brl(dinheiro[1])}; sangrias {_brl(total_sangrias)}; "
               f"diferença {_brl(total_sangrias - dinheiro[1])}."),
        _verif("Quebra de caixa (todas as modalidades)", all(abs(c["quebra"]) <= LIMITE_QUEBRA for c in caixas),
               f"Quebra da semana {_brl(sum((c['quebra'] for c in caixas), Decimal(0)))}; "
               f"{sum(abs(c['quebra']) > LIMITE_QUEBRA for c in caixas)} caixa(s) acima de {_brl(LIMITE_QUEBRA)}."),
        _verif(f"Despesas do caixa (sem sócios) até {_pct(limite)} das vendas", pct_sem <= limite,
               f"{_brl(sem_socios)} = {_pct(pct_sem)} das vendas. Sócios à parte: {_brl(total_socios)}"
               f" ({_pct(total_socios / vendas if vendas else 0)})."),
        _verif("Despesas dentro do padrão do posto", media is None or pct_sem <= media * ACIMA_DO_HISTORICO,
               f"Ainda sem histórico (precisa de semanas anteriores geradas)." if media is None else
               f"{_pct(pct_sem)} nesta semana; média das últimas {len(historico)} semana(s): {_pct(media)}.",
               grave=False),
        _verif("Despesas sem categoria", not grupos["Sem categoria"],
               f"{len(grupos['Sem categoria'])} despesa(s) sem plano de contas."),
        _verif("Vales até 10% das vendas do frentista", not any(f["alerta_vale"] for f in frentistas),
               ", ".join(f"{f['nome']} {_pct(f['pct_vale'])}" for f in frentistas if f["alerta_vale"]) or "Nenhum acima."),
        _verif("Sangrias alteradas depois de lançadas", not any(a["codigo"] == "SANGRIA_ALTERADA" for a in alertas),
               f"{sum(a['codigo'] == 'SANGRIA_ALTERADA' for a in alertas)} sangria(s) alterada(s).", grave=False),
        _verif("Falta de caixa com desconto lançado", not any(a["codigo"] == "FALTA_SEM_DESCONTO" for a in alertas),
               f"{sum(a['codigo'] == 'FALTA_SEM_DESCONTO' for a in alertas)} falta(s) sem vale de desconto."),
    ]
    return {
        "vendas": vendas, "abastecimentos": len(abastecimentos),
        "modalidades": [{"rotulo": k, "apresentado": v[0], "apurado": v[1], "diferenca": v[2]} for k, v in modal.items()],
        "dinheiro": {"apurado": dinheiro[1], "apresentado": dinheiro[0], "sangrias": total_sangrias,
                     "qtd_sangrias": len(sangrias),
                     "por_dia": [{"dia": d, **v} for d, v in sorted(por_dia.items())]},
        "caixas": caixas, "alertas": alertas, "frentistas": frentistas,
        "despesas": {"total": total_despesas, "pct": total_despesas / vendas if vendas else Decimal(0),
                     "sem_socios": sem_socios, "pct_sem_socios": pct_sem, "socios": total_socios, "limite": limite,
                     "media_historica": media,
                     "grupos": [{"nome": g, "total": sum((x["valor"] for x in grupos[g]), Decimal(0)),
                                 "itens": sorted(grupos[g], key=lambda x: (x["plano"], x["dia"]))} for g in GRUPOS_DESPESA]},
        "vales": {"vale": sum((f["vale"] for f in frentistas), Decimal(0)),
                  "falta": sum((f["falta"] for f in frentistas), Decimal(0)),
                  "sobra": sum((f["sobra"] for f in frentistas), Decimal(0))},
        "verificacoes": verificacoes,
    }


def _verif(nome: str, ok: bool, detalhe: str, grave: bool = True) -> dict:
    return {"nome": nome, "estado": "ok" if ok else ("erro" if grave else "alerta"), "detalhe": detalhe}


def _brl(v) -> str:
    v = Decimal(v).quantize(Decimal("0.01"))
    s = f"{abs(v):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{'-' if v < 0 else ''}R$ {s}"


def _pct(v) -> str:
    return f"{Decimal(v) * 100:.1f}%".replace(".", ",")


# ---------------------------------------------------------------- guardar, ler, aprovar

def _json(dados: dict) -> str:
    return json.dumps(dados, default=lambda o: float(o) if isinstance(o, Decimal) else str(o), ensure_ascii=False)


def gerar(con, posto, inicio: date, fim: date) -> dict:
    """Consulta o webPosto e guarda a foto da semana (mantém aprovação e observação já feitas)."""
    resultado, abastecimentos, nomes = asyncio.run(_coletar(posto["empresa_codigo_webposto"], inicio, fim))
    dados = montar(resultado, abastecimentos, nomes, palavras_socios(con), limite_despesas(con),
                   _pct_operacional_anteriores(con, posto["id"], inicio))
    try:
        estoque = montar_estoque(asyncio.run(_coletar_estoque(posto["empresa_codigo_webposto"], inicio, fim)),
                                 max(1, min(7, (date.today() - inicio).days)))
        dados["estoque"] = estoque
        dados["verificacoes"] += estoque["verificacoes"]
    except Exception as exc:  # noqa: BLE001  (o resto da auditoria vale mesmo sem o estoque)
        dados["estoque"] = {"erro": f"Não consegui ler LMC/notas no webPosto ({type(exc).__name__})."}
    try:
        despesas = [x for g in dados["despesas"]["grupos"] for x in g["itens"]]
        agua = montar_agua(asyncio.run(_coletar_agua(posto["empresa_codigo_webposto"], inicio, fim)), despesas, inicio)
        dados["agua"] = agua
        dados["verificacoes"] += agua["verificacoes"]
        aplicar_contagem(dados, contagens(con, posto["id"], fim))
    except Exception as exc:  # noqa: BLE001
        dados["agua"] = {"erro": f"Não consegui ler o estoque de água no webPosto ({type(exc).__name__})."}
    try:
        saida = montar_saida(asyncio.run(_coletar_saida(posto["empresa_codigo_webposto"], inicio, fim)))
        dados["saida"] = saida
        dados["verificacoes"] += saida["verificacoes"]
    except Exception as exc:  # noqa: BLE001
        dados["saida"] = {"erro": f"Não consegui ler NFC-e/NF-e de saída no webPosto ({type(exc).__name__})."}
    aplicar_banco(con, posto, inicio, fim, dados)
    con.execute(
        "INSERT INTO auditoria_semana(posto_id, inicio, fim, dados_json, gerado_em) VALUES (?,?,?,?,?)"
        " ON CONFLICT(posto_id, inicio) DO UPDATE SET fim=excluded.fim, dados_json=excluded.dados_json,"
        " gerado_em=excluded.gerado_em",
        (posto["id"], inicio.isoformat(), fim.isoformat(), _json(dados), banco._agora()))
    con.commit()
    return ler(con, posto["id"], inicio)


@dataclass
class Registro:
    dados: dict
    gerado_em: str
    aprovado_por: str | None
    aprovado_em: str | None
    observacao: str | None


def ler(con, posto_id: int, inicio: date) -> Registro | None:
    r = con.execute("SELECT a.*, u.nome AS aprovador FROM auditoria_semana a LEFT JOIN usuario u ON u.id=a.aprovado_por"
                    " WHERE a.posto_id=? AND a.inicio=?", (posto_id, inicio.isoformat())).fetchone()
    if r is None:
        return None
    return Registro(json.loads(r["dados_json"], parse_float=Decimal), r["gerado_em"], r["aprovador"], r["aprovado_em"],
                    r["observacao"])


NOME_CONTAGEM = "Contagem física dos galões"


def contagens(con, posto_id: int, dia: date) -> dict[int, dict]:
    linhas = con.execute("SELECT c.*, u.nome AS usuario FROM contagem_galao c LEFT JOIN usuario u ON u.id=c.usuario_id"
                         " WHERE c.posto_id=? AND c.dia=?", (posto_id, dia.isoformat())).fetchall()
    return {r["produto_codigo"]: {"quantidade": r["quantidade"], "usuario": r["usuario"], "registrado_em": r["registrado_em"]}
            for r in linhas}


def aplicar_contagem(dados: dict, contados: dict[int, dict]) -> None:
    """Põe a contagem de cada galão ao lado do estoque do sistema e refaz a verificação."""
    agua = dados.get("agua") or {}
    produtos = agua.get("produtos") or []
    if not produtos:
        return
    difs = []
    for p in produtos:
        c = contados.get(p.get("codigo"))
        p["contado"] = c["quantidade"] if c else None
        p["diferenca_contagem"] = (Decimal(c["quantidade"]) - Decimal(p["final"])) if c else None
        if c and p["diferenca_contagem"]:
            difs.append(p)
    faltam = [p for p in produtos if p["contado"] is None]
    if faltam and len(faltam) == len(produtos):
        v = _verif(NOME_CONTAGEM, False, "Sem contagem do último dia da semana. O gerente digita na Auditoria da semana.",
                   grave=False)
    elif difs:
        v = _verif(NOME_CONTAGEM, False, "; ".join(
            f"{p['produto']}: contado {p['contado']}, sistema {int(p['final'])} ({int(p['diferenca_contagem']):+d})" for p in difs))
    else:
        v = _verif(NOME_CONTAGEM, not faltam, "Contagem igual ao sistema." if not faltam else
                   f"Contagem igual ao sistema; faltou contar: {', '.join(p['produto'] for p in faltam)}.", grave=False)
    quem = next(iter(contados.values()), None)
    agua["contagem_por"] = f"{quem['usuario']} em {quem['registrado_em']}" if quem else None
    dados["verificacoes"] = [x for x in dados["verificacoes"] if x["nome"] != NOME_CONTAGEM] + [v]


def registrar_contagem(con, posto_id: int, inicio: date, quantidades: dict[int, int], usuario_id: int) -> None:
    """Grava a contagem do domingo (fim da semana) e atualiza a foto guardada da semana."""
    _, fim = semana_de(inicio)
    reg = ler(con, posto_id, inicio)
    nomes = {p["codigo"]: p["produto"] for p in ((reg.dados.get("agua") or {}).get("produtos") or [])} if reg else {}
    for cod, qtd in quantidades.items():
        con.execute("INSERT INTO contagem_galao(posto_id, dia, produto_codigo, produto, quantidade, usuario_id, registrado_em)"
                    " VALUES (?,?,?,?,?,?,?) ON CONFLICT(posto_id, dia, produto_codigo) DO UPDATE SET"
                    " quantidade=excluded.quantidade, usuario_id=excluded.usuario_id, registrado_em=excluded.registrado_em",
                    (posto_id, fim.isoformat(), cod, nomes.get(cod, str(cod)), qtd, usuario_id, banco._agora()))
    if reg is not None:
        aplicar_contagem(reg.dados, contagens(con, posto_id, fim))
        con.execute("UPDATE auditoria_semana SET dados_json=? WHERE posto_id=? AND inicio=?",
                    (_json(reg.dados), posto_id, inicio.isoformat()))
    con.commit()


def receber_extrato(con, posto, inicio: date, nome: str, conteudo: bytes) -> str:
    """Põe o OFX na pasta de entrada dos Extratos, processa (sem duplicar) e refaz o cruzamento da semana."""
    from datetime import datetime
    from apps.match import caminhos
    from apps.match.extratos import entrada
    from src.modules.cash_reconciliation.adapters.extrato_reader import validar_cabecalho_ofx
    validar_cabecalho_ofx(conteudo)
    pasta = caminhos.extratos(con) / "Entrada"
    pasta.mkdir(parents=True, exist_ok=True)
    seguro = re.sub(r"[^A-Za-z0-9._-]", "_", Path(nome or "extrato.ofx").name) or "extrato.ofx"
    destino = pasta / (seguro if seguro.lower().endswith(".ofx") else seguro + ".ofx")
    destino.write_bytes(conteudo)
    resultados = entrada.processar_pasta(con, datetime.now())
    _, fim = semana_de(inicio)
    reg = ler(con, posto["id"], inicio)
    if reg is not None:
        aplicar_banco(con, posto, inicio, fim, reg.dados)
        con.execute("UPDATE auditoria_semana SET dados_json=? WHERE posto_id=? AND inicio=?",
                    (_json(reg.dados), posto["id"], inicio.isoformat()))
        con.commit()
    situacoes = {r.situacao for r in resultados}
    if "aguardando_vinculo" in situacoes:
        return "vincular"
    if "recusado" in situacoes:
        return "recusado"
    return "ok"


def aprovar(con, posto_id: int, inicio: date, usuario_id: int, observacao: str) -> None:
    con.execute("UPDATE auditoria_semana SET aprovado_por=?, aprovado_em=?, observacao=? WHERE posto_id=? AND inicio=?",
                (usuario_id, banco._agora(), observacao.strip() or None, posto_id, inicio.isoformat()))
    con.commit()


def texto_telegram(posto, inicio: date, fim: date, dados: dict) -> str:
    nome = posto["apelido"] or posto["nome"]
    simbolo = {"ok": "✅", "alerta": "⚠️", "erro": "❌"}
    linhas = [f"Auditoria da semana — {nome} — {inicio:%d/%m} a {fim:%d/%m/%Y}",
              f"Vendas {_brl(dados['vendas'])} · despesas sem sócios {_brl(dados['despesas']['sem_socios'])}"
              f" ({_pct(dados['despesas']['pct_sem_socios'])})"
              f" · vales {_brl(dados['vales']['vale'])}"]
    linhas += [f"{simbolo[v['estado']]} {v['nome']}" + ("" if v["estado"] == "ok" else f": {v['detalhe']}")
               for v in dados["verificacoes"]]
    socios = next(g for g in dados["despesas"]["grupos"] if g["nome"] == "Sócios")
    if socios["itens"]:
        linhas.append(f"Despesas dos sócios: {_brl(socios['total'])} ({len(socios['itens'])} lançamento(s))")
    bco = dados.get("banco")
    if bco:
        linhas.append(f"Banco: dinheiro {bco['dinheiro']['status']}; PagBank {bco['pagbank']['status']}; tarifas {_brl(bco['tarifas']['total'])}")
    linhas.append("Detalhes: Logos Match › Auditoria da semana.")
    return "\n".join(linhas)


def enviar_semana(con, hoje: date) -> bool:
    """Toda segunda: gera a auditoria da semana anterior de cada posto e manda um resumo por posto."""
    from apps.match import automacao
    from apps.match.canais import envio
    inicio, fim = semana_passada(hoje)
    if automacao._ja_enviado(con, "auditoria_semana", inicio.isoformat()):
        return False
    canais = con.execute("SELECT * FROM canal WHERE ativo=1 ORDER BY id").fetchall()
    for p in banco.listar_postos(con):
        if not p["ativo"] or not p["empresa_codigo_webposto"]:
            continue
        reg = gerar(con, p, inicio, fim)
        texto = texto_telegram(p, inicio, fim, reg.dados)
        for canal in canais:
            if envio._atende(canal, p["id"]):
                envio._despachar(canal, texto.splitlines()[0], texto, None)
    automacao._marcar_enviado(con, "auditoria_semana", inicio.isoformat())
    return True
