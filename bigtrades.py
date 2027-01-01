"""期权大单 (big trades) —— 逐合约找"有人在这个价位和日期下了重注"。

起因 (2026-12-29): 12 月有人分几天在 10 年期国债期货期权上建了约 58 万组蝶式,
三个行权价的 OI 从几千张跳到 230 万张。optflow.py 只存每个标的的合计, 这种"某个
行权价突然多出几十万张"会被整条链的成交量淹没。这里改看单个合约, 分两步:

1. **当天** (待确认): 成交量远大于昨日 OI, 且金额或张数够大。这时还分不清是新开仓
   还是日内进出。
2. **下一个交易日** (已确认): OI 是收盘后清算的数, 第二天才看得到。新 OI 比昨天的
   快照真的多出来, 才算留成了持仓。开盘扫描 (09:45) 先确认一次; 尾盘再列一次, 开盘时
   OI 还没更新的由尾盘补上。整个标的的留仓率 (持仓净增 ÷ 成交) 也在这一步算。

OI 来自 OCC (清算公司) 的 Series Search, 不用 Yahoo 的 openInterest: 2026-12-29/30 实测,
Yahoo 是**逐个合约**漏更新 —— 12/28 开仓的 TLT 2/5 78P, 过了两个交易日还写 42 张, OCC 和
CBOE 都是 2.5 万张; 28 个标的里和 OCC 对不上的合约占 12%–57%。成交量和价格仍用 Yahoo。

组合单识别: 同一标的同一到期日里, 张数接近 1:2:1 的三条腿 → 疑似蝶式 (两翼可以不等宽);
接近 1:1 的两条腿 → 疑似价差 / 跨式类。识别出来的同侧结构按**买方**算最大盈亏和
盈亏平衡点。

数据边界 (写进报告, 别读过头):
- Yahoo 没有逐笔: 看不到是一笔还是一万笔, 不知道买卖方向, 组合单是按张数比例猜的。
- 快照在 15:45 拍, 最后半小时的成交没算进去; 这段时间才进场的大单, 当天成交量对不上
  第二天的 OI 增量, 过不了 `OI_VOL_COVER`, 不算"已确认", 单独列成一行 (`late`):
  分不清是收盘前后才成交, 还是不靠成交的 OI 变化 (合约调整、数据源补录)。
- 只和**上一个交易日**的快照比。中间漏扫一天 (提前收盘日 15:45 不跑) 时, OI 变化
  对不上单日成交量, 那天不出确认表, 直接写明原因。
- 期货期权 (国债 / ES / NQ) 不在这两个源里, 这里看不到; TLT 只能算近似。

本模块不联网、不读写文件: 函数吃 DataFrame, 读写和 manual 闸在 scanner.py。
"""

from __future__ import annotations

from datetime import date, timedelta

import pandas as pd

from optflow import _num, _short, _trade_day

SNAP_COLS = ["date", "symbol", "contract", "exp", "strike", "side",
             "volume", "price", "oi", "spot"]
LOG_COLS = ["date", "kind", "symbol", "contract", "exp", "strike", "side",
            "contracts", "oi_before", "price", "premium", "spot", "combo", "flow"]

KEPT_ROWS = 5           # 留仓率表列几行, 其余压成一行
KEPT_COLS = ["date", "symbol", "volume", "net", "call", "put"]

OI_VOL_COVER = 0.5      # 快照里的成交量至少要有 OI 增量的这么多, 否则不认
STALE_OI = 0.9          # 昨天有成交的合约里 OI 没变的占比到这里 = 今天的 OI 还没出
DEEP_ITM = 0.10         # 实值超过 10% 单独标注: 多半是融资 / 股息 / 提前行权套利
FLY_TOL = 0.05          # 1:2:1 的张数误差
PAIR_TOL = 0.03         # 1:1 的张数误差 (两条腿更容易碰巧相等, 收紧)


def prev_trading_day(d: date, holidays=frozenset()) -> date:
    d -= timedelta(days=1)
    while d.weekday() >= 5 or d in holidays:
        d -= timedelta(days=1)
    return d


def occ_symbol(symbol: str) -> str:
    """Yahoo 代码 → OCC 代码 (^SPX → SPX, BRK-B → BRKB)。"""
    return symbol.lstrip("^").replace("-", "").replace(".", "")


def parse_occ(text: str) -> dict[str, int]:
    """OCC Series Search 的文本 → {OCC 合约代码: OI}, 代码格式和 Yahoo 的一致。

    每行一个行权价, 制表符分隔: 代码, 空, 年, 月, 日, 行权价整数, 小数, C/P, Call OI, Put OI。
    代码不存在时 OCC 也回 200 (正文是一句说明), 这里按没有数据抛错, 不能当成 OI 全是 0。"""
    out = {}
    for line in text.splitlines():
        p = [x.strip() for x in line.split("\t")]
        if len(p) < 10 or not p[2].isdigit():
            continue
        root = f"{p[0]}{p[2][2:]}{p[3]:0>2}{p[4]:0>2}"
        strike = f"{int(p[5].replace(',', '')):05d}{p[6]:0<3}"
        for side, oi in (("C", p[8]), ("P", p[9])):
            out[f"{root}{side}{strike}"] = int(oi.replace(",", "") or 0)
    if not out:
        raise ValueError("OCC 没有数据: " + " ".join(text.split())[:80])
    return out


def with_oi(prev: pd.DataFrame, oi: dict[str, int], today: str) -> pd.DataFrame:
    """开盘确认用: 昨天的快照换上今天的 OI。确认只需要 OI, 不用再拉一遍期权链;
    现价沿用昨天尾盘的。"""
    return prev.assign(date=today, volume=0.0,
                       oi=[float(oi.get(c, 0)) for c in prev["contract"]])


def snapshot(symbol: str, frames, spot: float, scan_day: str, tz,
             oi_by_contract: dict[str, int] | None = None) -> pd.DataFrame:
    """frames: [(exp, calls_df, puts_df), ...] → 每个合约一行。

    volume 只认 scan_day 当天的成交: 当天没成交的合约, Yahoo 照样带着它最后成交
    那天的 volume (见 optflow.py), 记 0。没有 lastTradeDate 的行 (测试) 视为当天。
    oi_by_contract = OCC 的 OI; 里面没有的合约记 0 (当天新挂的, 或 Yahoo 残留的旧合约)。"""
    rows = []
    for exp, calls, puts in frames:
        for df, side in ((calls, "C"), (puts, "P")):
            if df is None or len(df) == 0:
                continue
            for row in df.to_dict("records"):
                strike = _num(row.get("strike"))
                oi = (_num(row.get("openInterest")) if oi_by_contract is None
                      else float(oi_by_contract.get(row.get("contractSymbol"), 0)))
                td = _trade_day(row.get("lastTradeDate"), tz)
                vol = _num(row.get("volume")) if td in (None, scan_day) else 0.0
                if vol <= 0 and oi <= 0:
                    continue
                rows.append((scan_day, symbol,
                             row.get("contractSymbol") or f"{symbol}|{exp}|{side}|{strike:g}",
                             exp, strike, side, vol, _num(row.get("lastPrice")), oi, spot))
    return pd.DataFrame(rows, columns=SNAP_COLS)


def oi_usable(snap: pd.DataFrame) -> bool:
    """有成交的合约里过半数 OI=0 = 这个标的的 OI 不可用。

    按合约**个数**算, 不像 optflow 按张数: 新挂的行权价原 OI 就是 0, 一笔大单
    砸在上面会占掉全天大半张数 —— 按张数会把正要找的那种单子连整个标的一起跳过。"""
    traded = snap[snap["volume"] > 0]
    return bool(len(traded) and (traded["oi"] <= 0).mean() <= 0.5)


def _shape(df: pd.DataFrame, today: str) -> pd.DataFrame:
    """补上金额、剩余天数、距现价、是否深度实值。size / before 由调用方先填好。

    dte 从今天算 (显示用); dte_trade 从快照那天 = 成交日算 (门槛用): 都按今天算的话,
    成交那天刚过线的单子第二天就掉出门槛, 列了"待确认"却永远等不到确认。"""
    df = df.copy()
    df["premium"] = df["size"] * df["price"] * 100
    t0 = date.fromisoformat(today)
    df["dte"] = [(date.fromisoformat(e) - t0).days for e in df["exp"]]
    df["dte_trade"] = [(date.fromisoformat(e) - date.fromisoformat(d)).days
                       for e, d in zip(df["exp"], df["date"])]
    df["dist"] = df["strike"] / df["spot"] - 1
    itm = df["dist"].where(df["side"] == "P", -df["dist"])
    df["deep"] = itm > DEEP_ITM
    return df


def _legs(df: pd.DataFrame, mult: float, s: dict) -> pd.DataFrame:
    """够资格当"一条腿"的合约: 张数过线, 且相对原 OI 是突增。"""
    return df[(df["size"] >= s["bigtrade_min_contracts"])
              & (df["size"] >= mult * df["before"])
              & (df["dte_trade"] >= s["bigtrade_min_dte"])]


def _big(df: pd.DataFrame, s: dict) -> pd.Series:
    """金额够大, 或者张数大到金额不重要 (便宜的虚值合约堆量, 起因那笔就是)。"""
    return ((df["premium"] >= s["bigtrade_min_premium"])
            | (df["size"] >= s["bigtrade_min_lots"]))


def candidates(snap: pd.DataFrame, today: str, s: dict) -> pd.DataFrame:
    """今天的大单 (待确认): 成交量 ≥ bigtrade_vol_oi × 昨日 OI。"""
    df = _shape(snap.assign(size=snap["volume"], before=snap["oi"]), today)
    return _legs(df, s["bigtrade_vol_oi"], s)


def confirmed(prev: pd.DataFrame, snap: pd.DataFrame, today: str,
              s: dict) -> tuple[pd.DataFrame | None, pd.DataFrame | None]:
    """昨天的快照 vs 今天的 OI → (留成持仓的合约, OI 够大但快照里成交不够的合约)。

    第一项 None = 这个标的今天的 OI 还没更新或被清零, 没法确认。"""
    prev = prev[prev["exp"].isin(set(snap["exp"]))]      # 开盘确认只拉了部分到期日
    m = prev.merge(snap[["contract", "oi"]], on="contract", how="left", suffixes=("", "_now"))
    m["oi_now"] = m["oi_now"].fillna(0.0)               # 快照不存成交和 OI 都是 0 的合约
    traded = m[m["volume"] > 0]
    if len(traded) == 0 or (traded["oi_now"] == traded["oi"]).mean() >= STALE_OI:
        return None, None
    had = traded[traded["oi"] > 0]
    if len(had) and (had["oi_now"] <= 0).mean() > 0.5:
        return None, None                                # 今天的 OI 被清零了, 同样没法比
    m = m.assign(size=m["oi_now"] - m["oi"], before=m["oi"], spot=snap["spot"].iloc[0])
    df = _legs(_shape(m, today), s["bigtrade_oi_jump"], s)
    ok = df["volume"] >= OI_VOL_COVER * df["size"]
    return df[ok], df[~ok & _big(df, s)]


def kept(prev: pd.DataFrame, snap: pd.DataFrame) -> dict | None:
    """整个标的: 昨天的成交有多少留成了持仓。net / volume = 留仓率。

    只算昨天收盘后还活着的合约 —— 当天到期的第二天 OI 必然归零, 混进来就不是"平仓"了;
    也只算快照时已有成交的, 没成交的合约 OI 变了 (之后才成交 / 合约调整) 和分母对不上。
    开仓和平仓互相抵消, 所以留仓率低不等于没人开仓; 成交量截至快照时刻, 会略有偏差。"""
    p = prev[(prev["volume"] > 0) & (prev["exp"] > prev["date"]) & prev["exp"].isin(set(snap["exp"]))]
    vol = p["volume"].sum()
    if vol <= 0:
        return None
    d = p["contract"].map(snap.set_index("contract")["oi"]).fillna(0.0) - p["oi"]
    call = float(d[p["side"] == "C"].sum())
    return {"volume": float(vol), "net": float(d.sum()), "call": call,
            "put": float(d.sum()) - call}


# --------------------------------------------------------------------------
# 组合单识别
# --------------------------------------------------------------------------

def _near(a: float, b: float, tol: float) -> bool:
    return abs(a - b) <= tol * max(a, b)


def payoff(legs) -> dict | None:
    """legs: [(strike, side, qty, price)], qty 买正卖负 → 每组的到期盈亏。

    只用于两端都走平的结构 (同侧, qty 合计 0)。价格是各腿最近成交价, 时点不同,
    净成本可能对不上: ≤0 或 ≥ 最高收益时返回 None, 不硬算。"""
    cost = sum(q * p for _k, _s, q, p in legs)

    def value(x):
        return sum(q * max((x - k) if sd == "C" else (k - x), 0.0)
                   for k, sd, q, _p in legs)
    ks = sorted(k for k, *_ in legs)
    span = ks[-1] - ks[0]
    xs = [ks[0] - span, *ks, ks[-1] + span]
    ys = [value(x) - cost for x in xs]
    if cost <= 0 or max(ys) <= 0:
        return None
    be = []
    for (x0, y0), (x1, y1) in zip(zip(xs, ys), zip(xs[1:], ys[1:])):
        if (y0 < 0) != (y1 < 0):
            be.append(x0 + (x1 - x0) * -y0 / (y1 - y0))
    return {"cost": cost, "max_gain": max(ys), "max_loss": -min(ys), "breakeven": be}


def find_combos(legs: pd.DataFrame) -> list[dict]:
    """同一标的同一到期日里按张数比例配组合。先蝶式再两腿, 误差小的先配,
    一条腿只用一次。深度实值的腿不参与 (多半是套利盘)。"""
    out, used = [], set()
    for (sym, exp), g in legs[~legs["deep"]].groupby(["symbol", "exp"], sort=False):
        rows = g.sort_values("strike").to_dict("records")
        found = []
        for side in ("C", "P"):
            rs = [r for r in rows if r["side"] == side]
            for i, a in enumerate(rs):
                for j in range(i + 1, len(rs)):
                    b = rs[j]
                    for c in rs[j + 1:]:
                        if _near(a["size"], c["size"], FLY_TOL) and \
                                _near(b["size"], a["size"] + c["size"], FLY_TOL):
                            err = abs(b["size"] / (a["size"] + c["size"]) - 1)
                            found.append((0, err, "蝶式 1:2:1", [(a, 1), (b, -2), (c, 1)]))
        for i, a in enumerate(rows):
            for b in rows[i + 1:]:
                if not _near(a["size"], b["size"], PAIR_TOL):
                    continue
                err = abs(a["size"] / b["size"] - 1)
                if a["side"] != b["side"]:
                    found.append((1, err, "Call+Put 1:1 (跨式类或风险反转)", [(a, 1), (b, 1)]))
                elif a["side"] == "C":
                    found.append((1, err, "Call 价差 1:1", [(a, 1), (b, -1)]))
                else:
                    found.append((1, err, "Put 价差 1:1", [(b, 1), (a, -1)]))
        for _rank, _err, name, parts in sorted(found, key=lambda f: f[:2]):
            ids = {r["contract"] for r, _q in parts}
            if ids & used:
                continue
            used |= ids
            pay = (payoff([(r["strike"], r["side"], q, r["price"]) for r, q in parts])
                   if len({r["side"] for r, _q in parts}) == 1 else None)
            out.append({"symbol": sym, "exp": exp, "name": name, "ids": ids,
                        "units": min(r["size"] / abs(q) for r, q in parts),
                        "legs": sorted((r["strike"], r["side"]) for r, _q in parts),
                        "same_side": len({r["side"] for r, _q in parts}) == 1,
                        "pay": pay})
    return out


def pick(legs: pd.DataFrame, s: dict) -> tuple[pd.DataFrame, list[dict]]:
    """→ (要列出来的合约, 组合)。单腿要过金额 / 张数线; 组合里只要有一条腿过线,
    其余腿一起列 —— 蝶式的便宜翼单看可能不起眼。"""
    if legs is None or len(legs) == 0:
        return pd.DataFrame(columns=list(legs.columns) if legs is not None else SNAP_COLS), []
    big = _big(legs, s)
    ids = set(legs.loc[big, "contract"])
    combos = [c for c in find_combos(legs) if c["ids"] & ids]
    keep = ids.union(*(c["ids"] for c in combos))
    name = {i: c["name"] for c in combos for i in c["ids"]}
    df = legs[legs["contract"].isin(keep)].copy()
    df["combo"] = [name.get(i, "") for i in df["contract"]]
    return df.sort_values(["deep", "premium"], ascending=[True, False]), combos


def confirm_targets(prev: pd.DataFrame, s: dict) -> list[str]:
    """开盘确认要先查 OI 的标的: 只有昨天成交量够撑起一笔大单的合约才可能被确认
    (见 OI_VOL_COVER)。其余标的只用来算留仓率, 排在后面 (OCC 中途挂掉时先保大单)。"""
    days = [(date.fromisoformat(e) - date.fromisoformat(d)).days
            for e, d in zip(prev["exp"], prev["date"])]
    hit = prev[(prev["volume"] >= OI_VOL_COVER * s["bigtrade_min_contracts"])
               & (pd.Series(days, index=prev.index) >= s["bigtrade_min_dte"])]
    return list(dict.fromkeys(hit["symbol"]))


def run(prev: pd.DataFrame | None, snaps: dict[str, pd.DataFrame], today: str,
        s: dict, holidays=frozenset(), confirm_only: bool = False,
        failed=()) -> dict:
    """snaps: {symbol: 今天的快照}。→ 报告和流水要的全部东西。

    confirm_only = 开盘确认: 当天才成交了一刻钟, 不找新的大单。
    failed = 数据没取到的标的, 报告里点名, 免得读成"没有大单"。"""
    out = {"today": today, "prev_day": None, "why_no_confirm": None, "late": None,
           "stale": [], "bad_oi": [], "failed": sorted(failed), "confirmed": None, "pending": None,
           "confirmed_combos": [], "pending_combos": [], "kept": {}}
    good = {}
    if not confirm_only:
        good = {k: v for k, v in snaps.items() if len(v) and oi_usable(v)}
        out["bad_oi"] = sorted(k for k in snaps if k not in good)
    if good:
        legs = pd.concat([candidates(v, today, s) for v in good.values()])
        out["pending"], out["pending_combos"] = pick(legs, s)
    want = prev_trading_day(date.fromisoformat(today), holidays).isoformat()
    have = None if prev is None or prev.empty else str(prev["date"].iloc[0])
    if have != want:
        out["why_no_confirm"] = ("还没有上一个交易日的快照, 下一个交易日开始有确认"
                                 if have is None else
                                 f"上一份快照是 {have}, 不是上一个交易日 {want} "
                                 "(中间漏扫), OI 变化对不上单日成交, 今天不确认")
        return out
    out["prev_day"] = have
    parts, late = [], []
    for sym, snap in snaps.items():
        p = prev[prev["symbol"] == sym]
        if snap.empty or p.empty or not oi_usable(p):
            continue
        df, unseen = confirmed(p, snap, today, s)
        if df is None:
            out["stale"].append(sym)
        else:
            parts.append(df)
            late.append(unseen)
            k = kept(p, snap)
            if k:
                out["kept"][sym] = k
    if parts:
        out["confirmed"], out["confirmed_combos"] = pick(pd.concat(parts), s)
        out["late"] = pd.concat(late).sort_values("premium", ascending=False)
    else:
        out["why_no_confirm"] = "今天的 OI 还没更新, 没法确认"
    return out


def log_rows(res: dict) -> pd.DataFrame:
    """流水: 每天列出来的合约。date = 成交那天 (确认行也是, 方便和待确认行对上)。"""
    rows = []
    for kind, day in (("pending", res["today"]), ("confirmed", res["prev_day"])):
        df = res[kind]
        if df is None:
            continue
        for r in df.to_dict("records"):
            rows.append([day, kind, r["symbol"], r["contract"], r["exp"], r["strike"],
                         r["side"], int(r["size"]), int(r["before"]), r["price"],
                         round(r["premium"]), r["spot"], r["combo"],
                         r.get("flow") or None])
    return pd.DataFrame(rows, columns=LOG_COLS)


def kept_rows(res: dict) -> pd.DataFrame:
    """留仓率流水: 一个标的一天一行, date = 成交那天。快照只留几天, 平常水平要靠它攒。"""
    return pd.DataFrame([[res["prev_day"], sym, *(int(k[c]) for c in KEPT_COLS[2:])]
                         for sym, k in res["kept"].items()], columns=KEPT_COLS)


# --------------------------------------------------------------------------
# 渲染
# --------------------------------------------------------------------------

def _name(sym: str) -> str:
    return sym.lstrip("^")


def _table(df: pd.DataFrame, size_head: str, before_head: str, n: int) -> list[str]:
    lines = [f"| 标的 | 合约 | 剩余 | {size_head} | {before_head} | 约合权利金 | 距现价 | 备注 |",
             "|---|---|---|---|---|---|---|---|"]
    deep, df = df[df["deep"]], df[~df["deep"]]
    if df.empty:
        lines = []
    for r in df.head(n).to_dict("records"):
        note = ", ".join(x for x in (f"疑似{r['combo']}" if r["combo"] else "",
                                     r.get("flow") or "") if x)
        lines.append(
            f"| {_name(r['symbol'])} | {r['exp']} {r['strike']:g}{r['side']} "
            f"| {r['dte']}天 | {r['size']:,.0f} | {r['before']:,.0f} "
            f"| ${_short(r['premium'])} | {r['dist'] * 100:+.1f}% | {note or '·'} |")
    if len(df) > n:
        lines += ["", f"> 另有 {len(df) - n} 个合约没列出 (按权利金排序)。"]
    if len(deep):
        by = deep.groupby("symbol", sort=False).size()
        lines += [""] if lines else []
        lines += ["> 深度实值的不列 (多半是融资 / 股息 / 提前行权套利): "
                  + "、".join(f"{_name(k)} {v} 个" for k, v in by.items()) + "。"]
    return lines


def combo_line(c: dict) -> str:
    if c["same_side"]:
        ks = "/".join(f"{k:g}" for k, _sd in c["legs"]) + c["legs"][0][1]
    else:
        ks = " + ".join(f"{k:g}{sd}" for k, sd in c["legs"])
    text = (f"- **{_name(c['symbol'])}** {c['exp']} {ks}: 疑似{c['name']}, "
            f"约 {c['units']:,.0f} 组")
    p = c["pay"]
    if p:
        mult = c["units"] * 100
        be = " / ".join(f"{x:,.2f}" for x in p["breakeven"])
        text += (f" — 若是买方: 每组成本约 ${p['cost'] * 100:,.0f}, "
                 f"最多亏 ${_short(p['max_loss'] * mult)}, "
                 f"最多赚 ${_short(p['max_gain'] * mult)}, 盈亏平衡 {be}")
    elif c["same_side"]:
        text += " — 各腿成交价时点不同, 净成本对不上, 不算盈亏"
    return text


def _late_line(df: pd.DataFrame | None, n: int) -> list[str]:
    """OI 大增、但尾盘快照里没看到足够成交的合约。深度实值的照例不列。"""
    if df is None or df["deep"].all():
        return []
    df = df[~df["deep"]]
    items = [f"{_name(r['symbol'])} {r['exp']} {r['strike']:g}{r['side']} +{r['size']:,.0f} 张"
             f" (快照里成交 {r['volume']:,.0f})" for r in df.head(n).to_dict("records")]
    more = f"; 另有 {len(df) - n} 个" if len(df) > n else ""
    return [f"> OI 大增, 但昨天尾盘快照里没看到足够成交 (多半是拍快照之后才成交, 也可能是合约调整): "
            f"{'; '.join(items)}{more}。", ""]


def _kept_lines(res: dict) -> list[str]:
    if not res.get("kept"):
        return []
    lines = [f"**留仓率 — {res['prev_day']} 的成交, 有多少留成了持仓**", "",
             "| 标的 | 留仓率 | 昨天成交 | 持仓净增 | Call | Put |",
             "|---|---|---|---|---|---|"]

    def num(x):
        return f"{'-' if x < 0 else '+'}{_short(abs(x))}"
    rows = sorted(res["kept"].items(), key=lambda kv: -kv[1]["net"] / kv[1]["volume"])
    for sym, k in rows[:KEPT_ROWS]:
        lines.append(f"| {_name(sym)} | {k['net'] / k['volume'] * 100:.0f}% | {_short(k['volume'])} "
                     f"| {num(k['net'])} | {num(k['call'])} | {num(k['put'])} |")
    if rows[KEPT_ROWS:]:            # 手机上表格一行变一张卡片, 二十几个标的全列太长
        lines += ["", "其余: " + " · ".join(f"{_name(x)} {k['net'] / k['volume'] * 100:.0f}%"
                                           for x, k in rows[KEPT_ROWS:])]
    return lines + ["", "> 留仓率 = 持仓净增 ÷ 昨天成交 (都不含昨天到期的合约)。低 = 多半是日内进出, "
                    "或开仓平仓互相抵消; 负数 = 平仓为主。各标的的平常水平不一样, 先跟自己比。"
                    "Call / Put 净增只说明持仓加在哪一侧, 不是看多看空。", ""]


def _confirmed_lines(res: dict, n: int) -> list[str]:
    conf, lines = res["confirmed"], []
    if res["why_no_confirm"]:
        lines += [f"**已确认**: {res['why_no_confirm']}。", ""]
    else:
        lines += [f"**已确认 — {res['prev_day']} 成交, 今天 OI 真的增加了**", ""]
        if conf is None or conf.empty:
            lines += ["没有。", ""]
        else:
            lines += _table(conf, "新增持仓", "原 OI", n) + [""]
            if res["confirmed_combos"]:
                lines += [combo_line(c) for c in res["confirmed_combos"][:n]] + [""]
        lines += _late_line(res["late"], n) + (res.get("flow_prev") or []) + _kept_lines(res)
    return lines


def _side_caveat(res: dict) -> str:
    """接上了 tradeflow 的报告, 一部分合约有主动方; 没标的照样是不知道。"""
    return ("没标买卖方向的就是不知道, " if res.get("flow_prev") or res.get("flow_today")
            else "不知道买卖方向, ")


def open_block(res: dict, s: dict) -> list[str]:
    """开盘报告的确认段。"""
    lines = ["## 期权大单 (昨天的成交, 今天确认)", ""]
    lines += _confirmed_lines(res, int(s["bigtrade_max_rows"]))
    if res["stale"] and not res["why_no_confirm"]:
        lines.append(f"> OI 还没更新, 等尾盘再确认: {'、'.join(map(_name, res['stale']))}。")
    if res["failed"]:
        lines.append(f"> OI 没取到, 等尾盘再确认: {'、'.join(map(_name, res['failed']))}。")
    lines += [f"> 新增 OI = 昨天的成交真的留成了持仓。{_side_caveat(res)}大单也常常是对冲, "
              "不是买卖信号。距现价按昨天尾盘算。尾盘报告会再列一次。", ""]
    return lines


def block(res: dict, s: dict, manual_note: str | None = None) -> list[str]:
    n = int(s["bigtrade_max_rows"])
    pend = res["pending"]
    lines = ["## 期权大单 (逐合约)", ""] + _confirmed_lines(res, n)
    lines += ["**今天的大单 — 待下一个交易日用 OI 确认**", ""]
    if pend is None:
        lines += ["数据没取到, 今天没算成。", ""]
    elif pend.empty:
        lines += ["没有。", ""]
    else:
        lines += _table(pend, "成交量", "昨日 OI", n) + [""]
        if res["pending_combos"]:
            lines += [combo_line(c) for c in res["pending_combos"][:n]] + [""]
        lines += res.get("flow_today") or []
    for key, why in (("failed", "期权链或 OI 没取到, 没算"),
                     ("bad_oi", "没有当天成交或 OI 不可用, 没算"),
                     ("stale", "OI 还没更新, 没法确认")):
        if res[key]:
            lines.append(f"> {why}: {'、'.join(map(_name, res[key]))}。")
    lines += [
        f"> 入选: 剩余 ≥{s['bigtrade_min_dte']:g} 天, ≥{s['bigtrade_min_contracts']:,} 张, "
        f"且 (权利金 ≥${_short(s['bigtrade_min_premium'])} 或 ≥{s['bigtrade_min_lots']:,} 张); "
        f"待确认要求成交 ≥{s['bigtrade_vol_oi']:g}x 昨日 OI, "
        f"已确认要求新增 ≥{s['bigtrade_oi_jump']:g}x 原 OI。"
        f"只说明有人在这个价位和日期下了重注: {_side_caveat(res)}大单也常常是对冲, "
        "不是买卖信号。组合是按张数比例猜的。期货期权看不到, 国债用 TLT 近似。"]
    if manual_note:
        lines.append(f"> {manual_note}")
    lines.append("")
    return lines
