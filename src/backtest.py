"""Backtest reproducible: ejecuta el `strategy.run_once` real, día a día, contra un broker simulado.

No hay una segunda implementación de la estrategia, así que el backtest no puede divergir de lo que opera el bot.

Uso:
    venv/bin/python src/backtest.py --synthetic --seed 42 --symbols 30 --days 800
    venv/bin/python src/backtest.py --csv-dir datos/ --out backtest_out/run.json
    venv/bin/python src/backtest.py --csv-dir datos/ --commission-per-share 0.005 --commission-min 1 --slippage-bps 5

CSV: un archivo por símbolo (SIMBOLO.csv) más VIX.csv, con columnas date,open,high,low,close,volume y fecha ISO.

Modelo de ejecución (mismo horario que producción: run_once corre antes de la apertura con barras hasta ayer):
- MOO (tif OPG): se ejecuta a la apertura; activa sus órdenes hijas.
- STP: se dispara si low <= stop; con gap a la baja se ejecuta a la apertura.
- LMT de venta (take profit) con TimeCondition, la del bot: solo se activa en el último minuto, así que se ejecuta
  al cierre si close >= límite. Sin condición, si high >= límite, al límite o a la apertura si abre por encima. Si el
  mismo día se tocan el stop y el límite, se ejecuta el stop: el orden real dentro de la barra no se conoce.
- OCA: al ejecutarse una, se cancelan las demás del grupo.
- tif DAY o vacío: la orden expira al cierre, igual que en IB.
- Costes (por defecto 0): comisión por orden como la tarifa fija de IB (por acción, con mínimo y tope del 1 % del
  importe) y deslizamiento en puntos básicos en contra en las ejecuciones a mercado (MOO y stop). El take profit es un
  límite: se ejecuta a su precio, sin deslizamiento.
- Fin de datos: una posición en un valor cuyo histórico termina (deslistado, absorbido) se cierra al último cierre.

Universo: todos los símbolos del mercado, o con --membership (CSV symbol,start,end; end vacío = sigue) solo los que
pertenecen al índice ese día, para evitar el sesgo de supervivencia si los CSV incluyen los valores que salieron.
Limitación: los datos sintéticos no predicen rentabilidad real. Sirven para regresión y para validar mecánica.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import logging
import math
import random
import sys
import tempfile
from bisect import bisect_left
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from ib_async import BarData

import strategy

if TYPE_CHECKING:
    from strategy_api import Strategy

INITIAL_EQUITY = 10_000.0  # igual que InitialEquity en docs/strategy.txt
TIMEZONE = "US/Eastern"
DURATION_SESSIONS = {"Y": 252, "M": 21, "W": 5, "D": 1}


@dataclass(frozen=True)
class Trade:
    symbol: str
    qty: int
    entry_date: str
    entry_price: float
    exit_date: str
    exit_price: float
    exit_reason: str
    pnl: float


@dataclass(frozen=True)
class Costs:
    commission_per_share: float = 0.0
    commission_min: float = 0.0
    commission_max_pct: float = 1.0
    slippage_bps: float = 0.0

    def commission(self, qty: int, price: float) -> float:
        if not self.commission_per_share and not self.commission_min:
            return 0.0
        fee = max(self.commission_min, self.commission_per_share * qty)
        return round(min(fee, qty * price * self.commission_max_pct / 100), 4)

    def slip(self, price: float, side: int) -> float:
        """side +1 compra (paga más), -1 venta (cobra menos)."""
        return price * (1 + side * self.slippage_bps / 10_000) if self.slippage_bps else price


Membership = dict[str, list[tuple[date, date | None]]]


@dataclass
class BacktestResult:
    initial_equity: float
    final_equity: float
    trades: list[Trade]
    equity_curve: list[float]
    open_positions: int
    unprotected_position_days: int
    rejected_orders: int
    max_drawdown_pct: float
    fingerprint: str = field(default="")
    commissions: float = 0.0
    dates: list[str] = field(default_factory=list)
    equity_close: list[float] = field(default_factory=list)  # valorada al cierre del día, para las métricas
    invested: list[float] = field(default_factory=list)  # importe en posiciones al cierre

    def metrics(self) -> dict[str, Any]:
        """Métricas de cartera sobre la curva valorada al cierre de cada día."""
        if not self.equity_close:
            return {}
        start, end = self.initial_equity, self.equity_close[-1]
        years = len(self.equity_close) / 252
        yearly: dict[str, float] = {}
        previous = start
        for index, day in enumerate(self.dates):
            last_of_year = index + 1 == len(self.dates) or self.dates[index + 1][:4] != day[:4]
            if last_of_year:
                yearly[day[:4]] = round((self.equity_close[index] / previous - 1) * 100, 2)
                previous = self.equity_close[index]
        gains = sum(t.pnl for t in self.trades if t.pnl > 0)
        losses = -sum(t.pnl for t in self.trades if t.pnl < 0)
        returns = [(t.exit_price / t.entry_price - 1) * 100 for t in self.trades]
        exposure = [v / e for v, e in zip(self.invested, self.equity_close, strict=True) if e > 0]
        return {
            "cagr_pct": round(((end / start) ** (1 / years) - 1) * 100, 2) if end > 0 and years > 0 else None,
            "yearly_pct": yearly,
            "profit_factor": round(gains / losses, 3) if losses else None,
            "avg_trade_pct": round(sum(returns) / len(returns), 3) if returns else None,
            "days_invested_pct": round(100 * sum(1 for v in self.invested if v > 0) / len(self.invested), 1),
            "avg_exposure_pct": round(100 * sum(exposure) / len(exposure), 1) if exposure else None,
            "commissions": round(self.commissions, 2),
        }

    def summary(self) -> dict[str, Any]:
        wins = [t for t in self.trades if t.pnl > 0]
        return {
            "initial_equity": self.initial_equity,
            "final_equity": self.final_equity,
            "trades": len(self.trades),
            "win_rate": round(len(wins) / len(self.trades), 4) if self.trades else None,
            "exit_reasons": dict(sorted(Counter(t.exit_reason for t in self.trades).items())),
            "open_positions": self.open_positions,
            "unprotected_position_days": self.unprotected_position_days,
            "rejected_orders": self.rejected_orders,
            "max_drawdown_pct": self.max_drawdown_pct,
            "fingerprint": self.fingerprint,
            **self.metrics(),
        }


def synthetic_market(seed: int, symbols: int, days: int) -> dict[str, list[BarData]]:
    """Mercado sintético determinista: paseos con deriva, ráfagas alcistas y caídas bruscas que activan señales."""
    rng = random.Random(seed)
    start = date(2020, 1, 1)
    sessions = [start + timedelta(days=i) for i in range(days * 2) if (start + timedelta(days=i)).weekday() < 5][:days]
    market: dict[str, list[BarData]] = {}

    for index in range(symbols):
        price = rng.uniform(15, 80)
        vol = rng.uniform(0.008, 0.025)
        volume = rng.uniform(200_000, 2_000_000)
        bars = []
        for day in sessions:
            shock = rng.gauss(0.0005, vol)
            regime = rng.random()
            if regime < 0.01:
                shock += rng.uniform(0.04, 0.10)
            elif regime < 0.03:
                shock -= rng.uniform(0.05, 0.12)
            open_ = price * (1 + rng.gauss(0, vol / 3))
            close = max(1.0, open_ * (1 + shock))
            high = max(open_, close) * (1 + abs(rng.gauss(0, vol / 2)))
            low = min(open_, close) * (1 - abs(rng.gauss(0, vol / 2)))
            bars.append(_bar(day, open_, high, low, close, volume * rng.uniform(0.7, 1.3)))
            price = close
        market[f"S{index:03d}"] = bars

    vix = rng.uniform(14, 22)
    vix_bars = []
    for day in sessions:
        vix = max(9.0, min(80.0, vix + 0.05 * (18 - vix) + rng.gauss(0, 1.0)))
        vix_bars.append(_bar(day, vix, vix, vix, vix, 0.0))
    market["VIX"] = vix_bars
    return market


def _bar(day: date, open_: float, high: float, low: float, close: float, volume: float) -> BarData:
    return BarData(
        date=day,
        open=round(open_, 4),
        high=round(high, 4),
        low=round(low, 4),
        close=round(close, 4),
        volume=round(volume),
    )


def load_csv_market(directory: Path) -> dict[str, list[BarData]]:
    market: dict[str, list[BarData]] = {}
    for path in sorted(directory.glob("*.csv")):
        with path.open(newline="") as handle:
            rows = sorted(csv.DictReader(handle), key=lambda r: r["date"])
        market[path.stem.upper()] = [
            _bar(date.fromisoformat(r["date"]), *(float(r[k]) for k in ("open", "high", "low", "close", "volume")))
            for r in rows
        ]
    if "VIX" not in market:
        raise ValueError("Falta VIX.csv")
    return market


class SimIB:
    """Implementa solo la parte de la API de IB que usa strategy.py. Es un simulador: no abre red."""

    def __init__(
        self,
        market: dict[str, list[BarData]],
        equity: float = INITIAL_EQUITY,
        costs: Costs | None = None,
        membership: Membership | None = None,
    ) -> None:
        self.market = market
        self.costs = costs or Costs()
        self.membership = membership
        self.commissions = 0.0
        self.symbols = sorted(s for s in market if s != "VIX")
        self.con_ids = {s: i + 1 for i, s in enumerate(self.symbols)}
        self.by_con_id = {i: s for s, i in self.con_ids.items()}
        self.by_date = {s: {b.date: b for b in bars} for s, bars in market.items()}
        self.dates = {s: [b.date for b in bars] for s, bars in market.items()}  # ordenadas: las dos fuentes ordenan
        self.calendar = sorted(b.date for b in market["VIX"])
        self.today_index = 0
        self.cash = equity
        self.positions: dict[int, dict[str, Any]] = {}
        self.orders: dict[int, dict[str, Any]] = {}
        self.trades: list[Trade] = []
        self.unprotected_days = 0
        self.rejected_orders = 0
        self.seen_ids: set[int] = set()
        self._next_id = 0
        self.client = SimpleNamespace(getReqId=self._req_id)

    def _req_id(self) -> int:
        self._next_id += 1
        return self._next_id

    @property
    def today(self) -> date:
        return self.calendar[self.today_index]

    def _history(self, symbol: str) -> list[BarData]:
        """Sin sesgo de anticipación: solo barras estrictamente anteriores a hoy."""
        return self.market[symbol][: bisect_left(self.dates[symbol], self.today)]

    def universe(self) -> list[str]:
        if self.membership is None:
            return self.symbols
        today = self.today
        members = [
            s
            for s in self.symbols
            if any(start <= today and (end is None or today <= end) for start, end in self.membership.get(s, ()))
        ]
        if not members:  # run_once leería el universo real con una lista vacía
            raise ValueError(f"Ningún símbolo con datos pertenece al índice el {today}")
        return members

    def managedAccounts(self) -> list[str]:  # noqa: N802
        return ["DSIM0001"]

    async def reqContractDetailsAsync(self, contract: Any) -> list[Any]:  # noqa: N802
        real_today = datetime.now(ZoneInfo(TIMEZONE)).strftime("%Y%m%d")
        return [SimpleNamespace(timeZoneId=TIMEZONE, tradingHours=f"{real_today}:0930-1600")]

    async def qualifyContractsAsync(self, *contracts: Any) -> list[Any]:  # noqa: N802
        for contract in contracts:
            if contract.conId in self.by_con_id:
                contract.symbol = self.by_con_id[contract.conId]
            elif contract.symbol in self.con_ids:
                contract.conId = self.con_ids[contract.symbol]
        return list(contracts)

    async def reqHistoricalDataAsync(self, contract: Any, **kwargs: Any) -> list[BarData]:  # noqa: N802
        symbol = "VIX" if contract.symbol == "VIX" else self.by_con_id[contract.conId]
        amount, unit = kwargs["durationStr"].split()
        return self._history(symbol)[-int(amount) * DURATION_SESSIONS[unit] :]

    async def accountSummaryAsync(self) -> list[Any]:  # noqa: N802
        return self.accountValues()

    def accountValues(self) -> list[Any]:  # noqa: N802
        return [SimpleNamespace(tag="NetLiquidation", value=str(self.mark_to_market()), currency="USD")]

    async def reqOpenOrdersAsync(self) -> list[Any]:  # noqa: N802
        return await self.reqAllOpenOrdersAsync()

    async def reqAllOpenOrdersAsync(self) -> list[Any]:  # noqa: N802
        return [
            SimpleNamespace(contract=SimpleNamespace(conId=record["con_id"]), order=record["order"])
            for record in self.orders.values()
        ]

    async def reqPositionsAsync(self) -> list[Any]:  # noqa: N802
        return [
            SimpleNamespace(
                contract=SimpleNamespace(conId=con_id, symbol=self.by_con_id[con_id]),
                position=float(pos["qty"]),
                avgCost=pos["entry_price"],
            )
            for con_id, pos in sorted(self.positions.items())
        ]

    def placeOrder(self, contract: Any, order: Any) -> Any:  # noqa: N802
        """Devuelve el trade, como IB, con su estado: la estrategia comprueba a los 5 s que el stop sigue vivo."""
        if order.orderId in self.seen_ids and order.orderId not in self.orders:
            self.rejected_orders += 1  # IB: error 103 "Duplicate order id", comprobado en demo
            return SimpleNamespace(order=order, orderStatus=SimpleNamespace(status="Cancelled"))
        self.seen_ids.add(order.orderId)
        live = self.orders.get(order.orderId)
        if live is not None:  # modificación: una hija ya activada sigue activa, como en IB
            live["order"] = live["trade"].order = order
            return live["trade"]
        trade = SimpleNamespace(order=order, orderStatus=SimpleNamespace(status="Submitted"))
        self.orders[order.orderId] = {
            "con_id": contract.conId, "order": order, "active": order.parentId == 0, "trade": trade,
        }
        return trade

    def cancelOrder(self, order: Any) -> None:  # noqa: N802
        record = self.orders.pop(order.orderId, None)
        if record is not None:
            record["trade"].orderStatus.status = "Cancelled"

    def openTrades(self) -> list[Any]:  # noqa: N802
        return [record["trade"] for record in self.orders.values()]

    def mark_to_market(self) -> float:
        value = self.cash
        for con_id, pos in self.positions.items():
            bars = self._history(self.by_con_id[con_id])
            value += pos["qty"] * (bars[-1].close if bars else pos["entry_price"])
        return round(value, 2)

    def invested_at_close(self) -> float:
        """Importe en posiciones valorado al cierre de hoy (o al último cierre conocido)."""
        value = 0.0
        for con_id, pos in self.positions.items():
            bar = self._today_bar(con_id)
            bars = self._history(self.by_con_id[con_id])
            value += pos["qty"] * (bar.close if bar else bars[-1].close if bars else pos["entry_price"])
        return round(value, 2)

    def _cancel_oca(self, group: str, keep: int) -> None:
        if group:
            for order_id in [i for i, o in self.orders.items() if o["order"].ocaGroup == group and i != keep]:
                del self.orders[order_id]

    def _exit(self, con_id: int, price: float, reason: str) -> None:
        pos = self.positions.pop(con_id)
        commission = self.costs.commission(pos["qty"], price)
        self.commissions += commission
        self.cash += pos["qty"] * price - commission
        self.trades.append(
            Trade(
                symbol=self.by_con_id[con_id],
                qty=pos["qty"],
                entry_date=pos["entry_date"],
                entry_price=pos["entry_price"],
                exit_date=self.today.isoformat(),
                exit_price=round(price, 4),
                exit_reason=reason,
                pnl=round(pos["qty"] * (price - pos["entry_price"]) - pos["commission"] - commission, 2),
            )
        )

    def _data_ended(self, con_id: int) -> bool:
        dates = self.dates[self.by_con_id[con_id]]
        return not dates or dates[-1] < self.today

    def _today_bar(self, con_id: int) -> BarData | None:
        return self.by_date[self.by_con_id[con_id]].get(self.today)

    def _fill_exits(self, order_type: str, reason: str, fill_price: Any) -> None:
        for order_id, record in sorted(self.orders.items()):
            order = record["order"]
            if order.orderType != order_type or order_id not in self.orders or not record["active"]:
                continue
            if record["con_id"] not in self.positions:
                continue
            bar = self._today_bar(record["con_id"])
            price = fill_price(order, bar) if bar is not None else None
            if price is not None:
                self._exit(record["con_id"], price, reason)
                del self.orders[order_id]
                self._cancel_oca(order.ocaGroup, order_id)

    def simulate_session(self) -> None:
        """Ejecuta las órdenes vivas contra la barra de hoy, en orden cronológico: apertura, sesión, cierre."""
        for order_id, record in sorted(self.orders.items()):
            order = record["order"]
            if order.tif != "OPG" or order_id not in self.orders:
                continue
            bar = self._today_bar(record["con_id"])
            del self.orders[order_id]
            if bar is None:
                for child_id in [i for i, o in self.orders.items() if o["order"].parentId == order_id]:
                    del self.orders[child_id]
                continue
            qty = int(order.totalQuantity)
            price = self.costs.slip(bar.open, +1)
            commission = self.costs.commission(qty, price)
            self.commissions += commission
            self.cash -= qty * price + commission
            self.positions[record["con_id"]] = {
                "qty": qty,
                "entry_price": price,
                "entry_date": self.today.isoformat(),
                "commission": commission,
            }
            for child in self.orders.values():
                if child["order"].parentId == order_id:
                    child["active"] = True

        for con_id in [c for c in self.positions if self._data_ended(c)]:
            self._exit(con_id, self.market[self.by_con_id[con_id]][-1].close, "fin_de_datos")
            for order_id in [i for i, o in self.orders.items() if o["con_id"] == con_id]:
                del self.orders[order_id]

        protected = {r["con_id"] for r in self.orders.values() if r["active"] and r["order"].orderType == "STP"}
        self.unprotected_days += sum(1 for con_id in self.positions if con_id not in protected)

        slip = self.costs.slip
        self._fill_exits("STP", "stop", lambda o, b: slip(min(o.auxPrice, b.open), -1) if b.low <= o.auxPrice else None)
        self._fill_exits("LMT", "take_profit", _take_profit_fill)

        # tif vacío o DAY: expira al cierre, como en IB.
        self.orders = {i: r for i, r in self.orders.items() if r["order"].tif not in ("", "DAY")}


def _take_profit_fill(order: Any, bar: BarData) -> float | None:
    if order.conditions:  # activado en el último minuto: vende al cierre si lo supera
        return bar.close if bar.close >= order.lmtPrice else None
    return max(order.lmtPrice, bar.open) if bar.high >= order.lmtPrice else None


def _fingerprint(trades: list[Trade], curve: list[float]) -> str:
    payload = json.dumps({"trades": [asdict(t) for t in trades], "curve": curve}, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def _max_drawdown(curve: list[float]) -> float:
    peak, worst = -math.inf, 0.0
    for value in curve:
        peak = max(peak, value)
        worst = max(worst, (peak - value) / peak if peak > 0 else 0.0)
    return round(worst * 100, 2)


async def _run(
    market: dict[str, list[BarData]],
    warmup: int,
    equity: float,
    costs: Costs | None,
    membership: Membership | None,
    rules: Strategy | None,
) -> BacktestResult:
    sim: Any = SimIB(market, equity, costs, membership)
    curve: list[float] = []
    dates: list[str] = []
    equity_close: list[float] = []
    invested: list[float] = []
    for index in range(warmup, len(sim.calendar)):
        sim.today_index = index
        await strategy.run_once(sim, universe=sim.universe(), rules=rules)
        sim.simulate_session()
        curve.append(sim.mark_to_market())  # con el cierre de ayer: es la que fija la huella
        dates.append(sim.today.isoformat())
        invested.append(sim.invested_at_close())
        equity_close.append(round(sim.cash + invested[-1], 2))
    return BacktestResult(
        initial_equity=equity,
        final_equity=curve[-1] if curve else equity,
        trades=sim.trades,
        equity_curve=curve,
        open_positions=len(sim.positions),
        unprotected_position_days=sim.unprotected_days,
        rejected_orders=sim.rejected_orders,
        max_drawdown_pct=_max_drawdown(equity_close),
        fingerprint=_fingerprint(sim.trades, curve),
        commissions=sim.commissions,
        dates=dates,
        equity_close=equity_close,
        invested=invested,
    )


def run_backtest(
    market: dict[str, list[BarData]],
    warmup: int = 260,
    equity: float = INITIAL_EQUITY,
    costs: Costs | None = None,
    membership: Membership | None = None,
    rules: Strategy | None = None,
) -> BacktestResult:
    """Usa siempre una base de datos temporal: nunca lee ni escribe trading_state.db. Sin `rules`, la estrategia del
    AFL; con otra, el mismo motor y el mismo simulador evalúan esa."""
    original_db, original_delay = strategy.DB_PATH, strategy.STOP_CHECK_DELAY_S
    previous_disable = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with tempfile.TemporaryDirectory(prefix="backtest-") as tmp:
            strategy.DB_PATH = str(Path(tmp) / "state.db")
            strategy.STOP_CHECK_DELAY_S = 0  # el broker simulado responde al instante
            return asyncio.run(_run(market, warmup, equity, costs, membership, rules))
    finally:
        strategy.DB_PATH, strategy.STOP_CHECK_DELAY_S = original_db, original_delay
        logging.disable(previous_disable)


def load_membership(path: Path) -> Membership:
    """CSV symbol,start,end con fechas ISO; end vacío si sigue en el índice. Un símbolo puede tener varios tramos."""
    membership: Membership = {}
    with path.open(newline="") as handle:
        for row in csv.DictReader(handle):
            end = row["end"].strip()
            membership.setdefault(row["symbol"].strip().upper(), []).append(
                (date.fromisoformat(row["start"].strip()), date.fromisoformat(end) if end else None)
            )
    return membership


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--synthetic", action="store_true")
    source.add_argument("--csv-dir", type=Path)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--symbols", type=int, default=30)
    parser.add_argument("--days", type=int, default=800)
    parser.add_argument("--warmup", type=int, default=260, help="sesiones iniciales sin operar")
    parser.add_argument("--equity", type=float, default=INITIAL_EQUITY)
    parser.add_argument("--out", type=Path, help="JSON con operaciones y curva de capital")
    parser.add_argument("--commission-per-share", type=float, default=0.0, help="IB fija: 0.005")
    parser.add_argument("--commission-min", type=float, default=0.0, help="mínimo por orden; IB fija: 1")
    parser.add_argument("--slippage-bps", type=float, default=0.0, help="en contra en MOO y stop")
    parser.add_argument("--membership", type=Path, help="CSV symbol,start,end: universo según la fecha")
    args = parser.parse_args(argv)

    market = load_csv_market(args.csv_dir) if args.csv_dir else synthetic_market(args.seed, args.symbols, args.days)
    costs = Costs(args.commission_per_share, args.commission_min, slippage_bps=args.slippage_bps)
    membership = load_membership(args.membership) if args.membership else None
    result = run_backtest(market, args.warmup, args.equity, costs, membership)
    print(json.dumps(result.summary(), indent=2))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(asdict(result), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
