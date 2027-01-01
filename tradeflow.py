"""
期权大单的方向 (2027-01-01) —— bigtrades.py 只知道哪个合约被砸了重注, 这里补上:
谁主动 (买 / 卖)、同一秒还成交了哪几条腿、是开仓还是平仓。

起因: 2026-12-30 SPY 2027-06-17 670P 成交 12 万张, 单看像有人花 $1.6 亿赌大跌。
其实同一秒还卖了 12 万张 2027-03-19 700P, 而且那个合约的 OI 第二天少了 11.8 万:
是把 3 月的 put 移到 6 月, 不是新押大跌。

数据: moomoo OpenAPI 的 option-event (每笔大单的成交时间、当时的买卖报价、主动方)。
开平仓靠 OCC 的 OI 前后两天对比, 所以只有下一个交易日才知道。

口径:
- 主动方: 照 moomoo 的标签写, 行尾是我们的判断 —— 成交价在买卖报价之间的位置和标签对得上
  (靠卖价 = 主动买, 靠买价 = 主动卖) 就不多写; 落在中间 20% 写"把握低", 相反写"存疑"。
  moomoo 自己标中性的才是"不明"。
- 一组: 同一标的、同一秒、张数接近 1:1 或 1:2 的几条腿。是推断, 不是交易所给的组合标记。
  同一秒只剩两笔大单、一买一卖, 张数不成比例也算一组 (2026-12-31 QQQ 卖 15.5 万张 3 月
  670P、买 21.2 万张 6 月 620P: 换仓时常按金额或 delta 配, 张数不会正好相等)。
- 开 / 平: OI 增减至少是这组张数的一半才下结论, 否则写"不明"(当天别人也在进出)。
- 看不到对方原有的持仓, 所以"对冲还是投机"没法确定; AI 那几句只是推测, 单独标出来。

AI 解读 (可选, 设了 SCAN_BIGTRADE_LLM_API_KEY 才有): 程序把上面的事实交给模型, 要回每组
"最可能的用途 / 另一种解释 / 把握"。回答里出现数字或买卖建议的整条丢掉: 数字只由程序写。

纯函数, 联网和读写在 scanner.py。
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime, timezone

MID_BAND = 0.1          # 成交价在买卖价中点上下各这么多 (占价差) 之内 = 主动方把握低
SIDE_SHARE = 0.8        # 一条腿里同方向的张数占到这么多才算这个方向
SIZE_TOL = 0.05         # 张数差在这以内算同一组
ODD_MIN, ODD_RATIO = 5000, 3    # 张数不成比例的两笔: 每笔至少这么多张, 相差不超过这么多倍
ALSO_SHARE = 0.2        # 同一秒的其他腿, 张数到这组的这么多才顺带列出
OI_SHARE = 0.5          # OI 变化至少是张数的这么多才判断开 / 平
DEEP_ITM = 0.10
NOTE_VERSION = 2        # 改了提示词或事实的格式就加 1, 旧缓存作废

# 对 moomoo 标签的判断 (空 = 价格和标签对得上)
MID, AGAINST, NO_QUOTE = "mid", "against", "no_quote"
_DOUBT_RANK = ("", NO_QUOTE, MID, AGAINST)       # 越往后越不可信
OPEN, CLOSE, MIXED, UNKNOWN = "开仓", "平仓", "开平不明", ""
_CODE_RE = re.compile(r"^US\.([A-Z]+)(\d{6})([CP])(\d+)$")


def moomoo_code(symbol: str) -> tuple[str, str]:
    """Yahoo 代码 → (option_market, 标的代码)。指数在 moomoo 是两个点: ^SPX → US..SPX。"""
    if symbol.startswith("^"):
        return "US_INDEX", "US.." + symbol[1:]
    return "US_SECURITY", "US." + symbol.replace("-", ".")


def contract_code(option: str) -> str | None:
    """US.SPY270617P670000 → SPY270617P00670000 (Yahoo / OCC 的写法)。认不出返回 None。"""
    m = _CODE_RE.match(option or "")
    return f"{m[1]}{m[2]}{m[3]}{int(m[4]):08d}" if m else None


def _f(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def aggressor(label: str, price: float, bid: float, ask: float) -> tuple[int, str]:
    """(moomoo 标的主动方, 我们的判断)。1 = 主动买, -1 = 主动卖, 0 = 它标的中性。"""
    side = {"BUY": 1, "SELL": -1}.get(label, 0)
    if not side:
        return 0, ""
    if not (0 < bid < ask):
        return side, NO_QUOTE
    lean = side * ((price - bid) / (ask - bid) - 0.5)       # 正 = 价格和标签同一边
    return side, "" if lean > MID_BAND else AGAINST if lean < -MID_BAND else MID


def parse(events: list[dict], symbol: str, day: str, tz) -> list[dict]:
    """接口的 events → 这一天的成交, 一行一笔。字段不全的跳过。"""
    out = []
    for e in events:
        code = contract_code(e.get("option"))
        size, price = _f(e.get("volume")), _f(e.get("price"))
        if code is None or size <= 0 or price <= 0 or not e.get("fill_timestamp"):
            continue
        t = datetime.fromtimestamp(int(e["fill_timestamp"]) / 1e6, timezone.utc).astimezone(tz)
        if t.date().isoformat() != day:
            continue
        ymd = code[-15:-9]
        side, doubt = aggressor(e.get("ticker_type") or "", price,
                                _f(e.get("bid_price")), _f(e.get("ask_price")))
        out.append({
            "symbol": symbol, "contract": code, "t": t.strftime("%H:%M:%S"),
            "exp": f"20{ymd[:2]}-{ymd[2:4]}-{ymd[4:]}", "cp": code[-9],
            "strike": int(code[-8:]) / 1000, "size": size, "price": price,
            "side": side, "doubt": doubt,
            "spot": _f(e.get("underlying_price")), "dte": int(_f(e.get("dte"))),
            # 成交前的 OI (当天盘前那份)。没给 = 不知道, 不能当 0
            "oi": None if e.get("total_open_interest") in (None, "")
            else _f(e["total_open_interest"])})
    return out


def _lean(rows: list[dict]) -> tuple[int, str]:
    """几笔合起来的 (主动方, 判断)。同方向的占到 SIDE_SHARE 才算这个方向;
    其中价格也对得上的够 SIDE_SHARE 就不存疑, 否则取张数最多的那种疑问。"""
    size = sum(r["size"] for r in rows)
    for s in (1, -1):
        same = [r for r in rows if r["side"] == s]
        if same and sum(r["size"] for r in same) >= SIDE_SHARE * size:
            by = defaultdict(float)
            for r in same:
                by[r["doubt"]] += r["size"]
            if by.pop("", 0.0) >= SIDE_SHARE * size or not by:
                return s, ""
            return s, max(by, key=by.get)
    return 0, ""


def flow_label(rows: list[dict], contract: str, traded: float) -> str:
    """一个合约当天的大单合起来偏哪边。大单不到全天成交一半时不说。"""
    r = [x for x in rows if x["contract"] == contract]
    total = sum(x["size"] for x in r)
    if not total or total < 0.5 * traded:
        return ""
    side, doubt = _lean(r)
    return ({1: "偏主动买", -1: "偏主动卖", 0: "方向不明"}[side]
            + (f" ({_DOUBT_SHORT[doubt]})" if doubt else ""))


def _near(a: float, b: float) -> bool:
    return abs(a - b) <= SIZE_TOL * max(a, b)


def _leg(rows: list[dict]) -> dict:
    """同一秒同一合约的几笔 → 一条腿。"""
    size = sum(r["size"] for r in rows)
    side, doubt = _lean(rows)
    return {**rows[0], "size": size, "side": side, "doubt": doubt,
            "price": sum(r["price"] * r["size"] for r in rows) / size}


def _groups(legs: list[dict]) -> list[tuple[list[dict], bool]]:
    """同一秒的腿 → [(一组, 张数是否不成比例)]。"""
    todo, out = sorted(legs, key=lambda x: -x["size"]), []
    while todo:
        top = todo[0]
        group = [x for x in todo if _near(x["size"], top["size"])
                 or _near(2 * x["size"], top["size"])]
        todo = [x for x in todo if x not in group]
        out.append((group, False))
    single = [g[0] for g, _ in out if len(g) == 1 and g[0]["size"] >= ODD_MIN]
    if (len(single) == 2 and single[0]["side"] * single[1]["side"] == -1
            and not any(x["doubt"] for x in single)     # 张数对不上, 方向再没把握就别硬配
            and single[0]["size"] <= ODD_RATIO * single[1]["size"]):
        out = [(g, o) for g, o in out if g[0] not in single] + [(single, True)]
    return out


def packages(rows: list[dict]) -> list[dict]:
    """同一秒的腿按张数配成组; 同样的组当天重复做的合并 (times 记次数)。"""
    at = defaultdict(lambda: defaultdict(list))
    for r in rows:
        at[(r["symbol"], r["t"])][r["contract"]].append(r)
    found: dict[tuple, dict] = {}
    for (symbol, t), by in sorted(at.items()):
        every = [_leg(v) for v in by.values()]
        for group, odd in _groups(every):
            unit = min(x["size"] for x in group)
            legs = sorted(({**x, "qty": 2 if not odd and x["size"] > 1.5 * unit else 1}
                           for x in group),
                          key=lambda x: (x["exp"], x["strike"], x["cp"]))
            key = (symbol,) + tuple((x["contract"], x["side"], x["qty"]) for x in legs)
            if key not in found:
                found[key] = {"symbol": symbol, "t": t, "units": 0.0, "times": 0, "legs": legs,
                              "spot": legs[0]["spot"], "value": [0.0] * len(legs),
                              "sizes": [0.0] * len(legs), "odd": odd,
                              "also": sorted((x for x in every if x not in group
                                              and x["size"] >= ALSO_SHARE * unit),
                                             key=lambda x: -x["size"])[:3]}
            p = found[key]
            p["units"] += unit
            p["times"] += 1
            for x, new in zip(p["legs"], legs):
                x["doubt"] = max(x["doubt"], new["doubt"], key=_DOUBT_RANK.index)   # 取最弱的
            p["value"] = [v + x["price"] * x["size"] * 100 for v, x in zip(p["value"], legs)]
            p["sizes"] = [n + x["size"] for n, x in zip(p["sizes"], legs)]
    for p in found.values():
        p["gross"] = sum(p["value"])
        p["net"] = (sum(x["side"] * v for x, v in zip(p["legs"], p["value"]))
                    if all(x["side"] for x in p["legs"]) else None)
        for x, v, n in zip(p["legs"], p["value"], p["sizes"]):
            x["size"] = n               # 各腿实际张数: 配对允许差几个百分点, 别拿组数反推
            x["price"] = v / x["size"] / 100
            x["effect"] = UNKNOWN
    return list(found.values())


def _deep(x: dict) -> bool:
    if x["spot"] <= 0:
        return False
    d = x["strike"] / x["spot"] - 1
    return (d if x["cp"] == "P" else -d) > DEEP_ITM


def select(pkgs: list[dict], s: dict, rows: int | None = None) -> list[dict]:
    """够大才列, 门槛和 bigtrades 相同。全是深度实值的不列 (多半是融资 / 提前行权套利),
    每条腿 moomoo 都标中性的也不列 (上面的表里已经有了, 这里说不出更多)。
    rows = 最多几组, 默认按设置; 存历史时传个大数, 够门槛的都留。"""
    out = [p for p in pkgs
           if p["units"] * max(x["qty"] for x in p["legs"]) >= s["bigtrade_min_contracts"]
           and max(x["dte"] for x in p["legs"]) >= s["bigtrade_min_dte"]
           and (p["gross"] >= s["bigtrade_min_premium"]
                or p["units"] >= s["bigtrade_min_lots"])
           and any(x["side"] for x in p["legs"])
           and not all(_deep(x) for x in p["legs"])]
    return sorted(out, key=lambda p: -p["gross"])[:int(s["bigtrade_flow_rows"] if rows is None else rows)]


def mark_effect(pkgs: list[dict], before, after) -> None:
    """before / after: 一条腿 → OI (成交当天盘前 / 下一个交易日), 不知道返回 None。
    两边缺一个就不判断。"""
    for p in pkgs:
        for x in p["legs"]:
            a, b = before(x), after(x)
            if a is None or b is None:
                continue
            x["oi_change"] = b - a
            x["effect"] = (OPEN if b - a >= OI_SHARE * x["size"]
                           else CLOSE if a - b >= OI_SHARE * x["size"] else MIXED)


LOG_COLS = ["date", "stage", "symbol", "group", "time", "structure", "units", "times",
            "net_premium", "contract", "exp", "strike", "cp", "side", "doubt", "contracts", "price",
            "spot", "effect", "oi_change"]


def log_rows(pkgs: list[dict], day: str, stage: str) -> list[list]:
    """历史流水 (以后按方向复盘用): 一条腿一行, 同一组的 group 相同。
    stage: pending = 成交当天记的, confirmed = 第二天有了 OI 之后记的。
    side: moomoo 标的, 1 主动买 / -1 主动卖 / 0 中性。doubt: 我们的判断, 空 = 价格对得上,
    mid = 成交在中间价, against = 价格偏另一边, no_quote = 没有报价。"""
    out, n = [], defaultdict(int)
    for p in pkgs:
        n[p["symbol"]] += 1
        for x in p["legs"]:
            out.append([day, stage, p["symbol"], n[p["symbol"]], p["t"], structure(p),
                        round(p["units"]), p["times"],
                        None if p["net"] is None else round(p["net"]),
                        x["contract"], x["exp"], x["strike"], x["cp"], x["side"],
                        x["doubt"] or None, round(x["size"]), round(x["price"], 4), x["spot"],
                        x["effect"] or None, x.get("oi_change")])
    return out


def _two(a: dict, b: dict, sa: int, sb: int) -> str:
    """同到期、1:1 的两条腿, 方向都已知。a 的行权价不高于 b。"""
    if a["cp"] == b["cp"]:
        if sa == sb:
            return f"同时{'买' if sa > 0 else '卖'}两个 {_KIND[a['cp']]}"
        if a["cp"] == "C":
            return "看涨 call 价差" if sa > 0 else "看跌 call 价差"
        return "看涨 put 价差" if sa > 0 else "看跌 put 价差"
    put, call, sp, sc = (a, b, sa, sb) if a["cp"] == "P" else (b, a, sb, sa)
    if sp == sc:
        if put["strike"] > call["strike"]:
            return "两腿都实值的宽跨 (多半是融资或套利)"
        what = "跨式" if put["strike"] == call["strike"] else "宽跨式"
        return f"{'买' if sp > 0 else '卖'}{what}"
    if put["strike"] == call["strike"]:
        return "合成空头" if sp > 0 else "合成多头"
    return "领口 / 偏空风险反转" if sp > 0 else "偏多风险反转"


_KIND = {"C": "call", "P": "put"}


def _root(x: dict) -> str:
    return x["contract"][:-15]


def structure(p: dict) -> str:
    """这组是什么。只用程序算得出的事实, 有一条腿方向不明就不起名字, 有存疑的写"可能是"。"""
    name = _name(p)
    maybe = (any(x["doubt"] for x in p["legs"]) and all(x["side"] for x in p["legs"])
             and not name.endswith(("组合", "一条腿开仓")))       # 这两种名字本来就没说方向
    return (("可能是 " if name[0].isascii() else "可能是") if maybe else "") + name + (" (张数不等)" if p["odd"] else "")


def _name(p: dict) -> str:
    legs = p["legs"]
    eff = {x["effect"] for x in legs}
    if any(x["side"] == 0 for x in legs):
        return "单腿, 方向不明" if len(legs) == 1 else f"{len(legs)} 条腿, 有方向不明的"
    sides = [x["side"] for x in legs]
    if len(legs) == 1:
        x = legs[0]
        return f"{'买' if x['side'] > 0 else '卖'} {_KIND[x['cp']]}"
    if len(legs) == 2 and len({(x["exp"], x["strike"], x["cp"]) for x in legs}) == 1:
        # 指数期权每月第三个周五有两种: SPX 上午结算, SPXW 下午结算
        roots = " / ".join(sorted(map(_root, legs)))
        return (f"{roots} 互换 (只差上午还是下午结算)" if sides[0] != sides[1]
                else f"同时{'买' if sides[0] > 0 else '卖'} {roots} 的同一档 {_KIND[legs[0]['cp']]}")
    if eff == {OPEN, CLOSE} and len(legs) == 2:
        if legs[0]["cp"] == legs[1]["cp"] and sides[0] != sides[1]:
            return "移仓"
        return "一条腿平仓、一条腿开仓"
    closing = eff == {CLOSE}
    if closing:                       # 平仓: 名字按原来那个仓位起
        sides = [-v for v in sides]
    same_exp = len({x["exp"] for x in legs}) == 1
    ratio = [x["qty"] for x in legs]
    name = f"{len(legs)} 条腿的组合"
    if len(legs) == 2 and ratio != [1, 1]:
        name = "1:2 比例组合"
    elif len(legs) == 2:
        if same_exp:
            name = _two(*legs, *sides)
        elif legs[0]["cp"] == legs[1]["cp"] and sides[0] != sides[1]:
            name = ("日历 / 对角价差" if UNKNOWN not in eff and MIXED not in eff
                    else "日历 / 对角价差, 也可能是移仓")
    elif len(legs) == 3 and same_exp:
        cps = [x["cp"] for x in legs]
        if len(set(cps)) == 1 and ratio == [1, 2, 1] and sides[0] == sides[2] != sides[1]:
            name = f"{'买' if sides[0] > 0 else '卖'}蝶式"
        elif cps == ["P", "P", "C"] and ratio == [1, 1, 1] and sides == [-1, 1, -1]:
            name = "put 价差 + 卖 call (领口)"
    return f"平掉原来的{name}" if closing else name


# --------------------------------------------------------------------------
# AI 解读
# --------------------------------------------------------------------------

SYSTEM = (
    "你给一份期权大单报告写解读。输入是几组已经核实的大单事实, JSON 格式。"
    "对每一组写: use = 这组最可能的用途, alt = 另一种说得通的解释, confidence = 把握, "
    "只能是 低 / 中 / 高。\n"
    "规则:\n"
    "- 只能根据给出的事实推断, 不要补充新闻、宏观事件或没有给出的持仓。\n"
    "- 对方原有的持仓看不到; 结论要取决于这一点时, 直接说明。\n"
    "- side 是主动方; '不明' 就是不知道, 不要替它选方向; 不明或带 '把握低'、'存疑' 的, "
    "confidence 给低。\n"
    "- open_close: 平仓说明在了结旧仓, 不能说成新的押注。空 = 还不知道。\n"
    "- 不要写任何数字 (价格、张数、日期、百分比都由程序显示), 也不要用汉字写数量。\n"
    "- 不要给买卖建议, 不要预测涨跌。\n"
    "- alt 直接写另一种解释, 不要用 '也可能是' 开头。\n"
    "- 每条不超过 50 个字, 用平实的中文。")

SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["notes"],
    "properties": {"notes": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["id", "use", "alt", "confidence"],
        "properties": {"id": {"type": "string"}, "use": {"type": "string"},
                       "alt": {"type": "string"},
                       "confidence": {"type": "string", "enum": ["低", "中", "高"]}}}}}}

# 像在叫人动手的话。描述成交的 "买入 / 卖出 put" 要放行, 所以按语气拦, 宁可多丢
_ADVICE_RE = re.compile(
    r"建议|推荐|跟单|跟进|跟随|值得|可以|可考虑|考虑|不妨|应该|应当|适合|适宜|机会|抄底|逢低|逢高"
    r"|加仓|减仓|止损|止盈|目标价|看好|(?:买入|卖出|买|卖)(?:该|这个|这只|此)")
# 汉字写的数量也是数字: "十张"、"两倍"、"三个月"; "一种"、"一环" 这类不算
_ZH_NUM_RE = re.compile(r"[一二三四五六七八九十百千万亿两半几数][一二三四五六七八九十百千万亿]*"
                        r"(?:多|余)?(?:张|手|倍|成|份|组|次|点|元|美元|块|天|日|周|个月|月|年|季|个百分点)"
                        r"|百分之|[十百千万亿]{2,}|[二三四五六七八九两]成")
NOTE_CHARS = 90
_DOUBT_SHORT = {MID: "把握低", AGAINST: "存疑", NO_QUOTE: "把握低"}
_SIDE = {1: "主动买", -1: "主动卖", 0: "不明"}


def note_key(p: dict, day: str) -> str:
    """缓存的键: 事实变了 (比如开平仓有了结论) 就是新的一条。"""
    return "|".join([str(NOTE_VERSION), day, p["symbol"]]
                    + [f"{x['contract']}:{x['side']}{x['doubt']}:{x['qty']}:{x['effect']}:{x['size']:.0f}"
                       for x in p["legs"]])


def facts(pkgs: list[dict]) -> list[dict]:
    """交给模型的事实。只有公开的成交数据, 没有用户的持仓。"""
    out = []
    for i, p in enumerate(pkgs, 1):
        out.append({
            "id": f"g{i}", "underlying": p["symbol"].lstrip("^"), "spot": round(p["spot"], 2),
            "structure": structure(p), "times_today": p["times"],
            "net_premium_usd": None if p["net"] is None else round(p["net"]),
            "legs": [_fact(x) for x in p["legs"]],
            "same_second_other_trades": [_fact(x) for x in p["also"]]})
    return out


def _fact(x: dict) -> dict:
    return {"side": _SIDE[x["side"]] + (f" ({_DOUBT_SHORT[x['doubt']]})" if x["doubt"] else ""),
            "series": _root(x), "type": _KIND[x["cp"]],
            "strike": x["strike"], "expiry": x["exp"], "days_left": x["dte"],
            "contracts": round(x["size"]), "price": round(x["price"], 2),
            "strike_vs_spot_pct": round((x["strike"] / x["spot"] - 1) * 100, 1)
            if x["spot"] else None,
            "open_close": x.get("effect", UNKNOWN)}


def payload(pkgs: list[dict], model: str) -> dict:
    return {"model": model,
            "messages": [{"role": "system", "content": SYSTEM},
                         {"role": "user", "content": json.dumps(facts(pkgs), ensure_ascii=False)}],
            "response_format": {"type": "json_schema", "json_schema": {
                "name": "notes", "strict": True, "schema": SCHEMA}}}


def parse_notes(text: str, pkgs: list[dict]) -> dict[int, dict]:
    """模型的回答 → {第几组 (从 0 起): note}。不合规的单条丢掉, 整个读不出来抛 ValueError。"""
    try:
        rows = json.loads(text)["notes"]
        rows = [(str(r["id"]), str(r["use"]).strip(), str(r["alt"]).strip(),
                 str(r["confidence"]).strip()) for r in rows]
    except (KeyError, TypeError) as e:
        raise ValueError(f"回答读不出来 ({type(e).__name__})") from e
    ids = {f"g{i}": i - 1 for i in range(1, len(pkgs) + 1)}
    out = {}
    for gid, use, alt, conf in rows:
        words = use + alt
        if (gid not in ids or ids[gid] in out or not use or not alt
                or conf not in ("低", "中", "高") or max(len(use), len(alt)) > NOTE_CHARS
                or any(ch.isdigit() for ch in words) or _ZH_NUM_RE.search(words)
                or _ADVICE_RE.search(words)):
            continue
        out[ids[gid]] = {"use": use, "alt": alt, "confidence": conf}
    return out


# --------------------------------------------------------------------------
# 渲染
# --------------------------------------------------------------------------

def _money(v: float) -> str:
    return f"${v / 1e6:,.1f}M" if v >= 1e5 else f"${v / 1e3:,.0f}K"


def _safe(t: str) -> str:
    """模型的话是外来文字: 不让它触发邮件的 markdown / HTML。"""
    return re.sub(r"[`*|<>\[\]#]", "", " ".join(t.split()))


def _leg_text(x: dict, lots: bool = False, exp: bool = True) -> str:
    """lots = 写这条腿自己的张数 (不成组的时候); exp = 写到期日 (各腿不同的时候)。"""
    verb = {1: "买", -1: "卖", 0: "成交"}[x["side"]]
    root = f"{_root(x)} " if x["symbol"].startswith("^") else ""
    when = f"{x['exp']} " if exp else ""
    qty = (f" {x['size']:,.0f} 张" if lots
           else f" ×{x['qty']}" if x["qty"] > 1 else "")
    return f"**{verb}** {root}{when}**{x['strike']:g}{x['cp']}**{qty} @{x['price']:.2f}"


def _leg_line(x: dict, lots: bool, exp: bool) -> str:
    return " · ".join(t for t in (_leg_text(x, lots, exp), x.get("effect"),
                                  _DOUBT_SHORT.get(x["doubt"])) if t)


def _legend(pkgs: list[dict], notes: bool) -> list[str]:
    """段末的说明, 只解释这次真的出现了的词。"""
    legs = [x for p in pkgs for x in p["legs"]]
    seen = {x["doubt"] for x in legs}
    out = ["买 / 卖是 moomoo 标的主动方"
           + (", \"成交\" = 它标的中性" if any(not x["side"] for x in legs) else "") + "。"]
    if seen & {MID, NO_QUOTE}:
        out.append("把握低 = 成交价在买卖价正中附近, 或没有报价可对。")
    if AGAINST in seen:
        out.append("存疑 = 成交价偏向另一边。")
    if not any(x["effect"] for x in legs):
        out.append("是开仓还是平仓, 要等下一个交易日的 OI。")
    out.append("同一秒成交的腿是推断成一组的; 看不到对方原有的持仓, 分不清对冲还是投机"
               + (", AI 推测只供参考。" if notes else "。"))
    return ["> " + "".join(out)]


def lines(pkgs: list[dict], day: str, notes: dict[int, dict] | None = None) -> list[str]:
    """报告里的一段: 一组一条, 每条腿各占一行。没有够大的 = 整段不出。"""
    if not pkgs:
        return []
    notes = notes or {}
    out = [f"### 谁在主动、怎么配的 — {day} 最大的 {len(pkgs)} 组", ""]
    for i, p in enumerate(pkgs):
        legs = p["legs"]
        exps = {x["exp"] for x in legs}
        about = "约 " if any(x["doubt"] for x in legs) else " "
        head = [f"**{p['symbol'].lstrip('^')}: {structure(p)}**"]
        if p["net"] is not None:
            head.append(f"净{'付' if p['net'] >= 0 else '收'}{about}**{_money(abs(p['net']))}**")
        if not p["odd"]:
            head.append(f"{p['units']:,.0f} {'张' if len(legs) == 1 else '组'}")
        if len(exps) == 1:
            head.append(f"{legs[0]['exp']} 到期")
        head.append(p["t"][:5] + (f" 起共 {p['times']} 次" if p["times"] > 1 else ""))
        out.append("- " + " · ".join(head))
        out += ["  - " + _leg_line(x, p["odd"], len(exps) > 1) for x in legs]
        if p["also"]:
            out.append("  - 同一秒还有: " + "、".join(_leg_text(x, True) for x in p["also"]))
        n = notes.get(i)
        if n:
            out.append(f"> AI 推测 (把握{n['confidence']}): {_safe(n['use']).rstrip('。')}。"
                       f"另一种可能: {_safe(n['alt']).rstrip('。')}。")
    return out + [""] + _legend(pkgs, bool(notes)) + [""]
