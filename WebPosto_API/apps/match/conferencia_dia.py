"""Conferência do dia: totais webPosto x sites (Premmia, PagBank) primeiro, divergências depois, detalhe no clique.

Sem tolerância de valor: R$ 0,01 de diferença já é DIVERGENTE. Diferença = webPosto − site
(positiva: o webPosto tem mais; negativa: o site tem mais).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from apps.match import banco, caminhos, unidades
from apps.match.explicar import dinheiro
from src.modules.cash_reconciliation.adapters import premmia_portal

SISTEMAS = (("premmia", "PREMMIA"), ("pagbank_edi", "PAGBANK"))
CONCILIADO, DIVERGENTE, SEM_DADOS = "CONCILIADO", "DIVERGENTE", "SEM DADOS"

ACAO_WEBPOSTO_MAIOR = ("WebPostos possui valor maior que o site. Verificar transações existentes apenas no WebPostos.",
                       ("Venda não processada pelo parceiro.", "Arquivo não importado.", "Falha na sincronização.",
                        "Lançamento duplicado no WebPostos.", "Transação pendente."))
ACAO_SITE_MAIOR = ("Site possui valor maior que o WebPostos. Verificar transações existentes apenas no site.",
                   ("Venda processada pelo parceiro e não recebida pelo WebPostos.", "Importação incompleta.",
                    "Falha de integração.", "Registro ausente no banco local."))
RESULTADO = {
    "falta_no_webposto": "Encontrado apenas no Site",
    "sobra_no_webposto": "Encontrado apenas no WebPostos",
    "valor_diferente": "Valores diferentes",
}


@dataclass
class Bloco:
    sistema: str                 # PREMMIA | PAGBANK
    webposto: Decimal | None
    site: Decimal | None
    motivo_sem_dados: str = ""
    tipo: str = ""               # tipo da fonte (premmia, pagbank_edi...)
    aprovacao: object = None     # aprovação válida do Diretor (totais iguais aos atuais)

    @property
    def aprovavel(self) -> bool:
        return self.status == CONCILIADO and self.aprovacao is None

    @property
    def diferenca(self) -> Decimal | None:
        return None if self.webposto is None or self.site is None else self.webposto - self.site

    @property
    def status(self) -> str:
        if self.diferenca is None:
            return SEM_DADOS
        return CONCILIADO if self.diferenca == 0 else DIVERGENTE

    @property
    def acao(self) -> tuple[str, tuple[str, ...]] | None:
        if self.status != DIVERGENTE:
            return None
        return ACAO_WEBPOSTO_MAIOR if self.diferenca > 0 else ACAO_SITE_MAIOR


@dataclass
class Linha:
    id: int
    dia: date
    sistema: str
    identificador: str
    valor_webposto: Decimal
    valor_site: Decimal
    resultado: str
    acao: str
    situacao: str
    tratado_por: str = ""   # quem resolveu (ou "automático")
    tratado_em: str = ""    # quando (ISO)

    @property
    def diferenca(self) -> Decimal:
        return self.valor_webposto - self.valor_site


@dataclass
class Conferencia:
    posto: object
    dia: date
    blocos: list[Bloco]
    linhas: list[Linha] = field(default_factory=list)

    @property
    def comparados(self) -> list[Bloco]:
        return [b for b in self.blocos if b.diferenca is not None]

    @property
    def total_webposto(self) -> Decimal:
        return sum((b.webposto for b in self.comparados), Decimal(0))

    @property
    def total_sites(self) -> Decimal:
        return sum((b.site for b in self.comparados), Decimal(0))

    @property
    def divergencia(self) -> Decimal:
        return self.total_webposto - self.total_sites

    @property
    def status(self) -> str:
        if any(b.status == DIVERGENTE for b in self.blocos):
            return DIVERGENTE
        if not self.comparados or any(b.status == SEM_DADOS for b in self.blocos):
            return SEM_DADOS
        return CONCILIADO


def _bloco(con, posto_id: int, tipo: str, nome: str, dia: date) -> Bloco | None:
    fonte = next((f for f in banco.fontes_do_posto(con, posto_id) if f["tipo"] == tipo), None)
    if fonte is None or not fonte["ativo"]:
        return None
    c = con.execute("SELECT situacao, total, total_webposto, erro_texto FROM coleta WHERE fonte_id=? AND dia=?",
                    (fonte["id"], str(dia))).fetchone()
    if c is None:
        return Bloco(nome, None, None, "Dia ainda não coletado. Use Coletar outro dia ou período.", tipo)
    if c["situacao"] not in ("ok", "sem_movimento"):
        return Bloco(nome, None, None, c["erro_texto"] or "A coleta deste dia falhou.", tipo)
    if c["total_webposto"] is None:
        return Bloco(nome, None, Decimal(c["total"] or 0), "Coletado sem comparação com o webPosto (falta a chave).",
                     tipo)
    bloco = Bloco(nome, Decimal(c["total_webposto"]), Decimal(c["total"] or 0), tipo=tipo)
    ap = banco.aprovacoes(con, posto_id, dia, dia).get((tipo, str(dia)))
    if ap is not None and Decimal(ap["total_site"]) == bloco.site and Decimal(ap["total_webposto"]) == bloco.webposto:
        bloco.aprovacao = ap  # vale só enquanto os totais forem os mesmos que o Diretor aprovou
    return bloco


def _identificador(r, dados: list[dict]) -> str:
    for d in dados:
        if d.get("nsu") and d["nsu"] != "—":
            return f"NSU {d['nsu']}"
    for d in dados:
        if d.get("autorizacao") and d["autorizacao"] != "—":
            return f"Aut. {d['autorizacao']}"
    return r["referencia"] or "—"


def montar(con, posto_id: int, dia: date) -> Conferencia | None:
    posto = banco.obter_posto(con, posto_id)
    if posto is None:
        return None
    blocos = [b for tipo, nome in SISTEMAS if (b := _bloco(con, posto_id, tipo, nome, dia)) is not None]
    nome_por_tipo = dict(SISTEMAS)
    linhas = []
    for r in con.execute("SELECT d.*, u.nome AS tratado_por_nome FROM divergencia d LEFT JOIN usuario u"
                         " ON u.id = d.resolvida_por WHERE d.posto_id=? AND d.dia=? ORDER BY d.fonte, d.id",
                         (posto_id, str(dia))):
        dados = json.loads(r["dados_json"]) if r["dados_json"] else []
        linhas.append(Linha(
            id=r["id"], dia=dia, sistema=nome_por_tipo.get(r["fonte"], r["fonte"]), identificador=_identificador(r, dados),
            valor_webposto=Decimal(r["valor_encontrado"] or 0), valor_site=Decimal(r["valor_esperado"] or 0),
            resultado=RESULTADO.get(r["tipo"], "Dados divergentes"), acao=r["correcao_pt"] or "",
            situacao=r["situacao"],
            tratado_por=(r["tratado_por_nome"] or ("automático" if r["situacao"] != "aberta" else "")),
            tratado_em=r["resolvida_em"] or ""))
    return Conferencia(posto, dia, blocos, linhas)


# ---------------------------------------------------------------- detalhe (segunda camada)

def _mascarar_cpf(cpf) -> str:
    dig = re.sub(r"\D", "", str(cpf or ""))
    return f"***.{dig[3:6]}.{dig[6:9]}-**" if len(dig) == 11 else "—"


def _cpfs_premmia(con, posto, dia: date) -> dict[str, str]:
    """NSU -> CPF mascarado, da planilha do Premmia guardada no computador (o PagBank não informa CPF)."""
    try:
        registros, _ = premmia_portal.ler_mensal(premmia_portal.caminho_mensal(
            unidades.do_posto(con, posto), dia, caminhos.premmia(posto["id"])))
    except Exception:  # noqa: BLE001 - sem planilha, sem CPF
        return {}
    return {str(r.get("Código Transação") or "").strip(): _mascarar_cpf(r.get("CPF")) for r in registros}


@dataclass
class Detalhe:
    linha: Linha
    dia: date
    webposto: list[dict]
    site: list[dict]
    explicacao: str
    criterios: list[str]
    abastecimentos: list[dict] = field(default_factory=list)
    alterar: list[dict] = field(default_factory=list)


def detalhe(con, divergencia_id: int) -> Detalhe | None:
    r = con.execute("SELECT * FROM divergencia WHERE id=?", (divergencia_id,)).fetchone()
    if r is None:
        return None
    dia = date.fromisoformat(r["dia"])
    conf = montar(con, r["posto_id"], dia)
    linha = next(l for l in conf.linhas if l.id == divergencia_id)
    dados = json.loads(r["dados_json"]) if r["dados_json"] else []
    cpfs = _cpfs_premmia(con, conf.posto, dia) if r["fonte"] == "premmia" else {}

    def campos(d: dict, site: bool) -> dict:
        return {"Data": dia.strftime("%d/%m/%Y"), "Hora": d.get("hora", "—"),
                "CPF": cpfs.get(str(d.get("nsu") or ""), "—") if site else "—",
                "NSU": d.get("nsu") or "—", "Código da venda": "—" if site else (d.get("venda") or "—"),
                "Valor": d.get("valor", "—"), "Autorização": d.get("autorizacao") or "—",
                "Administradora": d.get("administradora") or "—", "Funcionário": d.get("funcionario") or "—"}

    return Detalhe(linha, dia, [campos(d, False) for d in dados if d.get("lado") == "webPosto"],
                   [campos(d, True) for d in dados if d.get("lado") not in ("webPosto", "Abastecimento", "Alterar")],
                   r["explicacao_pt"] or "", json.loads(r["criterios_json"]) if r["criterios_json"] else [],
                   [d for d in dados if d.get("lado") == "Abastecimento"],
                   [d for d in dados if d.get("lado") == "Alterar"])


def valor(v) -> str:
    return dinheiro(v) if v is not None else "—"


# ---------------------------------------------------------------- aprovação do Diretor

def aprovar(con, posto_id: int, tipo: str, dias: list[date], usuario_id: int | None,
            motivo: str = "Aprovado pelo Diretor: total do dia confere ({total}).") -> int:
    """Aprova os dias em que o total do sistema confere (diferença zero). Fecha as ocorrências desses dias
    como resolvidas. Dias divergentes ou sem dados são ignorados. Devolve quantos dias foram aprovados."""
    aprovados = 0
    for dia in dias:
        conf = montar(con, posto_id, dia)
        bloco = next((b for b in (conf.blocos if conf else []) if b.tipo == tipo), None)
        if bloco is None or not bloco.aprovavel:
            continue
        banco.gravar_aprovacao(con, posto_id, tipo, dia, usuario_id, bloco.site, bloco.webposto)
        texto = motivo.format(total=dinheiro(bloco.site))
        for (did,) in con.execute("SELECT id FROM divergencia WHERE posto_id=? AND dia=? AND fonte=? AND situacao='aberta'",
                                  (posto_id, str(dia), tipo)).fetchall():
            banco.resolver_divergencia(con, did, "resolvida", usuario_id, texto)
        aprovados += 1
    return aprovados


# ---------------------------------------------------------------- período

@dataclass
class BlocoPeriodo:
    sistema: str
    tipo: str
    dias: list[Bloco]

    @property
    def comparados(self) -> list[Bloco]:
        return [b for b in self.dias if b.diferenca is not None]

    @property
    def webposto(self) -> Decimal | None:
        return sum((b.webposto for b in self.comparados), Decimal(0)) if self.comparados else None

    @property
    def site(self) -> Decimal | None:
        return sum((b.site for b in self.comparados), Decimal(0)) if self.comparados else None

    @property
    def diferenca(self) -> Decimal | None:
        return None if self.webposto is None else self.webposto - self.site

    @property
    def divergentes(self) -> int:
        return sum(1 for b in self.dias if b.status == DIVERGENTE)

    @property
    def sem_dados(self) -> int:
        return sum(1 for b in self.dias if b.status == SEM_DADOS)

    @property
    def aprovados(self) -> int:
        return sum(1 for b in self.dias if b.aprovacao is not None)

    @property
    def aprovaveis(self) -> int:
        return sum(1 for b in self.dias if b.aprovavel)

    @property
    def status(self) -> str:
        """Dia a dia: um dia com R$ 0,01 de diferença já deixa o período DIVERGENTE (não compensa com outro)."""
        if self.divergentes:
            return DIVERGENTE
        if not self.comparados or self.sem_dados:
            return SEM_DADOS
        return CONCILIADO

    @property
    def acao(self):
        if self.status != DIVERGENTE:
            return None
        if self.diferenca == 0:
            return ("Há dias com diferença para os dois lados que se anulam no período. Veja o quadro dia a dia.", ())
        return ACAO_WEBPOSTO_MAIOR if self.diferenca > 0 else ACAO_SITE_MAIOR

    @property
    def motivo_sem_dados(self) -> str:
        return f"{self.sem_dados} dia(s) sem coleta ou sem comparação." if self.sem_dados else ""


@dataclass
class ConferenciaPeriodo:
    posto: object
    inicio: date
    fim: date
    dias: list[Conferencia]

    @property
    def blocos(self) -> list[BlocoPeriodo]:
        tipos = []
        for c in self.dias:
            for b in c.blocos:
                if (b.tipo, b.sistema) not in tipos:
                    tipos.append((b.tipo, b.sistema))
        return [BlocoPeriodo(nome, tipo, [b for c in self.dias for b in c.blocos if b.tipo == tipo])
                for tipo, nome in tipos]

    @property
    def linhas(self) -> list[Linha]:
        return [l for c in self.dias for l in c.linhas]

    @property
    def comparados(self) -> list[BlocoPeriodo]:
        return [b for b in self.blocos if b.diferenca is not None]

    @property
    def total_webposto(self) -> Decimal:
        return sum((b.webposto for b in self.comparados), Decimal(0))

    @property
    def total_sites(self) -> Decimal:
        return sum((b.site for b in self.comparados), Decimal(0))

    @property
    def divergencia(self) -> Decimal:
        return self.total_webposto - self.total_sites

    @property
    def dias_conciliados(self) -> int:
        return sum(1 for c in self.dias if c.status == CONCILIADO)

    @property
    def abertas(self) -> int:
        return sum(1 for l in self.linhas if l.situacao == "aberta")

    @property
    def aprovacoes(self) -> int:
        return sum(1 for c in self.dias for b in c.blocos if b.aprovacao is not None)

    @property
    def aprovaveis(self) -> int:
        return sum(1 for c in self.dias for b in c.blocos if b.aprovavel)

    @property
    def ultima_aprovacao(self):
        todas = [b.aprovacao for c in self.dias for b in c.blocos if b.aprovacao is not None]
        return max(todas, key=lambda a: a["aprovado_em"]) if todas else None

    @property
    def status(self) -> str:
        blocos = self.blocos
        if any(b.status == DIVERGENTE for b in blocos):
            return DIVERGENTE
        if not self.comparados or any(b.status == SEM_DADOS for b in blocos):
            return SEM_DADOS
        return CONCILIADO


def montar_periodo(con, posto_id: int, inicio: date, fim: date) -> ConferenciaPeriodo | None:
    posto = banco.obter_posto(con, posto_id)
    if posto is None:
        return None
    dias = [montar(con, posto_id, date.fromordinal(n)) for n in range(inicio.toordinal(), fim.toordinal() + 1)]
    return ConferenciaPeriodo(posto, inicio, fim, [d for d in dias if d is not None])
