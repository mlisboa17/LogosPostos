"""Filtro de período usado em todas as telas de auditoria: atalhos (hoje, ontem, últimos 7 dias...) e De/Até."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from src.modules.cash_reconciliation.domain.tempo import hoje as _hoje

ATALHOS = (("hoje", "Hoje"), ("ontem", "Ontem"), ("7d", "Últimos 7 dias"), ("30d", "Últimos 30 dias"),
           ("mes", "Este mês"), ("mes_passado", "Mês passado"))


@dataclass
class Periodo:
    inicio: date
    fim: date
    atalho: str = ""          # chave do atalho escolhido ("" = datas digitadas)
    aviso: str | None = None  # período encurtado ou ajustado

    @property
    def dias(self) -> list[date]:
        return [self.inicio + timedelta(days=n) for n in range((self.fim - self.inicio).days + 1)]

    @property
    def um_dia(self) -> bool:
        return self.inicio == self.fim

    @property
    def rotulo(self) -> str:
        if self.um_dia:
            return f"{self.inicio:%d/%m/%Y}"
        return f"{self.inicio:%d/%m/%Y} a {self.fim:%d/%m/%Y}"


def intervalo(atalho: str, referencia: date | None = None) -> tuple[date, date] | None:
    h = referencia or _hoje()
    ontem = h - timedelta(days=1)
    inicio_mes = h.replace(day=1)
    fim_mes_passado = inicio_mes - timedelta(days=1)
    return {
        "hoje": (h, h), "ontem": (ontem, ontem), "7d": (h - timedelta(days=6), h), "30d": (h - timedelta(days=29), h),
        "mes": (inicio_mes, h), "mes_passado": (fim_mes_passado.replace(day=1), fim_mes_passado),
    }.get(atalho)


def _data(texto: str) -> date | None:
    try:
        return date.fromisoformat(texto) if texto else None
    except ValueError:
        return None


def resolver(inicio: str = "", fim: str = "", atalho: str = "", *, padrao: str = "ontem",
             max_dias: int | None = 90, ate: date | None = None, referencia: date | None = None) -> Periodo:
    """Período escolhido na tela. `ate` limita o fim (ex.: ontem, quando o dia de hoje ainda não fechou)."""
    aviso = None
    par = intervalo(atalho, referencia) if atalho else None
    if par is None:
        ini, fi = _data(inicio), _data(fim)
        if ini or fi:
            ini, fi, atalho = ini or fi, fi or ini, ""
        else:
            atalho = padrao
            ini, fi = intervalo(padrao, referencia)
    else:
        ini, fi = par
    if fi < ini:
        ini, fi = fi, ini
    if ate is not None and fi > ate:
        fi = ate
        if ini > ate:
            ini = ate
        aviso = f"Os dados vão até {ate:%d/%m/%Y}: o dia de hoje ainda não fechou."
    if max_dias and (fi - ini).days >= max_dias:
        fi = ini + timedelta(days=max_dias - 1)
        aviso = f"O período vai até {max_dias} dias. Mostrando de {ini:%d/%m/%Y} a {fi:%d/%m/%Y}."
    return Periodo(ini, fi, atalho, aviso)


def chips(p: Periodo, link, atalhos=ATALHOS) -> list[tuple[str, str, bool]]:
    """(rótulo, link, atual) para os botões de atalho; `link(**params)` monta a URL mantendo os outros filtros."""
    return [(rotulo, link(atalho=chave, inicio="", fim=""), p.atalho == chave) for chave, rotulo in atalhos]
