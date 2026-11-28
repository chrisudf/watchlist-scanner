#!/usr/bin/env python3
"""未来 10 个交易日的事件表 (尾盘报告一段) — 只做提示, 不进状态机/门控/票据.

2026-11-29 加 (Howl 评测后排第二的一项)。把这几样按交易日排在一起:
  - 宏观: FOMC 决议、CPI、非农 (官方日程手抄在下面, 写明录到哪天)
  - 期权到期: 月度 OPEX (第三个周五, 遇休市提前到周四)、四巫日 (3/6/9/12 月)
  - 个股: watchlist 和持仓的财报日、已公布的除息日 (yfinance calendar)
  - 你自己的期权到期 (读 ibkr-portfolio 的持仓文件, SCAN_IBKR_DIR)
  - 休市 / 半日市 (scanner 的 NYSE 日历)

为什么要: 除息前一天收盘, 实值的卖出 call (备兑 / PMCC 短腿) 时间价值小于股息就可能
被提前行权; CPI / FOMC 前后 VIX 容易跳 (正好对上倒挂门控); 自己的期权哪天到期
要提前安排展期。

数据源:
  - FOMC: federalreserve.gov/monetarypolicy/fomccalendars.htm (2026-11-29 读, 页面
    2026-11-18 更新; 2027 年每次会议都"在上一次会议确认前是暂定")
  - CPI / 非农: bls.gov/schedule/news_release/cpi.htm、empsit.htm (2026-11-29 读)
  - 除息 / 财报: yfinance Ticker.calendar —— 只有公司已公布的才有; 过去的除息日不算
"""
from __future__ import annotations

import glob
import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path

WINDOW_TRADING_DAYS = 10

# (决议日 = 会议第二天, 有 SEP 点阵图)
FOMC = [(date.fromisoformat(d), sep) for d, sep in (
    ("2026-12-09", True),
    ("2027-01-27", False), ("2027-03-17", False), ("2027-04-28", False),
    ("2027-06-09", False), ("2027-07-28", False), ("2027-09-15", False),
    ("2027-10-27", False), ("2027-11-17", False),
)]
# (发布日, 数据月份) 08:30 ET
CPI = [(date.fromisoformat(d), m) for d, m in (
    ("2026-12-10", "11 月"), ("2027-01-13", "12 月"), ("2027-02-11", "1 月"),
    ("2027-03-10", "2 月"), ("2027-04-13", "3 月"), ("2027-05-12", "4 月"),
    ("2027-06-10", "5 月"), ("2027-07-14", "6 月"), ("2027-08-11", "7 月"),
    ("2027-09-14", "8 月"), ("2027-10-14", "9 月"), ("2027-11-10", "10 月"),
    ("2027-12-10", "11 月"),
)]
NFP = [(date.fromisoformat(d), m) for d, m in (
    ("2026-12-04", "11 月"), ("2027-01-08", "12 月"), ("2027-02-05", "1 月"),
    ("2027-03-05", "2 月"), ("2027-04-02", "3 月"), ("2027-05-07", "4 月"),
    ("2027-06-04", "5 月"), ("2027-07-02", "6 月"), ("2027-08-06", "7 月"),
    ("2027-09-03", "8 月"), ("2027-10-08", "9 月"), ("2027-11-05", "10 月"),
    ("2027-12-03", "11 月"),
)]
# 手抄的日程录到哪天 —— 窗口超出就在报告里提醒去官网补
MACRO_THROUGH = {"FOMC": FOMC[-1][0], "CPI": CPI[-1][0], "非农": NFP[-1][0]}
WEEKDAY = "一二三四五六日"


# --------------------------------------------------------------------------
# 日历 (pure)
# --------------------------------------------------------------------------

def is_trading_day(d: date, holidays) -> bool:
    return d.weekday() < 5 and d not in holidays


def trading_days(after: date, n: int, holidays) -> list[date]:
    """after 之后 (不含) 的 n 个交易日。"""
    out, d = [], after
    while len(out) < n:
        d += timedelta(days=1)
        if is_trading_day(d, holidays):
            out.append(d)
    return out


def opex_date(year: int, month: int, holidays) -> date:
    """月度期权到期: 第三个周五; 那天休市就提前到前一个交易日 (2027-03-26 耶稣受难日之类)。"""
    d = date(year, month, 1)
    d += timedelta(days=(4 - d.weekday()) % 7 + 14)
    while not is_trading_day(d, holidays):
        d -= timedelta(days=1)
    return d


def market_events(days: list[date], holidays, half_days) -> list[tuple[date, str]]:
    """窗口内的宏观 / OPEX / 半日市 / 休市 -> [(日期, 文字)]。"""
    if not days:
        return []
    lo, hi = days[0], days[-1]
    out = []
    for d, sep in FOMC:
        if lo <= d <= hi:
            out.append((d, "**FOMC 决议** 14:00 ET" + (" (附 SEP 点阵图)" if sep else "")))
    for d, m in CPI:
        if lo <= d <= hi:
            out.append((d, f"**CPI** ({m}) 08:30 ET"))
    for d, m in NFP:
        if lo <= d <= hi:
            out.append((d, f"**非农** ({m}) 08:30 ET"))
    months = sorted({(d.year, d.month) for d in days})
    for y, m in months:
        ox = opex_date(y, m, holidays)
        if lo <= ox <= hi:
            out.append((ox, "**四巫日** (季度期权/期货同日到期)" if m in (3, 6, 9, 12)
                        else "**月度期权到期** (OPEX)"))
    for d in days:
        if d in half_days:
            out.append((d, "半日市 (股票 13:00 收盘)"))
    d = lo
    while d <= hi:
        if d.weekday() < 5 and d in holidays:
            out.append((d, "**休市**"))
        d += timedelta(days=1)
    return out


def coverage_warnings(days: list[date]) -> list[str]:
    if not days:
        return []
    return [f"- ⚠️ {name} 日程只录到 {through}, 窗口到 {days[-1]} —— 去官网补 "
            "(calendar_events.py 顶部)"
            for name, through in MACRO_THROUGH.items() if days[-1] > through]


# --------------------------------------------------------------------------
# 持仓 (ibkr-portfolio 的落盘文件)
# --------------------------------------------------------------------------

def load_holdings(folder: str | None) -> dict | None:
    """SCAN_IBKR_DIR 下的 U*.json (ibkr-portfolio 的持仓快照) -> 两户合计.

    {"options": [{underlying, expiry(date), strike, right, qty}], "stocks": {sym: qty},
     "prices": {sym: 收盘}, "asof": "文件修改时间"} ; 没配置 = None; 读坏了 = {"error"}。"""
    if not folder:
        return None
    files = sorted(glob.glob(os.path.join(folder, "U*.json")))
    if not files:
        return {"error": f"{folder} 下没有 U*.json"}
    opts: dict[tuple, float] = {}
    stocks: dict[str, float] = {}
    prices: dict[str, float] = {}
    try:
        for f in files:
            d = json.loads(Path(f).read_text(encoding="utf-8"))
            for o in d.get("options") or []:
                exp = datetime.strptime(o["expiry"], "%d%b%y").date()
                k = (o["underlying"], exp, float(o["strike"]), o["right"])
                opts[k] = opts.get(k, 0.0) + float(o["quantity"])
            for s in d.get("stocks") or []:
                stocks[s["symbol"]] = stocks.get(s["symbol"], 0.0) + float(s["quantity"])
                if s.get("close_price"):
                    prices[s["symbol"]] = float(s["close_price"])
        mtime = max(os.path.getmtime(f) for f in files)
    except (OSError, ValueError, KeyError, TypeError) as e:
        return {"error": f"持仓文件读取失败: {type(e).__name__}: {e}"}
    return {"options": [{"underlying": u, "expiry": e, "strike": k, "right": r, "qty": q}
                        for (u, e, k, r), q in opts.items() if q],
            "stocks": {s: q for s, q in stocks.items() if q},
            "prices": prices,
            "asof": datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")}


def held_symbols(h: dict | None) -> set[str]:
    if not h or h.get("error"):
        return set()
    return set(h["stocks"]) | {o["underlying"] for o in h["options"]}


def _opt_text(o: dict) -> str:
    side = "卖" if o["qty"] < 0 else "买"
    kind = "put" if o["right"] == "P" else "call"
    return f"{o['underlying']} {o['strike']:g}{o['right']} {side} {kind} ×{abs(o['qty']):g}"


def expiry_events(h: dict | None, days: list[date]) -> list[tuple[date, str]]:
    """窗口内到期的自己的期权, 同一天合成一行。"""
    if not h or h.get("error") or not days:
        return []
    by_day: dict[date, list[dict]] = {}
    for o in h["options"]:
        if days[0] <= o["expiry"] <= days[-1]:
            by_day.setdefault(o["expiry"], []).append(o)
    return [(d, "你的期权到期: " + "; ".join(_opt_text(o) for o in sorted(
                os, key=lambda o: (o["underlying"], o["strike"]))))
            for d, os in by_day.items()]


def early_assignment_warnings(h: dict | None, exdivs: dict[str, str],
                              prices: dict[str, float]) -> list[tuple[date, str]]:
    """持有卖出 call、除息日在它到期之前 —— 除息前一天收盘实值且时间价值 < 股息
    就可能被提前行权 (拿走股息)。现价拿不到时只说"看一下是否实值"。"""
    if not h or h.get("error"):
        return []
    out = []
    for o in h["options"]:
        if o["right"] != "C" or o["qty"] >= 0:
            continue
        ex = exdivs.get(o["underlying"])
        if not ex:
            continue
        exd = date.fromisoformat(ex)
        if exd > o["expiry"]:
            continue
        px = prices.get(o["underlying"])
        state = ("" if px is None else
                 f" — 现价 {px:,.2f}, {'**实值**' if px > o['strike'] else '虚值'}")
        out.append((exd, f"⚠️ {o['underlying']} 除息, 你有卖出 call "
                         f"{o['strike']:g}C ({o['expiry']:%m-%d} 到期){state}: 除息前一天收盘"
                         "实值且时间价值 < 股息就可能被提前行权"))
    return out


def ticker_events(info: dict[str, dict], days: list[date],
                  held: set[str]) -> list[tuple[date, str]]:
    """info = {sym: {"earnings": iso|''|None, "exdiv": iso|None}} -> 窗口内的财报 / 除息。"""
    if not days:
        return []
    lo, hi = days[0].isoformat(), days[-1].isoformat()
    out = []
    for sym, v in sorted(info.items()):
        tag = " (持仓)" if sym in held else ""
        if v.get("earnings") and lo <= v["earnings"] <= hi:
            out.append((date.fromisoformat(v["earnings"]), f"{sym} 财报{tag}"))
        if v.get("exdiv") and lo <= v["exdiv"] <= hi:
            out.append((date.fromisoformat(v["exdiv"]), f"{sym} 除息{tag}"))
    return out


def next_exdiv(tk, today: date) -> str | None:
    """yfinance calendar 里的除息日 (只要今天及以后的); 没有 / 取数失败 = None。
    调在 next_earnings 之后: Ticker.calendar 有缓存, 不多发请求。"""
    try:
        cal = tk.calendar
        d = cal.get("Ex-Dividend Date") if isinstance(cal, dict) else None
        return d.isoformat() if isinstance(d, date) and d >= today else None
    except Exception:  # noqa: BLE001 — 附加信息, 失败只是不列
        return None


# --------------------------------------------------------------------------
# 报告段
# --------------------------------------------------------------------------

FOOTER = ("> 宏观日程手抄自 Fed / BLS 官网 (FOMC 2027 年的会期在上一次会议确认前是暂定); "
          "OPEX = 第三个周五 (休市提前一天); 除息 / 财报只列公司已公布的 (yfinance)。"
          "卖出 call 在除息前一天收盘实值、时间价值小于股息时可能被提前行权。只做参考。")


def block(today: date, holidays, half_days, info: dict[str, dict],
          holdings: dict | None, prices: dict[str, float] | None = None,
          failed: list[str] | None = None) -> list[str]:
    days = trading_days(today, WINDOW_TRADING_DAYS, holidays)
    held = held_symbols(holdings)
    px = {**(holdings or {}).get("prices", {}), **(prices or {})}
    exdivs = {s: v["exdiv"] for s, v in info.items() if v.get("exdiv")}
    events = (market_events(days, holidays, half_days) + ticker_events(info, days, held)
              + expiry_events(holdings, days)
              + [e for e in early_assignment_warnings(holdings, exdivs, px)
                 if days[0] <= e[0] <= days[-1]])
    by_day: dict[date, list[str]] = {}
    for d, text in events:
        by_day.setdefault(d, []).append(text)
    lines = [f"## 未来 {WINDOW_TRADING_DAYS} 个交易日 "
             f"({days[0]:%m-%d} → {days[-1]:%m-%d})", ""]
    for d in sorted(by_day):
        lines.append(f"- **{d:%m-%d} 周{WEEKDAY[d.weekday()]}** · " + " · ".join(by_day[d]))
    if not by_day:
        lines.append("- 无")
    lines += coverage_warnings(days)
    if failed:
        lines.append(f"- ⚠️ 财报/除息日没取到: {', '.join(sorted(failed))} —— 不等于没有")
    if holdings is None:
        lines.append("- 没配 SCAN_IBKR_DIR: 不列你自己的期权到期和卖出 call 提前行权提醒")
    elif holdings.get("error"):
        lines.append(f"- ⚠️ 持仓没读到 ({holdings['error']}): 不列你自己的期权到期")
    else:
        lines.append(f"- 持仓来自 ibkr-portfolio 快照 ({holdings['asof']})")
    lines += ["", FOOTER, ""]
    return lines
