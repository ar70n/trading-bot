# Systematic Market Structure Trading Bot

A **long-only swing trading bot for S&P 500 stocks**, built on [`ib_async`](https://github.com/ib-api-reloaded/ib_async) and Interactive Brokers.
It implements Critical Trading's *Systematic market structure trading strategy*, originally written in AmiBroker AFL, and runs once a day against IB Gateway in **paper trading**.

> [!IMPORTANT]
> Demo account only. `src/demo_guard.py` refuses to start against any host, port or account outside its allowlist, and it cannot be disabled.
> This project is for study purposes and is not investment advice.

## Strategy

Every trading day, before the US open, the bot evaluates the AFL rules on the daily bars of each S&P 500 constituent, using only completed sessions.

```mermaid
flowchart TD
    U[S&P 500 universe<br/>501 stocks, daily bars] --> B{"Breakout in the last 10 sessions?<br/>H &gt; highest high of the previous 63"}
    B -- yes --> L["Buy level = breakout low − 2·ATR(20)<br/>reset on every new breakout"]
    L --> T{"Yesterday: low below the buy level<br/>and close below open?"}
    T -- yes --> V{"VIX 100-session<br/>percentile ≤ 85?"}
    V -- yes --> R["Rank by 1 / historical volatility<br/>fill up to 10 positions, 20 % of equity each"]
    R --> E[Market-on-open buy]
    E --> P((Open position))
    P --> S["Stop loss<br/>signal close − 3·ATR(20)"]
    P --> X["Take profit at the highest<br/>of the previous 2 closes"]
```

| Rule | AFL | Implementation |
| --- | --- | --- |
| Breakout | `H > Ref(HHV(H, 63), -1)` | 63-session highest high, excluding the current bar |
| Entry window | `BarsSince(H_breakout) < 10` | 10 sessions from the latest breakout |
| Buy level | `Low − 2 × ATR(20)` on the breakout bar, cancelled once touched | Same loop, recomputed on every breakout |
| Buy | `L < Ref(Limit_buy, -1) && C < O && VIX filter` | Market-on-open order the next morning |
| Stop | `Ref(ATRvar, -1)` (2 × ATR) below entry | 3 × ATR below the signal close, by the user's choice in December 2026: in the backtest a tighter stop sold too many trades at the bottom. Good-till-cancelled, child of the entry order |
| Exit | `C > Ref(HHV(C, 2), -1)`, sold at the close | Good-till-cancelled limit sell at that level, recreated every morning and activated only at 15:59 New York time (see below) |
| Ranking | `PositionScore = 1 / HV(252)` | Lowest annualised volatility first |

### Exit: a limit sell activated in the last minute

The AFL sells at the close when the close beats the highest of the two previous closes. On IB, a limit-on-close order cannot share a one-cancels-all group with the stop, so the bot uses a classic bracket: entry, stop and a limit sell, where filling one exit cancels the other. The limit sell carries a time condition that activates it at 15:59 New York time, so it sells only if the price beats the level in the last minute of the session. A condition that has already fired cannot be re-armed by modifying the order, and cancelling one member of the group cancels the other, so every morning, before the open, the bot cancels both exits and places a new stop at the same level and a new limit sell for the day in a fresh group. Until December 2026 it was active all session and sold as soon as the price touched the level, which roughly halved the average gain per trade in the backtest.

## How it runs

```mermaid
sequenceDiagram
    participant Host
    participant Bot as src/bot.py
    participant IB as IB Gateway (paper)
    Host->>Bot: cron starts the daily run
    Bot->>IB: connect and check the demo allowlist
    Bot->>IB: sync positions, stops and take profits
    Bot->>IB: VIX percentile and daily bars for the universe
    Bot->>IB: entry brackets for the best-ranked signals
    Bot-->>Host: daily summary, then disconnect
    Note over IB: Orders live on IB's servers,<br/>so fills happen while the bot is offline
```

| Module | Role |
| --- | --- |
| `src/bot.py` | Entry point: connects, applies the demo guard, runs the strategy and writes the daily summary |
| `src/strategy.py` | The engine (orders, exits, SQLite state of open positions) and `MarketStructure`, the AFL's rules |
| `src/strategy_api.py` | The `Strategy` interface: universe, regime filter, entry signal, ranking, exit level and sizing |
| `src/sp500.txt` | The trading universe, in IB symbol format |
| `src/demo_guard.py` | Fail-closed allowlist of hosts, ports and paper accounts |
| `src/ib_observer.py` | Wraps the IB client to log orders, fills, errors and latencies |
| `src/events.py` | Structured JSON-lines logging with secret redaction and a daily summary |
| `src/backtest.py` | Runs the real `run_once` day by day against a simulated broker |

## Backtest

The backtester does not reimplement the strategy: it drives the same `strategy.run_once` against a simulated broker that fills market-on-open, stop and take profit orders, with no look-ahead. Optional costs follow IB's fixed pricing (per share, with a minimum per order) plus slippage on market fills. A membership file (`symbol,start,end`) limits the universe to the index members on each date, and a position whose data ends is closed at its last close; together with prices for delisted stocks, this removes survivorship bias.

```bash
venv/bin/python src/backtest.py --synthetic --seed 42             # reproducible synthetic market
venv/bin/python src/backtest.py --csv-dir data/ --out run.json     # one SYMBOL.csv per stock plus VIX.csv
venv/bin/python src/backtest.py --csv-dir data/ --commission-per-share 0.005 --commission-min 1 --slippage-bps 5 \
    --membership membership.csv
```

CSV files need the columns `date,open,high,low,close,volume` with ISO dates. Synthetic data validates the mechanics, not returns.

## Development

Requires Python 3.13.

```bash
python3 -m venv venv
venv/bin/pip install -r requirements.txt -r requirements-dev.txt

venv/bin/ruff check .     # lint
venv/bin/mypy             # types
venv/bin/pytest           # tests, including a golden backtest fingerprint
```

To try another strategy, write a class that meets `strategy_api.Strategy` and pass it as `rules=` to `strategy.run_once` or `backtest.run_backtest`. It shares the current execution model: long only, market-on-open entry, a fixed-distance stop and a limit sell activated in the last minute.

`tests/test_strategy_characterization.py` pins the strategy's behaviour, so any change to its rules shows up as a failing test.

> [!WARNING]
> Do not run `src/bot.py` to try things out: it sends real orders to the paper account and changes the bot's state.

## Credits

Strategy by [Critical Trading](https://www.critical-trading.com), presented in [part 1](https://youtu.be/QKCDt2QnmeM) and [part 2](https://youtu.be/rKGXIopVeQ0).
