"""Cliente de cTrader: guarda de demo, credenciales, respuestas y traducción de unidades, con un servidor falso."""

import json
import stat
import time
from datetime import UTC, datetime, timedelta

import pytest

from brokers import ctrader
from brokers.ctrader import Broker, Connection, CTraderError, Quote
from demo_guard import CTRADER_DEMO_HOST, NotDemoAccountError, assert_demo_ctrader

ACCESS = {"client_id": "a", "client_secret": "b", "access_token": "t", "refresh_token": "r", "account_id": 7}
NOW = datetime.now(UTC)


class Server:
    """Responde a cada petición con lo que haya en `answers`; `pushed` llega antes que la respuesta."""

    def __init__(self):
        self.sent, self.queue, self.pushed = [], [], []
        self.answers = {
            2100: (2101, {}), 2102: (2103, {}), 2127: (2128, {}), 2106: (2126, {"executionType": 2}),
            2149: (2150, {"ctidTraderAccount": [{"ctidTraderAccountId": "7", "isLive": False}]}),
            2114: (2115, {"symbol": [{"symbolId": 4, "symbolName": "USDJPY"},
                                     {"symbolId": 1, "symbolName": "EURUSD"}]}),
            2116: (2117, {"symbol": [{"stepVolume": 100000, "minVolume": 100000, "pnlConversionFeeRate": 50}]}),
        }

    def send(self, text):
        message = json.loads(text)
        self.sent.append(message)
        if message["payloadType"] == ctrader.HEARTBEAT:
            return
        kind, payload = self.answers[message["payloadType"]]
        self.queue += self.pushed
        self.pushed = []
        self.queue.append({"payloadType": kind, "payload": payload, "clientMsgId": message["clientMsgId"]})

    def recv(self, timeout):
        if not self.queue:
            raise TimeoutError
        return json.dumps(self.queue.pop(0))

    def close(self):
        pass


@pytest.fixture
def server(monkeypatch):
    server = Server()
    monkeypatch.setattr(ctrader, "connect", lambda url, **kwargs: server)
    return server


@pytest.fixture
def broker(server):
    return Broker("USDJPY", "bot", Connection(), ACCESS)


@pytest.mark.parametrize("host,accounts", [
    ("live.ctraderapi.com", [{"ctidTraderAccountId": 7, "isLive": False}]),
    (CTRADER_DEMO_HOST, [{"ctidTraderAccountId": 7, "isLive": True}]),
    (CTRADER_DEMO_HOST, [{"ctidTraderAccountId": 7}]),  # no lo dice: no está demostrado
    (CTRADER_DEMO_HOST, [{"ctidTraderAccountId": 8, "isLive": False}]),
    (CTRADER_DEMO_HOST, []),
])
def test_guard_refuses_what_is_not_provably_demo(host, accounts):
    with pytest.raises(NotDemoAccountError):
        assert_demo_ctrader(host, accounts, 7)


def test_live_account_is_refused_before_authorising_it(server):
    server.answers[2149] = (2150, {"ctidTraderAccount": [{"ctidTraderAccountId": 7, "isLive": True}]})
    with pytest.raises(NotDemoAccountError):
        Broker("USDJPY", "bot", Connection(), ACCESS)
    assert 2102 not in [m["payloadType"] for m in server.sent]


def test_token_is_renewed_and_saved_only_for_the_user(tmp_path, monkeypatch):
    path = tmp_path / "ctrader.json"
    monkeypatch.setattr(ctrader, "request_token", lambda **params: {
        "access_token": "nuevo", "refresh_token": params["refresh_token"] + "2",
        "expires_at": time.time() + 30 * 86400})
    ctrader.save_credentials(ACCESS | {"expires_at": time.time() + 11 * 86400}, path)
    assert ctrader.load_credentials(path)["access_token"] == "t"
    ctrader.save_credentials(ACCESS | {"expires_at": time.time() + 9 * 86400}, path)
    ctrader.load_credentials(path)
    saved = json.loads(path.read_text())
    assert (saved["access_token"], saved["refresh_token"], saved["account_id"]) == ("nuevo", "r2", 7)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and not path.with_suffix(".tmp").exists()


def test_events_that_arrive_during_a_request_are_kept(server, broker):
    server.pushed = [{"payloadType": 2131, "payload": {"symbolId": 4, "bid": 15512300, "ask": 15512700}}]
    server.answers[2121] = (2122, {"trader": {"balance": "100050", "moneyDigits": 2}})
    assert broker.balance() == 1000.5
    quote = broker.wait(NOW + timedelta(minutes=1))
    assert isinstance(quote, Quote) and (quote.bid, quote.ask) == (155.123, 155.127)
    server.queue = [{"payloadType": 2131, "payload": {"symbolId": 4, "ask": 15513000}}]  # solo cambia un lado
    quote = broker.wait(NOW + timedelta(minutes=1))
    assert (quote.bid, quote.ask) == (155.123, 155.13)


def test_rejections_and_lost_sessions_are_errors(server, broker):
    server.answers[2106] = (2132, {"errorCode": "TRADING_BAD_STOPS"})
    with pytest.raises(CTraderError, match="TRADING_BAD_STOPS"):
        broker.stop_order(1, 1000, 155.5, 155.2, NOW)
    server.answers[2106] = (2126, {"executionType": 7, "errorCode": "NOT_ENOUGH_MONEY"})
    with pytest.raises(CTraderError, match="NOT_ENOUGH_MONEY"):
        broker.market_order(1, 1000, 155.5, 155.2)
    server.queue = [{"payloadType": 2147, "payload": {}}]
    with pytest.raises(ConnectionError):
        broker.wait(NOW + timedelta(minutes=1))


def test_order_units_prices_and_protection(server, broker):
    broker.stop_order(-1, 7000, 155.2, 155.5, NOW)
    order = server.sent[-1]["payload"]
    assert (order["volume"], order["tradeSide"], order["orderType"]) == (700000, 2, 3)
    assert (order["stopPrice"], order["stopLoss"], order["comment"], order["label"]) == (155.2, 155.5, "155.200", "bot")
    broker.market_order(1, 7000, 155.5, 155.25)
    assert server.sent[-1]["payload"]["relativeStopLoss"] == 25000  # 25 pips, en cienmilésimas


def test_bars_positions_and_deals(server, broker):
    start = datetime(2027, 1, 5, tzinfo=UTC)
    minute = int(start.timestamp()) // 60
    server.answers[2137] = (2138, {"trendbar": [
        {"low": "15500000", "deltaHigh": "1200", "utcTimestampInMinutes": minute + i} for i in (0, 1)]})
    [bar] = broker.bars(start, start + timedelta(minutes=1))  # la vela del final no cuenta
    assert (bar.high, bar.low) == (155.012, 155.0)
    trade = {"volume": "700000", "tradeSide": 2, "symbolId": 4}
    server.answers[2124] = (2125, {"position": [
        {"positionId": "9", "positionStatus": 1, "price": 155.2, "stopLoss": 155.5,
         "tradeData": trade | {"label": "bot"}},
        {"positionId": "8", "positionStatus": 1, "price": 1, "tradeData": trade}]})  # de otro: no se toca
    [position] = broker.positions()
    assert (position.id, position.side, position.units, position.stop) == (9, -1, 7000, 155.5)
    deal = {"symbolId": 4, "positionId": 9, "dealStatus": 2, "filledVolume": 700000}
    server.answers[2133] = (2134, {"deal": [
        deal | {"executionTimestamp": 2000, "tradeSide": 1, "executionPrice": 155.0,
                "closePositionDetail": {"balance": 100812, "moneyDigits": 2}},
        deal | {"executionTimestamp": 1000, "tradeSide": 2, "executionPrice": 155.199, "comment": "155.200"}]})
    opened, closed = broker.deals(start)
    assert (opened.side, opened.units, opened.comment, opened.balance) == (-1, 7000, "155.200", None)
    assert (closed.side, closed.balance) == (1, 1008.12)


def test_index_in_hundredths(server):
    """Con `unit=1`, 0,1 índices son 10 unidades: con la unidad normal, el mínimo sería cero."""
    server.answers[2114][1]["symbol"].append({"symbolId": 13, "symbolName": "US500"})
    server.answers[2116] = (2117, {"symbol": [{"stepVolume": 10, "minVolume": 10}]})
    broker = Broker("US500", "bot", Connection(), ACCESS, unit=1)
    assert (broker.step, broker.minimum) == (10, 10)
    broker.market_order(1, 10, 7600.5, None)
    order = server.sent[-1]["payload"]
    assert (order["volume"], order["orderType"]) == (10, 1) and "relativeStopLoss" not in order
    server.answers[2124] = (2125, {"position": [
        {"positionId": 9, "positionStatus": 1, "price": 7600.7, "swap": "-123", "moneyDigits": 2,
         "tradeData": {"label": "bot", "volume": 10, "tradeSide": 1, "openTimestamp": 1000}}]})
    [position] = broker.positions()
    assert (position.units, position.stop, position.swap) == (10, None, -1.23)
    assert position.opened == datetime(1970, 1, 1, 0, 0, 1, tzinfo=UTC)
    server.answers[2111] = (2126, {"executionType": 2})
    broker.close_position(position)
    assert server.sent[-1]["payload"]["volume"] == 10
    server.answers[2133] = (2134, {"deal": [
        {"symbolId": 13, "positionId": 9, "dealStatus": 2, "filledVolume": 10, "executionTimestamp": 2000,
         "tradeSide": 2, "executionPrice": 7650.0, "closePositionDetail": {
             "balance": 100326, "grossProfit": 449, "swap": -123, "commission": 0, "moneyDigits": 2}}]})
    [deal] = broker.deals(NOW)
    assert (deal.units, deal.balance, deal.gross, deal.swap, deal.commission) == (10, 1003.26, 4.49, -1.23, 0.0)


def test_history_requests_are_spaced(server, broker, monkeypatch):
    server.answers[2137] = (2138, {})
    clock, slept = [100.0], []

    def sleep(seconds):
        slept.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(ctrader.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ctrader.time, "sleep", sleep)
    for _ in range(3):  # sin espacio, cTrader responde BLOCKED_PAYLOAD_TYPE
        broker.bars(NOW, NOW)
    assert slept == [0.0, ctrader.HISTORY_GAP_S, ctrader.HISTORY_GAP_S]


def test_unknown_enum_format_fails_instead_of_guessing(server, broker):
    server.answers[2124] = (2125, {"position": [{"positionId": 9, "positionStatus": "POSITION_STATUS_OPEN", "price": 1,
                                                "tradeData": {"label": "bot", "volume": 1, "tradeSide": "BUY"}}]})
    with pytest.raises(ValueError):
        broker.positions()


def test_heartbeat_while_waiting(server, broker, monkeypatch):
    broker._link._beat -= ctrader.HEARTBEAT_S
    broker.wait(datetime.now(UTC) + timedelta(milliseconds=5))
    assert ctrader.HEARTBEAT in [m["payloadType"] for m in server.sent]
