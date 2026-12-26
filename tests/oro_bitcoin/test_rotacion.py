"""Rotación entre oro y bitcoin: señal, tamaño de las órdenes y un día entero contra un IB simulado."""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from ib_async import BarData

from demo_guard import NotDemoAccountError
from oro_bitcoin import rotacion
from oro_bitcoin.rotacion import CON_IDS, State
from runtime import load_state, save_state

MONDAY = datetime(2026, 12, 28, 10, 0, 5, tzinfo=UTC)
HOURS = "20261228:0900-20261228:1730;20261229:CLOSED"
GOLD = [100, 101, 103, 102, 104, 107, 106, 108, 111, 110, 112, 115, 114]
BITCOIN = [100, 110, 95, 108, 120, 105, 125, 140, 130, 150, 138, 160, 155]


@pytest.mark.parametrize(("now", "expected"), [
    (datetime(2026, 12, 30, 20, 59, tzinfo=UTC), date(2026, 12, 23)),  # las 15:59 en Nueva York
    (datetime(2026, 12, 30, 21, 0, tzinfo=UTC), date(2026, 12, 30)),
    (datetime(2026, 7, 1, 20, 0, tzinfo=UTC), date(2026, 7, 1)),  # horario de verano
    (MONDAY, date(2026, 12, 23)),
])
def test_signal_day(now, expected):
    assert rotacion.signal_day(now) == expected


def hourly(wednesday, last=lambda week: 100.0 + week):
    """Velas por hora de 14 semanas; el precio cambia justo a las 16:00 de Nueva York de cada miércoles."""
    end = datetime.combine(wednesday, rotacion.SIGNAL_TIME, rotacion.NEW_YORK).astimezone(UTC)
    return [(end - timedelta(hours=h), last(-(h // 168))) for h in range(24 * 7 * 14, -1, -1)]


def test_weekly_uses_the_last_known_price_and_never_the_future():
    wednesday = date(2026, 12, 23)
    prices = hourly(wednesday)
    found = rotacion.weekly([*prices, (prices[-1][0] + timedelta(hours=1), 999.0)], wednesday)
    assert len(found) == 13 and found[-1] == 100.0 and 999.0 not in found
    holiday = [p for p in prices if p[0] < prices[-1][0] - timedelta(days=1)]
    assert rotacion.weekly(holiday, wednesday)[-1] == holiday[-1][1]
    with pytest.raises(ValueError, match="sin precio"):
        rotacion.weekly([p for p in prices if p[0] < prices[-1][0] - timedelta(days=5)], wednesday)


def test_target_weights_match_the_backtest():
    # Cifras calculadas con `objetivo` de pruebas/2026-12-25-fichas-04-05/rot.py y estos mismos precios.
    weights = rotacion.target_weights(GOLD, BITCOIN)
    assert weights["oro"] == pytest.approx(0.0000000000) and weights["bitcoin"] == pytest.approx(0.2269143743)
    falling = [200 - p for p in GOLD]
    assert rotacion.target_weights(falling, falling) == {"oro": 0.0, "bitcoin": 0.0}
    assert rotacion.target_weights(GOLD, falling)["oro"] == pytest.approx(1.0)


def test_orders_respect_the_band_the_cash_and_whole_units():
    prices = {"oro": 65.0, "bitcoin": 4.5}
    state = State(cash=350.0, units={"oro": 10, "bitcoin": 0})
    assert rotacion.changes(state, {"oro": 0.70, "bitcoin": 0.05}, prices) == []  # todo dentro de 10 puntos
    planned = rotacion.changes(state, {"oro": 0.0, "bitcoin": 1.0}, prices)
    assert planned == [("oro", 0.0), ("bitcoin", 1000.0)]  # primero la venta
    assert rotacion.order_units(state, "oro", 0.0, 65.0) == -10
    units = rotacion.order_units(state, "bitcoin", 1000.0, 4.5)
    assert units == 77 and units * 4.5 + rotacion.fee(units * 4.5) <= state.cash
    assert rotacion.order_units(state, "oro", 660.0, 65.0) == 0
    assert rotacion.fee(1000.0) == pytest.approx(1.25 + 0.54 + 0.008)


def test_market_hours():
    details = SimpleNamespace(timeZoneId="MET", liquidHours=HOURS)
    assert rotacion.is_open(details, MONDAY)
    assert not rotacion.is_open(details, MONDAY + timedelta(hours=7))
    assert not rotacion.is_open(details, MONDAY + timedelta(days=1))


class Market:
    """Lo mínimo de IB que usa la estrategia: llena cada orden al precio dado."""

    def __init__(self, ib, monkeypatch, weights, status="Filled"):
        self.ib, self.status, self.fills, self.events, self.alerts = ib, status, [], [], []
        self.prices, self.extra = {"oro": 65.0, "bitcoin": 4.5}, 0
        self.names = {con_id: name for name, con_id in CON_IDS.items()}
        self.state, self.hours = State(), HOURS

        async def details(contract):
            return [SimpleNamespace(contract=contract, timeZoneId="MET", liquidHours=self.hours)]

        async def history(contract, *args):
            price = self.prices[self.names[contract.conId]]
            return [BarData(date=MONDAY - timedelta(minutes=20), close=price)]

        async def signal(rotation, wednesday):
            return weights

        async def no_wait(seconds):
            return None

        ib.reqContractDetailsAsync.side_effect = details
        ib.reqHistoricalDataAsync.side_effect = history
        ib.reqExecutionsAsync.side_effect = lambda _: list(self.fills)
        ib.reqPositionsAsync.side_effect = self.positions
        ib.placeOrder.side_effect = self.place
        monkeypatch.setattr(rotacion.Rotation, "weights", signal)
        monkeypatch.setattr(rotacion.asyncio, "sleep", no_wait)
        monkeypatch.setattr(rotacion, "emit", lambda name, **fields: self.events.append((name, fields)))

    def held(self, con_id):
        return sum(f.execution.shares * (1 if f.execution.side == "BOT" else -1) for f in self.fills
                   if f.contract.conId == con_id)

    def positions(self):
        found = [SimpleNamespace(contract=SimpleNamespace(conId=c), position=self.held(c)) for c in self.names]
        return [*found, SimpleNamespace(contract=SimpleNamespace(conId=1), position=5 + self.extra)]

    def place(self, contract, order):
        self.ib.placed.append((self.names[contract.conId], order.action, order.totalQuantity))
        filled = order.totalQuantity if self.status == "Filled" else 0
        if filled:
            number = len(self.fills)
            execution = SimpleNamespace(execId=f"e{number}", permId=number, orderRef=order.orderRef, shares=filled,
                                        side="BOT" if order.action == "BUY" else "SLD",
                                        price=self.prices[self.names[contract.conId]])
            self.fills.append(SimpleNamespace(contract=contract, execution=execution,
                                              commissionReport=SimpleNamespace(commission=3.0)))
        return SimpleNamespace(order=order, contract=contract,
                               orderStatus=SimpleNamespace(status=self.status, filled=filled))

    async def day(self, now=MONDAY):
        return await rotacion.session(self.ib, self.state, lambda s: None, self.alerts.append, now)

    def names_of_events(self):
        return [name for name, _ in self.events]


async def test_a_week_buys_once_and_keeps_its_own_account(ib, monkeypatch):
    market = Market(ib, monkeypatch, {"oro": 0.6, "bitcoin": 0.3})
    assert await market.day()
    assert ib.placed == [("bitcoin", "BUY", 66), ("oro", "BUY", 9)]  # el orden del backtest
    cost = rotacion.fee(9 * 65) + rotacion.fee(66 * 4.5)
    assert market.state.cash == pytest.approx(1000 - 9 * 65 - 66 * 4.5 - cost)
    assert market.state.units == {"oro": 9, "bitcoin": 66} and market.state.week == "2026-12-23"
    assert dict(market.events)["account.marked"]["equity"] == pytest.approx(1000 - cost, abs=0.01)
    assert await market.day()  # misma señal: ni más órdenes ni ejecuciones apuntadas dos veces
    assert len(ib.placed) == 2 and market.names_of_events().count("trade.booked") == 2


async def test_rotation_sells_first(ib, monkeypatch):
    weights = {"oro": 0.9, "bitcoin": 0.0}
    market = Market(ib, monkeypatch, weights)
    assert await market.day()
    weights.update(oro=0.0, bitcoin=0.9)
    market.state.week = "2026-12-16"
    assert await market.day()
    assert [placed[:2] for placed in ib.placed] == [("oro", "BUY"), ("oro", "SELL"), ("bitcoin", "BUY")]
    assert market.state.units["oro"] == 0 and market.state.cash >= 0


async def test_an_execution_from_a_run_that_broke_is_booked_and_not_repeated(ib, monkeypatch):
    market = Market(ib, monkeypatch, {"oro": 0.6, "bitcoin": 0.0})
    assert await market.day()
    market.state = State()  # se cortó antes de guardar nada
    assert await market.day()
    assert len(ib.placed) == 1 and market.state.units["oro"] == 9


@pytest.mark.parametrize(("status", "cancelled"), [("Inactive", False), ("Submitted", True)])
async def test_an_unfilled_order_alerts_and_is_tried_again(ib, monkeypatch, status, cancelled):
    market = Market(ib, monkeypatch, {"oro": 0.6, "bitcoin": 0.3}, status=status)
    assert not await market.day()
    assert market.state == State() and len(ib.placed) == 1 and "no se ha completado" in market.alerts[0]
    assert ib.cancelOrder.called == cancelled
    market.status = "Filled"
    assert await market.day() and market.state.units == {"oro": 9, "bitcoin": 66}


async def test_no_orders_when_the_position_does_not_match_or_the_market_is_closed(ib, monkeypatch):
    market = Market(ib, monkeypatch, {"oro": 0.6, "bitcoin": 0.3})
    market.state.units["oro"] = 3
    assert not await market.day()
    assert "position.mismatch" in market.names_of_events() and market.alerts
    market.state, market.hours = State(), "20261228:CLOSED"
    assert await market.day()
    assert market.events[-1][0] == "run.market_closed" and ib.placed == []


async def test_old_prices_stop_the_day(ib, monkeypatch):
    market = Market(ib, monkeypatch, {"oro": 0.6, "bitcoin": 0.3})
    with pytest.raises(ValueError, match="sin precio reciente"):
        await market.day(MONDAY + timedelta(hours=2))
    assert ib.placed == []


async def test_refuses_a_real_account(ib, monkeypatch):
    market = Market(ib, monkeypatch, {"oro": 0.6, "bitcoin": 0.3})
    ib.managedAccounts.return_value = ["X1234567"]
    with pytest.raises(NotDemoAccountError):
        await market.day()
    assert ib.placed == [] and ib.disconnect.called


def test_state_survives_a_restart(tmp_path):
    path = tmp_path / "estado.json"
    assert load_state(State, path) == State()
    state = State("2026-12-23", "2026-12-28", 12.5, {"oro": 3, "bitcoin": 7}, ["e1"], "x")
    save_state(state, path)
    assert load_state(State, path) == state
