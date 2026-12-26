"""Cliente mínimo de cTrader Open API (JSON por WebSocket), solo para cuentas demo.

Un hilo, sin asyncio: `wait` es el único sitio donde se espera, y mientras espera manda el latido que exige el servidor.
Mensajes: https://github.com/spotware/openapi-proto-messages. El acceso (aplicación, token y cuenta) lo guarda
scripts/ctrader_login.py en CREDENTIALS, fuera del repo; el token caduca a los 30 días y se renueva aquí.
"""

from __future__ import annotations

import json
import os
import time
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from demo_guard import CTRADER_DEMO_HOST, assert_demo_ctrader

CREDENTIALS = Path.home() / ".config/tradingbot/ctrader.json"
TOKEN_URL = "https://openapi.ctrader.com/apps/token"
RENEW_BEFORE_S = 10 * 86400
HEARTBEAT_S = 10
TIMEOUT_S = 15
HISTORY_GAP_S = 0.25  # cTrader corta a partir de 5 peticiones de histórico por segundo
PRICE_SCALE = 100_000
CENTS = 100  # el volumen va en centésimas de unidad

HEARTBEAT, ERROR, OA_ERROR, ORDER_ERROR = 51, 50, 2142, 2132
APP_AUTH, ACCOUNT_AUTH, ACCOUNTS = 2100, 2102, 2149
NEW_ORDER, CANCEL_ORDER, AMEND_STOP, CLOSE_POSITION = 2106, 2108, 2110, 2111
SYMBOLS, SYMBOL, TRADER, RECONCILE = 2114, 2116, 2121, 2124
SUBSCRIBE_SPOTS, SPOT, EXECUTION, DEALS, TRENDBARS = 2127, 2131, 2126, 2133, 2137
SESSION_LOST = {2147, 2148, 2164}  # token invalidado, aplicación desconectada y cuenta desconectada
M1, MARKET, STOP, GOOD_TILL_DATE, BUY, SELL, OPEN = 1, 1, 3, 1, 1, 2, 1
ORDER_REJECTED = 7
FILLED_DEALS = {2, 3}  # llena y llena en parte


class CTraderError(RuntimeError):
    """El servidor ha rechazado una petición. `code` es el suyo."""

    def __init__(self, code: str, description: str = "") -> None:
        super().__init__(f"{code}: {description}" if description else code)
        self.code = code


class NotReadyError(RuntimeError):
    """Falta algo para operar. Se reintenta mientras quede tiempo."""


@dataclass(frozen=True)
class Quote:
    time: datetime
    bid: float
    ask: float


@dataclass(frozen=True)
class Bar:
    time: datetime
    high: float
    low: float


@dataclass(frozen=True)
class Position:
    id: int
    side: int  # 1, comprada; -1, vendida
    units: int
    entry: float
    stop: float | None
    opened: datetime | None = None
    swap: float = 0.0  # financiación acumulada, en la divisa de la cuenta


@dataclass(frozen=True)
class Deal:
    position: int
    time: datetime
    side: int
    units: int
    price: float
    comment: str
    balance: float | None  # saldo tras el cierre; None en una apertura
    gross: float = 0.0  # en un cierre, ganancia sin costes, financiación y comisión, en la divisa de la cuenta
    swap: float = 0.0
    commission: float = 0.0


def request_token(**params: str) -> dict[str, Any]:
    """Canjea el código o renueva el token. El error nunca incluye la URL, que lleva el secreto."""
    request = urllib.request.Request(f"{TOKEN_URL}?{urllib.parse.urlencode(params)}",
                                     headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
            answer = json.load(response)
    except urllib.error.HTTPError as exc:
        raise CTraderError(f"HTTP_{exc.code}") from None
    if answer.get("errorCode") or not answer.get("accessToken"):
        raise CTraderError(str(answer.get("errorCode")), str(answer.get("description")))
    return {"access_token": answer["accessToken"], "refresh_token": answer["refreshToken"],
            "expires_at": time.time() + float(answer["expiresIn"])}


def save_credentials(credentials: dict[str, Any], path: Path = CREDENTIALS) -> None:
    """De una vez y solo para el usuario: el token viejo ya no vale, así que no puede quedar a medias."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.unlink(missing_ok=True)
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
        json.dump(credentials, handle)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)


def load_credentials(path: Path = CREDENTIALS) -> dict[str, Any]:
    credentials: dict[str, Any] = json.loads(path.read_text())
    if credentials["expires_at"] - time.time() < RENEW_BEFORE_S:
        credentials |= request_token(grant_type="refresh_token", refresh_token=credentials["refresh_token"],
                                     client_id=credentials["client_id"], client_secret=credentials["client_secret"])
        save_credentials(credentials, path)
    return credentials


class Connection:
    """Peticiones y avisos. Los avisos que llegan mientras se espera una respuesta quedan en cola."""

    def __init__(self, host: str = CTRADER_DEMO_HOST) -> None:
        self._socket = connect(f"wss://{host}:5036", open_timeout=TIMEOUT_S, max_size=None)
        self._events: deque[tuple[int, dict[str, Any]]] = deque()
        self._sent = 0
        self._beat = time.monotonic()

    def close(self) -> None:
        self._socket.close()

    def _receive(self, timeout: float) -> dict[str, Any] | None:
        if time.monotonic() - self._beat >= HEARTBEAT_S:
            self._socket.send(json.dumps({"payloadType": HEARTBEAT, "payload": {}}))
            self._beat = time.monotonic()
        try:
            message: dict[str, Any] = json.loads(self._socket.recv(timeout=max(0.0, min(timeout, HEARTBEAT_S / 2))))
        except TimeoutError:
            return None
        if message["payloadType"] in SESSION_LOST:
            raise ConnectionError(f"sesión cerrada por el servidor ({message['payloadType']})")
        return message

    def request(self, kind: int, **payload: Any) -> dict[str, Any]:
        self._sent += 1
        ident = str(self._sent)
        self._socket.send(json.dumps({"clientMsgId": ident, "payloadType": kind, "payload": payload}))
        deadline = time.monotonic() + TIMEOUT_S
        while (left := deadline - time.monotonic()) > 0:
            message = self._receive(left)
            if message is None:
                continue
            found, body = message["payloadType"], message.get("payload", {})
            if message.get("clientMsgId") != ident:
                self._events.append((found, body))
                continue
            if found in (ERROR, OA_ERROR, ORDER_ERROR) or body.get("executionType") == ORDER_REJECTED:
                raise CTraderError(str(body.get("errorCode")), str(body.get("description", "")))
            if found == EXECUTION:
                self._events.append((found, body))  # también cuenta como aviso: puede traer ya la ejecución
            return body
        raise ConnectionError(f"sin respuesta a la petición {kind}")

    def event(self, timeout: float) -> tuple[int, dict[str, Any]] | None:
        if self._events:
            return self._events.popleft()
        message = self._receive(timeout)
        return (message["payloadType"], message.get("payload", {})) if message else None


def list_accounts(connection: Connection, credentials: dict[str, Any]) -> list[dict[str, Any]]:
    """Las cuentas a las que da acceso el token, reales incluidas: quien llama elige con `isLive`."""
    connection.request(APP_AUTH, clientId=credentials["client_id"], clientSecret=credentials["client_secret"])
    answer = connection.request(ACCOUNTS, accessToken=credentials["access_token"])
    accounts: list[dict[str, Any]] = answer.get("ctidTraderAccount", [])
    return accounts


def _code(value: Any) -> int:
    """Un código de enumeración. Falla si llega como texto: compararlo con un número daría un lado equivocado."""
    return int(value)


def _side(data: dict[str, Any]) -> int:
    return {BUY: 1, SELL: -1}[_code(data["tradeSide"])]


def _when(millis: Any) -> datetime:
    return datetime.fromtimestamp(int(millis) / 1000, UTC)


def _millis(when: datetime) -> int:
    return int(when.timestamp() * 1000)


class Broker:
    """Lo que necesita una estrategia de un solo símbolo, en unidades y precios normales.

    `unit` son las centésimas que forman una unidad. Con 1, las unidades son centésimas: hace falta en los índices, que
    se negocian en fracciones.
    """

    def __init__(self, symbol: str, label: str, connection: Connection, credentials: dict[str, Any],
                 unit: int = CENTS) -> None:
        self._link, self._label, self._unit = connection, label, unit
        accounts = list_accounts(connection, credentials)
        assert_demo_ctrader(CTRADER_DEMO_HOST, accounts, credentials["account_id"])
        self._account = {"ctidTraderAccountId": credentials["account_id"]}
        self._ask(ACCOUNT_AUTH, accessToken=credentials["access_token"])
        ids = {s["symbolName"]: int(s["symbolId"]) for s in self._ask(SYMBOLS)["symbol"] if "symbolName" in s}
        self._symbol, self._euro = ids[symbol], ids["EURUSD"]
        details = self._ask(SYMBOL, symbolId=[self._symbol])["symbol"][0]
        self.step = int(details["stepVolume"]) // unit
        self.minimum = int(details["minVolume"]) // unit
        self.conversion_fee_pct = int(details.get("pnlConversionFeeRate", 0)) / 100
        self._last_bars = 0.0
        self.quote: Quote | None = None
        self.eurusd: float | None = None
        self._prices: dict[int, dict[str, float]] = {self._symbol: {}, self._euro: {}}
        self._ask(SUBSCRIBE_SPOTS, symbolId=[self._symbol, self._euro], subscribeToSpotTimestamp=True)

    def _ask(self, kind: int, **payload: Any) -> dict[str, Any]:
        return self._link.request(kind, **self._account, **payload)

    def now(self) -> datetime:
        return datetime.now(UTC)

    def wait(self, until: datetime) -> Quote | str | None:
        """El precio siguiente, «execution» si ha cambiado una orden o posición, o None al llegar la hora."""
        while (left := (until - self.now()).total_seconds()) > 0:
            event = self._link.event(left)
            if event is None:
                continue
            kind, body = event
            if kind == EXECUTION:
                return "execution"
            if kind != SPOT:
                continue
            symbol = int(body["symbolId"])
            price = self._prices[symbol]
            price |= {side: int(body[side]) / PRICE_SCALE for side in ("bid", "ask") if side in body}
            if len(price) < 2:
                continue  # cada aviso trae solo el lado que cambia
            if symbol == self._euro:
                self.eurusd = (price["bid"] + price["ask"]) / 2
            else:
                self.quote = Quote(_when(body["timestamp"]) if "timestamp" in body else self.now(), **price)
                return self.quote
        return None

    def bars(self, start: datetime, end: datetime) -> list[Bar]:
        """Velas de un minuto del precio de venta (bid), de `start` a `end` sin incluirlo."""
        time.sleep(max(0.0, self._last_bars + HISTORY_GAP_S - time.monotonic()))
        self._last_bars = time.monotonic()
        answer = self._ask(TRENDBARS, symbolId=self._symbol, period=M1, fromTimestamp=_millis(start),
                           toTimestamp=_millis(end))
        bars = [Bar(_when(int(b["utcTimestampInMinutes"]) * 60_000), (int(b["low"]) + int(b.get("deltaHigh", 0)))
                    / PRICE_SCALE, int(b["low"]) / PRICE_SCALE) for b in answer.get("trendbar", [])]
        return [bar for bar in bars if start <= bar.time < end]

    def balance(self) -> float:
        trader = self._ask(TRADER)["trader"]
        return int(trader["balance"]) / 10 ** int(trader.get("moneyDigits", 2))

    def _reconcile(self, key: str) -> Iterator[dict[str, Any]]:
        for item in self._ask(RECONCILE).get(key, []):
            if item["tradeData"].get("label") == self._label:
                yield item

    def positions(self) -> list[Position]:
        return [Position(int(p["positionId"]), _side(p["tradeData"]), int(p["tradeData"]["volume"]) // self._unit,
                         float(p["price"]), p.get("stopLoss"),
                         _when(p["tradeData"]["openTimestamp"]) if "openTimestamp" in p["tradeData"] else None,
                         int(p.get("swap", 0)) / 10 ** int(p.get("moneyDigits", 2)))
                for p in self._reconcile("position") if _code(p["positionStatus"]) == OPEN]

    def orders(self) -> list[int]:
        return [int(o["orderId"]) for o in self._reconcile("order") if _code(o["orderType"]) == STOP]

    def _order(self, side: int, units: int, comment: str, **extra: Any) -> None:
        self._ask(NEW_ORDER, symbolId=self._symbol, tradeSide=BUY if side > 0 else SELL, volume=units * self._unit,
                  label=self._label, comment=comment, **extra)

    def stop_order(self, side: int, units: int, price: float, stop: float, expires: datetime) -> None:
        self._order(side, units, f"{price:.3f}", orderType=STOP, stopPrice=price, stopLoss=stop,
                    timeInForce=GOOD_TILL_DATE, expirationTimestamp=_millis(expires))

    def market_order(self, side: int, units: int, price: float, stop: float | None) -> None:
        """A mercado solo se admite un stop relativo; quien llama lo lleva después a su precio con `set_stop`."""
        protection = {} if stop is None else {
            "relativeStopLoss": round(abs(price - stop) * 1000) * PRICE_SCALE // 1000}
        self._order(side, units, f"{price:.3f}", orderType=MARKET, **protection)

    def set_stop(self, position: Position, stop: float) -> None:
        self._ask(AMEND_STOP, positionId=position.id, stopLoss=stop)

    def cancel(self, order: int) -> None:
        self._ask(CANCEL_ORDER, orderId=order)

    def close_position(self, position: Position) -> None:
        self._ask(CLOSE_POSITION, positionId=position.id, volume=position.units * self._unit)

    def deals(self, since: datetime) -> list[Deal]:
        """Ejecuciones de este par desde `since`, en orden."""
        answer = self._ask(DEALS, fromTimestamp=_millis(since), toTimestamp=_millis(self.now() + timedelta(minutes=1)))
        found = []
        for deal in answer.get("deal", []):
            if int(deal["symbolId"]) != self._symbol or _code(deal["dealStatus"]) not in FILLED_DEALS:
                continue
            closing = deal.get("closePositionDetail")
            detail = closing or {}
            digits = 10 ** int(detail.get("moneyDigits", 2))
            found.append(Deal(int(deal["positionId"]), _when(deal["executionTimestamp"]),
                              _side(deal), int(deal["filledVolume"]) // self._unit,
                              float(deal["executionPrice"]), deal.get("comment", ""),
                              int(closing["balance"]) / digits if closing else None,
                              *(int(detail.get(key, 0)) / digits for key in ("grossProfit", "swap", "commission"))))
        return sorted(found, key=lambda deal: deal.time)


def open_broker(symbol: str, label: str, unit: int = CENTS) -> tuple[Connection, Broker]:
    credentials = load_credentials()
    connection = Connection()
    try:
        return connection, Broker(symbol, label, connection, credentials, unit)
    except BaseException:
        connection.close()
        raise


# Lo que un bot reintenta: el servidor rechaza una petición, falta algo para operar o se corta la conexión.
RETRYABLE = (CTraderError, NotReadyError, OSError, WebSocketException)


def reason(exc: BaseException) -> str:
    return str(exc) if isinstance(exc, CTraderError | NotReadyError) else type(exc).__name__
