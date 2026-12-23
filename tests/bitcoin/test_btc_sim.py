"""Tendencia en bitcoin simulada: señales, ejecución en la apertura siguiente, costes y descarga."""

import io
import json
import math
import re
from datetime import UTC, date, datetime, timedelta

import pytest

from bitcoin import btc_sim
from bitcoin.btc_sim import Bar, channel, download, simulate, target_weights

DAY = date(2026, 1, 1)


def bars(closes, opens=None):
    return [Bar(DAY + timedelta(days=i), o, c) for i, (o, c) in enumerate(zip(opens or closes, closes, strict=True))]


def test_channel_buys_at_the_high_and_sells_below_a_level_that_only_rises():
    #         máximo de 3 → nivel 11; sube a 15; 14 < 15, sale aunque el punto medio de hoy sea menor
    assert channel([10, 11, 12, 18, 16, 14, 13], 3) == [False, False, True, True, True, False, False]


def test_matches_the_backtest():
    """Fijado con el código del backtest del 22/12/2026 (mismo resultado con 6 años de velas reales)."""
    closes = [100 * math.exp(0.002 * i + 0.25 * math.sin(i / 25) + 0.03 * math.sin(i * 1.7)) for i in range(700)]
    account = simulate(bars(closes, [closes[0], *closes[:-1]]), DAY + timedelta(days=360))
    assert (round(account.equity[-1], 6), len(account.trades)) == (1196.629516, 17)


def test_trades_at_the_next_open_with_costs(monkeypatch):
    monkeypatch.setattr(btc_sim, "target_weights", lambda closes: [0.5, 0.55, 0.0, 0.0])
    account = simulate(bars([100, 100, 110, 90], [100, 100, 100, 120]), DAY + timedelta(days=1))
    buy, sell = account.trades  # 0,55 no llega a los 10 puntos de diferencia: no se ajusta
    assert (buy.day, buy.euros, buy.price, buy.cost) == (DAY + timedelta(days=1), 500, 100, pytest.approx(1.5))
    assert (sell.day, sell.euros, sell.price) == (DAY + timedelta(days=3), pytest.approx(-600), 120)
    assert account.equity == pytest.approx([1000, 998.5, 1048.5, 1096.7])
    assert account.exposure == 0


def test_todays_close_does_not_change_todays_order():
    closes = [100 + i for i in range(200)]
    crash = [*closes[:-1], 1.0]
    start = DAY + timedelta(days=150)
    assert simulate(bars(closes, closes), start).trades == simulate(bars(crash, closes), start).trades


def test_no_position_without_history():
    assert target_weights([100.0 + i for i in range(90)]) == [0.0] * 90


@pytest.fixture
def bitvavo(monkeypatch):
    """Como la API: la más reciente primero y sin la vela de `end`."""
    missing: set[date] = set()

    def urlopen(url, timeout):
        start, end = (int(re.search(rf"{key}=(\d+)", url)[1]) for key in ("start", "end"))
        rows = [[ms, "1", "3", "1", "2", "9"] for ms in range(start, end, 86_400_000)
                if datetime.fromtimestamp(ms / 1000, UTC).date() not in missing]
        return io.StringIO(json.dumps(rows[::-1]))

    monkeypatch.setattr(btc_sim.urllib.request, "urlopen", urlopen)
    return missing


def test_download_joins_the_pages(bitvavo):
    today = btc_sim.FIRST_DAY + timedelta(days=2500)
    found = download(today)
    assert (len(found), found[0].day, found[-1]) == (2501, btc_sim.FIRST_DAY, Bar(today, 1.0, 2.0))


def test_a_missing_day_stops_the_simulation(bitvavo):
    bitvavo.add(btc_sim.FIRST_DAY + timedelta(days=7))
    with pytest.raises(ValueError, match="faltan 1 velas"):
        download(btc_sim.FIRST_DAY + timedelta(days=30))
