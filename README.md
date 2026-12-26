# Trading Bot

A Python bot that tests systematic trading strategies with **demo money only**. Five strategies are on trial across bitcoin, currencies, gold and the S&P 500. A sixth, for individual stocks, has been retired.

Each idea is backtested with costs before it gets a demo. The demo then shows whether live prices and real order handling match the backtest. [My website](https://ar70n.github.io) has a short overview of the project.

> [!IMPORTANT]
> This is a study project, not investment advice. No strategy here trades real money.

## Strategies

| Strategy | What it does | Where it runs | Status |
| --- | --- | --- | --- |
| [Bitcoin trend](#bitcoin-trend) | Follows the bitcoin trend in euros | Simulated on public Bitvavo prices | Since 23 December 2026 |
| [USD/JPY overnight breakout](#usdjpy-overnight-breakout) | Trades the break of a quiet Asian session | cTrader demo account | From 27 December 2026 |
| [Gold/bitcoin rotation](#goldbitcoin-rotation) | Moves weekly to whichever has risen more, or to cash | Interactive Brokers paper account | From 28 December 2026 |
| [S&P 500 weak closes](#sp-500-weak-closes) | Buys the index after a weak day and sells the recovery | cTrader demo account | From 28 December 2026 |
| [EUR/JPY gotobi](#eurjpy-gotobi) | Buys euros the night before Japanese payment days | cTrader demo account | From 29 December 2026 |
| [S&P 500 stocks](#sp-500-stocks-retired) | Buys pullbacks after a breakout | Interactive Brokers paper account | Stopped on 25 December 2026 |

### Bitcoin trend

The account is simulated because Interactive Brokers' paper trading does not support bitcoin. It starts with 1,000 € and is rebuilt on every run from daily candles, with fees and slippage. It sends no orders.

- **Signal:** nine lookbacks from 5 to 360 days. Each one buys on a close at its N-day high and leaves on a close below the midpoint of its channel, a level that only rises.
- **Size:** the share of lookbacks that are in the market, scaled down when annualised volatility is above 25 %. No leverage.
- **Orders:** decided at the daily close and filled at the next open, only when the target is more than 10 points away from the current exposure or drops to zero.

### USD/JPY overnight breakout

Trades from Sunday to Thursday night. Times are New York time.

- **Box:** the high and low of the bid price between 19:00 and 23:00. It is traded only if it measures at least 2 pips and less than the median of the previous 20 valid nights.
- **Entry:** from 23:00 to 03:00, a buy stop at the high and a sell stop at the low. The first fill cancels the other order. Orders are withdrawn while the spread is above 3 pips.
- **Exit:** a stop at the other side of the box, or a close at 12:00. There is no profit target.
- **Risk:** 1 % of the balance per trade, or 0.5 % after a losing streak. One trade per night.

### Gold/bitcoin rotation

Holds a gold ETC and a bitcoin ETP listed in Europe, both in euros, or stays in cash.

- **Signal:** Wednesday at 16:00 New York time. Three systems, of 4, 8 and 12 weeks, manage a third of the account each. Each one picks bitcoin or gold, whichever rose more, and cash if neither rose.
- **Size:** each system is scaled down when the 12-week annualised volatility of its asset is above 20 %.
- **Orders:** market orders for whole units at 10:00 UTC on the next trading day, sells first, only when a weight is more than 10 points away from its target or drops to zero.

The paper account is far larger than the capital being tested, so the bot keeps its own 1,000 € ledger from the actual fills. It checks that ledger against the broker before trading and stops if they differ.

### S&P 500 weak closes

- **Check:** once per session, five minutes before the New York close. It measures where the price sits in the day's range, from 0 at the low to 1 at the high.
- **Entry:** a market buy below 0.20, with no open position.
- **Exit:** a market sell above 0.50, never on the day of the purchase.
- **Size:** up to one times the balance.

It has no stop, target or time limit, on purpose: that is how it was tested. It shares the demo account with the USD/JPY bot, and each bot only sees the positions that carry its own label.

### EUR/JPY gotobi

Japanese companies settle many invoices on *gotobi* days: the 5th, 10th, 15th, 20th, 25th and 30th. They buy foreign currency for the Tokyo fixing at 9:55, which tends to weaken the yen in the hours before it.

- **Days:** a date that is not a Japanese business day moves to the previous one. Those that land on a Monday are skipped, to avoid holding over the weekend.
- **Entry:** a market buy at 15:55 UTC on the day before. It waits up to 15 minutes while the spread is above 3 pips.
- **Exit:** a market sell at 00:55 UTC, the time of the fixing, or a 60-pip stop.
- **Risk:** 1 % of its own capital per trade.

It shares the cTrader account with two other bots, so it keeps its own capital, 1,000 € at the start, and updates it with the result of each of its trades.

### S&P 500 stocks (retired)

An adaptation of Critical Trading's *Systematic market structure trading strategy*, ported from AmiBroker AFL. It was stopped because it loses money in the backtest once costs are included. The code stays, and its backtester still works on its own.

- **Setup:** a stock breaks its 63-session high, then falls more than 2 × ATR(20) below the low of the breakout day within 10 sessions and closes below its open.
- **Filter:** no entries when the VIX is above the 85th percentile of its last 100 sessions.
- **Entry:** at the next open, least volatile stocks first, up to 10 positions of 20 % of the account each.
- **Exit:** a stop 3 × ATR below the signal close, or a sale in the last minute of a session if the price beats the previous two closes.

## How it works

```mermaid
flowchart LR
    C[cron] --> S[Strategy]
    S --> G{Demo guard}
    G -- not provably demo --> X[Stop]
    G -- demo --> B[IB Gateway or cTrader]
    B --> L[Structured logs]
```

Everything runs on an always-on Linux laptop, where `cron` starts each active strategy on its schedule. The bitcoin simulation is the exception to the diagram: it has no broker, so it needs no guard.

**The demo guard** (`src/demo_guard.py`) refuses to trade unless the session is provably a demo, and it has no off switch:

- **Interactive Brokers:** only a local connection on the paper trading ports, and every account in the session must be a demo account.
- **cTrader:** only the demo server, which must also state that the chosen account is not live.

## Code layout

Each strategy has its own folder. `tests/` follows the same structure.

| Path | Contents |
| --- | --- |
| `src/bitcoin/` | Bitcoin rules and simulated account |
| `src/dolar_yen/` | USD/JPY rules and overnight run |
| `src/oro_bitcoin/` | Gold/bitcoin rules, ledger and daily run |
| `src/cierres_debiles/` | S&P 500 weak closes and the New York trading calendar |
| `src/gotobi/` | EUR/JPY gotobi and the Japanese holiday calendar |
| `src/acciones/` | Retired stock strategy and its backtester |
| `src/brokers/` | cTrader client, and logging for the Interactive Brokers client |
| `src/demo_guard.py` | The demo guard |
| `src/events.py` | JSON-lines logging with secrets redacted |
| `src/runtime.py` | Saved state, one-time alerts and single-process lock shared by the bots |
| `src/usdjpy.py`, `src/rotacion.py`, `src/sp500.py`, `src/eurjpy.py`, `src/bot.py`, `src/backtest.py` | Launchers |

## Try it

You need Python 3.13. These commands use no broker account and send no orders.

```bash
git clone https://github.com/ar70n/trading-bot.git
cd trading-bot
python3 -m venv venv
venv/bin/pip install -r requirements.txt -r requirements-dev.txt

# Bitcoin account simulated from a given day
venv/bin/python src/bitcoin/btc_sim.py 2026-12-23

# Stock backtest on a reproducible synthetic market
venv/bin/python src/backtest.py --synthetic --seed 42
```

> [!WARNING]
> `src/usdjpy.py`, `src/rotacion.py`, `src/sp500.py`, `src/eurjpy.py` and `src/bot.py` send orders to the demo accounts. Do not run them just to try things out.

### Backtest with your own data

The stock backtester drives the same code as the live strategy against a simulated broker, with no look-ahead. Synthetic data checks the mechanics, not the returns.

```bash
venv/bin/python src/backtest.py --csv-dir data/ --membership membership.csv \
    --commission-per-share 0.005 --commission-min 1 --slippage-bps 5
```

- `data/` holds one `SYMBOL.csv` per stock plus `VIX.csv`, with the columns `date,open,high,low,close,volume` and ISO dates.
- `--membership` is optional. It takes a `symbol,start,end` file and limits the universe to the index members on each date, which reduces survivorship bias.

### Checks

```bash
venv/bin/ruff check .
venv/bin/mypy
venv/bin/pytest
```

This repository is a published copy of the code that runs on the laptop, so pull requests are not merged here.

## Credits

The stock strategy is by [Critical Trading](https://www.critical-trading.com), presented in [part 1](https://youtu.be/QKCDt2QnmeM) and [part 2](https://youtu.be/rKGXIopVeQ0).
