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
- Yahoo 只给每个合约当天累计的 volume / 最近成交价, **没有逐笔**:
  拿不到"笔数" (一两笔大单还是很多人), 也拿不到主动买/卖方向。Call/Put 的
  Δ 敞口占比只说明成交集中在哪一侧, 不等于看多/看空。
- 金额用最近成交价近似当天均价; delta 用 Yahoo 的 IV 列按 BS 估。没有实时盘口
  时 Yahoo 的 IV 列是 1e-05 之类的占位值 (盘后整条链都这样, 2026-12-01 实测),
  这时退回本标的的 ATM IV30 —— 对深度实值/虚值 delta 本来就贴着 1/0, 误差
  有限; 两者都没有的合约不计入 Δ 敞口 (覆盖率低于 `optflow_min_delta_cov`
  时 Δ 口径不下结论)。
- **Δ 敞口不含当天到期的合约** (2027-01-01 起): 15:45 离到期只剩 15 分钟, delta 不是 0 就是 1,
  一天里按 0.3-0.5 成交的合约全按尾盘的 1 算, 量到的是"尾盘涨到了哪", 不是"买了什么"。
  12/31 TSLA 当天到期占七成成交, Call 占 Δ 因此印成 94%, 按张数只有 62% (平时 54-67%)。
  张数和金额照旧全算。历史加一列 zdte_contracts (空 = 老口径), 新老口径的 Δ 不互相比,
  所以 Δ 的倍数要重新攒 `optflow_min_days` 天, 张数和金额的基线不受影响。
- OI 来自 OCC (清算公司) 的全表, 不用 Yahoo 的 openInterest (2027-01-01 换的): Yahoo
  逐个合约漏更新, 盘后还会大面积清零。2027-01-01 (休市日, 15:45 盘中没对照过) 对 23 个标的逐张比: Yahoo 整体晚一天,
  就算和 OCC 前一天的数比, 也有约 1/3 的合约对不上, 合计低 0.3%-5.5% (中位 1.7%) ——
  和真实的单日 OI 变化 (中位 1.8%) 一样大, 「OI 较上次」会被误差盖住。加总的是 OCC 表里同样到期日的全部挂牌
  合约, 不限于 Yahoo 链里有的行权价 (它会缺); 表里混着的 FLEX (代码前面带数字,
  2NVDA 有 458 万张) 和拆并后的调整合约 (RKLB1) 不算, Yahoo 的成交量里没有它们。
  OCC 取不到 = oi 记空, 成交/OI 和 OI 变化都不印, 不退回 Yahoo。
  换源只动 oi, 张数 / 金额 / Δ 的算法没变, 所以 METHOD 不加一 (加了会把攒好的基线
  作废), 另记一列 oi_src: 来源不同的两行不算 OI 变化。
- 除息前的深度实值 call 大成交多半是股息套利 (KO 2026-11-30: 62.5-85C 一天
  几万张, 金额占全天大头, delta ≈ 1, 不是方向判断) —— 除息前 1 到
  `optflow_exdiv_days` 天、且深度实值 call 占金额过半时单独点名。除息当天不算:
  套利要在除息前一天收盘前买入/行权, 除息日的成交已经拿不到这期股息。
- **volume 不一定是当天的** (2026-12-02 实测): 当天没成交的合约, Yahoo 照样带着
  它最后成交那天的 volume 和 lastPrice —— 12/1 尾盘 KO 链上 15.6 万张"成交"里
  6.9 万张其实是 11/30 的 (除息前的股息套利盘), 还有几个月前的零星成交。所以
  只统计 lastTradeDate (美东) 等于链上最近成交日的合约; 盘中跑时最近成交日就是
  今天, 盘后/盘前手工跑时是上一个交易日。被剔掉的张数记在 stale_contracts。
  v1 → v2 就是这一改, v1 的历史行不进基线。
- 尾盘表里不印 OI (2027-01-01 起): 它说的是昨天, 和今天的成交并排会读成今天的变化;
  昨天的结果看「期权大单」的留仓率 (bigtrades.kept)。合计 OI 仍进历史, 给月度复盘用。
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
METHOD = "v2"      # v2 (2026-12-02): 只计最近成交日的 volume, 见模块说明

HISTORY_COLS = ["date", "symbol", "method", "contracts", "premium", "delta_sh",
                "call_contracts", "put_contracts", "call_premium", "put_premium",
                "call_delta_sh", "put_delta_sh", "oi", "spot", "delta_covered",
                "zdte_contracts", "oi_src"]
# delta_covered 是 2026-12-01 复盘段加的 (有可用 IV 的成交张数): 复盘重放判断时
# 要知道当天 Δ 口径是否被 optflow_min_delta_cov 作废。没有这列的旧行按全覆盖算
# oi_src 是 2027-01-01 加的: 空 = 换源前的行, OI 来自 Yahoo
OI_SRC = "occ"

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


def _trade_day(v, tz) -> str | None:
    """lastTradeDate → 美东日期字符串; 缺失/无法解析 → None。"""
    if v is None:
        return None
    try:
        ts = pd.Timestamp(v)
    except (TypeError, ValueError):
        return None
    if pd.isna(ts):
        return None
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    return ts.tz_convert(tz).date().isoformat()


def chain_oi(frames, occ: dict[str, int]) -> float:
    """OCC 全表里, 和 frames 同到期日、同代码 (QQQ / SPX+SPXW …) 的合约 OI 合计。

    合约代码 = 根代码 + yymmdd + C/P + 8 位行权价。只认 Yahoo 链里出现过的根代码:
    FLEX 和调整合约的根代码不同, 它们的成交不在 Yahoo 的 volume 里, 不能进分母。"""
    roots = {str(c)[:-15] for _e, calls, puts in frames for df in (calls, puts)
             if df is not None and "contractSymbol" in df for c in df["contractSymbol"]}
    exps = {e[2:].replace("-", "") for e, _c, _p in frames}
    return float(sum(v for c, v in occ.items() if c[:-15] in roots and c[-15:-9] in exps))


def summarize_chain(frames, spot: float, now_et: datetime,
                    cheap_px: float = 0.10, fallback_iv: float | None = None,
                    occ: dict[str, int] | None = None) -> dict:
    """frames: [(exp, calls_df, puts_df), ...] → 当天成交汇总。

    只统计 volume > 0 的合约。premium 用 lastPrice (volume>0 时它就是当天的
    最后一笔); delta 用 Yahoo 的 impliedVolatility 列, 落在 (0.01, 5) 之外的
    视为占位值, 退回 fallback_iv (本标的 ATM IV30); 仍没有的合约张数不进 Δ 敞口,
    但记进覆盖率的分母。occ = OCC 的 {合约代码: OI}; None = 没取到, out["oi"] = None。

    volume 只认 lastTradeDate 落在链上最近成交日 (美东) 的合约 —— Yahoo 对当天
    没成交的合约照样给它上一次成交那天的 volume (见模块说明)。没有
    lastTradeDate 的行 (测试数据) 视为当天成交。"""
    out = {"contracts": 0.0, "premium": 0.0, "delta_sh": 0.0,
           "oi": None if occ is None else chain_oi(frames, occ), "oi_src": OI_SRC,
           "call_contracts": 0.0, "put_contracts": 0.0,
           "call_premium": 0.0, "put_premium": 0.0,
           "call_delta_sh": 0.0, "put_delta_sh": 0.0,
           "cheap_contracts": 0.0, "delta_covered": 0.0,
           "deep_itm_call_premium": 0.0, "zdte_contracts": 0.0,
           "stale_contracts": 0.0, "trade_day": None,
           "expiries": 0, "spot": spot, "top": None}
    best = None
    tz = now_et.tzinfo
    # 先找链上最近的成交日: 盘中 = 今天; 盘后/盘前手工跑 = 上一个交易日
    days = [d for _e, c, p in frames for df in (c, p)
            if df is not None and len(df) and "lastTradeDate" in df
            for d in (_trade_day(v, tz) for v, vol in
                      zip(df["lastTradeDate"], df["volume"]) if _num(vol) > 0)
            if d is not None]
    out["trade_day"] = day = max(days) if days else None
    last_day = day or now_et.date().isoformat()
    for exp, calls, puts in frames:
        out["expiries"] += 1
        T = years_to_expiry(exp, now_et)
        for df, is_call in ((calls, True), (puts, False)):
            if df is None or len(df) == 0:
                continue
            side = "call" if is_call else "put"
            for row in df.to_dict("records"):
                vol = _num(row.get("volume"))
                if vol <= 0:
                    continue
                td = _trade_day(row.get("lastTradeDate"), tz)
                if day is not None and td is not None and td != day:
                    out["stale_contracts"] += vol
                    continue
                px = _num(row.get("lastPrice"))
                strike = _num(row.get("strike"))
                prem = vol * px * 100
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
                if exp <= last_day:
                    out["zdte_contracts"] += vol        # 当天到期: 不进 Δ 敞口, 见模块说明
                elif dl is not None:
                    sh = vol * dl * 100
                    out["delta_sh"] += sh
                    out[f"{side}_delta_sh"] += sh
                    out["delta_covered"] += vol
                if best is None or prem > best["premium"]:
                    best = {"exp": exp, "strike": strike, "side": side,
                            "volume": int(vol), "oi": int((occ or {}).get(row.get("contractSymbol"), 0)),
                            "price": px, "premium": prem,
                            "delta": dl}
    out["top"] = best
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
    历史的 OI (反映上一交易日的成交有多少留成了持仓), 两行来源不同就不算。"""
    n_need = int(s["optflow_min_days"])
    base = hist.tail(int(s["optflow_baseline_days"]))
    out = {"n": len(base), "need": n_need, "ratios": None, "tag": None,
           "label": None, "oi_chg_pct": None}
    # Δ 只和同口径 (都含 / 都不含当天到期) 的历史行比
    same = (base["zdte_contracts"].notna() if "zdte_contracts" in base
            else pd.Series(False, index=base.index)) == (summary["zdte_contracts"] is not None)
    out["delta_n"] = int(same.sum())
    if len(hist) and summary["oi"] and hist.iloc[-1].get("oi_src") == summary["oi_src"]:
        prev_oi = _num(hist.iloc[-1]["oi"])
        if prev_oi > 0:
            out["oi_chg_pct"] = (summary["oi"] / prev_oi - 1) * 100
    if len(base) < n_need:
        return out

    def ratio(col, rows=base):
        m = float(pd.to_numeric(rows[col], errors="coerce").mean())
        return summary[col] / m if m > 0 else None

    rc, rp, rd = ratio("contracts"), ratio("premium"), ratio("delta_sh", base[same])
    live = summary["contracts"] - (summary["zdte_contracts"] or 0.0)
    cov = summary["delta_covered"] / live if live > 0 else 0.0
    if cov < s["optflow_min_delta_cov"] or out["delta_n"] < n_need:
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
                        for c in HISTORY_COLS[3:-1]}, "oi_src": sm["oi_src"]})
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
    cheap = (f"{sm['cheap_contracts'] / sm['contracts'] * 100:.0f}%"
             if sm["contracts"] else "—")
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
            f"| {call_share} | {cheap} | {verdict} |")


def top_line(sym: str, of: dict) -> str | None:
    t = of["summary"].get("top")
    if not t:
        return None
    side = "C" if t["side"] == "call" else "P"
    dl = f", Δ {t['delta']:.2f}" if t["delta"] is not None else ""
    if of["summary"]["oi"] is None:
        vo = ""          # OCC 没取到, 0 不代表全是新开
    elif t["oi"] > 0:
        vo = f", 成交/OI {t['volume'] / t['oi']:.1f}"
    else:
        vo = ", 昨日 OI 0 (全是新开)"
    return (f"{sym} {t['exp']} {t['strike']:g}{side}: {t['volume']:,} 张 "
            f"@ ~{t['price']:.2f} ≈ ${_short(t['premium'])}{dl}{vo}")


def dividend_play(of: dict, exdiv_days: int | None, s: dict) -> bool:
    """除息临近 + 深度实值 call 占当天权利金过半 = 股息套利形态。"""
    sm = of["summary"]
    return (exdiv_days is not None and 1 <= exdiv_days <= s["optflow_exdiv_days"]
            and sm["premium"] > 0
            and sm["deep_itm_call_premium"] / sm["premium"] > 0.5)


def block(results, s: dict, manual_note: str | None = None) -> list[str]:
    """收盘报告的"期权异动"段: 每个有期权的标的一行 + 有判断的标的附解释。"""
    rows = [(r["symbol"], r["optflow"]) for r in results if r.get("optflow")]
    if not rows:
        return []
    lines = ["## 期权异动 (当天成交, 对比自身尾盘基线)", "",
             "| 标的 | 张数 | 权利金 | Δ 敞口 | Call 占 Δ | <$0.10 占比 | 判断 |",
             "|---|---|---|---|---|---|---|"]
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
                    f"  - 除息还有 {of['exdiv_days']} 天"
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
        "买卖方向, Call 占 Δ 只说成交在哪一侧。Δ 不含当天到期的合约 (尾盘它们的 Δ 只剩 0 或 1)。昨天的成交有多少留成了持仓, 看「期权大单」。",
    ]
    short = [of["cmp"]["delta_n"] for _sym, of in rows
             if of["cmp"]["ratios"] and of["cmp"]["delta_n"] < of["cmp"]["need"]]
    if short:
        lines.append(f"> Δ 敞口换了口径, 倍数重新积累中 ({min(short)}/{s['optflow_min_days']}); "
                     "这期间判断只看张数和权利金。")
    if manual_note:
        lines.append(f"> {manual_note}")
    lines.append("")
    return lines


# --------------------------------------------------------------------------
# 月度复盘 (review.py 调用) —— 从历史 CSV 重放每天的判断, 看阈值和有没有用
# --------------------------------------------------------------------------

REVIEW_MIN_N = 30        # 一组样本少于此, 只列数字不下结论
FWD_DAYS = (1, 5)


def _row_summary(row) -> dict:
    """历史行 → compare() 吃的汇总 dict。旧行没有 delta_covered = 按全覆盖。"""
    contracts = _num(row.get("contracts"))
    cov = row.get("delta_covered")
    oi, zdte = row.get("oi"), row.get("zdte_contracts")
    return {"contracts": contracts, "premium": _num(row.get("premium")),
            "delta_sh": _num(row.get("delta_sh")),
            "delta_covered": contracts if cov is None or pd.isna(cov) else float(cov),
            "zdte_contracts": None if zdte is None or pd.isna(zdte) else float(zdte),
            "oi_src": row.get("oi_src"),
            "oi": None if oi is None or pd.isna(oi) or float(oi) <= 0 else float(oi)}


def replay(df: pd.DataFrame | None, s: dict) -> pd.DataFrame:
    """每一行用"当时之前"的历史重算倍数和标签 (和当天报告同一套 compare),
    再给每行挂 oi_next = 下一个样本的 OI 相对本行的变化 (成交是否留成持仓)。

    用当前的 settings 重放 —— 调阈值后重跑复盘, 看到的就是新阈值下的频率。"""
    cols = ["date", "symbol", "rc", "rp", "rd", "tag", "oi_next"]
    if df is None or df.empty:
        return pd.DataFrame(columns=cols)
    d = df[df["method"] == METHOD] if "method" in df else df
    out = []
    for sym, g in d.sort_values("date").groupby("symbol", sort=True):
        g = g.drop_duplicates("date", keep="last").reset_index(drop=True)
        for i in range(len(g)):
            row = g.iloc[i]
            c = compare(_row_summary(row), g.iloc[:i], s)
            r = c["ratios"] or {}
            oi_next = None
            if i + 1 < len(g):
                nxt = compare(_row_summary(g.iloc[i + 1]), g.iloc[:i + 1], s)
                oi_next = nxt["oi_chg_pct"]
            out.append({"date": row["date"], "symbol": sym,
                        "rc": r.get("contracts"), "rp": r.get("premium"),
                        "rd": r.get("delta_sh"), "tag": c["tag"],
                        "oi_next": oi_next})
    return pd.DataFrame(out, columns=cols)


def third_friday(y: int, m: int):
    from datetime import date as _d, timedelta as _td
    first = _d(y, m, 1)
    fri = first + _td(days=(4 - first.weekday()) % 7)
    return fri + _td(days=14)


def is_opex(day: str, holidays=frozenset()) -> bool:
    """月度 OPEX = 第三个周五; 那天休市则提前到周四。"""
    from datetime import date as _d, timedelta as _td
    d = _d.fromisoformat(day)
    tf = third_friday(d.year, d.month)
    if tf in holidays:
        tf -= _td(days=1)
    return d == tf


def forward_moves(rep: pd.DataFrame, closes: dict) -> pd.DataFrame:
    """给每行加 |1 日| / |5 日| 收益, 以及除以本标的日常 |1 日收益| 均值的
    归一化版本 (跨标的才能放一起比: TSLA 的 3% 和 KO 的 3% 不是一回事)。

    起点 = 样本当天收盘 (扫描在 15:45, 与收盘差 15 分钟, 可忽略); 后面不够
    N 个交易日的行留空。closes: {sym: Series(index=date, 收盘)}。"""
    from datetime import date as _d
    rep = rep.copy()
    for n in FWD_DAYS:
        rep[f"fwd{n}"] = None
        rep[f"fwd{n}_norm"] = None
    for sym, ser in closes.items():
        if ser is None or len(ser) < 3:
            continue
        ser = ser.sort_index()
        # 均值不用中位数: |收益| 肥尾, 均值 ≈ 中位数 × 1.3-1.6 —— 用中位数时对照组
        # 自己就是 1.5x 左右 (2026-12-01 实测), "1.00x = 平常" 读不通
        typical = float(ser.pct_change().abs().dropna().mean())
        idx = list(ser.index)
        for i in rep.index[rep["symbol"] == sym]:
            day = _d.fromisoformat(rep.at[i, "date"])
            pos = [k for k, x in enumerate(idx) if x <= day]
            if not pos:
                continue
            k = pos[-1]
            base = float(ser.iloc[k])
            for n in FWD_DAYS:
                if k + n < len(idx) and base > 0:
                    mv = abs(float(ser.iloc[k + n]) / base - 1)
                    rep.at[i, f"fwd{n}"] = mv
                    if typical > 0:
                        rep.at[i, f"fwd{n}_norm"] = mv / (typical * n ** 0.5)
    return rep


def _mean(x) -> float | None:
    v = pd.to_numeric(pd.Series(x), errors="coerce").dropna()
    return float(v.mean()) if len(v) else None


def _median(x) -> float | None:
    v = pd.to_numeric(pd.Series(x), errors="coerce").dropna()
    return float(v.median()) if len(v) else None


TAG_ORDER = ("🔥全面放量", "Δ放量", "放量", "①张高额平", "②张平额高", "③张高Δ低")


def review_stats(df: pd.DataFrame | None, closes: dict, s: dict,
                 holidays=frozenset()) -> dict:
    """复盘用的全部数字。df = optflow_history.csv; closes 见 forward_moves。"""
    rep = replay(df, s)
    st = {"rows": len(rep), "ready": 0, "days": 0, "symbols": 0,
          "first": None, "last": None, "tags": [], "per_day": None,
          "top_symbols": [], "groups": [], "opex": None}
    if rep.empty:
        return st
    st.update(days=rep["date"].nunique(), symbols=rep["symbol"].nunique(),
              first=rep["date"].min(), last=rep["date"].max())
    ready = rep[rep["rc"].notna()].copy()
    st["ready"] = len(ready)
    if ready.empty:
        return st
    ready = forward_moves(ready, closes)
    flagged = ready[ready["tag"].notna()]
    ready_days = ready["date"].nunique()
    st["per_day"] = len(flagged) / ready_days if ready_days else None
    st["flag_rate"] = len(flagged) / len(ready)
    for tag in TAG_ORDER:
        g = ready[ready["tag"] == tag]
        if len(g):
            st["tags"].append((tag, len(g)))
    st["top_symbols"] = (flagged.groupby("symbol").size()
                         .sort_values(ascending=False).head(5).items())
    st["top_symbols"] = [(k, int(v)) for k, v in st["top_symbols"]]

    def group(name, g):
        return {"name": name, "n": len(g),
                "oi_next": _median(g["oi_next"]),
                "fwd1": _mean(g["fwd1_norm"]), "fwd5": _mean(g["fwd5_norm"]),
                "n_fwd5": int(pd.to_numeric(g["fwd5_norm"], errors="coerce").notna().sum())}

    st["groups"].append(group("无标签 (对照)", ready[ready["tag"].isna()]))
    st["groups"].append(group("任一标签", flagged))
    for tag, _n in st["tags"]:
        st["groups"].append(group(tag, ready[ready["tag"] == tag]))

    op = ready[ready["date"].map(lambda d: is_opex(d, holidays))]
    rest = ready[~ready.index.isin(op.index)]
    st["opex"] = {"n_days": op["date"].nunique(),
                  "rc": _median(op["rc"]), "rp": _median(op["rp"]),
                  "rc_rest": _median(rest["rc"]), "rp_rest": _median(rest["rp"]),
                  "flag_rate": (op["tag"].notna().mean() if len(op) else None),
                  "flag_rate_rest": (rest["tag"].notna().mean() if len(rest) else None)}
    return st


def _f(v, spec="{:.2f}", none="—"):
    return none if v is None else spec.format(v)


def review_md(st: dict, s: dict) -> list[str]:
    """月度复盘里的"期权异动"段 (markdown 行)。"""
    M = ["## 期权异动复盘", ""]
    if not st["rows"]:
        return M + ["还没有样本 —— 定时尾盘扫描写 `data/optflow_history.csv` 后才有。", ""]
    M.append(f"样本 {st['first']} ~ {st['last']}: {st['days']} 个尾盘 × "
             f"{st['symbols']} 个标的 = {st['rows']} 行, 其中基线已满 "
             f"(≥{s['optflow_min_days']} 个样本) **{st['ready']}** 行。"
             "判断按**当前参数**重放 (调了阈值再跑一次就是新阈值下的结果)。")
    if not st["ready"]:
        return M + ["", "基线还没攒满, 本月只有样本数。", ""]
    M += ["", "### 1. 标签频率 (阈值松紧)", "",
          f"有标签的行占 **{st['flag_rate']:.0%}**, 平均每个交易日亮 "
          f"**{st['per_day']:.1f}** 个标的。"
          f"当前阈值 ≥{s['optflow_hot']:g}x 算高。"
          "每天都亮好几个 = 太松, 读的人会麻木, 调高 `optflow_hot`; 一个月一次都不亮 = 太紧。",
          "", "| 标签 | 次数 |", "|---|--:|"]
    M += [f"| {tag} | {n} |" for tag, n in st["tags"]] or ["| (无) | 0 |"]
    if st["top_symbols"]:
        M += ["", "亮得最多的标的: " + ", ".join(f"{k} {v} 次" for k, v in st["top_symbols"])
              + " —— 某只票常年在亮, 说明它的基线不稳 (比如财报月/除息季), 不是天天有事。"]
    M += ["", "### 2. 放量后发生了什么", "",
          "| 组 | 行数 | 下一次 OI 变化 (中位) | 之后 1 日波动 | 之后 5 日波动 (行数) |",
          "|---|--:|--:|--:|--:|"]
    for g in st["groups"]:
        M.append(f"| {g['name']} | {g['n']} | {_f(g['oi_next'], '{:+.1f}%')} "
                 f"| {_f(g['fwd1'], '{:.2f}x')} | {_f(g['fwd5'], '{:.2f}x')} ({g['n_fwd5']}) |")
    M += ["",
          "> **OI 变化**: 放量那天的成交第二天有多少留成了持仓 —— 放量组明显高于"
          "对照组 = 是在建仓, 接近对照组 = 当天进出/平仓移仓, 分量轻。",
          "> **波动**: |收益| ÷ 本标的这段时间的平均 |1 日收益| (5 日再除以 √5), "
          "1.00x ≈ 平常幅度, 拿对照组那行当基准。看的是**幅度**不是方向 (Yahoo 没有买卖方向)。"
          "放量组持续高于对照组, 才说明这个信号对「接下来会不会大动」有信息量; "
          f"每组少于 {REVIEW_MIN_N} 行时别下结论。"]
    op = st["opex"]
    if op and op["n_days"]:
        M += ["", "### 3. OPEX 日", "",
              f"样本里有 {op['n_days']} 个月度 OPEX 日 (第三个周五)。张数倍数中位 "
              f"{_f(op['rc'], '{:.2f}x')} vs 其他日 {_f(op['rc_rest'], '{:.2f}x')}; "
              f"金额 {_f(op['rp'], '{:.2f}x')} vs {_f(op['rp_rest'], '{:.2f}x')}; "
              f"亮标签比例 {_f(op['flag_rate'], '{:.0%}')} vs "
              f"{_f(op['flag_rate_rest'], '{:.0%}')}。"
              "OPEX 日系统性偏高、且标签多 = 到期日的移仓/平仓在冒充异动, "
              "考虑在报告里给 OPEX 日加注或从基线剔除。"]
    M.append("")
    return M
