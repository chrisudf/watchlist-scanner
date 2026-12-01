"""期权异动 (option flow) — 每标的当天的期权成交量, 按三种口径对比自身基线。

"成交量"不是一个数 (2026-12-01): 同一天的成交可以张数放量而金额平常, 也可以
张数冷清而金额放量, 结论相反但都对 —— 回答的问题不一样。所以这里一次算三个
口径, 各自跟本标的自己的历史日均比:

- **张数** (contracts): 今天比平时活跃吗? 一张几美分的深度虚值合约和一张
  实值合约都算 1 张, 只适合跟自己比。
- **权利金金额** (premium $ = 张数 × 成交价 × 100): 钱流到哪了。到期越远、
  IV 越高, 单张越贵, 金额会被"合约本身变贵"推高。
- **Delta 敞口** (Δ 股数 = 张数 × |delta| × 100): 折合多少股的方向敞口, 即
  对股价的敏感度。金额大 ≠ 方向敞口大 (深度实值贵但不多给 delta); 方向敞口
  大 ≠ 花钱多 (近月平值便宜但 delta 高)。

三个快速判断 (都以 `optflow_hot` 倍为"高", `optflow_normal` 倍以下为"平常"):
① 张数高 · 金额平常 → 便宜合约大量换手, 先别激动;
② 张数低 · 金额高 → 成交集中在更贵的合约 (远月/实值), 或 IV 抬升权利金整体变贵;
③ 张数高 · Δ 敞口平常 → 都是低 Delta 合约, 方向意义不大。
三个口径一起放大才算"真放量"。

数据边界 (写进报告, 别读过头):
- Yahoo 只给每个合约当天累计的 volume / 最近成交价 / 昨日 OI, **没有逐笔**:
  拿不到"笔数" (一两笔大单还是很多人), 也拿不到主动买/卖方向。Call/Put 的
  Δ 敞口占比只说明成交集中在哪一侧, 不等于看多/看空。
- 金额用最近成交价近似当天均价; delta 用 Yahoo 的 IV 列按 BS 估。没有实时盘口
  时 Yahoo 的 IV 列是 1e-05 之类的占位值 (盘后整条链都这样, 2026-12-01 实测),
  这时退回本标的的 ATM IV30 —— 对深度实值/虚值 delta 本来就贴着 1/0, 误差
  有限; 两者都没有的合约不计入 Δ 敞口 (覆盖率低于 `optflow_min_delta_cov`
  时 Δ 口径不下结论)。
- 盘后 Yahoo 还会把大部分合约的 OI 清零 (同日实测 KO 877 个合约 836 个是 0)。
  有成交的合约里 OI=0 的张数超过一半就判 OI 不可用: 成交/OI 和 OI 变化都不印,
  历史里这一行的 oi 记空, 不拿来算下一次的变化。
- 除息前的深度实值 call 大成交多半是股息套利 (KO 2026-11-30: 62.5-85C 一天
  几万张, 金额占全天大头, delta ≈ 1, 不是方向判断) —— 除息在
  `optflow_exdiv_days` 天内且深度实值 call 占金额过半时单独点名。
- OI 是上一交易日收盘后的数。成交是否变成持仓, 要看**下一次**扫描的 OI 变化 ——
  `oi_chg_pct` 就是这个: 今天的 OI 对上一行历史的 OI, 反映的是上一交易日的成交。
- 基线只能自己攒 (Yahoo 没有历史期权成交量): 满 `optflow_min_days` 个尾盘样本
  才给倍数, 之前只印绝对值。

本模块不碰网络之外的状态: 汇总函数吃 DataFrame, 历史读写由 scanner 的
manual 闸控制 (手工 --force/--tickers 不写)。
"""

from __future__ import annotations

import math
from datetime import datetime, time as dtime

import pandas as pd

# 历史 CSV 的口径版本 — 汇总算法改了就加一, 基线只拿同版本的行
METHOD = "v1"

HISTORY_COLS = ["date", "symbol", "method", "contracts", "premium", "delta_sh",
                "call_contracts", "put_contracts", "call_premium", "put_premium",
                "call_delta_sh", "put_delta_sh", "oi", "spot"]

DEEP_ITM = 0.10      # call 行权价低于现价 10% 以上 = 深度实值 (股息套利识别用)

RATE = 0.04


def _ncdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_abs_delta(S: float, K: float, T: float, sigma: float, is_call: bool) -> float | None:
    """|delta| (无股息 BS)。参数不可用返回 None。"""
    if not (S > 0 and K > 0 and T > 0 and sigma > 0):
        return None
    d1 = (math.log(S / K) + (RATE + 0.5 * sigma * sigma) * T) / (sigma * math.sqrt(T))
    return _ncdf(d1) if is_call else 1.0 - _ncdf(d1)


def years_to_expiry(exp: str, now_et: datetime) -> float:
    """到期日 16:00 ET 收盘为止的年数; 0DTE 尾盘只剩几分钟时给 15 分钟的地板,
    免得 delta 退化成 0/1 阶梯 (地板下的误差对汇总无关紧要)。"""
    d = datetime.strptime(exp, "%Y-%m-%d").date()
    end = datetime.combine(d, dtime(16, 0), tzinfo=now_et.tzinfo)
    secs = max((end - now_et).total_seconds(), 15 * 60)
    return secs / (365.0 * 86400)


def _num(v) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if math.isnan(f) else f


def summarize_chain(frames, spot: float, now_et: datetime,
                    cheap_px: float = 0.10, fallback_iv: float | None = None) -> dict:
    """frames: [(exp, calls_df, puts_df), ...] → 当天成交汇总。

    只统计 volume > 0 的合约。premium 用 lastPrice (volume>0 时它就是当天的
    最后一笔); delta 用 Yahoo 的 impliedVolatility 列, 落在 (0.01, 5) 之外的
    视为占位值, 退回 fallback_iv (本标的 ATM IV30); 仍没有的合约张数不进 Δ 敞口,
    但记进覆盖率的分母。OI 不可用 (见模块说明) 时 out["oi"] = None。"""
    out = {"contracts": 0.0, "premium": 0.0, "delta_sh": 0.0, "oi": 0.0,
           "call_contracts": 0.0, "put_contracts": 0.0,
           "call_premium": 0.0, "put_premium": 0.0,
           "call_delta_sh": 0.0, "put_delta_sh": 0.0,
           "cheap_contracts": 0.0, "delta_covered": 0.0,
           "deep_itm_call_premium": 0.0, "zero_oi_contracts": 0.0,
           "expiries": 0, "spot": spot, "top": None}
    best = None
    for exp, calls, puts in frames:
        out["expiries"] += 1
        T = years_to_expiry(exp, now_et)
        for df, is_call in ((calls, True), (puts, False)):
            if df is None or len(df) == 0:
                continue
            side = "call" if is_call else "put"
            for row in df.to_dict("records"):
                out["oi"] += _num(row.get("openInterest"))
                vol = _num(row.get("volume"))
                if vol <= 0:
                    continue
                px = _num(row.get("lastPrice"))
                strike = _num(row.get("strike"))
                prem = vol * px * 100
                if _num(row.get("openInterest")) <= 0:
                    out["zero_oi_contracts"] += vol
                if is_call and strike < spot * (1 - DEEP_ITM):
                    out["deep_itm_call_premium"] += prem
                out["contracts"] += vol
                out[f"{side}_contracts"] += vol
                out["premium"] += prem
                out[f"{side}_premium"] += prem
                if 0 < px < cheap_px:
                    out["cheap_contracts"] += vol
                iv = _num(row.get("impliedVolatility"))
                if not 0.01 < iv < 5.0:
                    iv = fallback_iv or 0.0
                dl = bs_abs_delta(spot, strike, T, iv, is_call) if iv > 0 else None
                if dl is not None:
                    sh = vol * dl * 100
                    out["delta_sh"] += sh
                    out[f"{side}_delta_sh"] += sh
                    out["delta_covered"] += vol
                if best is None or prem > best["premium"]:
                    best = {"exp": exp, "strike": strike, "side": side,
                            "volume": int(vol), "oi": int(_num(row.get("openInterest"))),
                            "price": px, "premium": prem,
                            "delta": dl}
    out["top"] = best
    if out["contracts"] and out["zero_oi_contracts"] > out["contracts"] * 0.5:
        out["oi"] = None
    return out


def history_rows(df: pd.DataFrame | None, symbol: str, before: str) -> pd.DataFrame:
    """本标的同口径、早于 before 的历史行, 按日期升序。"""
    if df is None or df.empty:
        return pd.DataFrame(columns=HISTORY_COLS)
    m = (df["symbol"] == symbol) & (df["date"] < before)
    if "method" in df:
        m &= df["method"] == METHOD
    return df[m].sort_values("date")


def compare(summary: dict, hist: pd.DataFrame, s: dict) -> dict:
    """今天的汇总 vs 自身基线 → 倍数 + 判断标签。

    基线 = 最近 optflow_baseline_days 行的均值 (和"90 日均值"同口径); 样本不足
    optflow_min_days 行时只给 n, 不给倍数。oi_chg_pct = 今天的 OI 对上一行
    历史的 OI (反映上一交易日的成交有多少留成了持仓)。"""
    n_need = int(s["optflow_min_days"])
    base = hist.tail(int(s["optflow_baseline_days"]))
    out = {"n": len(base), "need": n_need, "ratios": None, "tag": None,
           "label": None, "oi_chg_pct": None}
    if len(hist) and summary["oi"]:
        prev_oi = _num(hist.iloc[-1]["oi"])
        if prev_oi > 0:
            out["oi_chg_pct"] = (summary["oi"] / prev_oi - 1) * 100
    if len(base) < n_need:
        return out

    def ratio(col):
        m = float(pd.to_numeric(base[col], errors="coerce").mean())
        return summary[col] / m if m > 0 else None

    rc, rp, rd = ratio("contracts"), ratio("premium"), ratio("delta_sh")
    cov = (summary["delta_covered"] / summary["contracts"]
           if summary["contracts"] else 0.0)
    if cov < s["optflow_min_delta_cov"]:
        rd = None
    out["ratios"] = {"contracts": rc, "premium": rp, "delta_sh": rd}
    out["tag"], out["label"] = classify(rc, rp, rd, s)
    return out


def classify(rc, rp, rd, s: dict) -> tuple[str | None, str | None]:
    """三个快速判断 → (短标签, 解释)。都不高 → (None, None)。"""
    hot, normal = s["optflow_hot"], s["optflow_normal"]

    def hi(x):
        return x is not None and x >= hot

    def flat(x):
        return x is not None and x < normal

    if hi(rc) and hi(rp) and (rd is None or hi(rd)):
        return ("🔥全面放量",
                "张数、金额" + ("、Δ 敞口" if rd is not None else "")
                + "都在放大 — 真放量, 去找原因 (8-K/新闻/财报临近)")
    if hi(rc) and flat(rp):
        tail = " (也都是低 Delta, 方向意义更小)" if flat(rd) else ""
        return ("①张高额平",
                "张数高·金额平常 — 便宜合约大量换手, 先别激动" + tail)
    if hi(rc) and flat(rd):
        return ("③张高Δ低",
                "张数高·Δ 敞口平常 — 都是低 Delta 合约, 方向意义不大")
    if hi(rp) and flat(rc):
        return ("②张平额高",
                "张数平常·金额高 — 成交集中在更贵的合约 (远月/实值), "
                "或 IV 抬升让权利金整体变贵")
    if hi(rd) and not hi(rc):
        return ("Δ放量",
                "Δ 敞口放大而张数不突出 — 成交偏向高 Delta (平值/实值) 合约, "
                "对股价的敏感度在加大")
    if hi(rc) or hi(rp):
        parts = [n for n, x in (("张数", rc), ("金额", rp), ("Δ 敞口", rd)) if hi(x)]
        return ("放量", "、".join(parts) + "放大 (其他口径介于平常和放量之间)")
    return None, None


def append_history(df: pd.DataFrame | None, results, scan_date: str) -> pd.DataFrame:
    """把今天每个标的的汇总追加进历史 (同日同标的去重)。results 里没有
    optflow 汇总或日线陈旧的标的不写 —— 和 iv_history 同一道闸。"""
    if df is None:
        df = pd.DataFrame(columns=HISTORY_COLS)
    rows = []
    for r in results:
        of = r.get("optflow")
        if not of or r.get("stale_data"):
            continue
        sm = of["summary"]
        if len(df) and ((df["date"] == scan_date)
                        & (df["symbol"] == r["symbol"])).any():
            continue
        rows.append({"date": scan_date, "symbol": r["symbol"], "method": METHOD,
                     **{c: (None if sm[c] is None else round(sm[c], 2))
                        for c in HISTORY_COLS[3:]}})
    if rows:
        new = pd.DataFrame(rows, columns=HISTORY_COLS)
        df = new if df.empty else pd.concat([df, new], ignore_index=True)
    return df


# --------------------------------------------------------------------------
# 渲染
# --------------------------------------------------------------------------

def _short(v: float) -> str:
    a = abs(v)
    for div, suf in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if a >= div:
            return f"{v / div:.1f}{suf}"
    return f"{v:.0f}"


def _x(r) -> str:
    return "" if r is None else f" ({r:.1f}x)"


def overview_cell(of: dict | None) -> str:
    """概览表的一格: 有判断印短标签, 无异动印 "·", 基线未满印 "积累 n/N"。"""
    if not of:
        return "—"
    cmp_ = of["cmp"]
    if cmp_["ratios"] is None:
        return f"积累 {cmp_['n']}/{cmp_['need']}"
    return cmp_["tag"] or "·"


def table_row(sym: str, of: dict) -> str:
    sm, cmp_ = of["summary"], of["cmp"]
    rs = cmp_["ratios"] or {}
    cp_d = sm["call_delta_sh"] + sm["put_delta_sh"]
    call_share = f"{sm['call_delta_sh'] / cp_d * 100:.0f}%" if cp_d > 0 else "—"
    vol_oi = f"{sm['contracts'] / sm['oi']:.2f}" if sm["oi"] else "—"
    cheap = (f"{sm['cheap_contracts'] / sm['contracts'] * 100:.0f}%"
             if sm["contracts"] else "—")
    oi_chg = (f"{cmp_['oi_chg_pct']:+.1f}%" if cmp_["oi_chg_pct"] is not None
              else "—")
    if cmp_["ratios"] is None:
        verdict = f"基线积累中 {cmp_['n']}/{cmp_['need']}"
    else:
        verdict = cmp_["tag"] or "平常"
    if sm.get("truncated"):
        verdict += f" (远月 {sm['truncated']} 个到期日未计)"
    return (f"| {sym} | {_short(sm['contracts'])}{_x(rs.get('contracts'))} "
            f"| ${_short(sm['premium'])}{_x(rs.get('premium'))} "
            f"| {_short(sm['delta_sh'])}股 ≈ ${_short(sm['delta_sh'] * sm['spot'])}"
            f"{_x(rs.get('delta_sh'))} "
            f"| {call_share} | {vol_oi} | {oi_chg} | {cheap} | {verdict} |")


def top_line(sym: str, of: dict) -> str | None:
    t = of["summary"].get("top")
    if not t:
        return None
    side = "C" if t["side"] == "call" else "P"
    dl = f", Δ {t['delta']:.2f}" if t["delta"] is not None else ""
    if of["summary"]["oi"] is None:
        vo = ""          # OI 不可用 (盘后被清零), 0 不代表全是新开
    elif t["oi"] > 0:
        vo = f", 成交/OI {t['volume'] / t['oi']:.1f}"
    else:
        vo = ", 昨日 OI 0 (全是新开)"
    return (f"{sym} {t['exp']} {t['strike']:g}{side}: {t['volume']:,} 张 "
            f"@ ~{t['price']:.2f} ≈ ${_short(t['premium'])}{dl}{vo}")


def dividend_play(of: dict, exdiv_days: int | None, s: dict) -> bool:
    """除息临近 + 深度实值 call 占当天权利金过半 = 股息套利形态。"""
    sm = of["summary"]
    return (exdiv_days is not None and 0 <= exdiv_days <= s["optflow_exdiv_days"]
            and sm["premium"] > 0
            and sm["deep_itm_call_premium"] / sm["premium"] > 0.5)


def block(results, s: dict, manual_note: str | None = None) -> list[str]:
    """收盘报告的"期权异动"段: 每个有期权的标的一行 + 有判断的标的附解释。"""
    rows = [(r["symbol"], r["optflow"]) for r in results if r.get("optflow")]
    if not rows:
        return []
    lines = ["## 期权异动 (当天成交, 对比自身尾盘基线)", "",
             "| 标的 | 张数 | 权利金 | Δ 敞口 | Call 占 Δ | 成交/OI "
             "| OI 较上次 | <$0.10 占比 | 判断 |",
             "|---|---|---|---|---|---|---|---|---|"]
    lines += [table_row(sym, of) for sym, of in rows]
    notes = []
    for sym, of in rows:
        cmp_ = of["cmp"]
        div = dividend_play(of, of.get("exdiv_days"), s)
        if cmp_["label"] or div:
            head = cmp_["label"] or "当天成交以深度实值 call 为主"
            notes.append(f"- **{sym}** {head}")
            if div:
                sm = of["summary"]
                notes.append(
                    f"  - {'今天除息' if of['exdiv_days'] == 0 else '除息还有 %d 天' % of['exdiv_days']}"
                    ", 深度实值 call 占权利金 "
                    f"{sm['deep_itm_call_premium'] / sm['premium'] * 100:.0f}% — "
                    "多半是股息套利 (delta≈1、金额虚胖), 不是方向信号")
            tl = top_line(sym, of)
            if tl:
                notes.append(f"  - 金额最大的合约: {tl}")
    if notes:
        lines += [""] + notes
    lines += [
        "",
        f"> 倍数 = 对本标的最近 {s['optflow_baseline_days']} 个尾盘样本的均值 "
        f"(满 {s['optflow_min_days']} 个才给)。"
        f"≥{s['optflow_hot']:g}x 算高, <{s['optflow_normal']:g}x 算平常: "
        "① 张高额平 = 便宜合约换手 · ② 张平额高 = 贵合约/IV 抬升 · "
        "③ 张高Δ低 = 低 Delta 合约, 方向意义小。Yahoo 没有逐笔: 不知道笔数和"
        "买卖方向, Call 占 Δ 只说成交在哪一侧。成交/OI 用的是昨日 OI; "
        "\"OI 较上次\" 反映上一交易日的成交有多少留成了持仓。",
    ]
    if manual_note:
        lines.append(f"> {manual_note}")
    lines.append("")
    return lines
