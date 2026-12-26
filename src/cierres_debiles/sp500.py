"""Cierres débiles del S&P 500, en una cuenta demo de cTrader. Comparte cuenta con el dólar/yen, pero no sus posiciones.

Reglas (ficha 11, versión solo con el S&P 500; hora de Nueva York):
- Cada sesión de la bolsa se mira una vez, a las 15:55 (a las 12:55 si cierra a las 13:00): posición = (precio - mínimo)
  / (máximo - mínimo), con el precio de venta (bid) y contando desde las 9:30 hasta ese momento.
- Sin posición y por debajo de 0,20: compra a mercado. Con posición y por encima de 0,5: vende a mercado. El día de la
  compra no se vende.
- Solo compras y una posición. Sin stop, objetivo ni límite de días, a propósito: la prueba se hizo así.
- Tamaño: hasta 1 vez el saldo, hacia abajo hasta el escalón del bróker.

Cron lo lanza cada 10 minutos y sale enseguida si no toca. La posición abierta la guarda el servidor y se reconoce por
su etiqueta; log/sp500/estado.json solo guarda si el día está hecho y los datos de la entrada para el registro.

    venv/bin/python src/sp500.py               la sesión de hoy (envía órdenes a la cuenta demo)
    venv/bin/python src/sp500.py --comprobar   conecta, comprueba que es demo y enseña lo que leería; sin órdenes
"""

from __future__ import annotations

import fcntl
import json
import logging
import subprocess
import sys
import time as clock
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

from brokers import ctrader
from brokers.ctrader import Bar, CTraderError, Deal, Position, Quote
from cierres_debiles.calendario import OPEN, close_of, previous_session
from demo_guard import NotDemoAccountError
from events import emit, setup_logging

ROOT = Path(__file__).resolve().parents[2]
LOG_DIR = ROOT / "log/sp500"
LOG_DAYS = 800  # la comparación con el backtest necesita todas las operaciones de la demo
NEW_YORK = ZoneInfo("America/New_York")
SYMBOL, LABEL = "US500", "sp500-cierres"
UNITS_PER_INDEX = 100  # se trabaja en centésimas de índice: el mínimo del bróker es una fracción

BUY_BELOW, SELL_ABOVE = 0.20, 0.5
CHECK_BEFORE = timedelta(minutes=5)
WAKE_BEFORE = timedelta(minutes=20)
MIN_COVERAGE = 0.9  # parte de los minutos de la sesión que deben tener precio
BAR_DELAY = timedelta(seconds=2)  # lo que tarda en estar la última vela
MAX_QUOTE_AGE = timedelta(minutes=1)
FILL_WAIT = timedelta(seconds=15)
LOOKBACK = timedelta(days=6)  # para encontrar un cierre del bróker; cTrader da como mucho una semana por petición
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
    def market_order(self, side: int, units: int, price: float, stop: float | None) -> None: ...
    def close_position(self, position: Position) -> None: ...
    def deals(self, since: datetime) -> list[Deal]: ...


class NotReadyError(RuntimeError):
    """Falta algo para decidir u operar. Se reintenta hasta el cierre."""


@dataclass
class State:
    day: str = ""
    done: bool = True
    alerted: str = ""
    position: int | None = None  # la que había en la última revisión
    entry_asked: float | None = None
    entry_price: float | None = None
    entry_mid: float | None = None  # entre compra y venta: contra él se mide lo que cuesta cada orden
    entry_balance: float | None = None
    entry_eurusd: float | None = None
    exit_mid: float | None = None
    exit_asked: float | None = None  # se guarda antes de vender: si el proceso se corta, falta apuntar la venta


@dataclass(frozen=True)
class Session:
    day: date
    start: datetime
    check: datetime
    close: datetime


def session_of(day: date) -> Session | None:
    closes = close_of(day)
    if closes is None:
        return None

    def utc(when: time) -> datetime:
        return datetime.combine(day, when, NEW_YORK).astimezone(UTC)

    return Session(day, utc(OPEN), utc(closes) - CHECK_BEFORE, utc(closes))


def session_now(now: datetime) -> Session | None:
    """La sesión que toca atender ahora; None si no hay nada que hacer."""
    session = session_of(now.astimezone(NEW_YORK).date())
    return session if session and session.close - WAKE_BEFORE <= now < session.close else None


def range_position(bars: Sequence[Bar], price: float) -> float:
    """0 en el mínimo de la sesión y 1 en el máximo; 0,5 si no se ha movido, que no compra ni vende."""
    high, low = max(price, *(bar.high for bar in bars)), min(price, *(bar.low for bar in bars))
    return (price - low) / (high - low) if high > low else 0.5


def units_for(balance: float, price: float, eurusd: float, step: int) -> int:
    """Centésimas de índice que se compran con 1 vez el saldo. `balance`, en euros."""
    return int(balance * eurusd / price * UNITS_PER_INDEX / step + 1e-9) * step


class Day:
    """La revisión de una sesión. Se puede repetir: no compra ni vende dos veces el mismo día."""

    def __init__(self, broker: Broker, session: Session, state: State, save: Callable[[State], None],
                 alert: Callable[[str], None]) -> None:
        self.broker, self.session, self.state, self.save, self.alert = broker, session, state, save, alert

    def run(self) -> None:
        self._wait_until(self.session.check + BAR_DELAY)
        if self.state.exit_asked is not None and self._exits():  # la venta salió y el proceso se cortó
            self._finish_sale()
        elif any(deal.balance is None for deal in self.broker.deals(self.session.start)):  # lo mismo, tras la compra
            self._remember(self.broker.positions())
        else:
            self.state.exit_asked = None
            self._decide()
        self.state.done = True
        self.save(self.state)

    def _wait_until(self, when: datetime) -> None:
        while self.broker.wait(when) is not None:
            pass

    def _remember(self, positions: Sequence[Position]) -> None:
        self.state.position = positions[0].id if positions else None

    def _prices(self) -> tuple[Quote, float]:
        """El precio del momento y el del euro. Fuera de horario el servidor da el último, que no sirve."""
        deadline = self.broker.now() + FILL_WAIT
        while True:
            quote, eurusd = self.broker.quote, self.broker.eurusd
            if quote and eurusd and self.broker.now() - quote.time <= MAX_QUOTE_AGE:
                return quote, eurusd
            if self.broker.wait(deadline) is None:
                raise NotReadyError("sin precio")

    def _decide(self) -> None:
        bars = self.broker.bars(self.session.start, self.session.check)
        expected = (self.session.check - self.session.start) / timedelta(minutes=1)
        if len(bars) < MIN_COVERAGE * expected:
            raise NotReadyError(f"solo {len(bars)} de {expected:.0f} minutos")
        positions = self.broker.positions()
        if self.state.position is not None and not positions:
            emit("position.vanished", level=logging.CRITICAL, day=self.state.day, position=self.state.position)
            self.alert("S&P 500: la posición se ha cerrado sin que yo la vendiera. Mira en cTrader el motivo.")
            self._record_exit("broker")
        self._remember(positions)
        self.save(self.state)
        quote, eurusd = self._prices()
        value = range_position(bars, quote.bid)
        action = "none"
        if positions and value > SELL_ABOVE:
            action = "sell"
        elif not positions and value < BUY_BELOW:
            action = "buy"
        emit("session.checked", day=self.state.day, range_position=round(value, 4), action=action, bid=quote.bid,
             ask=quote.ask, spread=round(quote.ask - quote.bid, 3), high=max(bar.high for bar in bars),
             low=min(bar.low for bar in bars), minutes=len(bars),
             late_s=round((self.broker.now() - self.session.check).total_seconds()),
             positions=[{"units": p.units, "entry": p.entry, "swap": p.swap} for p in positions])
        if action == "sell":
            self._sell(positions, quote)
        elif action == "buy":
            self._buy(quote, eurusd)

    def _buy(self, quote: Quote, eurusd: float) -> None:
        balance = self.broker.balance()
        units = units_for(balance, quote.ask, eurusd, self.broker.step)
        if units < self.broker.minimum:
            emit("order.too_small", level=logging.WARNING, units=units, minimum=self.broker.minimum, balance=balance)
            self.alert("S&P 500: había señal de compra, pero el saldo no llega al tamaño mínimo.")
            return
        self.state.entry_asked, self.state.entry_balance = quote.ask, balance
        self.state.entry_eurusd, self.state.entry_mid = eurusd, (quote.bid + quote.ask) / 2
        self.save(self.state)
        emit("order.sent", kind="open", side=1, units=units, price=quote.ask, balance=balance, eurusd=eurusd,
             leverage=round(units / UNITS_PER_INDEX * quote.ask / (balance * eurusd), 3))
        self.broker.market_order(1, units, quote.ask, None)
        self._until(lambda: bool(self.broker.positions()), "la compra no consta")
        [position, *_] = self.broker.positions()
        self.state.position, self.state.entry_price = position.id, position.entry
        emit("trade.opened", day=self.state.day, units=position.units, entry_asked=quote.ask,
             entry_price=position.entry, entry_slippage=round(position.entry - quote.ask, 3))

    def _sell(self, positions: Sequence[Position], quote: Quote) -> None:
        self.state.exit_asked, self.state.entry_price = quote.bid, positions[0].entry
        self.state.exit_mid = (quote.bid + quote.ask) / 2
        self.save(self.state)
        for position in positions:
            emit("order.sent", kind="close", side=-1, units=position.units, price=quote.bid)
            self.broker.close_position(position)
        self._finish_sale()

    def _finish_sale(self) -> None:
        for position in self.broker.positions() if self._exits() else []:  # la venta quedó a medias
            self.broker.close_position(position)
        self._until(lambda: not self.broker.positions(), "la venta no consta")
        self._record_exit("signal")

    def _exits(self) -> list[Deal]:
        return [deal for deal in self.broker.deals(self.broker.now() - LOOKBACK)
                if deal.balance is not None and deal.position == self.state.position]

    def _until(self, ready: Callable[[], bool], problem: str) -> None:
        deadline = self.broker.now() + FILL_WAIT
        while not ready():
            event = self.broker.wait(deadline)
            while event is not None and event != "execution":
                event = self.broker.wait(deadline)
            if event is None and not ready():
                raise NotReadyError(problem)

    def _record_exit(self, how: str) -> None:
        """La operación cerrada. El resultado sale de su propio cierre: el saldo también lo mueve el dólar/yen."""
        exits = self._exits()
        if not exits:
            emit("trade.unexplained", level=logging.CRITICAL, day=self.state.day, position=self.state.position)
            self.alert("S&P 500: no encuentro el cierre de la última operación, así que falta en el registro.")
            self._clear()
            return
        units = sum(deal.units for deal in exits)
        price = sum(deal.price * deal.units for deal in exits) / units
        gross, swap, commission = (sum(getattr(deal, key) for deal in exits) for key in ("gross", "swap", "commission"))
        profit = gross + swap + commission
        state = self.state
        invested = (units / UNITS_PER_INDEX * state.entry_asked / state.entry_eurusd
                    if state.entry_asked and state.entry_eurusd else None)
        cost = None  # horquilla y deslizamiento, de media por orden; el backtest supone un 0,01 %
        if state.entry_price and state.entry_mid and state.exit_mid:
            cost = (state.entry_price / state.entry_mid - price / state.exit_mid) / 2 * 100
        emit("trade.closed", day=state.day, how=how, units=units, entry_asked=state.entry_asked,
             entry_price=state.entry_price, exit_asked=state.exit_asked, exit_price=round(price, 3),
             exit_time=exits[-1].time.isoformat(),
             exit_slippage=round(state.exit_asked - price, 3) if state.exit_asked else None,
             gross=round(gross, 2), swap=round(swap, 2), commission=round(commission, 2), profit=round(profit, 2),
             result_pct=round(profit / state.entry_balance * 100, 4) if state.entry_balance else None,
             result_1x_pct=round(profit / invested * 100, 4) if invested else None,
             order_cost_pct=round(cost, 4) if cost is not None else None, balance=exits[-1].balance)
        self._clear()

    def _clear(self) -> None:
        state = self.state
        state.position = state.exit_mid = state.exit_asked = None
        state.entry_asked = state.entry_price = state.entry_mid = state.entry_balance = state.entry_eurusd = None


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
        return connection, ctrader.Broker(SYMBOL, LABEL, connection, credentials, unit=1)
    except BaseException:
        connection.close()
        raise


def check() -> int:
    """Todo lo que el bot va a leer, sin enviar órdenes."""
    connection, broker = connect()
    try:
        now = broker.now()
        day = now.astimezone(NEW_YORK).date()
        session = session_of(day)
        if session is None or session.check > now:
            session = session_of(previous_session(day))
        assert session is not None
        broker.wait(now + timedelta(seconds=5))
        bars, balance = broker.bars(session.start, session.check), broker.balance()
        print(f"Cuenta demo confirmada. Saldo: {balance:.2f}")
        print(f"Precio: {broker.quote}. EUR/USD: {broker.eurusd}")
        print(f"Escalón {broker.step / UNITS_PER_INDEX} índices, mínimo {broker.minimum / UNITS_PER_INDEX}")
        print(f"Última revisión, {session.check.astimezone(NEW_YORK)}: {len(bars)} minutos")
        if bars:
            print(f"Máximo {max(b.high for b in bars)}, mínimo {min(b.low for b in bars)}")
        if broker.quote and broker.eurusd:
            units = units_for(balance, broker.quote.ask, broker.eurusd, broker.step)
            print(f"Compraría {units / UNITS_PER_INDEX} índices")
        print(f"Posiciones: {broker.positions()}")
    finally:
        connection.close()
    return 0


def run_day(session: Session, state: State, state_path: Path) -> int:
    def alert(text: str) -> None:
        if state.alerted != f"{session.day} {text}":  # se reintenta varias veces: un aviso por día y motivo
            state.alerted = f"{session.day} {text}"
            save_state(state, state_path)
            notify(text)

    if state.day != session.day.isoformat():
        if state.day and state.day < previous_session(session.day).isoformat():
            emit("session.missed", level=logging.WARNING, last=state.day)
            alert(f"S&P 500: hubo sesiones sin revisar después del {state.day}.")
        state.day, state.done = session.day.isoformat(), False
        save_state(state, state_path)
    emit("run.started", day=state.day)
    problem = ""
    while datetime.now(UTC) < session.close:
        connection = None
        try:
            connection, broker = connect()
            Day(broker, session, state, lambda s: save_state(s, state_path), alert).run()
            return 0
        except NotDemoAccountError as exc:
            emit("guard.refused", level=logging.CRITICAL, reason=str(exc))
            alert("S&P 500: cTrader no confirma que la cuenta sea demo, así que no opero.")
            return 78
        except (CTraderError, NotReadyError, *ctrader.CONNECTION_ERRORS) as exc:
            problem = str(exc) if isinstance(exc, CTraderError | NotReadyError) else type(exc).__name__
            emit("run.retry", level=logging.WARNING, reason=problem)
            clock.sleep(RETRY_S)
        finally:
            if connection:
                connection.close()
    emit("run.interrupted", level=logging.ERROR, day=state.day, reason=problem)
    alert(f"S&P 500: la revisión de hoy no se ha completado ({problem}). Si había posición, sigue abierta.")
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
            return 0  # ya la lleva otro proceso
        session, state = session_now(datetime.now(UTC)), load_state(state_path)
        if session is None or (state.day == session.day.isoformat() and state.done):
            return 0
        setup_logging(LOG_DIR, LOG_DAYS)
        try:
            return run_day(session, state, state_path)
        except Exception as exc:
            emit("run.failed", level=logging.ERROR, exc_info=True, reason=type(exc).__name__)
            text = f"S&P 500: el bot ha fallado ({type(exc).__name__}). Revísalo antes del cierre."
            if state.alerted != f"{session.day} {text}":
                state.alerted = f"{session.day} {text}"
                save_state(state, state_path)
                notify(text)
            return 1
