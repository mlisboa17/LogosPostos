"""Coleta Premmia/PagBank por posto e comparação com o webPosto.

Quem chama deve ter rodado `unidades.ativar(con)` (resolvedor de segredos e provedor de unidades).
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from apps.match import banco, caminhos, credenciais, explicar, registro_rede, sugestoes, unidades
from src.modules.cash_reconciliation.adapters import pagbank_edi, premmia_portal
from src.modules.cash_reconciliation.application import conciliar_cartoes

logger = logging.getLogger(__name__)

_FONTES = ("premmia", "pagbank_edi")
_NOME = {"premmia": "Premmia", "pagbank_edi": "PagBank"}
_JA_COLETADO = ("ok", "sem_movimento")
Progresso = Callable[[int, str, str, str | None], None]
CODIGO_REPETIDO = "Outro posto usa o mesmo código do webPosto. Corrija em Postos."
AVISO_PASTA = "\nNão foi possível conferir a pasta da rede."


@dataclass
class ResultadoFonte:
    posto_id: int
    fonte: str
    dia: date
    situacao: str  # ok | sem_movimento | erro | verificacao_humana | sem_comparacao
    qtd: int
    total: Decimal
    mensagem: str
    divergencias: list[dict] = field(default_factory=list)


def _progresso(ao_progresso: Progresso | None, posto_id: int, fonte: str, situacao: str,
               mensagem: str | None) -> None:
    if ao_progresso is None:
        return
    try:
        ao_progresso(posto_id, fonte, situacao, mensagem)
    except Exception as exc:  # noqa: BLE001 - progresso nunca derruba a coleta
        logger.warning("Progresso da coleta falhou tipo=%s", type(exc).__name__)


def tem_chave_webposto(con, posto) -> bool:
    """Regra única: só compara com o webPosto se a fonte estiver ativa, com código e chave."""
    wp = _fontes_ativas(con, posto["id"]).get("webposto")
    return bool(wp and wp["ativo"] and posto["empresa_codigo_webposto"] is not None
                and credenciais.tem(f"{posto['id']}/webposto/chave"))


def _ja_coletado(con, fonte_id: int, dia: date) -> bool:
    row = con.execute("SELECT situacao FROM coleta WHERE fonte_id=? AND dia=?",
                      (fonte_id, str(dia))).fetchone()
    return bool(row and row["situacao"] in _JA_COLETADO)


class _AdquirenteSemVendasAinda(Exception):
    """Adquirente vazia no dia mas webPosto com cartões dela: arquivo provavelmente não publicado."""

    def __init__(self, nome: str, dia: date):
        super().__init__(
            f"O {nome} ainda não mostra vendas de {dia:%d/%m/%Y}, mas o webPosto tem cartões"
            " lançados. Nova tentativa na repescagem.")


def _exigir_vendas(transacoes_do_dia, cartoes, dia: date, nome: str) -> None:
    if not transacoes_do_dia and any(c.momento.date() == dia for c in cartoes):
        raise _AdquirenteSemVendasAinda(nome, dia)


async def _premmia(unidade, posto_id: int, dia: date, visivel: bool, comparar: bool):
    diretorio = caminhos.premmia(posto_id)
    if visivel:
        premmia_portal.liberar_nova_tentativa(unidade, diretorio)
    await premmia_portal.coletar(unidade, ate=dia, visivel=visivel, diretorio=diretorio)
    transacoes = premmia_portal.buscar_transacoes(unidade, dia, diretorio)
    if not comparar:
        return transacoes, None, [], None
    emp = unidade.empresa_codigo
    cartoes, abastecimentos, itens = await conciliar_cartoes.coletar_contexto_cartoes(emp, dia)
    cartoes = [c for c in cartoes
               if conciliar_cartoes.da_adquirente(c, "PREMMIA", unidade.administradoras)]
    _exigir_vendas([t for t in transacoes if t.momento.date() == dia], cartoes, dia, "Premmia")
    return transacoes, conciliar_cartoes.conciliar(
        emp, "PREMMIA", dia, transacoes, cartoes, abastecimentos, itens), abastecimentos,         sum((c.valor for c in cartoes if c.momento.date() == dia), Decimal(0))


async def _pagbank(unidade, dia: date, comparar: bool):
    emp = unidade.empresa_codigo
    do_dia = await pagbank_edi.buscar_transacoes(emp, dia)
    if not comparar:
        return do_dia, None, [], None
    cartoes, abastecimentos, itens = await conciliar_cartoes.coletar_contexto_cartoes(emp, dia)
    if unidade.premmia_ativo:
        cartoes = [c for c in cartoes if "PREMMIA" not in c.administradora.upper()]
    _exigir_vendas(
        [t for t in do_dia if t.momento.date() == dia],
        [c for c in cartoes if conciliar_cartoes.da_adquirente(c, "PAGBANK", unidade.administradoras)],
        dia, "PagBank")
    vizinhos = [t for d in (dia - timedelta(days=1), dia + timedelta(days=1))
                for t in await pagbank_edi.buscar_transacoes(emp, d)]
    do_pagbank = [c for c in cartoes if conciliar_cartoes.da_adquirente(c, "PAGBANK", unidade.administradoras)]
    return do_dia, conciliar_cartoes.conciliar(
        emp, "PAGBANK", dia, do_dia + vizinhos, cartoes, abastecimentos, itens), abastecimentos, \
        sum((c.valor for c in do_pagbank if c.momento.date() == dia), Decimal(0))


def _mensagem(nome: str, qtd: int, total: Decimal, comparou: bool, n_div: int) -> str:
    if qtd == 0:
        base = f"{nome}: dia sem vendas registradas."
    else:
        base = f"{nome}: {qtd} venda(s), {explicar.dinheiro(total)}."
    if not comparou:
        return base + " Sem comparação com o webPosto (cadastre a chave do webPosto em Fontes do posto)."
    if n_div == 0:
        return base + " Tudo confere com o webPosto."
    return base + f" {n_div} divergência(s) com o webPosto."


class _LoginDeOutroPosto(Exception):
    def __init__(self, outro: str):
        super().__init__(
            f"O usuário do Premmia deste posto é o mesmo do posto {outro}: as vendas viriam do {outro}."
            " Cada posto tem o seu usuário. Corrija em Premmia › Ligar o Premmia neste posto.")


def posto_com_mesmo_login(con, posto_id: int) -> str | None:
    """Nome do outro posto ativo com o Premmia ligado e o MESMO usuário do Premmia (nunca mostra o usuário)."""
    meu = credenciais.ler(f"{posto_id}/premmia/usuario")
    if not meu:
        return None
    for p in banco.listar_postos(con):
        if p["id"] == posto_id:
            continue
        ligado = any(f["tipo"] == "premmia" and f["ativo"] for f in banco.fontes_do_posto(con, p["id"]))
        if ligado and (credenciais.ler(f"{p['id']}/premmia/usuario") or "").strip() == meu.strip():
            return p["apelido"] or p["nome"]
    return None


async def _coletar_fonte(con, posto, fonte, unidade, dia, visivel, comparar) -> ResultadoFonte:
    tipo, posto_id = fonte["tipo"], posto["id"]
    try:
        if tipo == "premmia" and (outro := posto_com_mesmo_login(con, posto_id)):
            raise _LoginDeOutroPosto(outro)
        if tipo == "premmia":
            transacoes, resultado, abastecimentos, total_webposto = await _premmia(
                unidade, posto_id, dia, visivel, comparar)
        else:
            transacoes, resultado, abastecimentos, total_webposto = await _pagbank(unidade, dia, comparar)
        do_dia = [t for t in transacoes if t.momento.date() == dia]
        total = sum((t.valor for t in do_dia if t.situacao is None), Decimal(0))
        if resultado is None:
            itens = []
        else:  # ação sugerida (incluir/excluir/corrigir/vincular/analisar) com os critérios
            janela, relogio = banco.tolerancias(con)
            itens = [o.para_banco() for o in sugestoes.ocorrencias(
                resultado, abastecimentos, janela=timedelta(minutes=janela), tolerancia=timedelta(minutes=relogio))]
        situacao_coleta = "ok" if do_dia else "sem_movimento"
        coleta_id = banco.registrar_coleta(con, fonte["id"], dia, situacao_coleta, len(do_dia), total, None)
        if total_webposto is not None:
            banco.salvar_total_webposto(con, coleta_id, total_webposto)
        banco.gravar_transacoes(con, coleta_id, posto_id, tipo, do_dia)
        if resultado is not None:
            banco.gravar_divergencias(con, posto_id, dia, tipo, itens)
        # coleta.situacao não aceita 'sem_comparacao': fica 'ok' no banco, só o resultado informa
        situacao = situacao_coleta if (resultado is not None or not do_dia) else "sem_comparacao"
        return ResultadoFonte(posto_id, tipo, dia, situacao, len(do_dia), total,
                              _mensagem(_NOME[tipo], len(do_dia), total, resultado is not None,
                                        len(itens)), itens)
    except premmia_portal.PremmiaVerificacaoHumana as exc:
        sem_credenciais = exc.etapa == explicar.ETAPA_SEM_CREDENCIAIS
        situacao = "erro" if sem_credenciais else "verificacao_humana"
        mensagem = explicar.erro_pt(exc)
    except (_AdquirenteSemVendasAinda, _LoginDeOutroPosto) as exc:
        situacao, mensagem = "erro", str(exc)
    except Exception as exc:  # cada fonte isolada: falha numa não para as outras
        logger.warning("Coleta falhou posto=%s fonte=%s tipo=%s", posto_id, tipo, type(exc).__name__)
        situacao, mensagem = "erro", explicar.erro_pt(exc)
    con.rollback()
    banco.registrar_coleta(con, fonte["id"], dia, situacao, 0, Decimal(0), mensagem)
    banco.gravar_divergencias(con, posto_id, dia, tipo, [], conferido=False)  # sem divergência antiga ao lado do erro
    return ResultadoFonte(posto_id, tipo, dia, situacao, 0, Decimal(0), mensagem, [])


def _dono_na_rede(con, posto) -> tuple[str | None, str]:
    """(máquina dona, aviso) conferidos na pasta da rede antes de coletar.

    Máquina só vem preenchida quando o posto é de outra instalação. Pasta inacessível nunca
    bloqueia a coleta: volta o aviso para acrescentar à mensagem de cada fonte.
    """
    pasta, chave = banco.pasta_rede(con), registro_rede.chave_posto(posto)
    if pasta is None or chave is None:
        return None, ""
    try:
        d = registro_rede.dono(pasta, chave)
    except registro_rede.PastaIndisponivel:
        return None, AVISO_PASTA
    if d and d.id_instalacao != banco.id_instalacao(con):
        return d.maquina, ""
    return None, ""


def _recusar(posto_id: int, dia: date, fontes: dict, mensagem: str,
             ao_progresso: Progresso | None) -> list[ResultadoFonte]:
    for t in _FONTES:
        if t in fontes:
            _progresso(ao_progresso, posto_id, t, "erro", mensagem)
    return [ResultadoFonte(posto_id, t, dia, "erro", 0, Decimal(0), mensagem, [])
            for t in _FONTES if t in fontes]


def _fontes_ativas(con, posto_id: int) -> dict:
    return {f["tipo"]: f for f in banco.fontes_do_posto(con, posto_id) if f["ativo"]}


async def coletar_posto(con, posto_id: int, dia: date, *, visivel: bool = False,
                        so_falhas: bool = False,
                        ao_progresso: Progresso | None = None) -> list[ResultadoFonte]:
    posto = con.execute("SELECT * FROM posto WHERE id=?", (posto_id,)).fetchone()
    if posto is None or not posto["ativo"]:
        return []
    fontes = _fontes_ativas(con, posto_id)
    if unidades.codigo_em_conflito(con, posto):  # nunca usar credenciais/dados de outro posto
        logger.warning("Coleta recusada posto=%s: código do webPosto repetido", posto_id)
        return _recusar(posto_id, dia, fontes, CODIGO_REPETIDO, ao_progresso)
    maquina, aviso = _dono_na_rede(con, posto)
    if maquina is not None:
        logger.warning("Coleta recusada posto=%s: posto de outra máquina", posto_id)
        mensagem = f"O posto {posto['nome']} agora é coletado pela máquina {maquina}."
        return _recusar(posto_id, dia, fontes, mensagem, ao_progresso)
    comparar = tem_chave_webposto(con, posto)
    unidade = unidades.do_posto(con, posto)
    resultados = []
    for tipo in _FONTES:
        fonte = fontes.get(tipo)
        if not fonte:
            continue
        if so_falhas and _ja_coletado(con, fonte["id"], dia):
            anterior = con.execute("SELECT situacao FROM coleta WHERE fonte_id=? AND dia=?",
                                   (fonte["id"], str(dia))).fetchone()
            _progresso(ao_progresso, posto_id, tipo, anterior["situacao"], "Já coletado")
            continue
        _progresso(ao_progresso, posto_id, tipo, "coletando", None)
        resultado = await _coletar_fonte(con, posto, fonte, unidade, dia, visivel, comparar)
        resultado.mensagem += aviso
        _progresso(ao_progresso, posto_id, tipo, resultado.situacao, resultado.mensagem)
        resultados.append(resultado)
    return resultados


async def coletar_todos(con, dia: date, *, so_falhas: bool = False, visivel: bool = False,
                        ao_progresso: Progresso | None = None) -> list[ResultadoFonte]:
    resultados = []
    for posto in banco.listar_postos(con):
        try:
            resultados.extend(await coletar_posto(con, posto["id"], dia, visivel=visivel,
                                                  so_falhas=so_falhas, ao_progresso=ao_progresso))
        except Exception as exc:  # um posto ruim não impede os outros
            logger.warning("Coleta do posto falhou posto=%s tipo=%s", posto["id"], type(exc).__name__)
            mensagem = explicar.erro_pt(exc)
            for t in _FONTES:
                if t in _fontes_ativas(con, posto["id"]):
                    _progresso(ao_progresso, posto["id"], t, "erro", mensagem)
                    resultados.append(
                        ResultadoFonte(posto["id"], t, dia, "erro", 0, Decimal(0), mensagem, []))
    return resultados


def resultados_salvos(con, posto_id: int, dia: date) -> list[ResultadoFonte]:
    """Remonta o resultado do dia a partir do banco (para "Reenviar", sem coletar de novo)."""
    posto = con.execute("SELECT * FROM posto WHERE id=?", (posto_id,)).fetchone()
    if posto is None:
        return []
    fontes = _fontes_ativas(con, posto_id)
    comparar = tem_chave_webposto(con, posto)
    resultados = []
    for tipo in _FONTES:
        fonte = fontes.get(tipo)
        coleta = fonte and con.execute("SELECT * FROM coleta WHERE fonte_id=? AND dia=?",
                                       (fonte["id"], str(dia))).fetchone()
        if not coleta:
            continue
        itens = [dict(r) for r in con.execute(
            "SELECT * FROM divergencia WHERE posto_id=? AND dia=? AND fonte=? ORDER BY id",
            (posto_id, str(dia), tipo))]
        total = Decimal(coleta["total"])
        if coleta["situacao"] in ("erro", "verificacao_humana"):
            situacao, mensagem = coleta["situacao"], coleta["erro_texto"] or ""
        else:
            situacao = coleta["situacao"] if (comparar or not coleta["qtd"]) else "sem_comparacao"
            mensagem = _mensagem(_NOME[tipo], coleta["qtd"], total, comparar, len(itens))
        resultados.append(ResultadoFonte(posto_id, tipo, dia, situacao, coleta["qtd"], total,
                                         mensagem, itens))
    return resultados
