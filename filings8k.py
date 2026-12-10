#!/usr/bin/env python3
"""非业绩 8-K 重大事件 + 增发/融资申报提醒 — 取数 / 分级 / 正文摘要.

只做提示, 不进状态机/门控/票据 (同 insider.py)。2026-11-16 用户拍板的默认:
  1. 只提示; 🔴 只在票据旁加一句"开仓前先读原文", 不暂停开仓。
  2. 7.01 / 8.01 只列一句正文摘要, 不触发晚间邮件 —— 光看 item 分不出
     回购/发债 和 产品新闻稿, 按正文分级要 LLM, droplet 上没有。
     例外 (2026-11-28): 正文里写明在卖股票 / 可转债 / 签 ATM 协议的升 🟠 (FINANCING_RE)。
  3. 外国发行人的 6-K (TSM) 没有 item 编号, 第一版不覆盖, 报告里写一行。

2026-11-28 增发提醒 (offerings.py 分级): 同一份 submissions 里的 424B 招股书补充和
S-3 储架注册也进这一段, 同一个"已报过"、同一封晚间邮件。分级见 offerings.py;
封面按申报编号缓存在 data/offering_cache.json。

分级 (item 是 SEC 8-K 表格的条目号, submissions JSON 的 items 字段直接给):
  🔴 紧急  1.03 破产 · 2.04 债务加速到期 · 2.06 减值 · 3.01 退市/不符合上市标准 ·
           4.01 换审计师 · 4.02 以前的财报不可依赖 · 5.01 控制权变更 ·
           5.02 里 CEO / CFO 离任 (读正文判断; 回顾一个多星期前旧事的句子不算)
  🟠 重要  1.01 / 1.02 重大协议签订/终止 · 2.01 并购/处置完成 · 2.03 新增债务 ·
           2.05 重组/裁员 · 3.02 未登记增发 · 3.03 股东权利变更 · 5.02 其他高管/董事变动
  ⚪ 摘要  7.01 Reg FD · 8.01 其他事项 —— 报告里一句正文, 不发邮件
  不显示   2.02 业绩 (财报日历 + sec-filing-downloader 已覆盖) · 5.07 投票结果 ·
           只有 9.01 附件 · 5.03 章程 等其余条目

2026-11-16 实测 watchlist 16 只个股近 365 天: 8-K 共 247 份, 2.02 有 65 次、
7.01/8.01 二百多次 (MSTR 一家 70 份, 几乎全是每周 BTC 买入公告 —— watchlist.toml
里 mute_8k 屏蔽, mNAV 模块已经在用这些数), 🔴 那一档一次都没出现。约 59% 在美东
收盘后受理、28% 在开盘前 —— 晚间 22:15 ET 那次检查能接住大头, 次日开盘报告兜底。

数据源 (与 insider.py 共用 SecClient / 代码表 / 同一份 submissions):
  - https://data.sec.gov/submissions/CIK##########.json   (items / 受理时间)
  - https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{doc}  (8-K 正文, 只在要摘要时拉)

命令行:
    SEC_EMAIL=you@example.com .venv/bin/python filings8k.py [SOFI MSTR ...]
"""
from __future__ import annotations

import html
import re
import sys
import urllib.error
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import insider
import offerings
import sched13d
from insider import SecClient, SecUnavailable, _load_json, _save_json

ET = ZoneInfo("America/New_York")

DOC_URL = insider.DOC_URL
SUBMISSIONS_URL = insider.SUBMISSIONS_URL

URGENT_ITEMS = {
    "1.03": "破产/接管",
    "2.04": "债务加速到期",
    "2.06": "资产减值",
    "3.01": "退市/不符合上市标准",
    "4.01": "更换审计师",
    "4.02": "以前的财报不可依赖",
    "5.01": "控制权变更",
}
IMPORTANT_ITEMS = {
    "1.01": "签订重大协议",
    "1.02": "终止重大协议",
    "2.01": "并购/处置完成",
    "2.03": "新增直接债务",
    "2.05": "重组/裁员",
    "3.02": "未登记增发",
    "3.03": "股东权利变更",
    "5.02": "高管/董事变动",
}
HEADLINE_ITEMS = {
    "7.01": "Reg FD 披露",
    "8.01": "其他事项",
}
TIER_ORDER = {"urgent": 0, "important": 1, "headline": 2}
TIER_MARK = {"urgent": "🔴", "important": "🟠", "headline": "⚪"}
ITEM_RE = re.compile(r"^\d\.\d\d$")

FORMS = ("8-K", "8-K/A")
FOREIGN_FORMS = ("6-K", "6-K/A", "20-F", "40-F")
WINDOW_DAYS = 7             # 报告里列近 7 天的; 新申报也只认 7 天内的
FETCH_LOOKBACK_DAYS = 10    # 按申报日拉正文: 窗口 + 周末/假日余量
MAX_FETCH_PER_RUN = 40      # 单次运行最多拉多少份正文 (首次跑约 5-10 份)
MAX_CONSECUTIVE_FAILS = 3
SNIPPET_CHARS = 220
CACHE_KEEP_DAYS = 60
SEEN_KEEP_DAYS = 60
PARSE_VERSION = 3          # 改了 item_sections 的切法就加 1, 旧缓存自动重拉

CACHE_NAME = "8k_cache.json"
SEEN_NAME = "8k_seen.json"          # 8-K 和增发申报共用 (都按申报编号)
OFFER_CACHE_NAME = "offering_cache.json"
D13_CACHE_NAME = "13d_cache.json"     # 13D 摘要 (按申报编号; 不是这只票的也记, 免得重拉)

# 增发占总股本的分母 (offerings.dilution)。只在出现 🟠 增发时才拉, 按 CIK 缓存一个月。
# 2026-11-30 实测 watchlist 20 只个股: dei 封面股数 14 只有; GOOG/META/HOOD/MSTR/COIN/
# SPCX 多类股 (封面按类分报, companyconcept 不收带维度的数) 404, 退到当季基本加权
# 股数 —— 所有类加总 (GOOG 121.7 亿)。BRK-B 两个都停在 2011/2015 (同样按类分报),
# 超过 SHARES_MAX_AGE_DAYS 的当没有。TSLA 封面 39.5 亿 vs 加权 32.4 亿 —— 封面含未归属
# 的限制性股票; 稀释看的是法定流通股, 所以封面优先。
SHARES_NAME = "shares_out.json"
CONCEPT_URL = "https://data.sec.gov/api/xbrl/companyconcept/CIK{cik:010d}/{tax}/{con}.json"
SHARES_CONCEPTS = (("dei", "EntityCommonStockSharesOutstanding", "cover"),
                   ("us-gaap", "WeightedAverageNumberOfSharesOutstandingBasic", "weighted"))
SHARES_FORMS = ("10-Q", "10-K", "10-Q/A", "10-K/A", "20-F", "40-F")
SHARES_REFRESH_DAYS = 30
SHARES_MAX_AGE_DAYS = 400
SHARES_COVER_STALE_DAYS = 120   # 封面股数比这旧 -> 再看加权股数, 取新的
MAX_SHARES_FETCH_PER_RUN = 10   # 股本请求单独计数, 不占 MAX_FETCH_PER_RUN
MAX_13D_FETCH_PER_RUN = 10      # 13D XML 也单独计数: 不能挤掉 8-K 正文 / 增发封面 (#49 评审)

# 7.01/8.01 里的融资公告 -> 升 🟠 (2026-11-28 增发提醒)。144A 可转债、"先发 8-K 后补
# 招股书"的增发, 最早 (有时唯一) 的 SEC 信号就是这两条: HOOD 2026-06-23 盘前的 8.01
# "commencement and pricing of a private offering of $2.0 billion ... convertible senior
# notes" (没有 424B); SOFI 2025-12-04 晚上的 8.01 宣布并定价 $1.5B 增发, 424B3 到次日
# 收盘后才交。只认股票类 (普通股 / 可转债 / 强制可转换优先股 / ATM 协议), 纯发债不升
# (交割那份 2.03 照样 🟠)。按句判: 同一句里有回购 / 要约 / 分红 / 已完成 / IPO 的不算。
# 2026-11-28 用近一年 watchlist 个股的 64 份 7.01/8.01 校过 (MSTR 屏蔽了这两条, 不算):
# 升了 7 份, 全是真的 —— 上面两份 + RKLB 三次 ATM 协议 + GOOG 6/4 承销协议 + META 11/5
# 远期增发超额配售; 发债、并购、诉讼、迁址的 57 份都没升。不排除"已完成"会多出 SOFI
# 12/8 的交割通知 (同一笔增发报第二遍), 不排除 IPO 会多出 SPCX 6/15 上市后那份
_FIN_ACT = (r"(?:public|underwritten|registered|private|proposed|secondary|follow-on|direct)"
            r"\s+offering|offering\s+of|intends?\s+to\s+offer|offer\s+(?:and\s+sell|for\s+sale)"
            r"|(?:commencement|launch|pricing)\s+of|priced\s+(?:its|the|an|a)\b"
            r"|agreed\s+to\s+(?:issue\s+and\s+)?sell")
_FIN_SEC = (r"convertible\s+(?:senior\s+)?(?:notes|debentures)|exchangeable\s+(?:senior\s+)?notes"
            r"|common\s+stock|ordinary\s+shares|depositary\s+shares|mandatory\s+convertible"
            r"|preferred\s+stock|capital\s+stock")
# 动作和证券之间允许数字里的小数点 ("$2.0 billion" / "0.00% convertible"), 不许跨句号
FINANCING_RE = re.compile(
    rf"(?:{_FIN_ACT})(?:[^.;]|(?<=\d)\.(?=\d)){{0,160}}?(?:{_FIN_SEC})"
    r"|equity\s+distribution\s+agreement|at[- ]the[- ]market\s+(?:offering|program|equity|sales)"
    r"|open\s+market\s+sale\s+agreement", re.I)
_FIN_EXCL_RE = re.compile(
    r"tender\s+offer|exchange\s+offer|repurchas|buyback|redemption|redeem|dividend"
    r"|\b(?:completed|closed|closing|consummated)\b|\bIPO\b|initial\s+public\s+offering", re.I)

# 5.02 里 CEO / CFO 离任 -> 升 🔴。离任动词和 CEO/CFO 必须在**同一句**里:
# 2026-11-16 用近 150 天真实申报校过 —— 按整段判, 6 条命中里 4 条是误报
# (首席会计官退休、正文另一句提到 CFO / 新董事履历里"曾任某公司 CEO" /
# CFO 卸下兼任的会计官 / CEO 交接后补报薪酬); 按句判只剩 NVDA (CEO 辞职)
# 和 MSTR (CFO 辞职) 两条真的
_DEPART_RE = re.compile(
    r"\bresign|\bretire|\bdepart|\bterminat|\bstep(?:s|ped|ping)?\s+down"
    r"|\bwill\s+not\s+stand|\bseparat(?:e|ion)\s+from", re.I)
_CXO_RE = re.compile(r"chief\s+executive|chief\s+financial|\bCEO\b|\bCFO\b", re.I)
# 回顾旧离任 -> 不升 🔴 (2026-12-10): NVDA 12-09 盘后那份只有 5.02(e) 薪酬, 第二句回顾
# "Huang ... resigned on November 11, 2026" (一个月前, 当时那份 8-K 已经 🔴 报过), 同句
# 规则照样命中, 邮件标成"CEO/CFO 离任"。8-K 要在事件后 4 个工作日内交, 所以句子里写明的
# 日期**全都**早于申报日 RECAP_DAYS 天以上 = 旧事回顾; "As previously disclosed /
# announced / reported" 开头的句子同理。句子里没写日期的照旧按离任算 (宁可多报)
RECAP_DAYS = 10             # 4 个工作日 + 周末 + 假日余量
_RECAP_RE = re.compile(r"\bpreviously\s+(?:disclosed|announced|reported)", re.I)
_MONTHS = ("january february march april may june july august september october "
           "november december").split()
_DATE_RE = re.compile(r"\b(" + "|".join(_MONTHS) + r")\s+(\d{1,2}),\s*(\d{4})", re.I)
# 5.02 没有离任时, 摘要优先用提到 CEO/CFO 任免的那句 (复任、任命、临时 CEO), 不用
# "Committee approved certain compensation changes …" 这种第一句套话
_APPOINT_RE = re.compile(r"\bappoint|\breinstat|\belect(?:ed|ion)\b|\bnamed\b|\bpromot"
                         r"|\bsucceed|\bsuccessor|\binterim\b", re.I)

# 官方条目标题 —— 摘要前去掉 (公司写法有出入: 大小写、"Material Agreement"
# 少个 Definitive, 所以按词表匹配, 不按全文)
ITEM_TITLES = {
    "1.01": "Entry into a Material Definitive Agreement",
    "1.02": "Termination of a Material Definitive Agreement",
    "1.03": "Bankruptcy or Receivership",
    "2.01": "Completion of Acquisition or Disposition of Assets",
    "2.03": "Creation of a Direct Financial Obligation or an Obligation under an "
            "Off-Balance Sheet Arrangement of a Registrant",
    "2.04": "Triggering Events That Accelerate or Increase a Direct Financial "
            "Obligation or an Obligation under an Off-Balance Sheet Arrangement",
    "2.05": "Costs Associated with Exit or Disposal Activities",
    "2.06": "Material Impairments",
    "3.01": "Notice of Delisting or Failure to Satisfy a Continued Listing Rule "
            "or Standard; Transfer of Listing",
    "3.02": "Unregistered Sales of Equity Securities",
    "3.03": "Material Modification to Rights of Security Holders",
    "4.01": "Changes in Registrant's Certifying Accountant",
    "4.02": "Non-Reliance on Previously Issued Financial Statements or a Related "
            "Audit Report or Completed Interim Review",
    "5.01": "Changes in Control of Registrant",
    "5.02": "Departure of Directors or Certain Officers; Election of Directors; "
            "Appointment of Certain Officers; Compensatory Arrangements of Certain Officers",
    "7.01": "Regulation FD Disclosure",
    "8.01": "Other Events",
}

# 套话句: 7.01 几乎每份都有"本条及附件 99.1 不视为已提交 (Section 18)..."。
# 两档: 硬套话一律去掉; "附件 99.x 随附"那句只在还有别的句子时才去掉 ——
# COHR 的 7.01 除了"业绩说明会幻灯片作为 99.2 附上"就没别的话了
_BOILER_RE = re.compile(
    r"Section\s+18|incorporated\s+by\s+reference|shall\s+not\s+be\s+deemed"
    r"|forward[- ]looking", re.I)
_EXHIBIT_RE = re.compile(
    r"(?:is|are)\s+(?:being\s+)?furnished|attached\s+(?:hereto\s+)?as\s+Exhibit"
    r"|filed\s+(?:herewith\s+)?as\s+Exhibit", re.I)
HEADING_CHARS = 60          # 短于这个的"句子"多半是小标题 ("CFO Transition;"), 并入下一句
_ABBR = {"inc", "corp", "co", "ltd", "mr", "ms", "mrs", "dr", "no", "jr", "sr",
         "st", "llc", "plc", "u.s", "n.a", "l.p", "vs", "etc", "approx"}


# --------------------------------------------------------------------------
# Parsing (pure)
# --------------------------------------------------------------------------

_TAG_RE = re.compile(r"<(script|style)\b.*?</\1\s*>|<[^>]+>", re.I | re.S)
_WS_RE = re.compile(r"\s+")
_ITEM_HEAD_RE = re.compile(r"\bItem\s*(\d)\s*\.\s*(\d\d)\b\.?", re.I)
_END_RE = re.compile(r"\bSIGNATURES?\b|\bForward[- ]Looking\s+Statements\b")


def html_text(raw: bytes) -> str:
    """8-K 正文 (HTML / iXBRL) -> 单行纯文本。不引第三方解析库: 只要文字。"""
    s = raw.decode("utf-8", errors="replace")
    s = _TAG_RE.sub(" ", s)
    return _WS_RE.sub(" ", html.unescape(s)).strip()


def _inline_ref(text: str, start: int) -> bool:
    """"this Item 7.01" / "under Item 2.03" —— 前一个词小写开头 = 句中引用,
    不是条目标题 (标题前面是复选框 ☐、句号或另一段的结尾)。RKLB 的 7.01
    就是这样被切成了"…and in Exhibit 99.1 is not being filed…"套话。"""
    m = re.search(r"([^\s]+)\s*$", text[max(0, start - 40):start])
    if not m:
        return False
    prev = m.group(1)
    # "…any such filing. Item 8.01" —— 前一句以小写词结尾, 但有句号 = 新标题
    return prev[0].islower() and prev[-1] not in ".;:"


def item_sections(text: str) -> dict[str, str]:
    """{'5.02': 这一条下面的正文, ...}。

    同一个 item 号出现多次 (目录、交叉引用 "see Item 2.03 above") 时取最长
    那段 —— 真正的正文段落总比引用长。每段截到下一个 Item 标题 / 签名为止。"""
    heads = [m for m in _ITEM_HEAD_RE.finditer(text)
             if not _inline_ref(text, m.start())]
    out: dict[str, str] = {}
    for k, m in enumerate(heads):
        num = f"{m.group(1)}.{m.group(2)}"
        end = heads[k + 1].start() if k + 1 < len(heads) else len(text)
        body = text[m.end():end]
        stop = _END_RE.search(body)
        if stop:
            body = body[:stop.start()]
        body = body.strip(" .:-—–")
        if len(body) > len(out.get(num, "")):
            out[num] = body
    return out


def strip_title(body: str, item: str) -> str:
    """去掉开头的官方条目标题 ("Other Events." / "Departure of Directors or …")。

    按标题的词表逐词吃 (每个词最多用标题里出现的次数, 不分大小写, 跳过标点),
    遇到不在词表里的词或标题后的句号就停 —— 公司写法有出入也能去干净, 又
    不会把正文第一句 "On November 11, …" 吃掉。"""
    title = ITEM_TITLES.get(item)
    if not title:
        return body
    budget: dict[str, int] = {}
    for w in re.findall(r"[A-Za-z'’-]+", title):
        budget[w.lower()] = budget.get(w.lower(), 0) + 1
    pos = matched = 0
    for m in re.finditer(r"[A-Za-z'’-]+|\S", body):
        tok = m.group()
        if tok[0].isalpha():
            k = tok.lower()
            if budget.get(k, 0) <= 0:
                break
            budget[k] -= 1
            matched += 1
            pos = m.end()
        elif tok in ".;:,-—–":
            pos = m.end()
            if tok == "." and matched >= 2:
                break
        else:
            break
    return body[pos:].lstrip(" .;:,-—–") if matched >= 2 else body


def sentences(text: str) -> list[str]:
    """按句号/分号切句; 人名缩写 ("Emma N.")、Inc. / Mr. 之类不算句末。"""
    out, start = [], 0
    for m in re.finditer(r"[.;]\s+(?=[(“\"A-Z0-9•])", text):
        w = re.search(r"([A-Za-z.]+)$", text[start:m.start()])
        word = (w.group(1) if w else "").lower().strip(".")
        if len(word) == 1 or word in _ABBR:
            continue
        out.append(text[start:m.start() + 1].strip())
        start = m.end()
    tail = text[start:].strip()
    if tail:
        out.append(tail)
    return out


def snippet(body: str, item: str = "", n: int = SNIPPET_CHARS) -> str:
    """正文的头一两句 (去标题、去套话), 不超过 n 字符。"""
    sents = [s for s in sentences(strip_title(body, item)) if not _BOILER_RE.search(s)]
    sents = [s for s in sents if not _EXHIBIT_RE.search(s)] or sents
    acc = ""
    for s in sents:
        if len(acc) < HEADING_CHARS:
            acc = f"{acc} {s}".strip()
        elif len(acc) + 1 + len(s) <= n:
            acc += " " + s
        else:
            break
    if len(acc) <= n:
        return acc
    cut = acc[:n]
    sp = cut.rfind(" ")
    return (cut[:sp] if sp > n * 0.6 else cut).rstrip(" ,;:") + "…"


def _dates_in(s: str) -> list[date]:
    out = []
    for m in _DATE_RE.finditer(s):
        try:
            out.append(date(int(m.group(3)), _MONTHS.index(m.group(1).lower()) + 1,
                            int(m.group(2))))
        except ValueError:
            pass
    return out


def is_recap(s: str, filed: str | None) -> bool:
    """这一句是在回顾以前已经报过的事 (见 RECAP_DAYS)。filed = 申报日 YYYY-MM-DD。"""
    if _RECAP_RE.search(s):
        return True
    if not filed:
        return False
    try:
        cut = date.fromisoformat(filed) - timedelta(days=RECAP_DAYS)
    except ValueError:
        return False
    ds = _dates_in(s)
    return bool(ds) and max(ds) < cut


def cxo_departure_sentence(body: str, filed: str | None = None) -> str | None:
    """同一句里既有离任动词, 又有 CEO/CFO, 且不是回顾旧事 -> 那一句; 没有 = None。"""
    for s in sentences(body):
        if _DEPART_RE.search(s) and _CXO_RE.search(s) and not is_recap(s, filed):
            return s
    return None


def cxo_departure(body: str, filed: str | None = None) -> bool:
    return cxo_departure_sentence(body, filed) is not None


def comp_only_502(body: str) -> bool:
    """5.02 正文只有 (e) 段 (薪酬安排), 没有 (b)/(c)/(d) 的离任/任命/选举。"""
    marks = set(re.findall(r"(?:^|[\s.;])\(([b-e])\)\s", " " + body))
    return marks == {"e"}


def cxo_change_sentence(body: str) -> str | None:
    """5.02 里提到 CEO/CFO 任免 (复任、任命、临时) 的第一句, 给摘要用。"""
    for s in sentences(strip_title(body, "5.02")):
        if _CXO_RE.search(s) and _APPOINT_RE.search(s):
            return s
    return None


def financing_sentence(body: str) -> str | None:
    """7.01/8.01 正文里第一句股票类融资公告; 没有 = None。"""
    for s in sentences(body):
        if FINANCING_RE.search(s) and not _FIN_EXCL_RE.search(s):
            return s
    return None


def parse_items(raw: str, mute=()) -> list[str]:
    return [x.strip() for x in (raw or "").split(",")
            if x.strip() and x.strip() not in mute]


def classify(items: list[str], sections: dict[str, str] | None,
             filed: str | None = None) -> dict | None:
    """-> {"tier", "labels": [(item, 中文名, 级别)], "cxo": bool,
    "fin": {item: 融资公告那一句}, "hit": {item: 摘要该用的那一句}} 或 None (不显示)。
    filed = 申报日 (YYYY-MM-DD), 用来认出回顾旧离任的句子; None = 只认"previously"。

    sections=None = 正文没取到: 5.02 没法判断 CEO/CFO, 按 🟠 处理并由调用方
    标"正文未取到"; 7.01/8.01 也没法判断是不是融资公告, 照 ⚪。"""
    labels = []
    cxo = False
    fin: dict[str, str] = {}
    hit: dict[str, str] = {}
    for it in items:
        if it in URGENT_ITEMS:
            labels.append((it, URGENT_ITEMS[it], "urgent"))
        elif it == "5.02":
            body = (sections or {}).get("5.02", "")
            dep = cxo_departure_sentence(body, filed) if body else None
            cxo = dep is not None
            if cxo:
                hit[it] = dep
                labels.append((it, "CEO/CFO 离任", "urgent"))
                continue
            key = cxo_change_sentence(body) if body else None
            if key:
                hit[it] = key
            labels.append((it, "高管薪酬" if body and comp_only_502(body)
                           else IMPORTANT_ITEMS[it], "important"))
        elif it in IMPORTANT_ITEMS:
            labels.append((it, IMPORTANT_ITEMS[it], "important"))
        elif it in HEADLINE_ITEMS:
            s = financing_sentence(sections.get(it, "")) if sections else None
            if s:
                fin[it] = s
                labels.append((it, "融资公告", "important"))
            else:
                labels.append((it, HEADLINE_ITEMS[it], "headline"))
    if not labels:
        return None
    tier = min((lv for _i, _n, lv in labels), key=TIER_ORDER.__getitem__)
    return {"tier": tier, "labels": labels, "cxo": cxo, "fin": fin, "hit": {**hit, **fin}}


def pick_snippet(labels, sections: dict[str, str] | None,
                 fin: dict[str, str] | None = None) -> str:
    """优先最高级别那条 item 的正文; 升级成融资公告 / CEO·CFO 离任的条目、以及
    提到 CEO/CFO 任免的 5.02 用命中的那一句 (fin = classify 的 "hit"; 第一句常是
    "As previously disclosed …" 的背景交代或"批准了某些薪酬变动"的套话)。
    都没有正文 = ''。"""
    if not sections:
        return ""
    for it, _n, _lv in sorted(labels, key=lambda x: TIER_ORDER[x[2]]):
        body = (fin or {}).get(it) or sections.get(it)
        if body:
            s = snippet(body, it)
            if s:
                return s
    return ""


def accepted_et(raw: str) -> str:
    """'2026-10-27T11:02:59.000Z' (UTC) -> '10-27 07:02 ET'。解析失败 = ''。"""
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(ET)
    except (ValueError, AttributeError):
        return ""
    return f"{dt:%m-%d %H:%M} ET"


def timing_label(raw: str) -> str:
    """盘前 / 盘中 / 盘后 —— 决定价格反应在哪个交易日。"""
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(ET)
    except (ValueError, AttributeError):
        return ""
    hm = dt.hour * 60 + dt.minute
    if hm < 9 * 60 + 30:
        return "盘前"
    if hm < 16 * 60:
        return "盘中"
    return "盘后"


# --------------------------------------------------------------------------
# Persistence
# --------------------------------------------------------------------------

def prune_cache(cache: dict, today: date, keep_days: int | None = None) -> dict:
    cut = (today - timedelta(days=keep_days or CACHE_KEEP_DAYS)).isoformat()
    return {k: v for k, v in cache.items() if v.get("filed", "") >= cut}


def prune_seen(seen: dict, today: date, keep_days: int = SEEN_KEEP_DAYS) -> dict:
    cut = (today - timedelta(days=keep_days)).isoformat()
    return {k: v for k, v in seen.items() if v >= cut}


# --------------------------------------------------------------------------
# Fetch
# --------------------------------------------------------------------------

def pick_shares(concept: dict, today: date) -> dict | None:
    """companyconcept JSON -> 最近一期 {"shares", "end"} (pure)。

    同一期末有季度和年初至今两条 (加权股数) 时取区间最短的那条; 期末超过
    SHARES_MAX_AGE_DAYS 天 = 没有 (BRK-B 停在 2011)。"""
    rows = [r for v in (concept.get("units") or {}).values() for r in v
            if r.get("form") in SHARES_FORMS and r.get("val") and r.get("end")]
    if not rows:
        return None
    end = max(r["end"] for r in rows)
    if end < (today - timedelta(days=SHARES_MAX_AGE_DAYS)).isoformat():
        return None
    r = max((r for r in rows if r["end"] == end),
            key=lambda r: (r.get("start", ""), r.get("filed", "")))
    return {"shares": int(r["val"]), "end": end}


def shares_outstanding(client, cik: int, today: date, cache: dict,
                       budget: list[int]) -> dict | None:
    """一个发行人的股本 {"shares", "end", "src"} —— 缓存一个月; 取不到 = None.

    404 (多类股公司没有 dei 封面股数) 是正常情况, 换下一个口径; 网络错不进缓存
    (下次再试), 也不算 SEC 挂了 —— 这只是一句附加说明。封面股数期末超过
    SHARES_COVER_STALE_DAYS 天时也看加权股数, 取期末新的那个 (IREN 的封面股数只在
    10-Q 上有, 停在 4/30; 9/30 的加权股数多 11%, 回测 2026-11-30)。"""
    key = str(cik)
    ent = cache.get(key)
    if ent and ent.get("fetched", "") >= (today - timedelta(days=SHARES_REFRESH_DAYS)).isoformat():
        return ent.get("value")
    stale = (today - timedelta(days=SHARES_COVER_STALE_DAYS)).isoformat()
    value = None
    for tax, con, src in SHARES_CONCEPTS:
        # 预算用完 / 取数失败: 手上有 (旧的封面股数) 就先用, 都不进缓存 —— 下次再试
        if budget[0] <= 0:
            return value
        budget[0] -= 1
        try:
            got = pick_shares(client.get_json(CONCEPT_URL.format(cik=cik, tax=tax, con=con)), today)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            return value
        except Exception:       # noqa: BLE001 — 附加说明, 任何失败都只是不显示
            return value
        if got and (value is None or got["end"] > value["end"]):
            value = dict(got, src=src)
        if value and value["end"] >= stale:
            break
    cache[key] = {"fetched": today.isoformat(), "value": value}
    return value


def offer_event(form: str, acc: str, filed: str, accepted_raw: str, url: str,
                info: dict | None) -> dict:
    """一份 424B / S-3 -> 与 8-K 同形状的事件 (src="offering", 没有条目号)。

    封面没取到的 424B (info=None) 标 pending: 分不出发股还是发债, 先按 ⚪ 列,
    不记"已报过" —— 下次扫描拉到封面、定了级别, 才按新申报报 (🟠 就进晚间邮件)。"""
    tier, label, detail = offerings.classify(form, info, filed)
    return {"acc": acc, "form": form, "filed": filed,
            "accepted": accepted_et(accepted_raw), "timing": timing_label(accepted_raw),
            "items": [], "url": url, "amend": form.endswith("/A"),
            "tier": tier, "labels": [("", label, tier)], "cxo": False,
            "snippet": detail, "body_missing": False, "src": "offering",
            "pending": info is None and form in offerings.PROSPECTUS_FORMS}


def d13_event(form: str, acc: str, filed: str, accepted_raw: str, url: str,
              summ: dict | None) -> dict:
    """一份 Schedule 13D -> 与 8-K 同形状的事件 (src="13d")。summ=None = 原文没取到:
    先按 ⚪ 列、标 pending (不记已报过, 下次拉到再定级)。"""
    if summ is None or summ.get("error"):
        tier, label = "headline", "13D 大股东申报"
        detail = ("原文没取到, 下次扫描补齐" if summ is None
                  else f"原文解析失败 ({summ['error']}), 看原文")
    else:
        tier, label, detail = summ["tier"], summ["label"], summ["detail"]
    return {"acc": acc, "form": form.replace("SCHEDULE ", ""), "filed": filed,
            "accepted": accepted_et(accepted_raw), "timing": timing_label(accepted_raw),
            # 13D/A 是例行修正, 不加 "(修正)"
            "items": [], "url": url, "amend": False,
            "tier": tier, "labels": [("", label, tier)], "cxo": False,
            "snippet": detail, "body_missing": False, "src": "13d",
            # 没取到 / 解析失败都不记"已报过", 下次重拉后再按级别报
            "pending": summ is None or bool(summ.get("error"))}


def _parse13d(raw: bytes) -> dict:
    """XML -> parse_xml 的结果 (和哪只票无关, 可以按申报编号缓存); XML 坏了 ->
    {"error": ...} (不往上抛: 一份坏 XML 不能拖垮这只票的 8-K)。"""
    try:
        return sched13d.parse_xml(raw)
    except Exception as e:      # noqa: BLE001
        return {"error": type(e).__name__}


def _summ13d(doc: dict, cik: int) -> dict:
    """缓存的解析结果 + 这只票 -> 摘要; 不是这只票的 -> {"skip": True}。

    按票现算、不进缓存 (#49 评审): 同一份 13D 会出现在申报人和被持有方两家的
    submissions 里 (KO 持 Monster), 缓存"对某只票的结论"会让另一只票拿到错的结果。"""
    if doc.get("error"):
        return doc
    try:
        summ = sched13d.summarize(doc, cik)
    except Exception as e:      # noqa: BLE001
        return {"error": type(e).__name__}
    if summ is None:
        return {"skip": True}
    summ.pop("actions", None)
    return summ


def events_for(client, cik: int, today: date, cache: dict, budget: list[int],
               mute=(), offer_cache: dict | None = None, *,
               shares_cache: dict | None = None, shares_budget: list[int] | None = None,
               price: float | None = None,
               d13_cache: dict | None = None,
               d13_budget: list[int] | None = None) -> tuple[list[dict], dict]:
    """一个发行人近 WINDOW_DAYS 天、要显示的 8-K 和增发申报 (新的在前).

    offer_cache=None = 不看增发 (424B / S-3); d13_cache=None = 不看 13D。
    shares_cache 给了才算 🟠 增发占总股本
    (只在真有 🟠 增发时拉股本); price = 现价, 封面没价格时把金额折成股数。
    -> (events, status); status =
    {"missing": 8-K 正文 / 424B 封面没拉到的份数,
    "foreign": 窗口内只有 6-K/20-F 没有 8-K (外国发行人, 8-K 部分不覆盖)}。"""
    subs = client.get_json(SUBMISSIONS_URL.format(cik=cik))
    rec = subs["filings"]["recent"]
    start = (today - timedelta(days=WINDOW_DAYS)).isoformat()
    fstart = (today - timedelta(days=365)).isoformat()
    n = len(rec["form"])
    col = lambda k, i, d="": (rec.get(k) or [d] * n)[i]
    any_8k = any(f in FORMS and rec["filingDate"][i] >= fstart
                 for i, f in enumerate(rec["form"]))
    any_foreign = any(f in FOREIGN_FORMS and rec["filingDate"][i] >= fstart
                      for i, f in enumerate(rec["form"]))
    events, missing, fails = [], 0, [0]
    missing_13d = 0             # 13D XML 没拉到的份数, 和 8-K / 封面分开报 (#49 评审)
    dil_todo: list[tuple[dict, dict]] = []      # 🟠 增发, 最后补占总股本

    if d13_budget is None:
        d13_budget = [MAX_13D_FETCH_PER_RUN]

    def fetch(url: str, parse, pool=None, breaker=True):
        """预算内拉一份正文并解析。预算用完 / 单份网络错 = None (调用方记 missing,
        不进缓存, 下次重拉); 连续 MAX_CONSECUTIVE_FAILS 份失败 = SEC 挂了。
        pool = 用哪份预算 (默认 8-K 正文 / 增发封面共用的那份)。breaker=False (13D):
        失败不计入、也不重置熔断计数 —— 可选来源的失败不能让整只票的 8-K 被判"SEC 挂了"
        (#49 评审)。"""
        pool = budget if pool is None else pool
        if not url or pool[0] <= 0:
            return None
        pool[0] -= 1
        try:
            out = parse(client.get(url))
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if not breaker:
                return None
            fails[0] += 1
            if fails[0] >= MAX_CONSECUTIVE_FAILS:
                raise SecUnavailable(f"连续 {fails[0]} 份 SEC 正文取数失败") from e
            return None
        if breaker:
            fails[0] = 0
        return out

    for i, form in enumerate(rec["form"]):
        filed = rec["filingDate"][i]
        if filed < start or (form not in FORMS and form not in offerings.FORMS
                             and form not in sched13d.FORMS):
            continue
        acc = rec["accessionNumber"][i]
        doc = col("primaryDocument", i)
        url = DOC_URL.format(cik=cik, acc=acc.replace("-", ""), doc=doc) if doc else ""
        if form in sched13d.FORMS:
            if d13_cache is None:
                continue
            ent = d13_cache.get(acc)
            if ent is None or ent.get("v") != sched13d.PARSE_VERSION:
                # 渲染页 -> 原始 XML。缓存的是解析结果 (和哪只票无关), 摘要按票现算
                doc = fetch(sched13d.xml_url(url), _parse13d, d13_budget, breaker=False)
                ent = None
                if doc is None or doc.get("error"):
                    # 解析失败也不进缓存 (Copilot 第四轮): SEC 偶尔回错误页, 缓存 60 天就再也
                    # 不重试了; 这次按 ⚪ pending 列, 下次重拉
                    missing_13d += 1
                    if doc is not None:
                        ent = {"doc": doc}          # 只给这次显示原因用
                else:
                    ent = {"v": sched13d.PARSE_VERSION, "filed": filed, "doc": doc}
                    d13_cache[acc] = ent
            summ = _summ13d(ent["doc"], cik) if ent else None
            if summ is not None and summ.get("skip"):
                continue            # 这只票自己是申报人 (持有别家)
            events.append(d13_event(form, acc, filed, col("acceptanceDateTime", i), url, summ))
            continue
        if form in offerings.FORMS:
            if offer_cache is None:
                continue
            info = None
            if form in offerings.PROSPECTUS_FORMS:      # S-3 / S-1 不用看正文
                ent = offer_cache.get(acc)
                if ent is not None and ent.get("v") == offerings.PARSE_VERSION:
                    info = ent["info"]
                else:
                    info = fetch(url, lambda raw: offerings.summarize(offerings.cover_text(raw)))
                    if info is None:
                        missing += 1
                    else:
                        offer_cache[acc] = {"v": offerings.PARSE_VERSION, "filed": filed,
                                            "info": info}
            ev = offer_event(form, acc, filed, col("acceptanceDateTime", i), url, info)
            if info is not None and ev["tier"] == "important":
                dil_todo.append((ev, info))
            events.append(ev)
            continue
        items = parse_items(col("items", i), mute)
        if classify(items, {}) is None:
            continue            # 2.02 / 5.07 / 只有 9.01 / 被 mute 掉的 —— 不拉正文
        ent = cache.get(acc)
        if ent is None or ent.get("v") != PARSE_VERSION:
            secs = fetch(url, lambda raw: item_sections(html_text(raw)))
            ent = None
            if secs is None:
                missing += 1
            else:
                ent = {"v": PARSE_VERSION, "filed": filed,
                       "sections": {k: v[:4000] for k, v in secs.items()}}
                cache[acc] = ent
        secs = ent["sections"] if ent else None
        cls = classify(items, secs, filed)
        events.append({
            "acc": acc, "form": form, "filed": filed,
            "accepted": accepted_et(col("acceptanceDateTime", i)),
            "timing": timing_label(col("acceptanceDateTime", i)),
            "items": items, "url": url, "amend": form.endswith("/A"),
            "tier": cls["tier"], "labels": cls["labels"], "cxo": cls["cxo"],
            "fin": bool(cls["fin"]),
            "snippet": pick_snippet(cls["labels"], secs, cls["hit"]),
            "body_missing": ent is None,
        })
    # 占总股本放在最后、用自己的预算: 股本请求不能挤掉 8-K 正文和封面 (回测 2026-11-30:
    # 共用预算时冷缓存跑满 40 份, GOOG 6/2 两份 🟠 封面被挤成 pending ⚪)
    if dil_todo and shares_cache is not None:
        so = shares_outstanding(client, cik, today, shares_cache,
                                shares_budget if shares_budget is not None else [2])
        for ev, info in dil_todo:
            dil = offerings.dilution(info, ev["filed"], so, price)
            if dil:
                ev["snippet"] = ", ".join(x for x in (ev["snippet"], dil) if x)
    return events, {"missing": missing, "missing_13d": missing_13d,
                    "foreign": any_foreign and not any_8k}


def new_events(events: list[dict], seen: dict) -> list[dict]:
    return [e for e in events if e["acc"] not in seen]


def run(symbols: list[str], today: date, *, data_dir: Path,
        mutes: dict[str, list[str]] | None = None,
        email: str | None = None, client=None, with_offerings: bool = True,
        prices: dict[str, float] | None = None, with_13d: bool = True) -> dict:
    """scanner 的入口 -> {"enabled", "reason", "requests", "by_symbol": {sym: info}}.

    info = {"cik", "events", "new", "missing", "foreign"} 或 {"error": "..."}。
    events 里 8-K、增发申报 (src="offering", with_offerings=False 时不看) 和 13D
    (src="13d", with_13d=False 时不看) 混排。
    取数失败不等于没有 8-K —— 失败的标的带 error, 报告必须写出来。这里只读
    "已报过", 不写 —— 写由调用方在报告落盘 / 邮件发出之后调 mark_seen()。

    client 可以和 insider.run 共用同一个 SecClient: 它在单次运行内缓存
    submissions, 两个模块一份请求。"""
    email = email or insider.sec_email()
    if client is None:
        if not email:
            return {"enabled": False, "reason": "未配置 SEC_EMAIL",
                    "requests": 0, "by_symbol": {}}
        client = SecClient(email)
    mutes = mutes or {}
    req0 = client.requests
    cache_path = data_dir / CACHE_NAME
    cache = _load_json(cache_path, {})
    ocache_path = data_dir / OFFER_CACHE_NAME
    ocache = _load_json(ocache_path, {}) if with_offerings else None
    d13_path = data_dir / D13_CACHE_NAME
    d13 = _load_json(d13_path, {}) if with_13d else None
    shares_path = data_dir / SHARES_NAME
    scache = _load_json(shares_path, {}) if with_offerings else None
    prices = prices or {}
    seen = _load_json(data_dir / SEEN_NAME, {})
    out: dict = {"enabled": True, "reason": None, "by_symbol": {}}
    try:
        ciks = insider.ticker_ciks(client, data_dir, symbols, today)
    except Exception as e:      # noqa: BLE001 — 任何失败都只降级
        out["by_symbol"] = {s: {"error": f"SEC 代码表取数失败: {e}"} for s in symbols}
        out["requests"] = client.requests - req0
        return out

    budget = [MAX_FETCH_PER_RUN]
    shares_budget = [MAX_SHARES_FETCH_PER_RUN]
    d13_budget = [MAX_13D_FETCH_PER_RUN]
    down: str | None = None
    net_fails = 0
    for sym in symbols:
        if down:
            out["by_symbol"][sym] = {"error": f"未尝试 ({down})"}
            continue
        cik = ciks.get(sym)
        if cik is None:
            out["by_symbol"][sym] = {"error": "SEC 代码表里没有这个代码"}
            continue
        try:
            events, status = events_for(client, cik, today, cache, budget,
                                        mute=tuple(mutes.get(sym) or ()),
                                        offer_cache=ocache, shares_cache=scache,
                                        shares_budget=shares_budget,
                                        price=prices.get(sym), d13_cache=d13,
                                        d13_budget=d13_budget)
        except SecUnavailable as e:
            down = str(e)
            out["by_symbol"][sym] = {"error": down}
            continue
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            net_fails += 1
            out["by_symbol"][sym] = {"error": f"取数失败: {type(e).__name__}: {e}"}
            if net_fails >= MAX_CONSECUTIVE_FAILS:
                down = f"连续 {net_fails} 个标的连不上 SEC"
            continue
        except Exception as e:  # noqa: BLE001
            out["by_symbol"][sym] = {"error": f"取数失败: {type(e).__name__}: {e}"}
            continue
        net_fails = 0
        out["by_symbol"][sym] = {"cik": cik, "events": events,
                                 "new": new_events(events, seen), **status}

    _save_json(cache_path, prune_cache(cache, today))
    if ocache is not None:
        _save_json(ocache_path, prune_cache(ocache, today))
    if d13 is not None:
        _save_json(d13_path, prune_cache(d13, today))
    if scache:
        cut = (today - timedelta(days=SHARES_REFRESH_DAYS * 3)).isoformat()
        _save_json(shares_path, {k: v for k, v in scache.items()
                                 if v.get("fetched", "") >= cut})
    out["requests"] = client.requests - req0
    return out


def has_alert(info: dict | None) -> bool:
    """新申报里有 🔴/🟠 —— 晚间检查只为这些发信。"""
    return any(e["tier"] in ("urgent", "important")
               for e in (info or {}).get("new", []))


def mark_seen(out: dict, today: date, data_dir: Path) -> int:
    """把 run() 标出的新申报记为"已报过" -> 新记的份数。必须在报告写盘 (晚间:
    邮件发出) 之后调; 手工运行不调。同 insider.mark_seen。"""
    seen_path = data_dir / SEEN_NAME
    seen = _load_json(seen_path, {})
    stamp, n = today.isoformat(), 0
    for info in out.get("by_symbol", {}).values():
        for e in info.get("new", []):
            # 封面没取到的 424B 还没定级 —— 不记, 下次拉到封面再按新申报报
            if e["acc"] not in seen and not e.get("pending"):
                seen[e["acc"]] = stamp
                n += 1
    _save_json(seen_path, prune_seen(seen, today))
    return n


# --------------------------------------------------------------------------
# Rendering (scanner 和 CLI 共用)
# --------------------------------------------------------------------------

def event_line(sym: str, e: dict, new: bool = False) -> str:
    mark = TIER_MARK[e["tier"]]
    # 增发申报没有条目号 (it = "")
    labels = " · ".join(f"{it} {name}".strip() for it, name, _lv in e["labels"])
    # 级别标记放行首: 邮件 HTML 按行首标记给卡片上色 (scanner._MARK_COLORS)
    head = (f"- {mark} {'🆕 ' if new else ''}**{sym}** {e['form']}"
            f"{' (修正)' if e['amend'] else ''}: {labels}")
    when = e["accepted"] or e["filed"][5:]
    tail = f" · {when}" + (f" {e['timing']}" if e["timing"] else "")
    line = head + tail
    if e["snippet"]:
        line += f" — {e['snippet']}"
    elif e["body_missing"]:
        line += " — 正文未取到" + ("(没法判断是否 CEO/CFO 离任)" if "5.02" in e["items"] else "")
    if e["url"]:
        line += f" [原文]({e['url']})"
    return line


def _usage() -> str:
    return __doc__.split("命令行:")[1].strip()


def main(argv: list[str]) -> int:
    import tomllib
    email = insider.sec_email()
    if not email:
        print("需要 SEC_EMAIL 环境变量 (SEC 要求 User-Agent 带联系邮箱)\n" + _usage())
        return 2
    base = Path(__file__).resolve().parent
    with open(base / "watchlist.toml", "rb") as f:
        raw = tomllib.load(f)
    cfgs = {k.upper(): v for k, v in raw.get("tickers", {}).items()}
    syms = [s.upper() for s in argv] or [s for s, c in cfgs.items()
                                         if c.get("kind", "stock") == "stock"]
    mutes = {s: cfgs.get(s, {}).get("mute_8k", []) for s in syms}
    today = datetime.now(ET).date()
    out = run(syms, today, data_dir=base / "data", mutes=mutes, email=email)
    print(f"{len(syms)} 只, {out['requests']} 次 SEC 请求, 近 {WINDOW_DAYS} 天:")
    for sym in syms:
        info = out["by_symbol"].get(sym, {})
        if info.get("error"):
            print(f"- ⚠️ {sym}: {info['error']}")
            continue
        if info.get("foreign"):
            print(f"- {sym}: 外国发行人 (交 6-K), 8-K 部分不覆盖 (424B 照看)")
        new = {e["acc"] for e in info.get("new", [])}
        for e in info.get("events", []):
            print(event_line(sym, e, e["acc"] in new))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
