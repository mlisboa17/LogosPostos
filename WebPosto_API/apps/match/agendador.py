"""Agendador em segundo plano (APScheduler). Cada job usa conexão própria."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from apps.match import rotina
from apps.match.canais import toast
from src.modules.cash_reconciliation.domain.tempo import FUSO, agora, hoje, ontem

logger = logging.getLogger(__name__)

JOB_COLETA, JOB_REPESCAGEM, JOB_RECUPERACAO = "coleta", "repescagem", "recuperacao"
JOB_FISCAL_CAPTURA, JOB_FISCAL_PENDENTES, JOB_FISCAL_MENSAL = "fiscal_captura", "fiscal_pendentes", "fiscal_mensal"
JOB_FISCAL_RECUPERACAO = "fiscal_mensal_recuperacao"
JOB_EXTRATOS, JOB_EXTRATOS_INICIO = "extratos", "extratos_inicio"
JOB_SEMANAL, JOB_MENSAL_CONFERENCIA, JOB_PERIODICOS_INICIO = "resumo_semanal", "conferencia_mensal", "periodicos_inicio"
JOB_BACKUP, JOB_ATUALIZACAO = "backup", "atualizacao"
HORA_ENVIO_FISCAL = 8
_OPCOES = {"coalesce": True, "max_instances": 1, "misfire_grace_time": 3600}


def _rodar(con_factory, *, so_falhas: bool, limpar: bool, origem: str = "agendada") -> None:
    con = con_factory()
    try:
        try:
            asyncio.run(rotina.executar(con, so_falhas=so_falhas, origem=origem))
        except Exception as exc:  # noqa: BLE001 - job nunca derruba o agendador
            logger.warning("Rotina de coleta falhou tipo=%s", type(exc).__name__)  # nunca a mensagem
            try:
                toast.avisar("Logos Match — a rotina falhou",
                             f"A coleta de {ontem():%d/%m/%Y} não terminou. "
                             "Abra o Logos Match e clique em Coletar agora.")
            except Exception as exc:  # noqa: BLE001
                logger.warning("Aviso de falha da rotina não pôde ser exibido tipo=%s",
                               type(exc).__name__)
        if limpar:
            try:
                rotina.limpar_antigos(con, hoje())
            except Exception as exc:  # noqa: BLE001
                logger.warning("Limpeza de dados antigos falhou tipo=%s", type(exc).__name__)
    finally:
        con.close()


def _buracos(con_factory) -> None:
    """Depois da coleta: busca de novo, em silêncio, os dias recentes que ficaram sem coleta e confere de novo
    os dias com ocorrência aberta (o que foi corrigido no webPosto fecha sozinho)."""
    from apps.match import automacao
    con = con_factory()
    try:
        for nome, funcao in (("Recuperação de dias sem coleta", automacao.recuperar_buracos),
                             ("Re-conferência", automacao.reconferir)):
            try:
                asyncio.run(funcao(con, ontem()))
            except Exception as exc:  # noqa: BLE001 - job nunca derruba o agendador
                logger.warning("%s falhou tipo=%s", nome, type(exc).__name__)
    finally:
        con.close()


def _job_coleta(con_factory) -> None:
    _rodar(con_factory, so_falhas=False, limpar=True)
    _buracos(con_factory)


def _job_repescagem(con_factory) -> None:
    _rodar(con_factory, so_falhas=True, limpar=False, origem="repescagem")
    _buracos(con_factory)


def _periodico(nome: str, funcao) -> None:
    from apps.match import automacao  # noqa: F401 - garante o import no exe
    try:
        funcao()
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s falhou tipo=%s", nome, type(exc).__name__)


def _job_backup(con_factory) -> None:
    from apps.match import operacao
    con = con_factory()
    try:
        operacao.fazer_backup(con)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Backup falhou tipo=%s", type(exc).__name__)
    finally:
        con.close()


def _job_atualizacao(con_factory) -> None:
    """De madrugada: instala a versão nova publicada na pasta de atualizações (se ligado e sem coleta rodando)."""
    from apps.match import operacao
    con = con_factory()
    try:
        if not banco_atualizar_sozinho(con) or rotina.em_andamento():
            return
        atu = operacao.procurar_atualizacao(con)
        if atu is not None:
            logger.info("Instalando a atualização %s", atu.versao)
            operacao.instalar_atualizacao(atu)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Atualização automática falhou tipo=%s", type(exc).__name__)
    finally:
        con.close()


def banco_atualizar_sozinho(con) -> bool:
    from apps.match import banco
    return banco.atualizar_sozinho(con)


def _alerta_saude(con, d) -> None:
    from apps.match import automacao, operacao
    from apps.match.canais import envio
    chave = d.isoformat()
    if automacao._ja_enviado(con, "saude", chave):
        return
    texto = operacao.texto_alerta(operacao.montar_saude(con, d))
    if texto:
        for canal in con.execute("SELECT * FROM canal WHERE ativo=1 ORDER BY id").fetchall():
            try:
                envio._despachar(canal, texto.splitlines()[0], texto, None)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Alerta de saúde pelo canal %s falhou (%s)", canal["id"], type(exc).__name__)
    automacao._marcar_enviado(con, "saude", chave)


def _auditoria_semana(con, d) -> None:
    from apps.match import auditoria_semana
    auditoria_semana.enviar_semana(con, d)


def _job_periodicos(con_factory) -> None:
    """Resumo semanal (segunda) e planilha mensal (dia 1). Cada envio acontece uma vez só (envio_periodico)."""
    from apps.match import automacao
    con = con_factory()
    try:
        d = hoje()
        _periodico("Lista de correções", lambda: automacao.enviar_correcoes(con, d))
        _periodico("Alerta de saúde", lambda: _alerta_saude(con, d))
        if d.weekday() == 0:
            _periodico("Resumo semanal", lambda: automacao.enviar_semanal(con, d))
            _periodico("Auditoria da semana", lambda: _auditoria_semana(con, d))
        if d.day <= 3:  # dia 1, ou logo depois se o computador estava desligado
            _periodico("Planilha mensal", lambda: automacao.enviar_mensal(con, d))
    finally:
        con.close()


def _job_recuperacao(con_factory) -> None:
    _rodar(con_factory, so_falhas=False, limpar=True, origem="recuperacao")


def _fiscal(nome: str, funcao) -> None:
    """Job fiscal isolado: erro nunca derruba a coleta nem o agendador."""
    try:
        funcao()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Job fiscal %s falhou tipo=%s", nome, type(exc).__name__)


def _job_fiscal_captura(con_factory) -> None:
    from apps.match.fiscal import captura, captura_nfse
    _fiscal("captura", lambda: captura.capturar_todas(con_factory, hoje()))
    _fiscal("captura-nfse", lambda: captura_nfse.buscar_todas(con_factory))


def _job_fiscal_pendentes(con_factory) -> None:
    from apps.match.fiscal import captura, envio_mensal

    def rodar():
        captura.capturar_todas(con_factory, hoje(), so_pendentes=True)
        con = con_factory()
        try:
            envio_mensal.enviar_complementares(con, agora())
        finally:
            con.close()
    _fiscal("pendentes", rodar)


def _job_fiscal_mensal(con_factory) -> None:
    from apps.match.fiscal import envio_mensal

    def rodar():
        con = con_factory()
        try:
            envio_mensal.rodar(con, hoje())
        finally:
            con.close()
    _fiscal("mensal", rodar)


def _job_extratos(con_factory) -> None:
    from apps.match.extratos import camada1, entrada, repositorio

    def rodar():
        con = con_factory()
        try:
            entrada.processar_pasta(con, agora())
            for conta in repositorio.contas(con):
                try:
                    if repositorio.linhas_pendentes(con, conta["id"]):
                        camada1.montar_previa(con, conta["id"])
                except Exception as exc:  # noqa: BLE001 - uma conta não interrompe as demais
                    logger.warning("Prévia de extrato falhou tipo=%s", type(exc).__name__)
            aprovadas = con.execute(
                """SELECT id FROM aprovacao
                   WHERE tipo='importar_extrato' AND (situacao='aprovada'
                      OR (situacao='automatica' AND decidida_em IS NULL))
                   ORDER BY criada_em, id"""
            ).fetchall()
            for item in aprovadas:
                try:
                    camada1.executar(con, item["id"])
                except Exception as exc:  # noqa: BLE001 - uma aprovação não interrompe as demais
                    logger.warning("Execução de extrato falhou tipo=%s", type(exc).__name__)
        finally:
            con.close()

    _fiscal("extratos", rodar)


def _gatilho(hhmm: str) -> CronTrigger:
    h, m = hhmm.split(":")
    return CronTrigger(hour=int(h), minute=int(m), timezone=FUSO)


def reagendar(sched: BackgroundScheduler, con_factory) -> None:
    """Aplica os horários atuais da tabela `instalacao` aos jobs cron."""
    con = con_factory()
    try:
        hora_coleta, hora_repescagem = rotina.horarios(con)
    finally:
        con.close()
    sched.add_job(_job_coleta, _gatilho(hora_coleta), args=[con_factory], id=JOB_COLETA,
                  replace_existing=True, **_OPCOES)
    sched.add_job(_job_repescagem, _gatilho(hora_repescagem), args=[con_factory],
                  id=JOB_REPESCAGEM, replace_existing=True, **_OPCOES)
    sched.add_job(_job_fiscal_captura, _gatilho("07:00"), args=[con_factory], id=JOB_FISCAL_CAPTURA,
                  replace_existing=True, **_OPCOES)
    sched.add_job(_job_fiscal_pendentes, CronTrigger(hour="8-20", minute=30, timezone=FUSO),
                  args=[con_factory], id=JOB_FISCAL_PENDENTES, replace_existing=True, **_OPCOES)
    sched.add_job(_job_fiscal_mensal, _gatilho(f"{HORA_ENVIO_FISCAL:02d}:00"), args=[con_factory],
                  id=JOB_FISCAL_MENSAL, replace_existing=True, **_OPCOES)
    sched.add_job(_job_extratos, IntervalTrigger(seconds=60, timezone=FUSO), args=[con_factory],
                  id=JOB_EXTRATOS, replace_existing=True, **_OPCOES)
    sched.add_job(_job_periodicos, _gatilho("08:15"), args=[con_factory], id=JOB_SEMANAL,
                  replace_existing=True, **_OPCOES)
    sched.add_job(_job_backup, _gatilho("01:30"), args=[con_factory], id=JOB_BACKUP, replace_existing=True, **_OPCOES)
    sched.add_job(_job_atualizacao, _gatilho("03:30"), args=[con_factory], id=JOB_ATUALIZACAO,
                  replace_existing=True, **_OPCOES)


def iniciar(con_factory, *, pausado: bool = False) -> BackgroundScheduler:
    sched = BackgroundScheduler(timezone=FUSO)
    reagendar(sched, con_factory)
    con = con_factory()
    try:
        rotina.fechar_orfas(con)
        recuperar = rotina.precisa_recuperar(con, agora())
    finally:
        con.close()
    if recuperar:
        sched.add_job(_job_recuperacao, "date", run_date=datetime.now(FUSO), args=[con_factory],
                      id=JOB_RECUPERACAO, replace_existing=True, **_OPCOES)
    if agora().hour >= HORA_ENVIO_FISCAL:  # subiu depois do horário: confere o envio do mês uma vez
        sched.add_job(_job_fiscal_mensal, "date", run_date=datetime.now(FUSO), args=[con_factory],
                      id=JOB_FISCAL_RECUPERACAO, replace_existing=True, **_OPCOES)
    sched.add_job(_job_extratos, "date", run_date=datetime.now(FUSO), args=[con_factory],
                  id=JOB_EXTRATOS_INICIO, replace_existing=True, **_OPCOES)
    if agora().hour >= 8:  # subiu depois das 08:15: confere resumo semanal e planilha mensal uma vez
        sched.add_job(_job_periodicos, "date", run_date=datetime.now(FUSO), args=[con_factory],
                      id=JOB_PERIODICOS_INICIO, replace_existing=True, **_OPCOES)
    sched.start(paused=pausado)
    return sched
