"""回测回归结果的校验与对比渲染 —— 只用标准库。

拆出来是为了 .github/workflows/backtest-comment.yml: 那个 workflow_run 有 PR 写权限, 跑的是 main 上的
代码, 不装依赖、不执行 PR 的任何东西。PR 那边只上传一份机器可读的结果 (new.json), 这里先按白名单
校验 (键和字符串只许字母数字和少数符号, 没有 @ / 链接 / 括号 / 反引号; 数字必须有限; 大小有上限),
再用 main 自己的基线渲染评论 —— PR 控制不了评论里出现什么文字。

运行:
  python research/regression_report.py --render BASE.json NEW.json --out comment.md
  # 校验 NEW (和 BASE), 写出评论; stdout 打印 same / changed; 校验不过退出码 1
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

MARKER = "<!-- regression-backtest -->"
TOP_KEYS = {"data", "settings", "total", "regime", "by_year", "per_symbol", "events"}
SAFE = re.compile(r"[A-Za-z0-9_.^\- ]{0,40}")
EVENT = re.compile(r"\d{4}-\d{2}-\d{2} [A-Z0-9^.\-]{1,12} (CONFIRMED|STOP)")
MAX_BYTES = 2_000_000
MAX_EVENTS = 20_000
MAX_SYMBOLS = 200
MAX_DEPTH = 6


# ---------------------------------------------------------------- 校验

def validate_result(res, raw_size: int | None = None) -> list[str]:
    """结构 / 字符白名单校验。返回错误列表, 空 = 通过。"""
    errs: list[str] = []
    if raw_size is not None and raw_size > MAX_BYTES:
        return [f"文件 {raw_size} 字节, 超过 {MAX_BYTES}"]
    if not isinstance(res, dict):
        return ["顶层不是对象"]
    if set(res) != TOP_KEYS:
        errs.append(f"顶层键不对: {sorted(set(res) ^ TOP_KEYS)}")
        return errs

    def walk(x, path, depth):
        if len(errs) > 20:
            return
        if depth > MAX_DEPTH:
            errs.append(f"{path} 嵌套太深")
        elif isinstance(x, bool) or x is None:
            pass
        elif isinstance(x, (int, float)):
            if isinstance(x, float) and (math.isnan(x) or math.isinf(x)):
                errs.append(f"{path} 不是有限数")
        elif isinstance(x, str):
            if not SAFE.fullmatch(x):
                errs.append(f"{path} 含不允许的字符")
        elif isinstance(x, dict):
            for k, v in x.items():
                if not isinstance(k, str) or not SAFE.fullmatch(k):
                    errs.append(f"{path} 有不允许的键")
                    continue
                walk(v, f"{path}.{k}", depth + 1)
        elif isinstance(x, list):
            for i, v in enumerate(x):
                walk(v, f"{path}[{i}]", depth + 1)
        else:
            errs.append(f"{path} 类型 {type(x).__name__} 不允许")

    for k in sorted(TOP_KEYS - {"events"}):
        walk(res[k], k, 1)
    ev = res["events"]
    if not isinstance(ev, list) or len(ev) > MAX_EVENTS:
        errs.append("events 不是列表或太长")
    else:
        bad = [i for i, e in enumerate(ev) if not (isinstance(e, str) and EVENT.fullmatch(e))]
        if bad:
            errs.append(f"events[{bad[0]}] 格式不对 (共 {len(bad)} 条)")
    # 渲染要用到的形状 —— 缺了就在这里拒, 不能让 diff_markdown 半路抛异常
    for key in ("data", "settings", "total", "regime", "by_year", "per_symbol"):
        if not isinstance(res.get(key), dict):
            errs.append(f"{key} 不是对象")
    if errs:
        return errs
    if not isinstance(res["data"].get("sha256_16"), str):
        errs.append("data.sha256_16 不是字符串")
    if not isinstance(res["total"].get("trades"), dict):
        errs.append("total.trades 不是对象")
    if not isinstance(res["regime"].get("stage_days"), dict):
        errs.append("regime.stage_days 不是对象")
    ps = res["per_symbol"]
    if len(ps) > MAX_SYMBOLS:
        errs.append("per_symbol 标的太多")
    for sym, p in ps.items():
        if not isinstance(p, dict) or not isinstance(p.get("trades", {}), dict):
            errs.append(f"per_symbol.{sym} 形状不对")
            break
    return errs


# ---------------------------------------------------------------- 渲染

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


SHA_RE = re.compile(r"[0-9a-f]{7,40}")


def diff_markdown(base: dict, new: dict, max_events: int = 30, sha: str | None = None) -> str:
    lines = [MARKER, "### 回测回归 (冻结数据 2016–2026, 21 只)", ""]
    if sha and SHA_RE.fullmatch(sha):
        lines += [f"对应提交 `{sha[:7]}`", ""]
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
              row("右侧确认次数", bt.get("confirms"), nt.get("confirms")),
              row("右侧止损次数", bt.get("stops"), nt.get("stops")),
              row("倒挂期间的确认", bt.get("confirms_in_stage1"), nt.get("confirms_in_stage1"))]
    for k, label in [("n", "已平仓笔数"), ("win_rate", "胜率"), ("mean", "单笔均值"),
                     ("median", "单笔中位数"), ("worst", "最差一笔"),
                     ("profit_factor", "盈亏比"), ("avg_bars", "平均持有天数")]:
        lines.append(row(label, bt["trades"].get(k), nt["trades"].get(k), k))
    for k, label in [("fwd20_mean", "确认后 20 日均值"), ("fwd20_hit", "确认后 20 日上涨比例"),
                     ("fwd60_mean", "确认后 60 日均值"), ("fwd60_hit", "确认后 60 日上涨比例")]:
        lines.append(row(label, bt.get(k), nt.get(k), k))
    bs = base["regime"].get("stage_days", {})
    ns = new["regime"].get("stage_days", {})
    for st in sorted(set(bs) | set(ns)):
        lines.append(row(f"阶段天数 {st}", bs.get(st, 0), ns.get(st, 0)))
    lines.append(row("倒挂轮数", base["regime"].get("stage1_episodes"),
                     new["regime"].get("stage1_episodes")))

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

def _load(path: Path):
    raw = path.read_bytes()
    if len(raw) > MAX_BYTES:
        return None, [f"{path.name}: 文件 {len(raw)} 字节, 超过 {MAX_BYTES}"]
    try:
        res = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        return None, [f"{path.name}: 不是合法 JSON ({e.__class__.__name__})"]
    return res, [f"{path.name}: {m}" for m in validate_result(res, len(raw))]


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--render", nargs=2, type=Path, metavar=("BASE", "NEW"), required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--sha", default=None, help="评论里注明对应的提交 (只接受十六进制)")
    a = ap.parse_args()
    base, e1 = _load(a.render[0])
    new, e2 = _load(a.render[1])
    if e1 or e2:
        print("校验不过, 不渲染:\n  " + "\n  ".join(e1 + e2), file=sys.stderr)
        return 1
    try:
        md = diff_markdown(base, new, sha=a.sha)
    except Exception as e:  # noqa: BLE001 — 校验漏掉的形状也只能干净地拒, 不能让 workflow 崩
        print(f"渲染失败, 不贴: {e.__class__.__name__}", file=sys.stderr)
        return 1
    a.out.write_text(md, encoding="utf-8")
    print("same" if base == new else "changed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
