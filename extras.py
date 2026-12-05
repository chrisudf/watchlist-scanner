"""手机 app 用户自己加的票 (默认名单以外) 的轻量结果 —— 写进 latest-*.json 的 extra_results。

流程 (2026-12-05):
  1. 每次扫描前向 sec-filing-downloader 取名单: GET SCAN_EXTRA_TICKERS_URL,
     请求头 Authorization: Bearer SCAN_EXTRA_TICKERS_KEY, 回 {"tickers": [...]}
     (看的人多的在前, 最多 200 个, 只有代码)。两个环境变量缺一个 = 整段不跑。
  2. scanner.main 给这些票各算一份和主名单同形状的结果: 价格、20/200 日线、状态
     (没有价值区, 用户的区间在 app 那边套)、成交量分布、财报日 / 除息日。不拉期权链。
     名单最前面的 EVENTS_TOP 只另外查近 7 天的 8-K 和内部人买入。
  3. 不进邮件报告、不进 ALERT、不写推荐流水账和 iv/optflow 历史。状态机的上一状态
     单独存 data/extra_state.json (只有定时尾盘扫描写, 同主名单的 manual 闸),
     不和主名单的 state.json 混。

取名单失败只记一句, 这一轮没有 extra_results, 主扫描照常。
"""

from __future__ import annotations

import json
import os
import re
import urllib.request
from pathlib import Path

URL_ENV = "SCAN_EXTRA_TICKERS_URL"
KEY_ENV = "SCAN_EXTRA_TICKERS_KEY"
MAX_TICKERS = 200          # 和 sec-filing-downloader 的 SCAN_TICKERS_MAX 一致
EVENTS_TOP = 40            # 8-K / 内部人只查前这么多只 (SEC 限速, 每只一两个请求)
TIMEOUT = 15
STATE_NAME = "extra_state.json"
# 美股代码: 字母开头, 可带 . 或 - 的后缀 (BRK-B / BRK.B)。挡掉接口回来的怪东西
TICKER_RE = re.compile(r"^[A-Z][A-Z0-9]{0,5}([.-][A-Z0-9]{1,3})?$")


def configured() -> bool:
    return bool(os.environ.get(URL_ENV, "").strip() and os.environ.get(KEY_ENV, "").strip())


def fetch_list(exclude=(), opener=urllib.request.urlopen) -> tuple[list[str], str | None]:
    """-> (代码列表, 出错原因)。没配 = ([], None); 出错 = ([], 原因)。
    exclude: 主名单里已有的, 去掉 (接口那边也去了一次, 这边按 scanner 自己的名单再去一次,
    两边的默认名单不同步时不会重复算)。"""
    url = os.environ.get(URL_ENV, "").strip()
    key = os.environ.get(KEY_ENV, "").strip()
    if not (url and key):
        return [], None
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {key}", "Accept": "application/json",
        "User-Agent": "watchlist-scanner"})
    try:
        with opener(req, timeout=TIMEOUT) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        raw = body.get("tickers") if isinstance(body, dict) else None
        if not isinstance(raw, list):
            return [], "接口返回格式不对 (没有 tickers 列表)"
    except Exception as e:      # noqa: BLE001 —— 网络 / HTTP / JSON 都只降级
        return [], f"{type(e).__name__}: {e}"
    # 按 Yahoo 写法比: 主名单写 BRK-B、接口回 BRK.B 是同一只, 两种写法都回来也只算一次
    skip = {yahoo_symbol(s.upper()) for s in exclude}
    out, seen = [], set()
    for t in raw:
        if not isinstance(t, str):
            continue
        t = t.strip().upper()
        key = yahoo_symbol(t)
        if TICKER_RE.match(t) and key not in skip and key not in seen:
            seen.add(key)
            out.append(t)
        if len(out) >= MAX_TICKERS:
            break
    return out, None


def yahoo_symbol(t: str) -> str:
    """BRK.B -> BRK-B (Yahoo 的写法); 结果里仍用用户加的原代码。"""
    return t.replace(".", "-")


def load_state(data_dir: Path) -> dict:
    p = data_dir / STATE_NAME
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(data_dir: Path, state: dict, keep: list[str]) -> None:
    """只留这一轮名单里的票: 用户删掉的票不在文件里越攒越多。"""
    data_dir.mkdir(parents=True, exist_ok=True)
    keep_set = set(keep)
    out = {k: v for k, v in state.items() if k in keep_set}
    tmp = data_dir / (STATE_NAME + ".tmp")
    tmp.write_text(json.dumps(out, indent=1, ensure_ascii=False, sort_keys=True),
                   encoding="utf-8")
    tmp.replace(data_dir / STATE_NAME)
