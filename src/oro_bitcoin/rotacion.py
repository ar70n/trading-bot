"""Rotación semanal entre oro y bitcoin en la cuenta demo de IB, con una cuenta propia de 1.000 €.

Reglas (las de la ficha aprobada el 25/12/2026, sin cambios):
- Señal: miércoles a las 16:00 de Nueva York, con el oro y el bitcoin en dólares. Tres sistemas, de 4, 8 y 12 semanas,
  con un tercio de la cuenta cada uno: bitcoin si sube más que el oro y más que 0; oro si sube más que bitcoin y más
  que 0; si no, efectivo.
- Peso de cada sistema = mín(1, 20 % / volatilidad anual de 12 semanas del activo elegido).
- Se ejecuta el jueves a las 10:00 UTC o, si la bolsa cierra, el siguiente día abierto a esa hora. Solo cambia un activo
  si su peso se aparta más de 10 puntos de la cuenta, o si pasa a cero. Participaciones enteras; primero, las ventas.

La demo de IB tiene mucho más dinero: aquí se lleva aparte una cuenta de 1.000 € con los precios a los que de verdad se
ejecuta cada orden y la tarifa por tramos de IB, que es la del backtest (la demo cobra la fija; se apunta también).

Cron lo lanza de lunes a viernes a las 11, 12 y 13 de Madrid: antes de las 10:00 UTC no hace nada y, terminado el día,
tampoco. Las otras pasadas son reintentos. El estado está en log/oro_bitcoin/estado.json.

    venv/bin/python src/rotacion.py               el día de hoy (puede enviar órdenes a la cuenta demo)
    venv/bin/python src/rotacion.py --comprobar   conecta y enseña la señal y las órdenes que tocarían, sin enviarlas
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import subprocess
import sys
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from itertools import groupby
from pathlib import Path
from statistics import stdev
from typing import Any
from zoneinfo import ZoneInfo

from ib_async import IB, Contract, ExecutionFilter, MarketOrder, OrderStatus

from brokers.ib_observer import ObservedIB
from demo_guard import NotDemoAccountError, assert_demo_endpoint, assert_session_is_demo
from events import emit, emit_daily_summary, setup_logging

ROOT = Path(__file__).resolve().parents[2]
LOG_DIR = ROOT / "log/oro_bitcoin"
LOG_DAYS = 800  # la comparación con el backtest necesita toda la demo
HOST, PORT, CLIENT_ID = "127.0.0.1", 4002, 1006
CONNECT_ATTEMPTS, CONNECT_RETRY_S = 5, 30.0
REQUEST_TIMEOUT_S = 40
FILL_TIMEOUT_S = 120
CANCEL_TIMEOUT_S = 15
ORDER_REF = "oro-bitcoin"

# iShares Physical Gold (PPFB) e iShares Bitcoin ETP (IB1T), en euros. Solo los opera esta estrategia.
CON_IDS = {"oro": 257200855, "bitcoin": 771552758}
GOLD_USD = Contract(secType="CMDTY", symbol="XAUUSD", exchange="SMART", currency="USD")
BITCOIN_URL = "https://www.bitstamp.net/api/v2/ohlc/btcusd/?step=3600&limit=1000&start={start}"

NEW_YORK = ZoneInfo("America/New_York")
SIGNAL_TIME = time(16)
EXECUTION_UTC = time(10)
LOOKBACKS = (4, 8, 12)
VOL_WEEKS = 12
TARGET_VOL = 0.20
BAND = 0.10
CAPITAL = 1000.0
MIN_ORDER = 20.0
MAX_BAR_AGE = timedelta(days=4)  # un miércoles festivo vale el último precio, pero no uno de otra semana
MAX_QUOTE_AGE = timedelta(hours=1)

# Tarifa por tramos de IB en Xetra, igual que el backtest: comisión con mínimo, más bolsa y compensación.
FEE, MIN_FEE, FIXED_FEE, EXTRA_FEE = 0.0005, 1.25, 0.54, 0.000008
SLIPPAGE = {"oro": 0.0005, "bitcoin": 0.001}  # solo para no quedarse corto de efectivo al comprar

Price = tuple[datetime, float]  # fin de la vela y cierre


@dataclass
class State:
    week: str = ""  # miércoles de la última señal ya ejecutada
    day: str = ""  # último día terminado
    cash: float = CAPITAL
    units: dict[str, int] = field(default_factory=lambda: dict.fromkeys(CON_IDS, 0))
    booked: list[str] = field(default_factory=list)  # ejecuciones ya apuntadas
    alerted: str = ""


def signal_day(now: datetime) -> date:
    """El último miércoles cuyas 16:00 de Nueva York ya han pasado."""
    local = now.astimezone(NEW_YORK)
    day = local.date() - timedelta(days=(local.weekday() - 2) % 7)
    return day - timedelta(days=7) if day == local.date() and local.time() < SIGNAL_TIME else day


def weekly(prices: Sequence[Price], wednesday: date) -> list[float]:
    """Los 13 precios de miércoles a las 16:00 de Nueva York, hasta `wednesday`: el último conocido en cada instante."""
    found = []
    for back in range(VOL_WEEKS, -1, -1):
        moment = datetime.combine(wednesday - timedelta(weeks=back), SIGNAL_TIME, NEW_YORK).astimezone(UTC)
        known = [price for price in prices if moment - MAX_BAR_AGE <= price[0] <= moment]
        if not known:
            raise ValueError(f"sin precio para la señal del {moment:%F}")
        found.append(max(known)[1])
    return found


def target_weights(gold: Sequence[float], bitcoin: Sequence[float]) -> dict[str, float]:
    """Parte de la cuenta en cada activo, con los 13 últimos precios semanales de cada uno."""
    series = {"oro": gold, "bitcoin": bitcoin}
    size = {}
    for name, prices in series.items():
        volatility = stdev(b / a - 1 for a, b in zip(prices, prices[1:], strict=False)) * 52**0.5
        size[name] = min(1.0, TARGET_VOL / volatility) if volatility else 1.0
    weights = dict.fromkeys(series, 0.0)
    for weeks in LOOKBACKS:
        rise = {name: prices[-1] / prices[-1 - weeks] - 1 for name, prices in series.items()}
        for name, other in (("oro", "bitcoin"), ("bitcoin", "oro")):
            if rise[name] > max(rise[other], 0):
                weights[name] += size[name] / len(LOOKBACKS)
    return weights


def fee(euros: float) -> float:
    return max(abs(euros) * FEE, MIN_FEE) + FIXED_FEE + abs(euros) * EXTRA_FEE


def equity(state: State, prices: Mapping[str, float]) -> float:
    return state.cash + sum(state.units[name] * prices[name] for name in CON_IDS)


def changes(state: State, weights: Mapping[str, float], prices: Mapping[str, float]) -> list[tuple[str, float]]:
    """Activos que hay que ajustar y su valor objetivo en euros; primero las ventas, que dan el efectivo."""
    total = equity(state, prices)
    gaps = {name: weights[name] - state.units[name] * prices[name] / total for name in CON_IDS}
    chosen = [n for n in CON_IDS if (weights[n] == 0 and state.units[n] > 0) or abs(gaps[n]) > BAND]
    return [(name, weights[name] * total) for name in sorted(chosen, key=lambda n: gaps[n])]


def order_units(state: State, name: str, target: float, price: float) -> int:
    """Participaciones que se compran (positivo) o venden, sin pasar del efectivo; 0 si no merece la pena."""
    if target == 0:
        return -state.units[name]
    euros = target - state.units[name] * price
    if euros > 0:
        euros = min(euros, (state.cash - MIN_FEE - FIXED_FEE) / (1 + FEE + EXTRA_FEE + SLIPPAGE[name]))
    units = int(euros / price)
    return units if abs(units * price) >= MIN_ORDER else 0


def is_open(details: Any, now: datetime) -> bool:
    """`liquidHours`: «20261228:0900-20261228:1730;20261229:CLOSED», en la zona horaria del producto."""
    local = now.astimezone(ZoneInfo(details.timeZoneId)).strftime("%Y%m%d:%H%M")
    spans = (span.split("-") for span in details.liquidHours.replace(",", ";").split(";") if "-" in span)
    return any(start <= local < end for start, end in spans)


def download_bitcoin(since: datetime, now: datetime) -> list[Price]:
    """Cierres por hora de Bitstamp, en dólares; sin la vela en curso."""
    found: dict[int, float] = {}
    start = int(since.timestamp()) // 3600 * 3600
    while start < now.timestamp():
        request = urllib.request.Request(BITCOIN_URL.format(start=start), headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=20) as response:
            found |= {int(row["timestamp"]): float(row["close"]) for row in json.load(response)["data"]["ohlc"]}
        start += 1000 * 3600
    ends = ((datetime.fromtimestamp(stamp + 3600, UTC), close) for stamp, close in sorted(found.items()))
    return [price for price in ends if price[0] <= now]


class Rotation:
    """Un día de la estrategia. Se puede repetir: lo ya ejecutado no se vuelve a enviar."""

    def __init__(self, ib: Any, state: State, save: Callable[[State], None], alert: Callable[[str], None],
                 now: datetime) -> None:
        self.ib, self.state, self.save, self.alert, self.now = ib, state, save, alert, now
        self.contracts: dict[str, Any] = {}

    def _critical(self, event: str, text: str, **fields: Any) -> None:
        emit(event, level=logging.CRITICAL, **fields)
        self.alert(text)

    async def _bars(self, contract: Any, duration: str, size: str, length: timedelta) -> list[Price]:
        bars = await asyncio.wait_for(self.ib.reqHistoricalDataAsync(
            contract, "", duration, size, "MIDPOINT", False, 2), REQUEST_TIMEOUT_S)
        return [(bar.date + length, bar.close) for bar in bars]

    async def market_open(self) -> bool:
        """Deja listos los contratos y dice si se pueden negociar los dos ahora."""
        opened = []
        for name, con_id in CON_IDS.items():
            details = await asyncio.wait_for(self.ib.reqContractDetailsAsync(
                Contract(conId=con_id, exchange="SMART")), REQUEST_TIMEOUT_S)
            if not details:
                raise ValueError(f"IB no encuentra el producto de {name}")
            self.contracts[name] = details[0].contract
            opened.append(is_open(details[0], self.now))
        return all(opened)

    async def weights(self, wednesday: date) -> dict[str, float]:
        gold = await self._bars(GOLD_USD, "120 D", "1 hour", timedelta(hours=1))
        since = self.now - timedelta(weeks=VOL_WEEKS + 2)
        bitcoin = await asyncio.to_thread(download_bitcoin, since, self.now)
        series = weekly(gold, wednesday), weekly(bitcoin, wednesday)
        weights = target_weights(*series)
        emit("signal.weights", week=wednesday.isoformat(), weights=weights, gold=series[0], bitcoin_usd=series[1])
        return weights

    async def prices(self) -> dict[str, float]:
        """Punto medio de compra y venta de cada producto, de hace una hora como mucho."""
        found = {}
        for name, contract in self.contracts.items():
            bars = await self._bars(contract, "1 D", "5 mins", timedelta(minutes=5))
            if not bars or self.now - bars[-1][0] > MAX_QUOTE_AGE:
                raise ValueError(f"sin precio reciente de {name}")
            found[name] = bars[-1][1]
        return found

    async def book(self, asked: Mapping[str, float] | None = None) -> None:
        """Pasa a la cuenta las ejecuciones de hoy que falten, también las de una pasada que se cortó."""
        fills = await asyncio.wait_for(self.ib.reqExecutionsAsync(ExecutionFilter()), REQUEST_TIMEOUT_S)
        names = {con_id: name for name, con_id in CON_IDS.items()}
        mine = {f.execution.execId: f for f in fills if f.execution.orderRef == ORDER_REF
                and f.contract.conId in names and f.execution.execId not in self.state.booked}
        for _, group in groupby(sorted(mine.values(), key=lambda f: f.execution.permId),
                                key=lambda f: f.execution.permId):
            order = list(group)
            name, side = names[order[0].contract.conId], 1 if order[0].execution.side == "BOT" else -1
            units = int(sum(f.execution.shares for f in order))
            euros = side * sum(f.execution.shares * f.execution.price for f in order)
            cost, price = fee(euros), abs(euros) / units
            self.state.units[name] += side * units
            self.state.cash -= euros + cost
            self.state.booked += [f.execution.execId for f in order]
            self.save(self.state)
            middle = (asked or {}).get(name)
            emit("trade.booked", asset=name, units=side * units, price=round(price, 5), euros=round(euros, 2),
                 cost=round(cost, 2), commission_demo=sum(f.commissionReport.commission for f in order),
                 slippage_pct=round(side * (price / middle - 1) * 100, 3) if middle else None)

    async def _send(self, name: str, units: int) -> bool:
        """Orden a mercado; True si se llena entera. Lo que no se llene a tiempo se cancela."""
        order = MarketOrder("BUY" if units > 0 else "SELL", abs(units), tif="DAY", orderRef=ORDER_REF)
        trade = self.ib.placeOrder(self.contracts[name], order)
        for limit in (FILL_TIMEOUT_S, CANCEL_TIMEOUT_S):
            for _ in range(limit):
                if trade.orderStatus.status in OrderStatus.DoneStates:
                    break
                await asyncio.sleep(1)
            if trade.orderStatus.status in OrderStatus.DoneStates:
                break
            self.ib.cancelOrder(order)
        status = trade.orderStatus.status
        if status == OrderStatus.Filled:
            return True
        self._critical("order.unfilled", f"Oro y bitcoin: la orden de {name} no se ha completado ({status}). "
                       "Lo reintento en la próxima pasada.", asset=name, units=units, status=status,
                       filled=trade.orderStatus.filled)
        return False

    async def rebalance(self, weights: Mapping[str, float], prices: Mapping[str, float]) -> bool:
        """True si la cuenta queda como pide la señal."""
        for name, target in changes(self.state, weights, prices):
            units = order_units(self.state, name, target, prices[name])
            if not units:
                continue
            filled = await self._send(name, units)
            await asyncio.sleep(2)  # la comisión llega justo después de la ejecución
            await self.book(prices)
            if not filled:
                return False
        return True

    async def _matches_ib(self) -> bool:
        positions = {p.contract.conId: p.position for p in await self.ib.reqPositionsAsync()}
        found = {name: positions.get(con_id, 0) for name, con_id in CON_IDS.items()}
        if found == self.state.units:
            return True
        self._critical("position.mismatch", "Oro y bitcoin: lo que hay en la cuenta demo no coincide con lo que tengo "
                       "apuntado, así que no opero hasta revisarlo.", ib=found, booked=self.state.units)
        return False

    async def run(self) -> bool:
        """True si el día queda terminado."""
        if not await self.market_open():
            emit("run.market_closed")
            return True
        leftover = [t for t in await self.ib.reqOpenOrdersAsync() if t.order.orderRef == ORDER_REF]
        for trade in leftover:
            self.ib.cancelOrder(trade.order)
        if leftover:
            emit("order.leftover", level=logging.WARNING, count=len(leftover))
            await asyncio.sleep(5)
        await self.book()
        if not await self._matches_ib():
            return False
        prices, wednesday = await self.prices(), signal_day(self.now)
        done = True
        if self.state.week != wednesday.isoformat():
            done = await self.rebalance(await self.weights(wednesday), prices)
            if done:
                self.state.week = wednesday.isoformat()
                self.save(self.state)
        total = equity(self.state, prices)
        emit("account.marked", equity=round(total, 2), cash=round(self.state.cash, 2), week=self.state.week,
             prices=prices, units=self.state.units,
             exposure={name: round(self.state.units[name] * prices[name] / total, 4) for name in CON_IDS})
        return done

    async def preview(self) -> None:
        opened, wednesday = await self.market_open(), signal_day(self.now)
        weights = await self.weights(wednesday)
        print(f"Cuenta demo confirmada. Bolsa {'abierta' if opened else 'cerrada'} ahora.")
        print(f"Señal del {wednesday:%d/%m/%Y}: " + ", ".join(f"{n} {w:.1%}" for n, w in weights.items()))
        prices = {n: (await self._bars(c, "5 D", "5 mins", timedelta(minutes=5)))[-1][1]
                  for n, c in self.contracts.items()}
        print(f"Últimos precios: {prices}. Cuenta: {equity(self.state, prices):.2f} €, {self.state.units}")
        if self.state.week == wednesday.isoformat():
            print("Esta señal ya está ejecutada.")
            return
        for name, target in changes(self.state, weights, prices):
            print(f"Orden que tocaría: {name}, {order_units(self.state, name, target, prices[name]):+d} "
                  "(una compra puede crecer con el efectivo de la venta anterior)")


async def connect(ib: Any) -> bool:
    for attempt in range(1, CONNECT_ATTEMPTS + 1):
        try:
            await ib.connectAsync(HOST, PORT, CLIENT_ID)
            return True
        except (OSError, TimeoutError) as exc:
            emit("connection.failed", level=logging.WARNING, attempt=attempt, error=repr(exc))
            if attempt < CONNECT_ATTEMPTS:
                await asyncio.sleep(CONNECT_RETRY_S)
    emit("connection.gave_up", level=logging.ERROR)
    return False


async def session(ib: Any, state: State, save: Callable[[State], None], alert: Callable[[str], None], now: datetime,
                  preview: bool = False) -> bool:
    assert_demo_endpoint(HOST, PORT)
    if not await connect(ib):
        return False
    try:
        assert_session_is_demo(ib)
        rotation = Rotation(ObservedIB(ib), state, save, alert, now)
        if preview:
            await rotation.preview()
            return True
        return await rotation.run()
    finally:
        ib.disconnect()


def load_state(path: Path) -> State:
    return State(**json.loads(path.read_text())) if path.exists() else State()


def save_state(state: State, path: Path) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(asdict(state)))
    temporary.replace(path)


def notify(text: str) -> None:
    subprocess.run([sys.executable, str(ROOT / "scripts/notify.py"), text], timeout=120, check=False)


def main(argv: list[str]) -> int:
    path, now = LOG_DIR / "estado.json", datetime.now(UTC)
    if argv == ["--comprobar"]:
        ok = asyncio.run(session(IB(), load_state(path), lambda _: None, print, now, preview=True))
        return 0 if ok else 1
    if argv:
        print(__doc__)
        return 2
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with (LOG_DIR / "bloqueo").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0  # la pasada anterior sigue en marcha
        state, today = load_state(path), now.date().isoformat()
        if now.weekday() > 4 or now.time() < EXECUTION_UTC or state.day == today:
            return 0

        def alert(text: str) -> None:
            if state.alerted != f"{today} {text}":  # un aviso por día y motivo, aunque se reintente
                state.alerted = f"{today} {text}"
                save_state(state, path)
                notify(text)

        setup_logging(LOG_DIR, LOG_DAYS)
        emit("run.started")
        status = "error"
        try:
            done = asyncio.run(session(IB(), state, lambda s: save_state(s, path), alert, now))
            status = "ok" if done else "pendiente"
            if done:
                state.day = today
                save_state(state, path)
        except NotDemoAccountError as exc:
            status = "refused_not_demo"
            emit("guard.refused", level=logging.CRITICAL, reason=str(exc))
            alert("Oro y bitcoin: IB no confirma que la cuenta sea demo, así que no opero.")
        except Exception as exc:
            emit("run.failed", level=logging.ERROR, exc_info=True, reason=repr(exc))
            alert(f"Oro y bitcoin: el bot ha fallado ({type(exc).__name__}). Lo reintento en la próxima pasada.")
        emit_daily_summary(status)
        logging.shutdown()
        return 0 if status == "ok" else 78 if status == "refused_not_demo" else 1
