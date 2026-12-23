"""Ruptura nocturna del dólar contra el yen, en una cuenta demo de cTrader. Independiente de la estrategia de acciones.

Reglas (las de la ficha aprobada por el usuario el 22/12/2026; hora de Nueva York):
- Caja: máximo y mínimo del precio de venta (bid) de 19:00 a 23:00, de domingo a jueves. Hacen falta
  precios en 30 tramos de 5 minutos o más.
- Se opera si mide 2 pips o más y menos que la mediana de las 20 noches válidas anteriores.
- De 23:00 a 03:00, compra stop en el máximo y venta stop en el mínimo; la primera que entra cancela la otra. Si el
  precio ya está fuera, a mercado. Con más de 3 pips de horquilla al empezar un minuto, no hay órdenes puestas.
- Stop en el otro lado de la caja, sin objetivo, y cierre a las 12:00. Una operación por noche.
- Riesgo del 1 % del saldo, o del 0,5 % si las 20 últimas operaciones suman menos de -4 veces lo arriesgado.
Falta una regla del autor, cerrar antes de las noticias fuertes de EE. UU.: no tenemos su calendario.

Cron lo lanza cada 10 minutos y sale enseguida si no hay nada que hacer. Una noche ocupa un solo proceso; si se corta,
el siguiente la retoma: las órdenes y el stop están en el servidor, y lo demás en log/usdjpy/estado.json.

    venv/bin/python src/usdjpy.py               la noche en curso (envía órdenes a la cuenta demo)
    venv/bin/python src/usdjpy.py --comprobar   conecta, comprueba que es demo y enseña la última caja; sin órdenes
"""

from __future__ import annotations

import fcntl
import json
import logging
import subprocess
import sys
import time as clock
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from statistics import median
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from brokers import ctrader
from brokers.ctrader import Bar, CTraderError, Deal, Position, Quote
from demo_guard import NotDemoAccountError
from events import emit, setup_logging

ROOT = Path(__file__).resolve().parents[2]
LOG_DIR = ROOT / "log/usdjpy"
LOG_DAYS = 800  # la comparación con el backtest necesita todas las operaciones de la demo
NEW_YORK = ZoneInfo("America/New_York")
LABEL = "usdjpy-ruptura"
PIP = 0.01

BOX_START, BOX_END, LAST_ENTRY, EXIT = time(19), time(23), time(3), time(12)
WAKE = time(22, 45)  # conecta antes de que acabe la caja, para pedir con calma las noches anteriores
GIVE_UP = time(17)  # hasta esta hora se reintenta cerrar la noche; después empieza otra sesión
MIN_BUCKETS = 30
NIGHTS = 20
MAX_LOOKBACK_DAYS = 60
MIN_BOX = 2 * PIP
MAX_SPREAD = 3 * PIP
RISK, REDUCED_RISK = 0.01, 0.005
BRAKE_TRADES, BRAKE_R = 20, -4.0
MAX_LEVERAGE = 30
BAR_DELAY = timedelta(seconds=2)  # lo que tarda en estar la última vela de la caja
RETRY_S = 20


class Broker(Protocol):
    step: int
    minimum: int
    quote: Quote | None
    eurusd: float | None

    def now(self) -> datetime: ...
    def wait(self, until: datetime) -> Quote | str | None: ...
    def bars(self, start: datetime, end: datetime) -> list[Bar]: ...
    def balance(self) -> float: ...
    def positions(self) -> list[Position]: ...
    def orders(self) -> list[int]: ...
    def stop_order(self, side: int, units: int, price: float, stop: float, expires: datetime) -> None: ...
    def market_order(self, side: int, units: int, price: float, stop: float) -> None: ...
    def set_stop(self, position: Position, stop: float) -> None: ...
    def cancel(self, order: int) -> None: ...
    def close_position(self, position: Position) -> None: ...
    def deals(self, since: datetime) -> list[Deal]: ...


@dataclass(frozen=True)
class Box:
    high: float
    low: float

    @property
    def width(self) -> float:
        return round(self.high - self.low, 5)


@dataclass
class State:
    """Lo que no se puede volver a preguntar al servidor."""

    night: str = ""
    done: bool = True
    high: float | None = None
    low: float | None = None
    start_balance: float | None = None
    close_price: float | None = None  # precio visto al pedir el cierre de las 12:00
    alerted: str = ""
    results: list[float] = field(default_factory=list)  # últimas operaciones, en veces lo arriesgado


def at(night: date, when: time) -> datetime:
    """Una hora de Nueva York de esa noche; las de antes del mediodía, incluido, son del día siguiente."""
    day = night if when > EXIT else night + timedelta(days=1)
    return datetime.combine(day, when, NEW_YORK).astimezone(UTC)


def night_of(now: datetime) -> date | None:
    """La noche en curso, de domingo a jueves; None si a esta hora no hay nada que hacer."""
    local = now.astimezone(NEW_YORK)
    if local.time() >= WAKE:
        night = local.date()
    elif local.time() < GIVE_UP:
        night = local.date() - timedelta(days=1)
    else:
        return None
    return None if night.weekday() in (4, 5) else night


def make_box(bars: Sequence[Bar]) -> Box | None:
    if len({int(bar.time.timestamp()) // 300 for bar in bars}) < MIN_BUCKETS:
        return None
    return Box(max(bar.high for bar in bars), min(bar.low for bar in bars))


def skip_reason(box: Box | None, previous: Sequence[float]) -> str:
    """Por qué no se opera esta noche; vacío si se opera."""
    if box is None:
        return "sin_datos"
    if len(previous) < NIGHTS:
        return "historico_corto"
    if box.width >= round(median(previous[-NIGHTS:]), 5):
        return "caja_ancha"
    return "caja_minima" if box.width < MIN_BOX else ""


def risk_for(results: Sequence[float]) -> float:
    braked = len(results) >= BRAKE_TRADES and sum(results[-BRAKE_TRADES:]) < BRAKE_R
    return REDUCED_RISK if braked else RISK


def units_for(balance: float, price: float, stop: float, eurusd: float, risk: float, step: int) -> int:
    """Dólares que se compran o venden, hacia abajo hasta el escalón del bróker. `balance`, en euros."""
    by_risk = balance * risk * eurusd * price / abs(price - stop)
    return int(min(by_risk, MAX_LEVERAGE * balance * eurusd) / step + 1e-9) * step


def previous_widths(broker: Broker, night: date) -> list[float]:
    """Anchos de las 20 noches válidas anteriores, de la más antigua a la más reciente."""
    widths: list[float] = []
    for back in range(1, MAX_LOOKBACK_DAYS):
        day = night - timedelta(days=back)
        if day.weekday() not in (4, 5) and (box := make_box(broker.bars(at(day, BOX_START), at(day, BOX_END)))):
            widths.append(box.width)
            if len(widths) == NIGHTS:
                break
    return widths[::-1]


class Night:
    """Una noche, de la caja al cierre. Se puede crear otra vez a mitad y sigue donde estaba."""

    def __init__(self, broker: Broker, night: date, state: State, save: Callable[[State], None],
                 alert: Callable[[str], None]) -> None:
        self.broker, self.night, self.state, self.save, self.alert = broker, night, state, save, alert
        self.box_end, self.last_entry, self.exit = (at(night, t) for t in (BOX_END, LAST_ENTRY, EXIT))

    def run(self) -> None:
        if self.state.night != self.night.isoformat():
            self._start()
        box = self._box()
        if box and self._enter(box):
            self._hold(box)
            self._record(box)
        self.state.done = True
        self.save(self.state)

    def _critical(self, event: str, text: str, **fields: Any) -> None:
        emit(event, level=logging.CRITICAL, **fields)
        self.alert(text)

    def _start(self) -> None:
        """Noche nueva: no debe quedar nada de la anterior."""
        self._cancel_orders()
        for position in self.broker.positions():
            self._critical("position.leftover", "Dólar/yen: había una posición abierta de otra noche y la he cerrado.",
                           units=position.units, side=position.side)
            self.broker.close_position(position)
        self.state.night, self.state.done = self.night.isoformat(), False
        self.state.high = self.state.low = self.state.close_price = self.state.start_balance = None
        self.save(self.state)

    def _box(self) -> Box | None:
        """La caja de esta noche si se opera, guardada para que un reinicio use la misma."""
        if self.state.high is not None and self.state.low is not None:
            return Box(self.state.high, self.state.low)
        if self.broker.now() >= self.last_entry:
            emit("night.skipped", level=logging.WARNING, night=self.state.night, reason="tarde")
            return None
        previous = previous_widths(self.broker, self.night)
        while self.broker.wait(self.box_end + BAR_DELAY) is not None:
            pass
        box = make_box(self.broker.bars(at(self.night, BOX_START), self.box_end))
        reason = skip_reason(box, previous)
        fields: dict[str, Any] = {"night": self.state.night, "high": box and box.high, "low": box and box.low,
                                  "width_pips": box and round(box.width / PIP, 1),
                                  "median_pips": round(median(previous) / PIP, 2) if previous else None}
        if reason or box is None:
            level = logging.WARNING if reason == "historico_corto" else logging.INFO
            emit("night.skipped", level=level, reason=reason, **fields)
            return None
        self.state.high, self.state.low = box.high, box.low
        self.state.start_balance = self.broker.balance()
        self.save(self.state)
        emit("night.box", **fields)
        return box

    def _already_broken(self, box: Box) -> bool:
        """Si se llega tarde y el precio ya rompió la caja, entrar ahora sería otra operación, no la del backtest."""
        now = self.broker.now()
        if now < self.box_end + timedelta(minutes=1):
            return False
        spread = self.broker.quote.ask - self.broker.quote.bid if self.broker.quote else 0.0
        return any(bar.high + spread >= box.high or bar.low <= box.low for bar in self.broker.bars(self.box_end, now))

    def _entered(self) -> bool:
        return bool(self.broker.positions() or self.broker.deals(self.box_end))

    def _cancel_orders(self) -> None:
        for order in self.broker.orders():
            try:
                self.broker.cancel(order)
            except CTraderError as exc:  # se ha ejecutado o ha caducado mientras tanto
                emit("order.cancel_failed", level=logging.WARNING, code=exc.code)

    def _enter(self, box: Box) -> bool:
        """Mantiene las órdenes de entrada hasta que entra una o dan las 03:00."""
        if self._entered():
            return True
        resting, minute = bool(self.broker.orders()), None
        if not resting and self._already_broken(box):
            emit("night.skipped", level=logging.WARNING, night=self.state.night, reason="ruptura_perdida")
            return False
        while (event := self.broker.wait(self.last_entry)) is not None:
            if event == "execution":
                if self._entered():
                    return True
                continue
            quote = self.broker.quote
            if quote is None or self.broker.eurusd is None or minute == (current := int(quote.time.timestamp()) // 60):
                continue
            minute = current
            narrow = quote.ask - quote.bid <= MAX_SPREAD + 1e-9
            if resting and not narrow:
                emit("order.withdrawn", spread_pips=round((quote.ask - quote.bid) / PIP, 2))
                self._cancel_orders()
                resting = False
            elif narrow and not resting:
                try:
                    resting = self._place(box, quote, self.broker.eurusd)
                except CTraderError as exc:
                    self._cancel_orders()
                    if exc.code == "TRADING_BAD_STOPS":  # el precio ha cruzado el nivel mientras se enviaba: a mercado
                        emit("order.crossed", level=logging.WARNING)
                        minute = None
                    else:
                        emit("order.rejected", level=logging.ERROR, code=exc.code)
                if self._entered():
                    return True
        self._cancel_orders()
        if self._entered():
            return True
        emit("night.no_break", night=self.state.night)
        return False

    def _place(self, box: Box, quote: Quote, eurusd: float) -> bool:
        balance, risk = self.broker.balance(), risk_for(self.state.results)
        side = 1 if quote.ask >= box.high else -1 if quote.bid <= box.low else 0
        for order_side in (side,) if side else (1, -1):
            stop, price = (box.low, box.high) if order_side > 0 else (box.high, box.low)
            if side:
                price = quote.ask if side > 0 else quote.bid
            units = units_for(balance, price, stop, eurusd, risk, self.broker.step)
            if units < self.broker.minimum:
                emit("order.too_small", level=logging.WARNING, units=units, minimum=self.broker.minimum)
                return True  # no se reintenta cada minuto
            emit("order.sent", kind="market" if side else "stop", side=order_side, units=units, price=price, stop=stop,
                 risk_pct=risk * 100, balance=balance, bid=quote.bid, ask=quote.ask)
            if side:
                self.broker.market_order(side, units, price, stop)
            else:
                self.broker.stop_order(order_side, units, price, stop, self.last_entry)
        return True

    def _hold(self, box: Box) -> None:
        """Con posición: una sola, con su stop en el otro lado de la caja, hasta que salte o den las 12:00."""
        self._cancel_orders()
        self._protect(box)
        while self.broker.positions():
            event = self.broker.wait(self.exit)
            while event is not None and event != "execution":
                event = self.broker.wait(self.exit)
            if event == "execution":
                self._protect(box)
                continue
            for position in self.broker.positions():
                quote = self.broker.quote
                self.state.close_price = (quote.bid if position.side > 0 else quote.ask) if quote else None
                self.save(self.state)
                emit("order.sent", kind="close", side=-position.side, units=position.units,
                     price=self.state.close_price)
                self._close(position)
            self.broker.wait(self.broker.now() + timedelta(seconds=2))

    def _close(self, position: Position) -> None:
        try:
            self.broker.close_position(position)
        except CTraderError as exc:
            if exc.code not in ("POSITION_NOT_FOUND", "POSITION_NOT_OPEN"):  # el stop acaba de saltar
                raise

    def _protect(self, box: Box) -> None:
        positions = sorted(self.broker.positions(), key=lambda p: p.id)
        if not positions:
            return
        first = positions[0]
        for position in positions[1:]:  # las dos órdenes entraron antes de poder cancelar una
            self._critical("position.duplicated", "Dólar/yen: entraron las dos órdenes; he cerrado la segunda.",
                           units=position.units)
            self._close(position)
        stop = box.low if first.side > 0 else box.high
        if first.stop is not None and abs(first.stop - stop) < PIP / 20:
            return
        try:
            self.broker.set_stop(first, stop)
            emit("position.stop_set", stop=stop, previous=first.stop)
        except CTraderError as exc:
            if exc.code in ("POSITION_NOT_FOUND", "POSITION_NOT_OPEN"):
                return
            emit("position.stop_failed", level=logging.ERROR, code=exc.code, stop=stop, previous=first.stop)
            if first.stop is None:  # sin protección no se queda abierta
                self._critical("position.stop_missing", "Dólar/yen: sin poder poner el stop, he cerrado la posición.",
                               stop=stop)
                self._close(first)

    def _record(self, box: Box) -> None:
        """La operación, con el precio pedido y el ejecutado de cada orden, según las ejecuciones del servidor."""
        deals = self.broker.deals(self.box_end)
        entries = [d for d in deals if d.balance is None]
        if not entries:
            self._critical("trade.unexplained", "Dólar/yen: no encuentro la entrada de la operación de esta noche.")
            return
        entry = entries[0]
        exits = [d for d in deals if d.balance is not None and d.position == entry.position]
        units = sum(d.units for d in exits)
        if not exits:
            self._critical("trade.unexplained", "Dólar/yen: no encuentro el cierre de la operación de esta noche.")
            return
        exit_price = sum(d.price * d.units for d in exits) / units
        stop = box.low if entry.side > 0 else box.high
        by_time = self.state.close_price is not None
        asked_in = float(entry.comment) if entry.comment else None  # el precio pedido viaja en la propia orden
        asked_out = self.state.close_price if by_time else stop
        result = entry.side * (exit_price - entry.price) / abs(entry.price - stop)
        balance = deals[-1].balance if deals[-1].balance is not None else self.broker.balance()
        start = self.state.start_balance or balance
        self.state.results = [*self.state.results, round(result, 4)][-BRAKE_TRADES:]
        emit("trade.closed", night=self.state.night, side=entry.side, units=units, how="hora" if by_time else "stop",
             entry_asked=asked_in, entry_price=entry.price, entry_time=entry.time.isoformat(),
             entry_slippage_pips=round(entry.side * (entry.price - asked_in) / PIP, 2) if asked_in else None,
             exit_asked=asked_out, exit_price=round(exit_price, 5), exit_time=exits[-1].time.isoformat(),
             exit_slippage_pips=round(entry.side * (asked_out - exit_price) / PIP, 2) if asked_out else None,
             r=round(result, 4), profit=round(balance - start, 2), result_pct=round((balance / start - 1) * 100, 4),
             balance=balance)


def load_state(path: Path) -> State:
    return State(**json.loads(path.read_text())) if path.exists() else State()


def save_state(state: State, path: Path) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(asdict(state)))
    temporary.replace(path)


def notify(text: str) -> None:
    subprocess.run([sys.executable, str(ROOT / "scripts/notify.py"), text], timeout=120, check=False)


def connect() -> tuple[ctrader.Connection, ctrader.Broker]:
    credentials = ctrader.load_credentials()
    connection = ctrader.Connection()
    try:
        return connection, ctrader.Broker("USDJPY", LABEL, connection, credentials)
    except BaseException:
        connection.close()
        raise


def check() -> int:
    """Primera conexión: todo lo que el bot va a leer, sin enviar órdenes."""
    connection, broker = connect()
    try:
        night = night_of(broker.now()) or broker.now().astimezone(NEW_YORK).date()
        widths = previous_widths(broker, night)
        broker.wait(broker.now() + timedelta(seconds=5))
        print(f"Cuenta demo confirmada. Saldo: {broker.balance():.2f}")
        print(f"Precio: {broker.quote}. EUR/USD: {broker.eurusd}")
        print(f"Escalón {broker.step} $, mínimo {broker.minimum} $, cambio de divisa {broker.conversion_fee_pct} %")
        print(f"Cajas anteriores (pips): {[round(w / PIP, 1) for w in widths]}")
        print(f"Posiciones: {broker.positions()}. Órdenes: {broker.orders()}")
    finally:
        connection.close()
    return 0


def run_night(night: date, state: State, state_path: Path) -> int:
    def alert(text: str) -> None:
        if state.alerted != f"{night} {text}":  # cron reintenta cada 10 minutos: un aviso por noche y motivo
            state.alerted = f"{night} {text}"
            save_state(state, state_path)
            notify(text)

    emit("run.started", night=night.isoformat())
    failures = 0
    while night_of(datetime.now(UTC)) == night:
        connection = None
        try:
            connection, broker = connect()
            emit("connection.connected")
            Night(broker, night, state, lambda s: save_state(s, state_path), alert).run()
            return 0
        except NotDemoAccountError as exc:
            emit("guard.refused", level=logging.CRITICAL, reason=str(exc))
            alert("Dólar/yen: cTrader no confirma que la cuenta sea demo, así que no opero.")
            return 78
        except ctrader.CONNECTION_ERRORS as exc:
            failures += 1
            emit("connection.lost", level=logging.WARNING, reason=type(exc).__name__, attempt=failures)
            if failures == 15:
                alert("Dólar/yen: llevo un rato sin poder conectar con cTrader. Sigo intentándolo.")
            clock.sleep(RETRY_S)
        finally:
            if connection:
                connection.close()
    emit("run.interrupted", level=logging.ERROR, night=night.isoformat())
    return 1


def main(argv: list[str]) -> int:
    if argv == ["--comprobar"]:
        return check()
    if argv:
        print(__doc__)
        return 2
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    state_path = LOG_DIR / "estado.json"
    with (LOG_DIR / "bloqueo").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0  # la noche ya la lleva otro proceso
        night, state = night_of(datetime.now(UTC)), load_state(state_path)
        if night is None or (state.night == night.isoformat() and state.done):
            return 0
        setup_logging(LOG_DIR, LOG_DAYS)
        try:
            return run_night(night, state, state_path)
        except Exception as exc:
            emit("run.failed", level=logging.ERROR, exc_info=True, reason=type(exc).__name__)
            text = f"Dólar/yen: el bot ha fallado ({type(exc).__name__}). Lo reintento en 10 minutos."
            if state.alerted != f"{night} {text}":
                state.alerted = f"{night} {text}"
                save_state(state, state_path)
                notify(text)
            return 1
