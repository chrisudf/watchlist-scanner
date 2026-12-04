"""回测回归: 用冻结的 10 年日线逐日重放 scanner 的价格状态机和市场阶段, 产出一份确定的指标。

目的不是找策略, 是让改动的后果在合并前就看得见:
  - 改了右侧确认 / 状态机 / 倒挂判定 / [settings] 阈值, 这里的确认次数、止损次数、
    右侧单笔收益、阶段天数就会变, CI 把"改动前 vs 改动后"贴到 PR 评论里;
  - 结果和仓库里的基线 (testdata/backtest/baseline.json) 对不上, CI 判红 ——
    不是说改坏了, 是要你看过评论后跑 --update 把新基线一起提交, 让变化显式进 PR diff。
    指标变好变坏由人判断, 不按收益率拦合并 (那样容易为了过 CI 去调参数)。

重放口径 (尽量贴着线上):
  - 每个交易日 t 只给 scanner.technical_snapshot 截至 t 的最近 252 根日线 (线上 period="1y");
    状态机 scanner.next_state 用前一天的状态往下推, 起点 "UPTREND" (线上没有 state 时的默认)。
  - 不用价值区 (zone=None): watchlist.toml 的 zone 是当下手工定的, 套到十年前没有意义。
    所以 LEFT_ZONE / NEAR_ZONE 不会出现, 只覆盖右侧确认 / 趋势 / 止损这条线。
  - 市场阶段: ^VIX/^VIX3M 收盘比值截至 t 的最近 400 个点 (线上 _cboe_series 取 tail(400)),
    交给 scanner.classify_regime。
  - 成交量分布 (volprofile) 在重放里关掉: 只是描述性读数, 不进状态机 (见 volprofile.py 的回测
    结论), 而它占了 snapshot 七成耗时。
  - 右侧"单笔": 进入 CONFIRMED 那天收盘买, 状态机发出"右侧止损触发"那天收盘卖; 到数据末尾
    还没止损的按最后收盘记为未平仓, 不计入胜率 / 均值。

数据: testdata/backtest/ohlcv.csv.gz (research/freeze_regression_data.py 生成): 个股 2016-01-04 ~ 2026-12-02,
^VIX/^VIX3M 到 2026-12-03 (冻结时 yfinance 还没有个股 12-03 的日线)。

运行:
  python research/regression_backtest.py                 # 重放并和基线比, 不一致退出码 1
  python research/regression_backtest.py --update        # 重放并覆盖基线
  python research/regression_backtest.py --out new.json  # 只写结果
  python research/regression_backtest.py --diff base.json new.json   # 输出 markdown 对比
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import math
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import scanner as sc                                # noqa: E402

DATA = ROOT / "testdata" / "backtest" / "ohlcv.csv.gz"
BASELINE = ROOT / "testdata" / "backtest" / "baseline.json"
WINDOW = 252          # 线上日线窗 (period="1y")
RATIO_WINDOW = 400    # 线上 VIX 序列 tail(400)
MIN_BARS = 25         # technical_snapshot 少于 25 根直接放弃
FWD = (20, 60)
REGIME_SYMS = ("^VIX", "^VIX3M")
HALTED = ("STAGE1", "STAGE1_DEEP")

# 硬规则 (违反 = 信号坏了, 不是"变了"): 每个标的每年确认次数的合理范围
MAX_CONFIRMS_PER_YEAR = 15.0
MIN_TOTAL_CONFIRMS = 20


# ---------------------------------------------------------------- 数据

def load_data(path: Path = DATA) -> dict[str, pd.DataFrame]:
    df = pd.read_csv(path, parse_dates=["Date"])
    out = {}
    for sym, sub in df.groupby("Symbol", sort=True):
        out[sym] = sub.drop(columns="Symbol").set_index("Date").sort_index()
    return out


def data_fingerprint(path: Path = DATA) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def vix_ratio(data: dict[str, pd.DataFrame]) -> pd.Series:
    v, v3 = data[REGIME_SYMS[0]]["Close"], data[REGIME_SYMS[1]]["Close"]
    return (v / v3).dropna()


# ---------------------------------------------------------------- 重放

def _no_vp(_hist):
    return None


def replay_symbol(hist: pd.DataFrame, s: dict, end=None) -> list[dict]:
    """逐日重放一个标的 -> [{date, state, close, confirmed, stop}]。

    end: 只重放到这一天 (含)。传给 snapshot 的永远是截至当天的切片 —— 防偷看未来
    的测试就是拿"截断数据"和"后面数据被改乱"两种情况对比这里的输出。"""
    sc.volprofile.profiles = _no_vp
    hist = hist.dropna(subset=["Close"])
    if end is not None:
        hist = hist[hist.index <= pd.Timestamp(end)]
    rows, prev = [], "UPTREND"
    for t in range(MIN_BARS - 1, len(hist)):
        win = hist.iloc[max(0, t - WINDOW + 1):t + 1]
        tech = sc.technical_snapshot(win, s)
        if tech is None:
            continue
        state, notes = sc.next_state(
            prev, close=tech["close"], sma20=tech["sma20"],
            confirmed=tech["signals"]["confirmed"], zone=None,
            near_pct=s["near_zone_pct"])
        rows.append({
            "date": hist.index[t].strftime("%Y-%m-%d"),
            "state": state, "close": tech["close"],
            "confirmed": bool(tech["signals"]["confirmed"]),
            "stop": any(n.startswith("右侧止损触发") for n in notes),
            "entered": state == "CONFIRMED" and prev != "CONFIRMED",
        })
        prev = state
    return rows


def replay_regime(ratio: pd.Series, s: dict, end=None) -> list[dict]:
    if end is not None:
        ratio = ratio[ratio.index <= pd.Timestamp(end)]
    out = []
    for t in range(1, len(ratio)):
        win = ratio.iloc[max(0, t - RATIO_WINDOW + 1):t + 1]
        stage, _ = sc.classify_regime(win, s)
        out.append({"date": ratio.index[t].strftime("%Y-%m-%d"), "stage": stage})
    return out


def _replay_worker(args):
    sym, hist, s = args
    return sym, replay_symbol(hist, s)


# ---------------------------------------------------------------- 指标

def _r4(x):
    if x is None:
        return None
    x = float(x)
    return None if math.isnan(x) else round(x, 4)


def trades_from(rows: list[dict]) -> list[dict]:
    trades, open_ = [], None
    for r in rows:
        if r["entered"] and open_ is None:
            open_ = r
        elif r["stop"] and open_ is not None:
            trades.append({"entry": open_["date"], "exit": r["date"],
                           "ret": r["close"] / open_["close"] - 1, "open": False,
                           "bars": None})
            open_ = None
    if open_ is not None and rows:
        trades.append({"entry": open_["date"], "exit": rows[-1]["date"],
                       "ret": rows[-1]["close"] / open_["close"] - 1, "open": True,
                       "bars": None})
    idx = {r["date"]: i for i, r in enumerate(rows)}
    for tr in trades:
        tr["bars"] = idx[tr["exit"]] - idx[tr["entry"]]
    return trades


def trade_stats(trades: list[dict]) -> dict:
    closed = [t for t in trades if not t["open"]]
    rets = np.array([t["ret"] for t in closed], dtype=float)
    if len(rets) == 0:
        return {"n": 0, "open": len(trades), "win_rate": None, "mean": None,
                "median": None, "worst": None, "best": None,
                "profit_factor": None, "avg_bars": None}
    gains, losses = rets[rets > 0].sum(), -rets[rets < 0].sum()
    return {
        "n": int(len(rets)), "open": int(len(trades) - len(rets)),
        "win_rate": _r4((rets > 0).mean()), "mean": _r4(rets.mean()),
        "median": _r4(np.median(rets)), "worst": _r4(rets.min()),
        "best": _r4(rets.max()),
        "profit_factor": _r4(gains / losses) if losses > 0 else None,
        "avg_bars": _r4(np.mean([t["bars"] for t in closed])),
    }


def fwd_stats(rows: list[dict]) -> dict:
    closes = np.array([r["close"] for r in rows], dtype=float)
    entries = [i for i, r in enumerate(rows) if r["entered"]]
    out = {}
    for h in FWD:
        rets = [closes[i + h] / closes[i] - 1 for i in entries if i + h < len(rows)]
        out[f"fwd{h}_n"] = len(rets)
        out[f"fwd{h}_mean"] = _r4(np.mean(rets)) if rets else None
        out[f"fwd{h}_hit"] = _r4(np.mean([r > 0 for r in rets])) if rets else None
    return out


def summarize(per_sym_rows: dict[str, list[dict]], regime_rows: list[dict],
              s: dict, fingerprint: str) -> dict:
    stage_by_date = {r["date"]: r["stage"] for r in regime_rows}
    per_symbol, all_trades, all_rows, events = {}, [], [], []
    by_year: dict[str, dict] = {}
    halted_confirms = 0
    for sym in sorted(per_sym_rows):
        rows = per_sym_rows[sym]
        trades = trades_from(rows)
        all_trades += trades
        all_rows.append(rows)
        state_days = {}
        for r in rows:
            state_days[r["state"]] = state_days.get(r["state"], 0) + 1
        years = len(rows) / 252 if rows else 0
        n_conf = sum(r["entered"] for r in rows)
        per_symbol[sym] = {
            "days": len(rows), "first": rows[0]["date"] if rows else None,
            "confirms": n_conf, "stops": sum(r["stop"] for r in rows),
            "confirms_per_year": _r4(n_conf / years) if years else None,
            "state_days": dict(sorted(state_days.items())),
            "trades": trade_stats(trades),
            **fwd_stats(rows),
        }
        for r in rows:
            if r["entered"]:
                events.append(f"{r['date']} {sym} CONFIRMED")
                y = by_year.setdefault(r["date"][:4], {"confirms": 0, "halted": 0})
                y["confirms"] += 1
                if stage_by_date.get(r["date"]) in HALTED:
                    halted_confirms += 1
                    y["halted"] += 1
            if r["stop"]:
                events.append(f"{r['date']} {sym} STOP")
    for tr in all_trades:
        if not tr["open"]:
            y = by_year.setdefault(tr["exit"][:4], {"confirms": 0, "halted": 0})
            y.setdefault("_rets", []).append(tr["ret"])
    for y in by_year.values():
        rets = y.pop("_rets", [])
        y["closed_trades"] = len(rets)
        y["mean_trade"] = _r4(np.mean(rets)) if rets else None

    stage_days, episodes = {}, 0
    prev = None
    for r in regime_rows:
        stage_days[r["stage"]] = stage_days.get(r["stage"], 0) + 1
        if r["stage"] in HALTED and prev not in HALTED:
            episodes += 1
        prev = r["stage"]

    fwd_all = {}
    for h in FWD:
        rets = []
        for rows in all_rows:
            c = [r["close"] for r in rows]
            rets += [c[i + h] / c[i] - 1 for i, r in enumerate(rows)
                     if r["entered"] and i + h < len(rows)]
        fwd_all[f"fwd{h}_mean"] = _r4(np.mean(rets)) if rets else None
        fwd_all[f"fwd{h}_hit"] = _r4(np.mean([x > 0 for x in rets])) if rets else None

    return {
        "data": {"sha256_16": fingerprint, "symbols": sorted(per_sym_rows),
                 "regime": list(REGIME_SYMS)},
        "settings": {k: s[k] for k in ("volume_surge", "near_zone_pct",
                                       "episode_min_days", "episode_min_peak",
                                       "stage2_window_bars")},
        "total": {
            "confirms": sum(p["confirms"] for p in per_symbol.values()),
            "stops": sum(p["stops"] for p in per_symbol.values()),
            "confirms_in_stage1": halted_confirms,
            "trades": trade_stats(all_trades),
            **fwd_all,
        },
        "regime": {"stage_days": dict(sorted(stage_days.items())),
                   "stage1_episodes": episodes},
        "by_year": dict(sorted(by_year.items())),
        "per_symbol": per_symbol,
        "events": sorted(events),
    }


def run(data=None, workers: int | None = None, fingerprint: str | None = None) -> dict:
    """data 不传 = 读冻结文件, 指纹取那个文件的; 传了自己的数据就得给它自己的 fingerprint,
    否则记为 "custom" —— 不能冒充冻结文件的哈希。"""
    if data is None:
        data, fingerprint = load_data(), data_fingerprint()
    else:
        fingerprint = fingerprint or "custom"
    s, _ = sc.load_config()
    syms = [k for k in sorted(data) if k not in REGIME_SYMS]
    workers = workers or min(len(syms), os.cpu_count() or 1)
    per = {}
    if workers > 1:
        with cf.ProcessPoolExecutor(workers) as ex:
            for sym, rows in ex.map(_replay_worker,
                                    [(k, data[k], s) for k in syms]):
                per[sym] = rows
    else:
        for k in syms:
            per[k] = replay_symbol(data[k], s)
    regime = replay_regime(vix_ratio(data), s)
    return summarize(per, regime, s, fingerprint)


# ---------------------------------------------------------------- 硬规则

def hard_violations(res: dict) -> list[str]:
    bad = []

    def walk(x, path):
        if isinstance(x, float) and (math.isnan(x) or math.isinf(x)):
            bad.append(f"{path} 是 NaN/inf")
        elif isinstance(x, dict):
            for k, v in x.items():
                walk(v, f"{path}.{k}")
        elif isinstance(x, list):
            for i, v in enumerate(x):
                walk(v, f"{path}[{i}]")
    walk(res, "result")
    if res["total"]["confirms"] < MIN_TOTAL_CONFIRMS:
        bad.append(f"全部标的十年只确认 {res['total']['confirms']} 次 "
                   f"(< {MIN_TOTAL_CONFIRMS}) — 右侧确认像是不出了")
    for sym, p in res["per_symbol"].items():
        cpy = p["confirms_per_year"] or 0
        if cpy > MAX_CONFIRMS_PER_YEAR:
            bad.append(f"{sym} 每年确认 {cpy:.1f} 次 (> {MAX_CONFIRMS_PER_YEAR}) — 信号泛滥")
    if res["total"]["stops"] > res["total"]["confirms"]:
        bad.append("止损次数多于确认次数 — 状态机不自洽")
    return bad


# ---------------------------------------------------------------- 对比

def _fmt(v, pct=False, rate=False):
    if v is None:
        return "—"
    if isinstance(v, float):
        if rate:
            return f"{v * 100:.2f}%"
        return f"{v * 100:+.2f}%" if pct else f"{v:.4g}"
    return str(v)


PCT_KEYS = {"win_rate", "mean", "median", "worst", "best", "fwd20_mean",
            "fwd60_mean", "fwd20_hit", "fwd60_hit"}
RATE_KEYS = {"win_rate", "fwd20_hit", "fwd60_hit"}   # 比例: 不带正负号


def diff_markdown(base: dict, new: dict, max_events: int = 30) -> str:
    lines = ["<!-- regression-backtest -->", "### 回测回归 (冻结数据 2016–2026, 21 只)", ""]
    if base.get("data", {}).get("sha256_16") != new["data"]["sha256_16"]:
        lines += ["⚠️ 冻结数据换过了, 下面的差异包含数据本身的变化。", ""]
    if base == new:
        lines.append("✅ 和 main 的基线完全一致: 这次改动不影响右侧确认 / 状态机 / 市场阶段。")
        return "\n".join(lines) + "\n"

    def row(label, a, b, key=None):
        pct, rate = key in PCT_KEYS, key in RATE_KEYS
        mark = " **←**" if a != b else ""
        return f"| {label} | {_fmt(a, pct, rate)} | {_fmt(b, pct, rate)}{mark} |"

    bt, nt = base["total"], new["total"]
    lines += ["| 指标 | main | 本 PR |", "|---|---:|---:|",
              row("右侧确认次数", bt["confirms"], nt["confirms"]),
              row("右侧止损次数", bt["stops"], nt["stops"]),
              row("倒挂期间的确认", bt.get("confirms_in_stage1"), nt.get("confirms_in_stage1"))]
    for k, label in [("n", "已平仓笔数"), ("win_rate", "胜率"), ("mean", "单笔均值"),
                     ("median", "单笔中位数"), ("worst", "最差一笔"),
                     ("profit_factor", "盈亏比"), ("avg_bars", "平均持有天数")]:
        lines.append(row(label, bt["trades"].get(k), nt["trades"].get(k), k))
    for k, label in [("fwd20_mean", "确认后 20 日均值"), ("fwd20_hit", "确认后 20 日上涨比例"),
                     ("fwd60_mean", "确认后 60 日均值"), ("fwd60_hit", "确认后 60 日上涨比例")]:
        lines.append(row(label, bt.get(k), nt.get(k), k))
    bs, ns = base["regime"]["stage_days"], new["regime"]["stage_days"]
    for st in sorted(set(bs) | set(ns)):
        lines.append(row(f"阶段天数 {st}", bs.get(st, 0), ns.get(st, 0)))
    lines.append(row("倒挂轮数", base["regime"]["stage1_episodes"],
                     new["regime"]["stage1_episodes"]))

    changed_syms = [sym for sym in sorted(set(base["per_symbol"]) | set(new["per_symbol"]))
                    if base["per_symbol"].get(sym) != new["per_symbol"].get(sym)]
    if changed_syms:
        lines += ["", f"**有变化的标的 ({len(changed_syms)})**", "",
                  "| 标的 | 确认 | 止损 | 单笔均值 | 胜率 |", "|---|---:|---:|---:|---:|"]
        for sym in changed_syms:
            a, b = base["per_symbol"].get(sym, {}), new["per_symbol"].get(sym, {})
            ta, tb = a.get("trades", {}), b.get("trades", {})
            lines.append(
                f"| {sym} | {a.get('confirms', '—')} → {b.get('confirms', '—')} "
                f"| {a.get('stops', '—')} → {b.get('stops', '—')} "
                f"| {_fmt(ta.get('mean'), True)} → {_fmt(tb.get('mean'), True)} "
                f"| {_fmt(ta.get('win_rate'), rate=True)} → {_fmt(tb.get('win_rate'), rate=True)} |")

    be, ne = set(base["events"]), set(new["events"])
    added, removed = sorted(ne - be), sorted(be - ne)
    if added or removed:
        lines += ["", f"**事件变化**: 新增 {len(added)}, 消失 {len(removed)}", "",
                  "<details><summary>明细</summary>", "", "```diff"]
        for e in added[:max_events]:
            lines.append(f"+ {e}")
        for e in removed[:max_events]:
            lines.append(f"- {e}")
        if len(added) > max_events or len(removed) > max_events:
            lines.append(f"# 各只列前 {max_events} 条")
        lines += ["```", "", "</details>"]
    lines += ["", "指标变好变坏由人判断, CI 不按收益拦合并。确认改动是有意的, 就跑 "
              "`python research/regression_backtest.py --update` 把新基线一起提交。"]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- CLI

def _dump(res: dict, path: Path) -> None:
    path.write_text(json.dumps(res, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
                    encoding="utf-8")


def main() -> int:
    for stream in (sys.stdout, sys.stderr):     # Windows 控制台默认 cp1252
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--update", action="store_true", help="覆盖基线")
    ap.add_argument("--out", type=Path, help="结果写到这里")
    ap.add_argument("--diff", nargs=2, type=Path, metavar=("BASE", "NEW"),
                    help="只对比两份结果, 输出 markdown")
    ap.add_argument("--check", type=Path, metavar="NEW",
                    help="不重放, 拿一份已算好的结果和基线比 (CI 用)")
    ap.add_argument("--workers", type=int, default=None)
    a = ap.parse_args()

    if a.diff:
        base = json.loads(a.diff[0].read_text(encoding="utf-8"))
        new = json.loads(a.diff[1].read_text(encoding="utf-8"))
        sys.stdout.write(diff_markdown(base, new))
        return 0

    if a.check:
        new = json.loads(a.check.read_text(encoding="utf-8"))
        return _against_baseline(new)

    res = run(workers=a.workers)
    bad = hard_violations(res)
    if a.out:
        _dump(res, a.out)
    t = res["total"]
    print(f"确认 {t['confirms']} / 止损 {t['stops']} / 已平仓 {t['trades']['n']} 笔, "
          f"胜率 {_fmt(t['trades']['win_rate'], rate=True)}, 单笔均值 {_fmt(t['trades']['mean'], True)}")
    if bad:
        # 先判硬规则再写基线: 坏结果不能落成基线被顺手提交
        print("硬规则不过" + ("，基线没有更新" if a.update else "") + ":\n  "
              + "\n  ".join(bad), file=sys.stderr)
        return 2
    if a.update:
        _dump(res, BASELINE)
        print(f"基线已更新: {BASELINE.relative_to(ROOT)}")
    if not a.update and not a.out:
        return _against_baseline(json.loads(json.dumps(res, ensure_ascii=False)))
    return 0


def _against_baseline(new: dict) -> int:
    base = json.loads(BASELINE.read_text(encoding="utf-8"))
    if base != new:
        sys.stdout.write(diff_markdown(base, new))
        print("和基线不一致: 确认改动是有意的, 就跑 "
              "`python research/regression_backtest.py --update` 并提交基线。",
              file=sys.stderr)
        return 1
    print("和基线一致。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
