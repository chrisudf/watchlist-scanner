#!/usr/bin/env python3
"""空头面 (FINRA 空头股数 + IBKR 借券费) — 取数 / 解析 / 旗标 / 报告段 / 快照.

只做提示, 不进状态机/门控/票据 (2026-10-28 定)。三个源, 各自失败互不影响:

  - FINRA 空头股数 (consolidated short interest): 每月两期 (月中、月底结算日),
    结算日后约 8 个交易日公布 (10/15 那期 10/28 能取到) —— 这是监管规定的申报
    频率, 没有更快的官方数 (更快的借券日报 SEC 10c-1a 推迟到 2029 才公开)。报告看
    **空头占流通股**、**回补天数** (空头股数 ÷ 日均成交量) 和较上期变化。公开 API
    不用 key; 按代码过滤时**不能带排序** (报错要求 settlementDate 用 EQUAL), 所以用
    domainFilters 一次拿全部代码、dateRangeFilters 圈近 400 天, 在本地取最新一期,
    同一批数据再算每只自己过去一年的基准 (si_baseline)。没有匹配记录时 FINRA 回的
    是**空响应体**, 不是 []。
  - Yahoo 股本 (yfinance info, 只当分母): 个股用流通股; 流通股缺失或比总股本还大
    时用总股本 (多股份类 / ADR 口径对不上: 10/28 GOOG 流通股 108.8 亿含 A 类、总股本
    55.3 亿只算 C 类; TSM 流通股 378 亿是普通股、总股本 51.9 亿是折成 ADR)。ETF 用
    资产 ÷ 净值 —— yfinance 给 ETF 的 sharesOutstanding 是旧数 (QQQ 3.93 亿 vs
    7.01 亿、GLD 2.60 亿 vs 3.84 亿)。10/28 核对: SOFI 算出 17.2%, Yahoo 页面 17.17%。
    结算日之后才拆股/合股的 (同一份 info 的 lastSplitDate / lastSplitFactor), 空头
    股数还是拆股前的口径, 占比和一年中位空到下一期 (split_pending)。
  - IBKR 借券费 + 可借股数: 公共 FTP 上的 usa.txt (约 1.8MB, 约 2 万行, 几分钟
    一更), `|` 分隔, 表头 #SYM|CUR|NAME|CON|ISIN|REBATERATE|FEERATE|AVAILABLE|FIGI。
    首行 #BOF|2026.10.28|01:18:49 是美东时间 (10/28 实测比对过)。可借股数超过
    1000 万写成 ">10000000"; 难借券的 REBATERATE 是负数。**主机是 ftp2** ——
    ftp3 在 2026-10-28 本机和 droplet 都连不上。

为什么按档报、只做提示 (2026-11-14 回测, research/shortside_backtest.py): S&P 1500 在
2022-06~2026-05 入场、满 6 个月的约 13 万个样本里, 空头占流通股越高, 之后半年波动越大、
涨跌两头的极端都更多 (<5%: 波动约 30%, 跑赢/跑输 30% 以上各约 7%; 10-20%: 45%, 各约
16-17%; >=20%: 52%, 各约 18-20%), 中位收益略差、均值被少数大涨拉平 —— 是风险提示, 不是方向,
更不是见底信号。"创一年新高"、"较上期大涨"在占比 <5% 的票上跟普通票没区别: 旧规则 (占比
>=15%、一年新高、回补 >=5 天、较上期 >=+30% 任一条就亮) 过去一年在 watchlist 亮了 55 次,
41 次只因为一年新高, 31 次亮在占比 <5% 的票上 (NVDA/MSFT/META/GOOG 这种 1% 上下的大票)。
所以现在只按占比分档 (active_tier), ⚠️ 只在进档那一期出 (tier_entry), 别的都当附注; 单期
大跳另出一行 ℹ️ (si_jump)。借券费高的票后续收益偏差 (Drechsler & Drechsler 2014 等) 也是
全市场横截面的结论; watchlist 十几只大票 10/28 全是普通券 (0.25-0.43%), 用不上门控。
ETF/指数的空头含 AP 申赎和对冲盘, 只列数、不分档、不出旗标。

借券费的另一个用处: 扫描器原有的"持有成本异常"提示 (forward 反解现货 vs 日线
收盘背离 >1.5%) 只能说"常见于难借券, 下单前核对券商的借券费率"; 有了实际费率,
就能按背离方向和期限核对借券能解释多少 (carry_line) —— 费率高不等于背离就是借券
造成的: 借券只会压低 forward, 5% 年化在 35 天也只有约 0.48%。

watchlist 用 Yahoo 写法 (BRK-B); 带单字母股份类别后缀的代码查 IBKR 借券文件时换成
"BRK B"、查 FINRA 时换成 "BRKB" (source_code, 2026-11-29 两边实查), 其余代码原样匹配。

命令行 (手工看一眼; 不写快照):
    .venv/bin/python shortside.py [SOFI QQQ ...]
不带代码 = watchlist.toml 里全部标的。
"""
from __future__ import annotations

import csv
import json
import sys
import statistics
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

IBKR_URL = "ftp://shortstock:@ftp2.interactivebrokers.com/usa.txt"
IBKR_COLUMNS = ("SYM", "REBATERATE", "FEERATE", "AVAILABLE")
FINRA_URL = ("https://api.finra.org/data/group/otcMarket/name/"
             "consolidatedShortInterest")
# 一个请求同时拿最新一期和一年历史 (自身基准): 最新一期最老约 30 天 (半个月间隔 +
# 约 8 个交易日公布), 再往前一年 = 400 天; 18 只约 450 行
FINRA_LOOKBACK_DAYS = 400
BASE_DAYS = 365              # 自身基准的窗口: 最新结算日往前一年 (24 期)
BASE_MIN_N = 12              # 不满半年 (12 期) 的不算基准, 显示 —
SI_STALE_DAYS = 35           # 最新结算日老于此 = FINRA 可能断更
# 流通股不到总股本这个比例 = 是别的股份类别的单位, 不当分母: Yahoo 给 BRK-B 的
# floatShares 123 万是 A 股的数 (BRK-A 同值), B 股股本 14 亿 —— 拿它除空头股数
# 得 1348%、进"拥挤"档。watchlist 其余个股 11-29 实测最低 0.53 (SPCX 新股锁定期)
FLOAT_MIN_FRAC = 0.01
BORROW_STALE_DAYS = 4        # IBKR 文件日期老于此 (周五晚 → 周一 + 一个假日) = 断更
SNAPSHOT_NAME = "borrow_history.csv"
SNAPSHOT_FIELDS = ["date", "symbol", "fee", "rebate", "avail", "avail_plus", "asof"]

# 回测同档的数 (research/shortside_backtest.py: S&P 1500, 2022-06~2026-05 入场, 满 6 个月;
# 涨/跌 = 半年跑赢/跑输 S&P 1500 等权 30% 以上)。改阈值不会改这里 —— 这是那两档的实测
TIER_BACKTEST = {
    "偏高": "之后半年波动约 45% (空头 <5% 的票约 30%), 四成再跌 20% 以上, 涨或跌 30% 以上的各约 1/6",
    "拥挤": "之后半年波动约 52% (空头 <5% 的票约 30%), 四成再跌 20% 以上, 涨或跌 30% 以上的各约 1/5",
}


def note(s: dict) -> str:
    """报告段最后的说明; 档位阈值跟着 [settings] 走。"""
    return ("> 空头占流通股 = 空头股数 ÷ Yahoo 流通股 (多股份类/ADR 口径对不上时用总股本, "
            "ETF 用资产 ÷ 净值估算份额); 一年中位 / 一年分位 = 这只票自己过去一年 (24 期) 的"
            "空头中位数和现在排第几 (100 = 一年最高, 含持平; 按现在的股本折算, 上市不满半年不算); "
            "回补天数 = 空头股数 ÷ 日均成交量 (按平常成交量, 空头全部买回要几天); 较上期 = 空头股数"
            "比上一期 (FINRA 每月两期, 结算日后约 8 个交易日公布)。借券费 = IBKR 给自家客户的年化"
            "费率 (普通券约 0.25%), 可借 = IBKR 自己能借出的股数。个股按占比从高到低排, ETF/指数"
            "排后面: 它们的空头含申赎和对冲盘, 一期变动比个股大得多, 不分档、不出 ⚠️。"
            f"档位 (只给个股): 占比 ≥{s['short_pct_warn']:g}% 偏高、≥{s['short_pct_crowded']:g}% "
            f"拥挤, 表格里标档名; ⚠️ 只在进档那一期出 (跌破阈值 {s['short_pct_hyst']:g} 个百分点"
            "才算出档), 拥挤档又碰上回补长、券难借时每期都出。阈值按回测定 (research/"
            "shortside_backtest.py, S&P 1500 2022–26): 占比越高之后波动越大、涨跌两头的极端都更多"
            " —— 是风险提示, 不是方向, 更不是见底信号; 创一年新高、较上期大涨在占比低的票上跟普通票"
            "一样, 只当附注。只做提示, 不影响任何信号和票据。")


def _why(e: Exception) -> str:
    msg = str(e).splitlines()[0][:80] if str(e) else ""
    return f"{type(e).__name__}: {msg}" if msg else type(e).__name__


def shares_cn(n: int, plus: bool = False) -> str:
    """150000 -> "15万"; 2800000 -> "280万"; 2.2e8 -> "2.2亿"; plus -> 前面加 ">"。"""
    if n >= 100_000_000:
        s = f"{n / 1e8:.1f}".rstrip("0").rstrip(".") + "亿"
    elif n >= 10_000:
        s = f"{n / 1e4:.0f}万"
    else:
        s = f"{n:,}"
    return (">" if plus else "") + s


# --------------------------------------------------------------------------
# IBKR 借券费
# --------------------------------------------------------------------------

def parse_ibkr(text: str) -> tuple[dict[str, dict], str | None]:
    """usa.txt 全文 -> ({SYM: {"fee", "rebate", "avail", "avail_plus"}}, 文件时间
    "YYYY-MM-DD HH:MM" (美东) | None)。

    按表头的列名取值, 列顺序变了也不会读错列; 表头缺列或根本没有表头 = 格式变了,
    直接抛 (报告出一行 ⚠️), 不能静默读成一张空表。数字解析不了的行跳过。"""
    asof, cols, out = None, None, {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#BOF"):
            parts = line.split("|")
            if len(parts) >= 3:
                asof = f"{parts[1].replace('.', '-')} {parts[2][:5]}"
            continue
        if line.startswith("#SYM"):
            cols = [c.strip().lstrip("#") for c in line.split("|")]
            missing = [c for c in IBKR_COLUMNS if c not in cols]
            if missing:
                raise ValueError(f"IBKR 文件表头缺列: {', '.join(missing)}")
            continue
        if line.startswith("#"):
            continue                                  # #EOF|行数
        if cols is None:
            raise ValueError("IBKR 文件没有表头行 (#SYM|...)")
        f = dict(zip(cols, (c.strip() for c in line.split("|"))))
        avail_s = f.get("AVAILABLE", "")
        try:
            fee, rebate = float(f["FEERATE"]), float(f["REBATERATE"])
            avail = int(avail_s.lstrip(">").replace(",", ""))
        except (KeyError, ValueError):
            continue
        if f.get("SYM"):
            out[f["SYM"]] = {"fee": fee, "rebate": rebate, "avail": avail,
                             "avail_plus": avail_s.startswith(">")}
    if cols is None:
        raise ValueError("IBKR 文件没有表头行 (#SYM|...)")
    return out, asof


def fetch_ibkr(timeout: float, opener=urllib.request.urlopen) -> tuple[dict, str | None]:
    with opener(IBKR_URL, timeout=timeout) as f:
        return parse_ibkr(f.read().decode("latin-1"))


# --------------------------------------------------------------------------
# FINRA 空头股数
# --------------------------------------------------------------------------

def finra_request(symbols: list[str], today: date,
                  lookback: int = FINRA_LOOKBACK_DAYS) -> dict:
    return {"limit": max(200, len(symbols) * 30),
            "domainFilters": [{"fieldName": "symbolCode", "values": sorted(symbols)}],
            "dateRangeFilters": [{"fieldName": "settlementDate",
                                  "startDate": (today - timedelta(days=lookback)).isoformat(),
                                  "endDate": today.isoformat()}]}


def _post_json(url: str, body: dict, timeout: float):
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json",
                                          "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as f:
        raw = f.read()
    return json.loads(raw) if raw.strip() else []     # 没有匹配记录 = 空响应体


def fetch_finra(symbols: list[str], today: date, timeout: float,
                post=_post_json) -> list[dict]:
    got = post(FINRA_URL, finra_request(symbols, today), timeout)
    if isinstance(got, dict):                         # 200 但带错误体
        raise ValueError(got.get("message") or "FINRA 返回错误")
    return got


def parse_finra(records: list[dict]) -> dict[str, dict]:
    """FINRA 记录 -> {SYM: 最新一期 {"date", "si", "prev", "chg", "dtc", "split",
    "hist"}}, hist = 这只票全部期的 [(结算日, 空头股数, 拆股标记)] (按日期排, 给
    si_baseline 用)。chg (%) 用两期股数自己算; 上期为 0 或带拆股标记时 = None (拆股
    前后的股数不可比, 变化率没有意义)。dtc 也自己算 (空头股数 ÷ 日均成交量): FINRA 的
    daysToCoverQuantity 最低只写 1.00 —— 10/28 实测 DRAM 1,636 万 ÷ 3,261 万 = 0.50
    也写成 1.00 (上市以来 13 期全是 1.00), GLD 过去一年 25 期里 8 期是。没有日均量
    时才退回 FINRA 的值。"""
    latest, hist = {}, {}
    for r in records:
        sym, d = r.get("symbolCode"), r.get("settlementDate")
        if not sym or not d:
            continue
        si, prev = r.get("currentShortPositionQuantity"), r.get("previousShortPositionQuantity")
        split = bool(r.get("stockSplitFlag"))
        if si is not None:
            hist.setdefault(sym, {})[d] = (d, si, split)
        if sym in latest and latest[sym]["date"] >= d:
            continue
        adv = r.get("averageDailyVolumeQuantity")
        latest[sym] = {"date": d, "si": si, "prev": prev, "split": split,
                       "dtc": (si / adv if si is not None and adv
                               else r.get("daysToCoverQuantity")),
                       "chg": ((si / prev - 1) * 100
                               if si is not None and prev and not split else None)}
    for sym, v in latest.items():
        v["hist"] = sorted(hist.get(sym, {}).values())
    return latest


# --------------------------------------------------------------------------
# Yahoo 股本 (只当"空头占流通股"的分母)
# --------------------------------------------------------------------------

def shares_basis(info: dict) -> tuple[float | None, str | None]:
    """yfinance info -> (分母股数, 口径 "float" / "out" / "aum") 或 (None, None)。
    个股: 流通股; 流通股缺失、比总股本还大 (多股份类 / ADR 口径对不上), 或不到总股本
    的 FLOAT_MIN_FRAC (另一个股份类别的单位) 时用总股本。
    ETF: 资产 ÷ 净值 (yfinance 给 ETF 的 sharesOutstanding 是旧数)。"""
    if (info.get("quoteType") or "").upper() == "ETF":
        ta, nav = info.get("totalAssets"), info.get("navPrice")
        return (ta / nav, "aum") if ta and nav else (None, None)
    out, flt = info.get("sharesOutstanding"), info.get("floatShares")
    if flt and out and flt < out * FLOAT_MIN_FRAC:
        flt = None
    if flt and (not out or flt <= out):
        return flt, "float"
    return (out, "out") if out else (None, None)


def first_trade(info: dict) -> str | None:
    """yfinance info 的 firstTradeDateMilliseconds -> ISO 日期 (当前这只证券的上市日)。"""
    ms = info.get("firstTradeDateMilliseconds")
    try:
        return datetime.fromtimestamp(ms / 1000, timezone.utc).date().isoformat() if ms else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def last_split(info: dict) -> dict | None:
    """yfinance info 的 lastSplitDate (秒) + lastSplitFactor ("10:1" 拆股 / "1:10" 合股)
    -> {"date": ISO 日期, "ratio": 新股数 ÷ 旧股数}; 没拆过股或写坏了 = None。
    Yahoo 把分拆也记成拆股 (GE 2024-04 分拆 GE Vernova 记成 "1253:1000"), 分不出来,
    一样当拆股 —— 只用来让占比空一期 (split_pending), 不按它折算股数。"""
    try:
        new, old = (float(x) for x in str(info.get("lastSplitFactor")).split(":"))
        d = datetime.fromtimestamp(info["lastSplitDate"], timezone.utc).date()
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None
    return {"date": d.isoformat(), "ratio": new / old} if new > 0 and old > 0 else None


def split_cn(ratio: float) -> str:
    """新股数 ÷ 旧股数 -> "拆股 10:1" / "合股 1:10" (同 scanner 的拆股提示)。"""
    return f"拆股 {ratio:g}:1" if ratio >= 1 else f"合股 1:{1 / ratio:g}"


def fetch_shares(symbols: list[str], workers: int = 4, ticker_factory=None) -> dict:
    """-> {sym: {"shares", "basis", "since", "split"} | None}; since = 上市日 (截自身
    基准的历史用), split = 最近一次拆股 (last_split, 查结算日之后拆没拆过)。单只取不到
    = None (那一格显示 —), 不抛。"""
    if ticker_factory is None:
        import yfinance as yf
        ticker_factory = yf.Ticker

    def one(sym):
        try:
            info = ticker_factory(sym).info or {}
            n, basis = shares_basis(info)
        except Exception:       # noqa: BLE001
            return sym, None
        return sym, ({"shares": n, "basis": basis, "since": first_trade(info),
                      "split": last_split(info)} if n else None)

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        return dict(pool.map(one, symbols))


def split_pending(info: dict | None) -> dict | None:
    """FINRA 结算日之后才拆股/合股 -> 那次拆股 ({"date", "ratio"}); 否则 None。
    这时空头股数还是拆股前的口径, Yahoo 股本已是拆股后的, 相除差一个拆股比例 (1:10
    合股会把 10% 算成 100%) —— 占比和一年中位空到下一期 (PR #27 评审)。回补天数、
    较上期、一年分位都是 FINRA 自己的数相比, 口径一致, 照常显示。"""
    v = (info or {}).get("si") or {}
    sp = ((info or {}).get("shares") or {}).get("split")
    return sp if sp and v.get("date") and sp["date"] > v["date"] else None


def si_pct(info: dict | None) -> float | None:
    """空头占流通股 (%) = FINRA 空头股数 ÷ Yahoo 股本; 缺任一个、或结算日之后拆过股
    (两边口径不同, split_pending) = None。"""
    si = ((info or {}).get("si") or {}).get("si")
    sh = ((info or {}).get("shares") or {}).get("shares")
    if si is None or not sh or split_pending(info):
        return None
    return si / sh * 100


def _own_rows(info: dict | None) -> list[tuple] | None:
    """这只票自己可比的历史 [(结算日, 空头股数, 拆股标记)], 按日期排、最后一期 = 最新一期:
    最新结算日往前一年、上市日之后、最后一次拆股那期起 (理由见 si_baseline)。缺数据 = None。
    si_baseline 和 tier_entry 共用 —— 两边的"自己的过去"必须是同一段。"""
    v, sh = (info or {}).get("si"), (info or {}).get("shares")
    if not v or not sh or not v.get("hist") or v.get("si") is None:
        return None
    latest, since = date.fromisoformat(v["date"]), sh.get("since")
    rows = [r for r in v["hist"]
            if (latest - date.fromisoformat(r[0])).days < BASE_DAYS
            and r[0] <= v["date"] and (not since or r[0] >= since)]
    splits = [i for i, r in enumerate(rows) if r[2]]
    if splits:
        rows = rows[splits[-1]:]
    return rows


def si_baseline(info: dict | None) -> dict | None:
    """这只票**自己**过去一年的空头 -> {"median": 中位占比 % (结算日之后拆过股 =
    None, 见 split_pending), "rank": 现在排第几分位 (0-100, 100 = 一年最高, 含持平),
    "n": 期数, "new_high": 严格高于窗口里此前每一期}; 不满 BASE_MIN_N 期 = None。

    同样 17% 对 SOFI 和 NVDA 意义不同 (10/28: SOFI 一年中位 12.8%, NVDA 1.2%), 横比
    绝对值不如跟自己比。分母统一用现在的股本 (一年里大量增发/回购的票有偏差)。
    只取上市日之后的期 —— 代码会被重复使用: SPCX 在 2026-03 以前是一只 SPAC ETF,
    FINRA 历史里混着那只 ETF 的空头 (10/28 实测), 公司改名则不影响 (MSTR 2025-08
    改名, 不能按 FINRA 的公司名截)。拆股那一期之前的股数不可比, 也截掉。"""
    rows = _own_rows(info)
    if rows is None or len(rows) < BASE_MIN_N:
        return None
    v, sh = info["si"], info["shares"]
    xs = [r[1] for r in rows]
    # 分位 100 也包括跟此前最高持平 (连续几期不变、全是 0 都是 100), 只用来显示;
    # 新高旗标看 new_high (PR #27 评审)
    prior = [r[1] for r in rows if r[0] < v["date"]]
    return {"median": (None if split_pending(info)
                       else statistics.median(xs) / sh["shares"] * 100),
            "rank": sum(1 for x in xs if x <= v["si"]) / len(xs) * 100,
            "n": len(xs),
            "new_high": bool(prior) and v["si"] > max(prior)}


# --------------------------------------------------------------------------
# 档位 (只给个股; 阈值的依据见模块说明和 [settings] 的 short_pct_*)
# --------------------------------------------------------------------------

def _tier_walk(info: dict | None, s: dict) -> tuple[str | None, str | None]:
    """按这只票自己的历史 (_own_rows, 跟占比同一个分母) 逐期走两档的进出 -> (现在所在的档,
    最新一期刚进的档); 占比算不出 (缺股本、结算日之后拆过股) = (None, None)。

    占比 >= 阈值进档, 跌破 阈值 - short_pct_hyst 才出档 (滞回): 在 10% 上下来回跳的不会
    每期都报; 进了偏高档的票掉到 9.5% 还是偏高, 拥挤档掉到 19.5% 还是拥挤 —— 表格的档名、
    si_flag、squeeze_ready 都用这一个带滞回的档 (PR #33 评审: 原来表格和逼空判断按当期
    原始阈值, 跟"跌破阈值 1 个百分点才出档"的说法对不上)。窗口最早那期就在档的, 进档记在
    那一期 (早就在档, 不报); 新上市只有一期的, 在档就算进档。从偏高升到拥挤算进拥挤档;
    从拥挤掉回偏高不算进档。阈值之间的关系在 load_config 里校验 (拥挤 > 偏高, 滞回小于
    偏高阈值和两档间距), 所以在拥挤档时一定也在偏高档。"""
    if si_pct(info) is None:
        return None, None
    rows = _own_rows(info)
    if not rows:
        return None, None
    sh = info["shares"]["shares"]
    xs = [r[1] / sh * 100 for r in rows]
    state = {}
    for name, thr in (("拥挤", s["short_pct_crowded"]), ("偏高", s["short_pct_warn"])):
        inside, since = False, None
        for i, x in enumerate(xs):
            if not inside and x >= thr:
                inside, since = True, i
            elif inside and x < thr - s["short_pct_hyst"]:
                inside = False
        state[name] = (inside, inside and since == len(xs) - 1)
    for name in ("拥挤", "偏高"):
        inside, entered_now = state[name]
        if inside:
            return name, (name if entered_now else None)
    return None, None


def active_tier(info: dict | None, s: dict) -> str | None:
    """现在所在的档 "拥挤" / "偏高" / None (带滞回, 见 _tier_walk)。"""
    return _tier_walk(info, s)[0]


def tier_entry(info: dict | None, s: dict) -> str | None:
    """最新一期刚进的档 -> "拥挤" / "偏高"; 否则 None (不在档、早就在档、占比算不出)。"""
    return _tier_walk(info, s)[1]


def squeeze_ready(info: dict | None, s: dict) -> bool:
    """逼空条件齐了: 拥挤档 (active_tier)、回补 >= short_dtc_warn 天、难借券 (borrow_flag)
    三条同时成立。文献里逼空要条件叠加 —— 空头多、买回要好几天、券又难借; 借券费没有
    历史, 这条没回测。"""
    v = (info or {}).get("si") or {}
    return (active_tier(info, s) == "拥挤"
            and v.get("dtc") is not None and v["dtc"] >= s["short_dtc_warn"]
            and borrow_flag((info or {}).get("borrow"), s) is not None)


# --------------------------------------------------------------------------
# run
# --------------------------------------------------------------------------

def source_code(sym: str, source: str) -> str:
    """watchlist 代码 (Yahoo 写法) -> IBKR 借券文件 ("ibkr") / FINRA ("finra") 的写法。

    只换单字母股份类别后缀 (2026-11-29 两边实查): Yahoo "BRK-B" = IBKR "BRK B" =
    FINRA "BRKB", BF-B 同理。不换的话 BRK-B 两边都查不到, 报告天天说它"多半借不到"。
    优先股/权证这类多字母后缀 (BAC-PL) 各源写法没核过, 照原样。"""
    base, sep, cls = sym.partition("-")
    if not (sep and base and len(cls) == 1 and cls.isalpha()):
        return sym
    return f"{base} {cls}" if source == "ibkr" else f"{base}{cls}"


def run(symbols: list[str], today: date, timeout: float = 30.0,
        ibkr=fetch_ibkr, finra=fetch_finra, shares=fetch_shares) -> dict:
    """三个源各取一次 -> {
        "by_symbol": {sym: {"borrow": {...} | None, "si": {...} | None,
                            "shares": {...} | None}},
        "borrow_asof": IBKR 文件时间 | None,
        "si_date": 所有标的里最新的结算日 | None (单只的在 si["date"]),
        "errors": {"borrow" / "si" / "shares": 原因}}  (只有失败的源才有键)。
    代码不在文件/记录里 = 对应字段 None; 一个源失败不影响另外两个。
    查两个源时换成各自的写法 (source_code), 结果仍挂在 watchlist 代码下。"""
    meta = {"by_symbol": {s_: {"borrow": None, "si": None, "shares": None} for s_ in symbols},
            "borrow_asof": None, "si_date": None, "errors": {}}
    ib = {s_: source_code(s_, "ibkr") for s_ in symbols}
    fi = {s_: source_code(s_, "finra") for s_ in symbols}
    try:
        rows, meta["borrow_asof"] = ibkr(timeout)
        for s_ in symbols:
            meta["by_symbol"][s_]["borrow"] = rows.get(ib[s_])
    except Exception as e:      # noqa: BLE001
        meta["errors"]["borrow"] = _why(e)
    try:
        asked = sorted(set(fi.values()))
        si = parse_finra(finra(asked, today, timeout))
        for s_ in symbols:
            meta["by_symbol"][s_]["si"] = si.get(fi[s_])
        dates = [si[c]["date"] for c in asked if c in si]
        meta["si_date"] = max(dates) if dates else None
    except Exception as e:      # noqa: BLE001
        meta["errors"]["si"] = _why(e)
    try:
        got = shares(symbols)
        for s_ in symbols:
            meta["by_symbol"][s_]["shares"] = got.get(s_)
    except Exception as e:      # noqa: BLE001
        meta["errors"]["shares"] = _why(e)
    return meta


# --------------------------------------------------------------------------
# 旗标与提示行
# --------------------------------------------------------------------------

def borrow_flag(b: dict | None, s: dict) -> str | None:
    """难借券 (费率 >= short_fee_warn) 或可借很少 (< short_avail_warn 股) -> 原因; 否则 None。"""
    if not b:
        return None
    parts = []
    if b["fee"] >= s["short_fee_warn"]:
        parts.append(f"借券费 {b['fee']:.1f}%")
    if not b["avail_plus"] and b["avail"] < s["short_avail_warn"]:
        parts.append(f"可借只剩 {shares_cn(b['avail'])}股")
    return "、".join(parts) or None


def borrow_note(b: dict, why: str) -> str:
    """标的详情里的一行 (只在 borrow_flag 成立时)。"""
    return (f"⚠️ 难借券 (IBKR {why}): 做空拥挤 —— 期权按借券费压低了 forward, "
            "put 贵、call 便宜, 都不是白捡的; 历史上难借券的票后续收益偏差")


def carry_line(b: dict | None, gap: float | None = None, dte: int | None = None) -> str:
    """接在扫描器"持有成本异常"提示后面的一行: IBKR 的实际费率, 再按背离方向和期限
    核对借券能解释多少。gap = forward 反解现货 vs 日线收盘 (%), dte = 那份 forward 的
    到期天数; 缺了只给费率, 不归因。b=None = 代码不在 IBKR 文件里 (调用方保证 IBKR
    文件本身取到了)。

    光看费率过没过难借券阈值不能归因 (PR #27 评审): 借券成本只会压低 forward
    (F = S·e^((r-q-b)T)), 反解现货高于收盘跟借券无关; 低于收盘时按 费率 × dte/365
    折算 —— 5% 年化在 35 天只有约 -0.48%, 不到触发提示的 1.5%。折算值占到背离一半
    以上才说"主要来自借券成本"。"""
    if b is None:
        if gap is not None and gap > 0:
            return ("↳ IBKR 借券文件里没有这个代码 (多半借不到), 但反解现货高于收盘 —— "
                    "做空受限只会压低 forward, 这次背离另有原因 (除权/报价), 先核对再下单")
        return "↳ IBKR 借券文件里没有这个代码 —— 多半借不到, 背离可能就是做空受限"
    desc = (f"IBKR 借券费 {b['fee']:.2f}%, 可借 "
            f"{shares_cn(b['avail'], b['avail_plus'])}股")
    if gap is None or not dte:
        return f"↳ {desc}"
    if gap > 0:
        return (f"↳ {desc} —— 反解现货高于收盘, 借券成本只会压低 forward: 这次背离"
                "不是借券造成的 (除权/报价), 先核对再下单")
    implied = -b["fee"] * dte / 365
    if implied <= gap / 2:
        return (f"↳ {desc} —— 按 {dte} 天折算借券成本约 {implied:+.2f}%, 占了背离 "
                f"{gap:+.1f}% 的一半以上: 背离主要来自借券成本")
    return (f"↳ {desc} —— 按 {dte} 天折算借券成本只有约 {implied:+.2f}%, 不到背离 "
            f"{gap:+.1f}% 的一半: 主要原因不是借券 (股息/除权/报价), 先核对再下单")


def si_flag(info: dict | None, s: dict) -> str | None:
    """只给个股 (调用方按 kind 判断)。两种情况出一行 ⚠️ 的正文, 其余 None:
      - 最新一期刚进档 (tier_entry): "空头进入偏高档: ..."; 在档期间不再每期报, 表格里
        标档名 —— 不然 SOFI/COIN 这种常年 10% 以上的会天天亮成背景噪声;
      - 拥挤档且逼空条件齐了 (squeeze_ready): 每期都报 (少见, 也最该看)。
    一年中位/新高、较上期、回补天数、借券费都只是这一行的附注, 不再单独触发 (旧规则的
    四条任一就亮, 回测见模块说明)。"""
    v = (info or {}).get("si")
    if not v:
        return None
    tier, entered = _tier_walk(info, s)
    if tier is None:
        return None
    squeeze = squeeze_ready(info, s)
    if not entered and not squeeze:
        return None
    pct = si_pct(info)
    thr = s["short_pct_crowded"] if tier == "拥挤" else s["short_pct_warn"]
    # 进档那期占比一定 >= 阈值; 只因逼空条件报的那期可能落在滞回区里 (19.5% 还算拥挤), 不写阈值
    facts = [f"占流通股 {pct:.1f}%" + (f" (≥{thr:g}%)" if entered else "")]
    base = si_baseline(info)
    if base and base["median"] is not None:
        facts.append(f"一年中位 {base['median']:.1f}%")
    if base and base["new_high"]:
        facts.append("创一年新高")
    if v.get("chg") is not None:
        facts.append(f"较上期 {v['chg']:+.0f}%")
    if v.get("dtc") is not None:
        facts.append(f"回补 {v['dtc']:.1f} 天")
    if b := (info or {}).get("borrow"):
        facts.append(f"借券费 {b['fee']:.2f}%"
                     + ("" if b["avail_plus"] or b["avail"] >= s["short_avail_warn"]
                        else f"、可借只剩 {shares_cn(b['avail'])}股"))
    head = f"空头进入{entered}档" if entered else f"空头{tier}档"
    line = (f"{head}: {'、'.join(facts)} (FINRA {v['date'][5:]}) —— 回测同档: "
            f"{TIER_BACKTEST[tier]}; 是波动提示, 不是见底信号")
    if squeeze:
        line += "; 逼空条件齐了 (拥挤 + 回补长 + 券难借): 空头多、买回要好几天、券又难借, 涨起来会很急"
    return line


def si_jump(info: dict | None, s: dict) -> str | None:
    """空头单期大跳 -> 一行说明的正文 (报告里是 ℹ️, 不打 ⚠️); 否则 None。只给个股。
    较上期 >= short_jump_pct% 且多出的股数 >= short_jump_float_pct% 流通股 (占比小的票
    一期翻倍也只是零头)。回测里占比 <5% 的票单期 >= +50% 之后的波动、回撤跟普通票一样;
    常见原因是公司融资带来的对冲空头: 10/30 那期 META +166% = 10/26 远期出售 4000 万股
    (承销商的关联方借股卖出, Meta 2027-11 前交新股结清) + 强制可转换优先股的套利对冲。
    拆股那期 (较上期写"拆股") 和结算日之后拆过股 (split_pending) 都不算。"""
    v = (info or {}).get("si") or {}
    sh = ((info or {}).get("shares") or {}).get("shares")
    if (v.get("chg") is None or v["chg"] < s["short_jump_pct"] or not v.get("prev")
            or v.get("si") is None or not sh or split_pending(info)):
        return None
    add = v["si"] - v["prev"]
    if add / sh * 100 < s["short_jump_float_pct"]:
        return None
    return (f"空头单期 {v['chg']:+.0f}% (多出 {shares_cn(int(add))}股, 约占流通股 "
            f"{add / sh * 100:.1f}%) (FINRA {v['date'][5:]}) —— 单期大跳常见于增发、可转债、"
            "远期出售、并购套利带来的对冲空头, 不一定是有人看空; 先查同期的 8-K / 424B 公告")


# --------------------------------------------------------------------------
# 报告段
# --------------------------------------------------------------------------

def _stale(d: str | None, today: date, days: int) -> bool:
    try:
        return d is not None and (today - date.fromisoformat(d[:10])).days > days
    except ValueError:
        return False


def _md(d: str, ref: str | None) -> str:
    """跟 ref 同一年只写 MM-DD, 跨年写全 (免得跟表头的 MM-DD 撞上)。"""
    return d[5:] if ref and d[:4] == ref[:4] else d


KIND_LABEL = {"index": "指数", "etf": "ETF"}


TABLE_HEAD = ("| 标的 | 空头占流通股 | 一年中位 | 一年分位 | 回补天数 | 较上期 "
              "| 借券费 | 可借 |")
# 数字列显式右对齐 (--:): "较上期" 偶尔是"拆股"两个字, 靠数据推断会让整列翻成左对齐
TABLE_SEP = "|---|--:|--:|--:|--:|--:|--:|--:|"


def _row(sym: str, kind: str, info: dict | None, si_date: str | None = None,
         s: dict | None = None) -> str:
    """表格一行, 列见 TABLE_HEAD。缺的格子写 —。这只的结算日跟表头 (si_date) 不同时
    在代码后面注明它自己的结算日, 不然旧一期的数会被当成表头那一期; 结算日之后拆过股
    的注明那次拆股, 占比和一年中位写 — (split_pending) (都是 PR #27 评审)。个股在档的,
    占比后面写档名 ("17.5% 偏高") —— ⚠️ 只在进档那期出, 在档期间靠这一格。"""
    info = info or {}
    v, b = info.get("si") or {}, info.get("borrow")
    pct, base = si_pct(info), si_baseline(info)
    tier = active_tier(info, s) if s and kind == "stock" else None
    tags = [KIND_LABEL[kind]] if kind in KIND_LABEL else []
    if v.get("date") and si_date and v["date"] != si_date:
        tags.append(f"{_md(v['date'], si_date)} 结算")
    if sp := split_pending(info):
        tags.append(f"{_md(sp['date'], si_date)} {split_cn(sp['ratio'])}")
    label = f"{sym} ({', '.join(tags)})" if tags else sym
    chg = ("拆股" if v.get("split") else
           f"{v['chg']:+.0f}%" if v.get("chg") is not None else "—")
    cells = [label,
             (f"{pct:.1f}%" + (f" {tier}" if tier else "")) if pct is not None else "—",
             f"{base['median']:.1f}%" if base and base["median"] is not None else "—",
             f"{base['rank']:.0f}" if base else "—",
             f"{v['dtc']:.1f}" if v.get("dtc") is not None else "—",
             chg,
             f"{b['fee']:.2f}%" if b else "—",
             shares_cn(b["avail"], b["avail_plus"]) if b else "—"]
    return "| " + " | ".join(cells) + " |"


def report_block(items: list[tuple[str, str, dict | None]], meta: dict, s: dict,
                 today: date, notes: dict | None = None) -> list[str]:
    """[(symbol, kind, info)] -> 报告段落: 数据日期一行、每只一行的表格 (个股按空头占
    流通股从高到低, ETF/指数排后面)、⚠️ 旗标 / ℹ️ 单期大跳逐只、取数失败/缺记录各一条、
    说明。notes = {symbol: watchlist.toml 的 short_note} —— 手工记的结构性空头 (可转债、
    远期出售的对冲盘), 有就跟在那只后面出一行, 自动判断不出来的原因靠它。"""
    errors = meta.get("errors") or {}
    lines = ["## 空头面 (FINRA 空头股数 / IBKR 借券费)", ""]
    d, asof = meta.get("si_date"), meta.get("borrow_asof")

    def order(x):
        pct = si_pct(x[2])
        return (x[1] != "stock", -(pct if pct is not None else -1.0))
    rows = sorted([x for x in items if x[2] and (x[2].get("si") or x[2].get("borrow"))],
                  key=order)
    if rows:
        lines.append(f"- FINRA {d[5:] if d else '?'} 结算 (每月两期) · "
                     f"IBKR 借券 {asof[5:] + ' ET' if asof else '?'}")
        lines += ["", TABLE_HEAD, TABLE_SEP]
        lines += [_row(*x, d, s) for x in rows]
        lines.append("")
    if _stale(d, today, SI_STALE_DAYS):
        lines.append(f"- ⚠️ FINRA 最新一期是 {d}, 超过 {SI_STALE_DAYS} 天 —— 数据可能断更")
    else:
        # d 是所有标的里最新的结算日, 单只停在旧一期会被别的标的掩盖, 逐只再查
        for sym, _, info in rows:
            own = (info.get("si") or {}).get("date")
            if _stale(own, today, SI_STALE_DAYS):
                lines.append(f"- ⚠️ **{sym}** 的 FINRA 最新一期是 {own}, 超过 "
                             f"{SI_STALE_DAYS} 天 —— 表里它的空头数是旧的")
    for sym, _, info in rows:
        if sp := split_pending(info):
            lines.append(f"- ⚠️ **{sym}** {sp['date']} {split_cn(sp['ratio'])}, 在 FINRA 结算日 "
                         f"{info['si']['date']} 之后 —— 空头股数还是拆股前的口径, 占比和一年中位"
                         "空到下一期 (回补天数、较上期、一年分位照常)")
    if _stale(asof, today, BORROW_STALE_DAYS):
        lines.append(f"- ⚠️ IBKR 借券文件停在 {asof} —— 超过 {BORROW_STALE_DAYS} 天没更新")

    for sym, kind, info in rows:
        b = info.get("borrow")
        if why := borrow_flag(b, s):
            lines.append(f"- ⚠️ **{sym}** 难借券: {why} —— 做空拥挤, put 贵、call 便宜都不是白捡的")
        if kind == "stock":
            if why := si_flag(info, s):
                lines.append(f"- ⚠️ **{sym}** {why}")
            if why := si_jump(info, s):
                lines.append(f"- ℹ️ **{sym}** {why}")
        if memo := (notes or {}).get(sym):
            lines.append(f"- **{sym}** 空头备注: {memo}")

    for key, name in (("si", "FINRA 空头股数"), ("borrow", "IBKR 借券费"),
                      ("shares", "Yahoo 股本 (空头占流通股那一列)")):
        if key in errors:
            lines.append(f"- ⚠️ {name}取不到 ({errors[key]}) —— 只缺这一项, 下次扫描重试")
    if "si" not in errors:
        miss = [sym for sym, _, info in items if not (info or {}).get("si")]
        if miss:
            lines.append(f"- FINRA 没有记录: {', '.join(miss)}")
    if "borrow" not in errors:
        miss = [sym for sym, _, info in items if not (info or {}).get("borrow")]
        if miss:
            lines.append(f"- IBKR 借券文件里没有: {', '.join(miss)} (多半借不到)")
    if not items:
        lines.append("- 无 (没有标的)")
    if lines[-1] != "":
        lines.append("")
    lines += [note(s), ""]
    return lines


# --------------------------------------------------------------------------
# 快照 (IBKR 只给当下, 没有历史 —— 想看费率走势只能自己存; FINRA 有历史不用存)
# --------------------------------------------------------------------------

def snapshot_rows(by_symbol: dict, day: str, asof: str | None) -> list[dict]:
    rows = []
    for sym, info in by_symbol.items():
        b = (info or {}).get("borrow")
        if b:
            rows.append({"date": day, "symbol": sym, "fee": b["fee"],
                         "rebate": b["rebate"], "avail": b["avail"],
                         "avail_plus": int(b["avail_plus"]), "asof": asof or ""})
    return rows


def append_snapshot(rows: list[dict], path: Path) -> int:
    """追加到快照 CSV -> 新写入的行数。(date, symbol) 已有的跳过 (同 iv_history)。"""
    have = set()
    if path.exists():
        with path.open(newline="", encoding="utf-8") as f:
            have = {(r.get("date"), r.get("symbol")) for r in csv.DictReader(f)}
    new = [r for r in rows if (r["date"], r["symbol"]) not in have]
    if not new:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, SNAPSHOT_FIELDS, lineterminator="\n")
        if fresh:
            w.writeheader()
        w.writerows(new)
    return len(new)


# --------------------------------------------------------------------------

def main(argv: list[str]) -> int:
    from datetime import datetime
    import scanner          # 函数内 import: scanner 在模块级 import 了本模块
    settings, tickers = scanner.load_config()
    symbols = [a.upper() for a in argv] or list(tickers)
    today = datetime.now(scanner.ET).date()
    meta = run(symbols, today, timeout=settings["short_timeout_s"])
    items = [(s_, tickers.get(s_, {}).get("kind", "stock"), meta["by_symbol"][s_])
             for s_ in symbols]
    notes = {s_: tickers.get(s_, {}).get("short_note") for s_ in symbols}
    print("\n".join(report_block(items, meta, settings, today, notes)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
