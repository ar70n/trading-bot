"""Ruptura nocturna del dólar/yen: reglas, y noches enteras contra un bróker falso que ejecuta como el de verdad."""

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta

import pytest

import runtime
from brokers.ctrader import Bar, CTraderError, Deal, Position, Quote
from dolar_yen import usdjpy
from dolar_yen.usdjpy import Box, Night, State, at, make_box, night_of, risk_for, skip_reason, units_for
from runtime import load_state, save_state

NIGHT = date(2027, 1, 5)  # martes
HIGH, LOW = 155.20, 155.00
SPREAD = 0.004


def ny(hour, minute=0, night=NIGHT):
    return at(night, time(hour, minute))


class FakeBroker:
    """Precios guionizados. Dispara los stops como cTrader: compra con el ask, venta con el bid."""

    step = minimum = 1000

    def __init__(self, prices, now=None):
        self.prices = [Quote(when, bid, round(bid + (spread[0] if spread else SPREAD), 3))
                       for when, bid, *spread in prices]
        self.clock = now or ny(22, 45)
        self.quote, self.eurusd, self.money = None, 1.10, 1000.0
        self.open, self.resting, self.done, self.sent = [], {}, [], []
        self.pending, self.ids, self.fail = 0, 0, {}

    def now(self):
        return self.clock

    def wait(self, until):
        if self.pending:
            self.pending -= 1
            return "execution"
        if self.prices and self.prices[0].time < until:
            self.quote = self.prices.pop(0)
            self.clock = max(self.clock, self.quote.time)
            before = self.pending
            self._trigger()
            if self.pending > before:
                self.pending -= 1
                return "execution"
            return self.quote
        self.clock = max(self.clock, until)
        return None

    def _trigger(self):
        for position in list(self.open):
            price = self.quote.bid if position.side > 0 else self.quote.ask
            if position.stop is not None and position.side * (price - position.stop) <= 0:
                self._exit(position, price)
        for ident, (side, units, price, stop) in list(self.resting.items()):
            touch = self.quote.ask if side > 0 else self.quote.bid
            if side * (touch - price) >= 0:
                del self.resting[ident]
                self._fill(side, units, touch, stop, f"{price:.3f}")

    def _fill(self, side, units, price, stop, comment):
        self.ids += 1
        self.open.append(Position(self.ids, side, units, price, stop))
        self.done.append(Deal(self.ids, self.clock, side, units, price, comment, None))
        self.pending += 1

    def _exit(self, position, price):
        self.open.remove(position)
        gross = position.side * (price - position.entry) * position.units / (1.10 * price)
        self.money += gross
        self.done.append(Deal(position.id, self.clock, -position.side, position.units, price, "", self.money, gross))
        self.pending += 1

    def _maybe_fail(self, what):
        if self.fail.get(what):
            raise CTraderError(self.fail[what].pop(0))

    def bars(self, start, end):
        if start.astimezone(usdjpy.NEW_YORK).time() == time(23):  # tras la caja: lo ya ocurrido
            return [Bar(self.clock, self.after.high, self.after.low)] if hasattr(self, "after") else []
        wide = 0.0 if start == ny(19) else 0.05  # las noches anteriores miden 25 pips
        return [Bar(start + timedelta(minutes=5 * i), HIGH + wide, LOW) for i in range(48)]

    def balance(self):
        return self.money

    def positions(self):
        return list(self.open)

    def orders(self):
        return list(self.resting)

    def stop_order(self, side, units, price, stop, expires):
        self._maybe_fail("stop_order")
        self.ids += 1
        self.resting[self.ids] = (side, units, price, stop)
        self.sent.append(("stop", side, units, price, stop, expires))

    def market_order(self, side, units, price, stop):
        self.sent.append(("market", side, units, price, stop))
        self._fill(side, units, price + side * 0.003, stop + side * 0.003, f"{price:.3f}")  # stop relativo

    def set_stop(self, position, stop):
        self._maybe_fail("set_stop")
        self.open[self.open.index(position)] = replace(position, stop=stop)

    def cancel(self, order):
        self._maybe_fail("cancel")
        self.resting.pop(order)

    def close_position(self, position):
        self._exit(position, self.quote.bid if position.side > 0 else self.quote.ask)

    def deals(self, since):
        return [d for d in self.done if d.time >= since]


@pytest.fixture
def events(monkeypatch):
    seen = []
    monkeypatch.setattr(usdjpy, "emit", lambda event, /, level=20, **fields: seen.append((event, fields)))
    return seen


def play(broker, state=None, night=NIGHT):
    state, alerts = state or State(), []
    Night(broker, night, state, lambda s: None, alerts.append).run()
    assert state.done and not broker.open and not broker.resting
    return state, alerts


def trade(events):
    [fields] = [f for name, f in events if name == "trade.closed"]
    return fields


# --- Reglas ---

@pytest.mark.parametrize("moment,expected", [
    ("2027-01-06T03:50", NIGHT),  # 22:50 del martes en Nueva York
    ("2027-01-06T17:05", NIGHT),
    ("2027-01-06T03:40", None),  # todavía no hace falta conectar
    ("2027-01-06T22:30", None),
    ("2027-01-09T04:00", None),  # viernes por la noche
    ("2027-01-11T04:00", date(2027, 1, 10)),  # domingo
    ("2027-03-16T03:00", date(2027, 3, 15)),  # EE. UU. ya en horario de verano: 23:00
])
def test_night_of(moment, expected):
    assert night_of(datetime.fromisoformat(moment).replace(tzinfo=UTC)) == expected


def test_hours_follow_new_york():
    assert ny(23) == datetime(2027, 1, 6, 4, tzinfo=UTC) and ny(12) == datetime(2027, 1, 6, 17, tzinfo=UTC)
    assert at(date(2027, 7, 6), time(23)) == datetime(2027, 7, 7, 3, tzinfo=UTC)


def test_box_needs_30_buckets_of_5_minutes():
    bars = [Bar(ny(19) + timedelta(minutes=5 * i), 155 + i / 100, 154 - i / 100) for i in range(30)]
    assert make_box(bars[:29]) is None
    assert make_box(bars) == Box(155.29, 153.71)


@pytest.mark.parametrize("width,previous,reason", [
    (0.199, [0.2] * 20, ""),
    (0.2, [0.2] * 20, "caja_ancha"),
    (0.02, [0.2] * 20, ""),
    (0.019, [0.2] * 20, "caja_minima"),
    (0.1, [0.2] * 19, "historico_corto"),
    (0.1, [9.0] * 5 + [0.05] * 20, "caja_ancha"),  # solo cuentan las 20 últimas
])
def test_filter(width, previous, reason):
    assert skip_reason(Box(155 + width, 155.0), previous) == reason
    assert skip_reason(None, previous) == "sin_datos"


def test_size_and_brake():
    # 10 € de riesgo son 1.705 ¥ (170,5 ¥ por euro); con 20 pips caben 8.525 $, y la orden va de 1.000 en 1.000
    assert units_for(1000, 155.0, 154.8, 1.10, 0.01, 1000) == 8000
    assert units_for(1000, 155.0, 154.8, 1.10, 0.005, 1000) == 4000
    assert units_for(1000, 155.0, 154.99, 1.10, 0.01, 1000) == 33000  # 30 veces 1.100 $
    assert risk_for([-0.21] * 19) == 0.01 and risk_for([-0.2] * 20) == 0.01
    assert risk_for([-0.21] * 20) == 0.005 and risk_for([-9.0] + [0.1] * 20) == 0.01


# --- Noches enteras ---

def test_breakout_up_closes_at_noon_and_records_asked_and_filled(events):
    broker = FakeBroker([(ny(23, 1), 155.10), (ny(1), 155.198), (ny(9), 155.60), (ny(11, 59), 155.50)])
    state, alerts = play(broker)
    assert [(kind, side, price, stop) for kind, side, _, price, stop, _ in broker.sent] == [
        ("stop", 1, HIGH, LOW), ("stop", -1, LOW, HIGH)]
    assert broker.sent[0][5] == ny(3)
    result = trade(events)
    assert (result["how"], result["side"]) == ("hora", 1)
    assert (result["entry_asked"], result["entry_price"], result["entry_slippage_pips"]) == (155.2, 155.202, 0.2)
    assert (result["exit_asked"], result["exit_price"], result["exit_slippage_pips"]) == (155.5, 155.5, 0.0)
    assert result["r"] == pytest.approx((155.5 - 155.202) / 0.202, abs=1e-4)
    assert result["result_pct"] == pytest.approx((broker.money / 1000 - 1) * 100, abs=1e-4)
    assert state.results == [result["r"]] and not alerts


def test_breakout_down_stopped(events):
    play(FakeBroker([(ny(23, 1), 155.10), (ny(0, 30), 154.99), (ny(4), 155.21)]))
    result = trade(events)
    assert (result["how"], result["side"], result["entry_price"]) == ("stop", -1, 154.99)
    assert (result["exit_asked"], result["exit_price"], result["exit_slippage_pips"]) == (155.2, 155.214, 1.4)


def test_only_one_trade_per_night(events):
    broker = FakeBroker([(ny(23, 1), 155.10), (ny(23, 30), 155.21), (ny(23, 40), 154.98), (ny(1), 155.30)])
    play(broker)
    assert trade(events)["side"] == 1 and len(broker.done) == 2


def test_no_break(events):
    play(FakeBroker([(ny(23, 1), 155.10), (ny(2), 155.15), (ny(4), 156.0)]))  # rompe después de las 03:00
    assert events[-1][0] == "night.no_break"


def test_wide_box_sends_nothing(events, monkeypatch):
    monkeypatch.setattr(usdjpy, "previous_widths", lambda broker, night: [0.2] * 20)
    broker = FakeBroker([(ny(23, 1), 156.0)])
    play(broker)
    assert not broker.sent and events[-1][1]["reason"] == "caja_ancha"


def test_already_outside_enters_at_market_with_the_stop_on_the_box(events):
    broker = FakeBroker([(ny(23, 0) + timedelta(seconds=3), 155.25), (ny(5), 155.0)])
    play(broker)
    assert [order[0] for order in broker.sent] == ["market"]
    assert [f["stop"] for name, f in events if name == "position.stop_set"] == [LOW]
    result = trade(events)
    assert (result["entry_asked"], result["entry_slippage_pips"], result["exit_price"]) == (155.254, 0.3, 155.0)


def test_wide_spread_withdraws_the_orders_until_it_narrows(events):
    broker = FakeBroker([(ny(23, 1), 155.10), (ny(23, 2), 155.10, 0.031),
                         (ny(23, 2) + timedelta(seconds=9), 155.19, 0.02),
                         (ny(23, 3), 155.10, 0.03), (ny(1), 155.2), (ny(11), 155.3)])
    play(broker)
    assert [name for name, _ in events if name.startswith("order")] == [
        "order.sent", "order.sent", "order.withdrawn", "order.sent", "order.sent", "order.sent"]
    assert trade(events)["entry_time"] == ny(1).isoformat()


def test_order_rejected_because_the_price_just_crossed(events):
    broker = FakeBroker([(ny(23, 1), 155.19), (ny(23, 1) + timedelta(seconds=1), 155.21), (ny(11), 155.3)])
    broker.fail["stop_order"] = ["TRADING_BAD_STOPS"]
    play(broker)
    assert trade(events)["entry_asked"] == 155.214


def test_both_orders_fill_and_the_second_is_closed(events):
    broker = FakeBroker([(ny(23, 1), 155.10), (ny(1), 155.21), (ny(11), 155.4)])
    original = broker.cancel

    def late_cancel(order):  # la venta entra justo antes de cancelarla
        side, units, price, stop = broker.resting.pop(order)
        broker._fill(side, units, price, stop, f"{price:.3f}")
        broker.cancel = original
        raise CTraderError("ORDER_NOT_FOUND")

    broker.cancel = late_cancel
    _, alerts = play(broker)
    assert trade(events)["side"] == 1 and len(alerts) == 1


def test_position_is_closed_if_it_cannot_be_protected(events):
    broker = FakeBroker([(ny(23, 0) + timedelta(seconds=3), 155.25), (ny(5), 155.3)])
    broker.fail["set_stop"] = ["TRADING_BAD_STOPS"]
    broker.market_order = lambda side, units, price, stop: broker._fill(side, units, price, None, f"{price:.3f}")
    _, alerts = play(broker)
    assert "sin poder poner el stop" in alerts[0] and trade(events)["exit_time"] < ny(1).isoformat()


# --- Reinicios ---

def test_restart_with_an_open_position_keeps_its_box_and_closes_it(events):
    broker = FakeBroker([(ny(9), 155.4)], now=ny(8))
    broker.open = [Position(1, 1, 8000, 155.202, LOW)]
    broker.done = [Deal(1, ny(1), 1, 8000, 155.202, "155.200", None)]
    play(broker, State(night=NIGHT.isoformat(), done=False, high=HIGH, low=LOW, start_balance=1000.0))
    assert trade(events)["exit_price"] == 155.4 and not broker.sent


def test_restart_after_the_stop_records_the_trade(events):
    broker = FakeBroker([], now=ny(8))
    broker.done = [Deal(1, ny(1), 1, 8000, 155.202, "155.200", None),
                   Deal(1, ny(2), -1, 8000, 154.998, "", 990.0, -9.5, 0.1, -0.6)]
    broker.money = 990.0
    play(broker, State(night=NIGHT.isoformat(), done=False, high=HIGH, low=LOW, start_balance=1000.0))
    assert (trade(events)["how"], trade(events)["profit"]) == ("stop", -10.0)


def test_losses_of_the_other_bots_are_not_its_own(events):
    broker = FakeBroker([], now=ny(12))
    broker.done = [Deal(9, ny(23, 1), 1, 5000, 154.0, "", 980.0, -20.0),  # cierre de otra noche
                   Deal(1, ny(1), 1, 8000, 155.202, "155.200", None),
                   Deal(2, ny(1), -1, 8000, 154.998, "155.000", None),  # entraron las dos órdenes
                   Deal(2, ny(1), 1, 8000, 155.1, "", 996.0, -3.5, 0.0, -0.5),
                   Deal(1, ny(12), -1, 8000, 155.4, "", 997.0, 9.0, 0.2, -0.7)]  # gotobi ha perdido 7,5 € a la vez
    broker.money = 990.0
    play(broker, State(night=NIGHT.isoformat(), done=False, high=HIGH, low=LOW, start_balance=1000.0))
    assert (trade(events)["profit"], trade(events)["result_pct"]) == (4.5, 0.45)


def test_trade_is_recorded_without_the_asked_price(events):
    broker = FakeBroker([], now=ny(8))
    broker.done = [Deal(1, ny(1), 1, 8000, 155.202, "", None), Deal(1, ny(2), -1, 8000, 154.998, "", 990.0)]
    play(broker, State(night=NIGHT.isoformat(), done=False, high=HIGH, low=LOW, start_balance=1000.0))
    assert trade(events)["entry_asked"] is None and trade(events)["entry_slippage_pips"] is None


def test_restart_with_resting_orders_does_not_repeat_them(events):
    broker = FakeBroker([(ny(1), 155.21), (ny(11), 155.3)], now=ny(0))
    broker.resting = {1: (1, 8000, HIGH, LOW), 2: (-1, 8000, LOW, HIGH)}
    broker.ids = 2
    play(broker, State(night=NIGHT.isoformat(), done=False, high=HIGH, low=LOW, start_balance=1000.0))
    assert not broker.sent and trade(events)["side"] == 1


@pytest.mark.parametrize("now,high,reason", [((0, 30), 155.21, "ruptura_perdida"), ((3, 30), 155.1, "tarde")])
def test_late_start_does_not_chase_a_missed_breakout(events, now, high, reason):
    broker = FakeBroker([(ny(4), 155.3)], now=ny(*now))
    broker.after = Bar(ny(23, 30), high, 155.05)
    play(broker)
    assert not broker.sent and events[-1][1]["reason"] == reason


def test_restart_without_orders_does_not_chase_a_missed_breakout(events):
    broker = FakeBroker([(ny(1), 155.3)], now=ny(0, 30))
    broker.after = Bar(ny(23, 30), 155.21, 155.05)
    play(broker, State(night=NIGHT.isoformat(), done=False, high=HIGH, low=LOW, start_balance=1000.0))
    assert not broker.sent and events[-1][1]["reason"] == "ruptura_perdida"


def test_late_start_without_a_breakout_trades(events):
    broker = FakeBroker([(ny(1), 155.1), (ny(2), 155.21), (ny(11), 155.3)], now=ny(0, 30))
    broker.after = Bar(ny(23, 30), 155.15, 155.05)
    play(broker)
    assert trade(events)["side"] == 1


def test_leftover_from_another_night_is_closed(events):
    broker = FakeBroker([(ny(23, 1), 155.1)])
    broker.quote = Quote(ny(22, 45), 155.1, 155.104)
    broker.open = [Position(1, 1, 8000, 155.0, 154.0)]
    _, alerts = play(broker)
    assert "otra noche" in alerts[0] and events[-1][0] == "night.no_break"


def test_state_survives_a_restart(tmp_path):
    path = tmp_path / "estado.json"
    assert load_state(State, path) == State()
    state = State(night="2027-01-05", done=False, high=HIGH, results=[0.5])
    save_state(state, path)
    assert load_state(State, path) == state


@pytest.mark.parametrize("now,state", [
    ("2027-01-06T22:30", State()), ("2027-01-06T04:00", State(night="2027-01-05", done=True))])
def test_nothing_to_do_does_not_connect(tmp_path, monkeypatch, now, state):
    monkeypatch.setattr(usdjpy, "LOG_DIR", tmp_path)
    save_state(state, tmp_path / "estado.json")
    moment = datetime.fromisoformat(now).replace(tzinfo=UTC)
    monkeypatch.setattr(usdjpy, "datetime", type("Clock", (datetime,), {"now": staticmethod(lambda tz: moment)}))
    monkeypatch.setattr(usdjpy, "connect", lambda: pytest.fail("no debería conectar"))
    assert usdjpy.main([]) == 0


@pytest.fixture
def process(tmp_path, monkeypatch, events):
    """`main` con reloj falso: conecta con lo que haya en `answers`, un error o un bróker."""
    class Process:
        now, answers, notices, connections = ny(22, 50), [], [], 0

        def connect(self):
            self.connections += 1
            answer = self.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return self, answer

        def close(self):
            pass

        def sleep(self, seconds):
            self.now += timedelta(seconds=seconds)

    process = Process()
    monkeypatch.setattr(usdjpy, "LOG_DIR", tmp_path)
    monkeypatch.setattr(usdjpy, "setup_logging", lambda *args: None)
    monkeypatch.setattr(usdjpy, "connect", process.connect)
    monkeypatch.setattr(runtime, "notify", process.notices.append)
    monkeypatch.setattr(usdjpy.clock, "sleep", process.sleep)
    monkeypatch.setattr(usdjpy, "datetime", type("Clock", (datetime,), {"now": staticmethod(lambda tz: process.now)}))
    return process


def test_a_rejection_is_retried_in_seconds_and_the_night_goes_on(process, events):
    broker = FakeBroker([(ny(23, 1), 155.1), (ny(1), 155.21), (ny(11), 155.3)])
    broker.quote = Quote(ny(11), 155.3, 155.304)
    failed = FakeBroker([])
    failed.balance = lambda: (_ for _ in ()).throw(CTraderError("SERVER_BUSY"))
    process.answers = [CTraderError("SERVER_BUSY"), ConnectionError(), failed, broker]
    assert usdjpy.main([]) == 0 and process.now == ny(22, 51)
    assert trade(events)["side"] == 1 and not process.notices


def test_a_rejection_that_persists_alerts_once_and_is_left_to_cron(process, events):
    for _ in range(2):
        process.answers = [CTraderError("NO")] * 15
        assert usdjpy.main([]) == 1 and not process.answers
    assert process.connections == 30 and len(process.notices) == 1 and "ha fallado" in process.notices[0]
    assert events[-1][0] == "run.failed"
