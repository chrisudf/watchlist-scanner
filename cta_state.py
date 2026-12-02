"""市场状态 (CTA): 趋势跟踪基金站在哪, QQQ / SPY 各属于哪种状态。

为什么放在报告开头
==================
CTA 什么时候卖没法提前看到, 但还**剩多少**可以算: 模型是机械的, 它的仓位、
每个信号的翻转价、仓位在自己历史里有多满, 全都算得出来。换来的是一条事先
定好的规则, 而不是临场判断。每个指数归到三种状态之一:

  loaded     (提示) 满仓: 敞口在近 10 年 ≥ 第 LOADED_PCTL 分位, 且离现价
             下方最近的 1/3/6 个月翻转位不到 LOADED_FLIP_PCT%。真破位时机械
             卖盘最大; VIX 还低 (< CHEAP_HEDGE_VIX) 时对冲也最便宜。但它**不是
             报警**: 2016–2026 回测里满仓日之后 20 天跌 ≥5% 的概率反而低于
             平时 (QQQ 5% 对 24%, SPY 8% 对 15%) —— 是平稳上涨的状态。
  selling    (红) 市场恐慌中: VIX/VIX3M ≥ 1 (期限结构倒挂) 且 1/3/6 个月信号
             至少一个已翻空。key 叫 selling, 但测的是**市场恐慌**, 不是模型自己
             在卖: QQQ 2026-11-17–27 一直是这个状态, 模型仓位只从 −0.23 到 −0.24。
  exhausted  (绿) CTA 短期不会再大卖: 仓位 ≤ EXHAUSTED_POS (已转空), EWMA
             波动率比近 VOL_PEAK_SESSIONS 个交易日的峰值回落 ≥ VOL_DECLINE, 且
             VIX 未倒挂。**只回答"CTA 还会不会大量卖", 不是买点。** 2016–2026:
             之后 10 天 CTA 再卖 ≥0.5 的几乎没有 (QQQ 0/209、SPY 1/155 天), 再卖
             ≥0.25 的 21% / 18%, 集中在 2022 熊市; 但之后 20 天价格跌 ≥5% 的概率
             QQQ 44%、SPY 31%, 比平时 (24% / 15%) 还高。2026-11 是反例: QQQ 11/4
             触发, 第二天跌 6.5%; 11/12–13 触发, 11/20 又跌 5.7% —— 这期间模型
             仓位一直在 −0.17 到 −0.24, 下跌的驱动力不是 CTA。门槛不取 −0.5: 那样
             一年只触发约 5 天 (2026 年 0 天), 价格表现 (28–29% 跌 ≥5%) 也不更好。
             2026-12-02 之前是"分位 ≤ 20": 模型长期偏多, 仓位回到 0 就排进最低
             20%, 离满空还有一整格 (SPY 2026-03-11 仓位 0.00, 3/25 降到 −0.57),
             22% 的这种日子 10 天内转成 selling。见 lesson.md 同日条目。

其余是 neutral。VIX 取不到时, 需要 VIX 的两个状态记 unknown —— 取不到不能
当成"没倒挂"。

模型
====
和 ibkr-portfolio 的 parser/cta_state.py (以及 cta-replicator 的
build_positions / position_percentile / flip_levels) 同一套算术、同一组阈值,
用纯 Python 写以便逐项对得上:

  signal_L   = sign(close / close[L 个交易日前] - 1), L = 21/63/126/252
  composite  = 四个信号的均值 (不足 252 天时只平均已有的, 同 pandas 跳过 NaN)
  leverage   = min(TARGET_VOL / EWMA 年化波动率, MAX_LEV), lambda 0.94,
               第一个收益率的平方做初值
  exposure   = composite * leverage (不截断, 最多 ±MAX_LEV)
  position   = clip(exposure, -1, 1)

用复权日收盘 (yfinance auto_adjust), QQQ 代 NQ、SPY 代 ES。分位是**敞口**在最近
PCTL_WINDOW 个交易日里的 mid-rank —— 不用截断后的仓位排: 仓位有 ~28% (QQQ)
/ ~50% (SPY) 的日子顶在 +1, 并列算一半后最高只到 86 / 75 分位, loaded 永远
触发不了。分位只给 loaded 用; exhausted 看仓位绝对值 (≤ EXHAUSTED_POS), 不看分位,
所以敞口在 −1 以下拉开的排名不影响它。模型只用收盘对收盘: 未收盘 (或收盘不到
SETTLE_MIN 分钟) 的当天 bar 一律丢掉, 盘中价当收盘会把每个信号和翻转位都带偏。

不估算资金量; 请求里只有指数代码, 不涉及任何账户。
"""
from __future__ import annotations

import math
from datetime import datetime, time as dtime
from typing import Callable

LOOKBACKS = {"1m": 21, "3m": 63, "6m": 126, "12m": 252}
LOOKBACK_ZH = {"1m": "1 个月", "3m": "3 个月", "6m": "6 个月", "12m": "12 个月"}
TARGET_VOL = 0.15
MAX_LEV = 2.0
EWMA_LAMBDA = 0.94
PCTL_WINDOW = 2520            # ~10 年
MIN_PCTL_SESSIONS = 252

INDEXES = {"QQQ": "纳指 100", "SPY": "标普 500"}

LOADED_PCTL = 90.0
LOADED_FLIP_PCT = 3.0         # 现价比最近的 1/3/6 个月翻转位高不到 3%
EXHAUSTED_POS = -0.2          # 仓位 ≤ 此值 = 已转空; 理由见文件头
VOL_PEAK_SESSIONS = 63        # "近期峰值" = 近 ~3 个月 EWMA 波动率的最高点
VOL_DECLINE = 0.05            # 比峰值回落至少 5% (相对)
VIX_INVERTED = 1.0            # VIX / VIX3M ≥ 此值 = 倒挂
CHEAP_HEDGE_VIX = 15.0

# 16:00 ET 收盘后再等这么久才把当天 bar 当收盘 (半日市也按 16:00 算, 保守)
SETTLE_MIN = 15
_SETTLED_AT = dtime(16, SETTLE_MIN)


class CtaError(Exception):
    pass


# --- 取数 --------------------------------------------------------------------

def drop_unsettled(rows: list[tuple[str, float]], now_et: datetime) -> list[tuple[str, float]]:
    """丢掉今天还没收盘 (或刚收盘未结算) 的 bar。rows 按日期升序。"""
    today = now_et.date().isoformat()
    if rows and rows[-1][0] >= today and now_et.time() < _SETTLED_AT:
        return [r for r in rows if r[0] < today]
    return rows


def fetch_closes(symbols: list[str]) -> dict[str, list[tuple[str, float]]]:
    """yfinance 复权日收盘, 全历史。

    period="max" 在 yfinance 里返回的是日线 (它内部走 period1/period2);
    直接调 Yahoo chart API 用 range=max 会被悄悄退成月线, 不要那样取。
    """
    import yfinance as yf
    df = yf.download(symbols, period="max", interval="1d", auto_adjust=True,
                     group_by="ticker", progress=False, threads=True)
    out = {}
    for sym in symbols:
        try:
            close = df[sym]["Close"].dropna()
        except KeyError:
            continue
        out[sym] = [(ts.date().isoformat(), float(px))
                    for ts, px in close.items() if px > 0]
    return out


# --- 模型 --------------------------------------------------------------------

def _sign(x: float) -> float:
    return 1.0 if x > 0 else -1.0 if x < 0 else 0.0


def ewma_vols(closes: list[float]) -> list[float | None]:
    """每个交易日的 EWMA 年化波动率 (第一天没有收益率, 为 None)。"""
    out: list[float | None] = [None]
    var = None
    for prev, cur in zip(closes, closes[1:]):
        r2 = (cur / prev - 1.0) ** 2
        var = r2 if var is None else EWMA_LAMBDA * var + (1 - EWMA_LAMBDA) * r2
        out.append(math.sqrt(var * 252))
    return out


def exposures(closes: list[float]) -> tuple[list[float | None], list[float | None]]:
    """(不截断的敞口, 波动率) 逐日。"""
    vols = ewma_vols(closes)
    exp: list[float | None] = []
    for i, px in enumerate(closes):
        sigs = [_sign(px / closes[i - lb] - 1.0) for lb in LOOKBACKS.values() if i >= lb]
        vol = vols[i]
        if not sigs or not vol:
            exp.append(None)
            continue
        exp.append(sum(sigs) / len(sigs) * min(TARGET_VOL / vol, MAX_LEV))
    return exp, vols


def positions(closes: list[float]) -> tuple[list[float | None], list[float | None]]:
    """(仓位, 波动率) 逐日: 敞口截到 [-1, 1]。"""
    exp, vols = exposures(closes)
    return [None if e is None else max(-1.0, min(1.0, e)) for e in exp], vols


def percentile(series: list[float | None]) -> float | None:
    """最后一个值在最近 PCTL_WINDOW 里的 mid-rank (传敞口)。"""
    window = [p for p in series if p is not None][-PCTL_WINDOW:]
    if len(window) < MIN_PCTL_SESSIONS:
        return None
    x = window[-1]
    below = sum(1 for p in window if p < x)
    equal = sum(1 for p in window if p == x)
    return (below + 0.5 * equal) / len(window) * 100


def flip_levels(closes: list[float]) -> dict[str, dict]:
    """每个信号今天对比的那天收盘: 价在它上方信号为多。distance_pct > 0 表示
    翻转位在现价**下方** (跌破会把该信号翻空)。"""
    spot = closes[-1]
    out = {}
    for name, lb in LOOKBACKS.items():
        level = closes[-1 - lb]
        out[name] = {"level": round(level, 2),
                     "distance_pct": round((spot / level - 1.0) * 100, 2),
                     "signal": _sign(spot / level - 1.0)}
    return out


def index_model(rows: list[tuple[str, float]]) -> dict:
    closes = [px for _, px in rows]
    if len(closes) < max(LOOKBACKS.values()) + VOL_PEAK_SESSIONS:
        raise CtaError("历史太短")
    exp, vols = exposures(closes)
    recent = vols[-VOL_PEAK_SESSIONS:]
    peak_i = max(range(len(recent)), key=lambda i: recent[i] or 0.0)
    peak = recent[peak_i] or 0.0
    vol = vols[-1] or 0.0
    p = percentile(exp)
    return {
        "as_of": rows[-1][0],
        "close": round(closes[-1], 2),
        "position": round(max(-1.0, min(1.0, exp[-1])), 4),
        "exposure": round(exp[-1], 4),
        "percentile": None if p is None else round(p, 1),
        "vol": round(vol, 4),
        "vol_peak": round(peak, 4),
        "vol_peak_date": rows[len(rows) - VOL_PEAK_SESSIONS + peak_i][0],
        "vol_off_peak": round(1.0 - vol / peak, 4) if peak else 0.0,
        "flips": flip_levels(closes),
    }


# --- 三种状态 ----------------------------------------------------------------

def classify(m: dict, vix: dict | None) -> dict:
    """一个指数的 {"state", "reason"}。vix = {"vix", "vix3m", "ratio"}, 取不到
    为 None —— 这时需要 VIX 的两个状态判不了, 记 unknown, 不当成没倒挂。"""
    pct = m["percentile"]
    flips = m["flips"]
    shorts = [n for n in ("1m", "3m", "6m") if flips[n]["signal"] < 0]
    below = [(n, f["distance_pct"]) for n, f in flips.items()
             if n != "12m" and f["distance_pct"] > 0]
    nearest = min(below, key=lambda x: x[1]) if below else None
    ratio = vix["ratio"] if vix else None

    if ratio is not None and ratio >= VIX_INVERTED and shorts:
        return {"state": "selling",
                "reason": f"VIX/VIX3M {ratio:.2f} 倒挂且"
                          f"{'、'.join(LOOKBACK_ZH[n] for n in shorts)}信号已翻空"}
    if pct is not None and pct >= LOADED_PCTL and nearest and nearest[1] < LOADED_FLIP_PCT:
        n, d = nearest
        cheap = (vix is not None and vix["vix"] < CHEAP_HEDGE_VIX)
        return {"state": "loaded",
                "reason": f"敞口第 {pct:.0f} 分位，离{LOOKBACK_ZH[n]}翻转位 "
                          f"{flips[n]['level']:.2f} 只有 {d:.1f}%"
                          + (f"；VIX {vix['vix']:.1f}，对冲便宜" if cheap else "")
                          + "；历史上之后 20 天跌 ≥5% 的概率低于平时"}
    low = m["position"] <= EXHAUSTED_POS
    if (low and m["vol_off_peak"] >= VOL_DECLINE
            and ratio is not None and ratio < VIX_INVERTED):
        return {"state": "exhausted",
                "reason": f"仓位 {m['position']:+.2f}（已转空），"
                          f"波动率 {m['vol']:.0%} 比 "
                          f"{m['vol_peak_date'][5:].replace('-', '/')} 的峰值 "
                          f"{m['vol_peak']:.0%} 回落 {m['vol_off_peak']:.0%}，"
                          f"VIX/VIX3M {ratio:.2f} 未倒挂"}
    undecided = ratio is None and (shorts or low)
    return {"state": "unknown" if undecided else "neutral",
            "reason": "VIX 没取到，倒挂和回落判断不了" if undecided else ""}


def neutral_reason(m: dict) -> str:
    """neutral 没有触发理由, 给一句读数: 分位 + 最近的下方翻转位。"""
    pct = m["percentile"]
    parts = [f"仓位 {m['position']:+.2f}"
             + (f"（敞口第 {pct:.0f} 分位）" if pct is not None else "（分位历史不足）")]
    below = [(n, f) for n, f in m["flips"].items()
             if n != "12m" and f["distance_pct"] > 0]
    if below:
        n, f = min(below, key=lambda x: x[1]["distance_pct"])
        parts.append(f"离{LOOKBACK_ZH[n]}翻转位 {f['level']:.2f} 还有 {f['distance_pct']:.1f}%")
    else:
        parts.append("1/3/6 个月信号都已在翻转位下方")
    return "，".join(parts) + "，不在三种状态的条件里"


def compute(vix: dict | None, now_et: datetime,
            fetch: Callable[[list[str]], dict] = fetch_closes) -> dict:
    """取数 + 建模 + 分类。vix 来自 regime 的结算收盘 (None = 取不到)。
    某个指数取不到只记在 errors 里; 全部取不到才抛 CtaError。"""
    errors: list[str] = []
    try:
        data = fetch(list(INDEXES))
    except Exception as exc:          # 网络 / yfinance 内部错误
        raise CtaError(f"取数失败: {exc}") from exc
    indexes = {}
    for sym, label in INDEXES.items():
        rows = drop_unsettled(data.get(sym) or [], now_et)
        try:
            if not rows:
                raise CtaError("没有数据")
            m = index_model(rows)
        except CtaError as exc:
            errors.append(f"{sym}: {exc}")
            continue
        c = classify(m, vix)
        if c["state"] == "neutral":
            c["reason"] = neutral_reason(m)
        indexes[sym] = {"label": label, **m, **c}
    if not indexes:
        raise CtaError("；".join(errors) or "没有指数数据")
    return {"as_of": max(i["as_of"] for i in indexes.values()),
            "vix": vix, "indexes": indexes, "errors": errors}


# --- 报告段 ------------------------------------------------------------------

STATE_LABEL = {
    "selling": ("🔴", "市场恐慌中 (selling)"),
    "loaded": ("ℹ️", "满仓 (loaded，提示不是报警)"),
    "exhausted": ("🟢", "CTA 短期不会再大卖 (exhausted)"),
    "neutral": ("⚪", "中性 (neutral)"),
    "unknown": ("❔", "判断不了 (unknown)"),
}
ACTION = {
    "selling": "不加仓，按止损执行",
    "loaded": "真破位时机械卖盘最大，现在对冲成本低",
    "exhausted": "CTA 短期不会再大量卖；这不是买点，卖盘可能来自别处（2026-11 两次触发后都又跌了 5% 以上）",
}


def block(cta: dict | None, error: str | None = None) -> list[str]:
    """报告开头的「市场状态（CTA）」段 (markdown 行)。"""
    lines = ["## 市场状态（CTA）", ""]
    if not cta:
        lines += [f"- ⚠️ CTA 状态取不到 ({error or '未知原因'}) — 这次没有这段判断", ""]
        return lines
    for sym, m in cta["indexes"].items():
        mark, label = STATE_LABEL[m["state"]]
        act = ACTION.get(m["state"])
        lines.append(f"- {mark} **{sym}** {m['label']}：**{label}** — {m['reason']}"
                     + (f"。{act}" if act else ""))
    for e in cta.get("errors") or []:
        lines.append(f"- ⚠️ 取数失败 {e}")
    vix = cta.get("vix")
    if vix:
        vtxt = (f"VIX/VIX3M {vix['ratio']:.3f}（VIX {vix['vix']:.2f} / "
                f"VIX3M {vix['vix3m']:.2f}，{vix['as_of']} 收盘）")
        if vix["as_of"] != cta["as_of"]:
            vtxt += f"，⚠️ 与指数收盘日 {cta['as_of']} 不是同一天"
    else:
        vtxt = "VIX 收盘没取到"
    lines += [f"- 截至 {cta['as_of']} 收盘 · {vtxt} · 模型：1/3/6/12 个月趋势信号 × "
              f"{TARGET_VOL:.0%} 波动目标，分位比的是敞口在近 10 年的排名", ""]
    return lines
