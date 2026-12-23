"""get_equity da la equity en dólares, que es como opera la estrategia, sea cual sea la divisa base de la cuenta."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from acciones import strategy
from ib_mocks import make_mock_ib


def account(net_liquidation: str, currency: str, usd_rate: str | None):
    ib = make_mock_ib()
    net = SimpleNamespace(tag="NetLiquidation", value=net_liquidation, currency=currency)
    ib.accountSummaryAsync.return_value = [net]
    rates = [SimpleNamespace(tag="ExchangeRate", value=usd_rate, currency="USD")] if usd_rate else []
    ib.accountValues.return_value = [SimpleNamespace(tag="ExchangeRate", value="1.00", currency="EUR"), *rates]
    return ib


async def test_usd_account_is_used_as_is():
    assert await strategy.get_equity(account("100000.0", "USD", None)) == 100_000.0


async def test_eur_account_is_converted_to_dollars():
    """La demo del 5/12/2026: 1.007.552,87 € con el dólar a 0,9235733 €, unos 1.090.931 $."""
    equity = await strategy.get_equity(account("1007552.87", "EUR", "0.9235733"))
    assert equity == pytest.approx(1_007_552.87 / 0.9235733)


async def test_without_exchange_rate_no_position_is_sized(monkeypatch):
    """Sin tipo de cambio no se entra, y queda como error en el resumen diario: si no, la demo dejaría de comprar
    sin que nada lo dijera."""
    events = []
    monkeypatch.setattr(strategy, "emit", lambda event, /, **fields: events.append((event, fields)))
    assert await strategy.get_equity(account("1007552.87", "EUR", None)) == 0.0
    assert events == [("strategy.entry_error", {"level": logging.ERROR, "reason": "sin tipo de cambio USD",
                                                "currency": "EUR"})]
