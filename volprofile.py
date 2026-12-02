"""成交量分布 (volume profile) — 3 / 6 / 12 个月三个窗口。

从日线 OHLCV 算, 不依赖 TradingView:
  - 每根日线的成交量按 [low, high] 区间均匀摊到价格档 (spread 法, 与 TV 社区
    Volume Profile 脚本同口径); high == low 的整根计入所在档。
  - 网格 = 窗口内真实 low..high 等分 rows 档 (默认 30)。
  - POC = 成交量最大档的中点; 价值区 = 从 POC 起每次并入相邻两侧里量更大的那档,
    直到覆盖 va_pct (默认 70%) 的总量。
  - 密度 = 该档量占比 / 该档价格宽度占比 (等分网格下 = 占比 × rows):
    > 1.2 厚 (有承接/有抛压), < 0.6 空洞 (价格穿过去快)。相邻同类档合并成区。

价格口径: scanner 的日线是 auto_adjust=True (除息也前复权), 高股息票一年会差
好几个点。unadjust_dividends 用 Dividends 列把除息调整撤掉, 让档位对得上行情软件
和 TV 上看到的价; 拆股调整保留 (拆股前后的股数/价格本来就要统一口径)。

日线只知道每天的区间, 不知道日内在哪个价成交得多, 所以这是近似 — 窗口越长、
档越粗, 越接近分钟级算出来的分布。
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

WINDOWS = (("3M", 63), ("6M", 126), ("12M", 252))
THICK, HOLLOW = 1.2, 0.6
PARTIAL_SLACK = 5


def unadjust_dividends(hist: pd.DataFrame) -> pd.DataFrame:
    """撤掉 yfinance auto_adjust 的除息调整, 只保留拆股调整。

    Yahoo 的做法: 除息日之前的价格整体乘 m = 1 - D / 除息前一日原始收盘。
    从最新一根往回走, 累计乘子 M (最新段 = 1); 碰到除息日 t (D>0), t 之前的
    乘子 M' 满足 M' = M · (1 - D / raw_{t-1}), raw_{t-1} = adj_{t-1} / M',
    解得 M' = M / (1 + M · D / adj_{t-1})。原始价 = 复权价 / M。
    """
    if "Dividends" not in hist.columns or not (hist["Dividends"].fillna(0) > 0).any():
        return hist
    adj_close = hist["Close"].to_numpy(dtype=float)
    div = hist["Dividends"].fillna(0).to_numpy(dtype=float)
    n = len(hist)
    mult = np.ones(n)
    m = 1.0
    for i in range(n - 1, -1, -1):
        mult[i] = m
        if div[i] > 0 and i > 0 and adj_close[i - 1] > 0:
            m = m / (1 + m * div[i] / adj_close[i - 1])
    out = hist.copy()
    for col in ("Open", "High", "Low", "Close"):
        if col in out.columns:
            out[col] = out[col].to_numpy(dtype=float) / mult
    return out


def profile(hist: pd.DataFrame, n_bars: int, rows: int = 30,
            va_pct: float = 0.70) -> dict | None:
    """最近 n_bars 根日线的成交量分布。数据不足 n_bars 时照算, partial=True。"""
    h = hist.dropna(subset=["High", "Low", "Volume"]).iloc[-n_bars:]
    if len(h) < 20:
        return None
    hi = h["High"].to_numpy(dtype=float)
    lo = h["Low"].to_numpy(dtype=float)
    vol = h["Volume"].to_numpy(dtype=float)
    top, bot = float(hi.max()), float(lo.min())
    total = float(vol.sum())
    if not (top > bot) or total <= 0:
        return None
    step = (top - bot) / rows
    edges = bot + step * np.arange(rows + 1)
    hist_v = np.zeros(rows)
    for b_lo, b_hi, v in zip(lo, hi, vol):
        if v <= 0:
            continue
        if b_hi <= b_lo:
            k = min(int((b_lo - bot) / step), rows - 1)
            hist_v[k] += v
            continue
        overlap = np.clip(np.minimum(edges[1:], b_hi) - np.maximum(edges[:-1], b_lo), 0, None)
        hist_v += v * overlap / (b_hi - b_lo)
    share = hist_v / hist_v.sum()

    poc_i = int(share.argmax())
    lo_i = hi_i = poc_i
    covered = share[poc_i]
    while covered < va_pct and (lo_i > 0 or hi_i < rows - 1):
        below = share[lo_i - 1] if lo_i > 0 else -1.0
        above = share[hi_i + 1] if hi_i < rows - 1 else -1.0
        if above >= below:
            hi_i += 1
            covered += above
        else:
            lo_i -= 1
            covered += below

    density = share * rows
    close = float(h["Close"].iloc[-1])
    val, vah = float(edges[lo_i]), float(edges[hi_i + 1])
    if close > vah:
        pos = "above"
    elif close < val:
        pos = "below"
    else:
        pos = "inside"
    return {
        # 留 5 根余量: scanner 拉的 period="1y" 通常只有 250–251 根, 不该把 12M 标成不满
        "bars": len(h), "partial": len(h) < n_bars - PARTIAL_SLACK,
        "start": str(h.index[0].date()), "end": str(h.index[-1].date()),
        "low": bot, "high": top, "rows": rows,
        "poc": float((edges[poc_i] + edges[poc_i + 1]) / 2),
        "poc_share": float(share[poc_i]),
        "val": val, "vah": vah, "va_share": float(covered),
        "close": close, "position": pos,
        "vs_poc_pct": (close / ((edges[poc_i] + edges[poc_i + 1]) / 2) - 1) * 100,
        "zones": _zones(edges, share, density),
        "support": _nearest(edges, density, close, below=True),
        "resistance": _nearest(edges, density, close, below=False),
        "shares": [round(float(x), 5) for x in share],
    }


def _zones(edges, share, density) -> list[dict]:
    """把相邻同类 (厚 / 空洞) 的档合并成区。"""
    out = []
    kind_of = ["thick" if d > THICK else "hollow" if d < HOLLOW else None for d in density]
    i = 0
    while i < len(kind_of):
        k = kind_of[i]
        if k is None:
            i += 1
            continue
        j = i
        while j + 1 < len(kind_of) and kind_of[j + 1] == k:
            j += 1
        sh = float(share[i:j + 1].sum())
        out.append({"kind": k, "lo": float(edges[i]), "hi": float(edges[j + 1]),
                    "share": sh, "density": sh * len(share) / (j - i + 1)})
        i = j + 1
    return out


def _nearest(edges, density, close: float, below: bool) -> dict | None:
    """现价下方 (或上方) 最近的厚区: 返回区的上下沿。现价所在档不算。"""
    rows = len(density)
    idx = range(rows - 1, -1, -1) if below else range(rows)
    found = None
    for i in idx:
        mid_hi, mid_lo = edges[i + 1], edges[i]
        if below and mid_hi > close:
            continue
        if not below and mid_lo < close:
            continue
        if density[i] > THICK:
            found = i
            break
    if found is None:
        return None
    j = found
    step = -1 if below else 1
    while 0 <= j + step < rows and density[j + step] > THICK:
        j += step
    a, b = sorted((found, j))
    return {"lo": float(edges[a]), "hi": float(edges[b + 1])}


def profiles(hist: pd.DataFrame, rows: int = 30, va_pct: float = 0.70) -> dict | None:
    """三个窗口一起算; hist 为 scanner 的前复权日线。任何一步出错都返回 None,
    不能拖垮扫描。"""
    try:
        raw = unadjust_dividends(hist)
        out = {}
        for name, n in WINDOWS:
            p = profile(raw, n, rows=rows, va_pct=va_pct)
            if p is not None:
                out[name] = p
        return out or None
    except Exception:  # noqa: BLE001 — 附加读数, 坏了就不显示
        return None


# ---------------------------------------------------------------- 报告渲染

POS_LABEL = {"above": "上方", "inside": "区内", "below": "下方"}


def _px(x: float) -> str:
    return f"{x:.2f}" if x < 1000 else f"{x:.0f}"


def cell(p: dict | None) -> str:
    """概览表一格: POC · 价值区 · 现价位置。"""
    if not p:
        return "—"
    part = "*" if p["partial"] else ""
    return (f"{_px(p['poc'])} · {_px(p['val'])}–{_px(p['vah'])} "
            f"{POS_LABEL[p['position']]}{part}")


def _zone_text(z: dict | None) -> str:
    return f"{_px(z['lo'])}–{_px(z['hi'])}" if z else "—"


def block(results: list[dict]) -> list[str]:
    """尾盘报告的「成交量分布」段: 一票一行, 三个窗口。"""
    rows = [r for r in results if (r.get("tech") or {}).get("vp")]
    if not rows:
        return []
    lines = ["## 成交量分布 (3 / 6 / 12 个月)", "",
             "| 标的 | 收盘 | 3M POC · 价值区 | 6M POC · 价值区 | 12M POC · 价值区 "
             "| 6M 下方厚区 | 6M 上方厚区 |",
             "|---|---|---|---|---|---|---|"]
    for r in rows:
        vp = r["tech"]["vp"]
        six = vp.get("6M")
        lines.append(
            f"| {r['symbol']} | {r['tech']['close']:.2f} | {cell(vp.get('3M'))} "
            f"| {cell(six)} | {cell(vp.get('12M'))} "
            f"| {_zone_text(six and six['support'])} | {_zone_text(six and six['resistance'])} |")
    lines += [
        "",
        "> POC = 成交量最大的价位; 价值区 = 围绕 POC 的 70% 成交量区间; 上方 / 区内 / "
        "下方 = 收盘相对价值区。厚区 = 量密度 > 1.2 (成交堆积, 常作支撑/阻力), "
        "空洞 (< 0.6) 价格容易快速穿过。日线按区间均摊估算, 价格已撤除息调整; "
        "* = 上市不满窗口长度。",
        ""]
    return lines
