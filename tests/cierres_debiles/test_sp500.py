"""Cierres débiles del S&P 500: reglas, y sesiones enteras contra un bróker falso."""

import json
from datetime import UTC, date, datetime, timedelta

import pytest

import runtime
from brokers.ctrader import Bar, CTraderError, Deal, NotReadyError, Position, Quote
from cierres_debiles import sp500
from cierres_debiles.sp500 import Day, State, range_position, session_now, session_of, units_for
from demo_guard import NotDemoAccountError
from runtime import load_state, save_state

SESSION = session_of(date(2027, 1, 6))  # miércoles
assert SESSION is not None
HIGH, LOW = 7700.0, 7600.0
SPREAD = 0.6
WEAK, STRONG, MIDDLE = 7610.0, 7660.0, 7630.0


def utc(text):
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


class FakeBroker:
    """Un precio fijo que se renueva cada segundo, y órdenes a mercado que se ejecutan 0,2 puntos peor."""

    step = minimum = 10

    def __init__(self, bid, held=False, now=None):
        self.bid, self.clock = bid, now or SESSION.check - timedelta(minutes=1)
        self.quote, self.eurusd, self.money = None, 1.10, 1000.0
        self.open = [Position(1, 1, 10, 7650.0, None, swap=-0.4)] if held else []
        self.done, self.sent = [], []
        self.minutes, self.pending, self.ids = 385, 0, 1
        self.stale = self.lost_fill = self.crash_after_order = False

    def now(self):
        return self.clock

    def wait(self, until):
        if self.pending:
            self.pending -= 1
            return "execution"
        if self.stale or self.clock + timedelta(seconds=1) >= until:
            self.clock = max(self.clock, until)
            return None
        self.clock += timedelta(seconds=1)
        self.quote = Quote(self.clock, self.bid, self.bid + SPREAD)
        return self.quote

    def bars(self, start, end):
        assert (start, end) == (SESSION.start, SESSION.check)
        return [Bar(start + timedelta(minutes=i), HIGH, LOW) for i in range(self.minutes)]

    def balance(self):
        return self.money

    def positions(self):
        return list(self.open)

    def market_order(self, side, units, price, stop):
        self.sent.append(("buy", side, units, price, stop))
        if self.lost_fill:
            return
        self.ids += 1
        self.open.append(Position(self.ids, side, units, price + 0.2, None))
        self.done.append(Deal(self.ids, self.clock, side, units, price + 0.2, "", None))
        self._executed()

    def close_position(self, position):
        self.sent.append(("sell", position.units))
        self.open.remove(position)
        price = self.quote.bid - 0.2
        gross = (price - position.entry) * position.units / 100 / self.eurusd
        self.money += gross + position.swap
        self.done.append(Deal(position.id, self.clock, -1, position.units, price, "", self.money, gross,
                              position.swap, 0.0))
        self._executed()

    def _executed(self):
        self.pending += 1
        if self.crash_after_order:
            self.crash_after_order = False
            raise ConnectionError

    def deals(self, since):
        return [deal for deal in self.done if deal.time >= since]


@pytest.fixture
def events(monkeypatch):
    seen = []
    monkeypatch.setattr(sp500, "emit", lambda event, /, level=20, **fields: seen.append((event, fields)))
    return seen


def play(broker, state=None):
    state, alerts = state or State(day="2027-01-06", done=False), []
    Day(broker, SESSION, state, lambda s: None, alerts.append).run()
    assert state.done
    return state, alerts


def only(events, wanted):
    [fields] = [fields for name, fields in events if name == wanted]
    return fields


# --- Reglas ---

@pytest.mark.parametrize("moment,day", [
    ("2027-01-06T20:39", None), ("2027-01-06T20:40", date(2027, 1, 6)), ("2027-01-06T20:59", date(2027, 1, 6)),
    ("2027-01-06T21:00", None),
    ("2027-07-07T19:45", date(2027, 7, 7)),  # horario de verano
    ("2027-11-26T17:45", date(2027, 11, 26)), ("2027-11-26T20:45", None),  # cierra a las 13:00
    ("2027-01-18T20:45", None), ("2027-01-09T20:45", None),  # festivo y sábado
])
def test_session_now(moment, day):
    session = session_now(utc(moment))
    assert (session and session.day) == day


def test_session_hours():
    assert (SESSION.start, SESSION.check, SESSION.close) == (
        utc("2027-01-06T14:30"), utc("2027-01-06T20:55"), utc("2027-01-06T21:00"))
    assert session_of(date(2027, 11, 26)).check == utc("2027-11-26T17:55")


def test_range_position():
    bars = [Bar(SESSION.start, 110.0, 100.0), Bar(SESSION.start, 105.0, 90.0)]
    assert range_position(bars, 95.0) == 0.25
    assert (range_position(bars, 80.0), range_position(bars, 120.0)) == (0.0, 1.0)  # el precio también cuenta
    assert range_position([Bar(SESSION.start, 100.0, 100.0)], 100.0) == 0.5


def test_size():
    assert units_for(1000, 7600, 1.10, 10) == 10  # 14,5 centésimas, hacia abajo
    assert units_for(690, 7600, 1.10, 10) == 0
    assert units_for(1382, 7600, 1.10, 10) == 20


@pytest.mark.parametrize("bid,held,action", [
    (7619.99, False, "buy"), (7620.0, False, "none"),  # 0,20 justo no compra
    (7650.01, True, "sell"), (7650.0, True, "none"),  # 0,5 justo no vende
    (WEAK, True, "none"), (STRONG, False, "none"),
])
def test_thresholds_are_strict(events, bid, held, action):
    broker = FakeBroker(bid, held)
    play(broker)
    assert only(events, "session.checked")["action"] == action
    assert [order[0] for order in broker.sent] == ([] if action == "none" else [action])


# --- Sesiones enteras ---

def test_buys_at_market_without_a_stop_after_the_check(events):
    broker = FakeBroker(WEAK)
    state, alerts = play(broker)
    assert broker.sent == [("buy", 1, 10, 7610.6, None)]
    assert broker.done[0].time >= SESSION.check
    assert only(events, "trade.opened")["entry_slippage"] == 0.2
    assert (state.position, state.entry_asked, state.entry_price) == (2, 7610.6, 7610.8)
    assert (state.entry_balance, state.entry_eurusd) == (1000.0, 1.10) and not alerts


def test_sells_and_records_its_own_result(events):
    broker = FakeBroker(STRONG, held=True)
    state, alerts = play(broker, State(day="2027-01-06", done=False, position=1, entry_asked=7649.8, entry_mid=7649.5,
                                       entry_price=7650.0, entry_balance=1000.0, entry_eurusd=1.10))
    result = only(events, "trade.closed")
    gross = (7659.8 - 7650) * 0.1 / 1.10
    assert (result["exit_asked"], result["exit_price"], result["exit_slippage"]) == (7660.0, 7659.8, 0.2)
    assert result["how"] == "signal"
    assert (result["gross"], result["swap"], result["profit"]) == (round(gross, 2), -0.4, round(gross - 0.4, 2))
    assert result["result_pct"] == pytest.approx((gross - 0.4) / 10, abs=1e-4)
    assert result["result_1x_pct"] == pytest.approx((gross - 0.4) / (0.1 * 7649.8 / 1.10) * 100, abs=1e-4)
    assert result["order_cost_pct"] == pytest.approx((0.5 / 7649.5 + 0.5 / 7660.3) / 2 * 100, abs=1e-4)
    assert state == State(day="2027-01-06") and not broker.open and not alerts


def test_sale_without_entry_data_is_recorded(events):
    play(FakeBroker(STRONG, held=True))
    result = only(events, "trade.closed")
    assert (result["result_pct"], result["result_1x_pct"], result["order_cost_pct"]) == (None, None, None)
    assert result["entry_price"] == 7650.0 and result["profit"] is not None


@pytest.mark.parametrize("bid,held,kind", [(WEAK, False, "buy"), (STRONG, True, "sell")])
def test_restart_after_an_order_does_not_repeat_it(events, bid, held, kind):
    broker, state = FakeBroker(bid, held), State(day="2027-01-06", done=False, position=1 if held else None)
    broker.crash_after_order = True
    with pytest.raises(ConnectionError):
        play(broker, state)
    assert not state.done
    play(broker, state)
    assert [order[0] for order in broker.sent] == [kind]
    assert len([name for name, _ in events if name == "trade.closed"]) == (kind == "sell")
    if kind == "sell":
        assert only(events, "trade.closed")["exit_asked"] == STRONG and state.position is None
    else:
        assert state.position == 2


def test_does_not_sell_on_the_day_of_the_purchase(events):
    broker = FakeBroker(WEAK)
    state, _ = play(broker)
    broker.bid, state.done = STRONG, False
    play(broker, state)
    assert [order[0] for order in broker.sent] == ["buy"] and state.entry_asked == 7610.6


def test_half_done_sale_is_finished(events):
    broker = FakeBroker(STRONG, held=True)
    broker.done = [Deal(1, SESSION.check, -1, 10, 7659.0, "", 1000.5, 0.5, 0.0, 0.0)]  # quedan otras 10 centésimas
    broker.clock = SESSION.check + timedelta(minutes=1)
    broker.wait(SESSION.close)
    play(broker, State(day="2027-01-06", done=False, position=1, exit_asked=STRONG))
    result = only(events, "trade.closed")
    assert result["units"] == 20 and result["exit_price"] == pytest.approx((7659.0 + 7659.8) / 2) and not broker.open


@pytest.mark.parametrize("bid,sells", [(STRONG, True), (MIDDLE, False)])
def test_sale_that_never_went_out_is_decided_again(events, bid, sells):
    broker = FakeBroker(bid, held=True)
    state, alerts = play(broker, State(day="2027-01-06", done=False, position=1, exit_asked=7655.0))
    assert broker.sent == ([("sell", 10)] if sells else []) and not alerts
    assert (state.position, state.exit_asked) == ((None, None) if sells else (1, None))


@pytest.mark.parametrize("bid,buys", [(WEAK, True), (MIDDLE, False)])
@pytest.mark.parametrize("closed", [SESSION.start - timedelta(hours=8), SESSION.start + timedelta(hours=1)])
def test_position_closed_by_the_broker_is_recorded(events, closed, bid, buys):
    broker = FakeBroker(bid)
    broker.done = [Deal(7, closed, -1, 10, 1.0, "", 1.0, 1.0),  # de otra operación: no cuenta
                   Deal(1, closed, -1, 10, 7000.0, "", 940.0, -59.0, -1.0, 0.0)]
    state, alerts = play(broker, State(day="2027-01-06", done=False, position=1, entry_asked=7650.0,
                                       entry_price=7650.0, entry_mid=7649.7, entry_balance=1000.0, entry_eurusd=1.1))
    result = only(events, "trade.closed")
    assert (result["how"], result["units"], result["profit"], result["result_pct"]) == ("broker", 10, -60.0, -6.0)
    assert result["exit_asked"] is result["order_cost_pct"] is None
    assert len(alerts) == 1 and "sin que yo la vendiera" in alerts[0] and only(events, "position.vanished")
    assert [order[0] for order in broker.sent] == ["buy"] * buys
    assert state.entry_asked == (7610.6 if buys else None) and state.position == (2 if buys else None)


@pytest.mark.parametrize("minutes,trades", [(346, False), (347, True)])
def test_needs_90_percent_of_the_minutes(events, minutes, trades):
    broker = FakeBroker(WEAK)
    broker.minutes = minutes
    if trades:
        play(broker)
    else:
        with pytest.raises(NotReadyError, match="346 de 385"):
            play(broker)
    assert bool(broker.sent) == trades


def test_old_price_does_not_trade(events):
    broker = FakeBroker(WEAK)
    broker.stale = True
    broker.quote = Quote(SESSION.check - timedelta(minutes=2), WEAK, WEAK + SPREAD)
    with pytest.raises(NotReadyError, match="sin precio"):
        play(broker)
    assert not broker.sent


def test_unconfirmed_purchase_is_an_error(events):
    broker, state = FakeBroker(WEAK), State(day="2027-01-06", done=False)
    broker.lost_fill = True
    with pytest.raises(NotReadyError, match="la compra no consta"):
        play(broker, state)
    assert not state.done and state.position is None


def test_balance_too_small(events):
    broker = FakeBroker(WEAK)
    broker.money = 690.0
    _, alerts = play(broker)
    assert not broker.sent and "no llega al tamaño mínimo" in alerts[0]
    assert only(events, "order.too_small")["units"] == 0


def test_close_that_cannot_be_found_alerts(events):
    state, alerts = play(FakeBroker(MIDDLE), State(day="2027-01-06", done=False, position=1, entry_asked=7650.0))
    assert len(alerts) == 2 and "falta en el registro" in alerts[1]
    assert only(events, "trade.unexplained")["position"] == 1 and state == State(day="2027-01-06")


# --- El proceso ---

@pytest.fixture
def process(tmp_path, monkeypatch, events):
    """`run_day` y `main` con reloj falso: esperar entre reintentos adelanta la hora."""
    class Process:
        now, broker, connections = SESSION.close - timedelta(minutes=10), None, 0
        path = tmp_path / "estado.json"

        def connect(self):
            self.connections += 1
            if self.errors:
                raise self.errors.pop(0)
            return self, self.broker

        def close(self):
            pass

        def sleep(self, seconds):
            self.now += timedelta(seconds=seconds)

        def state(self):
            return json.loads(self.path.read_text())

    process = Process()
    process.errors, process.notices = [], []
    monkeypatch.setattr(sp500, "LOG_DIR", tmp_path)
    monkeypatch.setattr(sp500, "setup_logging", lambda *args: None)
    monkeypatch.setattr(sp500, "connect", process.connect)
    monkeypatch.setattr(runtime, "notify", process.notices.append)
    monkeypatch.setattr(sp500.clock, "sleep", process.sleep)
    monkeypatch.setattr(sp500, "datetime", type("Clock", (datetime,), {"now": staticmethod(lambda tz: process.now)}))
    return process


def test_lost_connections_are_retried(process, events):
    process.broker = FakeBroker(WEAK)
    process.errors = [ConnectionError(), CTraderError("SERVER_BUSY"), TimeoutError()]
    assert sp500.main([]) == 0
    assert [f["reason"] for name, f in events if name == "run.retry"] == [
        "ConnectionError", "SERVER_BUSY", "TimeoutError"]
    assert process.state()["done"] and process.state()["position"] == 2 and not process.notices


def test_unfinished_day_alerts_once(process, events):
    process.errors = [ConnectionError() for _ in range(100)]
    assert sp500.main([]) == 1
    assert process.connections == 30  # diez minutos, cada 20 segundos
    assert events[-1][0] == "run.interrupted" and not process.state()["done"]
    process.now = SESSION.close - timedelta(minutes=1)
    assert sp500.main([]) == 1
    [notice] = process.notices
    assert "no se ha completado (ConnectionError)" in notice


def test_not_a_demo_account_stops_without_retrying(process, events):
    process.errors = [NotDemoAccountError("real")]
    assert sp500.main([]) == 78
    assert process.connections == 1 and "no opero" in process.notices[0]


def test_unexpected_failure_alerts_once(process, events):
    for _ in range(2):
        process.errors = [KeyError("US500")]
        assert sp500.main([]) == 1
    assert len(process.notices) == 1 and "KeyError" in process.notices[0]


@pytest.mark.parametrize("last,missed", [("2027-01-05", False), ("2027-01-04", True), ("", False)])
def test_missed_sessions_alert(process, events, last, missed):
    save_state(State(day=last), process.path)
    process.broker = FakeBroker(MIDDLE)
    assert sp500.main([]) == 0
    assert ("session.missed" in [name for name, _ in events]) == missed == bool(process.notices)


@pytest.mark.parametrize("now,state", [
    (SESSION.check, State(day="2027-01-06", done=True)), (SESSION.close, State()),
    (SESSION.start, State()), (utc("2027-01-18T20:55"), State())])
def test_nothing_to_do_does_not_connect(process, now, state):
    save_state(state, process.path)
    process.now = now
    assert sp500.main([]) == 0 and process.connections == 0


def test_state_survives_a_restart(tmp_path):
    path = tmp_path / "estado.json"
    assert load_state(State, path) == State()
    state = State(day="2027-01-06", done=False, position=1, entry_asked=7610.6)
    save_state(state, path)
    assert load_state(State, path) == state
