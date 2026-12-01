"""Monta o resumo do dia e envia por todos os canais ativos."""
from __future__ import annotations


import json
import logging
from collections import defaultdict
from datetime import date

from apps.match import banco, relatorio_xlsx
from apps.match.explicar import dinheiro
from apps.match.canais import CanalErro, email_smtp, erro_envio_pt, telegram, toast
from src.modules.cash_reconciliation.domain.tempo import ler_data_hora

logger = logging.getLogger(__name__)

_ICONE = {"ok": "✅", "sem_movimento": "⚠️", "sem_comparacao": "⚠️",
          "erro": "❌", "verificacao_humana": "❌"}
_NOME_FONTE = {"premmia": "Premmia", "pagbank_edi": "PagBank"}
_MAX_DIVERGENCIAS = 10


def _conferencia(con, posto, dia: date):
    """Conferência do dia (mesmo quadro da tela), ou None se o posto não tem Premmia/PagBank ligado."""
    if con is None:
        return None
    from apps.match import conferencia_dia
    conf = conferencia_dia.montar(con, posto["id"], dia)
    return conf if conf is not None and conf.blocos else None


def _linhas_conferencia(conf) -> list[str]:
    icone = {"CONCILIADO": "✅", "DIVERGENTE": "❌", "SEM DADOS": "⚠️"}
    linhas = []
    for b in conf.blocos:
        if b.diferenca is None:
            linhas.append(f"{icone[b.status]} {b.sistema}: SEM DADOS — {b.motivo_sem_dados}")
        else:
            linhas.append(f"{icone[b.status]} {b.sistema}: {b.status} · webPosto {dinheiro(b.webposto)} · site "
                          f"{dinheiro(b.site)} · diferença {dinheiro(b.diferenca)}")
    if conf.comparados:
        linhas.append(f"Total webPosto {dinheiro(conf.total_webposto)} · sites {dinheiro(conf.total_sites)} · "
                      f"divergência {dinheiro(conf.divergencia)}")
    abertas = [l for l in conf.linhas if l.situacao == "aberta"]
    if abertas:
        linhas.append(f"Divergências a tratar: {len(abertas)}")
        for l in abertas[:_MAX_DIVERGENCIAS]:
            linhas.append(f"• {l.sistema} {l.identificador}: {l.resultado}, diferença {dinheiro(l.diferenca)}. {l.acao}")
        if len(abertas) > _MAX_DIVERGENCIAS:
            linhas.append(f"e mais {len(abertas) - _MAX_DIVERGENCIAS}: abra o Logos Match › Conferência")
    return linhas


def texto_resumo(resultados, posto, dia: date, *, con=None) -> str:
    nome = posto["apelido"] or posto["nome"]
    conf = _conferencia(con, posto, dia)
    if conf is not None:
        linhas = [f"Logos Match — {nome} — {dia:%d/%m/%Y} — {conf.status}"]
        linhas += _linhas_conferencia(conf)
    else:
        linhas = [f"Logos Match — {nome} — {dia:%d/%m/%Y}"]
    divergencias = []
    for r in ([] if conf is not None else resultados):
        fonte = _NOME_FONTE.get(r.fonte, r.fonte)
        linhas.append(f"{_ICONE.get(r.situacao, '⚠️')} {fonte}: {r.mensagem}")
        divergencias.extend(r.divergencias)
    for d in divergencias[:_MAX_DIVERGENCIAS]:
        linhas.append(f"• {d.get('explicacao_pt', '')}")
    resto = len(divergencias) - _MAX_DIVERGENCIAS
    if resto > 0:
        linhas.append(f"e mais {resto} na planilha")
    if con is not None:
        extratos_importados = extratos_pendentes = faltando = 0
        for aprovacao in con.execute(
            "SELECT tipo, situacao, criada_em, decidida_em FROM aprovacao WHERE posto_id=?",
            (posto["id"],),
        ):
            situacao = aprovacao["situacao"]
            criada_hoje = ler_data_hora(aprovacao["criada_em"]).date() == dia
            if aprovacao["tipo"] == "importar_extrato":
                if situacao in ("executada", "automatica") and aprovacao["decidida_em"]:
                    if ler_data_hora(aprovacao["decidida_em"]).date() == dia:
                        extratos_importados += 1
                elif situacao == "pendente" and criada_hoje:
                    extratos_pendentes += 1
            elif situacao in ("pendente", "automatica", "aprovada") and criada_hoje:
                faltando += 1
        linhas.append(
            f"Extratos: {extratos_importados} importados, {extratos_pendentes} aguardando "
            f"aprovação, {faltando} faltando no financeiro."
        )
    return "\n".join(linhas)


def _atende(canal, posto_id: int) -> bool:
    postos = json.loads(canal["config_json"]).get("postos") or []
    return not postos or posto_id in postos


def _despachar(canal, assunto: str, texto: str, anexo) -> None:
    if canal["tipo"] == "telegram":
        telegram.enviar(canal, texto, anexo)
    elif canal["tipo"] == "email":
        email_smtp.enviar(canal, assunto, texto, anexo)
    elif canal["tipo"] == "toast":
        toast.avisar(assunto, texto)
    else:
        raise CanalErro("Tipo de canal desconhecido.")


def precisa_avisar(con, posto, dia: date) -> bool:
    """Avisa se o dia diverge, ficou sem dados ou tem algo a tratar (ou se pediram aviso todo dia)."""
    if banco.avisar_todo_dia(con):
        return True
    conf = _conferencia(con, posto, dia)
    if conf is None:
        return True  # posto sem Premmia/PagBank: mantém o aviso de sempre
    return conf.status != "CONCILIADO" or any(l.situacao == "aberta" for l in conf.linhas)


def enviar_dia(con, resultados, dia: date, execucao_id: int | None = None) -> None:
    por_posto = defaultdict(list)
    for r in resultados:
        por_posto[r.posto_id].append(r)
    canais = con.execute("SELECT * FROM canal WHERE ativo=1 ORDER BY id").fetchall()
    if not canais:
        return
    for posto_id, itens in por_posto.items():
        posto = con.execute("SELECT * FROM posto WHERE id=?", (posto_id,)).fetchone()
        if posto is None:
            continue
        if not precisa_avisar(con, posto, dia):
            continue  # dia conciliado e nada a tratar: sem mensagem (o resumo semanal mostra)
        texto = texto_resumo(itens, posto, dia, con=con)
        assunto = texto.splitlines()[0]
        try:
            anexo = relatorio_xlsx.gerar(con, posto_id, dia)
        except Exception as exc:  # noqa: BLE001 - segue só com o texto
            logger.warning("Planilha do posto %s falhou (%s)", posto_id, type(exc).__name__)
            anexo = None
        for canal in canais:
            try:
                if not _atende(canal, posto_id):
                    continue
                _despachar(canal, assunto, texto, anexo)
                banco.registrar_envio(con, canal["id"], dia, "ok", None, execucao_id)
            except Exception as exc:  # noqa: BLE001 - um canal não derruba os outros
                logger.warning("Envio pelo canal %s falhou (%s)", canal["id"], type(exc).__name__)
                banco.registrar_envio(con, canal["id"], dia, "erro", erro_envio_pt(exc),
                                      execucao_id)


def testar_canal(con, canal_id: int) -> str:
    canal = con.execute("SELECT * FROM canal WHERE id=?", (canal_id,)).fetchone()
    if canal is None:
        return "Canal não encontrado."
    try:
        _despachar(canal, "Teste do Logos Match", "Teste do Logos Match", None)
        return "ok"
    except Exception as exc:  # noqa: BLE001
        return erro_envio_pt(exc)
