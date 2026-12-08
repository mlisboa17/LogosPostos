"""Operação do Logos Match: backup do banco, atualização automática e saúde do sistema.

Backup: cópia diária do SQLite (API de backup do sqlite, segura com o app aberto) na pasta da rede, em
`LogosMatch/backups/<máquina>`, ou na pasta local de dados. Guarda os últimos 14.
Atualização: a pasta `LogosMatch/atualizacoes` (na pasta da rede) traz `atualizacao.json`
{"versao", "arquivo", "sha256"}; o Match só instala versão maior e com o SHA-256 conferido.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from apps.match import VERSAO, banco, caminhos, credenciais

logger = logging.getLogger(__name__)
MANTER_BACKUPS = 14
MANIFESTO = "atualizacao.json"


# ---------------------------------------------------------------- backup

def pasta_backups(con) -> Path:
    rede = banco.pasta_rede(con)
    if rede is not None:
        try:
            if Path(rede).is_dir():
                destino = Path(rede) / "LogosMatch" / "backups" / socket.gethostname()
                destino.mkdir(parents=True, exist_ok=True)
                return destino
        except OSError:
            pass
    destino = caminhos.raiz() / "backups"
    destino.mkdir(parents=True, exist_ok=True)
    return destino


def fazer_backup(con, hoje: date | None = None) -> Path:
    """Cópia consistente do banco do dia (substitui a do mesmo dia) e apaga as mais antigas que 14."""
    hoje = hoje or date.today()
    pasta = pasta_backups(con)
    destino = pasta / f"logosmatch_{hoje.isoformat()}.db"
    temporario = destino.with_suffix(".tmp")
    alvo = sqlite3.connect(str(temporario))
    try:
        con.backup(alvo)
    finally:
        alvo.close()
    os.replace(temporario, destino)
    for antigo in sorted(pasta.glob("logosmatch_*.db"))[:-MANTER_BACKUPS]:
        antigo.unlink(missing_ok=True)
    return destino


def listar_backups(con) -> list[Path]:
    return sorted(pasta_backups(con).glob("logosmatch_*.db"), reverse=True)


def restaurar_backup(arquivo: Path, banco_atual: Path) -> Path:
    """Troca o banco pelo backup (com o Match fechado). Guarda o atual ao lado antes. Devolve a cópia guardada."""
    teste = sqlite3.connect(f"file:{arquivo}?mode=ro", uri=True)
    try:
        if teste.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("O arquivo de backup está danificado.")
    finally:
        teste.close()
    guardado = banco_atual.with_name(f"{banco_atual.stem}_antes_da_restauracao_{datetime.now():%Y%m%d_%H%M%S}.db")
    if banco_atual.exists():
        shutil.copy2(banco_atual, guardado)
    for extra in ("-wal", "-shm"):
        Path(str(banco_atual) + extra).unlink(missing_ok=True)
    shutil.copy2(arquivo, banco_atual)
    return guardado


# ---------------------------------------------------------------- atualização

def _versao(texto: str) -> tuple[int, ...]:
    try:
        return tuple(int(x) for x in str(texto).strip().split("."))
    except ValueError:
        return (0,)


@dataclass
class Atualizacao:
    versao: str
    instalador: Path
    sha256: str


def pasta_atualizacoes(con) -> Path | None:
    rede = banco.pasta_rede(con)
    if rede is None:
        return None
    pasta = Path(rede) / "LogosMatch" / "atualizacoes"
    try:
        return pasta if pasta.is_dir() else None
    except OSError:
        return None


def _sha256(arquivo: Path) -> str:
    h = hashlib.sha256()
    with arquivo.open("rb") as f:
        for bloco in iter(lambda: f.read(1 << 20), b""):
            h.update(bloco)
    return h.hexdigest()


def procurar_atualizacao(con, versao_atual: str = VERSAO) -> Atualizacao | None:
    """Versão nova publicada na pasta de atualizações, com o SHA-256 conferido; None se não há."""
    pasta = pasta_atualizacoes(con)
    if pasta is None or not (pasta / MANIFESTO).exists():
        return None
    try:
        dados = json.loads((pasta / MANIFESTO).read_text(encoding="utf-8"))
        versao, arquivo, sha = str(dados["versao"]), pasta / Path(str(dados["arquivo"])).name, str(dados["sha256"])
    except (OSError, ValueError, KeyError):
        logger.warning("Manifesto de atualização ilegível")
        return None
    if _versao(versao) <= _versao(versao_atual) or not arquivo.exists():
        return None
    if _sha256(arquivo) != sha.lower():
        logger.warning("Atualização %s recusada: SHA-256 não confere", versao)
        return None
    return Atualizacao(versao, arquivo, sha.lower())


def instalar_atualizacao(atu: Atualizacao) -> None:
    """Copia o instalador para uma pasta temporária, confere de novo e o executa em silêncio.
    O instalador fecha o Match, instala e abre a versão nova."""
    destino = Path(tempfile.mkdtemp(prefix="logosmatch_atualizacao_")) / atu.instalador.name
    shutil.copy2(atu.instalador, destino)
    if _sha256(destino) != atu.sha256:
        raise ValueError("A cópia do instalador não confere com o SHA-256 publicado.")
    opcoes = 0x00000008 | 0x00000200 if sys.platform == "win32" else 0  # DETACHED_PROCESS | NEW_PROCESS_GROUP
    subprocess.Popen([str(destino), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS"],
                     creationflags=opcoes, close_fds=True)


def publicar_atualizacao(instalador: Path, pasta: Path, versao: str) -> Path:
    """Para o desenvolvedor: copia o instalador para a pasta de atualizações e escreve o manifesto."""
    pasta.mkdir(parents=True, exist_ok=True)
    destino = pasta / instalador.name
    shutil.copy2(instalador, destino)
    (pasta / MANIFESTO).write_text(json.dumps({"versao": versao, "arquivo": destino.name, "sha256": _sha256(destino),
                                               "publicado_em": datetime.now(timezone.utc).isoformat()}, indent=2),
                                   encoding="utf-8")
    return destino


# ---------------------------------------------------------------- saúde do sistema

@dataclass
class Item:
    grupo: str
    nome: str
    estado: str          # ok | alerta | erro
    detalhe: str
    dias: list[tuple[date, str]] = field(default_factory=list)  # (dia, ok|erro|falta) dos últimos 7 dias


@dataclass
class Saude:
    itens: list[Item]

    @property
    def erros(self) -> list[Item]:
        return [i for i in self.itens if i.estado == "erro"]

    @property
    def alertas(self) -> list[Item]:
        return [i for i in self.itens if i.estado == "alerta"]

    @property
    def estado(self) -> str:
        return "erro" if self.erros else ("alerta" if self.alertas else "ok")


_NOME_FONTE = {"premmia": "Premmia", "pagbank_edi": "PagBank", "webposto": "webPosto"}
_CAMPOS = {"premmia": ("usuario", "senha"), "pagbank_edi": ("usuario", "token"), "webposto": ("chave",)}
_PREFIXO = {"premmia": "premmia", "pagbank_edi": "pagbank", "webposto": "webposto"}


def montar_saude(con, hoje: date | None = None) -> Saude:
    hoje = hoje or date.today()
    ontem = hoje - timedelta(days=1)
    itens: list[Item] = []
    for p in banco.listar_postos(con):
        nome = p["apelido"] or p["nome"]
        for f in banco.fontes_do_posto(con, p["id"]):
            if not f["ativo"]:
                continue
            fonte = _NOME_FONTE.get(f["tipo"], f["tipo"])
            faltam = [c for c in _CAMPOS.get(f["tipo"], ()) if not credenciais.tem(f"{p['id']}/{_PREFIXO[f['tipo']]}/{c}")]
            if faltam:
                itens.append(Item("Credenciais", f"{nome} · {fonte}", "erro", f"Falta {', '.join(faltam)}."))
            if f["tipo"] == "webposto":
                continue
            dias = []
            for n in range(7, 0, -1):
                d = hoje - timedelta(days=n)
                c = con.execute("SELECT situacao FROM coleta WHERE fonte_id=? AND dia=?", (f["id"], str(d))).fetchone()
                dias.append((d, "falta" if c is None else ("ok" if c["situacao"] in ("ok", "sem_movimento") else "erro")))
            ultima = con.execute("SELECT dia, situacao, erro_texto FROM coleta WHERE fonte_id=? ORDER BY dia DESC LIMIT 1",
                                 (f["id"],)).fetchone()
            ruins = sum(1 for _, e in dias if e != "ok")
            if ultima is None:
                estado, detalhe = "erro", "Nunca coletou."
            elif dias[-1][1] == "erro":
                estado, detalhe = "erro", ultima["erro_texto"] or "A última coleta falhou."
            elif dias[-1][1] == "falta" or ruins >= 2:
                estado, detalhe = "alerta", f"{ruins} dia(s) sem coleta boa nos últimos 7. Última: {date.fromisoformat(ultima['dia']):%d/%m}."
            else:
                estado, detalhe = "ok", f"Coletado até {ontem:%d/%m}."
            itens.append(Item("Coletas", f"{nome} · {fonte}", estado, detalhe, dias))
    for e in con.execute("SELECT * FROM empresa WHERE ativo=1 ORDER BY razao_social").fetchall():
        nome = e["apelido"] or e["razao_social"]
        from apps.match.fiscal import certificados, repositorio as repo
        info = certificados.situacao(con, e["id"])
        if info is None:
            continue
        dias_cert = info.dias_restantes
        itens.append(Item("Certificados digitais", nome,
                          "erro" if dias_cert < 0 else ("alerta" if dias_cert <= 30 else "ok"),
                          f"Vencido há {-dias_cert} dia(s)." if dias_cert < 0 else
                          f"Vale até {info.valido_ate:%d/%m/%Y} ({dias_cert} dias)."))
        cap = repo.ultima_captura(con, e["id"], "adn")
        if cap is not None and cap["situacao"] == "erro":
            itens.append(Item("Notas de serviço", nome, "alerta", cap["erro_texto"] or "A última busca falhou."))
    backups = listar_backups(con)
    if not backups:
        itens.append(Item("Backup", "Banco do Logos Match", "alerta", "Ainda não há backup."))
    else:
        quando = date.fromisoformat(backups[0].stem.split("_")[-1])
        itens.append(Item("Backup", "Banco do Logos Match", "ok" if (hoje - quando).days <= 2 else "alerta",
                          f"Último: {quando:%d/%m/%Y} · {len(backups)} guardado(s) em {backups[0].parent}"))
    atu = procurar_atualizacao(con)
    itens.append(Item("Versão", f"Logos Match {VERSAO}", "alerta" if atu else "ok",
                      f"Versão {atu.versao} disponível." if atu else "Atualizado."))
    return Saude(itens)


def texto_alerta(saude: Saude) -> str | None:
    """Mensagem para o Telegram quando há erro (atrasos, credenciais, certificado vencido); None se está tudo bem."""
    if not saude.erros:
        return None
    linhas = [f"Logos Match — atenção: {len(saude.erros)} problema(s)"]
    linhas += [f"❌ {i.grupo}: {i.nome} — {i.detalhe}" for i in saude.erros[:12]]
    linhas.append("Abra o Logos Match › Saúde do sistema.")
    return "\n".join(linhas)
