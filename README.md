# Trading Bot

Systematic trading strategies run on **demo accounts only**. Each strategy has its own folder in `src/`:

| Strategy | Folder | Broker | Status |
| --- | --- | --- | --- |
| [S&P 500 market structure](#sp-500-market-structure) | `src/acciones/` | Interactive Brokers, via [`ib_async`](https://github.com/ib-api-reloaded/ib_async) | Runs once a day in paper trading |
| [Bitcoin trend](#bitcoin-trend) | `src/bitcoin/` | None: simulated on public Bitvavo prices | Simulated daily, sends no orders |
| [USD/JPY overnight breakout](#usdjpy-overnight-breakout) | `src/dolar_yen/` | cTrader demo account | Written and tested, not running yet |

> [!IMPORTANT]
> Demo account only. `src/demo_guard.py` refuses any host, port or account that is not a known demo, and it cannot be disabled.
> This project is for study purposes and is not investment advice.

## S&P 500 market structure

A long-only swing strategy: Critical Trading's *Systematic market structure trading strategy*, originally written in AmiBroker AFL.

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

### How it runs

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

## Bitcoin trend

Follows the bitcoin trend in euros, without leverage. The account is simulated because IB paper trading does not support bitcoin: it starts with 1,000 € and is rebuilt on every run from Bitvavo's public daily candles, with fees and slippage.

- **Signal:** nine lookbacks from 5 to 360 days. Each one buys on a close at its N-day high and leaves on a close below the midpoint of its channel, a level that only rises.
- **Size:** the share of active lookbacks, scaled down when annualised volatility is above 25 %.
- **Orders:** decided at the daily close and filled at the next open, only when the target moves more than 10 points away from the current exposure or drops to zero.

## USD/JPY overnight breakout

Trades the break of a quiet Asian session, from Sunday to Thursday. Times are New York time.

- **Box:** the high and low of the bid price between 19:00 and 23:00. It is traded only if it measures at least 2 pips and less than the median of the previous 20 valid nights.
- **Entry:** from 23:00 to 03:00, a buy stop at the high and a sell stop at the low. The first fill cancels the other order, and no order stays in the market while the spread is above 3 pips.
- **Exit:** a stop at the other side of the box, no profit target, and a close at 12:00. One trade per night.
- **Risk:** 1 % of the balance per trade, or 0.5 % after a losing streak.

The bot logs the requested and filled price of every order, so that slippage in the demo can be compared with the backtest.

## Layout

`src/` has one folder per strategy and one for broker connections. Its top level holds the launchers and the two modules they share. `tests/` follows the same order.

| Path | Role |
| --- | --- |
| `src/bot.py`, `src/backtest.py`, `src/usdjpy.py` | Launchers for the daily stock run, its backtest and the USD/JPY bot |
| `src/demo_guard.py` | Fail-closed allowlist of demo hosts, ports and accounts |
| `src/events.py` | Structured JSON-lines logging with secret redaction and a daily summary |
| `src/acciones/bot.py` | Daily stock run: connects, applies the demo guard, runs the strategy and writes the daily summary |
| `src/acciones/strategy.py` | The engine (orders, exits, SQLite state of open positions) and `MarketStructure`, the AFL's rules |
| `src/acciones/strategy_api.py` | The `Strategy` interface: universe, regime filter, entry signal, ranking, exit level and sizing |
| `src/acciones/backtest.py` | Runs the real `run_once` day by day against a simulated broker |
| `src/acciones/sp500.txt` | The stock universe, in IB symbol format |
| `src/bitcoin/btc_sim.py` | Rules and simulated account of the bitcoin strategy |
| `src/dolar_yen/usdjpy.py` | Rules and overnight run of the USD/JPY strategy |
| `src/brokers/ib_observer.py` | Wraps the IB client to log orders, fills, errors and latencies |
| `src/brokers/ctrader.py` | Minimal cTrader Open API client (JSON over WebSocket), demo server only |

## Stock backtest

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

To try other rules on the stock engine, write a class that meets `acciones.strategy_api.Strategy` and pass it as `rules=` to `acciones.strategy.run_once` or `acciones.backtest.run_backtest`. It shares the current execution model: long only, market-on-open entry, a fixed-distance stop and a limit sell activated in the last minute.

`tests/acciones/test_strategy_characterization.py` pins the stock strategy's behaviour, so any change to its rules shows up as a failing test.

> [!WARNING]
> Do not run `src/bot.py` or `src/usdjpy.py` to try things out: they send orders to the demo accounts and change the bots' state.

## Credits

Stock strategy by [Critical Trading](https://www.critical-trading.com), presented in [part 1](https://youtu.be/QKCDt2QnmeM) and [part 2](https://youtu.be/rKGXIopVeQ0).
