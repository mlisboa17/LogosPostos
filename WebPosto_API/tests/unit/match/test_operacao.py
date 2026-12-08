import json
import re
import sqlite3
from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from apps.match import acesso, banco, credenciais, operacao
from apps.match.acesso import Perfil
from apps.match.painel import criar_app
from src.modules.cash_reconciliation import config as cfg
from src.shared import segredos

SENHA = "senha-forte-1"


@pytest.fixture(autouse=True)
def _limpa():
    yield
    segredos.definir_resolvedor(None)
    cfg.definir_provedor_unidades(None)


@pytest.fixture
def fab(tmp_path, monkeypatch):
    monkeypatch.setenv("LOGOS_MATCH_DIR", str(tmp_path / "dados"))
    caminho = tmp_path / "m.db"
    banco.conectar(caminho).close()
    return lambda: banco.conectar(caminho)


@pytest.fixture
def con(fab):
    c = fab()
    yield c
    c.close()


# ---------------------------------------------------------------- backup

def test_backup_diario_guarda_14_e_restaura(con, tmp_path):
    banco.inserir_posto(con, "Posto Doze", "Doze", None, 74014)
    for n in range(16):
        operacao.fazer_backup(con, date(2026, 12, 1) + timedelta(days=n))
    backups = operacao.listar_backups(con)
    assert len(backups) == 14 and backups[0].name == "logosmatch_2026-12-16.db"
    copia = sqlite3.connect(str(backups[0]))
    assert copia.execute("SELECT nome FROM posto").fetchone()[0] == "Posto Doze"
    copia.close()
    atual = tmp_path / "restaurar.db"
    atual.write_bytes(b"banco antigo")
    guardado = operacao.restaurar_backup(backups[0], atual)
    assert guardado.read_bytes() == b"banco antigo"
    assert sqlite3.connect(str(atual)).execute("SELECT COUNT(*) FROM posto").fetchone()[0] == 1


def test_backup_danificado_nao_e_restaurado(tmp_path):
    ruim = tmp_path / "ruim.db"
    ruim.write_bytes(b"isto nao e um banco")
    with pytest.raises(Exception):
        operacao.restaurar_backup(ruim, tmp_path / "atual.db")


def test_backup_vai_para_a_pasta_da_rede(con, tmp_path):
    rede = tmp_path / "rede"
    rede.mkdir()
    banco.salvar_pasta_rede(con, str(rede))
    destino = operacao.fazer_backup(con, date(2026, 12, 8))
    assert destino.parent.parent == rede / "LogosMatch" / "backups"


# ---------------------------------------------------------------- atualização

def _publicar(tmp_path, con, versao="9.9.9", conteudo=b"instalador"):
    rede = tmp_path / "rede"
    rede.mkdir(exist_ok=True)
    banco.salvar_pasta_rede(con, str(rede))
    inst = tmp_path / f"LogosMatch-Setup-{versao}.exe"
    inst.write_bytes(conteudo)
    operacao.publicar_atualizacao(inst, rede / "LogosMatch" / "atualizacoes", versao)
    return rede / "LogosMatch" / "atualizacoes"


def test_so_instala_versao_maior_com_sha_conferido(con, tmp_path, monkeypatch):
    pasta = _publicar(tmp_path, con)
    atu = operacao.procurar_atualizacao(con, "0.9.0")
    assert atu is not None and atu.versao == "9.9.9"
    assert operacao.procurar_atualizacao(con, "9.9.9") is None  # já está nela
    chamadas = []
    monkeypatch.setattr(operacao.subprocess, "Popen", lambda args, **kw: chamadas.append(args))
    operacao.instalar_atualizacao(atu)
    assert chamadas and "/VERYSILENT" in chamadas[0] and chamadas[0][0].endswith("LogosMatch-Setup-9.9.9.exe")
    (pasta / "LogosMatch-Setup-9.9.9.exe").write_bytes(b"adulterado")
    assert operacao.procurar_atualizacao(con, "0.9.0") is None  # SHA-256 não confere: recusa


# ---------------------------------------------------------------- saúde

def test_saude_mostra_coletas_credenciais_e_avisa_problemas(con):
    pid = banco.inserir_posto(con, "Posto Doze", "Doze", None, 74014)
    fp = banco.salvar_fonte(con, pid, "premmia", True, {})
    hoje = date(2026, 12, 8)
    for n in range(2, 8):
        banco.registrar_coleta(con, fp, hoje - timedelta(days=n), "ok", 1, Decimal("1"), None)
    banco.registrar_coleta(con, fp, hoje - timedelta(days=1), "erro", 0, Decimal(0), "O Premmia pediu verificação humana.")
    s = operacao.montar_saude(con, hoje)
    coleta = next(i for i in s.itens if i.grupo == "Coletas")
    assert coleta.estado == "erro" and "verificação humana" in coleta.detalhe
    assert [e for _, e in coleta.dias] == ["ok"] * 6 + ["erro"]
    assert any(i.grupo == "Credenciais" and i.estado == "erro" for i in s.itens)  # falta usuário/senha
    texto = operacao.texto_alerta(s)
    assert texto.startswith("Logos Match — atenção") and "Doze · Premmia" in texto
    credenciais.salvar(f"{pid}/premmia/usuario", "u")
    credenciais.salvar(f"{pid}/premmia/senha", "s")
    banco.registrar_coleta(con, fp, hoje - timedelta(days=1), "ok", 1, Decimal("1"), None)
    operacao.fazer_backup(con, hoje)
    assert operacao.montar_saude(con, hoje).estado == "ok" and operacao.texto_alerta(operacao.montar_saude(con, hoje)) is None


def test_tela_saude_so_admin_e_backup_manual(fab, con):
    acesso.criar_usuario(con, "Admin", "admin", SENHA, Perfil.ADMINISTRADOR, [])
    pid = banco.inserir_posto(con, "Posto Doze", "Doze", None, 74014)
    acesso.criar_usuario(con, "Bia", "bia", SENHA, Perfil.CONFERENTE, [pid])
    cli = TestClient(criar_app(fab), base_url="http://127.0.0.1", follow_redirects=False)

    def entrar(login):
        tok = re.search(r'name="csrf" value="([^"]+)"', cli.get("/entrar").text).group(1)
        cli.post("/entrar", data={"login": login, "senha": SENHA, "csrf": tok})

    entrar("admin")
    html = cli.get("/saude").text
    assert "Saúde do sistema" in html and 'href="/saude"' in html and "Fazer backup agora" in html
    csrf = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    assert cli.post("/saude/backup", data={"csrf": csrf}).headers["location"] == "/saude?ok=backup"
    assert operacao.listar_backups(con)
    cli.post("/sair", data={"csrf": csrf})
    entrar("bia")
    assert cli.get("/saude").status_code == 403


def test_manifesto_ilegivel_nao_quebra(con, tmp_path):
    pasta = _publicar(tmp_path, con)
    (pasta / operacao.MANIFESTO).write_text("{ruim", encoding="utf-8")
    assert operacao.procurar_atualizacao(con, "0.1.0") is None
    (pasta / operacao.MANIFESTO).write_text(json.dumps({"versao": "1.0"}), encoding="utf-8")
    assert operacao.procurar_atualizacao(con, "0.1.0") is None
