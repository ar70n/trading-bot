"""Gotobi: comprar euros contra yenes la noche anterior a los días de pago de Japón, en una cuenta demo de cTrader.

Comparte cuenta con el dólar/yen y el S&P 500, pero no sus posiciones ni su capital. Reglas (ficha 02, versión sin los
lunes; hora UTC todo el año):
- Día gotobi: 5, 10, 15, 20, 25 o 30, o el día hábil de Japón anterior. Los que caen en lunes no se operan.
- Entrada: compra a mercado a las 15:55 de la víspera. Con más de 3 pips de horquilla espera hasta las 16:10, el mismo
  margen que admitía la prueba, y después lo deja pasar.
- Salida: a las 00:55, gane o pierda. Stop de 60 pips.
- Tamaño: arriesga hasta el stop un 1 % de su propio capital, hacia abajo hasta el escalón del bróker. El capital
  empieza en 1.000 € y solo lo mueven sus operaciones.

Cron lo lanza cada 10 minutos y sale enseguida si no toca. Entre la compra y la venta no hay ningún proceso: el stop lo
guarda el servidor. Lo demás está en log/eurjpy/estado.json.

    venv/bin/python src/eurjpy.py               lo que toque ahora (envía órdenes a la cuenta demo)
    venv/bin/python src/eurjpy.py --comprobar   conecta, comprueba que es demo y enseña lo que leería; sin órdenes
"""

from __future__ import annotations

import fcntl
import json
import logging
import subprocess
import sys
import time as clock
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Literal, Protocol

from brokers import ctrader
from brokers.ctrader import CTraderError, Deal, Position, Quote
from demo_guard import NotDemoAccountError
from events import emit, setup_logging
from gotobi.calendario import is_traded, next_traded, previous_traded

ROOT = Path(__file__).resolve().parents[2]
LOG_DIR = ROOT / "log/eurjpy"
LOG_DAYS = 800  # la comparación con el backtest necesita todas las operaciones de la demo
SYMBOL, LABEL = "EURJPY", "eurjpy-gotobi"
PIP = 0.01

ENTRY, EXIT = time(15, 55), time(0, 55)
ENTRY_MARGIN = timedelta(minutes=15)
STOP = 60 * PIP
MAX_SPREAD = 3 * PIP
START_CAPITAL, RISK = 1000.0, 0.01  # euros
WAKE = timedelta(minutes=10)
MAX_QUOTE_AGE = timedelta(minutes=1)
FILL_WAIT = timedelta(seconds=15)
LATE_EXIT = timedelta(minutes=5)
EXIT_TRIES = timedelta(minutes=9)  # después sigue el proceso siguiente de cron
CLOCK_MARGIN = timedelta(minutes=1)  # el reloj del bróker puede ir algo por detrás del nuestro
LOOKBACK = timedelta(days=6)  # cTrader da como mucho una semana de ejecuciones por petición
RETRY_S = 20
GONE = ("POSITION_NOT_FOUND", "POSITION_NOT_OPEN")  # el stop acaba de saltar

Task = Literal["enter", "exit"]


class Broker(Protocol):
    step: int
    minimum: int
    quote: Quote | None

    def now(self) -> datetime: ...
    def wait(self, until: datetime) -> Quote | str | None: ...
    def positions(self) -> list[Position]: ...
    def market_order(self, side: int, units: int, price: float, stop: float | None) -> None: ...
    def set_stop(self, position: Position, stop: float) -> None: ...
    def close_position(self, position: Position) -> None: ...
    def deals(self, since: datetime) -> list[Deal]: ...


class NotReadyError(RuntimeError):
    """Falta algo para operar. Se reintenta mientras quede tiempo."""


@dataclass
class State:
    day: str = ""  # último gotobi atendido
    entered: bool = True  # su entrada está resuelta: comprado o descartado
    open: bool = False  # se ha enviado una compra y falta apuntar su venta
    alerted: str = ""
    capital: float = START_CAPITAL
    position: int | None = None
    units: int | None = None
    entry_asked: float | None = None
    entry_price: float | None = None
    exit_asked: float | None = None  # se guarda antes de vender: distingue la venta de las 00:55 del stop


def entry_time(day: date) -> datetime:
    return datetime.combine(day - timedelta(days=1), ENTRY, UTC)


def exit_time(day: date) -> datetime:
    return datetime.combine(day, EXIT, UTC)


def task_now(now: datetime, state: State) -> tuple[Task, date] | None:
    """Qué toca hacer ahora, y de qué gotobi. Una posición sin vender va antes que una compra nueva."""
    if state.open:
        day = date.fromisoformat(state.day)
        if now >= exit_time(day) - WAKE:
            return "exit", day
        return ("enter", day) if not state.entered and now < entry_time(day) + ENTRY_MARGIN else None
    day = now.date() + timedelta(days=1)
    waiting = entry_time(day) - WAKE <= now < entry_time(day) + ENTRY_MARGIN
    handled = state.day == day.isoformat() and state.entered
    return ("enter", day) if waiting and is_traded(day) and not handled else None


def last_due(now: datetime) -> date:
    """El último gotobi cuya hora de compra ya ha pasado."""
    day = now.date() + timedelta(days=1)
    return day if is_traded(day) and now >= entry_time(day) + ENTRY_MARGIN else previous_traded(day)


def units_for(capital: float, price: float, step: int) -> int:
    """Euros que se compran para perder un 1 % en el stop. El precio pasa a euros la pérdida, que es en yenes."""
    return int(capital * RISK * price / STOP / step + 1e-9) * step


class Trade:
    """La compra o la venta de un gotobi. Las dos se pueden repetir: ninguna orden sale dos veces."""

    def __init__(self, broker: Broker, day: date, state: State, save: Callable[[State], None],
                 alert: Callable[[str], None]) -> None:
        self.broker, self.day, self.state, self.save, self.alert = broker, day, state, save, alert

    def run(self, task: Task) -> None:
        if task == "enter":
            self._enter()
        else:
            self._exit()
        self.save(self.state)

    def _opening(self) -> Deal | None:
        """La compra de este gotobi, según las ejecuciones del servidor."""
        since = max(entry_time(self.day) - CLOCK_MARGIN, self.broker.now() - LOOKBACK)
        return next((deal for deal in self.broker.deals(since) if deal.balance is None), None)

    def _critical(self, event: str, text: str) -> None:
        emit(event, level=logging.CRITICAL, day=self.state.day, position=self.state.position)
        self.alert(text)

    # --- Compra ---

    def _enter(self) -> None:
        entry = entry_time(self.day)
        while self.broker.wait(entry) is not None:
            pass
        if self._opening() or self._buy(entry + ENTRY_MARGIN):
            self._confirm()
        self.state.entered = True

    def _narrow_quote(self, until: datetime) -> Quote | None:
        """Un precio reciente con la horquilla dentro del límite; None si no llega a tiempo."""
        while True:
            quote = self.broker.quote
            fresh = quote is not None and self.broker.now() - quote.time <= MAX_QUOTE_AGE
            if quote and fresh and quote.ask - quote.bid <= MAX_SPREAD + 1e-9:
                return quote
            if self.broker.wait(until) is None:
                if not fresh:
                    raise NotReadyError("sin precio")
                return None

    def _buy(self, until: datetime) -> bool:
        quote = self._narrow_quote(until)
        if quote is None:
            emit("gotobi.skipped", level=logging.WARNING, day=self.state.day, reason="horquilla")
            return False
        units = units_for(self.state.capital, quote.ask, self.broker.step)
        if units < self.broker.minimum:
            emit("order.too_small", level=logging.WARNING, units=units, minimum=self.broker.minimum,
                 capital=self.state.capital)
            self.alert("Gotobi: tocaba comprar, pero su capital no llega al tamaño mínimo.")
            return False
        self.state.open, self.state.entry_asked = True, quote.ask
        self.save(self.state)
        emit("order.sent", kind="open", side=1, units=units, price=quote.ask, stop_pips=round(STOP / PIP),
             risk_pct=RISK * 100, capital=self.state.capital, bid=quote.bid, ask=quote.ask,
             late_s=round((self.broker.now() - entry_time(self.day)).total_seconds()))
        self.broker.market_order(1, units, quote.ask, quote.ask - STOP)
        return True

    def _confirm(self) -> None:
        """Comprueba que la compra consta y que lleva su stop."""
        self._until(lambda: self._opening() is not None, "la compra no consta")
        deal, state = self._opening(), self.state
        assert deal is not None
        state.open, state.position, state.units, state.entry_price = True, deal.position, deal.units, deal.price
        self.save(state)
        for position in self.broker.positions():
            if position.id != deal.position:
                self._critical("position.unexpected", "Gotobi: había otra posición con mi etiqueta y la he cerrado.")
                self._close(position)
                continue
            state.units, state.entry_price = position.units, position.entry
            if position.stop is None:
                self._protect(position)
        emit("trade.opened", day=state.day, units=state.units, entry_asked=state.entry_asked,
             entry_price=state.entry_price, entry_time=deal.time.isoformat(),
             entry_slippage_pips=self._pips(state.entry_price, state.entry_asked))

    def _protect(self, position: Position) -> None:
        try:
            self.broker.set_stop(position, round(position.entry - STOP, 3))
        except CTraderError as exc:
            if exc.code not in GONE:  # sin protección no se queda abierta
                self._critical("position.stop_missing", "Gotobi: sin poder poner el stop, he cerrado la posición.")
                self._close(position)

    # --- Venta ---

    def _exit(self) -> None:
        exit_at = exit_time(self.day)
        while self.broker.wait(exit_at) is not None:
            pass
        if self.state.position is None:  # la compra salió y el proceso se cortó antes de verla
            if deal := self._opening():
                self.state.position, self.state.entry_price = deal.position, deal.price
        if positions := self.broker.positions():
            self._sell(positions, late=self.broker.now() - exit_at > LATE_EXIT)
        exits = [d for d in self.broker.deals(self.broker.now() - LOOKBACK)
                 if d.balance is not None and d.position == self.state.position]
        if exits:
            self._record(exits)
        elif self.state.position is None:
            emit("gotobi.not_bought", level=logging.WARNING, day=self.state.day)  # el bróker rechazó la compra
        else:
            self._critical("trade.unexplained", "Gotobi: no encuentro el cierre de la última operación, así que falta "
                                                "en el registro.")
        state = self.state
        state.open, state.entered = False, True
        state.position = state.units = state.entry_asked = state.entry_price = state.exit_asked = None

    def _sell(self, positions: list[Position], late: bool) -> None:
        self._until(lambda: self.broker.quote is not None, "sin precio")
        assert self.broker.quote is not None
        self.state.exit_asked = self.broker.quote.bid
        self.save(self.state)
        for position in positions:
            emit("order.sent", kind="close", side=-1, units=position.units, price=self.state.exit_asked)
            self._close(position)
        self._until(lambda: not self.broker.positions(), "la venta no consta")
        if late:
            self._critical("position.closed_late", "Gotobi: he vendido más tarde de las 00:55 UTC.")

    def _close(self, position: Position) -> None:
        try:
            self.broker.close_position(position)
        except CTraderError as exc:
            if exc.code not in GONE:
                raise

    def _until(self, ready: Callable[[], bool], problem: str) -> None:
        deadline = self.broker.now() + FILL_WAIT
        while not ready():
            event = self.broker.wait(deadline)
            while event is not None and event != "execution" and not ready():
                event = self.broker.wait(deadline)
            if event is None and not ready():
                raise NotReadyError(problem)

    @staticmethod
    def _pips(high: float | None, low: float | None) -> float | None:
        return round((high - low) / PIP, 2) if high is not None and low is not None else None

    def _record(self, exits: list[Deal]) -> None:
        """La operación cerrada. El resultado sale de su propio cierre: el saldo también lo mueven los otros bots."""
        state = self.state
        units = sum(d.units for d in exits)
        price = sum(d.price * d.units for d in exits) / units
        gross, swap, commission = (sum(getattr(d, key) for d in exits) for key in ("gross", "swap", "commission"))
        profit, before = gross + swap + commission, state.capital
        stop = state.entry_price - STOP if state.entry_price is not None else None
        how, asked = "hora", state.exit_asked
        if asked is None:
            asked, how = stop, "stop"
            if stop is None or price > stop + 2 * PIP:
                asked, how = None, "broker"
                self._critical("position.vanished", "Gotobi: la posición se ha cerrado antes de hora sin llegar al "
                                                    "stop. Mira en cTrader el motivo.")
        state.capital = round(before + profit, 2)
        emit("trade.closed", day=state.day, side=1, units=units, how=how, entry_asked=state.entry_asked,
             entry_price=state.entry_price, entry_slippage_pips=self._pips(state.entry_price, state.entry_asked),
             exit_asked=round(asked, 3) if asked is not None else None, exit_price=round(price, 5),
             exit_time=exits[-1].time.isoformat(), exit_slippage_pips=self._pips(asked, price),
             r=round((price - state.entry_price) / STOP, 4) if state.entry_price is not None else None,
             gross=round(gross, 2), swap=round(swap, 2), commission=round(commission, 2), profit=round(profit, 2),
             result_pct=round(profit / before * 100, 4), capital=state.capital, balance=exits[-1].balance)


def load_state(path: Path) -> State:
    return State(**json.loads(path.read_text())) if path.exists() else State()


def save_state(state: State, path: Path) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(asdict(state)))
    temporary.replace(path)


def notify(text: str) -> None:
    subprocess.run([sys.executable, str(ROOT / "scripts/notify.py"), text], timeout=120, check=False)


def alert_once(text: str, state: State, state_path: Path) -> None:
    """Se reintenta varias veces: un aviso por gotobi y motivo."""
    if state.alerted != f"{state.day} {text}":
        state.alerted = f"{state.day} {text}"
        save_state(state, state_path)
        notify(text)


def connect() -> tuple[ctrader.Connection, ctrader.Broker]:
    credentials = ctrader.load_credentials()
    connection = ctrader.Connection()
    try:
        return connection, ctrader.Broker(SYMBOL, LABEL, connection, credentials)
    except BaseException:
        connection.close()
        raise


def check() -> int:
    """Todo lo que el bot va a leer, sin enviar órdenes."""
    connection, broker = connect()
    try:
        broker.wait(broker.now() + timedelta(seconds=5))
        capital, quote = load_state(LOG_DIR / "estado.json").capital, broker.quote
        print(f"Cuenta demo confirmada. Saldo: {broker.balance():.2f}. Capital de gotobi: {capital:.2f}")
        print(f"Precio: {quote}")
        print(f"Escalón {broker.step} €, mínimo {broker.minimum} €, cambio de divisa {broker.conversion_fee_pct} %")
        if quote:
            print(f"Horquilla {(quote.ask - quote.bid) / PIP:.2f} pips. "
                  f"Compraría {units_for(capital, quote.ask, broker.step)} €")
        day = last_due(broker.now())
        for _ in range(3):
            day = next_traded(day)
            print(f"Gotobi {day}: compra {entry_time(day):%d/%m %H:%M} UTC, vende {exit_time(day):%d/%m %H:%M} UTC")
        print(f"Posiciones: {broker.positions()}")
    finally:
        connection.close()
    return 0


def run_task(task: Task, day: date, state: State, state_path: Path) -> int:
    if task == "enter" and state.day != day.isoformat():
        state.day, state.entered = day.isoformat(), False
        save_state(state, state_path)
    emit("run.started", task=task, day=state.day)
    deadline = entry_time(day) + ENTRY_MARGIN if task == "enter" else max(
        datetime.now(UTC), exit_time(day)) + EXIT_TRIES
    problem = ""
    while datetime.now(UTC) < deadline:
        connection = None
        try:
            connection, broker = connect()
            Trade(broker, day, state, lambda s: save_state(s, state_path),
                  lambda text: alert_once(text, state, state_path)).run(task)
            return 0
        except NotDemoAccountError as exc:
            emit("guard.refused", level=logging.CRITICAL, reason=str(exc))
            alert_once("Gotobi: cTrader no confirma que la cuenta sea demo, así que no opero.", state, state_path)
            return 78
        except (CTraderError, NotReadyError, *ctrader.CONNECTION_ERRORS) as exc:
            problem = str(exc) if isinstance(exc, CTraderError | NotReadyError) else type(exc).__name__
            emit("run.retry", level=logging.WARNING, task=task, reason=problem)
            clock.sleep(RETRY_S)
        finally:
            if connection:
                connection.close()
    emit("run.interrupted", level=logging.ERROR, task=task, day=state.day, reason=problem)
    text = (f"Gotobi: la compra de hoy no se ha completado ({problem})." if task == "enter" else
            f"Gotobi: no consigo vender ({problem}). La posición conserva su stop y lo reintento cada 10 minutos.")
    alert_once(text, state, state_path)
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
            return 0  # ya lo lleva otro proceso
        now, state = datetime.now(UTC), load_state(state_path)
        task, due = task_now(now, state), last_due(now).isoformat()
        missed = bool(state.day) and not state.open and state.day < due
        if task is None and not missed:
            return 0
        setup_logging(LOG_DIR, LOG_DAYS)
        if missed:
            emit("gotobi.missed", level=logging.WARNING, last=state.day, missed=due)
            state.day, state.entered = due, True
            alert_once(f"Gotobi: no estaba en marcha para comprar el gotobi del {due}.", state, state_path)
            save_state(state, state_path)
        if task is None:
            return 0
        try:
            return run_task(*task, state, state_path)
        except Exception as exc:
            emit("run.failed", level=logging.ERROR, exc_info=True, task=task[0], reason=type(exc).__name__)
            alert_once(f"Gotobi: el bot ha fallado ({type(exc).__name__}). Lo reintento en 10 minutos.", state,
                       state_path)
            return 1
