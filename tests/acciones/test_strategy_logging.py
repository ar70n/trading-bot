"""Campos de log de strategy.py que sirven para diagnosticar desde events.jsonl, sin cambiar qué se opera."""

from __future__ import annotations

import logging
from collections import Counter

import pytest
from test_strategy_characterization import BREAKOUT, HOLD, PULLBACK_RED, _signal_bars

from acciones import strategy
from ib_mocks import bar, flat_bars


@pytest.mark.parametrize("values,equity", [(None, "100000.0 USD"), ([], None)], ids=["cached", "missing"])
async def test_untracked_position_logs_cached_equity(ib, monkeypatch, values, equity):
    """Sin fills de días anteriores, la equity frente a la de `order.bracket` dice si la compra se ejecutó."""
    events = []
    monkeypatch.setattr(strategy, "emit", lambda event, /, **fields: events.append((event, fields)))
    if values is not None:
        ib.accountValues.return_value = values
    strategy.insert_position({"con_id": 1, "symbol": "AAA", "exchange": "SMART", "currency": "USD",
                              "stop_order_id": 7, "exit_order_id": 8, "entry_atr": 2.0, "oca_group": "pos_1_6"})

    await strategy.sync_positions(ib)

    assert events == [("position.untracked", {"symbol": "AAA", "reason": "no_position_in_ib", "equity": equity})]
    assert not ib.accountSummaryAsync.called  # solo la caché: ninguna petición nueva a IB
    assert strategy.load_positions() == []


async def test_sync_logs_cached_equity_every_day(ib, caplog):
    """Sin posiciones ni señales no hay otro evento con la equity: una compra que entra y sale con el bot
    desconectado solo se ve en la diferencia de un día a otro."""
    caplog.set_level(logging.INFO, logger=strategy.logger.name)
    ib.reqOpenOrdersAsync.side_effect = TimeoutError  # también el día que se omite la sincronización

    await strategy.sync_positions(ib)

    assert "Equity (NetLiquidation en caché): 100000.0 USD" in caplog.messages
    assert not ib.accountSummaryAsync.called


# El desglose del cribado dice en qué condición del Buy se queda cada valor, sin cambiar la señal.
@pytest.mark.parametrize(
    "tail,reason",
    [
        ((PULLBACK_RED,), "sin_nivel"),  # la vela es la propia ruptura: no hay nivel de ayer
        ((BREAKOUT, *[HOLD] * 9, PULLBACK_RED), "sin_ruptura"),  # la ruptura es de hace 11 sesiones
        ((BREAKOUT, bar(51, 53, 49, 52), PULLBACK_RED), "sin_nivel"),
        ((BREAKOUT, bar(52, 53, 50.3, 51)), "minimo_sobre_nivel"),
        ((BREAKOUT, HOLD, bar(49, 53, 49, 50)), "cierre_sobre_apertura"),
    ],
)
def test_entry_signal_records_first_failed_condition(tail, reason):
    rejected = Counter()
    bars = _signal_bars(*tail)
    assert strategy.entry_signal(bars, rejected) is None is strategy.entry_signal(bars)
    assert rejected == {reason: 1}


def test_entry_signal_records_nothing_on_a_buy():
    rejected = Counter()
    assert strategy.entry_signal(_signal_bars(BREAKOUT, PULLBACK_RED), rejected) is not None
    assert not rejected


async def test_scanner_result_breaks_down_the_universe(ib, monkeypatch):
    events = []
    monkeypatch.setattr(strategy, "emit", lambda event, **fields: events.append((event, fields)))

    def qualify(*contracts):
        for i, contract in enumerate(contracts, start=1):
            contract.conId = i
        return list(contracts)

    def history(contract, **kwargs):
        if contract.symbol == "ERR":
            raise TimeoutError
        return {
            "FLAT": flat_bars(300),
            "NONE": [],
            "SHORT": flat_bars(10),
            "BUY": _signal_bars(BREAKOUT, PULLBACK_RED, count=300),
        }[contract.symbol]

    ib.qualifyContractsAsync.side_effect = qualify
    ib.reqHistoricalDataAsync.side_effect = history

    signals = await strategy.scan_candidates(ib, ["FLAT", "NONE", "ERR", "SHORT", "BUY"])

    assert [s[0].symbol for s in signals] == ["BUY"]
    fields = dict(events)["scanner.result"]
    assert (fields["universe"], fields["qualified"], fields["count"]) == (5, 5, 1)
    assert fields["rejected"] == {
        "sin_datos": 2, "historico_corto": 1, "sin_ruptura": 1, "sin_nivel": 0, "minimo_sobre_nivel": 0,
        "cierre_sobre_apertura": 0, "sin_atr": 0,
    }
