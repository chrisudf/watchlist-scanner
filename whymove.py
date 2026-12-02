"""为什么在动 —— 大涨大跌的个股附几条线索 (2026-12-01, Howl 评测第 ③ 项)。

只做提示, 不进状态机/门控/票据。触发: 当日 |涨跌| >= why_pct, 或
|涨跌| >= move_alert_pct 且相对大盘/板块的残差 >= why_resid_z 个σ。线索四类:

1. 大盘/板块: 当日 SPY 涨跌; 配了 peer (watchlist.toml 每只票的 `peer`, 如 NVDA =
   "SMH") 的再看板块 ETF。对基准 (有 peer 用 peer, 没有用 SPY) 做过去 120 个交易日
   (不含今天) 的 β 回归, "按 β 该动多少" 之外的是残差, 再用残差的日标准差归一化。
   残差小 = 跟着大盘/板块走, 不用找个股原因。
2. 申报: 近 2 个交易日的 8-K / 增发 —— 复用 r["8k"]["events"], 不另发请求。
3. 评级: yfinance `upgrades_downgrades` 近 2 个交易日的上调/下调/首次覆盖/目标价变动。
4. 新闻: Yahoo 个股 RSS (`feeds.finance.yahoo.com/rss/2.0/headline`) 近 24 小时前 3 条
   标题。yfinance 的 `news` (1.5.2 / 1.7.0) 2026-12-01 实测报 "YAHOO! FINANCE IS
   CURRENTLY DOWN", RSS 同时是 200。

每只触发的票多 2 个请求 (评级 + RSS), 平时 0-3 只。任何一路失败只少那一条线索。
"""

from __future__ import annotations

import re
import urllib.request
import xml.etree.ElementTree as ET_XML
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import numpy as np
import pandas as pd

MARKET = "SPY"
LOOKBACK = 120          # β 回归用的交易日数 (不含今天)
MIN_OBS = 60            # 少于这么多重叠日不算 β
RATING_DAYS = 2         # 评级/申报回看几个交易日 (含今天)
NEWS_HOURS = 24
NEWS_MAX = 3
RSS_URL = "https://feeds.finance.yahoo.com/rss/2.0/headline?s={}&region=US&lang=en-US"
TIMEOUT = 10

ACTION_CN = {"up": "上调", "down": "下调", "init": "首次覆盖", "main": "维持",
             "reit": "重申"}


# --------------------------------------------------------------------------
# 纯函数
# --------------------------------------------------------------------------

def beta_resid(stock: pd.Series, bench: pd.Series,
               lookback: int = LOOKBACK) -> dict | None:
    """收盘价序列 -> 今天相对基准的拆解; 最后一根日期对不上或样本不够 -> None。

    {"r": 今天涨跌, "rb": 基准今天涨跌, "beta", "exp": β×rb, "resid": r-exp,
     "sigma": 残差日标准差, "z": resid/sigma} —— 都是百分数。"""
    s, b = stock.dropna(), bench.dropna()
    if s.empty or b.empty or s.index[-1].date() != b.index[-1].date():
        return None
    rets = pd.concat([s.pct_change(), b.pct_change()], axis=1, join="inner").dropna()
    if len(rets) < MIN_OBS + 1:
        return None
    today, past = rets.iloc[-1], rets.iloc[:-1].iloc[-lookback:]
    x, y = past.iloc[:, 1].to_numpy(), past.iloc[:, 0].to_numpy()
    var = float(np.var(x))
    if var <= 0:
        return None
    beta = float(np.cov(x, y, bias=True)[0, 1] / var)
    sigma = float(np.std(y - beta * x)) * 100
    r, rb = float(today.iloc[0]) * 100, float(today.iloc[1]) * 100
    resid = r - beta * rb
    return {"r": r, "rb": rb, "beta": beta, "exp": beta * rb, "resid": resid,
            "sigma": sigma, "z": resid / sigma if sigma > 0 else 0.0}


def triggered(change_pct: float, z: float | None, s: dict) -> bool:
    if abs(change_pct) >= s["why_pct"]:
        return True
    return (z is not None and abs(change_pct) >= s["move_alert_pct"]
            and abs(z) >= s["why_resid_z"])


def verdict(z: float, bench: str) -> str:
    a = abs(z)
    if a < 1:
        return f"主要跟着 {bench} 走"
    if a < 2:
        return "一部分是自身"
    return "主要是自身"


def since(today: date, days: int = RATING_DAYS, holidays=()) -> date:
    """含今天在内往回 days 个 NYSE 交易日的第一天。holidays = scanner.NYSE_HOLIDAYS
    (#47 评审: 只跳周末的话, 感恩节次日 11/27 往回一天落在 11/26 休市日, 真正的
    前一交易日 11/25 的申报和评级就漏了)。"""
    return np.busday_offset(np.datetime64(today), -(days - 1), roll="backward",
                            holidays=[np.datetime64(h) for h in holidays]).astype(date)


def rating_lines(df: pd.DataFrame | None, today: date, holidays=()) -> list[str]:
    """yfinance upgrades_downgrades -> 近 RATING_DAYS 个交易日有信息量的几条。
    维持/重申且目标价没变的不列 (每天都有一堆, 不解释任何涨跌)。"""
    if df is None or getattr(df, "empty", True):
        return []
    start = pd.Timestamp(since(today, holidays=holidays))
    out = []
    for ts, row in df.sort_index(ascending=False).iterrows():
        if ts < start:
            break
        act = str(row.get("Action") or "")
        cur, prior = row.get("currentPriceTarget"), row.get("priorPriceTarget")
        pt = ""
        if cur and cur == cur and cur > 0:                 # NaN != NaN
            pt = (f", 目标 ${prior:g}→${cur:g}"
                  if prior and prior == prior and prior > 0 and prior != cur
                  else f", 目标 ${cur:g}")
        moved_pt = bool(prior and prior == prior and prior > 0 and cur
                        and cur == cur and prior != cur)
        if act in ("main", "reit") and not moved_pt:
            continue
        grade = (f"{row.get('FromGrade')}→{row.get('ToGrade')}"
                 if row.get("FromGrade") and row.get("FromGrade") != row.get("ToGrade")
                 else str(row.get("ToGrade") or ""))
        out.append(f"{ts:%m-%d} {row.get('Firm')} {ACTION_CN.get(act, act)} {grade}{pt}"
                   .replace("  ", " ").strip())
    return out


def relevant(title: str, sym: str, kws) -> bool:
    """标题里出现代码或公司关键词才算这只票的新闻。Yahoo 个股 RSS 很松: 11/30 的
    GOOG feed 前三条是 Amazon Trainium、Amazon 黑五、Broadcom。"""
    words = [sym.split("-")[0], *kws]
    return any(re.search(rf"(?<![A-Za-z]){re.escape(w)}(?![A-Za-z])", title, re.I)
               for w in words if w)


def parse_rss(xml: bytes | str, now: datetime, hours: int = NEWS_HOURS,
              n: int = NEWS_MAX, sym: str = "", kws=()) -> list[dict]:
    """Yahoo RSS -> 近 hours 小时、发布不晚于 now、和这只票相关 (sym 给了才查) 的
    前 n 条 {"title", "url", "when"(UTC)}。"""
    root = ET_XML.fromstring(xml)
    cutoff = now - timedelta(hours=hours)
    items = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        try:
            when = parsedate_to_datetime(it.findtext("pubDate") or "")
        except (TypeError, ValueError):
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if sym and not relevant(title, sym, kws):
            continue
        if title and cutoff <= when <= now:
            items.append({"title": title, "url": link,
                          "when": when.astimezone(timezone.utc)})
    items.sort(key=lambda d: d["when"], reverse=True)
    return items[:n]


def filing_lines(r: dict, today: date, holidays=()) -> list[str]:
    """r["8k"]["events"] 里近 RATING_DAYS 个交易日的申报 (含 ⚪)。"""
    start = since(today, holidays=holidays).isoformat()
    out = []
    for e in (r.get("8k") or {}).get("events", []) or []:
        if e.get("filed", "") < start:
            continue
        mark = {"urgent": "🔴", "important": "🟠"}.get(e.get("tier"), "⚪")
        labels = " · ".join(f"{it} {name}".strip() for it, name, _lv in e.get("labels", []))
        out.append(f"{mark} {e.get('form')} {labels} ({e['filed'][5:]})")
    return out


# --------------------------------------------------------------------------
# 取数 (可替换, 测试里打桩)
# --------------------------------------------------------------------------

def fetch_ratings(sym: str):
    import yfinance as yf
    return yf.Ticker(sym).upgrades_downgrades


def fetch_news(sym: str) -> bytes:
    req = urllib.request.Request(RSS_URL.format(sym),
                                 headers={"User-Agent": "watchlist-scanner/1.0"})
    return urllib.request.urlopen(req, timeout=TIMEOUT).read()


def fetch_bench(symbols: list[str]) -> dict[str, pd.Series]:
    import yfinance as yf
    df = yf.download(symbols, period="1y", interval="1d", auto_adjust=True,
                     group_by="ticker", progress=False, threads=True)
    out = {}
    for sym in symbols:
        try:
            c = df[sym]["Close"].dropna()
        except KeyError:
            continue
        if not c.empty:
            out[sym] = c
    return out


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------

def explain(sym: str, close: pd.Series, change_pct: float, peer: str,
            bench: dict[str, pd.Series], s: dict) -> dict | None:
    """不发请求的部分: 是否触发 + 大盘/板块拆解。没触发 -> None。"""
    mkt = beta_resid(close, bench[MARKET]) if MARKET in bench else None
    # 配了 peer 就只对 peer 拆; peer 没取到 = 不拆 (#47 评审: 原来静默退回 SPY, 半导体
    # 跟着 SMH 跌也会被写成"主要是自身")。只有没配 peer 的票才对 SPY
    ref_sym = peer or MARKET
    ref = beta_resid(close, bench[ref_sym]) if ref_sym in bench else None
    if not triggered(change_pct, ref["z"] if ref else None, s):
        return None
    use_peer = ref is not None and ref_sym != MARKET
    return {"change": change_pct, "market": mkt, "ref": ref, "ref_sym": ref_sym,
            "peer": ref_sym if use_peer else None,
            "peer_chg": ref["rb"] if use_peer else None}


def run(results: list[dict], cfgs: dict, hist: dict, today: date, s: dict, *,
        bench: dict[str, pd.Series] | None = None, now: datetime | None = None,
        ratings_fn=fetch_ratings, news_fn=fetch_news, bench_fn=fetch_bench,
        holidays=()) -> dict:
    """给触发的个股挂 r["why"]; 返回 {"n", "errors"}。整段失败由调用方兜底。
    holidays = NYSE 休市日 (回看"近 2 个交易日"用)。"""
    stocks = [r for r in results
              if cfgs[r["symbol"]].get("kind", "stock") == "stock" and r.get("tech")]
    errors: dict[str, str] = {}
    # 触发至少要 |涨跌| >= move_alert_pct; 一只都没有就不拉基准 (平静日 0 请求)
    stocks = [r for r in stocks if abs(r["tech"]["change_pct"]) >= s["move_alert_pct"]]
    if not stocks:
        return {"n": 0, "errors": errors}
    if bench is None:
        peers = sorted({cfgs[r["symbol"]].get("peer") for r in stocks} - {None, ""})
        want = [MARKET] + peers
        try:
            bench = bench_fn(want)
        except Exception as e:      # noqa: BLE001
            bench, errors["bench"] = {}, f"{type(e).__name__}: {e}"
        else:
            # 请求成功但缺了 (Yahoo 回空表 / 少列): fetch_bench 会静默丢掉, 这里要报出来
            # (#47 评审) —— 否则报告既没有 β 拆解也没有"取不到"的提示
            lost = [x for x in want if x not in bench]
            if lost:
                errors["bench"] = f"Yahoo 没返回 {', '.join(lost)}"
    now = now or datetime.now(timezone.utc)
    n = 0
    for r in stocks:
        sym, t = r["symbol"], r["tech"]
        h = hist.get(sym)
        if h is None or "Close" not in h:
            continue
        close = h["Close"]
        info = explain(sym, close, t["change_pct"], cfgs[sym].get("peer") or "",
                       bench, s)
        if info is None:
            continue
        n += 1
        info["filings"] = filing_lines(r, today, holidays)
        ref = info["ref"]
        if ref is not None and abs(ref["z"]) < 1:
            # 基本是 β: 拆解那一行就是答案, 不去翻评级和新闻 (省两个请求, 也不堆噪声)
            info["ratings"], info["news"], info["beta_only"] = [], [], True
            r["why"] = info
            continue
        try:
            info["ratings"] = rating_lines(ratings_fn(sym), today, holidays)
        except Exception as e:      # noqa: BLE001
            info["ratings"], info["ratings_err"] = [], f"{type(e).__name__}"
        try:
            info["news"] = parse_rss(news_fn(sym), now, sym=sym,
                                     kws=cfgs[sym].get("news_kw") or ())
        except Exception as e:      # noqa: BLE001
            info["news"], info["news_err"] = [], f"{type(e).__name__}"
        r["why"] = info
    return {"n": n, "errors": errors}


def _md_link(title: str, url: str) -> str:
    """RSS 标题 / 链接是外部输入 (#47 评审): 标题里的 [ ] ( ) 换成全角, 拼不出新的
    Markdown 链接; 链接只收 http(s), 其余只写标题; 链接里的括号和空格编码掉。"""
    safe = (title.replace("[", "［").replace("]", "］")
            .replace("(", "（").replace(")", "）"))
    if not re.match(r"https?://[^\s]+$", url or ""):
        return safe
    return f"[{safe}]({url.replace('(', '%28').replace(')', '%29')})"


def _move_line(sym: str, w: dict) -> str:
    head = f"- **{sym}** {w['change']:+.1f}%"
    ctx = []
    m = w.get("market")
    if m:
        ctx.append(f"SPY {m['rb']:+.1f}%")
    if w.get("peer"):
        ctx.append(f"{w['peer']} {w['peer_chg']:+.1f}%")
    ref = w.get("ref")
    if ref:
        ctx.append(f"对 {w['ref_sym']} β {ref['beta']:.1f} → 该动 {ref['exp']:+.1f}%, "
                   f"自身 {ref['resid']:+.1f}% ({ref['z']:+.1f}σ) — "
                   f"{verdict(ref['z'], w['ref_sym'])}")
    return head + (f" ({'; '.join(ctx)})" if ctx else "")


def report_block(results: list[dict], meta: dict | None) -> list[str]:
    """开盘/尾盘报告的"为什么在动"段; 没有触发的票 -> 整段不出。"""
    if meta is None:
        return []
    hits = [r for r in results if r.get("why")]
    if not hits and not meta.get("errors"):
        return []
    lines = ["## 为什么在动", ""]
    for r in sorted(hits, key=lambda r: -abs(r["why"]["change"])):
        w = r["why"]
        lines.append(_move_line(r["symbol"], w))
        for f in w["filings"]:
            lines.append(f"  - 申报: {f}")
        for x in w["ratings"]:
            lines.append(f"  - 评级: {x}")
        for item in w["news"]:
            lines.append(f"  - 新闻 {item['when']:%m-%d %H:%M}Z: {_md_link(item['title'], item['url'])}")
        missing = [k for k, v in (("评级", w.get("ratings_err")), ("新闻", w.get("news_err")))
                   if v]
        if w.get("beta_only"):
            continue
        if not (w["filings"] or w["ratings"] or w["news"]):
            lines.append("  - 申报/评级/新闻都没有线索" + ("" if not missing
                                                       else f" ({'、'.join(missing)}取数失败)"))
        elif missing:
            lines.append(f"  - ({'、'.join(missing)}取数失败)")
    if meta.get("errors", {}).get("bench"):
        # 只缺一部分时说清楚是哪几个、影响哪些票 (Copilot 第四轮: 原文案像是全部没拆)
        lines.append(f"- ⚠️ 大盘/板块行情取不到 ({meta['errors']['bench']}) — 以它为基准的票"
                     "不做 β 拆解, 其余照常")
    lines += ["", "> 触发: 涨跌 ≥ why_pct, 或 ≥ move_alert_pct 且相对基准 ≥ why_resid_z σ。"
              "β 用过去 120 个交易日 (不含今天) 对 peer (没配用 SPY) 回归; σ = 残差日标准差。"
              "评级/申报回看 2 个交易日, 新闻 24 小时 (Yahoo RSS, 标题含代码或 news_kw 才列); "
              "残差 < 1σ 的只给拆解, 不查评级新闻。只做线索, 不进信号。", ""]
    return lines
