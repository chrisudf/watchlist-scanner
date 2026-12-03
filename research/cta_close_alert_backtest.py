"""尾盘 CTA ALERT 回测: cta_state.PROJ_ALERT_SYMBOLS 为什么是空的 (尾盘推算只进报告)。

2026-12-03 结论 (Yahoo 复权全历史): QQQ 单日 Δ仓位 ≤ −0.50 之后 20 天跌 ≥5% 的比例,
2017-12 起 47% (n=17), 2000–2017-11 样本外 30% (n=54, 平时 29%), 全历史 34% (n=71),
不如只看"当天跌 ≥1.5%"的 43%; SPY 15% 对平时 17%。先前按 Nasdaq 近 9 年得出的 53% (n=15)
是那段时间特有的。复现: 不带参数跑全历史, 再用 --start / --end 切样本内外。

尾盘报告按 15:45 的现价推算收盘后的仓位; 这里用**收盘价**代替 15:45 的价 (没有逐日
盘中数据), 所以"推算"= 当天结算后的模型。统计:
  1. 每年响几次 (按门槛分; 连续几天算一段, 段与段隔 ≥5 个交易日)
     对照"只看当天跌 ≥1.5%": CTA 条件要比它明显好才有额外信息
  2. 响了之后: 接下来 5 天模型仓位还降多少; 20 天内价格最多跌多少, 跌 ≥5% 的比例
     (和所有交易日的基准比)
  3. 贴线 (收盘离 1/3/6 个月翻转位 < PROJ_NEAR_PCT%) 一年有几天
  4. 累计减仓 (5 / 10 天累计 Δ、离 20 天内最高仓位), 每段只算条件第一次成立那天,
     对照"只看价格: 10 天跌 ≥5% / 离 20 天高点跌 ≥5%"。全历史都在平时附近, 不进 ALERT

运行:
  .venv/bin/python research/cta_close_alert_backtest.py            (Yahoo 复权全历史, 联网)
  .venv/bin/python research/cta_close_alert_backtest.py --end 2017-11-30   (样本外那段)
  .venv/bin/python research/cta_close_alert_backtest.py --nasdaq   (Yahoo 不通时: Nasdaq 近 10 年,
                                                                    未按分红复权 —— 数字只作近似)

局限: 15:45 到收盘之间的变动不在样本里 (贴线的真实误报率测不了); 收盘就是调仓点也是假设。
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cta_state as cta                              # noqa: E402

THRESHOLDS = [0.15, 0.25, 0.35, 0.50]
FWD_DAYS = 20
DROP = -0.05
EPISODE_GAP = 5
_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


def nasdaq_closes(sym: str) -> list[tuple[str, float]]:
    """Nasdaq 日线 (近 10 年, 拆股调整, 未按分红复权), 按日期升序。"""
    url = (f"https://api.nasdaq.com/api/quote/{sym}/historical?assetclass=etf"
           f"&fromdate=2000-01-01&todate={date.today()}&limit=9999")
    req = urllib.request.Request(url, headers={
        "User-Agent": _UA, "Origin": "https://www.nasdaq.com",
        "Referer": "https://www.nasdaq.com/"})
    with urllib.request.urlopen(req, timeout=30) as r:
        rows = json.load(r)["data"]["tradesTable"]["rows"]
    out = []
    for row in rows:
        m, d, y = row["date"].split("/")
        out.append((f"{y}-{m}-{d}", float(row["close"].replace("$", "").replace(",", ""))))
    return sorted(out)


def daily(rows: list[tuple[str, float]]) -> pd.DataFrame:
    """逐日的仓位、各信号、到翻转位的距离 —— 和 cta_state 同一套算术。"""
    closes = [px for _, px in rows]
    exp, _ = cta.exposures(closes)
    df = pd.DataFrame({"close": closes,
                       "position": [None if e is None else max(-1.0, min(1.0, e)) for e in exp]},
                      index=pd.DatetimeIndex([d for d, _ in rows]), dtype=float)
    for n, lb in cta.LOOKBACKS.items():
        ref = df["close"].shift(lb)
        df[f"sig_{n}"] = np.sign(df["close"] / ref - 1.0)
        df[f"dist_{n}"] = (df["close"] / ref - 1.0) * 100
    return df.iloc[max(cta.LOOKBACKS.values()) + 1:].dropna()


def episodes(days: pd.Index, all_days: pd.Index) -> int:
    pos = all_days.get_indexer(days)
    return int(1 + (np.diff(pos) >= EPISODE_GAP).sum()) if len(pos) else 0


def report(sym: str, df: pd.DataFrame, win: pd.Series | None = None) -> None:
    """win: 只统计这些交易日 (--start / --end)。diff、滚动窗口、之后 5/20 天的结果都在
    完整的 df 上算, 窗口只用来筛"哪些天算进统计" —— 先截 df 会让边界上的触发日丢掉
    前面的历史或后面 20 天的结果。"""
    win = pd.Series(True, index=df.index) if win is None else win
    days = df.index[win]
    years = (days[-1] - days[0]).days / 365.25
    delta = df["position"].diff()
    turned = pd.Series(False, index=df.index)
    for n in ("1m", "3m", "6m"):
        turned |= (df[f"sig_{n}"] < 0) & (df[f"sig_{n}"].shift() > 0)
    nxt5 = df["position"].shift(-5) - df["position"]
    low20 = (df["close"][::-1].rolling(FWD_DAYS, min_periods=FWD_DAYS).min()[::-1]
             .shift(-1) / df["close"] - 1)
    valid = low20.notna() & win
    base = (low20[valid] <= DROP).mean()

    print(f"\n## {sym}  {days[0]:%Y-%m-%d} → {days[-1]:%Y-%m-%d} ({years:.1f} 年)")
    print(f"基准: 任一交易日之后 {FWD_DAYS} 天内跌 ≥{-DROP:.0%} 的比例 {base:.0%}")
    print("| 条件 | 天/年 | 段/年 | 之后5天仓位再变 (中位) | 20天内最大跌幅 (中位) | 20天内跌≥5% |")
    print("|---|---|---|---|---|---|")

    def row(label: str, mask: pd.Series) -> None:
        mask = mask & win
        d = df.index[mask]
        v = mask & valid
        print(f"| {label} | {len(d) / years:.1f} | {episodes(d, df.index) / years:.1f} | "
              f"{nxt5[mask].median():+.2f} | {low20[v].median():+.1%} | "
              f"{(low20[v] <= DROP).mean():.0%} (n={int(v.sum())}) |")

    row("1/3/6m 翻空", turned)
    for t in THRESHOLDS:
        row(f"Δ ≤ −{t:.2f}" + (" ← 现行" if t == cta.PROJ_ALERT_DELTA else ""), delta <= -t)
        row(f"翻空 或 Δ ≤ −{t:.2f}", turned | (delta <= -t))
    ret = df["close"].pct_change()
    row("Δ ≤ −0.50 且当天跌 ≥1.5%", (delta <= -0.5) & (ret <= -0.015))
    row("对照: 只看当天跌 ≥1.5%", ret <= -0.015)
    alert_on = "ALERT" if sym in cta.PROJ_ALERT_SYMBOLS else "只进报告"
    print(f"现行: {sym} {alert_on} (PROJ_ALERT_SYMBOLS = {cta.PROJ_ALERT_SYMBOLS})")
    near = pd.Series(False, index=df.index)
    for n in ("1m", "3m", "6m"):
        near |= df[f"dist_{n}"].abs() < cta.PROJ_NEAR_PCT
    near &= win
    print(f"\n贴线 (收盘离 1/3/6m 翻转位 < {cta.PROJ_NEAR_PCT}%): {near.sum() / years:.0f} 天/年; "
          f"其中当天就翻空 {(near & turned).sum() / max(near.sum(), 1):.0%}")
    hits = df.index[(delta <= -cta.PROJ_ALERT_DELTA) & win]
    print(f"Δ ≤ −{cta.PROJ_ALERT_DELTA:.2f} 的全部 {len(hits)} 天: "
          + ", ".join(f"{d:%Y-%m-%d}" for d in hits))
    cumulative(df, years, low20, valid, delta, win)


def first_day(mask: pd.Series) -> pd.Series:
    """条件从不成立变成成立的那天 —— 累计条件会连着成立好几天, 一段只算一次提醒。"""
    mask = mask.fillna(False).astype(bool)
    return mask & ~mask.shift(fill_value=False)


def cumulative(df: pd.DataFrame, years: float, low20: pd.Series, valid: pd.Series,
               delta: pd.Series, win: pd.Series) -> None:
    """分几步减完的仓位 (单日都没到门槛) 值不值得提醒: 和单日条件、只看价格的对照比。
    valid 已经和 win 取过交集; "每段第一天"在完整序列上判断, 再按 win 筛。"""
    p, c = df["position"], df["close"]
    fwd20 = c.shift(-FWD_DAYS) / c - 1
    print(f"\n累计条件 (每段只算第一次成立那天; 平时 {FWD_DAYS} 天后收益中位 "
          f"{fwd20[win].median():+.1%})")
    print("| 条件 | 次数 | 每年 | 20天内跌≥5% | 20天后收益 (中位) |")
    print("|---|---|---|---|---|")
    rows = [
        (f"单日 Δ ≤ −{cta.PROJ_ALERT_DELTA:.2f} (现行)", delta <= -cta.PROJ_ALERT_DELTA),
        ("5 天累计 Δ ≤ −0.80", p - p.shift(5) <= -0.8),
        ("5 天累计 Δ ≤ −1.00", p - p.shift(5) <= -1.0),
        ("10 天累计 Δ ≤ −1.00", p - p.shift(10) <= -1.0),
        ("10 天累计 Δ ≤ −1.20", p - p.shift(10) <= -1.2),
        ("离 20 天内最高仓位 ≤ −1.00", p - p.rolling(20).max() <= -1.0),
        ("离 20 天内最高仓位 ≤ −1.20", p - p.rolling(20).max() <= -1.2),
        ("单日现行 或 10 天累计 Δ ≤ −1.00",
         (delta <= -cta.PROJ_ALERT_DELTA) | (p - p.shift(10) <= -1.0)),
        ("对照: 只看价格, 10 天跌 ≥5%", c / c.shift(10) - 1 <= -0.05),
        ("对照: 只看价格, 离 20 天高点跌 ≥5%", c / c.rolling(20).max() - 1 <= -0.05),
    ]
    for label, mask in rows:
        f = first_day(mask) & win
        v = f & valid
        print(f"| {label} | {int(f.sum())} | {f.sum() / years:.1f} | "
              f"{(low20[v] <= DROP).mean():.0%} (n={int(v.sum())}) | {fwd20[f].median():+.1%} |")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--nasdaq", action="store_true", help="Yahoo 不通时用 Nasdaq 近 10 年 (未复权)")
    ap.add_argument("--start", help="只统计这天及以后 (YYYY-MM-DD); 模型仍用之前的历史热身")
    ap.add_argument("--end", help="只统计这天及以前 (YYYY-MM-DD)")
    args = ap.parse_args()
    if args.nasdaq:
        data = {s: nasdaq_closes(s) for s in cta.INDEXES}
        print("数据: Nasdaq 近 10 年日收盘, **未按分红复权** —— 翻转位差约 0.1–1.3%, 数字只作近似")
    else:
        data = cta.fetch_closes(list(cta.INDEXES))
        print("数据: Yahoo 复权日收盘 (auto_adjust), 和尾盘报告同一来源")
    for sym in cta.INDEXES:
        df = daily(data[sym])
        win = pd.Series((df.index >= (args.start or "1900")) & (df.index <= (args.end or "2999")),
                        index=df.index)
        report(sym, df, win)


if __name__ == "__main__":
    main()
