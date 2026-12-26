"""Gotobi en EUR/JPY: reglas, y compras y ventas enteras contra un bróker falso."""

import json
from datetime import UTC, date, datetime, timedelta

import pytest

import runtime
from brokers.ctrader import CTraderError, Deal, NotReadyError, Position, Quote
from demo_guard import NotDemoAccountError
from gotobi import eurjpy
from gotobi.eurjpy import State, Trade, entry_time, exit_time, last_due, task_now, units_for
from runtime import load_state, save_state

DAY = date(2027, 1, 5)  # martes
ENTRY, EXIT = entry_time(DAY), exit_time(DAY)
BID, SPREAD = 184.000, 0.004
ASK = 184.004
FILL = 184.006  # la compra se ejecuta 0,2 pips peor


def utc(text):
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def pending(**fields):
    return State(day="2027-01-05", entered=False, **fields)


def holding(**fields):
    return State(**{"day": "2027-01-05", "open": True, "position": 2, "units": 3000, "entry_asked": ASK,
                    "entry_price": FILL} | fields)


class FakeBroker:
    """Un precio fijo que se renueva cada segundo, y órdenes a mercado que se ejecutan 0,2 pips peor."""

    step = minimum = 1000

    def __init__(self, now=None, held=False):
        self.bid, self.spread, self.clock, self.quote = BID, SPREAD, now or ENTRY - timedelta(minutes=5), None
        self.open, self.done, self.sent = [], [], []
        self.pending, self.ids = 0, 1
        self.stale = self.lost_fill = self.crash_after_order = self.no_stop = False
        self.stop_error = self.close_error = self.order_error = None
        if held:
            self.market_order(1, 3000, ASK, ASK - 0.6)
            self.done = [Deal(2, ENTRY, 1, 3000, FILL, "", None)]
            self.sent, self.pending = [], 0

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
        self.quote = Quote(self.clock, self.bid, round(self.bid + self.spread, 3))
        return self.quote

    def positions(self):
        return list(self.open)

    def market_order(self, side, units, price, stop):
        if self.order_error:
            raise self.order_error
        self.sent.append(("buy", side, units, price, round(stop, 3)))
        if self.lost_fill:
            return
        self.ids += 1
        fill = round(price + 0.002, 3)
        self.open.append(Position(self.ids, side, units, fill, None if self.no_stop else round(fill - 0.6, 3)))
        self.done.append(Deal(self.ids, self.clock, side, units, fill, "", None))
        self._executed()

    def set_stop(self, position, stop):
        if self.stop_error:
            raise self.stop_error
        self.sent.append(("stop", position.id, stop))

    def close_position(self, position):
        if self.close_error:
            raise self.close_error
        self.sent.append(("sell", position.id))
        self.filled_exit(position, self.bid - 0.002)
        self._executed()

    def filled_exit(self, position, price):
        self.open.remove(position)
        gross = (price - position.entry) * position.units / price
        self.done.append(Deal(position.id, self.clock, -1, position.units, price, "", 999.0, gross, 0.05, -0.16))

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
    monkeypatch.setattr(eurjpy, "emit", lambda event, /, level=20, **fields: seen.append((event, fields)))
    return seen


def play(broker, task, state):
    alerts = []
    Trade(broker, DAY, state, lambda s: None, alerts.append).run(task)
    return state, alerts


def only(events, wanted):
    [fields] = [fields for name, fields in events if name == wanted]
    return fields


# --- Reglas ---

def test_times():
    assert (ENTRY, EXIT) == (utc("2027-01-04T15:55"), utc("2027-01-05T00:55"))


@pytest.mark.parametrize("moment,task", [
    ("2027-01-04T15:44", None), ("2027-01-04T15:45", "enter"), ("2027-01-04T16:09", "enter"),
    ("2027-01-04T16:10", None), ("2027-01-05T15:55", None),
    ("2027-07-14T15:55", "enter"),  # en verano, a la misma hora UTC
    ("2027-01-22T15:55", None), ("2027-01-24T15:55", None),  # el gotobi del 25 es lunes
    ("2027-01-28T15:55", "enter"),  # el 30 es sábado: vale el viernes 29
])
def test_when_to_buy(moment, task):
    found = task_now(utc(moment), State())
    assert (found and found[0]) == task
    if found:
        assert found[1] == utc(moment).date() + timedelta(days=1)


@pytest.mark.parametrize("moment,entered,task", [
    ("2027-01-04T16:05", True, None), ("2027-01-04T16:05", False, "enter"),  # cortado tras enviar la compra
    ("2027-01-05T00:44", True, None), ("2027-01-05T00:45", True, "exit"),
    ("2027-01-07T15:55", True, "exit"),  # vender lo atrasado va antes que comprar
])
def test_an_open_position_decides_what_to_do(moment, entered, task):
    found = task_now(utc(moment), State(day="2027-01-05", open=True, entered=entered))
    assert found == (task and (task, DAY))


def test_handled_day_is_not_repeated():
    assert task_now(ENTRY, State(day="2027-01-05")) is None
    assert task_now(ENTRY, pending()) == ("enter", DAY)


def test_last_due():
    assert last_due(utc("2027-01-04T16:09")) == date(2026, 12, 30)
    assert last_due(utc("2027-01-04T16:10")) == DAY == last_due(utc("2027-01-07T10:00"))


def test_size_risks_one_percent_of_its_own_capital():
    assert units_for(1000, 184.0, 1000) == 3000  # 3.066 €, hacia abajo
    assert units_for(1400, 184.0, 1000) == 4000
    assert units_for(300, 184.0, 1000) == 0


# --- Compra ---

def test_buys_at_the_time_with_its_stop(events):
    broker = FakeBroker()
    state, alerts = play(broker, "enter", pending())
    assert broker.sent == [("buy", 1, 3000, ASK, 183.404)]
    assert abs(broker.done[0].time - ENTRY) <= timedelta(seconds=1)
    assert only(events, "trade.opened")["entry_slippage_pips"] == 0.2
    assert state == holding() and not alerts


def test_wide_spread_waits(events):
    broker = FakeBroker()
    broker.spread = 0.031
    real_wait = broker.wait

    def wait(until):
        if broker.clock >= ENTRY + timedelta(minutes=3):
            broker.spread = 0.030  # justo 3 pips sí vale
        return real_wait(until)

    broker.wait = wait
    play(broker, "enter", pending())
    assert broker.done[0].time - ENTRY >= timedelta(minutes=3)


def test_wide_spread_until_the_end_skips_it(events):
    broker = FakeBroker()
    broker.spread = 0.05
    state, _ = play(broker, "enter", pending())
    assert not broker.sent and state == State(day="2027-01-05")
    assert only(events, "gotobi.skipped")["reason"] == "horquilla"


def test_old_price_does_not_trade(events):
    broker = FakeBroker()
    broker.stale, broker.quote = True, Quote(ENTRY - timedelta(minutes=2), BID, ASK)
    with pytest.raises(NotReadyError, match="sin precio"):
        play(broker, "enter", pending())
    assert not broker.sent


def test_capital_too_small(events):
    broker = FakeBroker()
    state, alerts = play(broker, "enter", pending(capital=300.0))
    assert not broker.sent and not state.open and state.entered and "no llega al tamaño mínimo" in alerts[0]


def test_restart_after_buying_does_not_buy_again(events):
    broker, state = FakeBroker(), pending()
    broker.crash_after_order = True
    with pytest.raises(ConnectionError):
        play(broker, "enter", state)
    assert state.open and not state.entered
    play(broker, "enter", state)
    assert [order[0] for order in broker.sent] == ["buy"] and state == holding()


def test_purchase_dated_by_a_slow_broker_clock_is_found(events):
    broker = FakeBroker(ENTRY + timedelta(minutes=2), held=True)
    broker.done = [Deal(2, ENTRY - timedelta(seconds=5), 1, 3000, FILL, "", None)]
    play(broker, "enter", pending(open=True, entry_asked=ASK))
    assert not broker.sent


def test_unconfirmed_purchase_is_an_error(events):
    broker, state = FakeBroker(), pending()
    broker.lost_fill = True
    with pytest.raises(NotReadyError, match="la compra no consta"):
        play(broker, "enter", state)
    assert state.open and not state.entered  # a la hora de vender se comprueba si entró


def test_missing_stop_is_set_or_the_position_closed(events):
    broker = FakeBroker()
    broker.no_stop = True
    play(broker, "enter", pending())
    assert broker.sent[1] == ("stop", 2, 183.406)
    broker = FakeBroker()
    broker.no_stop, broker.stop_error = True, CTraderError("TRADING_BAD_STOPS")
    state, alerts = play(broker, "enter", pending())
    assert broker.sent[-1] == ("sell", 2) and not broker.open and "sin poder poner el stop" in alerts[0]
    assert state.open  # la venta se apunta a su hora


def test_unexpected_position_is_closed(events):
    broker = FakeBroker()
    real_order = broker.market_order

    def twice(*order):
        real_order(*order)
        real_order(*order)

    broker.market_order = twice
    state, alerts = play(broker, "enter", pending())
    assert [p.id for p in broker.open] == [2] == [state.position] and "otra posición" in alerts[0]


# --- Venta ---

def test_sells_and_records_its_own_result(events):
    broker = FakeBroker(EXIT - timedelta(minutes=5), held=True)
    broker.bid = 184.300
    state, alerts = play(broker, "exit", holding(capital=1100.0))
    result = only(events, "trade.closed")
    profit = (184.298 - FILL) * 3000 / 184.298 + 0.05 - 0.16
    assert broker.done[-1].time >= EXIT and result["how"] == "hora"
    assert (result["exit_asked"], result["exit_price"], result["exit_slippage_pips"]) == (184.3, 184.298, 0.2)
    assert (result["swap"], result["commission"], result["profit"]) == (0.05, -0.16, round(profit, 2))
    assert result["result_pct"] == pytest.approx(profit / 11, abs=1e-4)
    assert result["r"] == pytest.approx((184.298 - FILL) / 0.6, abs=1e-4)
    # El saldo de la cuenta, 999, no cuenta: también lo mueven los otros bots.
    assert state == State(day="2027-01-05", capital=round(1100 + profit, 2)) and not alerts


@pytest.mark.parametrize("price,how,alerted", [(183.404, "stop", 0), (183.0, "stop", 0), (183.7, "broker", 1)])
def test_position_closed_before_time(events, price, how, alerted):
    broker = FakeBroker(EXIT - timedelta(hours=3), held=True)
    broker.filled_exit(broker.open[0], price)
    state, alerts = play(broker, "exit", holding())
    result = only(events, "trade.closed")
    assert result["how"] == how and len(alerts) == alerted and not broker.sent
    assert result["exit_slippage_pips"] == {183.404: 0.2, 183.0: 40.6}.get(price)
    assert not state.open and state.capital < 1000


def test_restart_after_selling_still_records_it(events):
    broker, state = FakeBroker(EXIT, held=True), holding()
    broker.crash_after_order = True
    broker.wait(EXIT + timedelta(seconds=5))
    with pytest.raises(ConnectionError):
        play(broker, "exit", state)
    play(broker, "exit", state)
    assert broker.sent == [("sell", 2)] and only(events, "trade.closed")["how"] == "hora"


def test_purchase_never_seen_is_sold_and_recorded(events):
    broker = FakeBroker(EXIT, held=True)
    state, _ = play(broker, "exit", State(day="2027-01-05", open=True, entered=False, entry_asked=ASK))
    assert only(events, "trade.closed")["entry_price"] == FILL and state.entered and not state.open


def test_rejected_purchase_leaves_nothing_to_sell(events):
    broker, state = FakeBroker(), pending()
    broker.order_error = CTraderError("NOT_ENOUGH_MONEY")
    with pytest.raises(CTraderError):
        play(broker, "enter", state)
    broker.clock = EXIT
    state, alerts = play(broker, "exit", state)
    assert only(events, "gotobi.not_bought") and not alerts and state == State(day="2027-01-05")


def test_late_sale_alerts(events):
    _, alerts = play(FakeBroker(EXIT + timedelta(hours=2), held=True), "exit", holding())
    assert "más tarde" in alerts[0] and only(events, "trade.closed")["how"] == "hora"


def test_failed_sale_keeps_it_pending(events):
    broker, state = FakeBroker(EXIT, held=True), holding()
    broker.close_error = CTraderError("MARKET_CLOSED")
    with pytest.raises(CTraderError):
        play(broker, "exit", state)
    assert state.open and broker.open


def test_close_that_cannot_be_found_alerts(events):
    state, alerts = play(FakeBroker(EXIT), "exit", holding())
    assert "falta en el registro" in alerts[0] and state == State(day="2027-01-05")


# --- El proceso ---

@pytest.fixture
def process(tmp_path, monkeypatch, events):
    """`main` con reloj falso: esperar entre reintentos adelanta la hora."""
    class Process:
        now, broker, connections = ENTRY - timedelta(minutes=5), None, 0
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
    monkeypatch.setattr(eurjpy, "LOG_DIR", tmp_path)
    monkeypatch.setattr(eurjpy, "setup_logging", lambda *args: None)
    monkeypatch.setattr(eurjpy, "connect", process.connect)
    monkeypatch.setattr(runtime, "notify", process.notices.append)
    monkeypatch.setattr(eurjpy.clock, "sleep", process.sleep)
    monkeypatch.setattr(eurjpy, "datetime", type("Clock", (datetime,), {"now": staticmethod(lambda tz: process.now)}))
    return process


def test_a_whole_gotobi(process, events):
    process.broker = FakeBroker()
    process.errors = [ConnectionError(), CTraderError("SERVER_BUSY")]
    assert eurjpy.main([]) == 0
    assert process.state()["open"] and len(process.broker.open) == 1
    process.now = ENTRY + timedelta(hours=2)
    assert eurjpy.main([]) == 0 and process.connections == 3  # de noche no se conecta
    process.now = process.broker.clock = EXIT - timedelta(minutes=5)
    assert eurjpy.main([]) == 0
    assert not process.broker.open and not process.state()["open"] and not process.notices
    assert only(events, "trade.closed")["day"] == "2027-01-05"


def test_entry_gives_up_at_the_limit_and_alerts_once(process, events):
    process.errors = [ConnectionError() for _ in range(100)]
    assert eurjpy.main([]) == 1
    assert process.now == ENTRY + timedelta(minutes=15) and events[-1][0] == "run.interrupted"
    assert process.notices == ["Gotobi: la compra de hoy no se ha completado (ConnectionError)."]
    assert eurjpy.main([]) == 0


def test_exit_is_retried_by_the_next_run_and_alerts_once(process, events):
    save_state(holding(), process.path)
    for minutes in (-5, 10, 20):
        process.now, process.errors = EXIT + timedelta(minutes=minutes), [ConnectionError() for _ in range(100)]
        assert eurjpy.main([]) == 1 and process.state()["open"]
    assert len(process.notices) == 1 and "no consigo vender" in process.notices[0]
    process.errors, process.broker = [], FakeBroker(process.now, held=True)
    assert eurjpy.main([]) == 0 and not process.broker.open


def test_not_a_demo_account_stops_without_retrying(process, events):
    process.errors = [NotDemoAccountError("real")]
    assert eurjpy.main([]) == 78
    assert process.connections == 1 and "no opero" in process.notices[0]


def test_unexpected_failure_alerts_once(process, events):
    for _ in range(2):
        process.errors = [KeyError("EURJPY")]
        assert eurjpy.main([]) == 1
    assert len(process.notices) == 1 and "KeyError" in process.notices[0]


def test_missed_gotobi_alerts_once(process, events):
    save_state(State(day="2026-12-30"), process.path)
    process.now = ENTRY + timedelta(hours=1)
    assert eurjpy.main([]) == 0 and eurjpy.main([]) == 0
    assert only(events, "gotobi.missed")["missed"] == "2027-01-05"
    assert len(process.notices) == 1 and process.connections == 0 and process.state()["day"] == "2027-01-05"


def test_nothing_to_do_does_not_connect(process):
    for now in (ENTRY - timedelta(hours=1), EXIT, utc("2027-01-24T15:55")):
        process.now = now
        assert eurjpy.main([]) == 0 and process.connections == 0


def test_state_survives_a_restart(tmp_path):
    path = tmp_path / "estado.json"
    assert load_state(State, path) == State()
    save_state(holding(capital=1012.34), path)
    assert load_state(State, path) == holding(capital=1012.34)
