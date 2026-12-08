"""Automações da conferência: aprovar o que confere, fechar buracos de coleta, resumo semanal e planilha mensal.

Nada aqui altera o webPosto: só lê, compara, aprova no Logos Match e envia avisos/planilhas pelos canais.
"""
from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from io import BytesIO
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Font

from apps.match import banco, caminhos, conferencia_dia
from apps.match.explicar import dinheiro

logger = logging.getLogger(__name__)
DIAS_BURACO = 7  # quantos dias para trás a coleta procura dias que ficaram sem coleta
MOTIVO_AUTO = "Aprovado automaticamente: total do dia confere ({total})."


# ---------------------------------------------------------------- 1. aprovação automática

def aprovar_automatico(con, posto_id: int, dia: date) -> int:
    """Aprova sozinho os sistemas do dia cujo total confere até o centavo (se o posto estiver configurado)."""
    posto = banco.obter_posto(con, posto_id)
    if posto is None or not posto["aprovar_auto"]:
        return 0
    return sum(conferencia_dia.aprovar(con, posto_id, tipo, [dia], None, motivo=MOTIVO_AUTO)
               for tipo, _ in conferencia_dia.SISTEMAS)


# ---------------------------------------------------------------- 2. dias que ficaram sem coleta

def dias_sem_coleta(con, posto_id: int, ate: date, dias: int = DIAS_BURACO) -> list[date]:
    """Dias recentes (antes de `ate`) em que alguma fonte ligada do posto não tem coleta boa."""
    fontes = [f for f in banco.fontes_do_posto(con, posto_id)
              if f["ativo"] and f["tipo"] in dict(conferencia_dia.SISTEMAS)]
    if not fontes:
        return []
    faltam = []
    for n in range(dias, 0, -1):
        d = ate - timedelta(days=n)
        for f in fontes:
            c = con.execute("SELECT situacao FROM coleta WHERE fonte_id=? AND dia=?", (f["id"], str(d))).fetchone()
            if c is None or c["situacao"] not in ("ok", "sem_movimento"):
                faltam.append(d)
                break
    return faltam


async def recuperar_buracos(con, ate: date) -> dict[int, list[date]]:
    """Coleta de novo, em silêncio, os dias que ficaram sem coleta. Devolve posto -> dias tentados."""
    from apps.match import rotina
    tentados = {}
    for p in banco.listar_postos(con):
        faltam = dias_sem_coleta(con, p["id"], ate)
        if faltam:
            await rotina.executar_dias(con, p["id"], faltam)
            tentados[p["id"]] = faltam
    return tentados


# ---------------------------------------------------------------- re-conferência (fecha o que foi corrigido)

DIAS_RECONFERIR = 15


def dias_para_reconferir(con, posto_id: int, ate: date, dias: int = DIAS_RECONFERIR) -> list[date]:
    """Dias recentes (antes de `ate`) com ocorrência ainda a tratar."""
    return [date.fromisoformat(r[0]) for r in con.execute(
        "SELECT DISTINCT dia FROM divergencia WHERE posto_id=? AND situacao='aberta' AND dia >= ? AND dia < ?"
        " ORDER BY dia", (posto_id, str(ate - timedelta(days=dias)), str(ate)))]


async def reconferir(con, ate: date) -> dict[int, list[date]]:
    """Coleta e compara de novo os dias com ocorrência aberta: o que foi corrigido no webPosto fecha sozinho."""
    from apps.match import rotina
    feitos = {}
    for p in banco.listar_postos(con):
        dias = dias_para_reconferir(con, p["id"], ate)
        if dias:
            await rotina.executar_dias(con, p["id"], dias)
            feitos[p["id"]] = dias
    return feitos


# ---------------------------------------------------------------- lista de correções para o gerente

MAX_CORRECOES = 15


def texto_correcoes(con, posto, hoje: date) -> str | None:
    """Correções pendentes do posto (últimos 15 dias) para quem vai mexer no webPosto, ou None se não há."""
    from apps.match import sugestoes
    rows = con.execute("SELECT * FROM divergencia WHERE posto_id=? AND situacao='aberta' AND dia >= ? AND dia < ?"
                       " ORDER BY dia, fonte, id",
                       (posto["id"], str(hoje - timedelta(days=DIAS_RECONFERIR)), str(hoje))).fetchall()
    if not rows:
        return None
    nome = posto["apelido"] or posto["nome"]
    sistemas = dict(conferencia_dia.SISTEMAS)
    contagem: dict[str, int] = {}
    for r in rows:
        acao = sugestoes.ACOES.get(r["acao"] or "analisar", r["acao"])
        contagem[acao] = contagem.get(acao, 0) + 1
    linhas = [f"Logos Match — correções pendentes — {nome}",
              " · ".join(f"{n} {a.lower()}" for a, n in sorted(contagem.items(), key=lambda x: -x[1]))]
    for r in rows[:MAX_CORRECOES]:
        dados = json.loads(r["dados_json"]) if r["dados_json"] else []
        ident = conferencia_dia._identificador(r, dados)
        linhas.append(f"• {date.fromisoformat(r['dia']):%d/%m} {sistemas.get(r['fonte'], r['fonte'])} {ident}: "
                      f"{r['correcao_pt'] or r['explicacao_pt'] or ''}")
    if len(rows) > MAX_CORRECOES:
        linhas.append(f"e mais {len(rows) - MAX_CORRECOES}: abra o Logos Match › Conferência")
    linhas.append("Depois de corrigir no webPosto, o Logos Match confere de novo e fecha sozinho.")
    return "\n".join(linhas)


def enviar_correcoes(con, hoje: date) -> int:
    """Todo dia de manhã: a lista de correções de cada posto pelos canais que atendem o posto."""
    from apps.match.canais import envio
    canais = [c for c in con.execute("SELECT * FROM canal WHERE ativo=1 ORDER BY id").fetchall() if c["tipo"] != "toast"]
    enviados = 0
    for p in banco.listar_postos(con):
        chave = f"{hoje.isoformat()}:{p['id']}"
        if _ja_enviado(con, "correcoes", chave):
            continue
        texto = texto_correcoes(con, p, hoje)
        if texto:
            for canal in canais:
                if not envio._atende(canal, p["id"]):
                    continue
                try:
                    envio._despachar(canal, texto.splitlines()[0], texto, None)
                    enviados += 1
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Lista de correções pelo canal %s falhou (%s)", canal["id"], type(exc).__name__)
        _marcar_enviado(con, "correcoes", chave)
    return enviados


# ---------------------------------------------------------------- 3. resumo semanal

def _ja_enviado(con, tipo: str, chave: str) -> bool:
    return con.execute("SELECT 1 FROM envio_periodico WHERE tipo=? AND chave=?", (tipo, chave)).fetchone() is not None


def _marcar_enviado(con, tipo: str, chave: str) -> None:
    con.execute("INSERT OR IGNORE INTO envio_periodico(tipo, chave, enviado_em) VALUES (?,?,?)",
                (tipo, chave, banco._agora()))
    con.commit()


def texto_semanal(con, posto, inicio: date, fim: date) -> str:
    conf = conferencia_dia.montar_periodo(con, posto["id"], inicio, fim)
    nome = posto["apelido"] or posto["nome"]
    if conf is None or not conf.blocos:
        return f"{nome}: sem Premmia/PagBank ligados."
    partes = []
    for b in conf.blocos:
        conciliados = sum(1 for d in b.dias if d.status == conferencia_dia.CONCILIADO)
        txt = f"{b.sistema} {conciliados}/{len(b.dias)} dias ok"
        if b.divergentes:
            txt += f", {b.divergentes} divergente(s) ({dinheiro(b.diferenca)})"
        if b.sem_dados:
            txt += f", {b.sem_dados} sem dados"
        partes.append(txt)
    abertas = sum(1 for l in conf.linhas if l.situacao == "aberta")
    icone = {"CONCILIADO": "✅", "DIVERGENTE": "❌", "SEM DADOS": "⚠️"}[conf.status]
    return f"{icone} {nome}: " + " · ".join(partes) + (f" · {abertas} a tratar" if abertas else "")


def enviar_semanal(con, hoje: date) -> bool:
    """Toda segunda: a semana anterior (segunda a domingo) de cada posto, numa mensagem só."""
    inicio = hoje - timedelta(days=hoje.weekday() + 7)
    fim = inicio + timedelta(days=6)
    chave = inicio.isoformat()
    if _ja_enviado(con, "semanal", chave):
        return False
    from apps.match.canais import envio
    canais = con.execute("SELECT * FROM canal WHERE ativo=1 ORDER BY id").fetchall()
    postos = banco.listar_postos(con)
    if not canais or not postos:
        return False
    titulo = f"Logos Match — semana de {inicio:%d/%m} a {fim:%d/%m/%Y}"
    linhas = {p["id"]: texto_semanal(con, p, inicio, fim) for p in postos}
    from apps.match import frentistas
    padroes = frentistas.montar(con, [p["id"] for p in postos], inicio, fim).padroes
    extra = ([f"Padrões a conferir ({len(padroes)}):"] + [f"• {pd.frentista}: {pd.titulo}" for pd in padroes[:8]]
             if padroes else [])
    for canal in canais:
        texto = "\n".join([titulo] + [l for pid, l in linhas.items() if envio._atende(canal, pid)] + extra)
        try:
            envio._despachar(canal, titulo, texto, None)
            banco.registrar_envio(con, canal["id"], fim, "ok", None)
        except Exception as exc:  # noqa: BLE001 - um canal não derruba os outros
            logger.warning("Resumo semanal pelo canal %s falhou (%s)", canal["id"], type(exc).__name__)
            banco.registrar_envio(con, canal["id"], fim, "erro", envio.erro_envio_pt(exc))
    _marcar_enviado(con, "semanal", chave)
    return True


# ---------------------------------------------------------------- 6. planilha da conferência (período / mês)

def planilha_conferencia(con, posto_id: int, inicio: date, fim: date) -> bytes:
    """Resumo por sistema, dia a dia, divergências (com quem tratou) e reincidência por funcionário."""
    from apps.match import relatorio_premmia
    conf = conferencia_dia.montar_periodo(con, posto_id, inicio, fim)
    nome = conf.posto["apelido"] or conf.posto["nome"]
    wb = Workbook()
    negrito = Font(bold=True)
    ws = wb.active
    ws.title = "Resumo"
    ws.append(("Posto", nome))
    ws.append(("Período", f"{inicio:%d/%m/%Y} a {fim:%d/%m/%Y}"))
    ws.append(("Status geral", conf.status))
    ws.append(())
    ws.append(("Sistema", "Total webPosto", "Total site", "Diferença", "Status", "Dias", "Dias divergentes",
               "Dias sem dados", "Dias aprovados"))
    for b in conf.blocos:
        ws.append((b.sistema, float(b.webposto or 0), float(b.site or 0), float(b.diferenca or 0), b.status,
                   len(b.dias), b.divergentes, b.sem_dados, b.aprovados))
    ws.append(("TOTAL", float(conf.total_webposto), float(conf.total_sites), float(conf.divergencia), conf.status))
    ws.append(())
    ws.append(("Sem tolerância: R$ 0,01 já é divergência. Diferença = webPosto − site. "
               "O Logos Match só sugere; nada é alterado no webPosto.",))

    ws = wb.create_sheet("Dia a dia")
    ws.append(("Dia", "Sistema", "webPosto", "Site", "Diferença", "Status", "Aprovação"))
    for c in conf.dias:
        for b in c.blocos:
            ap = ""
            if b.aprovacao is not None:
                ap = f"{b.aprovacao['aprovado_por_nome'] or 'automática'} · {b.aprovacao['aprovado_em'][:10]}"
            ws.append((c.dia.strftime("%d/%m/%Y"), b.sistema, None if b.webposto is None else float(b.webposto),
                       None if b.site is None else float(b.site), None if b.diferenca is None else float(b.diferenca),
                       b.status, ap))

    ws = wb.create_sheet("Divergências")
    ws.append(("Dia", "Sistema", "Identificador", "Valor webPosto", "Valor site", "Diferença", "Resultado",
               "O que fazer", "Situação", "Tratado por / motivo"))
    for l in conf.linhas:
        r = con.execute("SELECT d.situacao, d.resolucao_motivo, u.nome FROM divergencia d LEFT JOIN usuario u"
                        " ON u.id=d.resolvida_por WHERE d.id=?", (l.id,)).fetchone()
        ws.append((l.dia.strftime("%d/%m/%Y"), l.sistema, l.identificador, float(l.valor_webposto),
                   float(l.valor_site), float(l.diferenca), l.resultado, l.acao,
                   {"aberta": "A tratar", "resolvida": "Resolvida", "nao_procede": "Não procede"}[r["situacao"]],
                   " — ".join(x for x in (r["nome"], r["resolucao_motivo"]) if x)))

    ws = wb.create_sheet("Reincidência")
    ws.append(("Funcionário", "Ocorrências", "Valor", "Abertas", "Resolvidas", "Não procede"))
    ocorrencias = []
    for tipo, _ in conferencia_dia.SISTEMAS:
        rel = relatorio_premmia.montar(con, posto_id, inicio, fim, tipo)
        if rel is not None:
            ocorrencias += rel.ocorrencias
    for f in relatorio_premmia.reincidencia(ocorrencias):
        ws.append((f.funcionario, f.total, float(f.valor), f.abertas, f.resolvidas, f.nao_procede))

    for folha in wb.worksheets:
        for cel in folha[1 if folha.title != "Resumo" else 5]:
            cel.font = negrito
        for col in folha.columns:
            folha.column_dimensions[col[0].column_letter].width = min(60, max(12, *(len(str(x.value or "")) for x in col)))
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _mes_anterior(hoje: date) -> tuple[date, date]:
    fim = hoje.replace(day=1) - timedelta(days=1)
    return fim.replace(day=1), fim


def _emails_contabilidade(con, posto_id: int) -> list[str]:
    emails = []
    for esc in con.execute("SELECT DISTINCT x.* FROM escritorio x JOIN escritorio_empresa ee ON ee.escritorio_id=x.id"
                           " JOIN empresa e ON e.id=ee.empresa_id WHERE x.ativo=1 AND e.posto_id=?", (posto_id,)):
        emails += [m for m in json.loads(esc["emails_json"] or "[]") if m not in emails]
    return emails


def enviar_mensal(con, hoje: date) -> list[Path]:
    """Dia 1: planilha da conferência do mês anterior de cada posto, para o Diretor (canais) e a contabilidade."""
    from apps.match.canais import email_smtp, envio
    inicio, fim = _mes_anterior(hoje)
    gerados = []
    canais = con.execute("SELECT * FROM canal WHERE ativo=1 ORDER BY id").fetchall()
    smtp = next((c for c in canais if c["tipo"] == "email"), None)
    for p in banco.listar_postos(con):
        chave = f"{fim:%Y-%m}:{p['id']}"
        if _ja_enviado(con, "mensal", chave):
            continue
        conf = conferencia_dia.montar_periodo(con, p["id"], inicio, fim)
        if conf is None or not conf.blocos:
            continue
        nome = p["apelido"] or p["nome"]
        arquivo = caminhos.planilhas() / f"Conferencia_{''.join(ch for ch in nome if ch.isalnum())}_{fim:%Y-%m}.xlsx"
        arquivo.write_bytes(planilha_conferencia(con, p["id"], inicio, fim))
        gerados.append(arquivo)
        assunto = f"Logos Match — conferência de {fim:%m/%Y} — {nome} — {conf.status}"
        texto = (f"{assunto}\nTotal webPosto {dinheiro(conf.total_webposto)} · sites {dinheiro(conf.total_sites)} · "
                 f"divergência {dinheiro(conf.divergencia)}.\nPlanilha em anexo.")
        for canal in canais:
            if canal["tipo"] == "toast" or not envio._atende(canal, p["id"]):
                continue
            try:
                envio._despachar(canal, assunto, texto, arquivo)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Planilha mensal pelo canal %s falhou (%s)", canal["id"], type(exc).__name__)
        contabilidade = _emails_contabilidade(con, p["id"])
        if smtp is not None and contabilidade:
            try:
                email_smtp.enviar_arquivos(smtp, contabilidade, assunto, texto, [arquivo])
            except Exception as exc:  # noqa: BLE001
                logger.warning("Planilha mensal para a contabilidade falhou (%s)", type(exc).__name__)
        _marcar_enviado(con, "mensal", chave)
    return gerados

