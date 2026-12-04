"""冻结回测回归用的日线 (testdata/backtest/ohlcv.csv.gz)。

只在想换数据时手动跑一次 (联网, yfinance), 平时 CI 只读冻结的文件, 不联网、结果每次一样。
换了数据 = 基线全变, 跑完记得 `python research/regression_backtest.py --update` 并在 PR 里说明。

口径与 scanner.batch_history 一致: auto_adjust=True (拆股 + 除息前复权)。只存公开行情。

运行: .venv/bin/python research/freeze_regression_data.py
"""
import sys
from pathlib import Path

import pandas as pd
import yfinance as yf

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "testdata" / "backtest" / "ohlcv.csv.gz"

# 固定样本, 不跟 watchlist.toml 走 (加减标的不该让基线变):
# 指数/大盘、半导体、高 beta、防御、商品、2021 年后上市的, 各类都有
SYMBOLS = ["QQQ", "SPY", "NVDA", "AAPL", "MSFT", "GOOG", "AMZN", "META", "TSLA",
           "TSM", "ASML", "COHR", "ISRG", "COST", "KO", "GLD",
           "MSTR", "COIN", "HOOD", "SOFI", "RKLB"]
REGIME = ["^VIX", "^VIX3M"]
START, END = "2016-01-01", "2026-12-04"   # END 不含: 最多到 12-03 收盘
# 2026-12-04 冻结的那份: 个股实际到 2026-12-02 (yfinance 当时还没有 12-03 的个股日线),
# ^VIX/^VIX3M 到 2026-12-03。日期以文件为准, 不以 END 为准。


def main() -> int:
    df = yf.download(SYMBOLS + REGIME, start=START, end=END, interval="1d",
                     auto_adjust=True, group_by="ticker", progress=False,
                     threads=True)
    rows = []
    for sym in SYMBOLS + REGIME:
        sub = df[sym].dropna(subset=["Close"])
        if sub.empty:
            print(f"{sym}: 没数据", file=sys.stderr)
            return 1
        sub = sub[["Open", "High", "Low", "Close", "Volume"]].copy()
        sub["Symbol"] = sym
        rows.append(sub)
    out = pd.concat(rows)
    out.index.name = "Date"
    out = out.reset_index()
    out["Date"] = out["Date"].dt.strftime("%Y-%m-%d")
    for c in ["Open", "High", "Low", "Close"]:
        out[c] = out[c].round(4)
    out["Volume"] = out["Volume"].fillna(0).astype("int64")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    out[["Symbol", "Date", "Open", "High", "Low", "Close", "Volume"]].to_csv(
        OUT, index=False, compression={"method": "gzip", "mtime": 0})
    print(out.groupby("Symbol")["Date"].agg(["min", "max", "count"]).to_string())
    print(f"-> {OUT} ({OUT.stat().st_size / 1e6:.2f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
