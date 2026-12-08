"""Painel por frentista e padrões suspeitos, a partir das ocorrências da conferência (Premmia e PagBank).

Só lê o que o Logos Match já guardou; não acusa ninguém: aponta padrões para o Diretor conferir.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from apps.match.sugestoes import ACOES

SEM_FRENTISTA = "funcionário não identificado"
_CAMPOS_ERRO = ("Hora", "Bandeira / administradora", "NSU", "Autorização", "Valor")


def autorizacao_inventada(texto: str | None) -> bool:
    """Autorização digitada para preencher o campo: 3123123, 12312321, 02112026A (data do dia)..."""
    t = (texto or "").strip().upper()
    if not t or t == "—":
        return False
    if t.isdigit() and ((len(t) >= 7 and len(set(t)) <= 3) or (len(t) >= 4 and len(set(t)) == 1)):
        return True  # dígitos repetidos (3123123, 12312321, 999999); 855995 é autorização real
    m = re.fullmatch(r"(\d{2})(\d{2})(\d{4})[A-Z]{0,3}", t)  # a data do dia (ddmmaaaa) + iniciais
    return bool(m) and 1 <= int(m[1]) <= 31 and 1 <= int(m[2]) <= 12 and 2000 <= int(m[3]) <= 2100


@dataclass
class Frentista:
    nome: str
    postos: set[str] = field(default_factory=set)
    ocorrencias: int = 0
    valor: Decimal = Decimal(0)
    abertas: int = 0
    dias: set[str] = field(default_factory=set)
    por_acao: dict[str, int] = field(default_factory=dict)
    erros: dict[str, int] = field(default_factory=dict)  # Hora, Bandeira, NSU, Autorização, Valor
    autorizacoes_inventadas: int = 0
    anterior: int = 0  # ocorrências no período anterior de mesmo tamanho

    @property
    def variacao(self) -> int:
        return self.ocorrencias - self.anterior


@dataclass
class Padrao:
    gravidade: str   # alto | medio
    frentista: str
    titulo: str
    detalhe: str


@dataclass
class Painel:
    inicio: date
    fim: date
    frentistas: list[Frentista]
    padroes: list[Padrao]
    sem_frentista: int

    @property
    def total(self) -> int:
        return sum(f.ocorrencias for f in self.frentistas)

    @property
    def valor(self) -> Decimal:
        return sum((f.valor for f in self.frentistas), Decimal(0))


def _linhas(con, posto_ids: list[int], inicio: date, fim: date):
    if not posto_ids:
        return []
    marcas = ",".join("?" * len(posto_ids))
    return con.execute(
        f"SELECT d.*, p.apelido AS posto_apelido, p.nome AS posto_nome FROM divergencia d JOIN posto p ON p.id=d.posto_id"
        f" WHERE d.posto_id IN ({marcas}) AND d.dia BETWEEN ? AND ? AND d.fonte IN ('premmia','pagbank_edi')",
        (*posto_ids, str(inicio), str(fim))).fetchall()


def _valor(r) -> Decimal:
    if r["tipo"] == "valor_diferente":
        return abs(Decimal(r["valor_esperado"] or 0) - Decimal(r["valor_encontrado"] or 0))
    return Decimal(r["valor_esperado"] or 0) or Decimal(r["valor_encontrado"] or 0)


def montar(con, posto_ids: list[int], inicio: date, fim: date) -> Painel:
    por: dict[str, Frentista] = {}
    sem = 0
    for r in _linhas(con, posto_ids, inicio, fim):
        acao = r["acao"] or "analisar"
        nome = (r["responsavel"] or "").strip()
        if acao == "vincular":  # mesma venda: o dinheiro está certo, não conta como erro do frentista
            continue
        if not nome or nome.startswith(SEM_FRENTISTA):
            sem += 1
            continue
        f = por.setdefault(nome, Frentista(nome))
        f.postos.add(r["posto_apelido"] or r["posto_nome"])
        f.ocorrencias += 1
        f.valor += _valor(r)
        f.dias.add(r["dia"])
        f.abertas += r["situacao"] == "aberta"
        f.por_acao[acao] = f.por_acao.get(acao, 0) + 1
        for d in json.loads(r["dados_json"] or "[]"):
            if d.get("lado") == "Alterar" and d.get("campo") in _CAMPOS_ERRO:
                f.erros[d["campo"]] = f.erros.get(d["campo"], 0) + 1
                if d["campo"] == "Autorização" and autorizacao_inventada(d.get("de")):
                    f.autorizacoes_inventadas += 1
    dias = (fim - inicio).days + 1
    for r in _linhas(con, posto_ids, inicio - timedelta(days=dias), inicio - timedelta(days=1)):
        nome = (r["responsavel"] or "").strip()
        if nome in por:
            por[nome].anterior += 1
    lista = sorted(por.values(), key=lambda f: (-f.ocorrencias, -f.valor))
    return Painel(inicio, fim, lista, padroes(lista), sem)


def padroes(lista: list[Frentista]) -> list[Padrao]:
    """Regras simples e explicáveis. O Diretor confere; o sistema não conclui que houve desvio."""
    saida = []
    for f in lista:
        excluir = f.por_acao.get("excluir", 0)
        if excluir >= 2:
            saida.append(Padrao("alto", f.nome, "Lançamentos sem venda na maquininha",
                                f"{excluir} cartão(ões) lançado(s) no webPosto que não passaram na maquininha nem têm"
                                " abastecimento. Conferir o caixa."))
        forma = f.por_acao.get("corrigir_forma", 0)
        if forma >= 3:
            saida.append(Padrao("alto", f.nome, "Vendas no cartão lançadas como dinheiro",
                                f"{forma} venda(s) pagas na maquininha lançadas como dinheiro: o caixa em dinheiro fica"
                                " maior do que deveria."))
        if f.autorizacoes_inventadas >= 2:
            saida.append(Padrao("medio", f.nome, "Autorização digitada sem conferir",
                                f"{f.autorizacoes_inventadas} lançamento(s) com autorização inventada (ex.: 3123123,"
                                " data do dia). Orientar a copiar a autorização do comprovante."))
        if f.erros.get("Hora", 0) >= 3:
            saida.append(Padrao("medio", f.nome, "Lançamentos manuais com a hora errada",
                                f"{f.erros['Hora']} lançamento(s) com a hora padrão (00:00, 01:00, 12:00) em vez da hora da venda."))
        if f.erros.get("Bandeira / administradora", 0) >= 2:
            saida.append(Padrao("medio", f.nome, "Bandeira errada",
                                f"{f.erros['Bandeira / administradora']} lançamento(s) com a bandeira ou o PIX trocados."))
        if f.anterior and f.ocorrencias >= 2 * f.anterior and f.ocorrencias - f.anterior >= 3:
            saida.append(Padrao("medio", f.nome, "Ocorrências aumentaram",
                                f"{f.ocorrencias} no período, contra {f.anterior} no período anterior."))
    return sorted(saida, key=lambda p: (p.gravidade != "alto", p.frentista))


def rotulo_acao(acao: str) -> str:
    return ACOES.get(acao, acao)
