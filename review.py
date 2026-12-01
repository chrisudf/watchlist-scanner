#!/usr/bin/env python3
"""推荐复盘: 结算 data/recommendations.jsonl 里的 CSP / LEAP, 出胜率。

用法:
  .venv/Scripts/python.exe review.py                 # 结算 + 汇总
  .venv/Scripts/python.exe review.py --backfill      # 从 reports/*.md 补历史
  .venv/Scripts/python.exe review.py --symbol NVDA   # 只看某标的
  .venv/Scripts/python.exe review.py --json out.json # 结算结果另存
  .venv/Scripts/python.exe review.py --demo          # 造 mock 数据看报表长什么样
  .venv/Scripts/python.exe review.py --md out.md     # 输出 markdown (可邮寄/手机读)

—— CSP 和 LEAP 不能合成一个胜率 ——
CSP 有自然的二元结局 (到期日那天要么在行权价上方作废、要么被行权), 到期即可
结算。LEAP 是 450-1100 DTE 的多头仓, 在复盘窗口内**没有结局** —— 它的"胜负"
取决于你什么时候平, 而那是持仓决策不是推荐决策。把未平仓的 LEAP 按当前浮盈
算进胜率, 等于用"还没结束的比赛"的中场比分凑胜场数。所以这里分两张表:
CSP 出已结算胜率, LEAP 只出未实现状态并明确标注不计入胜率。

—— CSP 的"胜"有两个口径, 都要看 ——
① 作废率 (expired OTM): 到期收盘 > 行权价, 权利金全收。这是机械胜率。
② 越过盈亏平衡率: 到期收盘 > 行权价 − 权利金。被行权**不等于**亏 —— 这套
   剧本的 CSP 行权价本来就压在"愿意接货"的价值区里, 接到货是预期内结果。
只报①会把"按计划接货"记成失败, 只报②会掩盖接货频率。两个一起看才是实情。
"""
import argparse
import json
import re
import sys
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import yfinance as yf

import scanner as sc

BASE = Path(__file__).resolve().parent
DEMO_JOURNAL = sc.DATA / "demo_journal.jsonl"

# mock 数据的免责声明。**跟着数据走, 不跟着命令走** —— summarize() 只要在行里
# 看见 source="mock" 就无条件打印这一整块。理由: 报表会被截图、复制、隔几周
# 再翻出来看, 那时"这是 --demo 跑的"这个上下文早没了, 只剩下一个 95% 的作废率。
# 警告必须和数字绑在一起, 分不开。
# LEAP 盈亏平衡的口径说明。同一句话两个渲染器都要说 —— 抽出来, 别写两遍。
# 2026-09-22 droplet 首跑发现原文案有错: 写的是"越过盈亏平衡才是真的不亏",
# 而 7 张 LEAP 全是 ITM 未回本、平均还剩 486 天。深度 ITM 的 LEAP 此刻带着
# 大量时间价值, 市值 = 内在 + 时间价值, 现价没到「行权价+权利金」**完全不代表
# 当前浮亏** —— 那是**到期**口径。照原文案读会把 0/7 当成全线亏损。
LEAP_BE_NOTE = (
    "ITM 只说明有内在价值；越过盈亏平衡 = **若持有到期**才不亏。"
    "这是到期口径，不是当前浮盈浮亏：LEAP 还剩几百天时仍有可观时间价值，"
    "没到这条线不代表现在亏。本工具只用日线收盘、不取期权链，算不了当前市值。")

MOCK_CAVEATS = [
    "⚠️  以下含 MOCK 数据 —— 这不是策略业绩, 是为了看报表长什么样造的。四处与真实系统不同:",
    "   ① 前视偏差 (最严重): value_zone 是 2026-09 手工定的, 拿它筛更早的入场 = 用未来信息挑历史仓位。",
    "   ② IV 用滚动已实现波动率代理: 真 IV 通常高于 RV (方差风险溢价) → 权利金被低估;",
    "      同一 delta 下行权价也被摆得更近 → 被行权率被高估。两个方向都偏。",
    "   ③ 无盘口: 没有 bid/ask/OI, 不过流动性门。",
    "   ④ 入场是固定周期, 不是真的状态机 / regime 闸 / 财报排除。",
    "   另: 卖 put 在任何非崩盘期都会显示高作废率 —— 务必对着下面的 delta 基准线读, 别看绝对值。",
]


# ---------------------------------------------------------------- 回填
# 报告正文里的票据行 (render_close 的格式):
#   - **CSP (常规)**: SELL NVDA 2026-10-17 205P @ ~2.35 — delta 0.12, 21DTE, ...
#   - **LEAP**: BUY NVDA 2027-06-18 180C @ ~52.30 — delta 0.80, ...
CSP_RE = re.compile(
    r"\*\*CSP \((?P<tag>[^)]+)\)\*\*: SELL (?P<sym>[A-Z.]+) (?P<exp>\d{4}-\d\d-\d\d) "
    r"(?P<strike>[\d.]+)P @ ~(?P<mid>[\d.]+).*?delta (?P<delta>[\d.]+), "
    r"(?P<dte>\d+)DTE")
LEAP_RE = re.compile(
    r"\*\*LEAP\*\*: BUY (?P<sym>[A-Z.]+) (?P<exp>\d{4}-\d\d-\d\d) "
    r"(?P<strike>[\d.]+)C @ ~(?P<mid>[\d.]+).*?delta (?P<delta>[\d.]+)")
DATE_RE = re.compile(r"(\d{4}-\d\d-\d\d)")
# 行尾的可选字段: 有就取, 没有就算了 (格式随版本演进过, 老报告可能缺)
OI_RE = re.compile(r"OI (\d+)")
CIV_RE = re.compile(r"合约 IV (\d+)%")
# LEAP 行尾的 "BE 249.55 (+11.4%)" —— 有了它就能反解当时的现价:
# spot = BE / (1 + pct)。此前回填的 LEAP 一律没有 spot_at_rec, 于是报表里
# "入手价"和"正股涨跌"全是 —, 而**到盈亏平衡点的百分比正是筛选器的门槛**
# (moomoo 的 LEAP 筛选器: 到盈亏平衡点 0~12%), 缺了它看不出票合不合规。
BE_RE = re.compile(r"BE ([\d.]+) \(([+-][\d.]+)%\)")
# CSP 行的 "缓冲 17.7%" = (现价 − 行权价)/现价 => 现价 = 行权价/(1−缓冲)。
# CSP 行不带 IV, 但有了入手现价就能从入手 delta 反推当时的 σ (见 iv_from_delta),
# 进而算今天的 delta —— 那才是"该不该 roll"的判据。
CUSH_RE = re.compile(r"缓冲 ([\d.]+)%")
EXT_RE = re.compile(r"外在 (\d+)%")
# 价差才是"当下能不能成交"的直接证据 —— OI 量的是已累积持仓。2026-09-21
# 的 TSM 2029 340C 是 OI=1 但价差 2.0% (做市商在真报价), 同日 OI=97 的
# COHR 价差 5.7%。两列都摆出来, 免得把 OI 当成可成交性读。
SPREAD_RE = re.compile(r"价差 ([\d.]+)%")


def backfill_rows(reports_dir: Path) -> list[dict]:
    """从历史 .md 报告正文反解推荐 -> journal 行 (source='backfill')。

    这是**有损**的: 报告是给人读的, 不是结构化存档。回填拿不到 oi/iv/spread/
    zone/stage 这些只在 JSON 里出现过的字段, 也拿不到当时的现价 —— 所以
    spot_at_rec 为 None, LEAP 的浮盈基准只能退化成"以权利金为基准"。
    标 source='backfill' 就是为了让复盘时能把它和 source='scan' 分开看,
    别把两种数据质量混在一张表里当同一回事。

    只扫 close 报告: open 报告不出期权票。
    """
    rows = []
    for f in sorted(reports_dir.glob("*-close*.md")):
        m = DATE_RE.search(f.name)
        if not m:
            continue
        d = m.group(1)
        # -manual 报告来自 --force/--tickers 的手工跑。那些票是用真实链算的、
        # 当时确实推荐过, 所以回填进来; 但手工跑的时点与标的是人挑的, 采样
        # 不是每日等间隔 —— 混进胜率会有选择性偏差。打 run_type 标签让它可分离,
        # 汇总里单列一行。同一合约同一天重复跑由 journal_key 挡掉。
        run_type = "manual" if "-manual" in f.name else "auto"
        txt = f.read_text(encoding="utf-8", errors="ignore")
        for mm in CSP_RE.finditer(txt):
            _cm = CUSH_RE.search(txt[mm.end():mm.end() + 180])
            _cush = float(_cm.group(1)) if _cm else None
            _spot = (round(float(mm["strike"]) / (1 - _cush / 100), 2)
                     if _cush is not None and _cush < 100 else None)
            rows.append({
                "date": d, "mode": "close", "symbol": mm["sym"], "kind": "csp",
                "action": "SELL_PUT", "exp": mm["exp"],
                "strike": float(mm["strike"]), "mid": float(mm["mid"]),
                "delta": float(mm["delta"]), "dte": int(mm["dte"]),
                "panic_mode": mm["tag"].startswith("恐慌"),
                "breakeven": round(float(mm["strike"]) - float(mm["mid"]), 4),
                "cushion_pct": _cush,
                "spot_at_rec": _spot, "source": "backfill",
                "run_type": run_type, "source_file": f.name, "notes": [],
            })
        for mm in LEAP_RE.finditer(txt):
            tail = txt[mm.end():mm.end() + 220]
            oi, civ = OI_RE.search(tail), CIV_RE.search(tail)
            be, ext = BE_RE.search(tail), EXT_RE.search(tail)
            spr = SPREAD_RE.search(tail)
            be_pct = float(be.group(2)) / 100 if be else None
            # BE = spot × (1 + pct) => spot = BE / (1 + pct)
            spot = (float(be.group(1)) / (1 + be_pct)
                    if be and be_pct is not None and be_pct > -1 else None)
            rows.append({
                "date": d, "mode": "close", "symbol": mm["sym"], "kind": "leap",
                "action": "BUY_CALL", "exp": mm["exp"],
                "strike": float(mm["strike"]), "mid": float(mm["mid"]),
                "delta": float(mm["delta"]),
                "oi": int(oi.group(1)) if oi else None,
                "iv": (int(civ.group(1)) / 100) if civ else None,
                "extrinsic_pct": float(ext.group(1)) if ext else None,
                "spread_pct": float(spr.group(1)) if spr else None,
                "be_pct_at_rec": be_pct,
                "spot_at_rec": round(spot, 2) if spot else None,
                "source": "backfill",
                "run_type": run_type, "source_file": f.name, "notes": [],
            })
    return rows


def iv_from_delta(spot, strike, T, target_delta, is_call=False):
    """由已知的 delta 反推当时的隐含波动率 (对 σ 二分)。

    CSP 的报告行不记 IV, 只记 delta/DTE/缓冲。缓冲能还原入手现价, 于是
    (现价, 行权价, 期限, delta) 四个已知量足以反解 σ。用 scanner 自己的
    bs_delta, 不重写。

    ⚠️ **|delta| 对 σ 并不单调** (最初的注释把这句写反了, 被测试抓出来):
    σ→∞ 时 d1 → σ√T/2 → ∞, N(d1) → 1, 于是 OTM put 的 |delta| = 1−N(d1) → 0。
    它先升后降, 有个峰。实测 103.23/85P/23天 的峰只到 ~0.26 (σ≈2.5-3)。

    这对本函数有两个后果, 都是想要的:
      - 二分从 lo=1e-3 出发, 收敛到**较低**那个根 —— 也就是现实那一支
        (股票 σ 通常 <1.5, 那段确实单调递增)。
      - 目标高于峰值时 (那个 moneyness/期限下物理上到不了), 每次都 d<target,
        lo 一路推到上界, 被 0.01<iv<4.9 的护栏挡下返回 None。**宁可返回
        算不出, 不要返回一个假的 σ。**
    """
    if not all(x and x > 0 for x in (spot, strike, T)) or not target_delta:
        return None
    lo, hi = 1e-3, 5.0
    for _ in range(80):
        mid = (lo + hi) / 2
        d = abs(sc.bs_delta(spot, strike, T, sc.RATE, mid, is_call))
        if d < target_delta:
            lo = mid
        else:
            hi = mid
    iv = (lo + hi) / 2
    return iv if 0.01 < iv < 4.9 else None


def current_put_delta(r: dict, last_px, dte_left):
    """在途空头 put 的**当前** |delta| -> float|None。

    为什么要它: 缓冲不含时间与波动率。5% 缓冲剩 2 天 ≈ delta 0.05 (没事),
    5% 缓冲剩 30 天的高波动票 ≈ delta 0.35 (该管理)。delta ≈ 到期 ITM 概率,
    而剧本的入场是 delta 0.10-0.15 —— 翻到 0.30 就是"这笔明显走反了"的
    尺度无关信号, 也是通行的 roll/管理触发线。

    σ 的来源按可得性退化: 流水账里的合约 IV (scan 行有) > 从入手 delta 反解
    (回填行, 靠缓冲还原的入手现价) > 算不出。
    **假设 IV 不变** —— 而空头 put 走反时 IV 通常上行, 所以这个模型 delta
    偏低、触发偏晚。宁可晚报不要早报, 但读的时候要知道方向。
    """
    k, T = r.get("strike"), (dte_left / 365 if dte_left else None)
    if not (k and T and T > 0 and last_px):
        return None
    iv = r.get("iv")
    if iv is None:
        iv = iv_from_delta(r.get("spot_at_rec"), k,
                           (r.get("dte") or 0) / 365, r.get("delta"))
    if not iv:
        return None
    return abs(sc.bs_delta(last_px, k, T, sc.RATE, iv, False))


# ---------------------------------------------------------------- 结算
def _closes(symbols, start, end) -> dict:
    """批量取日线收盘 -> {sym: Series}。一次网络往返, 失败的标的留空。"""
    if not symbols:
        return {}
    df = yf.download(sorted(symbols), start=start, end=end, progress=False,
                     auto_adjust=False, group_by="ticker", threads=True)
    out = {}
    for s in sorted(symbols):
        try:
            col = df[s]["Close"] if isinstance(df.columns, pd.MultiIndex) else df["Close"]
            col = col.dropna()
            col.index = [i.date() for i in col.index]
            if len(col):
                out[s] = col
        except (KeyError, TypeError):
            continue
    return out


def _on_or_before(ser, d: date):
    """d 当日收盘, 没有就取之前最近一个交易日 (到期日逢假/半日市)。"""
    idx = [i for i in ser.index if i <= d]
    return (idx[-1], float(ser[idx[-1]])) if idx else (None, None)


def resolve(rows: list[dict], today: date) -> list[dict]:
    """给每行加结算字段。CSP 到期后二元结算; LEAP 一律未实现。"""
    syms = {r["symbol"] for r in rows}
    if not syms:
        return []
    start = min(r["date"] for r in rows)
    px = _closes(syms, start, (today + pd.Timedelta(days=1)).isoformat())
    out = []
    for r in dict_rows(rows):
        ser = px.get(r["symbol"])
        r["last_px"] = float(ser.iloc[-1]) if ser is not None and len(ser) else None
        exp = date.fromisoformat(r["exp"]) if r.get("exp") else None
        if r["kind"] == "csp":
            if exp is None or exp > today:
                r["status"] = "open"
                r["dte_left"] = (exp - today).days if exp else None
                # 未到期也给一个"此刻在不在行权价上方", 方便看盘中风险
                if r["last_px"] is not None and r.get("strike"):
                    r["itm_now"] = r["last_px"] <= r["strike"]
                    # 缓冲 = 现价还要跌多少才碰行权价。这是在途空头 put 唯一
                    # 真正要盯的数 —— delta/年化都是开仓时的事, 开完就不变了
                    r["cushion_now"] = r["last_px"] / r["strike"] - 1
                    r["delta_now"] = current_put_delta(
                        r, r["last_px"], r["dte_left"])
                # 已走过的路径 (已结算那支 min_close_in_window 的在途版本)
                if ser is not None:
                    win = ser[[i for i in ser.index
                               if date.fromisoformat(r["date"]) <= i <= today]]
                    if len(win):
                        r["min_close_so_far"] = round(float(win.min()), 4)
                        if r.get("strike"):
                            r["breached"] = bool(float(win.min()) <= r["strike"])
            elif ser is None:
                r["status"] = "unresolved_no_price"
            else:
                sd, close = _on_or_before(ser, exp)
                r["settle_date"], r["settle_close"] = (
                    sd.isoformat() if sd else None), close
                if close is None:
                    r["status"] = "unresolved_no_price"
                else:
                    r["status"] = "expired_otm" if close > r["strike"] else "assigned"
                    r["above_breakeven"] = close > (
                        r.get("breakeven") if r.get("breakeven") is not None
                        else r["strike"] - (r.get("mid") or 0))
                    # 被行权时的账面结果: (到期收盘 − 行权价) + 权利金, 每股
                    r["pnl_per_share"] = round(
                        (r.get("mid") or 0) + min(0.0, close - r["strike"]), 4)
                    # 持有期内最深回撤到行权价下方多少 (曾破位 != 到期被行权)
                    win = ser[[i for i in ser.index
                               if date.fromisoformat(r["date"]) <= i <= exp]]
                    if len(win):
                        r["min_close_in_window"] = round(float(win.min()), 4)
                        r["breached"] = bool(float(win.min()) <= r["strike"])
        else:  # leap —— 复盘窗口内没有结局, 只给未实现状态
            r["status"] = "open_unrealized"
            r["dte_left"] = (exp - today).days if exp else None
            r["days_held"] = (today - date.fromisoformat(r["date"])).days
            if r["last_px"] is not None:
                r["itm_now"] = r["last_px"] > r["strike"]
                base = r.get("spot_at_rec")
                r["underlying_ret"] = (round(r["last_px"] / base - 1, 4)
                                       if base else None)
        out.append(r)
    return out


def dict_rows(rows):
    for r in rows:
        yield dict(r)


# ---------------------------------------------------------------- demo
def _round_strike(k: float) -> float:
    """按标的价位取常见行权价档距 (纯函数)。"""
    step = 1.0 if k < 50 else (2.5 if k < 200 else 5.0)
    return round(k / step) * step


def _strike_for_delta(spot, sigma, T, target, rate):
    """二分找 |delta|≈target 的 put 行权价。

    用 scanner 自己的 bs_delta, 不重写 —— 平行实现会漏掉所有你不知道自己
    依赖的东西 (这个教训在 sec-filing-downloader 上刚吃过一次)。
    """
    lo, hi = spot * 0.30, spot * 0.999
    for _ in range(60):
        mid = (lo + hi) / 2
        if abs(sc.bs_delta(spot, mid, T, rate, sigma, False)) > target:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2


def generate_demo(out_path: Path, start="2025-06-01", end="2026-09-18",
                  every_days=21, seed=7) -> list[dict]:
    """造一份 MOCK 流水账 —— 只为了看统计报表长什么样, 不是业绩估计。

    用**真实日线** + scanner 自己的 bs_delta/bs_price 选行权价与定价, 所以
    结算结果是真实市场走出来的; 但入场规则只是对扫描器逻辑的粗略近似, 且带
    前视偏差 (见 MOCK_CAVEATS)。每行打 source="mock", summarize() 见到就会
    无条件把整块免责声明打在报表顶部。

    **不写进真实流水账**: 调用方必须给一个不同于 sc.JOURNAL 的路径, main()
    里有硬拦。mock 行一旦混进 data/recommendations.jsonl, 以后每份复盘都得
    先分辨哪些是真的 —— 而 source 字段是唯一的区分手段, 太脆。
    """
    import math
    import numpy as np
    S, TICK = sc.load_config()
    uni = {k: v for k, v in TICK.items() if v["value_zone"] and v["options"]}
    px = yf.download(sorted(uni), start=start, end="2026-09-20", progress=False,
                     auto_adjust=False, group_by="ticker", threads=True)
    d_start, d_end = date.fromisoformat(start), date.fromisoformat(end)
    rows = []
    for sym, cfg in uni.items():
        try:
            c = px[sym]["Close"].dropna()
            c.index = [i.date() for i in c.index]
        except (KeyError, TypeError):
            continue
        zlo, zhi = cfg["value_zone"]
        idx = [d for d in c.index if d_start <= d <= d_end]
        ret = np.log(c / c.shift(1))
        for i in range(0, len(idx), every_days):
            d0 = idx[i]
            spot = float(c[d0])
            # 近似真扫描器的 zone 闸: 带内或带上沿 near_zone_pct 以内才出 CSP
            if spot > zhi * (1 + S["near_zone_pct"] / 100):
                continue
            win = ret[[x for x in ret.index if x <= d0]][-60:]
            if len(win) < 30:
                continue
            sigma = float(win.std() * math.sqrt(252))
            if not (0.05 < sigma < 3):
                continue
            dte = 21
            T = dte / 365
            k = _round_strike(_strike_for_delta(
                spot, sigma, T, S["csp_delta_target"], sc.RATE))
            if k > zhi:                       # 行权价 <= 接货带上沿 (硬约束)
                k = _round_strike(min(k, zhi))
            if k <= 0:
                continue
            mid = round(sc.bs_price(spot, k, T, sc.RATE, sigma, False), 2)
            ann = sc.csp_annualized(mid, k, dte)
            # 与真扫描器同一道薄权利金闸
            if mid < S["csp_min_mid"] or ann < S["csp_min_annualized"]:
                continue
            rows.append({
                "date": d0.isoformat(), "mode": "close", "symbol": sym,
                "kind": "csp", "action": "SELL_PUT",
                "exp": (d0 + timedelta(days=dte)).isoformat(),
                "strike": float(k), "mid": mid,
                "delta": round(abs(sc.bs_delta(spot, k, T, sc.RATE, sigma, False)), 3),
                "dte": dte, "iv": round(sigma, 4), "spot_at_rec": round(spot, 2),
                "annualized_pct": round(ann, 1),
                "cushion_pct": round((spot - k) / spot * 100, 2),
                "breakeven": round(k - mid, 2), "panic_mode": False,
                "zone": [zlo, zhi], "zone_asof": cfg["zone_asof"],
                "high_beta": cfg["high_beta"], "ticker_state": "MOCK",
                "stage": "NORMAL", "source": "mock", "run_type": "auto",
                "notes": []})
        for i in range(0, len(idx), every_days * 6):        # LEAP 稀疏得多
            d0 = idx[i]
            spot = float(c[d0])
            win = ret[[x for x in ret.index if x <= d0]][-120:]
            if len(win) < 60:
                continue
            sigma = float(win.std() * math.sqrt(252))
            if not (0.05 < sigma < 3):
                continue
            T = 500 / 365
            k = _round_strike(_strike_for_delta(spot, sigma, T, 0.80, sc.RATE))
            rows.append({
                "date": d0.isoformat(), "mode": "close", "symbol": sym,
                "kind": "leap", "action": "BUY_CALL",
                "exp": (d0 + timedelta(days=500)).isoformat(),
                "strike": float(k),
                "mid": round(sc.bs_price(spot, k, T, sc.RATE, sigma, False)
                             + spot - k, 2),
                "delta": 0.80, "iv": round(sigma, 4),
                "spot_at_rec": round(spot, 2), "zone": [zlo, zhi],
                "high_beta": cfg["high_beta"], "ticker_state": "MOCK",
                "stage": "NORMAL", "source": "mock", "run_type": "auto",
                "notes": []})
    out_path.parent.mkdir(exist_ok=True)
    out_path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
        encoding="utf-8")
    return rows


# ---------------------------------------------------------------- 汇总
def _dw(t: str) -> int:
    """显示宽度: CJK 全角算 2 —— 中文表头与 ASCII 数据混排时用 len() 会错位。"""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in str(t))


def _pad(t, w: int, right=False) -> str:
    """按显示宽度补空格。"""
    t = str(t)
    gap = " " * max(0, w - _dw(t))
    return (gap + t) if right else (t + gap)


def _table_text(hdr, rows) -> list[str]:
    """(表头规格, 单元格矩阵) -> 纯文本表。列间留一格 (右对齐数字列会与紧随
    其后的中文列贴死, 实测 "+18.7%✓ 越过平衡")。"""
    if not rows:
        return []
    out = ["  " + " ".join(_pad(h, w, r) for h, w, r in hdr),
           "  " + "-" * (sum(w for _, w, _ in hdr) + len(hdr) - 1)]
    for cells in rows:
        out.append("  " + " ".join(_pad(c, w, rt)
                                   for c, (_, w, rt) in zip(cells, hdr)))
    return out


def _table_md(hdr, rows) -> list[str]:
    """同一份 (表头规格, 单元格矩阵) -> markdown 表。数值列右对齐 (--:)。"""
    if not rows:
        return []
    out = ["| " + " | ".join(h for h, _, _ in hdr) + " |",
           "|" + "|".join("--:" if r else "---" for _, _, r in hdr) + "|"]
    for cells in rows:
        out.append("| " + " | ".join(str(c) for c in cells) + " |")
    return out


def _num(v, fmt="{:.2f}"):
    """None -> — (不补 0、不留空: 缺数据和数据为零是两回事)。"""
    return fmt.format(v) if v is not None else "—"


# 表定义: (表头规格, 取单元格的函数)。**文本与 markdown 共用同一份** ——
# 两处各写一遍列定义就会漂移, 这是 compute_stats 同源化的同一条理由。
LEAP_HDR = [("标的", 6, False), ("入手", 11, False), ("到期", 11, False),
            ("行权价", 8, True), ("入手价", 8, True), ("权利金", 8, True),
            ("盈亏平衡", 9, True), ("BE%入手", 8, True), ("最新价", 8, True),
            ("正股涨跌", 9, True), ("状态", 12, False), ("旗标", 16, False),
            ("剩余", 7, True)]

# 开仓门槛 (与 watchlist.toml [settings] 的 leap_* 同源; 到盈亏平衡点那条
# 是 moomoo 筛选器的口径, 扫描器的 passes() 里**没有**这一项)。
# 复盘要能看出"这张票当初是不是踩线发的" —— 扫描器在没有合约全过滤时会
# 回落到 clean or rows 并只加一条 note, 而那条 note 没进流水账的表格。
LEAP_GATES = {"oi": 500, "extrinsic_pct": 40.0, "be_pct": 0.12,
              "spread_pct": 5.0}


def leap_flags(r: dict) -> str:
    """开仓时踩了哪些门槛 -> 短标记串 (空 = 干净)。"""
    f = []
    oi = r.get("oi")
    if oi is not None and oi < LEAP_GATES["oi"]:
        f.append(f"OI{oi}")
    ex = r.get("extrinsic_pct")
    # 指数 2026-09-28 起不拿外在价值做门 (todo.md #4), 超了不算踩线
    if ex is not None and ex > LEAP_GATES["extrinsic_pct"] and r.get("ticker_kind") != "index":
        f.append(f"外在{ex:.0f}%")
    be = r.get("be_pct_at_rec")
    if be is not None and be > LEAP_GATES["be_pct"]:
        f.append(f"BE{be:+.0%}")
    sp = r.get("spread_pct")
    if sp is not None and sp > LEAP_GATES["spread_pct"]:
        f.append(f"价差{sp:.1f}%")
    band = r.get("iv_band")
    if band in ("C", "D"):          # 扫描器的 IV 档位 (2026-09-24 起才有)
        f.append(f"IV{band}档")
    return "⚠ " + " ".join(f) if f else "—"

ASSIGNED_HDR = [("标的", 6, False), ("入手", 11, False), ("到期", 11, False),
                ("行权价", 8, True), ("权利金", 8, True), ("盈亏平衡", 9, True),
                ("到期收盘", 9, True), ("落价幅度", 9, True),
                ("持有期最低", 11, True), ("每股结果", 9, True)]


OPEN_CSP_HDR = [("标的", 6, False), ("开仓日期", 11, False), ("到期", 11, False),
                ("剩余", 6, True), ("行权价", 8, True), ("权利金", 8, True),
                ("盈亏平衡", 9, True), ("最新价", 8, True), ("缓冲", 8, True),
                ("Δ开仓", 7, True), ("Δ当前", 7, True),
                ("持有期最低", 11, True), ("状态", 14, False)]

# 在途空头 put 的管理线。**用 delta 不用缓冲**: 缓冲不含时间与波动率 ——
# 5% 缓冲剩 2 天 ≈ delta 0.05 (没事), 5% 缓冲剩 30 天的高波动票 ≈ delta 0.35
# (该管理)。delta ≈ 到期 ITM 概率, 而剧本入场是 0.10-0.15, 翻到 0.30 就是
# 尺度无关的"明显走反了", 也是通行的 roll 触发线。
# 算不出 delta 时 (缺 IV 且反解不出) 退回缓冲 5%, 状态里标 "?" 说明是降级判据。
DELTA_MANAGE = 0.30
DELTA_WATCH = 0.20
CUSHION_FALLBACK = 0.05


def open_csp_cells(openc: list[dict]) -> list[list[str]]:
    """在途 CSP 明细 (纯函数)。

    此前这些只汇总成一行"当前已在行权价下方 N 笔" —— 看不到是哪几笔、离到期
    还有多久、离行权价还有多远。而在途空头 put 真正要盯的就是**缓冲**
    (现价还要跌多少才碰行权价): delta 与年化都是开仓那一刻的事, 开完就不再变,
    缓冲是每天都在动的那个。

    按缓冲升序 = 最危险的排最前 (与 LEAP/被行权表同一条截断策略: 排序决定
    截断时留下谁)。"曾破位"与"当前已破"分开 —— 中途探过行权价又拉回来的,
    和现在正压在下面的, 是两种处境。
    """
    def _rank(r):
        """最该管的排最前: 有 delta 用 delta 降序, 没有退回缓冲升序。"""
        dn = r.get("delta_now")
        if dn is not None:
            return (0, -dn)
        c = r.get("cushion_now")
        return (1, c) if c is not None else (2, 0.0)

    out = []
    for r in sorted(openc, key=lambda x: (_rank(x), x.get("symbol") or "",
                                          x.get("date") or "")):
        k, mid, last = r.get("strike"), r.get("mid"), r.get("last_px")
        be = r.get("breakeven")
        if be is None and k is not None:
            be = k - (mid or 0)
        c, dn = r.get("cushion_now"), r.get("delta_now")
        if last is None:
            st = "无价格"
        elif r.get("itm_now"):
            st = "⚠ 已破行权价"
        elif dn is not None and dn >= DELTA_MANAGE:
            st = f"⚠ Δ{dn:.2f} 该管理"
        elif dn is not None and dn >= DELTA_WATCH:
            st = f"注意 Δ{dn:.2f}"
        elif dn is None and c is not None and c < CUSHION_FALLBACK:
            st = "接近 (<5%)?"          # ? = 算不出 delta, 用缓冲降级判的
        elif r.get("breached"):
            st = "曾破位"
        else:
            st = "安全"
        out.append([
            r.get("symbol") or "—", r.get("date") or "—", r.get("exp") or "—",
            f"{r['dte_left']}天" if r.get("dte_left") is not None else "—",
            _num(k, "{:g}"), _num(mid), _num(be), _num(last),
            _num(c, "{:+.1%}"), _num(r.get("delta"), "{:.2f}"),
            _num(dn, "{:.2f}"), _num(r.get("min_close_so_far")), st])
    return out


def leap_cells(leap: list[dict]) -> list[list[str]]:
    """LEAP 明细的单元格矩阵 (纯函数)。

    **ITM 不等于赚钱**: 多头 call 的盈亏平衡是 行权价 + 权利金, 不是行权价。
    深度 ITM 的 LEAP 权利金本来就厚, 现价越过行权价只说明有内在价值。状态列
    分三档就是为了把这两件事分开。
    """
    # 排序 = 截断策略。按标的字母序排, 一截断就随机丢掉需要注意的那几张;
    # 按"离回本还差多远"排, 留下的永远是最该看的 (✗ OTM 最前, 越过平衡最后)。
    def _rank(r):
        k, mid, last = r.get("strike"), r.get("mid"), r.get("last_px")
        be = (k + mid) if (k is not None and mid is not None) else None
        if last is None:
            return (0, 0)                       # 无价格: 排最前, 它是数据问题
        if be is not None and last > be:
            return (2, -(last / be - 1))        # 越过平衡: 最后, 超得越多越后
        if r.get("itm_now"):
            return (1, -(last / k - 1) if k else 0)
        return (0, (last / k - 1) if k else 0)  # OTM: 最前, 越深越前

    out = []
    for r in sorted(leap, key=lambda x: (_rank(x), x["symbol"], x["date"])):
        k, mid, last = r.get("strike"), r.get("mid"), r.get("last_px")
        be = (k + mid) if (k is not None and mid is not None) else None
        ret = r.get("underlying_ret")
        if last is None:
            st = "无价格"
        elif be is not None and last > be:
            st = "✓ 越过平衡"
        elif r.get("itm_now"):
            st = "ITM 未回本"
        else:
            st = "✗ OTM"
        out.append([
            r["symbol"], r["date"], r.get("exp") or "—",
            _num(k, "{:g}"), _num(r.get("spot_at_rec")), _num(mid), _num(be),
            _num(r.get("be_pct_at_rec"), "{:+.1%}"),
            _num(last), _num(ret, "{:+.1%}"), st, leap_flags(r),
            f"{r['dte_left']}天" if r.get("dte_left") is not None else "—"])
    return out


def assigned_cells(done: list[dict]) -> list[list[str]]:
    """被行权的 CSP 明细 (纯函数)。

    **这是这套剧本里真正要复盘的部分。** 作废的单子没什么可看的 —— 权利金全收,
    按设计发生。被行权的才带信息: 落价幅度说明是擦边还是砸穿, 持有期最低价说明
    路径有多难受 (到期擦边被行权和中途暴跌 30% 是两种完全不同的经历, 汇总里的
    一个计数把它们抹平了)。

    每股结果为正 = 被行权但仍不亏 (到期收盘仍在盈亏平衡之上), 那是预期内的
    接货, 不是失败。
    """
    rows = [r for r in done if r.get("status") == "assigned"]
    out = []
    for r in sorted(rows, key=lambda x: (x.get("pnl_per_share") or 0)):
        k, mid = r.get("strike"), r.get("mid")
        be = r.get("breakeven")
        if be is None and k is not None:
            be = k - (mid or 0)
        close = r.get("settle_close")
        drop = (close / k - 1) if (close is not None and k) else None
        out.append([
            r["symbol"], r["date"], r.get("exp") or "—",
            _num(k, "{:g}"), _num(mid), _num(be), _num(close),
            _num(drop, "{:+.1%}"), _num(r.get("min_close_in_window")),
            _num(r.get("pnl_per_share"), "{:+.2f}")])
    return out


# 单表行数上限。理由是 Gmail: 超过 102,400 字节的正文会被截成
# "[Message clipped] View entire message" —— 而 scanner.md_to_email_html 为了
# 手机可读把每张表渲染两遍 (宽 <table> + 窄屏卡片), 实测每行约 2.2KB。
# LEAP 仓位 450-1100 DTE 不到期, 只增不减: 按每周 1-2 张估, 半年就 ~36 张、
# HTML ~110KB, 邮件必被截断, 而截掉的正好是排在最后的部分。
# 截断发生在渲染层不如发生在这里 —— 这里至少能按优先级留下该看的那些,
# 并明说省了多少笔。
MAX_TABLE_ROWS = 20


def _capped(cells, limit=MAX_TABLE_ROWS):
    """-> (要显示的行, 被省略的条数)。"""
    if limit is None or len(cells) <= limit:
        return cells, 0
    return cells[:limit], len(cells) - limit


def open_csp_table(openc: list[dict], limit=MAX_TABLE_ROWS) -> list[str]:
    """在途 CSP 明细 (纯文本)。"""
    cells, more = _capped(open_csp_cells(openc), limit)
    out = _table_text(OPEN_CSP_HDR, cells)
    if more:
        out.append(f"  (另有 {more} 笔缓冲更厚的未列出)")
    return out


def leap_table(leap: list[dict], limit=MAX_TABLE_ROWS) -> list[str]:
    """LEAP 逐笔明细 (纯文本)。聚合数读不出该动哪一张。"""
    cells, more = _capped(leap_cells(leap), limit)
    out = _table_text(LEAP_HDR, cells)
    if more:
        out.append(f"  (另有 {more} 笔已越过盈亏平衡, 未列出 —— 完整列表见 "
                   f"reports/review-*.md 或 --json)")
    return out


def assigned_table(done: list[dict], limit=MAX_TABLE_ROWS) -> list[str]:
    """被行权 CSP 明细 (纯文本)。"""
    cells, more = _capped(assigned_cells(done), limit)
    out = _table_text(ASSIGNED_HDR, cells)
    if more:
        out.append(f"  (另有 {more} 笔结果更好的未列出)")
    return out


def delta_baseline(done: list[dict]) -> dict | None:
    """卖方作废率 vs delta 隐含的理论作废率 (纯函数) -> dict|None。

    **为什么必须有这条**: put 的 |delta| 近似它到期 ITM 的概率, 所以卖 0.12
    delta 就"本该"有约 88% 作废。不给基准线, 一个 95% 的作废率会被读成
    "系统很准", 而它可能只是按定义就该这么高 —— 甚至可能低于应有水平还被
    当成好消息。要看的是**超出基准多少**, 以及样本够不够撑住那个差。

    一起给 sigma: 二项标准误 sqrt(p(1-p)/n)。mock 实测 n=39 时 se≈5.2pp,
    +7.1pp 的超额只有 1.4σ —— 看起来很像 edge, 统计上还什么都不是。
    """
    dl = [abs(r["delta"]) for r in done if r.get("delta") is not None]
    if not dl or not done:
        return None
    n = len(done)
    exp_otm = sum(1 - d for d in dl) / len(dl)
    real = sum(1 for r in done if r.get("status") == "expired_otm") / n
    se = (exp_otm * (1 - exp_otm) / n) ** 0.5
    return {"n": n, "avg_delta": sum(dl) / len(dl), "expected_otm": exp_otm,
            "realized_otm": real, "excess": real - exp_otm, "se": se,
            "sigma": (real - exp_otm) / se if se > 0 else 0.0,
            "n_for_half_se": n * 4}



BAND_ORDER = ("A", "B", "C", "D")
BAND_MATURE_DAYS = 182      # todo.md #3 的关闭条件: 各档都有满 6 个月的样本


def leap_band_rows(leap: list[dict]) -> list[tuple]:
    """LEAP 按**开仓时**的 IV 档位分组 (纯函数) -> 行列表, 没有任何档位记录时为空。

    这是 todo.md #3 阈值校准的前向验证: 档位 2026-09-24 起才写进流水账, 之前的
    行归到"未记录"。行 = (档位, 笔数, 满 6 个月, 当前 ITM, 越过盈亏平衡,
    正股涨跌中位 | None, 平均比值 | None)。LEAP 不计胜率, 这里只摆未实现状态,
    比的是各档之间的差异, 不是绝对输赢。"""
    if not any(r.get("iv_band") for r in leap):
        return []
    groups: dict[str, list[dict]] = {}
    for r in leap:
        groups.setdefault(r.get("iv_band") or "未记录", []).append(r)
    out = []
    for band in [*BAND_ORDER, "未记录"]:
        g = groups.get(band)
        if not g:
            continue
        rets = [r["underlying_ret"] for r in g if r.get("underlying_ret") is not None]
        ratios = [r["iv_ratio"] for r in g if r.get("iv_ratio") is not None]
        out.append((
            band, len(g),
            sum(1 for r in g if (r.get("days_held") or 0) >= BAND_MATURE_DAYS),
            sum(1 for r in g if r.get("itm_now")),
            sum(1 for r in g if r.get("last_px") is not None and r.get("strike") is not None
                and r.get("mid") is not None and r["last_px"] > r["strike"] + r["mid"]),
            float(pd.Series(rets).median()) if rets else None,
            sum(ratios) / len(ratios) if ratios else None))
    return out


BAND_NOTE = ("持有期长短不一、每档样本少时别下结论 —— 校准要等各档都有满 6 个月的样本 "
             "(todo.md #3); C 档 2026-09-25 起照出深度实值, D 档不出 LEAP")


def compute_stats(res: list[dict]) -> dict:
    """所有口径**只在这里算一次** -> dict。文本与 markdown 两个渲染器共用。

    让两个渲染器各自算一遍 = 必然漂移: 改了一处忘另一处, 两份报表给出不同的
    胜率, 而且没人会同时看两份所以不会被发现。仓库 lesson 里记过同型问题
    (同源文案会同步扩散错误)。这里把"算"和"排版"彻底分开。
    """
    csp = [r for r in res if r["kind"] == "csp"]
    leap = [r for r in res if r["kind"] == "leap"]
    done = [r for r in csp if r["status"] in ("expired_otm", "assigned")]
    openc = [r for r in csp if r["status"] == "open"]
    bad = [r for r in csp if r["status"] == "unresolved_no_price"]
    src, rt = {}, {}
    for r in res:
        src[r.get("source", "?")] = src.get(r.get("source", "?"), 0) + 1
        rt[r.get("run_type") or "auto"] = rt.get(r.get("run_type") or "auto", 0) + 1

    st = {"n": len(res), "csp": csp, "leap": leap, "done": done, "open": openc,
          "bad": bad, "src": src, "run_type": rt,
          "has_mock": any(r.get("source") == "mock" for r in res),
          "baseline": delta_baseline(done) if done else None}

    if done:
        st["otm"] = sum(1 for r in done if r["status"] == "expired_otm")
        st["above_be"] = sum(1 for r in done if r.get("above_breakeven"))
        st["breached"] = sum(1 for r in done if r.get("breached"))
        pnl = [r["pnl_per_share"] for r in done if r.get("pnl_per_share") is not None]
        st["pnl_sum"] = sum(pnl) if pnl else None
        st["pnl_avg"] = (sum(pnl) / len(pnl)) if pnl else None
        pairs = [(r["pnl_per_share"] / r["strike"], r.get("dte") or 21)
                 for r in done
                 if r.get("pnl_per_share") is not None and r.get("strike")]
        if pairs:
            roc = [x for x, _ in pairs]
            avg_d = sum(d for _, d in pairs) / len(pairs)
            st["roc_sum"] = sum(roc)
            st["roc_avg"] = sum(roc) / len(roc)
            st["roc_days"] = avg_d
            st["roc_ann"] = (sum(roc) / len(roc)) * 365 / avg_d
    if openc:
        st["open_itm"] = sum(1 for r in openc if r.get("itm_now"))
    if leap:
        st["leap_itm"] = sum(1 for r in leap if r.get("itm_now"))
        # 多头 call 的盈亏平衡是 行权价 + 权利金。只报 ITM 会系统性高估这条腿:
        # 深 ITM 的 LEAP 权利金本来就厚, 有内在价值 != 回本
        st["leap_be"] = sum(
            1 for r in leap
            if r.get("last_px") is not None and r.get("strike") is not None
            and r.get("mid") is not None and r["last_px"] > r["strike"] + r["mid"])
        rets = [r["underlying_ret"] for r in leap
                if r.get("underlying_ret") is not None]
        if rets:
            st["leap_ret_med"] = float(pd.Series(rets).median())
            st["leap_ret_avg"] = sum(rets) / len(rets)
            st["leap_ret_up"] = sum(1 for x in rets if x > 0)
            st["leap_ret_n"] = len(rets)
        st["leap_by_band"] = leap_band_rows(leap)
    st["assigned_cells"] = assigned_cells(done)
    by = {}
    for r in done:
        by.setdefault(r["symbol"], []).append(r)
    st["by_symbol"] = [
        (sym, sum(1 for r in g if r["status"] == "expired_otm"), len(g),
         sum(r.get("pnl_per_share") or 0 for r in g))
        for sym, g in sorted(by.items(), key=lambda kv: -len(kv[1]))]
    return st


def _src_line(st) -> str:
    return ("来源: " + " / ".join(f"{k} {v}" for k, v in sorted(st["src"].items()))
            + ("   (backfill 缺 zone/stage/现价, 数据质量低于 scan)"
               if st["src"].get("backfill") else ""))


def _rt_line(st):
    if not st["run_type"].get("manual"):
        return None
    return ("运行类型: "
            + " / ".join(f"{k} {v}" for k, v in sorted(st["run_type"].items()))
            + "   ⚠️ manual 来自手工跑, 时点与标的是人挑的, 采样非等间隔 ——"
              " 胜率里含选择性偏差, 量大时用 --exclude-manual 对照")


def _sigma_verdict(bl) -> str:
    return ("—— 在噪声范围内, **还不能说系统有 edge**"
            if abs(bl["sigma"]) < 2 else "—— 超出 2σ, 值得继续观察")


def summarize(res: list[dict]) -> str:
    """纯文本报表 (终端用)。数字全部来自 compute_stats, 这里只排版。"""
    st = compute_stats(res)
    done, openc, leap = st["done"], st["open"], st["leap"]
    L = []
    if st["has_mock"]:
        L.append("=" * 68)
        L += MOCK_CAVEATS
    L.append("=" * 68)
    L.append(f"推荐复盘  共 {st['n']} 条 (CSP {len(st['csp'])} / LEAP {len(leap)})")
    L.append(_src_line(st))
    if _rt_line(st):
        L.append(_rt_line(st))
    L.append("=" * 68)
    L.append("")
    L.append(f"【CSP】已结算 {len(done)} / 未到期 {len(openc)}"
             + (f" / 无价格无法结算 {len(st['bad'])}" if st["bad"] else ""))
    if done:
        n = len(done)
        L.append(f"  ① 作废率 (到期 > 行权价, 权利金全收): "
                 f"{st['otm']}/{n} = {st['otm'] / n:.0%}")
        L.append(f"  ② 越过盈亏平衡率 (到期 > 行权价 − 权利金): "
                 f"{st['above_be']}/{n} = {st['above_be'] / n:.0%}")
        L.append("     —— ② 比 ① 高的部分 = 被行权但仍不亏的单子; 这套剧本的"
                 "行权价压在愿意接货的价值区里, 接货是预期内结果不是失败")
        L.append(f"  持有期内曾跌破行权价: {st['breached']}/{n} = "
                 f"{st['breached'] / n:.0%}  (曾破位 ≠ 到期被行权)")
        bl = st["baseline"]
        if bl:
            L.append(f"  ★ delta 基准: 均 delta {bl['avg_delta']:.3f} → 理论作废率 "
                     f"{bl['expected_otm']:.0%}; 实际 {bl['realized_otm']:.0%}, "
                     f"差 {bl['excess']:+.1%}")
            L.append(f"    n={bl['n']}, 标准误 {bl['se']:.1%} → {abs(bl['sigma']):.1f}σ "
                     + _sigma_verdict(bl)
                     + f"; 要把 ±{bl['se'] * 100:.0f}pp 的误差压到一半"
                       f"需要约 {bl['n_for_half_se']} 笔")
            L.append("    (作废率高本身不是本事: delta 越低越容易作废, 代价是"
                     "权利金越薄。真正要看的是下面按抵押金归一的收益率)")
        if st.get("roc_sum") is not None:
            L.append(f"  抵押金回报率 (pnl/行权价, 每笔独立占用): "
                     f"合计 {st['roc_sum']:+.2%} / 单均 {st['roc_avg']:+.3%} / "
                     f"平均持有 {st['roc_days']:.0f} 天")
            L.append(f"    单笔年化当量 ~{st['roc_ann']:+.1%} "
                     "(假设资金连续复用且始终有票可卖 —— 实际有空窗, 别当真实年化)")
        if st.get("pnl_sum") is not None:
            L.append(f"  每股账面合计 {st['pnl_sum']:+.2f} / 单均 {st['pnl_avg']:+.2f} "
                     "(跨标的每股金额**不可加**, 仅供对账; 归一口径看上面一行)")
    else:
        L.append("  (还没有到期的 CSP —— 胜率要等第一批到期后才有意义)")
    if openc:
        L.append(f"  未到期 {len(openc)} 笔, 其中当前已在行权价下方 "
                 f"{st['open_itm']} 笔")
        L.append("")
        L += open_csp_table(openc)
    if st["assigned_cells"]:
        L.append("")
        L.append(f"  被行权明细 ({len(st['assigned_cells'])} 笔) —— "
                 "作废的单子没什么可看, 被行权的才带信息")
        L += assigned_table(done)

    L.append("")
    L.append(f"【LEAP】{len(leap)} 笔 —— **不计入胜率**")
    L.append("  LEAP 是 450-1100 DTE 的多头仓, 复盘窗口内没有结局; 它的胜负取决于")
    L.append("  你何时平仓, 那是持仓决策不是推荐决策。这里只给未实现状态。")
    if leap:
        L.append(f"  当前 ITM: {st['leap_itm']}/{len(leap)}   "
                 f"越过盈亏平衡 (行权价+权利金): {st['leap_be']}/{len(leap)}")
        L.append("    —— " + LEAP_BE_NOTE.replace("**", ""))
        if st.get("leap_ret_n"):
            L.append(f"  正股自推荐日涨跌: 中位 {st['leap_ret_med']:+.1%} / "
                     f"均值 {st['leap_ret_avg']:+.1%} / "
                     f"上涨 {st['leap_ret_up']}/{st['leap_ret_n']}")
        else:
            L.append("  (无法算正股涨跌 —— 回填记录没有推荐日现价)")
        if st.get("leap_by_band"):
            L.append("  按开仓 IV 档位:")
            for b, n, mature, itm, be, med, ratio in st["leap_by_band"]:
                L.append(f"    {b:<4} {n} 笔 (满6个月 {mature})  ITM {itm}  越过盈亏平衡 {be}  "
                         f"正股中位 {_num(med, '{:+.1%}')}  平均比值 {_num(ratio)}")
            L.append("    —— " + BAND_NOTE)
        L.append("")
        L += leap_table(leap)

    if st["by_symbol"]:
        L.append("")
        L.append("【按标的 (仅已结算 CSP)】")
        for sym, o, tot, pnl in st["by_symbol"]:
            L.append(f"  {sym:<6} {o}/{tot} 作废  每股合计 {pnl:+.2f}")
    return "\n".join(L)


def _md_path(md_out: str) -> Path:
    mp = (BASE / "reports" / f"review-{date.today().isoformat()}.md"
          if md_out == "AUTO" else Path(md_out))
    mp.parent.mkdir(exist_ok=True)
    return mp


def summarize_md(res: list[dict], title="推荐复盘", extra: list[str] | None = None) -> str:
    """Markdown 报表。数字与 summarize() 同源 (compute_stats), 这里只排版。

    为什么值得单出一份 md: 扫描器本身的日报就是 markdown (邮件推送 + 手机阅读),
    这份复盘同一条路就能发出去; 而且明细表在 md 下是真表格, GitHub/邮件客户端
    /预览器都能渲染, 不依赖等宽字体 —— 纯文本那版在手机上一定会折行错位。
    """
    st = compute_stats(res)
    done, openc, leap = st["done"], st["open"], st["leap"]
    M = [f"# {title}", ""]
    if st["has_mock"]:
        # 免责声明在 md 里用引用块 —— 视觉上和数字分开, 但仍在同一份文件里,
        # 截图也带得走 (这是 MOCK_CAVEATS 绑在数据上的同一条理由)
        M += ["> " + line.strip() for line in MOCK_CAVEATS]
        M.append("")
    M.append(f"共 **{st['n']}** 条（CSP {len(st['csp'])} / LEAP {len(leap)}）。"
             + _src_line(st))
    if _rt_line(st):
        M += ["", _rt_line(st)]
    M += ["", "## CSP", "",
          f"已结算 **{len(done)}** / 未到期 {len(openc)}"
          + (f" / 无价格无法结算 {len(st['bad'])}" if st["bad"] else "")]
    if done:
        n = len(done)
        M += ["", "| 口径 | 值 | 说明 |", "|---|---|---|",
              f"| ① 作废率 | **{st['otm']}/{n} = {st['otm'] / n:.0%}** "
              f"| 到期 > 行权价, 权利金全收 |",
              f"| ② 越过盈亏平衡率 | **{st['above_be']}/{n} = "
              f"{st['above_be'] / n:.0%}** | 到期 > 行权价 − 权利金 |",
              f"| 持有期内曾跌破行权价 | {st['breached']}/{n} = "
              f"{st['breached'] / n:.0%} | 曾破位 ≠ 到期被行权 |", ""]
        M.append("② 比 ① 高的部分 = 被行权但仍不亏的单子。这套剧本的行权价压在"
                 "愿意接货的价值区里，**接货是预期内结果不是失败**。")
        bl = st["baseline"]
        if bl:
            M += ["", "### ★ delta 基准线", "",
                  f"均 delta {bl['avg_delta']:.3f} → 理论作废率 "
                  f"**{bl['expected_otm']:.0%}**；实际 **{bl['realized_otm']:.0%}**，"
                  f"差 **{bl['excess']:+.1%}**。",
                  "",
                  f"n={bl['n']}，标准误 {bl['se']:.1%} → **{abs(bl['sigma']):.1f}σ** "
                  + _sigma_verdict(bl)
                  + f"。要把 ±{bl['se'] * 100:.0f}pp 的误差压到一半需要约 "
                    f"**{bl['n_for_half_se']}** 笔。",
                  "",
                  "> 作废率高本身不是本事：delta 越低越容易作废，代价是权利金越薄。"
                  "真正要看的是下面按抵押金归一的收益率。"]
        if st.get("roc_sum") is not None:
            M += ["", "### 抵押金回报率", "",
                  f"`pnl / 行权价`（每笔独立占用）：合计 **{st['roc_sum']:+.2%}** / "
                  f"单均 **{st['roc_avg']:+.3%}** / 平均持有 {st['roc_days']:.0f} 天。",
                  "",
                  f"单笔年化当量 ~**{st['roc_ann']:+.1%}** —— 假设资金连续复用且"
                  "始终有票可卖，实际有空窗，别当真实年化。"]
        if st.get("pnl_sum") is not None:
            M += ["", f"每股账面合计 {st['pnl_sum']:+.2f} / 单均 "
                      f"{st['pnl_avg']:+.2f}（跨标的每股金额**不可加**，仅供对账）。"]
    else:
        M += ["", "**还没有到期的 CSP —— 胜率要等第一批到期后才有意义。**"]
    if openc:
        M += ["", f"### 在途 {len(openc)} 笔", "",
              f"当前已在行权价下方 **{st['open_itm']}** 笔。按**当前 delta** 降序 "
              f"—— 最该管的排最前。管理线 Δ≥{DELTA_MANAGE:.2f}（≈到期 ITM 概率；"
              f"剧本入场是 0.10-0.15，翻到 {DELTA_MANAGE:.2f} 就是明显走反了，"
              "也是通行的 roll 触发线），关注线 "
              f"Δ≥{DELTA_WATCH:.2f}。", "",
              "> Δ当前是**模型值**：σ 取流水账里的合约 IV，回填行则由开仓 delta "
              "反解（缓冲%还原开仓现价）。**假设 IV 不变** —— 空头 put 走反时 IV "
              "通常上行，所以这个 delta 偏低、触发偏晚。算不出 delta 的行退回"
              "缓冲 5%，状态带 `?` 标注。", ""]
        _c, _more = _capped(open_csp_cells(openc))
        M += _table_md(OPEN_CSP_HDR, _c)
        if _more:
            M += ["", f"另有 **{_more}** 笔缓冲更厚的未列出。"]
    if st["assigned_cells"]:
        M += ["", f"### 被行权明细（{len(st['assigned_cells'])} 笔）", "",
              "作废的单子没什么可看 —— 权利金全收，按设计发生。**被行权的才带"
              "信息**：落价幅度说明是擦边还是砸穿，持有期最低价说明路径有多难受"
              "（到期擦边被行权，和中途暴跌 30% 再拉回来，是两种完全不同的经历，"
              "而汇总里的一个计数把它们抹平了）。每股结果为正 = 被行权但仍不亏。",
              ""]
        _c, _more = _capped(assigned_cells(done))
        M += _table_md(ASSIGNED_HDR, _c)
        if _more:
            M += ["", f"另有 **{_more}** 笔结果更好的未列出。"]

    M += ["", "## LEAP", "",
          f"**{len(leap)} 笔 —— 不计入胜率。** LEAP 是 450-1100 DTE 的多头仓，"
          "复盘窗口内没有结局；胜负取决于何时平仓，那是持仓决策不是推荐决策。"]
    if leap:
        M += ["",
              f"当前 ITM **{st['leap_itm']}/{len(leap)}**，"
              f"越过盈亏平衡（行权价+权利金）**{st['leap_be']}/{len(leap)}**。",
              "",
              "> " + LEAP_BE_NOTE]
        if st.get("leap_ret_n"):
            M += ["", f"正股自推荐日涨跌：中位 {st['leap_ret_med']:+.1%} / "
                      f"均值 {st['leap_ret_avg']:+.1%} / "
                      f"上涨 {st['leap_ret_up']}/{st['leap_ret_n']}。"]
        if st.get("leap_by_band"):
            M += ["", "按开仓 IV 档位：", "",
                  "| 档位 | 笔数 | 满 6 个月 | 当前 ITM | 越过盈亏平衡 | 正股涨跌中位 | 平均比值 |",
                  "|---|--:|--:|--:|--:|--:|--:|"]
            for b, n, mature, itm, be, med, ratio in st["leap_by_band"]:
                M.append(f"| {b} | {n} | {mature} | {itm} | {be} | {_num(med, '{:+.1%}')} | {_num(ratio)} |")
            M += ["", "> " + BAND_NOTE]
        M.append("")
        _c, _more = _capped(leap_cells(leap))
        M += _table_md(LEAP_HDR, _c)
        if _more:
            M += ["", f"另有 **{_more}** 笔已越过盈亏平衡，未列出 —— "
                      "邮件正文有 Gmail 的 100KB 截断限制，完整列表见 "
                      "`reports/review-*.md` 或 `--json`。"]

    if st["by_symbol"]:
        M += ["", "## 按标的（仅已结算 CSP）", "",
              "| 标的 | 作废 | 每股合计 |", "|---|---|--:|"]
        for sym, o, tot, pnl in st["by_symbol"]:
            M.append(f"| {sym} | {o}/{tot} | {pnl:+.2f} |")
    if extra:
        M += [""] + extra
    M += ["", "---", "", "分析工具输出，不构成投资建议。"]
    return "\n".join(M)


def optflow_section(today: date | None = None) -> list[str]:
    """月度复盘的期权异动段: 读 data/optflow_history.csv, 拉相关标的日线算
    放量后的波动。没文件 / 取数失败都返回能读的一段, 不让整份复盘失败。"""
    import optflow
    settings = dict(sc.SETTINGS_DEFAULTS)
    try:
        settings, _t = sc.load_config()
    except Exception:
        pass
    path = sc.OPTFLOW_HISTORY
    if not path.exists():
        return optflow.review_md(optflow.review_stats(None, {}, settings), settings)
    df = pd.read_csv(path)
    closes = {}
    if not df.empty:
        today = today or datetime.now(sc.ET).date()
        start = date.fromisoformat(df["date"].min()) - timedelta(days=60)
        try:
            closes = _closes(set(df["symbol"]), start, today + timedelta(days=1))
        except Exception as e:      # noqa: BLE001 — 只影响波动那两列
            print(f"optflow 复盘: 日线取不到 ({type(e).__name__}), 波动列留空")
    st = optflow.review_stats(df, closes, settings, holidays=sc.NYSE_HOLIDAYS)
    return optflow.review_md(st, settings)


def main() -> int:
    ap = argparse.ArgumentParser(description="推荐复盘 / 胜率")
    ap.add_argument("--backfill", action="store_true",
                    help="先从 reports/*-close*.md 反解历史推荐写入流水账")
    ap.add_argument("--reports", default=str(BASE / "reports"))
    ap.add_argument("--journal", default=None, help="流水账路径 (默认 data/recommendations.jsonl)")
    ap.add_argument("--symbol", help="只看某标的 (逗号分隔)")
    ap.add_argument("--exclude-manual", action="store_true",
                    help="只看自动跑的推荐 (剔除 --force/--tickers 手工跑的采样偏差)")
    ap.add_argument("--json", dest="json_out", help="结算明细另存为 JSON")
    ap.add_argument("--md", dest="md_out", nargs="?", const="AUTO",
                    help="输出 markdown 报表 (给路径, 或不给参数则写 "
                         "reports/review-<日期>.md)。表格在 md 下是真表格, "
                         "手机与邮件客户端不会错位")
    ap.add_argument("--demo", action="store_true",
                    help="造 MOCK 数据看报表长什么样 (写 data/demo_journal.jsonl, "
                         "**不碰**真实流水账; 报表顶部会打死免责声明)")
    ap.add_argument("--no-optflow", action="store_true",
                    help="markdown 报表里不加期权异动复盘段 (data/optflow_history.csv)")
    a = ap.parse_args()
    path = Path(a.journal) if a.journal else sc.JOURNAL
    # 期权异动段和推荐流水账无关: 流水账为空也要出 (只在 --md 时算, 要拉日线)
    of_lines = (optflow_section() if a.md_out and not a.demo and not a.no_optflow
                else [])

    if a.demo:
        # 硬拦: mock 行一旦混进真实流水账, source 字段就是唯一的区分手段 —— 太脆。
        # 没给 --journal 就落到 demo 专用文件; 显式指向真账本则直接拒绝。
        if a.journal is None:
            path = DEMO_JOURNAL
        elif path.resolve() == sc.JOURNAL.resolve():
            print(f"拒绝: --demo 不能写进真实流水账 {sc.JOURNAL}"
                  f"\n  (要看 mock 就用默认路径 {DEMO_JOURNAL.name}, "
                  "或 --journal 指到别处)")
            return 2
        rows = generate_demo(path)
        print(f"MOCK: 生成 {len(rows)} 条 "
              f"(CSP {sum(1 for r in rows if r['kind'] == 'csp')} / "
              f"LEAP {sum(1 for r in rows if r['kind'] == 'leap')}) -> {path}")
        print("  这份数据不是业绩估计 —— 报表顶部有完整免责声明\n")

    if a.backfill:
        rd = Path(a.reports)
        rows = backfill_rows(rd)
        n = sc.append_journal(rows, path)
        print(f"回填: 从 {rd} 扫到 {len(rows)} 条, 新写入 {n} 条 "
              f"(重复的已按 date|symbol|kind|exp|strike 跳过)")
        if not rows:
            print("  —— 没扫到票据行。本地 reports/ 里若只有陈旧数据日的报告, "
                  "那些天本来就没出票; 历史在 droplet 上, 把它的 reports/ 同步"
                  "过来再跑一次即可。")

    rows = sc.load_journal(path)
    if a.symbol:
        keep = {x.strip().upper() for x in a.symbol.split(",")}
        rows = [r for r in rows if r["symbol"] in keep]
    if a.exclude_manual:
        rows = [r for r in rows if (r.get("run_type") or "auto") != "manual"]
    if not rows:
        print(f"流水账为空: {path}")
        print("  收盘扫描 (非 --force/--tickers 的手工跑) 会自动记录; "
              "历史用 --backfill 从报告反解。")
        if of_lines:
            mp = _md_path(a.md_out)
            mp.write_text("\n".join(["# 推荐复盘", "", "推荐流水账为空。", ""]
                                    + of_lines + ["---", "", "分析工具输出，不构成投资建议。"])
                          + chr(10), encoding="utf-8")
            print(chr(10) + f"markdown -> {mp}")
        return 0
    res = resolve(rows, datetime.now(sc.ET).date())
    print(summarize(res))
    if a.md_out:
        mp = _md_path(a.md_out)
        mp.write_text(summarize_md(res, extra=of_lines) + chr(10), encoding="utf-8")
        print(chr(10) + f"markdown -> {mp}")
    if a.json_out:
        Path(a.json_out).write_text(
            json.dumps(res, ensure_ascii=False, indent=1, default=str),
            encoding="utf-8")
        print(f"\n明细 -> {a.json_out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
