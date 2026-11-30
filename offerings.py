#!/usr/bin/env python3
"""增发 / 融资申报 — 424B 招股书补充与 S-3 储架注册的分级 (并进 filings8k.py 那一段).

2026-11-28 加 (Howl 评测后排第一的一项)。只做提示, 不进状态机/门控/票据, 同 8-K。
本模块只有纯函数: 取数、缓存、"已报过"、报告段和晚间邮件都走 filings8k.py
(同一份 submissions, 同一个 8k_seen.json)。

为什么要看 424B (watchlist 17 只个股近一年实测, 2026-11-28):
  - 注册发行的 8-K 常常比招股书晚。GOOG 6/1 晚上交 S-3ASR, 6/2 盘前三份初步招股书
    ($15B A/C 类普通股 + 两档强制可转换优先股) 和 $40B ATM, 6/4 定价 —— 8-K 到 6/4
    收盘后才交。META 10/26 盘前初步招股书 ($22.5B 普通股远期出售 + 强制可转换优先股),
    10/28 定价。
  - RKLB 只靠 ATM: 3/17 新额度 $1.0B、5/20 $3.0B、8/13 续展 (只承接旧协议没卖完的
    $1.94B, 不是新额度)。
  - 发债最多: GOOG/AMZN/META/MSFT/AAPL/NVDA 一年 30 多份 424B2/424B5 (含初步版),
    不稀释 —— 只进报告。

分级 (tier 同 filings8k: important = 🟠 进晚间邮件, headline = ⚪ 只进报告):
  🟠 定价增发 / 老股东减持 · 增发启动 (初步招股书) · 股票发行 (封面没解析出价格) ·
     ATM 新额度 · 强制可转换优先股 / 可转债 / 优先股新发行 · 配股 · 权证发行
  ⚪ 发债 (含初步版) · ATM 修订 / 续展 · 优先股补充 (修订既有发行) · 转售登记 ·
     并购发股说明书 · IPO 招股书 · 储架注册 (S-3/S-3ASR/F-3/S-1) · 认不出类型 · 封面没取到

封面解析是 offering_cover.py (sec-filing-downloader 原样拷贝)。它为"找发行价"写的,
宁缺勿错: 初步版、优先股、ATM、没解析出价格的一律拒收。这里按封面标题再分一次 ——
初步版里有发债也有发股, 不能一律当增发; 没解析出价格也不能就此漏掉 (GOOG 6/4、
META 10/28 两笔大单都是 no_price)。
"""
from __future__ import annotations

import re
from datetime import date, timedelta

import offering_cover as oc

# 424B8 = 按 (b)(1)-(7) 本该交、补交晚了的招股书 —— 内容一样, 照样分级
# (sec downloader 找"最近一次定价"时不看它; 这里是提醒, 不能漏)
PROSPECTUS_FORMS = ("424B1", "424B2", "424B3", "424B4", "424B5", "424B7", "424B8")
SHELF_FORMS = ("S-3", "S-3ASR", "F-3", "F-3ASR", "S-1", "F-1")
FORMS = PROSPECTUS_FORMS + SHELF_FORMS

COVER_BYTES = 100_000   # 封面标记都在原始 HTML 前 ~70KB (sec downloader 研究实测)
TEXT_CHARS = 40_000     # 同 sec downloader: parse_cover 只看纯文本前 4 万字
TITLE_CHARS = 700
NEAR_DAYS = 10          # 封面"前收盘日"在申报日前 10 天内才算 (封面上也有基础招股书的日期)
PARSE_VERSION = 1       # 改了 summarize() 抽的字段就加 1, 旧缓存自动重拉

# 标题 (发什么、发多少) 紧跟在 "(To Prospectus dated June 1, 2026)" /
# "PROSPECTUS SUPPLEMENT TO PROSPECTUS DATED APRIL 30, 2026" 后面; 前面是 424 标记、
# 注册号和初步版声明 (声明里写 "not an offer to sell the securities", 不能拿来分类)
_TO_PROSPECTUS_RE = re.compile(
    r"\(\s*to\s+[^()]{0,400}?\bprospectus\b[^()]{0,400}?\)"
    r"|\bto\s+prospectus\s+dated\s+" + oc.DATE_RE, re.I)
_REG_NO_RE = re.compile(
    r"^.*?(?:registration\s+(?:statement\s+)?|file\s+)nos?\.?\s*333-\d+"
    r"(?:\s*(?:and|,)\s*333-\d+)*", re.I | re.S)
# 修订既有发行, 两种写法 (2026-11-28 用近一年 69 份真实封面校过):
#   标题本身: "SUPPLEMENT NO. 2 DATED NOVEMBER 2, 2026 (To the … Annex …)" (MSTR 11/2 五份)
#   正文自述: "This Supplement is being filed to reflect the addition of … managers" (GOOG 8/6) /
#             "… and supplements and amends the prospectus supplement annex" (MSTR)
# 不算: "as supplemented by Supplement No. 1 thereto" / "as amended by Amendment No. 1 to
# Omnibus Sales Agreement" —— 说的是以前的文件, MSTR 3/23 三份新 ATM ($21B 普通股等)
# 封面都有, sec downloader 的 ATM_AMEND_RE 会把它们当成修订; "updates, amends and
# supplements the prospectus dated …" 是每份补充文件都有的套话 (SOFI 12/5 那份是新增发)
_TITLE_AMEND_RE = re.compile(r"\s*(?:supplement|amendment)\s+no\.\s*\d+\b", re.I)
_SELF_AMEND_RE = re.compile(
    r"supplement\s+is\s+being\s+filed\s+to\s+reflect"
    r"|(?:supplements\s+and\s+amends|amends\s+and\s+supplements)\s+(?:the\s+)?(?:[\w-]+\s+){0,3}?"
    r"prospectus\s+supplement"
    r"|additional\s+sales\s+agents\s+pursuant\s+to\s+a\s+joinder", re.I)
_PAREN_TO_RE = re.compile(r"\(\s*to\s[^()]*\)", re.I)

_AMOUNT_RE = re.compile(r"(C\$|US\$|A\$|HK\$|\$|€|£|¥)\s?(\d{1,3}(?:,\d{3}){2,}(?:\.\d+)?)")
_UNITS_RE = re.compile(
    r"(?<![\d,.$])(\d{1,3}(?:,\d{3})+)\s+(?:shares|(?:series\s+[a-z]\s+)?depositary\s+shares"
    r"|american\s+depositary)", re.I)
# "We are offering 25,459,689 shares of our Class A Common Stock … and 25,459,689 shares
# of our Class C Capital Stock" (GOOG 6/4) —— 两类加起来才是这次发的股数
_CLASS_SHARES_RE = re.compile(
    r"(\d{1,3}(?:,\d{3})+)\s+shares\s+of\s+(?:our|its|the\s+company[’']s)\s+class\s+([a-c])\b", re.I)

# 并购发股的说明书 (S-4 生效后的 424B3): RKLB 8/26 并 Iridium、AMZN 8/18 并 Globalstar。
# 只认说明书自己的标题用语 —— 增发封面也可能写"募资用于支付并购对价"
MERGER_RE = re.compile(
    r"proxy\s+statement\s*/\s*prospectus|information\s+statement\s*/\s*prospectus"
    r"|your\s+vote\s+is\s+very\s+important|notice\s+of\s+action\s+by\s+written\s+consent"
    r"|dear\s+(?:stockholders|shareholders)\b", re.I)
# 老股东转售登记 (RKLB 5/8 424B7): 按市价随时卖, 公司不收钱 —— 不是一次定价发行
RESALE_RE = re.compile(
    r"\bresale\s+(?:by|of|from\s+time\s+to\s+time)|offered\s+(?:for\s+resale\s+)?by\s+the\s+selling"
    r"|selling\s+(?:stock|share|security)holders?\s+(?:may|named|identified|listed)", re.I)
_RIGHTS_RE = re.compile(r"rights\s+offering|subscription\s+rights", re.I)
_MANDATORY_RE = re.compile(r"mandatory\s+convertible", re.I)
_CONV_NOTES_RE = re.compile(r"convertible\s+(?:senior\s+)?(?:notes|debentures)|exchangeable\s+notes", re.I)

WHO_LABEL = {"primary": "定价增发", "secondary": "老股东减持", "mixed": "定价增发 + 老股东减持"}


# --------------------------------------------------------------------------
# 封面 -> 缓存的字段 (pure)
# --------------------------------------------------------------------------

def cover_text(raw: bytes) -> str:
    """原始 HTML -> parse_cover 要的纯文本 (同 sec downloader: 前 100KB、前 4 万字)。"""
    return oc.html_to_text(raw[:COVER_BYTES].decode("utf-8", errors="ignore"))[:TEXT_CHARS]


def cover_title(head: str) -> str:
    """封面标题段: "(To Prospectus dated …)" 之后的一段; 找不到 (括号套括号) 就去掉
    424 标记和注册号, 取开头。"""
    m = _TO_PROSPECTUS_RE.search(head[:3_000])
    if m:
        return head[m.end(): m.end() + TITLE_CHARS]
    return _REG_NO_RE.sub("", head[:3_000], count=1)[:TITLE_CHARS]


def security_kind(title: str) -> str | None:
    """标题里最先出现的证券类型: pref (优先股/可转换) / debt / equity / None。

    取最先出现的那个 —— 封面开头写的就是这次发的东西; 后文常顺带提到另一种
    ("Concurrently … we are offering … Mandatory Convertible Preferred", "the notes
    are not convertible into common stock")。"""
    hits = []
    for kind, rx in (("pref", oc.PREF_RE), ("debt", oc.DEBT_RE), ("equity", oc.EQUITY_RE)):
        m = rx.search(title)
        if m:
            hits.append((m.start(), kind))
    return min(hits)[1] if hits else None


def deal_amount(title: str) -> tuple[str, float] | None:
    """标题开头的总额 ("$15,000,000,000" / "C$6,000,000,000" / "Up to $3,000,000,000")。"""
    m = _AMOUNT_RE.search(title[:400])
    return (m.group(1), float(m.group(2).replace(",", ""))) if m else None


def title_units(title: str) -> int | None:
    """标题里的股数 / 存托股份数; 一次发两类股 (GOOG A + C) 的加起来。"""
    by_class = {}
    for m in _CLASS_SHARES_RE.finditer(title):
        by_class.setdefault(m.group(2).upper(), int(m.group(1).replace(",", "")))
    if len(by_class) > 1:
        return sum(by_class.values())
    m = _UNITS_RE.search(title)
    return int(m.group(1).replace(",", "")) if m else None


def is_amendment(head: str) -> bool:
    """修订既有发行 (标题是 Supplement No. N / 正文说自己在改以前的补充文件)。"""
    after = _REG_NO_RE.sub("", head[:1_500], count=1)
    return bool(_TITLE_AMEND_RE.match(after)
                or _SELF_AMEND_RE.search(_PAREN_TO_RE.sub(" ", after)))


def summarize(text: str) -> dict:
    """一份 424B 的纯文本 -> 分级要用的全部字段 (按申报编号缓存这个, 不存原文)。"""
    head = oc.cover_head(text)
    title = cover_title(head)
    return {
        "cover": oc.parse_cover(text),
        "security": security_kind(title),
        "amount": deal_amount(title),
        "units": title_units(title),
        "amend": is_amendment(head),
        "atm": bool(oc.ATM_RE.search(head)),
        "merger": bool(MERGER_RE.search(title)),
        "resale": bool(RESALE_RE.search(title)),
        "rights": bool(_RIGHTS_RE.search(title)),
        "mandatory": bool(_MANDATORY_RE.search(title)),
        "conv_notes": bool(_CONV_NOTES_RE.search(title)),
        "forward": bool(oc.FORWARD_RE.search(head)),
    }


# --------------------------------------------------------------------------
# 分级 (pure)
# --------------------------------------------------------------------------

def money(v: float | None, cur: str = "$") -> str:
    if not v:
        return ""
    if v >= 1e9:
        s = f"{v / 1e9:.2f}".rstrip("0").rstrip(".") + "B"
    elif v >= 1e6:
        s = f"{v / 1e6:.1f}".rstrip("0").rstrip(".") + "M"
    else:
        s = f"{v:,.0f}"
    return f"{cur}{s}"


def units(n: int | None, unit: str = "股") -> str:
    if not n:
        return ""
    if n >= 100_000_000:
        return f"{n / 1e8:.2f}".rstrip("0").rstrip(".") + f" 亿{unit}"
    if n >= 10_000:
        return f"{n / 1e4:,.0f} 万{unit}"
    return f"{n:,} {unit}"


def _near(d: str | None, filed: str) -> bool:
    if not d:
        return False
    fd = date.fromisoformat(filed)
    return fd - timedelta(days=NEAR_DAYS) <= date.fromisoformat(d) <= fd


def _amount_text(info: dict, unit: str = "股") -> str:
    amt = info.get("amount")
    if amt:
        return money(amt[1], amt[0])
    return units(info.get("units"), unit)


def _priced(c: dict, filed: str) -> tuple[str, str]:
    """parse_cover 认出的定价股票发行 -> (标签, 细节)。"""
    label = WHO_LABEL.get(c.get("who"), "定价增发")
    px, sh = c["price"], c.get("shares")
    bits = [f"{units(sh)} @ ${px:,.2f}" if sh else f"发行价 ${px:,.2f}"]
    last = c.get("last_price")
    if last and _near(c.get("last_date"), filed):
        bits.append(f"较前收 ${last:,.2f} {(px / last - 1) * 100:+.1f}%")
    if sh:
        bits.append(f"≈ {money(px * sh)}")
    if c.get("who") == "secondary":
        bits.append("公司不收钱, 不稀释")
    for flag, text in (("var_price", "大宗: 承销商按市价分批卖"),
                       ("forward", "远期出售: 交割时才稀释"),
                       ("reg_direct", "定向增发"),
                       ("concurrent_buyback", "公司同步回购一部分")):
        if c.get(flag):
            bits.append(text)
    return label, ", ".join(bits)


def classify(form: str, info: dict | None, filed: str) -> tuple[str, str, str]:
    """-> (tier, 标签, 细节)。tier 只有 important / headline (增发不进 🔴)。

    info = summarize() 的结果; None = 424B 封面没取到 (调用方标 pending, 下次补齐)。"""
    if form in SHELF_FORMS:
        if form.startswith(("S-1", "F-1")):
            return "headline", "注册说明书", "可能是新发行, 也可能是老股东转售, 看原文"
        return "headline", "储架注册", "有了发行额度, 不等于马上发; 真发行时会再交 424B"
    if info is None:
        return "headline", "招股书补充", "封面没取到, 分不出发股还是发债 — 下次扫描补齐"
    c = info["cover"]
    reason = c.get("reason")
    amt = _amount_text(info)
    if c.get("kind") == "priced_equity":
        label, detail = _priced(c, filed)
        return "important", label, detail
    if reason == "preliminary":
        sec = info.get("security")
        when = "定价通常在当晚或次日开盘前"
        if sec == "debt":
            return "headline", "发债启动 (初步版, 不稀释)", amt
        if sec == "pref":
            what = "强制可转换优先股" if info.get("mandatory") else (
                "可转债" if info.get("conv_notes") else "优先股")
            return "important", f"{what}发行启动 (初步版)", ", ".join(
                x for x in (_amount_text(info, "份"), when) if x)
        if sec == "equity":
            return "important", "增发启动 (初步招股书, 未定价)", ", ".join(
                x for x in (amt, when) if x)
        return "important", "发行启动 (初步版)", "封面没认出证券类型, 看原文"
    if reason == "atm":
        # 不用 parse_cover 的 atm_amendment: 它把 "as amended by Amendment No. 1 to … Sales
        # Agreement" 这类提到旧文件的话也算成修订 (见 _SELF_AMEND_RE 上的说明)
        if info.get("amend"):
            return "headline", "ATM 修订 (不是新额度)", money(c.get("atm_usd"))
        if c.get("atm_rollover"):
            prior = c.get("atm_prior_sold_usd")
            return "headline", "ATM 续展 (只承接旧协议没卖完的额度)", ", ".join(
                x for x in (money(c.get("atm_usd")),
                            f"旧协议已卖 {money(prior)}" if prior else "") if x)
        cap = money(c.get("atm_usd")) or units(c.get("atm_shares"))
        prior = c.get("atm_prior_sold_usd")
        return "important", "ATM 新额度 (按市价陆续卖)", ", ".join(
            x for x in (f"上限 {cap}" if cap else "额度没解析出",
                        f"上一份协议已卖 {money(prior)}" if prior else "") if x)
    if reason == "preferred/convertible":
        # parse_cover 看的是封面前 1,600 字, 后文提到优先股也会拒收成这一类; 标题
        # 开头写的是普通股就按普通股算 (MSTR 3/23 "CLASS A COMMON STOCK ANNEX Up to $21B")
        equity = info.get("security") == "equity"
        if info.get("amend"):
            return "headline", ("ATM 修订 (不是新额度)" if equity
                                else "优先股/可转换补充 (修订既有发行)"), amt
        if equity:
            if info.get("atm"):
                return "important", "ATM 新额度 (按市价陆续卖)", f"上限 {amt}" if amt else ""
            return "important", "股票发行", ", ".join(
                x for x in (amt, "封面没解析出价格, 看原文") if x)
        what = ("强制可转换优先股" if info.get("mandatory") else
                "可转债" if info.get("conv_notes") else "优先股")
        if info.get("atm"):
            return "important", f"{what} ATM 新额度", f"上限 {amt}" if amt else ""
        return "important", f"{what}发行", _amount_text(info, "份")
    if reason == "debt":
        return "headline", "发债 (不稀释)", amt
    if reason == "ipo":
        return "headline", "IPO 招股书", amt
    if info.get("merger"):
        return "headline", "并购发股说明书", "交易本身在宣布那天的 8-K (1.01) 里"
    if info.get("rights"):
        return "important", "配股 (rights offering)", amt
    if reason == "warrants_offering":
        return "important", "权证发行", amt
    if info.get("resale") or reason == "plan/resale/other":
        return "headline", "转售登记 / 计划 (公司不收钱)", units(info.get("units"))
    if info.get("security") == "equity":
        bits = [amt, "远期出售: 交割时才稀释" if info.get("forward") else "",
                "封面没解析出价格, 看原文"]
        return "important", "股票发行", ", ".join(x for x in bits if x)
    return "headline", "其他招股书补充", "没认出类型, 看原文"


# --------------------------------------------------------------------------
# 占总股本 (pure) —— 2026-11-30 加
# --------------------------------------------------------------------------
# 同样 $5 亿的 ATM, 对 MSTR 和对 RKLB 分量完全不同 —— 🟠 只说"有增发", 这里补一句
# 有多大。分母是 SEC 申报的股本 (filings8k.shares_outstanding: 10-Q/10-K 封面股数,
# 多类股公司封面按类分报、SEC 接口取不到, 退到当季基本加权股数 —— 所有类加总)。
# 分子按封面能拿到的最直接的数: 股数 > 金额 ÷ 价格 (定价价 > 封面前收 > 现价)。
# 优先股 / 可转债的"股数"不是普通股, 只给面值占市值。配股、权证不算 (分母不清)。

def _pct(x: float) -> str:
    return "<0.1%" if x < 0.001 else f"{x * 100:.1f}%"


def dilution(info: dict | None, filed: str, shares_out: dict | None,
             price: float | None = None) -> str:
    """🟠 增发的规模占比 -> "≈ 总股本 2.3% (按 $40.10 折股; 分母 6.32 亿股, 封面股本 2026-11-04)";
    算不出 = ""。shares_out = {"shares", "end", "src"}; price = 现价 (封面没价格时用)。"""
    if not info or not shares_out or not shares_out.get("shares"):
        return ""
    c = info["cover"]
    out_n = shares_out["shares"]
    reason = c.get("reason")
    # 封面前收: 定价封面存 last_*, ATM 封面存 atm_last_*
    last_px = c.get("last_price") or c.get("atm_last_price")
    last_dt = c.get("last_date") or c.get("atm_last_date")
    near_last = last_px if _near(last_dt, filed) else None
    ref = c.get("price") or near_last or price
    amt = info.get("amount")
    usd = amt[1] if amt and amt[0] in ("$", "US$") else None
    n, via = None, ""
    if c.get("kind") == "priced_equity":
        if c.get("who") == "secondary":
            return ""                       # 纯老股东减持: 公司不发新股, 不稀释
        n = c.get("shares")
        if not n and c.get("deal_usd_text") and c.get("price"):
            n = c["deal_usd_text"] / c["price"]
        if n and c.get("who") == "mixed":
            via = "含老股东卖的部分, 是上限"  # 封面总股数没拆新股/老股
    elif reason == "atm":
        n = c.get("atm_shares")
        if not n and c.get("atm_usd") and ref:
            n, via = c["atm_usd"] / ref, f"按 ${ref:,.2f} 折股"
    elif info.get("security") == "equity" and reason not in ("debt", "ipo", "warrants_offering") \
            and not info.get("rights") and not info.get("merger") and not info.get("resale"):
        n = info.get("units")
        if not n and usd and ref:
            n, via = usd / ref, f"按 ${ref:,.2f} 折股"
    elif info.get("security") == "pref" and usd and ref:
        # 优先股 / 可转债: 面值占市值 (转股价没解析, 不折成普通股)
        return (f"面值 ≈ 市值 {_pct(usd / (ref * out_n))} "
                f"(按 ${ref:,.2f} 算市值; {_denom(shares_out)})")
    if not n:
        return ""
    return f"≈ 总股本 {_pct(n / out_n)} (" + "; ".join(
        x for x in (via, _denom(shares_out)) if x) + ")"


def _denom(shares_out: dict) -> str:
    kind = "当季加权" if shares_out.get("src") == "weighted" else "封面股本"
    return f"分母 {units(shares_out['shares'])}, {kind} {shares_out['end']}"
