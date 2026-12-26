"""Estrategia "Systematic market structure trading strategy" (Critical Trading), del AFL de `docs/acciones_afl.txt`.

Se ejecuta una vez al día antes de la apertura (cron a las 10:00 de Madrid), con barras hasta el cierre de ayer:

- Entrada: Market-on-Open (tif='OPG'), que se ejecuta en la apertura de hoy con el bot ya desconectado.
- Stop: hijo GTC de la MOO, a `close - SLatentry` (3 × ATR(20) de la víspera, una distancia fija; el AFL usa 2 ×,
  decisión del usuario del 11/12/2026; el cierre aproxima
  la apertura).
- Salida: el AFL vende al cierre si `C > Ref(HHV(C,2),-1)`. Aquí es un límite de venta GTC en ese umbral con una
  TimeCondition que solo lo activa a las 15:59 de Nueva York: vende si en el último minuto el precio lo supera
  (decisión del usuario del 11/12/2026). Cada mañana se mueven el umbral y la condición al día de hoy. La LOC no
  se podía combinar con el stop en IB. Si un día el bot no se ejecuta, la condición de ayer ya se cumplió y el
  límite queda activo toda la sesión con el umbral de ayer.

Stop y take profit comparten un grupo OCA: si salta uno, IB cancela el otro.

Las reglas propias de la estrategia van en `MarketStructure`, que cumple la interfaz `strategy_api.Strategy`; el resto
del módulo es el motor, que acepta otra estrategia con el argumento `rules` de `run_once`.
"""

import asyncio
import logging
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ib_async import IB, Index, MarketOrder, Order, OrderStatus, Stock, StopOrder, TimeCondition

from acciones.strategy_api import Signal, Strategy
from demo_guard import assert_session_is_demo
from events import emit
from oro_bitcoin.rotacion import CON_IDS as ROTATION_CON_IDS

logger = logging.getLogger("strategy")

DB_PATH = "/home/bot/tradingbot/trading_state.db"

# --- Parámetros de la estrategia (AFL -> Python) ---------------------------
MAX_POSITIONS = 10
MARGIN_PCT = 50  # 50 = margen estándar acciones US (2x), 100 = sin margen
POSITION_SIZE_PCT_OF_EQUITY = (200 if MARGIN_PCT == 50 else 100) / MAX_POSITIONS

HH_LOOKBACK_DAYS = 21 * 3   # 63 sesiones
ATR_PERIOD = 20
ATR_MULTIPLIER = 2  # nivel de compra: L - 2 × ATR
STOP_ATR_MULTIPLIER = 3  # distancia del stop; el AFL usa 2 (decisión del usuario del 11/12/2026)
BREAKOUT_WINDOW_DAYS = 10
HV_LOOKBACK_DAYS = 252
OPEN_ORDERS_TIMEOUT_S = 15
STOP_CHECK_DELAY_S = 5
OCA_TYPE = 1  # bracket clásico: al ejecutarse el stop o el take profit, IB cancela el otro
EXIT_TIME_ET = "15:59:00"  # el take profit solo se activa en el último minuto: la venta al cierre del AFL
MARKET_TZ = "US/Eastern"

# Cribado propio: el AFL se evalúa sobre barras diarias de un universo fijo, sin escáner de IB ni filtros añadidos
UNIVERSE_FILE = Path(__file__).with_name("sp500.txt")
HISTORY_DURATION = "2 Y"  # cubre HV (252 + 1 cierres) y el arranque del ATR de Wilder
SCAN_CONCURRENCY = 20     # peticiones de histórico simultáneas; IB admite hasta 50
# Embudo del cribado en `scanner.result`, en el orden en que se evalúan las condiciones del Buy (solo para el log).
REJECT_REASONS = ("sin_datos", "historico_corto", "sin_ruptura", "sin_nivel", "minimo_sobre_nivel",
                  "cierre_sobre_apertura", "sin_atr")
EXIT_HISTORY_DURATION = "5 D"  # basta para los 2 últimos cierres del take profit

VIX_LOOKBACK_DAYS = 100
VIX_PERCENTILE_MAX = 85


# ---------------------------------------------------------------------------
# Persistencia (SQLite)
# ---------------------------------------------------------------------------

def _write(*statements: tuple) -> None:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        for statement in statements:
            conn.execute(*statement)
        conn.commit()


def _load_all(table: str) -> list[dict]:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table}").fetchall()]


def init_db():
    _write(
        (
            """
            CREATE TABLE IF NOT EXISTS positions (
                con_id INTEGER PRIMARY KEY,
                symbol TEXT NOT NULL,
                exchange TEXT NOT NULL,
                currency TEXT NOT NULL,
                stop_order_id INTEGER,
                exit_order_id INTEGER,
                entry_atr REAL,
                oca_group TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
        ),
    )


def load_positions():
    return _load_all("positions")


def insert_position(pos: dict):
    now = datetime.now(UTC).isoformat()
    _write((
        """
        INSERT INTO positions
            (con_id, symbol, exchange, currency, stop_order_id, exit_order_id,
             entry_atr, oca_group, created_at, updated_at)
        VALUES
            (:con_id, :symbol, :exchange, :currency, :stop_order_id, :exit_order_id,
             :entry_atr, :oca_group, :now, :now)
        """,
        {**pos, "now": now},
    ))


def update_position(con_id: int, **fields):
    fields["updated_at"] = datetime.now(UTC).isoformat()
    set_clause = ", ".join(f"{k} = :{k}" for k in fields)
    _write((f"UPDATE positions SET {set_clause} WHERE con_id = :con_id", {**fields, "con_id": con_id}))


def remove_position(con_id: int):
    _write(("DELETE FROM positions WHERE con_id = ?", (con_id,)))


# ---------------------------------------------------------------------------
# Indicadores
# ---------------------------------------------------------------------------

def atr_series(bars, period=ATR_PERIOD):
    """ATR de Wilder (sin multiplicar) en cada barra; None mientras no hay `period` rangos verdaderos."""
    series = [None] * len(bars)
    true_ranges = []
    atr = None
    for i in range(1, len(bars)):
        high, low, prev_close = bars[i].high, bars[i].low, bars[i - 1].close
        true_ranges.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
        if len(true_ranges) == period:
            atr = sum(true_ranges) / period
        elif atr is not None:
            atr = (atr * (period - 1) + true_ranges[-1]) / period
        series[i] = atr
    return series


def entry_signal(bars, rejected: Counter | None = None):
    """Buy del AFL en la última barra, sin el filtro del VIX. Devuelve la distancia del stop, 3 × ATR(20) de la víspera
    (el SLatentry = Ref(ATRvar, -1) del AFL es 2 ×), o None.

        H_breakout = H > Ref(HHV(H, 63), -1);  H_breakout_count = BarsSince(H_breakout) < 10
        Limit_buy:  L - ATRvar en cada ruptura; se mantiene en la ventana; se anula si L < Ref(Limit_buy, -1)
        Buy = H_breakout_count && L < Ref(Limit_buy, -1) && C < O

    Solo para el log: si se pasa `rejected`, anota en él la primera condición que falla. No cambia el resultado.
    """
    if len(bars) < HH_LOOKBACK_DAYS + 2:
        if rejected is not None:
            rejected["historico_corto"] += 1
        return None
    atr = atr_series(bars)
    limit_buy = [None] * len(bars)
    last_breakout = None
    # Solo cuentan las rupturas de la ventana: una anterior no deja nivel ni en la penúltima barra ni en la última.
    for i in range(max(HH_LOOKBACK_DAYS, len(bars) - BREAKOUT_WINDOW_DAYS - 1), len(bars)):
        breakout = bars[i].high > max(b.high for b in bars[i - HH_LOOKBACK_DAYS : i])
        previous = limit_buy[i - 1]
        if breakout:
            last_breakout = i
            limit_buy[i] = None if atr[i] is None else bars[i].low - atr[i] * ATR_MULTIPLIER
        elif last_breakout is not None and i - last_breakout < BREAKOUT_WINDOW_DAYS:
            limit_buy[i] = previous
        if previous is not None and bars[i].low < previous:
            limit_buy[i] = None

    last = len(bars) - 1
    in_window = last_breakout is not None and last - last_breakout < BREAKOUT_WINDOW_DAYS
    previous = limit_buy[last - 1]
    buy = in_window and previous is not None and bars[last].low < previous and bars[last].close < bars[last].open
    if rejected is not None and (not buy or atr[last - 1] is None):
        rejected[
            "sin_ruptura" if not in_window
            else "sin_nivel" if previous is None
            else "minimo_sobre_nivel" if not bars[last].low < previous
            else "cierre_sobre_apertura" if not bars[last].close < bars[last].open
            else "sin_atr"
        ] += 1
    if not buy or atr[last - 1] is None:
        return None
    return atr[last - 1] * STOP_ATR_MULTIPLIER


async def get_daily_bars(ib: IB, contract, duration: str):
    return await ib.reqHistoricalDataAsync(
        contract, endDateTime="", durationStr=duration, barSizeSetting="1 day",
        whatToShow="TRADES", useRTH=True, formatDate=1,
    )


def annualized_hv(bars):
    """HV = StDev(ROC(C,1), 252) * sqrt(252)."""
    if len(bars) < HV_LOOKBACK_DAYS + 1:
        return None
    closes = [b.close for b in bars[-(HV_LOOKBACK_DAYS + 1):]]
    returns = [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes))]
    mean = sum(returns) / len(returns)
    variance = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
    return (variance ** 0.5) * (252 ** 0.5)


async def get_vix_percentile_ok(ib: IB):
    """VIXfilter = PercentRank(C, 100) <= 85."""
    vix = Index("VIX", "CBOE")
    await ib.qualifyContractsAsync(vix)
    bars = await get_daily_bars(ib, vix, "150 D")
    if len(bars) < VIX_LOOKBACK_DAYS:
        logger.warning("Histórico de VIX insuficiente para el percentil; se asume filtro NO superado")
        return False
    window = [b.close for b in bars[-VIX_LOOKBACK_DAYS:]]
    current = window[-1]
    rank = sum(1 for v in window if v <= current) / len(window) * 100
    ok = rank <= VIX_PERCENTILE_MAX
    emit("vix.filter", percentile=rank, max_percentile=VIX_PERCENTILE_MAX, entries_allowed=ok)
    logger.info("VIX percentil (%d días) = %.1f%% -> %s", VIX_LOOKBACK_DAYS, rank,
                "permite nuevas entradas" if ok else "bloquea nuevas entradas")
    return ok


async def get_equity(ib: IB):
    """NetLiquidation en dólares: se opera en USD aunque la divisa base de la cuenta sea otra (la demo está en EUR).
    Sin tipo de cambio devuelve 0, y entonces no se abre ninguna posición: mejor eso que un tamaño equivocado."""
    summary = await ib.accountSummaryAsync()
    for val in summary:
        if val.tag == "NetLiquidation":
            if val.currency == "USD":
                return float(val.value)
            # ExchangeRate de USD: unidades de la divisa base por cada dólar.
            rate = next((float(v.value) for v in ib.accountValues() if v.tag == "ExchangeRate" and v.currency == "USD"),
                        0.0)
            if rate > 0:
                return float(val.value) / rate
            emit("strategy.entry_error", level=logging.ERROR, reason="sin tipo de cambio USD", currency=val.currency)
            return 0.0
    logger.warning("No se encontró 'NetLiquidation' en accountSummary")
    return 0.0


def cached_equity(ib: IB):
    """NetLiquidation de la caché de la conexión, sin pedir nada a IB: solo para el log. IB no devuelve los fills de
    días anteriores, así que comparada con la de un día anterior dice si una compra llegó a ejecutarse. Va en la divisa
    base de la cuenta (EUR en la demo), no en dólares como el `equity` de `order.bracket`."""
    return next((f"{v.value} {v.currency}" for v in ib.accountValues() if v.tag == "NetLiquidation"), None)


# ---------------------------------------------------------------------------
# Cribado del universo y ranking (PositionScore = 1/HV -> menor volatilidad primero)
# ---------------------------------------------------------------------------

def load_universe(path=UNIVERSE_FILE):
    return [line.strip() for line in path.read_text().splitlines() if line.strip() and not line.startswith("#")]


async def scan_candidates(ib: IB, symbols, rules: Strategy | None = None) -> list[Signal]:
    """Evalúa la señal de entrada de la estrategia (por defecto, el AFL) sobre las barras diarias de cada símbolo."""
    strat: Strategy = rules or MarketStructure()
    contracts = [Stock(symbol, "SMART", "USD") for symbol in symbols]
    qualified = [c for c in await ib.qualifyContractsAsync(*contracts) if isinstance(c, Stock) and c.conId]
    limit = asyncio.Semaphore(SCAN_CONCURRENCY)
    rejected: Counter = Counter()  # solo para el log: en qué condición del Buy se queda cada valor

    async def evaluate(contract):
        async with limit:
            try:
                bars = await get_daily_bars(ib, contract, strat.history_duration)
            except Exception:
                logger.warning("%s: sin histórico diario", contract.symbol, exc_info=True)
                rejected["sin_datos"] += 1
                return None
        if not bars:
            rejected["sin_datos"] += 1
        stop_distance = strat.entry_signal(bars, rejected) if bars else None
        return Signal(contract, bars, stop_distance) if stop_distance else None

    signals = [s for s in await asyncio.gather(*(evaluate(c) for c in qualified)) if s is not None]
    emit("scanner.result", universe=len(symbols), qualified=len(qualified), count=len(signals),
         rejected={reason: rejected[reason] for reason in strat.reject_reasons})
    logger.info("Cribado: %d de %d símbolos dan señal de compra", len(signals), len(symbols))
    return signals


def rank_candidates(signals):
    ranked = [(signal, hv) for signal in signals if (hv := annualized_hv(signal[1]))]
    ranked.sort(key=lambda item: item[1])  # HV ascendente == PositionScore (1/HV) descendente
    emit("scanner.ranked", candidates=len(signals), ranked=len(ranked))
    return [signal for signal, _hv in ranked]


async def submit_entry_bracket(ib: IB, contract, entry: dict, stop_distance: float, reference_price: float,
                               exit_threshold: float, size_pct: float = POSITION_SIZE_PCT_OF_EQUITY):
    """Envía de una vez: MOO de compra (ejecuta en la apertura de hoy) + stop de protección y take profit como
    hijas del MOO, usando reference_price (cierre del día de la señal) como proxy del precio de entrada real."""
    equity = await get_equity(ib)
    notional = equity * size_pct / 100
    if not reference_price or reference_price <= 0:
        return
    quantity = int(notional // reference_price)
    if quantity <= 0:
        logger.warning("%s: notional insuficiente para abrir posición", entry["symbol"])
        return

    stop_price = round(reference_price - stop_distance, 2)

    parent = MarketOrder("BUY", quantity)
    parent.tif = "OPG"
    parent.orderId = ib.client.getReqId()
    parent.transmit = False
    oca_group = f"pos_{entry['con_id']}_{parent.orderId}"  # único: IB no admite reutilizar uno terminado al reentrar

    stop = StopOrder("SELL", quantity, stop_price)
    stop.orderId = ib.client.getReqId()
    stop.parentId = parent.orderId
    stop.ocaGroup = oca_group
    stop.ocaType = OCA_TYPE
    stop.tif = "GTC"  # sin esto IB lo trata como DAY y la posición queda sin stop desde el segundo día
    stop.transmit = False

    take_profit = build_take_profit_order(quantity, exit_threshold, oca_group)
    take_profit.orderId = ib.client.getReqId()
    take_profit.parentId = parent.orderId
    take_profit.transmit = True  # la última hija transmite el bracket entero

    ib.placeOrder(contract, parent)
    ib.placeOrder(contract, stop)
    ib.placeOrder(contract, take_profit)

    insert_position({
        "con_id": entry["con_id"],
        "symbol": entry["symbol"],
        "exchange": entry["exchange"],
        "currency": entry["currency"],
        "stop_order_id": stop.orderId,
        "exit_order_id": take_profit.orderId,
        "entry_atr": stop_distance,
        "oca_group": oca_group,
    })
    emit("order.bracket", symbol=entry["symbol"], qty=quantity, stop_price=stop_price,
         take_profit=take_profit.lmtPrice, reference_price=reference_price, equity=equity)
    logger.info("%s: bracket enviado — MOO compra qty=%d, stop en %.2f (referencia %.2f)",
                entry["symbol"], quantity, stop_price, reference_price)


# ---------------------------------------------------------------------------
# Posiciones abiertas: take profit actualizado a diario + limpieza de tracking
# ---------------------------------------------------------------------------

def exit_threshold(bars):
    """Umbral de Sell = C > Ref(HHV(C,2),-1): el máximo de los 2 cierres más recientes ya conocidos."""
    return max(bars[-1].close, bars[-2].close)


def exit_condition(now: datetime | None = None) -> TimeCondition:
    """Activa el take profit hoy a EXIT_TIME_ET. El bot corre antes de la apertura: hoy es el mismo día en NY."""
    today = (now or datetime.now(ZoneInfo(MARKET_TZ))).astimezone(ZoneInfo(MARKET_TZ)).strftime("%Y%m%d")
    return TimeCondition(isMore=True, time=f"{today} {EXIT_TIME_ET} {MARKET_TZ}")


def build_take_profit_order(quantity: int, limit_price: float, oca_group: str):
    order = Order()
    order.action = "SELL"
    order.orderType = "LMT"
    order.totalQuantity = quantity
    order.lmtPrice = round(limit_price, 2)
    order.tif = "GTC"  # vive con la posición aunque el bot no se ejecute algún día
    order.ocaGroup = oca_group
    order.ocaType = OCA_TYPE
    order.conditions = [exit_condition()]
    return order


async def update_exit_order(ib: IB, contract, pos: dict, quantity: int, rules: Strategy | None = None):
    """Lleva el take profit al umbral de hoy y su activación a las 15:59 de hoy. Tras renew_exit_group o
    replace_missing_stop no queda ninguno vivo y se crea otro en el grupo nuevo. Solo se modifica uno vivo cuando
    no se pudo rehacer el grupo; entonces su condición, si ya se cumplió, no vuelve a armarse."""
    strat: Strategy = rules or MarketStructure()
    bars = await get_daily_bars(ib, contract, strat.exit_history_duration)
    if len(bars) < 2:
        return
    threshold = strat.exit_threshold(bars)

    # El vivo se modifica sobre la orden que devuelve IB, que conserva su madre y su grupo.
    # Uno terminado no se puede reutilizar (IB: error 103, id duplicado): se crea otro.
    live = next((t.order for t in ib.openTrades() if t.order.orderId == pos["exit_order_id"]), None)
    if live is not None:
        order = live
        order.lmtPrice = round(threshold, 2)
        order.totalQuantity = quantity
        order.conditions = [exit_condition()]
    else:
        order = build_take_profit_order(quantity, threshold, pos["oca_group"])
        order.orderId = ib.client.getReqId()
    ib.placeOrder(contract, order)

    if pos["exit_order_id"] != order.orderId:
        update_position(pos["con_id"], exit_order_id=order.orderId)
    emit("order.exit_updated", symbol=pos["symbol"], limit=threshold, qty=quantity)
    logger.info("%s: take profit en %.2f", pos["symbol"], threshold)


def _emit_stop_missing(pos: dict, ib_pos, reason: str) -> None:
    emit("position.stop_missing", level=logging.CRITICAL, symbol=pos["symbol"],
         stop_order_id=pos["stop_order_id"], qty=ib_pos.position, reason=reason)


def _place_stop(ib: IB, contract, pos: dict, quantity: int, stop_price: float):
    """Stop GTC en un grupo OCA nuevo (IB no admite reutilizar uno terminado), sin take profit: lo crea
    update_exit_order en el mismo grupo."""
    con_id = pos["con_id"]
    stop = StopOrder("SELL", quantity, stop_price)
    stop.orderId = ib.client.getReqId()
    stop.ocaGroup = f"pos_{con_id}_{stop.orderId}"
    stop.ocaType = OCA_TYPE
    stop.tif = "GTC"
    trade = ib.placeOrder(contract, stop)
    update_position(con_id, stop_order_id=stop.orderId, oca_group=stop.ocaGroup, exit_order_id=None)
    pos.update(stop_order_id=stop.orderId, oca_group=stop.ocaGroup, exit_order_id=None)
    return trade


def renew_exit_group(ib: IB, contract, pos: dict, ib_pos, live_orders: dict):
    """Rehace cada mañana el stop y el take profit en un grupo OCA nuevo. Modificar una TimeCondition ya cumplida
    no la vuelve a armar (probado en demo el 11/12/2026), así que el take profit de ayer se cancela y
    update_exit_order crea otro con la condición de hoy. En un OCA de tipo 1 cancelar un miembro arrastra al
    otro, así que se cancelan los dos y el stop vuelve al mismo nivel. El bot corre antes de la apertura, cuando
    un stop no puede saltar. Devuelve (stop nuevo, órdenes viejas canceladas)."""
    old_ids = (pos["stop_order_id"], pos["exit_order_id"])
    old_trades = [t for t in ib.openTrades() if t.order.orderId in old_ids]
    for trade in old_trades:
        ib.cancelOrder(trade.order)
    level = live_orders[pos["stop_order_id"]].auxPrice
    stop_trade = _place_stop(ib, contract, pos, int(ib_pos.position), level)
    emit("order.exit_renewed", symbol=pos["symbol"], stop_order_id=pos["stop_order_id"], stop_price=level,
         oca_group=pos["oca_group"], qty=ib_pos.position)
    return stop_trade, old_trades


async def replace_missing_stop(ib: IB, contract, pos: dict, ib_pos):
    """Repone el stop perdido al nivel de entrada real menos la distancia original, en un grupo OCA nuevo:
    IB no admite reutilizar uno terminado. El take profit del grupo viejo se cancela y update_exit_order crea
    otro en el grupo nuevo, así que nunca quedan dos órdenes de venta sin OCA entre ellas.
    Devuelve (stop enviado, [take profit viejo cancelado]), o None si no se repuso.
    Mira todos los clientes: un stop ajeno también cuenta."""
    con_id = pos["con_id"]
    try:
        open_trades = await asyncio.wait_for(ib.reqAllOpenOrdersAsync(), OPEN_ORDERS_TIMEOUT_S)
    except TimeoutError:
        _emit_stop_missing(pos, ib_pos, "IB no devolvió las órdenes")
        return None
    has_sell_stop = any(
        t.contract.conId == con_id and t.order.action == "SELL" and t.order.orderType.startswith("STP")
        for t in open_trades
    )
    stop_price = round(ib_pos.avgCost - (pos["entry_atr"] or 0), 2)
    if has_sell_stop or not pos["entry_atr"] or stop_price <= 0:
        reason = "otro stop de venta vivo" if has_sell_stop else "sin datos para calcular el nivel"
        _emit_stop_missing(pos, ib_pos, reason)
        return None

    old_exits = [t for t in ib.openTrades() if t.order.orderId == pos["exit_order_id"]]
    for old_exit in old_exits:
        ib.cancelOrder(old_exit.order)

    trade = _place_stop(ib, contract, pos, int(ib_pos.position), stop_price)
    emit("position.stop_replaced", level=logging.WARNING, symbol=pos["symbol"], order_id=pos["stop_order_id"],
         stop_price=stop_price, qty=ib_pos.position)
    return trade, old_exits


async def sync_positions(ib: IB, rules: Strategy | None = None):
    """Para cada posición en tracking: si ya no existe en IB (nunca llegó a
    ejecutarse, o ya cerró por stop/take profit), se limpia. Si sigue abierta,
    se actualiza su take profit con el umbral de hoy."""
    tracked = load_positions()
    # Cada día, para ver en el log lo que se ejecutó con el bot desconectado: IB no devuelve fills de días anteriores.
    logger.info("Equity (NetLiquidation en caché): %s", cached_equity(ib))
    # Sin una lista fresca de órdenes no se decide nada: cancelar o reponer a ciegas podría dejar sin stop o duplicarlo.
    try:
        await asyncio.wait_for(ib.reqOpenOrdersAsync(), OPEN_ORDERS_TIMEOUT_S)
    except TimeoutError:
        emit("positions.sync_skipped", level=logging.ERROR, tracked=len(tracked))
        return

    ib_positions = {p.contract.conId: p for p in await ib.reqPositionsAsync() if p.position != 0}

    # La estrategia es solo largos: un corto solo puede venir de un solape de órdenes. No se opera sobre él.
    short_ids = {con_id for con_id, p in ib_positions.items() if p.position < 0}
    for con_id in sorted(short_ids):
        p = ib_positions[con_id]
        emit("position.short_detected", level=logging.CRITICAL, con_id=con_id,
             symbol=p.contract.symbol, qty=p.position)

    live_orders = {trade.order.orderId: trade.order for trade in ib.openTrades()}

    # Una posición larga que el bot no sigue no tiene quien la proteja ni la cierre.
    # Las del oro y el bitcoin las lleva src/rotacion.py en la misma cuenta demo.
    known_ids = {pos["con_id"] for pos in tracked} | set(ROTATION_CON_IDS.values())
    for con_id, p in sorted(ib_positions.items()):
        if p.position > 0 and con_id not in known_ids:
            emit("position.untracked_long", level=logging.CRITICAL, con_id=con_id,
                 symbol=p.contract.symbol, qty=p.position)

    renewed: list[tuple[Any, ...]] = []  # (posición, posición en IB, stop nuevo, órdenes viejas)
    for pos in tracked:
        ib_pos = ib_positions.get(pos["con_id"])
        if ib_pos is None:
            # Sin posición, un stop o un take profit GTC vivo queda huérfano y al ejecutarse abriría un corto.
            # Con la compra madre aún viva no lo es: la entrada todavía no se ha ejecutado.
            orphans = [live_orders[i] for i in (pos["stop_order_id"], pos["exit_order_id"]) if i in live_orders]
            if any(orphan.parentId in live_orders for orphan in orphans):
                continue
            for orphan in orphans:
                ib.cancelOrder(orphan)
                emit("position.orphan_cancelled", level=logging.WARNING, symbol=pos["symbol"],
                     order_id=orphan.orderId, order_type=orphan.orderType)
            logger.info("%s: sin posición abierta en IB; se limpia el tracking", pos["symbol"])
            emit("position.untracked", symbol=pos["symbol"], reason="no_position_in_ib", equity=cached_equity(ib))
            remove_position(pos["con_id"])
            continue

        if pos["con_id"] in short_ids:
            continue

        contract = Stock(conId=pos["con_id"], exchange=pos["exchange"], currency=pos["currency"])
        await ib.qualifyContractsAsync(contract)
        if pos["stop_order_id"] in live_orders:
            replaced = renew_exit_group(ib, contract, pos, ib_pos, live_orders)
        else:
            replaced = await replace_missing_stop(ib, contract, pos, ib_pos)
        await update_exit_order(ib, contract, pos, int(abs(ib_pos.position)), rules)
        if replaced is not None:
            renewed.append((pos, ib_pos, *replaced))

    # Que IB rechace un stop nuevo, o no cancele una orden de un grupo viejo, debe saberse hoy, no mañana.
    if renewed:
        await asyncio.sleep(STOP_CHECK_DELAY_S)
    for pos, ib_pos, stop_trade, old_trades in renewed:
        if stop_trade.orderStatus.status in OrderStatus.DoneStates:
            _emit_stop_missing(pos, ib_pos, f"stop nuevo terminado: {stop_trade.orderStatus.status}")
        for old in old_trades:
            if old.orderStatus.status not in OrderStatus.DoneStates:
                # Dos ventas sin OCA entre ellas: si se ejecutan las dos, queda un corto.
                emit("position.exit_cancel_unconfirmed", level=logging.CRITICAL, symbol=pos["symbol"],
                     order_id=old.order.orderId, order_type=old.order.orderType, status=old.orderStatus.status)

async def is_trading_day(ib: IB) -> bool:
    """Comprueba si hoy hay sesión abierta usando el calendario de negociación
    de IB, para no operar en festivos que el cron por sí solo no puede conocer.
    liquidHours y no tradingHours: este trae la sesión nocturna, que empieza la
    víspera, y un festivo en lunes saldría abierto."""
    reference = Stock("SPY", "SMART", "USD")
    details = await ib.reqContractDetailsAsync(reference)
    if not details:
        logger.warning("No se pudo obtener el calendario de negociación; se asume mercado abierto")
        return True

    tz = ZoneInfo(details[0].timeZoneId)
    today_str = datetime.now(tz).strftime("%Y%m%d")

    for session in details[0].liquidHours.split(";"):
        if session.startswith(today_str):
            return "CLOSED" not in session

    logger.warning("No se encontró la sesión de hoy (%s) en liquidHours; se asume mercado abierto", today_str)
    return True

# ---------------------------------------------------------------------------
# La estrategia del AFL, detrás de la interfaz de `strategy_api`
# ---------------------------------------------------------------------------

class MarketStructure:
    """Systematic market structure (Critical Trading). Lee las funciones y parámetros de este módulo en cada llamada,
    así que cambiar uno (o sustituirlo en un test) cambia la estrategia sin tocar esta clase."""

    name = "market_structure"
    exit_history_duration = EXIT_HISTORY_DURATION
    reject_reasons = REJECT_REASONS

    @property
    def max_positions(self) -> int:
        return MAX_POSITIONS

    @property
    def position_size_pct(self) -> float:
        return POSITION_SIZE_PCT_OF_EQUITY

    @property
    def history_duration(self) -> str:
        return HISTORY_DURATION

    def universe(self) -> list[str]:
        return load_universe()

    async def entries_allowed(self, ib) -> bool:
        return await get_vix_percentile_ok(ib)

    def entry_signal(self, bars, rejected: Counter | None = None) -> float | None:
        return entry_signal(bars, rejected)

    def rank(self, signals: list[Signal]) -> list[Signal]:
        return rank_candidates(signals)

    def exit_threshold(self, bars) -> float:
        return exit_threshold(bars)


# ---------------------------------------------------------------------------
# Ejecución diaria (pensada para correr por la mañana, antes de la apertura)
# ---------------------------------------------------------------------------

async def run_once(ib: IB, universe=None, rules: Strategy | None = None):
    """El motor: el mismo para cualquier estrategia. Sin `rules`, la del AFL."""
    strat: Strategy = rules or MarketStructure()
    logger.info("=== Ejecución diaria iniciada (antes de la apertura) ===")
    assert_session_is_demo(ib)  # segunda barrera: también si se llama a run_once sin pasar por bot.py
    init_db()

    if not await is_trading_day(ib):
        logger.info("Hoy el mercado está cerrado (festivo/fin de semana); no se hace nada")
        emit("run.market_closed")
        return

    # 1) Posiciones ya abiertas: limpiar tracking obsoleto y llevar el take profit al umbral de hoy
    await sync_positions(ib, strat)

    # 2) Filtro de régimen (el percentil del VIX en el AFL) para decidir si hoy se permiten entradas nuevas
    vix_ok = await strat.entries_allowed(ib)

    # 3) Cribado del universo: las señales mejor clasificadas mandan su bracket (MOO + stop) para hoy
    positions = load_positions()
    slots = strat.max_positions - len(positions)
    if slots <= 0 or not vix_ok:
        logger.info("Sin entradas nuevas hoy: %d huecos libres, VIX %s", slots, "permite" if vix_ok else "bloquea")
        logger.info("=== Ejecución diaria terminada ===")
        return

    held = {p["con_id"] for p in positions}
    candidates = await scan_candidates(ib, universe or strat.universe(), strat)
    signals = [s for s in candidates if s.contract.conId not in held]
    for contract, bars, stop_distance in strat.rank(signals)[:slots]:
        entry = {"con_id": contract.conId, "symbol": contract.symbol, "exchange": contract.exchange or "SMART",
                 "currency": contract.currency}
        try:
            emit("signal.entry", symbol=contract.symbol, close=bars[-1].close, stop_distance=stop_distance)
            await submit_entry_bracket(ib, contract, entry, stop_distance, bars[-1].close, strat.exit_threshold(bars),
                                       strat.position_size_pct)
        except Exception:
            emit("strategy.entry_error", level=logging.ERROR, exc_info=True, symbol=contract.symbol)
            logger.exception("Error enviando la entrada de %s", contract.symbol)

    logger.info("=== Ejecución diaria terminada ===")
