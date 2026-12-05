"""Campos de log de strategy.py que sirven para diagnosticar desde events.jsonl, sin cambiar qué se opera."""

from __future__ import annotations

import logging

import pytest

import strategy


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
