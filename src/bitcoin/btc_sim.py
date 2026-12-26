"""Tendencia en bitcoin, en simulación: 1.000 € con precios reales de Bitvavo. No envía órdenes ni usa cuenta ni clave.

La demo de IB no admite bitcoin (22/12/2026), así que la cuenta se simula aquí. Cada vez se rehace entera desde la
fecha de inicio con las velas diarias públicas: no guarda estado, y los días sin ejecutar no se pierden.

Reglas (fijadas antes de ver resultados, las mismas del backtest):
- Nueve plazos de N días. Cada uno compra con un cierre en su máximo de N días y sale si cierra por debajo del punto
  medio de su canal, un nivel que solo sube.
- Posición = plazos comprados / 9 × min(1, 25 % / volatilidad anual de 90 días), sin apalancamiento.
- Se decide con el cierre (00:00 UTC) y se ejecuta en la apertura del día siguiente, solo si el objetivo se aleja más
  de 10 puntos de la cuenta o pasa a cero.

    venv/bin/python src/bitcoin/btc_sim.py 2026-12-23     cuenta y órdenes desde ese día
"""

from __future__ import annotations

import json
import sys
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from statistics import stdev

URL = "https://api.bitvavo.com/v2/BTC-EUR/candles?interval=1d&limit={limit}&start={start}&end={end}"
FIRST_DAY = date(2019, 3, 9)  # primer día completo de BTC-EUR en Bitvavo; fijo, para que los niveles no cambien
PAGE_DAYS = 1000  # Bitvavo admite hasta 1440 velas por petición
LOOKBACKS = (5, 10, 20, 30, 60, 90, 150, 250, 360)
VOL_DAYS = 90
TARGET_VOL = 0.25
BAND = 0.10
CAPITAL = 1000.0
FEE = 0.0025
SLIPPAGE = 0.0005  # supuesto: la vela no trae la horquilla
MIN_ORDER = 5.0


@dataclass
class Bar:
    day: date
    open: float
    close: float


@dataclass
class Trade:
    day: date
    euros: float  # positivo, compra; negativo, venta
    price: float
    cost: float
    asset: str = ""


@dataclass
class Account:
    equity: list[float] = field(default_factory=lambda: [CAPITAL])  # al inicio y al cierre de cada día
    trades: list[Trade] = field(default_factory=list)
    exposure: float = 0.0


def download(today: date) -> list[Bar]:
    """Velas diarias desde FIRST_DAY; la última es la de hoy, sin terminar."""
    found: dict[date, Bar] = {}
    start = FIRST_DAY
    while start <= today:
        end = start + timedelta(days=PAGE_DAYS)  # Bitvavo no incluye la vela de `end`
        millis = [int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp() * 1000) for d in (start, end)]
        url = URL.format(limit=PAGE_DAYS, start=millis[0], end=millis[1])
        with urllib.request.urlopen(url, timeout=15) as response:
            for row in json.load(response):
                day = datetime.fromtimestamp(row[0] / 1000, UTC).date()
                found[day] = Bar(day, float(row[1]), float(row[4]))
        start = end
    days = [FIRST_DAY + timedelta(days=i) for i in range((today - FIRST_DAY).days + 1)]
    if missing := [day for day in days if day not in found]:
        raise ValueError(f"faltan {len(missing)} velas de Bitvavo, la primera del {missing[0]}")
    return [found[day] for day in days]


def channel(closes: Sequence[float], days: int) -> list[bool]:
    """Si el plazo está comprado al cierre de cada día."""
    held, level, result = False, 0.0, [False] * len(closes)
    for i in range(days - 1, len(closes)):
        window = closes[i - days + 1 : i + 1]
        high = max(window)
        middle = (high + min(window)) / 2
        if held:
            level = max(level, middle)
            held = closes[i] >= level
        elif closes[i] >= high:
            held, level = True, middle
        result[i] = held
    return result


def target_weights(closes: Sequence[float]) -> list[float]:
    """Parte de la cuenta que debe estar en bitcoin según el cierre de cada día; 0 hasta tener 90 rendimientos."""
    channels = [channel(closes, days) for days in LOOKBACKS]
    returns = [b / a - 1 for a, b in zip(closes, closes[1:], strict=False)]
    weights = [0.0] * len(closes)
    for i in range(VOL_DAYS, len(closes)):
        volatility = stdev(returns[i - VOL_DAYS : i]) * 365**0.5
        size = min(1.0, TARGET_VOL / volatility) if volatility else 1.0
        weights[i] = sum(c[i] for c in channels) / len(channels) * size
    return weights


def simulate(bars: Sequence[Bar], start: date) -> Account:
    account = Account()
    weights = target_weights([bar.close for bar in bars])
    cash, coins = CAPITAL, 0.0
    for i, bar in enumerate(bars):
        if bar.day < start:
            continue
        weight = weights[i - 1]  # el cierre de ayer: el de hoy aún no se conoce en la apertura
        value = coins * bar.open
        equity = value + cash
        closing = weight == 0 and coins > 0
        if closing or abs(weight - value / equity) > BAND or (bar.day == start and weight > 0):
            euros = min(weight * equity - value, cash / (1 + FEE + SLIPPAGE))
            if abs(euros) >= MIN_ORDER:
                cost = abs(euros) * (FEE + SLIPPAGE)
                coins = 0.0 if closing else coins + euros / bar.open
                cash -= euros + cost
                account.trades.append(Trade(bar.day, euros, bar.open, cost))
        account.equity.append(coins * bar.close + cash)
        account.exposure = coins * bar.close / account.equity[-1]
    return account


if __name__ == "__main__":
    result = simulate(download(datetime.now(UTC).date()), date.fromisoformat(sys.argv[1]))
    for trade in result.trades:
        print(f"{trade.day} {'compra' if trade.euros > 0 else 'venta'} {abs(trade.euros):.2f} € a {trade.price:.0f} €, "
              f"coste {trade.cost:.2f} €")
    print(f"Cuenta: {result.equity[-1]:.2f} €; {result.exposure:.0%} en bitcoin; {len(result.trades)} órdenes")
