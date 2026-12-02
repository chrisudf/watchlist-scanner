"""Schedule 13D (持股 > 5% 且非被动的大股东) —— 2026-12-01 加, Howl 评测第 ① 项的尾巴。

2024-12-18 起 13D 改成结构化 XML (表格名 "SCHEDULE 13D" / "SCHEDULE 13D/A");
EDGAR 的 primaryDocument 是套了样式的 `xslSCHEDULE_13D_X02/primary_doc.xml`, 去掉
`xsl.../` 前缀就是原始 XML。旧的 "SC 13D" (HTML) 2024 年底以后不再出现, 不处理。

公司的 submissions 里既有别人申报"持有这家公司"的 13D, 也有这家公司**自己**申报
"持有别家"的 13D (KO 持 Monster / Coke Consolidated, MO 持百威英博, BRK 持一堆) ——
只认 issuerCIK == 这只票的那份, 其余不列。EDGAR 把一份 13D 同时挂在申报人和被持有方
(subject company) 两家的 submissions 里, 2026-12-02 实测: Beck 申报的 0001753926-26-000566
在 RKLB (1819994) 的列表里, KO 申报的 0001193125-25-274197 在 Coke Consolidated (317540)
的列表里 —— 所以按被持有方的 submissions 就能找到第三方申报, 不需要另一套检索。

日期 / 股数 / 价格只从原文里**明确的句子**里取 ("On February 9, 2026, ... sold
9,437,238 shares ... at a price of $235.58 per share"), 取不到就不写数, 只写"看原文";
有"合计"句又有逐笔句的 (Beck 的 sell-to-cover) 只报合计, 逐笔用来核对和算均价,
对不上就不报均价。
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET_XML
from datetime import datetime

FORMS = ("SCHEDULE 13D", "SCHEDULE 13D/A")
PARSE_VERSION = 2          # 2: 缓存 parse_xml 的结果, 不缓存对某只票的摘要
MAX_ACTIONS = 3

_MONTHS = ("January|February|March|April|May|June|July|August|September|October|"
           "November|December")
DATE = rf"(?:{_MONTHS})\s+\d{{1,2}},\s+\d{{4}}"
NUM = r"\d{1,3}(?:,\d{3})+|\d+"
MONEY = r"\$\s?(\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)"

# 激进 / 控制意图: Item 4 里**肯定句**出现才算 (套话里同样的词都在否定句里)
_ACTIVIST_RE = re.compile(
    r"nominat\w* (?:\w+ ){0,3}(?:director|candidate)|board representation|"
    r"seat[s]? on the (?:board|Board)|letter to the (?:board|Board)|proxy (?:contest|solicitation)|"
    r"strategic alternatives|(?:proposal|offer) to (?:acquire|purchase) (?:the |all )|"
    r"take (?:the Issuer|the Company) private|going[- ]private|"
    r"(?:discussions|engage\w*) with (?:the )?(?:Issuer'?s? )?(?:management|board|Board)", re.I)
_NEGATION_RE = re.compile(
    r"\b(?:no|not|none|neither|nor|do not|does not|have not)\b[^.]{0,120}\b(?:plans?|proposals?)\b"
    r"|\breserve[s]? the right\b|\bmay (?:from time to time )?(?:engage|consider|seek)", re.I)


def xml_url(primary_doc_url: str) -> str:
    """EDGAR 渲染页 -> 原始 XML (去掉 xslSCHEDULE_13D_X0?/ 这一段)。"""
    return re.sub(r"/xsl[^/]+/", "/", primary_doc_url)


def _num(s: str | None) -> float | None:
    if s is None:
        return None
    try:
        return float(str(s).replace(",", "").strip())
    except ValueError:
        return None


def _iso(d: str) -> str | None:
    """'February 9, 2026' / '02/09/2026' -> '2026-02-09'。"""
    d = re.sub(r"\s+", " ", d.strip())
    for fmt in ("%B %d, %Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(d, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def _clean(t: str | None) -> str:
    return re.sub(r"\s+", " ", t or "").strip()


def _cls(t: str) -> str:
    """'Series B-2 Convertible Preferred Stock, no par value per share held by ...' ->
    ' Series B-2 可转换优先股'。"""
    t = re.split(r",|\s+held by\b|\s+no par\b|\s+par value\b|\s+of the (?:Issuer|Company)\b"
                 r"|\s+in accordance\b|\s+pursuant\b|\s+effective\b|\s+on\s+|\s+to\s+",
                 _clean(t))[0]
    t = t.replace("Convertible Preferred Stock", "可转换优先股").replace("Common Stock", "普通股")
    return " " + t


# --------------------------------------------------------------------------
# XML
# --------------------------------------------------------------------------

def parse_xml(raw: bytes | str) -> dict:
    """原始 XML -> 字段 (不判断级别)。命名空间一律按本地名找。"""
    root = ET_XML.fromstring(raw)

    def local(el):
        return el.tag.rsplit("}", 1)[-1]

    def first(name, under=None):
        for el in (under if under is not None else root).iter():
            if local(el) == name:
                return _clean(el.text)
        return ""

    persons = []
    for el in root.iter():
        if local(el) == "reportingPersonInfo":
            persons.append({"name": first("reportingPersonName", el),
                            "shares": _num(first("aggregateAmountOwned", el)),
                            "pct": _num(first("percentOfClass", el))})
    amend = first("amendmentNo")
    return {
        "form": first("submissionType"),
        "amendment": int(amend) if amend.isdigit() else None,
        "event_date": _iso(first("dateOfEvent")) if first("dateOfEvent") else None,
        "issuer_cik": int(first("issuerCIK")) if first("issuerCIK").isdigit() else None,
        "issuer": first("issuerName"),
        "class": first("securitiesClassTitle"),
        "persons": persons,
        "purpose": first("transactionPurpose"),
        "tx": first("transactionDesc"),
    }


# --------------------------------------------------------------------------
# 操作 (纯函数)
# --------------------------------------------------------------------------

def sentences(text: str) -> list[str]:
    """按 ". " 切句; "$235.58"、"Inc."、"Mr." 这类不切。"""
    t = _clean(text)
    out: list[str] = []
    # 冒号后接 "On <日期>" 也切: "sold an aggregate of 18,857 shares ... as follows: On
    # March 2, 2026, Mr. Beck sold 1,349 shares ... at ... $66.8288" 不切的话, 第一笔的
    # 价格会被当成合计的均价
    for p in re.split(rf"(?<=[.;])\s+(?=[A-Z(])|(?<=:)\s+(?=On\s+{DATE})", t):
        # "Mr. Buffett" / "Howard G. Buffett" / "Inc. and" / "L.P." 不是句末, 接回去
        if out and re.search(r"(?:\b(?:Mr|Mrs|Ms|Dr|Inc|Co|Corp|No|Jr|Sr|St|Ltd|L\.P|U\.S)"
                             r"|\b[A-Z])\.$", out[-1]):
            out[-1] += " " + p
        else:
            out.append(p)
    return [p.strip() for p in out if p.strip()]


def _date_in(s: str) -> str | None:
    m = re.search(rf"\bOn\s+({DATE})", s) or re.search(rf"({DATE})", s)
    return _iso(m.group(1)) if m else None


def _shares_after(s: str, verb: str) -> int | None:
    m = re.search(rf"\b{verb}\s+(?:an\s+aggregate\s+of\s+|a\s+total\s+of\s+)?({NUM})\s+shares", s, re.I)
    return int(m.group(1).replace(",", "")) if m else None


def _price(s: str) -> tuple[float | None, bool]:
    """"(weighted average) price of $X" 或 "at $X per share" (#49 评审: 后一种同样明确)。"""
    m = re.search(rf"(weighted[- ]average\s+)?(?:sale\s+|purchase\s+)?price\s+of\s+{MONEY}", s, re.I)
    if m:
        return float(m.group(2).replace(",", "")), bool(m.group(1))
    m = re.search(rf"\bat\s+(?:a\s+|an\s+)?(weighted[- ]average\s+(?:of\s+)?)?{MONEY}\s+per\s+share", s, re.I)
    if m:
        return float(m.group(2).replace(",", "")), bool(m.group(1))
    return None, False


def _total(s: str) -> float | None:
    m = re.search(rf"aggregate\s+(?:amount|purchase\s+price|sale\s+price|proceeds)\s+of\s+{MONEY}", s, re.I)
    return float(m.group(1).replace(",", "")) if m else None


def _recipients(s: str) -> int:
    """'to each of the Sherwood Foundation, the Howard G. Buffett Foundation and the NoVo
    Foundation' -> 3。"""
    m = re.search(r"to each of (.+)$", s)
    if not m:
        return 1
    # 名字里可能有句点 ("Howard G. Buffett"), 只去掉末尾的句号
    names = [x for x in re.split(r",\s*(?:and\s+)?|\s+and\s+", m.group(1).rstrip(". "))
             if x.strip()]
    return max(1, len(names))


def actions(text: str) -> list[dict]:
    """Item 4 + Item 5(c) 正文 -> 操作列表, 每条
    {"kind", "date"|("start","end"), "shares", "price", "vwap"(bool), "total", "note"}。
    kind: sell / buy / plan / convert / gift / distribute / transfer。只认明确的句子。"""
    out: list[dict] = []
    agg_sell = None
    for s in sentences(text):
        low = s.lower()
        if re.search(r"\b(?:no|not)\b[^.]{0,40}\beffected any transactions?\b", low) \
                or low.startswith("except as"):
            continue
        # 10b5-1 卖出计划
        if "10b5-1" in low and re.search(r"\bsell up to\b", low):
            m = re.search(rf"sell up to ({NUM}) shares", s, re.I)
            exp = re.search(rf"expire[^.]*?\bon\s+({DATE})", s)
            first_ = re.search(rf"first date[^.]*?\bis\s+({DATE})", s)
            out.append({"kind": "plan", "date": _date_in(s),
                        "shares": int(m.group(1).replace(",", "")) if m else None,
                        "until": _iso(exp.group(1)) if exp else None,
                        "from": _iso(first_.group(1)) if first_ else None,
                        "broker": (re.search(r"pursuant to which ([A-Z][\w&.,\s]+?) \(", s)
                                   or [None, None])[1]})
            continue
        if re.search(r"\bplan\b", low) and re.search(r"expire|first date", low) \
                and out and out[-1]["kind"] == "plan":
            exp = re.search(rf"expire[^.]*?\bon\s+({DATE})", s)
            first_ = re.search(rf"first date[^.]*?\bis\s+({DATE})", s)
            out[-1]["until"] = out[-1]["until"] or (_iso(exp.group(1)) if exp else None)
            out[-1]["from"] = out[-1]["from"] or (_iso(first_.group(1)) if first_ else None)
            continue
        # 协议买卖 (#49 评审, KO 样本): "Coke Consolidated agreed to purchase from Seller
        # all of the 18,835,460 shares ... for a total cash payment of $2,392,103,420" ——
        # 对方从申报人手里买 = 申报人这边是卖; 申报人自己 "agreed to purchase from" 才是买
        m = re.search(rf"\b([A-Z][\w\-&.,\" ]{{0,60}}?)\s+agreed to (?:re)?purchase from .*?"
                      rf"({NUM}) shares.*?\b(?:total|aggregate)\s+(?:cash\s+)?"
                      rf"(?:payment|purchase price|consideration|price)\s+of\s+{MONEY}", s)
        if m:
            n_, total = int(m.group(2).replace(",", "")), float(m.group(3).replace(",", ""))
            buyer_is_reporter = bool(re.search(r"Reporting Person", m.group(1)))
            out.append({"kind": "buy" if buyer_is_reporter else "sell", "date": _date_in(s),
                        "shares": n_, "price": total / n_, "vwap": False, "total": total,
                        "implied": True, "agreement": True, "block": False, "tax": False})
            continue
        # 卖 / 买
        for verb, kind in (("sold", "sell"), ("purchased", "buy"), ("acquired", "buy"),
                           ("bought", "buy")):
            n = _shares_after(s, verb)
            if n is None:
                continue
            price, vwap = _price(s)
            a = {"kind": kind, "date": _date_in(s), "shares": n, "price": price,
                 "vwap": vwap, "total": _total(s),
                 "block": "block trade" in low,
                 "tax": "sell-to-cover" in low or "tax withholding" in low}
            rng = re.search(rf"Between\s+({DATE})\s+and\s+({DATE})", s) \
                or re.search(rf"past sixty days|past 60 days", s)
            if kind == "sell" and re.search(r"\bsold an aggregate of\b", s):
                a["aggregate"] = True
                agg_sell = a
            elif kind == "sell" and agg_sell is not None:
                agg_sell.setdefault("legs", []).append(a)
                break
            out.append(a)
            break
        else:
            # 转换 (优先股 -> 普通股, A -> B): "converted X shares of ... into Y shares"
            # "converted 20,977 shares of Series B-1 ... and 33,135 shares of Series B-2 ...
            # into 7,592,307 shares of Common Stock" —— 来源可能不止一类, 逐段取
            m = re.search(rf"(?:converted|conversion of (?:the )?)\s*(.*?)\binto ({NUM}) shares of ([^.,;]+)", s)
            src = re.findall(rf"({NUM}) shares of (.*?)(?=,?\s+and\s+{NUM}\s+shares|$)",
                             m.group(1)) if m else []
            if m and src:
                out.append({"kind": "convert", "date": _date_in(s),
                            "from": [(int(n_.replace(",", "")), _cls(c)) for n_, c in src],
                            "shares": int(m.group(2).replace(",", "")),
                            "to_class": _cls(m.group(3)),
                            "mandatory": "mandatory conversion" in low,
                            "effective": (_iso(re.search(rf"effective on ({DATE})", s).group(1))
                                          if re.search(rf"effective on ({DATE})", s) else None)})
                continue
            m = re.search(rf"conversion will be effective on ({DATE})", s)
            if m and out and out[-1]["kind"] == "convert":
                out[-1]["effective"] = _iso(m.group(1))
                continue
            if re.search(r"\bdonated\b|\bgifted\b", low):
                # "donated 9,000,000 shares ... to the X Foundation and 1,000,000 shares ...
                # to each of the A, the B and the C" -> 9,000,000 + 1,000,000 x 3
                segs = re.findall(rf"({NUM}) shares of .*? to (each of )?(the .*?)(?=,? and (?:{NUM}) shares|\.?$)", s)
                total = sum(int(n_.replace(",", "")) * (_recipients("to each of " + who) if each else 1)
                            for n_, each, who in segs)
                if total:
                    out.append({"kind": "gift", "date": _date_in(s), "shares": total})
                    continue
            intends = re.search(rf"intends to distribute an aggregate of ({NUM}) shares[^.]*charitable", s)
            if intends:
                out.append({"kind": "gift", "date": None, "planned": True,
                            "shares": int(intends.group(1).replace(",", ""))})
                continue
            # 基金把股票实物分给出资人 (Khosla): 有"In the aggregate, N shares ... distributed"
            m = re.search(rf"In the aggregate, ({NUM}) shares[^.]*?(?:were )?distributed", s)
            if m:
                rng = re.search(rf"Between\s+({DATE})\s+and\s+({DATE})", text)
                out.append({"kind": "distribute", "shares": int(m.group(1).replace(",", "")),
                            "start": _iso(rng.group(1)) if rng else None,
                            "end": _iso(rng.group(2)) if rng else None})
                continue
            m = re.search(rf"distributed an aggregate of ({NUM}) shares", s)
            if m:
                out.append({"kind": "distribute", "date": _date_in(s),
                            "shares": int(m.group(1).replace(",", "")),
                            "charity": "charitable" in low})
                continue
            m = re.search(rf"\btransferred ({NUM}) shares", s)
            if m:
                out.append({"kind": "transfer", "date": _date_in(s),
                            "shares": int(m.group(1).replace(",", ""))})
    # 合计句 + 逐笔句: 逐笔加总等于合计才给加权均价和日期区间, 否则只给合计
    if agg_sell is not None and agg_sell.get("legs"):
        legs = agg_sell.pop("legs")
        if all(x["price"] for x in legs) and sum(x["shares"] for x in legs) == agg_sell["shares"]:
            agg_sell["price"] = sum(x["shares"] * x["price"] for x in legs) / agg_sell["shares"]
            agg_sell["vwap"] = True
            ds = sorted(x["date"] for x in legs if x["date"])
            if ds:
                agg_sell["start"], agg_sell["end"] = ds[0], ds[-1]
        agg_sell["legs_n"] = len(legs)
    return out


def activist(purpose: str) -> str | None:
    """Item 4 里肯定句提到董事会 / 提案 / 收购 / 私有化 -> 命中的短语; 套话 (否定句、
    "保留权利") 不算。"""
    for s in sentences(purpose):
        m = _ACTIVIST_RE.search(s)
        if m and not _NEGATION_RE.search(s):
            return m.group(0)
    return None


# --------------------------------------------------------------------------
# 摘要与级别
# --------------------------------------------------------------------------

def _d(iso: str | None) -> str:
    return iso[5:] if iso else ""


def _sh(n: float | int | None) -> str:
    return f"{int(n):,} 股" if n is not None else "? 股"


def _usd(x: float) -> str:
    if x >= 1e8:
        return f"${x / 1e8:.2f} 亿"
    if x >= 1e4:
        return f"${x / 1e4:,.0f} 万"
    return f"${x:,.0f}"


def action_text(a: dict) -> str:
    k = a["kind"]
    if k in ("sell", "buy"):
        if a.get("agreement"):
            verb = "协议卖出" if k == "sell" else "协议买入"
        else:
            verb = ("大宗卖出" if a.get("block") else "卖出") if k == "sell" else "买入"
        when = (f"{_d(a['start'])}~{_d(a['end'])}" if a.get("start") and a.get("start") != a.get("end")
                else _d(a.get("date") or a.get("start")))
        t = f"{when} {verb} {_sh(a['shares'])}"
        if a.get("implied"):
            # 原文只给总价: 写总价, 每股价是折算的, 标明
            t += f", 总价 {_usd(a['total'])} (折合 ${a['price']:,.2f}/股)"
        elif a.get("price"):
            t += f" @ {'均价 ' if a.get('vwap') else ''}${a['price']:,.2f}"
            total = a.get("total") or a["shares"] * a["price"]
            t += f" (≈{_usd(total)})"
        elif a.get("total"):
            # #49 评审: 原文有合计金额、没有每股价 —— 金额照写
            t += f", 合计 {_usd(a['total'])}"
        if a.get("tax"):
            t += " — RSU 归属代扣税 (sell-to-cover)"
        if a.get("legs_n"):
            t += f", {a['legs_n']} 笔"
        return t
    if k == "plan":
        t = f"{_d(a.get('date'))} 签 10b5-1 卖出计划, 最多 {_sh(a['shares'])}"
        if a.get("from"):
            t += f", {_d(a['from'])} 起可卖"
        if a.get("until"):
            t += f", {a['until']} 到期"
        return t
    if k == "convert":
        src = " + ".join(f"{n:,} 股{c[:40]}" for n, c in a["from"])
        t = (f"{_d(a.get('date'))} {'公司强制' if a.get('mandatory') else ''}转换 "
             f"{src} → {_sh(a['shares'])}{a['to_class'][:40]}")
        if a.get("effective"):
            t += f" ({a['effective'][5:]} 生效)"
        return t
    if k == "gift":
        if a.get("planned"):
            return f"拟分给合伙人用于慈善捐赠 {_sh(a['shares'])} (无对价)"
        return f"{_d(a.get('date'))} 捐赠 {_sh(a['shares'])} (无对价)"
    if k == "distribute":
        when = (f"{_d(a.get('start'))}~{_d(a.get('end'))}" if a.get("start") else _d(a.get("date")))
        if a.get("charity"):
            return f"{when} 分给合伙人用于慈善捐赠 {_sh(a['shares'])} (无对价)"
        return f"{when} 实物分配给出资人 {_sh(a['shares'])} (无对价, 拿到的出资人可以自由卖)"
    if k == "transfer":
        return f"{_d(a.get('date'))} 转让 {_sh(a['shares'])}"
    return k


def summarize(info: dict, subject_cik: int) -> dict | None:
    """parse_xml 的结果 -> {"tier", "label", "detail"}; 不是这只票的 13D -> None。"""
    if info.get("issuer_cik") != subject_cik:
        return None
    persons = [p for p in info["persons"] if p["name"]]
    lead = max(persons, key=lambda p: (p["shares"] or 0), default={"name": "?", "shares": None, "pct": None})
    acts = actions(info["purpose"] + " " + info["tx"])
    act = activist(info["purpose"])
    kinds = {a["kind"] for a in acts}
    pct = lead["pct"]
    initial = info["form"] == "SCHEDULE 13D"
    sells = [a for a in acts if a["kind"] == "sell" and not a.get("tax")]
    if initial:
        tier, label = "important", "新进 5% 以上大股东 (13D: 非被动持有)"
    elif pct == 0 or (pct is not None and pct < 5 and (sells or "distribute" in kinds)):
        tier, label = "important", "大股东清仓 / 降到 5% 以下"
    elif pct is not None and pct < 5 and not acts:
        tier, label = "headline", "大股东已降到 5% 以下 (最后一份 13D)"
    elif sells:
        tier, label = "important", "大股东减持"
    elif "plan" in kinds:
        tier, label = "important", "大股东签 10b5-1 卖出计划"
    elif "buy" in kinds:
        tier, label = "important", "大股东增持"
    elif act:
        tier, label = "important", "大股东表态 (Item 4)"
    else:
        tier = "headline"
        # 有捐赠就叫捐赠 (巴菲特: 先 A 转 B 再捐, 转换只是手续)
        label = next((lab for k, lab in (("gift", "大股东捐赠"),
                                         ("distribute", "基金实物分配给出资人"),
                                         ("convert", "大股东转换股份"),
                                         ("transfer", "大股东转让")) if k in kinds),
                     "13D 修正")
        if "sell" in kinds:             # 只有 sell-to-cover
            label = "大股东代扣税卖出 (sell-to-cover)"
    who = lead["name"] + (f" 等 {len(persons)} 方" if len(persons) > 1 else "")
    # 多类股的公司 (BRK: 13D 报的是 A 股) 写明类别, 普通股不写
    cls = _cls(info.get("class") or "").strip()
    cls = "" if cls in ("", "普通股") else f" {cls}"
    hold = (f"持 {_sh(lead['shares'])}{cls} ({pct:g}%)" if pct is not None
            else f"持 {_sh(lead['shares'])}{cls}")
    head = f"{who} {hold}" + (f", 事件日 {info['event_date']}" if info.get("event_date") else "")
    body = [action_text(a).strip() for a in acts[:MAX_ACTIONS]]
    if len(acts) > MAX_ACTIONS:
        body.append(f"另 {len(acts) - MAX_ACTIONS} 项见原文")
    if act:
        body.append(f"Item 4 提到 \"{act}\"")
    if not body:
        body.append("操作没解析出来, 看原文")
    return {"tier": tier, "label": label, "detail": head + " — " + "; ".join(body),
            "actions": acts}
