"""Publica o último instalador na pasta de atualizações da rede (o Logos Match se atualiza sozinho às 03:30).

Uso (na pasta WebPosto_API):
  .venv\\Scripts\\python.exe scripts\\publicar_atualizacao.py "C:\\Users\\<você>\\OneDrive\\LogosMatch-Rede"
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from apps.match import VERSAO, operacao  # noqa: E402

if len(sys.argv) != 2:
    sys.exit(__doc__)
instalador = Path(__file__).resolve().parents[1] / "dist" / f"LogosMatch-Setup-{VERSAO}.exe"
if not instalador.exists():
    sys.exit(f"Não achei {instalador}. Gere o instalador antes (apps/match/build/build.ps1).")
destino = operacao.publicar_atualizacao(instalador, Path(sys.argv[1]) / "LogosMatch" / "atualizacoes", VERSAO)
print(f"Publicado: {destino} (versão {VERSAO}). As máquinas com essa pasta da rede atualizam às 03:30.")
