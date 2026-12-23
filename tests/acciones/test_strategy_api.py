"""El motor acepta cualquier estrategia que cumpla `strategy_api.Strategy`, y la del AFL la cumple sin cambiar nada.

La equivalencia de comportamiento de la estrategia actual la fijan `test_strategy_characterization.py` y la huella
del backtest; aquí se comprueba que el motor toma de la estrategia todo lo que le corresponde decidir.
"""

from collections import Counter
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from acciones import strategy
from acciones.backtest import run_backtest, synthetic_market
from acciones.strategy_api import Signal, Strategy
from ib_mocks import bar, flat_bars


class RedDay:
    """Estrategia de juguete: compra tras una vela roja, stop a 1 $ y vende un 5 % por encima del último cierre."""

    name = "red_day"
    max_positions = 2
    position_size_pct = 10.0
    history_duration = "30 D"
    exit_history_duration = "3 D"
    reject_reasons = ("verde",)

    def __init__(self, entries=True, symbols=("AAA",)):
        self.entries = entries
        self.symbols = list(symbols)

    def universe(self):
        return self.symbols

    async def entries_allowed(self, ib):
        return self.entries

    def entry_signal(self, bars, rejected: Counter | None = None):
        if bars[-1].close < bars[-1].open:
            return 1.0
        if rejected is not None:
            rejected["verde"] += 1
        return None

    def rank(self, signals):
        return sorted(signals, key=lambda s: s.contract.symbol, reverse=True)

    def exit_threshold(self, bars):
        return bars[-1].close * 1.05


RED = bar(50, 51, 47, 48)
GREEN = bar(48, 51, 47, 50)


def _open_market(ib):
    today = datetime.now(ZoneInfo("US/Eastern")).strftime("%Y%m%d")
    ib.reqContractDetailsAsync.return_value = [
        SimpleNamespace(timeZoneId="US/Eastern", liquidHours=f"{today}:0930-1600")
    ]


def _qualify_with_ids(*contracts):
    for i, contract in enumerate(contracts, start=100):
        contract.conId = i
    return list(contracts)


def test_both_strategies_meet_the_interface():
    assert isinstance(strategy.MarketStructure(), Strategy)
    assert isinstance(RedDay(), Strategy)


def test_market_structure_reads_the_module_parameters(monkeypatch):
    rules = strategy.MarketStructure()
    assert (rules.max_positions, rules.position_size_pct, rules.history_duration) == (10, 20.0, "2 Y")
    assert rules.reject_reasons == strategy.REJECT_REASONS
    assert rules.universe() == strategy.load_universe()
    monkeypatch.setattr(strategy, "MAX_POSITIONS", 3)
    assert rules.max_positions == 3


async def test_engine_takes_universe_ranking_slots_size_and_exit_from_the_strategy(ib):
    _open_market(ib)
    ib.qualifyContractsAsync.side_effect = _qualify_with_ids
    ib.reqHistoricalDataAsync.side_effect = lambda contract, **kw: (
        flat_bars(29) + [GREEN if contract.symbol == "CCC" else RED]
    )
    rules = RedDay(symbols=["AAA", "BBB", "CCC", "DDD"])

    await strategy.run_once(ib, rules=rules)

    durations = {kw["durationStr"] for _args, kw in ib.reqHistoricalDataAsync.call_args_list}
    assert durations == {"30 D"}
    buys = [(c.symbol, o) for c, o in ib.placed if o.orderType == "MKT"]
    assert [symbol for symbol, _ in buys] == ["DDD", "BBB"]  # su ranking, hasta sus 2 huecos; CCC sin señal
    assert buys[0][1].totalQuantity == int(100_000 * 10 / 100 // 48)  # 10 % del equity
    stops = [o for _, o in ib.placed if o.orderType == "STP"]
    assert [o.auxPrice for o in stops] == [47.0, 47.0]  # cierre - su distancia de 1 $
    exits = [o for _, o in ib.placed if o.orderType == "LMT"]
    assert [o.lmtPrice for o in exits] == [round(48 * 1.05, 2)] * 2


async def test_engine_asks_the_strategy_whether_to_enter(ib):
    _open_market(ib)
    await strategy.run_once(ib, rules=RedDay(entries=False))
    ib.qualifyContractsAsync.assert_not_called()
    assert ib.placed == []


async def test_scan_logs_the_strategy_reject_reasons(ib, monkeypatch):
    events = []
    monkeypatch.setattr(strategy, "emit", lambda name, **fields: events.append((name, fields)))
    ib.qualifyContractsAsync.side_effect = _qualify_with_ids
    ib.reqHistoricalDataAsync.side_effect = lambda contract, **kw: [GREEN if contract.symbol == "AAA" else RED]

    signals = await strategy.scan_candidates(ib, ["AAA", "BBB"], RedDay())

    assert [(s.contract.symbol, s.stop_distance) for s in signals] == [("BBB", 1.0)]
    assert all(isinstance(s, Signal) for s in signals)
    assert dict(events)["scanner.result"]["rejected"] == {"verde": 1}


async def test_open_positions_take_the_strategy_exit(ib, monkeypatch):
    monkeypatch.setattr(strategy, "STOP_CHECK_DELAY_S", 0)
    strategy.insert_position({"con_id": 1, "symbol": "AAA", "exchange": "SMART", "currency": "USD",
                              "stop_order_id": 7, "exit_order_id": None, "entry_atr": 4.0, "oca_group": "g"})
    ib.reqPositionsAsync.return_value = [
        SimpleNamespace(contract=SimpleNamespace(conId=1, symbol="AAA"), position=10.0, avgCost=48.0)
    ]
    stop = SimpleNamespace(orderId=7, orderType="STP", auxPrice=44.0, lmtPrice=44.0, conditions=[])
    ib.openTrades.return_value = [SimpleNamespace(order=stop, orderStatus=SimpleNamespace(status="Cancelled"))]
    ib.reqHistoricalDataAsync.return_value = [bar(50, 51, 49, 52), bar(50, 51, 49, 50)]
    await strategy.sync_positions(ib, RedDay())

    assert ib.reqHistoricalDataAsync.call_args.kwargs["durationStr"] == "3 D"
    exits = [o for _, o in ib.placed if o.orderType == "LMT"]
    assert [o.lmtPrice for o in exits] == [round(50 * 1.05, 2)]  # no el máximo de 2 cierres del AFL (52)


@pytest.fixture(scope="module")
def small_market():
    return synthetic_market(7, 8, 400)


def test_backtest_runs_another_strategy_through_the_same_engine(small_market):
    rules = RedDay(symbols=[])  # el universo lo pone el simulador
    result = run_backtest(small_market, rules=rules)
    assert result.trades
    assert max(sum(1 for t in result.trades if t.entry_date <= day < t.exit_date) for day in result.dates) <= 2
    assert result.fingerprint != run_backtest(small_market).fingerprint
