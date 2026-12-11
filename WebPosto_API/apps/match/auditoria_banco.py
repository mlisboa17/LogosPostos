"""Cruzamento bancário da auditoria da semana: extrato OFX (já importado em Extratos) × caixa do webPosto.

Usa as linhas de extrato_linha das contas do posto (conta_bancaria: banco/agência/conta → posto), que a
pasta de Extratos já grava sem duplicar (FITID ou hash). Nada é gravado no banco nem no webPosto.

Frentes:
- Dinheiro: sangrias do dia D × depósitos em espécie no dia D+1 (o posto deposita no dia seguinte).
  Depósito a mais não é erro: pode ser cofre, aporte ou a Conv. 24h na mesma conta (decisão do diretor).
- PagBank: transferências do PagBank que chegaram nas contas do posto.
- Tarifas e juros: débitos bancários da semana, para conferir com as despesas do posto.
Transferências entre contas do próprio posto (mesmo dia, mesmo valor, sinais opostos) ficam de fora.
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

TOLERANCIA = Decimal("10")
_DEPOSITO = re.compile(r"DEP\.?\s*(DIN|DINHEIRO)|DEPOSITO\s+(EM\s+)?(DINHEIRO|ESPECIE)|\bESPECIE\b|BCO\s*24H|\bATM\b", re.I)
_PAGBANK = re.compile(r"PAGSEGURO|PAGBANK|PAG\s*SEG|PAGS\b|PAG\s*S\.?\s*A\b", re.I)
_TARIFA = re.compile(r"TARIFA|\bTAR\b|\bIOF\b|JUROS|ENCARGO|CESTA|MANUT|\bTX\b|TAXA|ANUIDADE|MULTA", re.I)

TUDO_CERTO, DIVERGENCIA, SEM_EXTRATO, INFORMATIVO = "TUDO CERTO", "DIVERGÊNCIA DETECTADA", "SEM EXTRATO", "PARA CONFERIR"


def _dec(v) -> Decimal:
    return Decimal(str(v or 0))


def _brl(v) -> str:
    v = Decimal(v).quantize(Decimal("0.01"))
    s = f"{abs(v):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{'-' if v < 0 else ''}R$ {s}"


def contas_do_posto(con, posto_id: int) -> list:
    return con.execute("SELECT * FROM conta_bancaria WHERE posto_id=? AND ativo=1 ORDER BY banco, conta_sufixo",
                       (posto_id,)).fetchall()


def _linhas(con, contas: list, de: date, ate: date) -> list[dict]:
    if not contas:
        return []
    marcas = ",".join("?" * len(contas))
    rotulo = {c["id"]: f"{c['banco']} {c['agencia'] or ''} …{c['conta_sufixo']}".replace("  ", " ") for c in contas}
    linhas = con.execute(f"SELECT * FROM extrato_linha WHERE conta_bancaria_id IN ({marcas}) AND data BETWEEN ? AND ?"
                         " ORDER BY data, id", (*[c["id"] for c in contas], de.isoformat(), ate.isoformat())).fetchall()
    return [{"id": r["id"], "conta": rotulo[r["conta_bancaria_id"]], "conta_id": r["conta_bancaria_id"], "data": r["data"],
             "valor": _dec(r["valor"]), "descricao": r["descricao"] or "", "categoria": r["categoria"] or ""} for r in linhas]


def _cobertura(con, contas: list) -> date | None:
    """Último dia coberto pelos extratos importados dessas contas."""
    if not contas:
        return None
    marcas = ",".join("?" * len(contas))
    r = con.execute(f"SELECT MAX(COALESCE(fim, '')) AS fim FROM extrato_arquivo WHERE conta_bancaria_id IN ({marcas})"
                    " AND situacao='lido'", [c["id"] for c in contas]).fetchone()
    r2 = con.execute(f"SELECT MAX(data) AS d FROM extrato_linha WHERE conta_bancaria_id IN ({marcas})",
                     [c["id"] for c in contas]).fetchone()
    datas = [date.fromisoformat(x[:10]) for x in (r["fim"] if r else None, r2["d"] if r2 else None) if x]
    return max(datas) if datas else None


def _saldo_conta(con, conta_id: int) -> dict:
    """Saldo informado no extrato mais recente dessa conta."""
    r = con.execute("SELECT saldo, saldo_em, saldo_disponivel FROM extrato_arquivo WHERE conta_bancaria_id=? AND situacao='lido'"
                    " AND saldo IS NOT NULL ORDER BY COALESCE(saldo_em, fim) DESC, id DESC LIMIT 1", (conta_id,)).fetchone()
    if r is None:
        return {"saldo": None, "saldo_em": None, "saldo_disponivel": None}
    return {"saldo": _dec(r["saldo"]), "saldo_em": r["saldo_em"],
            "saldo_disponivel": _dec(r["saldo_disponivel"]) if r["saldo_disponivel"] is not None else None}


def _internas(linhas: list[dict]) -> set[int]:
    """Pares crédito/débito do mesmo valor, no mesmo dia, entre contas diferentes do posto."""
    usados: set[int] = set()
    por_chave: dict = defaultdict(list)
    for l in linhas:
        por_chave[(l["data"], abs(l["valor"]))].append(l)
    for grupo in por_chave.values():
        creditos = [l for l in grupo if l["valor"] > 0]
        debitos = [l for l in grupo if l["valor"] < 0]
        for c in creditos:
            d = next((d for d in debitos if d["id"] not in usados and d["conta_id"] != c["conta_id"]), None)
            if d is not None:
                usados |= {c["id"], d["id"]}
    return usados


def montar_banco(con, posto_id: int, inicio: date, fim: date, sangrias_por_dia: dict[str, Decimal],
                 usa_pagbank: bool) -> dict:
    contas = contas_do_posto(con, posto_id)
    linhas = _linhas(con, contas, inicio, fim + timedelta(days=1))  # depósito do domingo cai na segunda
    cobertura = _cobertura(con, contas)
    internas = _internas(linhas)
    validas = [l for l in linhas if l["id"] not in internas]
    depositos = [l for l in validas if l["valor"] > 0 and (_DEPOSITO.search(l["descricao"]) or l["categoria"] == "depósito")
                 and not _PAGBANK.search(l["descricao"])]
    pagbank = [l for l in validas if l["valor"] > 0 and _PAGBANK.search(l["descricao"]) and l["data"] <= fim.isoformat()]
    tarifas = [l for l in validas if l["valor"] < 0 and (_TARIFA.search(l["descricao"]) or l["categoria"] == "tarifa")
               and l["data"] <= fim.isoformat()]

    dias = []
    for n in range((fim - inicio).days + 1):
        d = inicio + timedelta(days=n)
        dep_dia = (d + timedelta(days=1)).isoformat()
        esperado = _dec(sangrias_por_dia.get(d.isoformat(), 0))
        dep = sum((l["valor"] for l in depositos if l["data"] == dep_dia), Decimal(0))
        dias.append({"dia": d.isoformat(), "deposito_em": dep_dia, "sangrias": esperado, "depositos": dep, "diferenca": dep - esperado,
                     "coberto": cobertura is not None and cobertura >= d + timedelta(days=1)})
    esperado = sum((x["sangrias"] for x in dias if x["coberto"]), Decimal(0))
    depositado = sum((x["depositos"] for x in dias if x["coberto"]), Decimal(0))
    dif = depositado - esperado

    if not contas:
        f_din = {"status": SEM_EXTRATO, "motivo": "Nenhuma conta bancária ligada a este posto. Envie um OFX e vincule a conta."}
    elif not linhas or not any(x["coberto"] for x in dias):
        f_din = {"status": SEM_EXTRATO, "motivo": "O extrato importado não cobre esta semana. Envie o OFX da semana (até a segunda seguinte)."}
    elif abs(dif) <= TOLERANCIA:
        f_din = {"status": TUDO_CERTO, "motivo": "Depósitos em dinheiro iguais às sangrias (D+1)."}
    elif dif < 0:
        f_din = {"status": DIVERGENCIA, "motivo": f"{_brl(-dif)} das sangrias sem depósito no dia seguinte: depósito atrasado, "
                                                  "feito em outra conta ou dinheiro que não foi ao banco."}
    else:
        f_din = {"status": DIVERGENCIA, "motivo": f"{_brl(dif)} depositados a mais que as sangrias: provável dinheiro do cofre, "
                                                  "aporte ou da Conv. 24h na mesma conta. Conferir."}
    f_din.update({"esperado": esperado, "depositado": depositado, "diferenca": dif, "parcial": not all(x["coberto"] for x in dias)})

    total_pb = sum((l["valor"] for l in pagbank), Decimal(0))
    if not contas or not linhas:
        f_pb = {"status": SEM_EXTRATO, "motivo": "Sem extrato da semana."}
    elif usa_pagbank and not pagbank:
        f_pb = {"status": DIVERGENCIA, "motivo": "Nenhuma transferência do PagBank chegou às contas do posto na semana: "
                                                 "o dinheiro dos cartões pode estar parado na conta PagBank."}
    else:
        f_pb = {"status": INFORMATIVO if pagbank else TUDO_CERTO,
                "motivo": f"{len(pagbank)} transferência(s) do PagBank: {_brl(total_pb)}. Conferir com o saldo/repasses no app PagBank."
                if pagbank else "Posto sem PagBank nas contas importadas."}
    f_pb["total"] = total_pb

    total_tar = sum((-l["valor"] for l in tarifas), Decimal(0))
    f_tar = ({"status": SEM_EXTRATO, "motivo": "Sem extrato da semana."} if not linhas else
             {"status": INFORMATIVO if tarifas else TUDO_CERTO,
              "motivo": f"{len(tarifas)} lançamento(s) de tarifas/juros: {_brl(total_tar)}. Conferir com as despesas do posto."
              if tarifas else "Nenhuma tarifa ou juros na semana."})
    f_tar["total"] = total_tar

    return {"contas": [{"rotulo": f"{c['banco']} ag. {c['agencia'] or '—'} conta …{c['conta_sufixo']}", **_saldo_conta(con, c["id"])}
                       for c in contas],
            "cobertura": cobertura.isoformat() if cobertura else None,
            "dinheiro": {**f_din, "dias": dias, "depositos": depositos},
            "pagbank": {**f_pb, "lancamentos": pagbank},
            "tarifas": {**f_tar, "lancamentos": tarifas},
            "internas": [l for l in linhas if l["id"] in internas]}


def verificacoes(banco: dict) -> list[dict]:
    def v(nome, frente, grave=True):
        st = frente["status"]
        estado = "ok" if st in (TUDO_CERTO, INFORMATIVO) else ("alerta" if st == SEM_EXTRATO or not grave else "erro")
        return {"nome": nome, "estado": estado, "detalhe": f"{st}: {frente['motivo']}"}
    din = banco["dinheiro"]
    return [v("Banco: dinheiro das sangrias depositado (D+1)", din, grave=din.get("diferenca", 0) < 0),
            v("Banco: transferências do PagBank", banco["pagbank"], grave=False),
            v("Banco: tarifas e juros", banco["tarifas"], grave=False)]
