# watchlist-scanner

**English** | [简体中文](README.zh-CN.md)

[![tests](https://github.com/chrisudf/watchlist-scanner/actions/workflows/tests.yml/badge.svg)](https://github.com/chrisudf/watchlist-scanner/actions/workflows/tests.yml)

A rule-based scanner for a personal US stock watchlist. Twice each trading day it checks every ticker and writes a
report saying what changed, which setups qualify and, where options apply, the exact contract. It can email you the result.

It only makes suggestions. It never places orders.

> Reports, code comments and the detailed docs are in Chinese.

## What you get

| Run | Time (US Eastern) | Contents |
|---|---|---|
| Open | ~09:45 | Gaps, entries into your price zone, upcoming earnings |
| Close | ~15:45 | Full signals, option contracts, market state, risk flags |
| Evening | 22:15 | New insider buys and material SEC filings, emailed only if there are any |
| Pre-market (optional) | 07:00–08:00 | Overnight moves |
| SEC quick check (optional) | Every 15 min, 04:00–09:29 and 16:10–21:59 | New 8-Ks, share offerings and large-holder filings |

Each report is saved as Markdown, and the open, close and pre-market runs also save JSON. Email subjects lead with what
is new, and urgent ones start with `[watchlist] ALERT`, so a mail filter can decide which messages notify your phone.

## How it decides

There are two kinds of entry:

- **Buying weakness.** You set a `value_zone`, the price range where you would be happy to own the stock. When the price
  is in or near it, the scanner looks for a cash-secured put with a strike no higher than the top of that range.
- **Buying confirmed strength.** After a real pullback, at least two of three signals must hold: no new low, a
  high-volume close back above the 20-day average, or a break of the 20-day high. It then looks for a deep in-the-money
  LEAP call (a long-dated option).

Each ticker moves through a small state machine, updated once a day at the close:

```mermaid
stateDiagram-v2
    UPTREND --> PULLBACK: closes below 20-day average
    PULLBACK --> LEFT_ZONE: enters value zone
    PULLBACK --> CONFIRMED: 2 of 3 signals
    CONFIRMED --> TREND: holds 20-day average
    TREND --> PULLBACK: closes below it (stop)
```

Market conditions can override a signal. When the VIX is above the three-month VIX, a sign of market stress, no new
LEAP calls are suggested. Other checks cover VIX futures, implied volatility, earnings dates, liquidity and spreads.
If the data behind a market check is missing, the check is switched off and the report says so.

## Context in the reports

None of these sections trigger trades:

- **Company events:** insider buys, 8-Ks, share offerings, 13D filings, and a 10-day calendar of earnings, dividends,
  Fed meetings and economic data
- **Positioning:** short interest and borrow fees, unusual options volume, large option trades checked against the next day's open interest
- **Market:** an estimate of trend-following funds' positioning, and risk flags for drawdown, trend and volatility
- **Price moves:** how much of a big move came from the market or sector, with related filings, ratings and news
- **Estimates and volume:** analyst revisions and volume by price
- **Bitcoin-linked stocks:** MSTR's value relative to its bitcoin, and the COIN/BTC price ratio

## Quick start

CI runs on Python 3.12; you need 3.11 or later.

**macOS / Linux**

```bash
git clone https://github.com/chrisudf/watchlist-scanner.git
cd watchlist-scanner
python3 -m venv .venv
.venv/bin/pip install yfinance pandas numpy
.venv/bin/python scanner.py --mode close --force
```

**Windows (PowerShell)**

```powershell
git clone https://github.com/chrisudf/watchlist-scanner.git
cd watchlist-scanner
py -3 -m venv .venv
.venv\Scripts\pip install yfinance pandas numpy tzdata
$env:PYTHONUTF8 = "1"
.venv\Scripts\python scanner.py --mode close --force
```

The report appears in `reports/`. `--force` runs outside market hours and counts as a manual test: it doesn't advance
the state machine or add to the history.

Useful options:

| Option | Effect |
|---|---|
| `--tickers NVDA,MSFT` | Scan only these tickers |
| `--no-options` | Technical signals only, much faster |
| `--mode open` | Run the opening scan |
| `--email` | Email the report |

## Set up your watchlist

Edit `watchlist.toml`. The zones already in the file are the author's, so replace them with your own.

```toml
[tickers.XYZ]
kind = "stock"               # stock, etf or index
value_zone = [80.0, 95.0]    # where you would be happy to buy
zone_asof = "2026-12-31"     # when you set it; the scanner warns when it goes stale
```

Without a `value_zone`, the ticker gets no put suggestions. Add `options = false` to skip option contracts altogether.

To turn on SEC data, set `SEC_EMAIL` to your own email address, which the SEC requires of automated clients.

## Run it on a schedule

- **Linux server:** copy `deploy/.env.example` to `.env`, fill in the email settings, then add the lines from
  `deploy/crontab.example`. Check the server's time zone first. Cloud hosts often block SMTP, so use the Resend option there.
- **macOS:** use the included launchd `.plist`, after changing the folder paths in it to yours.

The scanner skips holidays and the wrong daylight-saving slot by itself, and a watchdog alerts you when a report is missing.
The [manual](docs/manual.zh-CN.md#droplet-部署--邮件推送) has the full steps.

## Testing and track record

```bash
.venv/bin/python -m unittest test_signals test_regression
.venv/bin/python research/regression_backtest.py
```

The second command replays the strength signals over frozen daily data for 21 stocks from 2016 to 2026. CI fails if the
result differs from the saved baseline, so a rule change can't alter past signals unnoticed.

The baseline, recorded on 2026-12-04, is a typical trend-following result: many small losses and a few large gains.

| Closed trades | Win rate | Average trade | Median trade | Average hold |
|--:|--:|--:|--:|--:|
| 1,282 | 41.1% | +2.42% | −1.17% | 16 days |

Read it with care: it measures buying the stock, not the option contracts, and the tickers come from today's watchlist,
which favours past winners. `review.py` separately tracks how past suggestions turned out.

## Data sources

Yahoo Finance (prices, options, estimates), SEC EDGAR, CBOE, FINRA, the Options Clearing Corporation, Interactive
Brokers' public borrow file and StrategyTracker. None needs a paid key. Yahoo quotes can be about 15 minutes late, so
check live prices before acting. OCC data is for non-commercial use only. moomoo trade direction and LLM notes are
optional and need your own keys.

## More documentation

These are in Chinese:

- [Full manual](docs/manual.zh-CN.md): every rule, threshold, report section and backtest
- [Lessons learned](lesson.md) and [roadmap](todo.md)

Related projects: [sec-filing-downloader](https://github.com/chrisudf/sec-filing-downloader) (filings and valuation) and
[TickerWing](https://github.com/chrisudf/tickerwing) (phone app).

## Disclaimer

For research and education only. Nothing here is investment advice, and options can lose their entire value.
