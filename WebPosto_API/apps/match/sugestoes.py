"""Ação sugerida para cada divergência Premmia x webPosto (só sugere; nada é gravado no webPosto).

Ações: vincular (a mesma venda está nos dois lados com hora/NSU/forma diferentes; nada a incluir nem
excluir), incluir (está no Premmia, falta no webPosto), excluir (está no webPosto, sem Premmia e sem
abastecimento), corrigir_forma (a venda existe, mas a forma de pagamento está errada), corrigir_valor
(mesmo cartão com valor diferente) e analisar (não dá para decidir com segurança: divergência não resolvida).
Cada ocorrência leva os critérios usados, para o log e para quem confere.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Iterable

from apps.match.explicar import _ALERTAS_DE_VALOR, dinheiro
from src.modules.cash_reconciliation.domain.cartoes import (
    Abastecimento, Atribuicao, CartaoErp, Investigacao, ResultadoCartoes, TransacaoAdquirente,
)
from src.modules.cash_reconciliation.domain.tempo import formatar_hora
from src.modules.cash_reconciliation.rules.cartoes import JANELA_ABASTECIMENTO, TOLERANCIA_RELOGIO

ACOES = {
    "incluir": "Incluir no webPosto",
    "excluir": "Excluir do webPosto",
    "corrigir_forma": "Corrigir a forma de pagamento",
    "corrigir_valor": "Corrigir o valor",
    "vincular": "Mesma venda: acertar o lançamento",
    "alterar": "Alterar o lançamento no webPosto",
    "analisar": "Analisar manualmente",
}
_SEM_FRENTISTA = "funcionário não identificado"


@dataclass
class Ocorrencia:
    acao: str
    tipo: str
    valor: Decimal
    funcionario: str
    referencia: str
    explicacao: str
    correcao: str
    criterios: list[str] = field(default_factory=list)
    abastecimento: str | None = None
    nao_resolvida: bool = False
    nsu: str | None = None
    caixa_codigo: int | None = None
    valor_premmia: Decimal = Decimal(0)
    valor_webposto: Decimal = Decimal(0)
    id: int | None = None            # linha da divergência no banco (para marcar como resolvida)
    situacao: str = "aberta"         # aberta | resolvida | nao_procede
    resolucao: str = ""              # "Resolvido por Ana em 15/11/2026 10:20 — motivo"
    dados: list[dict] = field(default_factory=list)  # uma linha por registro: lado, administradora, autorização...

    def para_banco(self) -> dict:
        """Formato de `banco.gravar_divergencias` (mais ação, critérios e abastecimento)."""
        return {"tipo": self.tipo, "valor_esperado": self.valor_premmia, "valor_encontrado": self.valor_webposto,
                "nsu": self.nsu, "caixa_codigo": self.caixa_codigo, "responsavel": self.funcionario,
                "explicacao_pt": self.explicacao, "correcao_pt": self.correcao, "acao": self.acao,
                "criterios": self.criterios, "abastecimento": self.abastecimento, "referencia": self.referencia,
                "dados": self.dados}


def _abast(a: Abastecimento) -> str:
    partes = [f"abastecimento {a.codigo}"]
    if a.bico is not None:
        partes.append(f"bico {a.bico}")
    partes.append(formatar_hora(a.momento))
    partes.append(dinheiro(a.valor))
    if a.frentista is not None:
        partes.append(f"{a.nome_frentista or 'frentista'} ({a.frentista})")
    return " · ".join(partes)


def _frentista_abast(a: Abastecimento) -> str:
    return f"{a.nome_frentista or 'nome indisponível'} ({a.frentista})" if a.frentista is not None else _SEM_FRENTISTA


def _funcionario_cartao(c: CartaoErp) -> str:
    return f"{c.nome_frentista or 'nome indisponível'} ({c.frentista})" if c.frentista is not None else _SEM_FRENTISTA


def _ref_cartao(c: CartaoErp) -> str:
    partes = [f"cartão {c.codigo}"]
    if c.venda_codigo:
        partes.append(f"venda {c.venda_codigo}")
    if c.nsu:
        partes.append(f"NSU {c.nsu}")
    partes.append(formatar_hora(c.momento))
    return " · ".join(partes)


def _a_maior_base(inv: Investigacao) -> Ocorrencia:
    t = inv.transacao
    ref = f"Premmia NSU {t.nsu or '—'} · {formatar_hora(t.momento)} · {dinheiro(t.valor)}"
    base = dict(tipo="falta_no_webposto", valor=t.valor, referencia=ref, nsu=t.nsu, valor_premmia=t.valor)
    melhor = inv.candidatos[0] if inv.candidatos else None
    if inv.atribuicao == Atribuicao.ATRIBUIDO and melhor is not None:
        criterios = [*melhor.motivos, f"{melhor.pontos} pontos", "único abastecimento compatível"]
        quem = inv.responsavel
        if inv.troca_de_forma:
            return Ocorrencia(acao="corrigir_forma", funcionario=quem, criterios=criterios,
                              abastecimento=_abast(melhor.abastecimento), **base,
                              explicacao=f"Venda de {dinheiro(t.valor)} paga com Premmia às {formatar_hora(t.momento)}"
                                         f" foi lançada como dinheiro no webPosto ({quem}).",
                              correcao="Trocar a forma de pagamento da venda de dinheiro para Premmia no webPosto.")
        return Ocorrencia(acao="incluir", funcionario=quem, criterios=criterios,
                          abastecimento=_abast(melhor.abastecimento), **base,
                          explicacao=f"Venda de {dinheiro(t.valor)} às {formatar_hora(t.momento)} está no Premmia"
                                     f" e não foi lançada no webPosto. Responsável: {quem}.",
                          correcao=f"Lançar o Premmia de {dinheiro(t.valor)} (NSU {t.nsu or '—'}) no caixa de {quem}.")
    frentistas = {c.abastecimento.frentista for c in inv.candidatos}
    if len(inv.candidatos) > 1 and len(frentistas) == 1 and None not in frentistas:
        a = inv.candidatos[0].abastecimento
        quem = _frentista_abast(a)
        return Ocorrencia(acao="incluir", funcionario=quem, abastecimento=_abast(a), **base,
                          criterios=[f"{len(inv.candidatos)} abastecimentos possíveis, todos de {quem}",
                                     "o frentista é certo mesmo sem saber qual abastecimento"],
                          explicacao=f"Venda de {dinheiro(t.valor)} às {formatar_hora(t.momento)} está no Premmia"
                                     f" e não foi lançada no webPosto. Os abastecimentos possíveis são todos de {quem}.",
                          correcao=f"Lançar o Premmia de {dinheiro(t.valor)} (NSU {t.nsu or '—'}) no caixa de {quem}.")
    if inv.candidatos:
        criterios = [f"{len(inv.candidatos)} abastecimentos possíveis, nenhum com certeza"] + [
            f"{_abast(c.abastecimento)} ({c.pontos} pontos)" for c in inv.candidatos[:3]]
    else:
        criterios = ["sem abastecimento de mesmo valor até "
                     f"{int(JANELA_ABASTECIMENTO / timedelta(minutes=1))} min antes da venda"]
    return Ocorrencia(acao="analisar", funcionario=_SEM_FRENTISTA, criterios=criterios, nao_resolvida=True, **base,
                      explicacao=f"Venda de {dinheiro(t.valor)} às {formatar_hora(t.momento)} está no Premmia e não"
                                 " foi lançada no webPosto, mas não dá para saber com certeza quem atendeu.",
                      correcao="Conferir com os frentistas do horário e lançar no caixa certo.")


def _abastecimentos_do_cartao(c: CartaoErp, abastecimentos: list[Abastecimento], janela, tolerancia):
    mesma_venda = [a for a in abastecimentos if c.venda_codigo and a.venda_codigo == c.venda_codigo]
    if mesma_venda:
        return mesma_venda, "mesma venda no webPosto"
    perto = [a for a in abastecimentos if a.valor == c.valor
             and -tolerancia <= c.momento - a.momento <= janela]
    return perto, f"mesmo valor até {int(janela / timedelta(minutes=1))} min antes do lançamento"


def _a_menor_base(c: CartaoErp, abastecimentos, janela, tolerancia) -> Ocorrencia:
    quem = _funcionario_cartao(c)
    base = dict(tipo="sobra_no_webposto", valor=c.valor, funcionario=quem, referencia=_ref_cartao(c), nsu=c.nsu,
                caixa_codigo=c.caixa_codigo, valor_webposto=c.valor)
    lancado = f"Premmia de {dinheiro(c.valor)} lançado no webPosto às {formatar_hora(c.momento)} ({quem})"
    if c.motivo and "não encontrado no portal" not in c.motivo:  # cancelado, estornado, NSU repetido
        return Ocorrencia(acao="excluir", criterios=[c.motivo], **base,
                          explicacao=f"{lancado}: {c.motivo}.",
                          correcao="Excluir o lançamento no webPosto (ou trocar para a forma realmente recebida).")
    achados, criterio = _abastecimentos_do_cartao(c, abastecimentos, janela, tolerancia)
    if len(achados) == 1:
        a = achados[0]
        return Ocorrencia(acao="corrigir_forma", criterios=["não está no portal Premmia", criterio],
                          abastecimento=_abast(a), **base,
                          explicacao=f"{lancado} não está no Premmia, mas o abastecimento existe"
                                     f" ({_frentista_abast(a)}). A venda aconteceu: o pagamento foi em outra forma.",
                          correcao="Conferir com o frentista como o cliente pagou e trocar a forma no webPosto.")
    if achados:
        return Ocorrencia(acao="analisar", nao_resolvida=True, **base,
                          criterios=["não está no portal Premmia",
                                     f"{len(achados)} abastecimentos possíveis ({criterio})"]
                          + [_abast(a) for a in achados[:3]],
                          explicacao=f"{lancado} não está no Premmia e há mais de um abastecimento que pode ser dele.",
                          correcao="Conferir com o frentista qual abastecimento é e como foi pago.")
    return Ocorrencia(acao="excluir", **base,
                      criterios=["não está no portal Premmia", f"sem abastecimento ({criterio})"],
                      explicacao=f"{lancado} não está no Premmia nem tem abastecimento correspondente:"
                                 " possível divergência de caixa.",
                      correcao="Excluir o lançamento no webPosto depois de conferir com o frentista.")


_MESMO_HORARIO = timedelta(minutes=10)  # par de mesmo valor tão perto é a mesma venda
_JUNTO = timedelta(minutes=2)  # partes de um mesmo pagamento dividido no Premmia


def _livre(c: CartaoErp) -> bool:
    """Lançamento do webPosto que pode ser a contrapartida de uma venda (não cancelado nem NSU repetido)."""
    return not c.motivo or "não encontrado no portal" in c.motivo


def _grupos(invs: list[Investigacao]) -> list[list[Investigacao]]:
    """Vendas do Premmia feitas no mesmo minuto (pagamento dividido), na ordem do horário."""
    grupos: list[list[Investigacao]] = []
    for inv in sorted(invs, key=lambda i: i.transacao.momento):
        if grupos and inv.transacao.momento - grupos[-1][-1].transacao.momento <= _JUNTO:
            grupos[-1].append(inv)
        else:
            grupos.append([inv])
    return grupos


def _partes(g: list[Investigacao]) -> str:
    return " + ".join(dinheiro(i.transacao.valor) for i in g)


def _vinculo_base(g: list[Investigacao], c: CartaoErp) -> Ocorrencia:
    t0 = g[0].transacao
    soma = sum((i.transacao.valor for i in g), Decimal(0))
    atrib = next((i for i in g if i.atribuicao == Atribuicao.ATRIBUIDO), None)
    quem = atrib.responsavel if atrib else _funcionario_cartao(c)
    venda = (f"Premmia de {_partes(g)} às {formatar_hora(t0.momento)}" if len(g) > 1
             else f"Premmia de {dinheiro(soma)} às {formatar_hora(t0.momento)}")
    extra = " (a venda foi lançada como dinheiro)" if any(i.troca_de_forma for i in g) else ""
    criterios = ["soma igual ao lançamento" if len(g) > 1 else "mesmo valor", "mesmo dia",
                 "lançamento do webPosto sem Premmia correspondente"]
    if len(g) > 1:
        criterios.insert(0, f"pagamento dividido em {len(g)} partes no Premmia")
    if c.tipo_inclusao == "Manualmente" or not c.venda_codigo:
        criterios.append("lançamento manual sem venda")
    return Ocorrencia(
        acao="vincular", tipo="mesma_venda", valor=soma, funcionario=quem,
        referencia=f"Premmia NSU {', '.join(i.transacao.nsu or '—' for i in g)} · {_ref_cartao(c)}",
        nsu=t0.nsu, caixa_codigo=c.caixa_codigo, valor_premmia=soma, valor_webposto=c.valor, criterios=criterios,
        abastecimento=_abast(atrib.candidatos[0].abastecimento) if atrib and atrib.candidatos else None,
        explicacao=f"{venda}{extra} e lançamento de {dinheiro(c.valor)} às {formatar_hora(c.momento)} no webPosto"
                   " são, muito provavelmente, a mesma venda: o dinheiro está certo, o lançamento ficou com"
                   " horário, NSU ou forma diferentes.",
        correcao="Não incluir nem excluir. Conferir e, se for a mesma venda, acertar o lançamento"
                 " (venda, horário e NSU) no webPosto.")


def _dividido_com_abastecimento_base(g: list[Investigacao], abastecimentos, janela, tolerancia) -> Ocorrencia | None:
    soma = sum((i.transacao.valor for i in g), Decimal(0))
    t0 = g[0].transacao
    achados = [a for a in abastecimentos if a.valor == soma and -tolerancia <= t0.momento - a.momento <= janela]
    frentistas = {a.frentista for a in achados}
    if not achados or len(frentistas) != 1 or (len(achados) > 1 and None in frentistas):
        return None
    a = min(achados, key=lambda x: abs(t0.momento - x.momento))
    quem = _frentista_abast(a)
    return Ocorrencia(
        acao="incluir", tipo="falta_no_webposto", valor=soma, funcionario=quem, nsu=t0.nsu, valor_premmia=soma,
        referencia=f"Premmia NSU {', '.join(i.transacao.nsu or '—' for i in g)} · {formatar_hora(t0.momento)}",
        abastecimento=_abast(a),
        criterios=[f"pagamento dividido em {len(g)} partes no Premmia ({_partes(g)})",
                   "soma igual ao abastecimento", "único abastecimento compatível" if len(achados) == 1
                   else f"{len(achados)} abastecimentos possíveis, todos de {quem}"],
        explicacao=f"Venda de {dinheiro(soma)} paga com Premmia em {len(g)} partes ({_partes(g)}) às"
                   f" {formatar_hora(t0.momento)} não foi lançada no webPosto. Responsável: {quem}.",
        correcao=f"Lançar o Premmia de {dinheiro(soma)} no caixa de {quem}.")


_MAX_LOTE = 80                 # vendas soltas consideradas para achar um lançamento em lote
_MAX_LOTE_CENTAVOS = 5_000_000  # R$ 50.000


def _manual(c: CartaoErp) -> bool:
    return c.tipo_inclusao == "Manualmente" or not c.venda_codigo


def _subconjunto(alvo: Decimal, invs: list[Investigacao]) -> list[Investigacao] | None:
    """Vendas cuja soma é exatamente `alvo` (em centavos), preferindo as primeiras do dia."""
    centavos = int(alvo * 100)
    if centavos <= 0 or centavos > _MAX_LOTE_CENTAVOS or len(invs) > _MAX_LOTE:
        return None
    ordem = sorted(invs, key=lambda i: i.transacao.momento)
    alcancado: dict[int, list[int]] = {0: []}
    for n, inv in enumerate(ordem):
        v = int(inv.transacao.valor * 100)
        for soma, usados in list(alcancado.items()):
            nova = soma + v
            if nova <= centavos and nova not in alcancado:
                alcancado[nova] = usados + [n]
        if centavos in alcancado:
            break
    achado = alcancado.get(centavos)
    return [ordem[n] for n in achado] if achado else None


def _lote_base(g: list[Investigacao], c: CartaoErp) -> Ocorrencia:
    nome_fonte = "Premmia"  # trocado pelo nome da adquirente em `ocorrencias`
    por: dict[str, Decimal] = {}
    for i in g:
        quem = i.responsavel if i.atribuicao == Atribuicao.ATRIBUIDO else _SEM_FRENTISTA
        por[quem] = por.get(quem, Decimal(0)) + i.transacao.valor
    em_dinheiro = sum(1 for i in g if i.troca_de_forma)
    ini, fim = g[0].transacao.momento, max(i.transacao.momento for i in g)
    criterios = [f"soma exata de {len(g)} vendas soltas do dia", "lançamento manual sem venda"]
    if em_dinheiro:
        criterios.append(f"{em_dinheiro} delas lançadas como dinheiro")
    criterios += [f"{quem}: {dinheiro(v)}" for quem, v in sorted(por.items(), key=lambda x: -x[1])]
    return Ocorrencia(
        acao="vincular", tipo="mesma_venda", valor=c.valor, funcionario=_SEM_FRENTISTA if len(por) > 1 else next(iter(por)),
        referencia=f"{_ref_cartao(c)} · {len(g)} vendas de {formatar_hora(ini)} a {formatar_hora(fim)}",
        nsu=None, caixa_codigo=c.caixa_codigo, valor_premmia=c.valor, valor_webposto=c.valor, criterios=criterios,
        explicacao=f"O lançamento manual de {dinheiro(c.valor)} às {formatar_hora(c.momento)} no webPosto é a soma de"
                   f" {len(g)} vendas {nome_fonte} de {formatar_hora(ini)} a {formatar_hora(fim)} lançadas em lote"
                   + (f" ({em_dinheiro} tinham sido lançadas como dinheiro)" if em_dinheiro else "")
                   + ". O caixa fecha, mas o controle por frentista se perde.",
        correcao="Não incluir nem excluir. Para o controle por frentista, lançar as vendas uma a uma (trocando a"
                 " forma das que foram como dinheiro) e apagar o lançamento em lote.")


def _dividido_sem_certeza_base(g: list[Investigacao], abastecimentos, janela, tolerancia) -> Ocorrencia:
    soma = sum((i.transacao.valor for i in g), Decimal(0))
    t0 = g[0].transacao
    achados = [a for a in abastecimentos if a.valor == soma and -tolerancia <= t0.momento - a.momento <= janela]
    criterios = [f"pagamento dividido em {len(g)} partes no Premmia ({_partes(g)})"]
    if achados:
        criterios += [f"{len(achados)} abastecimentos de {dinheiro(soma)} possíveis, nenhum com certeza"] + [
            _abast(a) for a in achados[:3]]
    else:
        criterios.append(f"sem abastecimento de {dinheiro(soma)} até "
                         f"{int(janela / timedelta(minutes=1))} min antes da venda")
    return Ocorrencia(
        acao="analisar", tipo="falta_no_webposto", valor=soma, funcionario=_SEM_FRENTISTA, nsu=t0.nsu,
        valor_premmia=soma, nao_resolvida=True, criterios=criterios,
        referencia=f"Premmia NSU {', '.join(i.transacao.nsu or '—' for i in g)} · {formatar_hora(t0.momento)}",
        explicacao=f"Venda de {dinheiro(soma)} paga com Premmia em {len(g)} partes ({_partes(g)}) às"
                   f" {formatar_hora(t0.momento)} não foi lançada no webPosto, e não dá para saber com certeza"
                   " quem atendeu.",
        correcao=f"Conferir com os frentistas do horário e lançar o Premmia de {dinheiro(soma)} no caixa certo.")


NOME_FONTE = {"PREMMIA": "Premmia", "PAGBANK": "PagBank"}


def _administradora_t(t: TransacaoAdquirente) -> str:
    nome = NOME_FONTE.get(t.adquirente, t.adquirente.title())
    bandeira = "PIX" if (t.bandeira or "").strip().upper() == "BACEN" else t.bandeira  # o PagBank chama o PIX de BACEN
    return f"{nome} {bandeira}" if bandeira else nome


def _linha_t(t: TransacaoAdquirente, funcionario: str) -> dict:
    """O que a maquininha registrou (para lançar no webPosto)."""
    return {"lado": NOME_FONTE.get(t.adquirente, t.adquirente.title()), "administradora": _administradora_t(t),
            "autorizacao": t.autorizacao or "—", "nsu": t.nsu or "—", "valor": dinheiro(t.valor),
            "hora": formatar_hora(t.momento), "funcionario": funcionario}


def _linha_c(c: CartaoErp) -> dict:
    """O que está lançado no webPosto (para corrigir ou excluir)."""
    return {"lado": "webPosto", "administradora": c.administradora or "—", "autorizacao": c.autorizacao or "—",
            "nsu": c.nsu or c.nsu_tef or "—", "valor": dinheiro(c.valor), "hora": formatar_hora(c.momento),
            "funcionario": _funcionario_cartao(c), "venda": str(c.venda_codigo) if c.venda_codigo else "—"}


def _resp(i: Investigacao) -> str:
    return i.responsavel if i.atribuicao == Atribuicao.ATRIBUIDO else _SEM_FRENTISTA


JANELA_SUGESTAO = timedelta(minutes=30)  # abastecimentos mostrados como sugestão (mais largo que a regra)
MAX_SUGERIDOS = 5


def sugeridos(momento, valor: Decimal, abastecimentos, janela: timedelta = JANELA_SUGESTAO,
              tolerancia: timedelta = TOLERANCIA_RELOGIO, limite: int = MAX_SUGERIDOS) -> list[dict]:
    """Abastecimentos da API do webPosto perto da hora da venda: valor igual primeiro, depois o valor mais
    próximo e o horário mais próximo. Cada um vira uma linha 'Abastecimento' nos dados da ocorrência."""
    perto = [a for a in abastecimentos if -tolerancia <= momento - a.momento <= max(janela, JANELA_SUGESTAO)]
    perto.sort(key=lambda a: (a.valor != valor, abs(a.valor - valor), abs(momento - a.momento)))
    linhas = []
    for a in perto[:limite]:
        minutos = int((momento - a.momento) / timedelta(minutes=1))
        linhas.append({
            "lado": "Abastecimento", "codigo": str(a.codigo), "hora": formatar_hora(a.momento), "valor": dinheiro(a.valor),
            "minutos": minutos, "valor_igual": a.valor == valor, "diferenca": dinheiro(a.valor - valor),
            "bico": str(a.bico) if a.bico is not None else "—",
            "litros": f"{a.litros:.2f} L".replace(".", ",") if a.litros is not None else "—",
            "funcionario": _frentista_abast(a), "venda": str(a.venda_codigo) if a.venda_codigo else "—"})
    return linhas


def _a_maior(inv: Investigacao, abastecimentos=(), janela=JANELA_ABASTECIMENTO, tolerancia=TOLERANCIA_RELOGIO) -> Ocorrencia:
    oc = _a_maior_base(inv)
    t = inv.transacao
    oc.dados = [_linha_t(t, oc.funcionario)] + sugeridos(t.momento, t.valor, abastecimentos, janela, tolerancia)
    return oc


def _a_menor(c: CartaoErp, abastecimentos, janela, tolerancia) -> Ocorrencia:
    oc = _a_menor_base(c, abastecimentos, janela, tolerancia)
    oc.dados = [_linha_c(c)] + sugeridos(c.momento, c.valor, abastecimentos, janela, tolerancia)
    return oc


_BANDEIRAS = {"MASTERCARD": "MASTER", "MASTER": "MASTER", "VISA": "VISA", "ELO": "ELO", "HIPERCARD": "HIPER",
              "HIPER": "HIPER", "AMEX": "AMEX", "AMERICAN EXPRESS": "AMEX", "CABAL": "CABAL", "BACEN": "PIX", "PIX": "PIX"}
_NOMES_BANDEIRA = {"AMEX": ("AMEX", "AMERICAN"), "MASTER": ("MASTER",), "HIPER": ("HIPER",), "PIX": ("PIX",)}
_HORA_MANUAL = timedelta(minutes=30)  # lançamento manual com hora mais longe que isso: hora errada


def _bandeira_confere(t: TransacaoAdquirente, c: CartaoErp) -> bool | None:
    """PagBank: a administradora do webPosto tem a bandeira da maquininha? None = não dá para saber."""
    if t.adquirente != "PAGBANK" or not t.bandeira:
        return None
    chave = _BANDEIRAS.get(t.bandeira.strip().upper())
    if chave is None:
        return None
    adm = (c.administradora or "").upper()
    return any(nome in adm for nome in _NOMES_BANDEIRA.get(chave, (chave,)))


def mudancas(t: TransacaoAdquirente, c: CartaoErp, *, hora_minima: timedelta = timedelta(minutes=2)) -> list[dict]:
    """O que alterar no lançamento do webPosto para ficar igual à maquininha: campo, está, deve ficar."""
    saida = []
    if abs(t.momento - c.momento) > hora_minima:
        saida.append({"lado": "Alterar", "campo": "Hora", "de": formatar_hora(c.momento), "para": formatar_hora(t.momento)})
    if _bandeira_confere(t, c) is False:
        saida.append({"lado": "Alterar", "campo": "Bandeira / administradora", "de": c.administradora or "—",
                      "para": _administradora_t(t)})
    if t.adquirente == "PAGBANK" and t.nsu and t.nsu not in (c.nsu, c.nsu_tef):
        saida.append({"lado": "Alterar", "campo": "NSU", "de": c.nsu or c.nsu_tef or "—", "para": t.nsu})
    if t.adquirente == "PAGBANK" and t.autorizacao and c.autorizacao != t.autorizacao:
        saida.append({"lado": "Alterar", "campo": "Autorização", "de": c.autorizacao or "—", "para": t.autorizacao})
    return saida


def _texto_mudancas(m: list[dict]) -> str:
    return "; ".join(f"{x['campo']}: {x['de']} → {x['para']}" for x in m)


def _vinculo(g: list[Investigacao], c: CartaoErp) -> Ocorrencia:
    oc = _vinculo_base(g, c)
    oc.dados = [_linha_t(i.transacao, _resp(i)) for i in g] + [_linha_c(c)]
    if len(g) == 1:  # uma venda só: dá para dizer exatamente o que alterar
        m = mudancas(g[0].transacao, c)
        if m:
            oc.acao = "alterar"
            oc.correcao = f"Alterar no webPosto o lançamento de {dinheiro(c.valor)}: {_texto_mudancas(m)}."
            oc.criterios.append("lançamento com " + ", ".join(x["campo"].lower() for x in m) + " diferente")
            oc.dados += m
    return oc


def _dividido_com_abastecimento(g, abastecimentos, janela, tolerancia) -> Ocorrencia | None:
    oc = _dividido_com_abastecimento_base(g, abastecimentos, janela, tolerancia)
    if oc is not None:
        oc.dados = [_linha_t(i.transacao, oc.funcionario) for i in g]
    return oc


def _dividido_sem_certeza(g, abastecimentos, janela, tolerancia) -> Ocorrencia:
    oc = _dividido_sem_certeza_base(g, abastecimentos, janela, tolerancia)
    soma = sum((i.transacao.valor for i in g), Decimal(0))
    oc.dados = [_linha_t(i.transacao, _SEM_FRENTISTA) for i in g] + sugeridos(
        g[0].transacao.momento, soma, abastecimentos, janela, tolerancia)
    return oc


def _lote(g: list[Investigacao], c: CartaoErp) -> Ocorrencia:
    oc = _lote_base(g, c)
    oc.dados = [_linha_t(i.transacao, _resp(i)) for i in g] + [_linha_c(c)]
    return oc


def _renomear(o: Ocorrencia, nome: str) -> Ocorrencia:
    """As frases foram escritas para o Premmia; para outra adquirente troca só o nome."""
    def t(x: str) -> str:
        return x.replace("portal Premmia", nome).replace("Premmia", nome)
    o.explicacao, o.correcao, o.referencia = t(o.explicacao), t(o.correcao), t(o.referencia)
    o.criterios = [t(c) for c in o.criterios]
    return o


def ocorrencias(resultado: ResultadoCartoes, abastecimentos: Iterable[Abastecimento] = (), *,
                janela: timedelta = JANELA_ABASTECIMENTO,
                tolerancia: timedelta = TOLERANCIA_RELOGIO) -> list[Ocorrencia]:
    saida = _ocorrencias(resultado, abastecimentos, janela, tolerancia)
    nome = NOME_FONTE.get(resultado.adquirente, resultado.adquirente.title())
    return saida if nome == "Premmia" else [_renomear(o, nome) for o in saida]


def _ocorrencias(resultado: ResultadoCartoes, abastecimentos: Iterable[Abastecimento],
                 janela: timedelta, tolerancia: timedelta) -> list[Ocorrencia]:
    abastecimentos = list(abastecimentos)
    saida: list[Ocorrencia] = []
    invs, cartoes = list(resultado.a_maior), list(resultado.a_menor)
    usados_inv: set[str] = set()
    usados_c: set[int] = set()

    def contrapartida(valor, dia, momento):
        livres = [c for c in cartoes if c.codigo not in usados_c and _livre(c) and c.valor == valor
                  and c.momento.date() == dia]
        return min(livres, key=lambda c: abs(c.momento - momento)) if livres else None

    # 1) pagamento dividido: as partes somam um lançamento do webPosto ou um abastecimento
    for g in _grupos(invs):
        if len(g) < 2:
            continue
        soma = sum((i.transacao.valor for i in g), Decimal(0))
        t0 = g[0].transacao
        c = contrapartida(soma, t0.momento.date(), t0.momento)
        oc = (_vinculo(g, c) if c else _dividido_com_abastecimento(g, abastecimentos, janela, tolerancia)
              or _dividido_sem_certeza(g, abastecimentos, janela, tolerancia))
        if oc:
            saida.append(oc)
            usados_inv.update(i.transacao.identificador for i in g)
            if c:
                usados_c.add(c.codigo)
    # 2) mesma venda dos dois lados com mesmo valor (lançada à mão, em outra hora ou forma)
    for inv in invs:
        if inv.transacao.identificador in usados_inv:
            continue
        c = contrapartida(inv.transacao.valor, inv.transacao.momento.date(), inv.transacao.momento)
        if c:
            saida.append(_vinculo([inv], c))
            usados_inv.add(inv.transacao.identificador)
            usados_c.add(c.codigo)
    soltas = [i for i in invs if i.transacao.identificador not in usados_inv]
    for c in sorted((c for c in cartoes if c.codigo not in usados_c and _livre(c) and _manual(c)),
                    key=lambda c: -c.valor):
        candidatas = [i for i in soltas if i.transacao.momento.date() == c.momento.date()]
        escolhidas = _subconjunto(c.valor, candidatas)
        if escolhidas and len(escolhidas) >= 2:
            saida.append(_lote(escolhidas, c))
            usados_c.add(c.codigo)
            ids = {i.transacao.identificador for i in escolhidas}
            usados_inv.update(ids)
            soltas = [i for i in soltas if i.transacao.identificador not in ids]
    saida += [_a_maior(inv, abastecimentos, janela, tolerancia) for inv in invs
              if inv.transacao.identificador not in usados_inv]
    saida += [_a_menor(c, abastecimentos, janela, tolerancia) for c in cartoes if c.codigo not in usados_c]
    for grupo in resultado.grupos_provaveis:
        saida.append(_vinculo(sorted(grupo.investigacoes, key=lambda i: i.transacao.momento), grupo.cartao))
    for par in resultado.pares_provaveis:
        t, c = par.investigacao.transacao, par.cartao
        hora_redonda = _manual(c) and c.momento.minute == 0 and c.momento.second == 0
        if abs(t.momento - c.momento) <= _MESMO_HORARIO or hora_redonda:
            oc = _vinculo([par.investigacao], c)
            oc.criterios.insert(0, "mesmo valor no mesmo horário" if not hora_redonda
                                else f"lançado à mão com hora redonda ({formatar_hora(c.momento)}), sem a hora real")
            saida.append(oc)
            continue
        saida.append(Ocorrencia(
            acao="analisar", tipo="par_provavel", valor=t.valor, funcionario=_funcionario_cartao(c),
            referencia=f"Premmia NSU {t.nsu or '—'} · {_ref_cartao(c)}", nsu=t.nsu, caixa_codigo=c.caixa_codigo,
            valor_premmia=t.valor, valor_webposto=c.valor, nao_resolvida=True,
            criterios=["mesmo valor e mesmo dia", "NSU e horário não batem"],
            explicacao=f"Premmia de {dinheiro(t.valor)} às {formatar_hora(t.momento)} e lançamento de"
                       f" {dinheiro(c.valor)} às {formatar_hora(c.momento)} no webPosto: provavelmente é a mesma"
                       " venda lançada à mão com outro horário ou NSU.",
            correcao="Confirmar e acertar o NSU/horário do lançamento no webPosto."))
        saida[-1].dados = [_linha_t(t, _SEM_FRENTISTA), _linha_c(c)]
    for cas in resultado.casados:
        t, c = cas.transacao, cas.cartao
        if not cas.valor_divergente:
            m = [x for x in mudancas(t, c, hora_minima=_HORA_MANUAL)
                 if x["campo"] == "Bandeira / administradora" or (x["campo"] == "Hora" and _manual(c))]
            if m:
                saida.append(Ocorrencia(
                    acao="alterar", tipo="dados_diferentes", valor=t.valor, funcionario=_funcionario_cartao(c),
                    referencia=_ref_cartao(c), nsu=c.nsu or t.nsu, caixa_codigo=c.caixa_codigo, valor_premmia=t.valor,
                    valor_webposto=c.valor, criterios=[f"mesmo cartão ({cas.chave}) e mesmo valor"] + [
                        f"{x['campo'].lower()} diferente" for x in m],
                    explicacao=f"A venda de {dinheiro(t.valor)} bate pelo {cas.chave.upper()}, mas foi lançada no webPosto"
                               f" com {_texto_mudancas(m).lower()} ({_funcionario_cartao(c)}).",
                    correcao=f"Alterar no webPosto: {_texto_mudancas(m)}."))
                saida[-1].dados = [_linha_t(t, _funcionario_cartao(c)), _linha_c(c)] + m
            continue
        saida.append(Ocorrencia(
            acao="corrigir_valor", tipo="valor_diferente", valor=abs(t.valor - c.valor),
            funcionario=_funcionario_cartao(c), referencia=_ref_cartao(c), nsu=c.nsu or t.nsu,
            caixa_codigo=c.caixa_codigo, valor_premmia=t.valor, valor_webposto=c.valor,
            criterios=[f"mesmo cartão ({cas.chave})", "valor diferente"],
            explicacao=f"O Premmia registrou {dinheiro(t.valor)} e o webPosto tem {dinheiro(c.valor)}"
                       f" ({_funcionario_cartao(c)}).",
            correcao=f"Corrigir o valor do lançamento para {dinheiro(t.valor)} no webPosto."))
        saida[-1].dados = [_linha_t(t, _funcionario_cartao(c)), _linha_c(c)] + [
            {"lado": "Alterar", "campo": "Valor", "de": dinheiro(c.valor), "para": dinheiro(t.valor)}] + [
            x for x in mudancas(t, c, hora_minima=_HORA_MANUAL) if x["campo"] == "Bandeira / administradora"]
    por_cartao: dict[int, Ocorrencia] = {}
    for o in saida:
        for parte in o.referencia.split(" · "):
            if parte.startswith("cartão ") and parte[7:].isdigit():
                por_cartao[int(parte[7:])] = o
    for a in resultado.alertas:
        if a.codigo in _ALERTAS_DE_VALOR:
            continue
        c = a.cartoes[0] if a.cartoes else None
        alvo = por_cartao.get(c.codigo) if c is not None else None
        if alvo is not None:  # o mesmo cartão já tem ocorrência: o alerta vira critério dela
            texto = "lançamento manual sem venda" if a.codigo == "CARTAO_MANUAL_SEM_VENDA" else a.mensagem
            if texto not in alvo.criterios:
                alvo.criterios.append(texto)
            continue
        saida.append(Ocorrencia(
            acao="analisar", tipo=a.codigo, valor=a.valor, funcionario=_funcionario_cartao(c) if c else _SEM_FRENTISTA,
            referencia=_ref_cartao(c) if c else "—", nsu=c.nsu if c else None,
            caixa_codigo=c.caixa_codigo if c else None, valor_webposto=a.valor, nao_resolvida=True,
            criterios=[a.codigo], explicacao=a.mensagem, correcao="Conferir o lançamento no webPosto."))
    return saida


@dataclass
class PorFuncionario:
    funcionario: str
    a_lancar: Decimal = Decimal(0)
    lancado_a_mais: Decimal = Decimal(0)
    ocorrencias: int = 0


@dataclass
class Consolidado:
    total_premmia: Decimal
    total_webposto: Decimal
    diferenca: Decimal
    pendentes: Decimal        # está no Premmia, falta lançar
    excedentes: Decimal       # lançado no webPosto sem Premmia
    nao_resolvidas: int
    por_funcionario: list[PorFuncionario]
    por_acao: dict[str, int]


def consolidar(oc: list[Ocorrencia], total_premmia: Decimal, total_webposto: Decimal) -> Consolidado:
    por: dict[str, PorFuncionario] = defaultdict(lambda: PorFuncionario(""))
    pendentes = excedentes = Decimal(0)
    for o in oc:
        f = por[o.funcionario]
        f.funcionario = o.funcionario
        f.ocorrencias += 1
        if o.tipo == "falta_no_webposto":
            pendentes += o.valor
            f.a_lancar += o.valor
        elif o.tipo == "sobra_no_webposto":
            excedentes += o.valor
            f.lancado_a_mais += o.valor
    acoes = defaultdict(int)
    for o in oc:
        acoes[o.acao] += 1
    return Consolidado(total_premmia, total_webposto, total_premmia - total_webposto, pendentes, excedentes,
                       sum(1 for o in oc if o.nao_resolvida),
                       sorted(por.values(), key=lambda f: -(f.a_lancar + f.lancado_a_mais)), dict(acoes))
