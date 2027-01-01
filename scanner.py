#!/usr/bin/env python3
"""Left/right-side watchlist scanner (开盘异动 + 尾盘信号).

Two scheduled passes over a fixed watchlist (watchlist.toml), mechanically
applying the rules from 危机黄金与左右侧交易-实战笔记.md:

  open  pass (~09:45 ET): overnight gaps, value-zone entries, earnings
        today/next days, regime changes, trailing-stop warnings.
        NO right-side confirmations — those are close-based by design.
  close pass (~15:45 ET): full signal engine per ticker:
        - right-side confirmation, 2 of 3: stopped making new lows /
          reclaimed the 20dma on volume / broke the 20d high
          (only counted after an actual pullback — a quiet uptrend never
          "confirms")
        - state machine UPTREND/PULLBACK/LEFT_ZONE/CONFIRMED/TREND with a
          20dma trailing-stop alert once right-side
        - VIX/VIX3M regime gate: stage 1 (inverted) = sellers only, no new
          right-side entries; stage 2 window (inversion just resolved) =
          LEAP entries allowed ("buy the relief, not the panic")
        - concrete option tickets: CSP (2-4wk delta 0.10-0.15 normal /
          weekly 16-rule distance in panic, never across earnings) and
          LEAP calls (deep ITM 0.70-0.85 delta, 450-1100 DTE Jan cycle,
          OI >= 500, spread <= 5%, extrinsic <= 40%, enter after earnings)

Data: yfinance only (prices, chains, earnings calendar) — free, ~15min
delayed, quotes zero out overnight, so both scan windows sit inside US RTH
by construction (a freshness gate skips holidays/half-days).

Value zones are YOUR judgment, maintained by hand in watchlist.toml; the
scanner only measures distance to them. Left-side suggestions stay off for
tickers without a zone. Not investment advice — the tickets follow the
playbook mechanically and know nothing the tape doesn't.

Exit codes: 0 = report written, 3 = intentionally skipped (outside window,
duplicate run, market not live), 1 = error.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import math
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yfinance as yf

import btcratio
import calendar_events
import cta_state
import extras
import filings8k
import fulltext
import insider
import mnav
import bigtrades
import tradeflow
import optflow
import revisions
import shortside
import whymove
import volprofile

# ETFs have no earnings calendar — silence yfinance's 404 chatter
import logging
logging.getLogger("yfinance").setLevel(logging.CRITICAL)

ET = ZoneInfo("America/New_York")
BASE = Path(__file__).resolve().parent
REPORTS = BASE / "reports"
DATA = BASE / "data"
STATE_FILE = DATA / "state.json"
IV_HISTORY = DATA / "iv_history.csv"
OPTFLOW_HISTORY = DATA / "optflow_history.csv"   # 期权异动的自建基线 (optflow.py)
BIGTRADE_SNAPS = DATA / "optchain"               # 逐合约快照, 每个尾盘一份 (bigtrades.py)
BIGTRADE_KEPT = DATA / "oi_kept.csv"             # 每个标的每天的留仓率
BIGTRADE_LOG = DATA / "bigtrades.csv"            # 列出过的期权大单流水
BIGTRADE_FLOW_LOG = DATA / "bigtrade_flow.csv"   # 大单的方向 / 配对 / 开平仓流水 (tradeflow.py)
BIGTRADE_NOTES = DATA / "bigtrade_notes.json"    # 大单的 AI 解读, 同一组不问第二次
# iv_history.csv 里 iv30 的算法版本 (2026-09-28, lesson.md "30 天平值 IV 换算法")。
# 自建 IVP 只拿同一版本的行排位, 旧版本的行留在文件里备查、不参与 —— 换算法
# 等于重置 IVP 历史, 但不删数据。以后再换口径: 改这个值, 旧行自动退出排位。
#   (无标记)  2026-09-04 ~ 09-25: contract_iv, Yahoo impliedVolatility 列优先
#   "mid"     2026-09-28 起: mid_first_iv, bid/ask mid 按扫描器模型反解优先
# 影子列 iv30_ycol: 同一次扫描按旧算法再算一遍, 只记录不排位 —— 新旧对比只有在
# 收盘扫描 (15:45 ET, 实时盘口) 才成立: 盘外 Yahoo 会清空盘口, IV 列变成 1e-05,
# 旧算法也退回反解, 两者恒等 (9/28 离线对比就撞上了)。攒够 20 个交易日用
# research/iv30_method_compare.py --history 比较, 结论后删掉影子列 (todo.md #5)
IV30_METHOD = "mid"
# 推荐流水账 (复盘用): 只增不改, 每行一张真票。选 JSONL 的理由见 journal_rows
JOURNAL = DATA / "recommendations.jsonl"
CONFIG_FILE = BASE / "watchlist.toml"

RATE = 0.04                      # risk-free for BS delta/IV inversion
SKIP = 3                         # exit code for intentional no-op runs

# ET windows the auto mode accepts. launchd fires at 4 fixed Brisbane times
# (2 candidates per scan to survive the US DST shift); whichever lands inside
# a window runs, the rest exit SKIP. Duplicates are caught by report-exists.
OPEN_WINDOW = ((9, 40), (10, 50))
CLOSE_WINDOW = ((15, 30), (16, 5))
# 晚间内部人检查 (--mode insider)。EDGAR 每天美东 22:00 停止收件, 当天的
# Form 4 到这时已经齐了 (实测 71% 在收盘后 16:00-22:00 提交)。cron 在布里斯班
# 12:15 / 13:15 各一发 (= 22:15 EDT / 22:15 EST), 窗口只放过 22 点那一发
INSIDER_WINDOW = ((22, 5), (22, 59))
# 盘后/盘前快查 (--mode sec-fast, 2026-12-10): 新的 🔴 / 🟠 每 15 分钟一发 (⚪ 留给开盘
# 报告)。起因: NVDA 12-09 16:39 ET 交的 8-K 到 22:15 晚间检查才发信, 整段盘后 (到 20:00)
# 都错过了。只有 🟠 8-K 的那封主题不带 ALERT (手机不响)。
# 盘后窗口从 16:10 起 (尾盘报告窗口到 16:05, 首发是 16:15), 止于 21:59 让出 22:15 晚间
# 检查; 盘前窗口止于 09:29, 让出 09:45 开盘报告。两边写同一份 8k_seen.json, 偶尔重叠
# 最坏是一条重报一次
SEC_FAST_WINDOWS = (((16, 10), (21, 59)), ((4, 0), (9, 29)))

MAX_STALE_TRADE_DAYS = 5         # option lastPrice older than this = unusable

# NYSE 全休市日 + 半日市 (13:00 ET 收盘)。交易所提前数年公布, 所以这里显式
# 列表而不是问盘面 —— 理由见 expected_report_modes(): "那天没数据"既可能是
# 休市也可能是数据源坏了, 盘面分不开这两种, 而它们要走相反的分支。
# 覆盖范围外一律按整日交易算 (即照常报警), 所以过期的表只会变吵不会变哑。
# 半日市宁缺勿滥: 多列一天会让真丢的 close 报告静默, 少列一天只是误报一次。
NYSE_CALENDAR_THROUGH = date(2027, 12, 31)
NYSE_HOLIDAYS = frozenset(map(date.fromisoformat, (
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
    "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31",
    "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
)))
NYSE_HALF_DAYS = frozenset(map(date.fromisoformat, (
    "2026-11-27", "2026-12-24",   # 感恩节次日 / 平安夜
    "2027-11-26",                 # 感恩节次日 (2027 平安夜就是圣诞观察日, 全休)
)))



# --------------------------------------------------------------------------
# Config / persistence
# --------------------------------------------------------------------------

TICKER_DEFAULTS = {"kind": "stock", "options": True, "high_beta": False,
                   "value_zone": None, "zone_asof": None, "two_x": None,
                   "notes": "",
                   # 空头面的手工备注 (shortside.report_block): 自动判断不出的结构性
                   # 空头 —— 可转债、远期出售的对冲盘 —— 记一句, 报告里跟在那只后面
                   "short_note": "",
                   # 8-K 提醒里屏蔽的条目号 (filings8k.py), 如 MSTR 每周 BTC 买入
                   # 公告 ["7.01", "8.01"]。元组: 默认值共享, 不能是可变 list
                   "mute_8k": (),
                   # "为什么在动" 的板块基准 ETF (whymove.py), 如 NVDA = "SMH"; 空 = 只对 SPY
                   "peer": "",
                   # "为什么在动" 的新闻过滤: 标题含代码或这些词才列 (Yahoo 个股 RSS 混别家新闻)
                   "news_kw": ()}

SETTINGS_DEFAULTS = {
    "gap_alert_pct": 1.5,        # open pass: flag |gap| above this
    "move_alert_pct": 2.0,       # open pass: flag |move since prev close|
    # 为什么在动 (whymove.py): |涨跌| >= why_pct 必出; >= move_alert_pct 且
    # 相对基准的残差 >= why_resid_z 个σ 也出
    "why_pct": 3.0,
    "why_resid_z": 2.5,
    "volume_surge": 1.5,         # x 20d avg volume = "放量"
    "near_zone_pct": 5.0,        # within this % above zone top = NEAR_ZONE
    "earnings_alert_days": 2,    # open pass: flag earnings within N days
    # CSP (剧本: 平时 2-4 周 delta 0.10-0.15)
    "csp_delta_lo": 0.10, "csp_delta_hi": 0.15, "csp_delta_target": 0.12,
    "csp_dte_normal": [12, 31],  # 平时卖 2-4 周
    "csp_dte_panic": [4, 10],    # 恐慌期卖周权
    "csp_min_oi": 200, "csp_min_mid": 0.20,
    "csp_min_annualized": 10.0,  # 年化下限 % (moomoo 筛选器同口径 10~80)
    # 区内远档 CSP (2026-09-28): 价格在价值区上方超过 near_zone_pct 时, 常规 CSP
    # 不出票; 但高 IV 标的的区内行权价远在价外也有年化 (9/24 COHR 291, 手动卖了
    # 区内的 250P)。区内行权价 + delta <= 此值 + 年化/权利金过常规下限才出票, 取
    # 满足条件的最高行权价, 票上标"区内远档"。只在 NORMAL 期; 不达标静默不出
    "csp_zone_far": True,
    "csp_zone_far_max_delta": 0.10,
    "sixteen_rule_mult": 2.75,   # 距离 >= 2.5-3 x IV/16 x sqrt(DTE)
    # 正股分批 (剧本: 档位更深、间距更大、末档留给真正的恐慌价)
    "ladder_panic_discount": 0.18,   # 末档 = 区间下沿再打 18% 折扣
    # 回踩 call spread (剧本: 突破后首次回踩 -> 3-6 个月 call spread)
    "spread_dte": [80, 200],
    "spread_long_delta": 0.60, "spread_short_delta": 0.30,
    "spread_min_reward_risk": 0.6,  # 0.60/0.30 价差正常 ~1:1 — 低于此=报价失真
    # 回踩 spread 的财报缓冲 (2026-09-28, 与 LEAP 同口径): spread 净买 vega,
    # 财报前开仓会吃 IV crush。9/24 COHR 那张 113 天就跨了 11/05 财报 (当时 42 天
    # 外, 不在缓冲内, 只提示); 缓冲内被拦的回踩不烧一次性标记, 财报后再回踩再提示
    "spread_earnings_buffer_days": 14,
    "trend_middle_days": 30,     # TREND 持续 N 天 -> 2x/PMCC 工具切换提示
    "two_x_vix_max": 25.0,       # 波动收敛门: VIX 低于此才提示 2x/PMCC
    # LEAP
    "leap_dte": [450, 1100],
    "leap_delta_index": [0.70, 0.80],
    "leap_delta_stock": [0.75, 0.85],
    "leap_min_oi": 500, "leap_max_spread_pct": 5.0,
    # OI 低到这个数以下时, note 的措辞升级成"几乎无二级市场" —— 只改措辞,
    # 不改去留。**OI 不是可成交性的证据**: 2026-09-21 的 TSM 2029-01-19 340C
    # 是 OI=1, 但双边价差只有 2.0% (当天八张 LEAP 里最窄的), 做市商在真报价;
    # 同一天 OI=97 的 COHR 价差反而 5.7%。OI 量的是已累积持仓, 价差量的才是
    # 当下能不能成交 —— 别拿前者当后者用 (一版写成硬拦, 被这组数据证伪)。
    "leap_thin_oi": 50,
    # 到期周期的成熟度权衡: 最接近 730 DTE 的那个到期若比 slack 窗口内的
    # 另一个"生"上 ratio 倍 (OI 总量), 就让给成熟的那条链。LEAP 周期刚上市
    # 时整条链 OI 接近 0, 而 |851-730| < |487-730| 会让扫描器在上市当天就
    # 跳过去 —— 2026-09-21 的 TSM/ISRG 就是这么落到 2029 新链上的, 而 2028
    # 的成熟链 (TSM OI 2816 / 价差 2.2%) 就在旁边。
    "leap_exp_dte_slack": 250, "leap_exp_depth_ratio": 10.0,
    "leap_exp_max_probe": 3,     # 最多多取 N 条链, 限住额外的行情请求
    "leap_max_extrinsic_pct": 40.0,
    # 指数不拿外在价值做过滤, 只提示 (2026-09-28, todo.md #4): 指数 delta 带 0.70-0.80
    # 与"外在 <= 40%"直接矛盾 —— 后者在 16 个月以上会把指数逼到 0.80+ (QQQ Jan'28:
    # 0.70δ 外在 61% / 0.75δ 45% / 0.80δ 33%)。40% 是给高 IV 个股设的 vega 防线;
    # 指数 IV ~20-25%, 0.70δ 折成保险费率 ~7.4%/年、IV 降 3 点亏权利金 ~7%, 代价适中。
    # 以前没暴露是因为 Yahoo 列 IV 偏高把 delta 算低, 碰巧选到更深的档。
    # 指数的成本看票上的保险费率 %/年 与 BE% (BE <= 12% 那道门照旧)
    "leap_extrinsic_gate_index": False,
    # 到盈亏平衡 <= 12% (moomoo「Buy LEAP Call」筛选器同款, 0~12%)。ITM call
    # 有恒等式 BE = 现价 + 外在价值, 所以这条等价于"外在价值 <= 现价的 12%" ——
    # 和上面 leap_max_extrinsic_pct 量的是同一件事, 分母不同 (那条按权利金,
    # 这条按现价)。**软门**: 超了照出, 只在 notes 里挂旗标。
    "leap_max_be_pct": 12.0,
    "leap_earnings_buffer_days": 14,  # 财报前 <=2 周不进 LEAP (2026-08-09 校准)
    "leap_earnings_note_days": 30,    # 财报 15-30 天内出票但带提示
    # LEAP 的 IV 贵不贵 (2026-09-25, 与 stock-analysis 技能第 4 步同口径):
    # 读数 = 该到期日平值 IV ÷ **标的自身**滚动实际波动的中位数 (比值)。
    # 取代原来的"自建 IVP > 60": 那是 30 天口径, 财报后 NVDA 的 IV30 掉了
    # ~10 点而 Jan'28 只掉 ~2.5 点, 两个方向都会骗人; IV 绝对值也不能跨标的
    # 比 —— 同一天 NVDA/IBM 的 Jan'28 平值 IV 都是 ~39%, 比值却是 0.78 / 1.67。
    # 为什么是比值不是分位 (lesson.md 2026-09-25): 长窗口的实际波动分布很窄,
    # IV 只比中位数高 ~15% (今天多数大票都这样) 在分位上就是 81-99 —— 回放
    # 8 张历史推荐, 分位法拦了 6 张, 其中 3 张就是这种。比值与窗口长度基本无关
    # (同一只 TSM 换到期日, 分位 81→94, 比值 1.15→1.14)。
    # 1.25 不是"正常溢价": 长期限的波动消息基本不定价 (Dew-Becker 等 2017),
    # 今天比值 1.1-1.2 主要是近两年波动高于 10 年常态。它的含义是"容忍当前
    # 波动水平比常态高多少"。1.0 / 1.25 都是判断值, 没有回测; 流水账记了
    # iv_ratio, 样本攒够再校准。
    "leap_iv_ratio_bands": [1.0, 1.25],   # < 1.0 = A 便宜; 1.0-1.25 = B; > 1.25 = C 贵
    # 指数的阈值单列一组 (只管 kind="index"; GLD/DRAM 这类 etf 仍走个股线)。
    # 曾按 QQQ 一天的截面把指数 C 线设成 1.35 (相关性风险溢价); 9/25 用 SPX/NDX
    # 2007-2026 的指数代理回测 (research/leap_iv_index_backtest.py) 检验: 两者都是
    # 比值过 ~1.25 后 IV 才系统性高估事后波动, 不支持更宽的指数线, 改回与个股
    # 同线。设置保留, 便于以后有证据时分开 (lesson.md 2026-09-25 "指数 C 线")。
    # 升档没有单独的倍数, 就用同一条 C 线: IV > C线 x max(近1年, 近2年实际波动)
    # → 升一档。第一版升档是 1.15, 比 C 线 1.25 还严, 近期波动 ≈ 长期的稳定
    # 标的实际上 1.15 倍就被判贵, 1.25 的阈值被悄悄架空 (lesson.md 2026-09-25)
    "leap_iv_ratio_bands_index": [1.0, 1.25],
    # 贴线标注 (lesson.md 2026-09-25): 比值离分界 < 0.03、或平值 IV 离 58% 绝对门
    # < 2 个点时, note 写明"读数噪声就能翻档"。9/25 实测 SOFI 58.5% 刚过绝对门
    # (比值 0.94, 本来是 A), ISRG 比值 1.25 正压 B/C 线 —— 延迟报价的抖动足以
    # 让它们隔天换档。只标注, 不改档位。
    "leap_iv_edge_ratio": 0.03,
    "leap_iv_edge_abs": 0.02,
    "leap_iv_abs_gate": 0.58,        # 合约 IV >= 此值 = D 档, 不用 LEAP 表达
    "leap_iv_hist_years": 10,        # 实际波动分布取多少年日线
    # 平值 IV 的数据源 (2026-09-28): "cboe" = CBOE 免费延迟链 (与 stock-analysis 技能
    # 和指数回测同口径), 取不到/报价日对不上/现价差太多/链上缺该到期时自动退回
    # Yahoo mid 反解, 并在 note 里写明原因; "yahoo" = 只用 Yahoo。
    # 之前 SOFI 的 CBOE 56.2% vs Yahoo 58.5% 正好压在 58% 绝对门两边
    "leap_iv_source": "cboe",
    "cboe_timeout_s": 20,
    "cboe_max_spot_gap": 0.02,       # CBOE 现价与日线收盘差超此比例 = 不是同一时点
    "leap_iv_min_years": 5.0,        # 历史短于此, 中位数只代表一个 regime (带提示)
    # regime
    "stage2_window_bars": 10,    # trading days after inversion resolves
    # 解除窗口只按持续天数筛 (2026-09-28, 与 TV 指标 VIX_VIX3M 同定义): 2009 年以来
    # 持续 >=3 日的 29 次, 解除当日买 SPX 21日 +2.97%/79%, 63日 +6.32%/86%, 2009-17
    # 与 2018-26 两段都成立; 再加峰值 >=1.10 只剩 11 次且两段结论相反 (+0.17%/50%
    # vs +3.37%/86%)。倒挂定义是 >1.0, 所以 episode_min_peak=1.0 即不设峰值条件。
    "episode_min_days": 3, "episode_min_peak": 1.0,
    "episode_milestones": [5, 10, 15],   # 持续倒挂满这些天数时市场状态段给提示
    # 倒挂门控矩阵 (2026-09-02 研究: VIX 系族横评 + 回测证据实查)
    "vx_full_backwardation_halt": True,  # VX 全曲线倒挂 = 停开新票 (21/22 crash filter)
    "vx_curve_contracts": 5,             # 曲线形态看前 N 个月度合约
    "vvix_halt": 110.0,          # NORMAL 期 VVIX >= 此值 = 停开新 CSP
    "rr_dte": [20, 60],          # 25Δ risk reversal 取样窗口 (取最接近 35 DTE)
    "rr_delta_tol": 0.10,        # 链上找不到 |Δ-0.25|<=tol 的行权价 = 无读数
    "rr_invert_min_pts": 1.0,    # RR < -此值才亮倒挂旗标 (延迟报价噪声地板)
    "rr_max_rel_spread": 0.25,   # (ask-bid)/mid 超此值的报价不用于 RR
    "rr_min_oi": 10,             # RR 两腿的未平仓量地板
    # parity forward 的聚合: 初判 forward 附近取 N 档各自反解取中位数,
    # 档间极差/中位 超上限 = 报价面自相矛盾 → 无读数。F 误差以 ~5 vol
    # pts / 1% 的杠杆对称搬进 RR 两腿 (call 抬/put 压 — 与陈旧 spot 同
    # 形态), 而 rr_max_rel_spread=0.25 允许单腿 mid 合法偏 ~0.4%: 单档
    # 反解下一档正常噪声就能越过 rr_invert_min_pts=1.0 的地板。中位数
    # 灭 <=2 个离群档; 0.8% 极差再兜住"多数档都在漂"的乱报价面 (借券费
    # 是全曲线一致的平移, 极差不受影响, 难借券标的照常有读数)
    "rr_forward_pairs": 5,
    "rr_forward_max_disp": 0.008,     # 粗筛: 报价面整体自相矛盾时直接放弃
    # 旗标的可信度门不设成数值阈值 —— 见 rr25_snapshot: 候选 forward 之间
    # 必须对"是否倒挂"给出**一致判定**, 不一致就没有读数。
    # forward 反解 spot 与日线收盘的差超此值 = 日线陈旧。35 DTE 的正常持有
    # 成本 |F/S-1| = |e^((r-q)T)-1| 约 0.3%, 1.5% 已是其 5 倍; 难借券的负
    # rebate 可能触发, 但那种标的本来也值得看一眼 (2026-09-04 实测: 陈旧
    # 一天的日线造成 2.0%~16.5% 的差, 3% 会漏掉 MSFT 这档)
    "rr_spot_gap_warn": 0.015,
    # 期权异动 (optflow.py, 2026-12-01): 收盘跑时把每个标的所有到期日的当天成交
    # 按 张数 / 权利金金额 / Delta 敞口 三个口径汇总, 各自对比本标的的尾盘基线。
    # 每标的多拉 ~20-30 条链 (每条 ~0.2s, 4 线程), 上限 optflow_max_expiries
    "optflow_enabled": True,
    "optflow_max_expiries": 40,
    "optflow_baseline_days": 90,     # 基线 = 最近 N 个尾盘样本的均值
    "optflow_min_days": 10,          # 样本少于此只印绝对值, 不给倍数/判断
    "optflow_hot": 2.0,              # >= 此倍数 = 高
    "optflow_normal": 1.5,           # <  此倍数 = 平常 (三个快速判断的"平常")
    "optflow_cheap_px": 0.10,        # 成交价低于此 = "几美分合约", 单列占比
    "optflow_min_delta_cov": 0.6,    # 有可用 IV 的成交张数占比低于此, Δ 口径不下结论
    "optflow_exdiv_days": 5,         # 除息在 N 天内 + 深度实值 call 占金额过半 = 股息套利提示
    # 期权大单 (bigtrades.py, 2026-12-29): 逐合约看, 今天成交远大于昨日 OI = 待确认,
    # 下一个交易日 OI 真的增加 = 已确认。门槛用 2026-12-28 的 28 个标的校过: 约 15 个
    # 非深度实值的合约入选
    "bigtrade_enabled": True,
    # 不在 watchlist 里、只拉期权链的指数 / 宏观标的 (不出技术面, 不进概览)
    "bigtrade_extra": ["^SPX", "SPY", "IWM", "TLT", "HYG"],
    "bigtrade_min_dte": 5,           # 剩余天数少于此不看 (末日轮当天进出, OI 确认不了)
    "bigtrade_min_contracts": 5000,  # 一条腿至少这么多张
    "bigtrade_min_premium": 3_000_000,   # 单腿权利金到这里算大, 或者
    "bigtrade_min_lots": 25_000,     # 张数到这里 (便宜的虚值合约堆量, 金额不起眼)
    "bigtrade_vol_oi": 2.0,          # 待确认: 当天成交 >= N x 昨日 OI
    "bigtrade_oi_jump": 1.0,         # 已确认: 新增 OI >= N x 原 OI
    "bigtrade_max_rows": 12,         # 每张表最多列几行
    "bigtrade_flow_rows": 5,         # 方向 / 配对 (tradeflow.py) 每天最多列几组
    # 空头面 (shortside.py, 2026-10-28; 2026-11-14 按回测改): FINRA 空头股数 + IBKR
    # 借券费, 只做提示。占比档位出自 research/shortside_backtest.py (S&P 1500,
    # 2022-06~2026-05 入场, 满 6 个月约 13 万个样本): 占比越高之后波动越大、涨跌两头
    # 的极端都更多 (<5% 半年波动约 30%, 10-20% 约 45%, >=20% 约 52%), 不是方向信号;
    # 5-10% 已经偏高 (40%) 但 watchlist 里常年有几只在这档, 亮了就是背景噪声, 只在表里。
    # ⚠️ 只在进档那一期出, 在档期间表格里标档名; 跌破阈值 - short_pct_hyst 才算出档
    # (在 10% 上下来回跳的不每期报)。只给个股 (ETF 的空头含申赎和对冲盘)。
    # 旧规则 (占比 >=15%、一年新高、回补 >=5 天、较上期 >=+30% 任一条) 过去一年在
    # watchlist 亮 55 次, 41 次只因为一年新高; 新规则同期 3 次 ⚠️ + 2 次 ℹ️
    "short_pct_warn": 10.0,          # >= 此值进"偏高"档
    "short_pct_crowded": 20.0,       # >= 此值进"拥挤"档
    "short_pct_hyst": 1.0,           # 跌破阈值减这么多 (百分点) 才算出档
    # IBKR 普通券 0.25%, >= 5% 算难借券; 可借 < 10 万股算借不到 (10/28 全美最紧的
    # 几只里 QNT 还剩 20 万、IONQ 25 万, 都不亮)。这两条照旧每期亮 (报告段 + 标的详情)
    "short_fee_warn": 5.0,
    "short_avail_warn": 100000,
    # 回补天数不再单独亮 (回测: 占比 <10% 时回补 >= 5 天的半年波动 34%, 普通票 30%),
    # 只用来判"逼空条件齐了" = 拥挤档 + 回补 >= 此值 + 难借券 (借券费没有历史, 没回测)
    "short_dtc_warn": 5.0,
    # 空头单期 >= +此值% 且多出的股数 >= short_jump_float_pct% 流通股 -> ℹ️ 一行, 不打
    # ⚠️: 回测里单期大跳之后跟普通票一样; 常见于增发/可转债/远期出售/并购套利的对冲盘
    # (10/30 META +166% = 10/26 远期出售 4000 万股 + 强制可转换优先股)
    "short_jump_pct": 50.0,
    "short_jump_float_pct": 1.0,
    "short_timeout_s": 30,
    # zone 生命周期腐烂检测 (2026-09-05 zone 评审: 手工 zone 会烂 —
    # 4/15 旧锚在三周~一个月内作废而扫描器全程无感)
    "zone_asof_stale_days": 60,      # zone_asof 距今超此天数 = 超龄复核提醒
    "zone_flag_repeat_days": 7,      # 同一 zone 提示的重复间隔 (首发+每 N 天)
    # 漂移检测: 裸阈值不行 — 校准日就 +16~18% 的深接货带 (HOOD/AAPL 新带)
    # 会当天误报, 按带宽缩放又让 50% 宽的旧带永远不报 → 自校准: 阈值 =
    # max(基线, 校准日距离 ref + 余量), 连续 N 收盘才算 (回代: AAPL 旧带
    # 击穿后第 10 个交易日即报, 早于人工发现 ~3 周; 15 个新 zone 校准日
    # 全部静默)
    "zone_drift_run": 10,            # 漂移判定的连续收盘数
    "zone_drift_base_pct": 15.0,     # 上沿漂移阈值下限 (%)
    "zone_drift_margin_pts": 8.0,    # 自校准余量: 校准日距离 + N pts
    "zone_floor_instant_pct": 10.0,  # 下沿瞬时升格线: 收盘 < 下沿×(1-N%)
                                     # (取下沿与恐慌档 -18% 的中点)
}


TICKER_KINDS = ("index", "stock", "etf")


def _finite_num(x) -> bool:
    """有限数值。bool 是 int 的子类, 显式排除。

    nan/inf 必须在这里拦住: TOML 的 `nan` 是合法 float 字面量, 而 nan
    参与的比较**恒为 False** — near_zone_pct = nan 会让 NEAR_ZONE 判定
    永远不成立, 报告照常出、没有任何错误, 信号静默消失 (PR #10 评审)。"""
    return (isinstance(x, (int, float)) and not isinstance(x, bool)
            and math.isfinite(x))


def _valid_zone(zone) -> bool:
    """[低, 高] 两个有限正数, 低 < 高。"""
    return (isinstance(zone, (list, tuple)) and len(zone) == 2
            and all(_finite_num(x) for x in zone) and 0 < zone[0] < zone[1])


def load_config(path: Path = CONFIG_FILE) -> tuple[dict, dict]:
    """-> (settings, {symbol: ticker_cfg}). Ticker order follows the file.

    配置错误在装载时就炸, 不留到运行期 (zone 评审): 手编 15 行 zone 的
    那天, 一个字符串 zone / 拼错的键 / 大小写重复条目在这里报错是一条
    带原因的 ValueError; 漏到运行期就是每天扫描里被宽 except 吞掉的
    TypeError, 或者阈值默认值顶着你以为改过的名字继续生效。"""
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    unknown_top = set(raw) - {"settings", "tickers", "mnav", "btcratio"}
    if unknown_top:
        # [setting] / [ticker.QQQ] 这类表名手滑不会报错, 整段配置连同
        # 你以为改过的每个阈值一起被静默忽略 (PR #10 评审)
        raise ValueError(
            f"顶层未知表 (typo?): {', '.join('[' + k + ']' for k in sorted(unknown_top))} "
            f"— 只认 [settings] / [tickers.*] / [mnav.*] / [btcratio.*]")
    settings_raw = raw.get("settings", {})
    unknown = set(settings_raw) - set(SETTINGS_DEFAULTS)
    if unknown:
        raise ValueError(f"[settings] 未知键 (typo?): {', '.join(sorted(unknown))}")
    for k, v in settings_raw.items():
        # 值类型跟着默认值走 — TOML 引号手滑 (gap_alert_pct = "1.5")
        # 会穿过键白名单, 在 render_open 的比较处裸崩且没有报告
        default = SETTINGS_DEFAULTS[k]
        if isinstance(default, bool):
            ok = isinstance(v, bool)
        elif isinstance(default, (int, float)):
            ok = _finite_num(v)
        elif isinstance(default, list) and default and isinstance(default[0], str):
            # 标的名单 (bigtrade_extra): 长度随意, 空 = 不加
            ok = (isinstance(v, (list, tuple))
                  and all(isinstance(x, str) and x for x in v))
        elif isinstance(default, list):
            ok = (isinstance(v, (list, tuple)) and len(v) == len(default)
                  and all(_finite_num(x) for x in v))
        else:
            ok = isinstance(v, type(default))
        if not ok:
            raise ValueError(f"[settings] {k} 类型错误: 期望与默认值 "
                             f"{default!r} 同类, 得到 {v!r}")
    settings = {**SETTINGS_DEFAULTS, **settings_raw}
    # 空头档位的阈值之间也要校验 (PR #33 评审): 类型对了, 关系错了一样会坏 —— 拥挤 <= 偏高
    # 两档就不是有序的; 滞回 >= 偏高阈值, 出档线 <= 0, 进了档永远出不来; 滞回 >= 两档间距,
    # 掉到偏高线以下还算拥挤。shortside._tier_walk 依赖 0 < 偏高 < 拥挤、0 <= 滞回 < 两者
    warn, crowd, hyst = (settings["short_pct_warn"], settings["short_pct_crowded"],
                         settings["short_pct_hyst"])
    if not (0 < warn < crowd and 0 <= hyst < min(warn, crowd - warn)):
        raise ValueError(
            "[settings] 空头档位阈值要满足 0 < short_pct_warn < short_pct_crowded, "
            "0 <= short_pct_hyst < min(short_pct_warn, short_pct_crowded - short_pct_warn); "
            f"得到 warn={warn!r}, crowded={crowd!r}, hyst={hyst!r}")
    for k in ("short_jump_pct", "short_jump_float_pct", "short_dtc_warn"):
        if settings[k] < 0:
            raise ValueError(f"[settings] {k} 不能是负数, 得到 {settings[k]!r}")
    # BTC 财库 mNAV (mnav.py): [mnav.MSTR] 这类表随 settings 走 (键 "mnav"), 不在
    # SETTINGS_DEFAULTS 白名单里 —— 它不是 [settings] 的键, 是另一张顶层表;
    # 缺省不设 (整段不出), 设了就在这里按 mnav.validate_config 的规矩炸
    if "mnav" in raw:
        settings["mnav"] = mnav.validate_config(raw["mnav"], datetime.now(ET).date())
    # BTC 平台股 / BTC 比值 (btcratio.py): [btcratio.COIN] 同理, 另一张顶层表
    if "btcratio" in raw:
        settings["btcratio"] = btcratio.validate_config(raw["btcratio"], datetime.now(ET).date())
    tickers = {}
    for sym, tcfg in raw.get("tickers", {}).items():
        unknown = set(tcfg) - set(TICKER_DEFAULTS)
        if unknown:
            raise ValueError(
                f"[tickers.{sym}] 未知键 (typo?): {', '.join(sorted(unknown))}")
        for k, v in tcfg.items():
            # 键名对了不代表值对: options = "false" 是合法 TOML 字符串,
            # 而非空字符串为真 — 想关期权票, 结果照常抓链出票 (PR #10 评审)
            if k in ("value_zone", "zone_asof"):
                continue                      # 下面单独校验 (都可为 None,
                                              # zone_asof 还收裸 date)
            default = TICKER_DEFAULTS[k]
            if k == "news_kw":
                # 空列表也不行 (#47 评审: all() 对空列表为真); 不想配就别写这个键
                if not (isinstance(v, (list, tuple)) and v
                        and all(isinstance(x, str) and x for x in v)):
                    raise ValueError(f"[tickers.{sym}] news_kw 必须是非空字符串列表, "
                                     f'如 ["Nvidia"], 得到 {v!r}')
                continue
            if k == "mute_8k":
                # 拼错的条目号 ("7.1") 不报错就等于没屏蔽 —— 每周刷屏照旧
                ok = (isinstance(v, (list, tuple))
                      and all(isinstance(x, str) and filings8k.ITEM_RE.match(x)
                              for x in v))
                if not ok:
                    raise ValueError(f"[tickers.{sym}] mute_8k 必须是条目号列表, "
                                     f'如 ["7.01", "8.01"], 得到 {v!r}')
                continue
            if isinstance(default, bool):     # options / high_beta
                ok = isinstance(v, bool)
            elif isinstance(default, str):    # kind / notes / peer
                ok = isinstance(v, str)
            else:                             # two_x: 默认 None
                ok = v is None or isinstance(v, str)
            if not ok:
                raise ValueError(f"[tickers.{sym}] {k} 类型错误: 期望与默认值 "
                                 f"{default!r} 同类, 得到 {v!r}")
        kind = tcfg.get("kind", TICKER_DEFAULTS["kind"])
        if kind not in TICKER_KINDS:
            # kind 只在三处相等比较里出现 — 拼错不报错, 只是悄悄换成
            # 个股 LEAP delta 带并让 ETF/index 的财报豁免失效
            raise ValueError(f"[tickers.{sym}] kind 未知: {kind!r} "
                             f"— 只认 {', '.join(TICKER_KINDS)}")
        cfg = {**TICKER_DEFAULTS, **tcfg}
        zone = cfg["value_zone"]
        if zone is not None:
            if not _valid_zone(zone):
                raise ValueError(
                    f"{sym}: value_zone 必须是 [低, 高] 两个正数 "
                    f"(低 < 高), 得到 {zone!r}")
            # 统一成 float — TOML 里 [45, 57.5] 混用 int/float 是合法的
            cfg["value_zone"] = [float(zone[0]), float(zone[1])]
        asof = cfg["zone_asof"]
        if asof is not None:
            if zone is None:
                raise ValueError(f"{sym}: zone_asof 只在设了 value_zone 时有意义")
            # TOML 裸日期解析成 date, 带引号是 str — 都归一成 ISO 字符串
            if isinstance(asof, datetime):
                asof = asof.date()
            if not isinstance(asof, date):
                try:
                    asof = date.fromisoformat(str(asof))
                except (ValueError, TypeError):
                    raise ValueError(f"{sym}: zone_asof 必须是日期 "
                                     f"(YYYY-MM-DD), 得到 {asof!r}") from None
            if asof > datetime.now(ET).date():
                # 年份 typo 会同时静默废掉超龄提醒 (age 恒负) 与拆股检测
                # (cutoff 在未来) — 装载时就拒, 别留两个机制无声关闭
                raise ValueError(f"{sym}: zone_asof {asof} 在未来 — 校准"
                                 "日期只能是今天或过去")
            cfg["zone_asof"] = asof.isoformat()
        key = sym.upper()
        if key in tickers:
            # [tickers.spcx] 与 [tickers.SPCX] 是合法的两张 TOML 表 —
            # upper() 归一后 last-wins 会静默丢前者
            raise ValueError(f"[tickers] 重复条目 (含大小写差异): {key}")
        tickers[key] = cfg
    if not tickers:
        raise ValueError("watchlist.toml has no [tickers.*] entries")
    return settings, tickers


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_state(state: dict) -> None:
    DATA.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False),
                          encoding="utf-8")


def journal_rows(results, d: str, mode: str, regime: dict) -> list[dict]:
    """把一次收盘扫描出的 CSP / LEAP 真票摊平成可复盘的记录 (纯函数).

    **为什么用 JSONL 而不是 JSON 数组或 CSV** (data/recommendations.jsonl):
      - 追加写: 每次扫描只 append 几行, 不需要读-改-写整个文件。中断/并发时
        最坏是少一行, 不会把整份历史写坏 —— state.json 那种整文件覆盖的写法
        对"只增不改"的流水账是错的风险取舍。
      - 每行独立可解析: 一行写坏不影响其余行, 手工 tail/grep/jq 都直接可用。
      - 嵌套字段: 票据带 notes 列表, CSV 得拍平成字符串 (仓库里 iv_history.csv
        存的是纯标量, 那里 CSV 合适, 这里不合适)。
      - pandas 一行读: pd.read_json(path, lines=True)。

    只记**真票** (skip_reason 的不记): 复盘要问的是"系统让我开的仓表现如何",
    没开的仓没有表现。skip 的理由本来就在当日报告里。

    spot/zone/stage 一起快照: 事后重建"当时的现价和接货带"既贵又容易错, 而且
    zone 是手工维护、会被重锚的 —— 不快照就永远对不回当时的判断。
    """
    rows = []
    stage = (regime or {}).get("stage")
    vix = (regime or {}).get("vix")
    for r in results:
        if r.get("error") or r.get("tech") is None or r.get("stale_data"):
            continue
        spot = r["tech"]["close"]
        cfg = r.get("cfg") or {}
        # 内部人买入快照 (2026-10-05 起): 只做提示、不进门控, 记下来是为了
        # 以后 review.py 能按"开仓前 90 天有没有内部人买入"分组复盘, 样本
        # 够了再决定要不要升级成信号。None = 没查/查不全 (ETF、指数、取数
        # 失败、本次没拉全), 0 = 查全了、确实没有 —— 两者不能混
        ins = r.get("insider") or {}
        ins_ok = ("cik" in ins and not ins.get("missing")
                  and not ins.get("partial_history"))
        s90 = ins.get("summary90")
        for kind in ("csp", "leap"):
            t = r.get(kind)
            if not t or "skip_reason" in t:
                continue
            rows.append({
                "date": d, "mode": mode, "symbol": r["symbol"], "kind": kind,
                "action": "SELL_PUT" if kind == "csp" else "BUY_CALL",
                "exp": t.get("exp"), "strike": t.get("strike"),
                "mid": t.get("mid"), "delta": t.get("delta"), "dte": t.get("dte"),
                "oi": t.get("oi"), "spread_pct": t.get("spread_pct"),
                # iv_src: 2026-09-24 起 LEAP 的 iv 改为反解 —— "mid" 盘口中间价 /
                # "last" 最近成交价 / "yahoo" 反解失败退回 Yahoo 列 (之前一律是
                # Yahoo 列, 深度实值偏高 ~9 pts)。旧行没有这个字段 = Yahoo 口径
                "iv": t.get("iv"), "iv_src": t.get("iv_src"), "src": t.get("src"),
                "spot_at_rec": spot,
                "annualized_pct": t.get("annualized_pct"),
                "cushion_pct": t.get("cushion_pct"),
                "breakeven": t.get("breakeven"),
                # LEAP 的两个旗标依据。**字段名与单位对齐 review.py 的回填**:
                # be_pct_at_rec 是小数, extrinsic_pct 是百分数 —— 否则同一列里
                # scan 行和 backfill 行会差 100 倍, 而旗标只在越界时才显形,
                # 这种错能安静地躺很久。
                "be_pct_at_rec": (t["be_pct"] / 100
                                  if t.get("be_pct") is not None else None),
                "extrinsic_pct": t.get("extrinsic_pct"),
                # LEAP 开仓时的 IV 档位 —— 复盘要能分出"C 档照开的票"表现如何
                "iv_band": (t.get("iv_gauge") or {}).get("band"),
                "iv_ratio": (t.get("iv_gauge") or {}).get("ratio"),
                "panic_mode": t.get("panic_mode"),
                "zone_far": t.get("zone_far"),     # 区内远档 CSP (2026-09-28 起)
                "zone": cfg.get("value_zone"), "zone_asof": cfg.get("zone_asof"),
                "high_beta": cfg.get("high_beta"),
                "ticker_kind": cfg.get("kind"),   # 复盘旗标要分指数/个股 (2026-09-28)
                "ticker_state": r.get("state"), "stage": stage, "vix": vix,
                "earnings": r.get("earnings"), "iv30": r.get("iv30"),
                "iv30_src": IV30_METHOD,           # 2026-09-28 起; 旧行无此字段 = Yahoo 列口径
                "notes": t.get("notes") or [],
                "insider_buyers_90d": ((s90["n_buyers"] if s90 else 0)
                                       if ins_ok else None),
                "insider_buy_usd_90d": ((round(s90["value"]) if s90 else 0)
                                        if ins_ok else None),
                "source": "scan",
            })
    return rows


def journal_key(row: dict) -> str:
    """去重键: 同一天同一标的同一腿同一合约只记一次。

    重跑 (DST 双发、看门狗补发、手工重算同一天) 不该把同一张票记成两笔 ——
    胜率的分母会被悄悄灌水, 而且只在**重跑过的那些天**灌水, 等于给历史加了
    一个与行情无关的偏差。
    """
    return "|".join(str(row.get(k)) for k in
                    ("date", "symbol", "kind", "exp", "strike"))


def append_journal(rows: list[dict], path=None) -> int:
    """追加去重后的记录 -> 实际写入行数。已存在的键静默跳过。"""
    if not rows:
        return 0
    path = path or JOURNAL
    path.parent.mkdir(exist_ok=True)
    seen = set()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                seen.add(journal_key(json.loads(line)))
            except json.JSONDecodeError:
                # 坏行不阻断写入 —— JSONL 选型的理由之一就是一行坏不影响其余
                continue
    fresh = [r for r in rows if journal_key(r) not in seen]
    if not fresh:
        return 0
    with path.open("a", encoding="utf-8") as f:
        for r in fresh:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return len(fresh)


def load_journal(path=None) -> list[dict]:
    """读回流水账, 坏行跳过 (不抛)。"""
    path = path or JOURNAL
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def next_persisted_state(prev: dict, r: dict, today: str) -> dict:
    """close 收盘后单标的 state.json 条目 (纯函数, 便于测试).
    - since: 状态变了才刷新
    - leap_window: 阶段2窗口 dedup key, 跨日携带
    - retested: 回踩一次性提示 — 新一轮确认重新计数, 本日回踩置位, 否则沿用
    - leap_pending / retest_pending: 被硬停牌拦下的一次性事件补发标记 —
      默认跨日**沿用**, 只在显式消耗 (真票发出 / 回踩已提示) 或确认周期
      死亡 (状态离开 CONFIRMED/TREND) 时清除。不能拿"本次结果没带标记"
      当消耗信号: --no-options 的非 manual 收盘跑在期权分析前就 return,
      会静默抹掉所有在途标记 (三轮评审)"""
    since = prev.get("since")
    if prev.get("state") != r["state"]:
        since = today
    entry = {"state": r["state"], "since": since}
    lw = r.get("leap_window") or prev.get("leap_window")
    if lw:
        entry["leap_window"] = lw
    # zone 生命周期监控状态: 本次结果直接覆盖 (zone_watch_update 自己
    # 负责沿用/归零), zone 被删时 r["zone_watch"] 为 None → 键自然消失
    if r.get("zone_watch"):
        entry["zone_watch"] = r["zone_watch"]
    # 拆股作废的粘性标记: analyze_ticker 只在 sig 仍匹配时携带 —
    # 重锚 (sig 变) 当日 r 不带, 键在这里自然掉落
    if r.get("zone_split"):
        entry["zone_split"] = r["zone_split"]
    # NORMAL 期 LEAP 被硬停牌拦下的补发标记: 确认转换是一次性的且会被
    # state.json 无条件消耗, halt 不该吞掉它 — 标记随右侧状态存活,
    # 止损出局 (转 PULLBACK) 即失效; 真票发出当日不再置位, 自然清除
    leap_pending = bool(prev.get("leap_pending") or r.get("leap_pending"))
    if r.get("leap_emitted"):           # 真票已发 = 显式消耗
        leap_pending = False
    if leap_pending and entry["state"] in ("CONFIRMED", "TREND"):
        entry["leap_pending"] = True
    retested = prev.get("retested", False)
    retest_pending = bool(prev.get("retest_pending") or r.get("retest_pending"))
    if r["state"] == "CONFIRMED" \
            and prev.get("state") not in ("CONFIRMED", "TREND"):
        retested = False                # 新一轮确认: 一次性提示重新计数
        retest_pending = False
    if r.get("retest") and not r.get("retest_deferred"):
        retested = True                 # 回踩已提示 = 显式消耗
        retest_pending = False          # (财报缓冲拦下的不算: 财报后再回踩再提示)
    if retested:
        entry["retested"] = True
    if retest_pending and entry["state"] in ("CONFIRMED", "TREND"):
        entry["retest_pending"] = True
    return entry


# --------------------------------------------------------------------------
# Market clock gating
# --------------------------------------------------------------------------

def in_window(now_et: datetime, window) -> bool:
    (h1, m1), (h2, m2) = window
    t = (now_et.hour, now_et.minute)
    return (h1, m1) <= t <= (h2, m2)


def resolve_mode(arg_mode: str, now_et: datetime) -> str | None:
    """'open'/'close' passthrough; 'auto' decides from the ET clock.
    Returns None when auto lands outside both windows (caller exits SKIP)."""
    if arg_mode != "auto":
        return arg_mode
    if now_et.weekday() >= 5:
        return None
    if in_window(now_et, OPEN_WINDOW):
        return "open"
    if in_window(now_et, CLOSE_WINDOW):
        return "close"
    return None


def market_is_live() -> bool:
    """SPY has printed a 1m bar in the last 20 minutes = US session live.
    Catches weekends, holidays and half-days without a holiday calendar.
    A dead feed raises instead of returning False — on a holiday Yahoo still
    serves the previous session's bars, so exception/empty means the data
    feed is broken and must surface as a FAILURE, not a silent skip."""
    try:
        bars = yf.Ticker("SPY").history(period="1d", interval="1m")
    except Exception as e:
        raise RuntimeError(
            f"SPY liveness fetch failed ({type(e).__name__}: {e})") from e
    if bars.empty:
        raise RuntimeError("SPY liveness fetch returned no bars — feed problem")
    last = bars.index[-1].to_pydatetime()
    return (datetime.now(timezone.utc) - last).total_seconds() < 20 * 60


def last_session_bar(day: str) -> datetime | None:
    """Last regular-session 1m bar SPY printed on `day` (YYYY-MM-DD, ET), or
    None when the tape shows no session that day.

    Pulls the week *ending* on `day` so "no bars anywhere" (broken feed —
    raises) stays distinguishable from "no bars on that date" (returns None);
    a single-day fetch makes those two look identical.

    NOTE: None is NOT proof the market was shut — a Yahoo outage looks exactly
    the same. Only ever use this to *contradict* a calendar, never to conclude
    a closure. See expected_report_modes().
    """
    d = datetime.strptime(day, "%Y-%m-%d").date()
    try:
        bars = yf.Ticker("SPY").history(
            start=(d - timedelta(days=6)).isoformat(),
            end=(d + timedelta(days=1)).isoformat(), interval="1m")
    except Exception as e:
        raise RuntimeError(
            f"SPY session fetch failed for {day} "
            f"({type(e).__name__}: {e})") from e
    if bars.empty:
        raise RuntimeError(
            f"SPY 1m history empty for the week ending {day} — feed problem")
    idx = bars.index
    idx = idx.tz_convert(ET) if idx.tz is not None else idx.tz_localize(ET)
    on_day = idx[idx.date == d]
    if len(on_day) == 0:
        return None
    return on_day[-1].to_pydatetime()


def _tape_session_end(day: str) -> datetime | None:
    """last_session_bar() 的不抛版本 —— 任何故障都当作"盘面无话可说"。
    只用来否决日历的沉默: 否决权可以缺席, 不可以误用。"""
    try:
        return last_session_bar(day)
    except Exception:
        return None


def expected_report_modes(day: str) -> tuple[list[str], str]:
    """看门狗对 ET 交易日 `day` 有权要求存在的报告: (modes, 人读的理由)。
    休市 [] / 半日市 ["open"] / 整日 ["open", "close"]。

    判据是**交易所日历**而不是盘面 —— 这是本函数与 market_is_live() 的关键
    分歧, 也是第一版的 bug。同样一句"那天没有 bar", 对扫描器意味着"别扫了"
    (安全方向: 最多少扫一次), 对看门狗却意味着"别报警"(危险方向: 真丢了也
    没人知道)。而"休市"和"数据源坏了"在盘面上长得一模一样, 所以 Yahoo 抽风
    的那个交易日, 第一版会两次扫描全 skip、看门狗还判成休市跟着闭嘴。
    **盘面能安全地回答"现在能不能扫", 回答不了"那天本该有没有"。**

    盘面因此只剩一个方向的权力: 日历说"该沉默"而盘面显示当天确实在交易时,
    否决这次沉默 (日历过期或临时休市判错了)。取不到盘面就不否决。这样盘面
    故障只可能让告警变多, 永远不会让告警消失。
    """
    d = datetime.strptime(day, "%Y-%m-%d").date()
    both = ["open", "close"]
    if d.weekday() >= 5:
        return [], "周末 — 本就不该有报告"
    if d > NYSE_CALENDAR_THROUGH:
        return both, f"NYSE 日历只覆盖到 {NYSE_CALENDAR_THROUGH} — 按整日算"
    if d in NYSE_HOLIDAYS:
        end = _tape_session_end(day)
        if end is not None:
            return both, (f"日历标为休市, 但盘面走到 {end:%H:%M} ET —"
                          " 日历过期, 按整日算")
        return [], "NYSE 休市 (假日) — 本就不该有报告"
    if d in NYSE_HALF_DAYS:
        end = _tape_session_end(day)
        if end is not None and (end.hour, end.minute) >= CLOSE_WINDOW[0]:
            return both, (f"日历标为半日市, 但盘面走到 {end:%H:%M} ET —"
                          " 日历过期, 按整日算")
        return ["open"], "NYSE 半日市 (13:00 ET 收盘) — 尾盘无盘可扫"
    return both, "NYSE 整日交易"


# --------------------------------------------------------------------------
# Regime: VIX/VIX3M term-structure state machine
# --------------------------------------------------------------------------

def inversion_episodes(ratio: pd.Series) -> list[dict]:
    """Contiguous runs of ratio > 1.0 -> [{start, end, days, peak, ongoing}].

    恰好 1.0 不算倒挂, 与 CBOE / thetrading.tools / TV 指标同口径 (2009 年以来
    只有 2015-09-17 一天正好等于 1.0)。"""
    episodes, cur = [], None
    for ts, val in ratio.items():
        if val > 1.0:
            if cur is None:
                cur = {"start": ts, "end": ts, "days": 0, "peak": float(val)}
            cur["days"] += 1
            cur["end"] = ts
            cur["peak"] = max(cur["peak"], float(val))
        elif cur is not None:
            episodes.append({**cur, "ongoing": False})
            cur = None
    if cur is not None:
        episodes.append({**cur, "ongoing": True})
    return episodes


def qualifying_episode(episodes: list[dict], s: dict) -> dict | None:
    """最近一轮已结束、够格开解除窗口的倒挂 (持续 >= episode_min_days)。"""
    qual = [e for e in episodes if not e["ongoing"]
            and e["days"] >= s["episode_min_days"]
            and e["peak"] >= s["episode_min_peak"]]
    return qual[-1] if qual else None


def relief_window_day(ratio: pd.Series, episodes: list[dict],
                      s: dict) -> int | None:
    """解除窗口第几日 (1 = 第一个 <=1.0 的收盘); 不在窗口里返回 None。

    从合格那轮的最后一个倒挂日起算 stage2_window_bars 个交易日: 期间再
    短暂倒挂时是 STAGE1 (窗口让位), 结束后仍在这 N 日内就恢复。"""
    if float(ratio.iloc[-1]) > 1.0:
        return None
    ep = qualifying_episode(episodes, s)
    if ep is None:
        return None
    day = len(ratio) - 1 - ratio.index.get_loc(ep["end"])
    return day if day <= s["stage2_window_bars"] else None


def classify_regime(ratio: pd.Series, s: dict) -> tuple[str, list[dict]]:
    """-> (stage, episodes). Stages:
    STAGE1_DEEP  ratio > 1.10 (显著压力: CSP 第二/三档)
    STAGE1       ratio > 1.0  (倒挂: 只做卖方, 右侧停)
    STAGE2_WINDOW inversion lasting >= 3d resolved within N bars
                 (解除窗口: LEAP/risk-reversal 允许)
    NORMAL       everything else
    """
    episodes = inversion_episodes(ratio)
    r = float(ratio.iloc[-1])
    if r > 1.10:
        return "STAGE1_DEEP", episodes
    if r > 1.0:
        return "STAGE1", episodes
    if relief_window_day(ratio, episodes, s) is not None:
        return "STAGE2_WINDOW", episodes
    return "NORMAL", episodes


CBOE_HISTORY_URL = ("https://cdn.cboe.com/api/global/us_indices/"
                    "daily_prices/{}_History.csv")


def _cboe_series(name: str) -> pd.Series:
    """Official CBOE daily closes. Primary source for the VIX complex —
    Yahoo's ^VIX3M/^VIX9D feeds go stale for weeks at a time (observed
    2026-08: ^VIX3M frozen since 07-17 while ^VIX stayed current).
    VIX/VIX3M/VXN files carry an OHLC 的 CLOSE 列; VVIX 只有两列
    (DATE,VVIX) — 没有 CLOSE 时取第二列。"""
    req = urllib.request.Request(CBOE_HISTORY_URL.format(name),
                                 headers={"User-Agent": "Mozilla/5.0"})
    text = urllib.request.urlopen(req, timeout=30).read().decode()
    df = pd.read_csv(io.StringIO(text))
    col = "CLOSE" if "CLOSE" in df.columns else df.columns[1]
    ser = pd.Series(df[col].astype(float).values,
                    index=pd.to_datetime(df["DATE"], format="%m/%d/%Y"))
    return ser.tail(400)


def _yahoo_vix_pair() -> tuple[pd.Series, pd.Series]:
    df = yf.download(["^VIX", "^VIX3M"], period="1y", interval="1d",
                     auto_adjust=False, progress=False)["Close"]
    return df["^VIX"].dropna(), df["^VIX3M"].dropna()


CBOE_QUOTE_URL = "https://cdn.cboe.com/api/global/delayed_quotes/quotes/_{}.json"


def _cboe_delayed(name: str) -> tuple[float, datetime]:
    """15-min delayed intraday index level + last trade time (ET, naive)."""
    req = urllib.request.Request(CBOE_QUOTE_URL.format(name),
                                 headers={"User-Agent": "Mozilla/5.0"})
    d = json.loads(urllib.request.urlopen(req, timeout=30).read())["data"]
    return float(d["current_price"]), datetime.fromisoformat(d["last_trade_time"])


YAHOO_INDEX = {"VIX": "^VIX", "VIX3M": "^VIX3M", "VVIX": "^VVIX"}


def _yahoo_intraday(name: str) -> tuple[float, datetime]:
    """Yahoo 1 分钟线的最后一根 -> (点位, 时间 ET naive)。开盘前回的是上一交易日,
    由调用方按日期判断。"""
    h = yf.Ticker(YAHOO_INDEX[name]).history(period="1d", interval="1m",
                                             auto_adjust=False)
    c = h["Close"].dropna() if "Close" in h else pd.Series(dtype=float)
    if c.empty:
        raise RuntimeError("Yahoo 1m 无数据")
    ts = c.index[-1]
    ts = (ts.tz_convert(ET).tz_localize(None) if ts.tzinfo else ts).to_pydatetime()
    return float(c.iloc[-1]), ts


def _intraday_level(name: str) -> tuple[float, datetime, str]:
    """盘中临时点: CBOE 延迟报价优先, 失败退 Yahoo -> (点位, 时间, 来源)。
    约 2026-11-20 起 CBOE delayed_quotes 跳转 cdn-api.cboe.com 后被 Cloudflare 拦 (403),
    盘中嫁接静默失效 (报告 11/20 收盘起不再带"盘中") —— 倒挂第一天要当天拦票, 不能晚一天。两边都挂才抛错,
    错误信息带两边原因。"""
    try:
        v, ts = _cboe_delayed(name)
        return v, ts, "CBOE"
    except Exception as e:
        cboe_err = f"CBOE {type(e).__name__}: {e}"
    try:
        v, ts = _yahoo_intraday(name)
        return v, ts, "Yahoo"
    except Exception as e:
        raise RuntimeError(f"{cboe_err}; Yahoo {type(e).__name__}: {e}") from e


VX_SETTLE_URL = ("https://www.cboe.com/us/futures/market_statistics/"
                 "settlement/csv?dt={}")


def parse_vx_settlement(text: str) -> list[tuple[str, float]]:
    """Monthly VX settlements from the CFE daily settlement CSV
    (Product,Symbol,Expiration Date,Price), sorted by expiry. Weekly rows
    (VX35/U6 ...) are excluded — the CSV pads them with the front-month
    price (observed 2026-09-01: six different weeklies all printing
    17.2528), so they carry no curve information. VXM/VA rows likewise."""
    out = []
    for line in text.splitlines()[1:]:
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4 or parts[0] != "VX":
            continue
        if not parts[1].startswith("VX/"):   # monthly = "VX/U6", weekly = "VX35/U6"
            continue
        try:
            out.append((parts[2], float(parts[3])))
        except ValueError:
            continue
    return sorted(out)


def vx_curve_state(prices: list[float], n_front: int = 5) -> str | None:
    """VX 期货曲线形态, 看前 n_front 个月度合约:
    FULL_BACKWARDATION   逐对递减 (eco3min 口径 — 2004 年以来 22 次,
                         21 次在 30 天内伴随 SPX >5% 回撤; 唯一漏网
                         2013 taper tantrum 只是局部倒挂)
    PARTIAL_BACKWARDATION  M1 > M2 但未全曲线
    CONTANGO             其余 (含混合形态)
    None                 合约不足 2 个, 无读数"""
    p = prices[:n_front]
    if len(p) < 2:
        return None
    diffs = [p[i + 1] - p[i] for i in range(len(p) - 1)]
    # 相邻月度平价 (tie) 是这个 feed 的实测形态 (未成交行填充) — 全程
    # 非升且至少一段真跌 = 实质全曲线倒挂, 严格 < 会被一个 tie 静默降级
    if all(d <= 0 for d in diffs) and any(d < 0 for d in diffs):
        return "FULL_BACKWARDATION"
    # tie 容忍只给 FULL (全程非升的曲线里一个填充平价不该静默降级)。
    # PARTIAL 是"前端承压"的判断, 必须真的 M1 > M2 — 平价前端 + 后段
    # 单点回落但整体上行是混合曲线, 归 CONTANGO; 否则警告会渲染出
    # "25.00 > 25.00" 这种自相矛盾的读数 (三轮评审)
    if diffs[0] < 0:
        return "PARTIAL_BACKWARDATION"
    return "CONTANGO"


def fetch_vx_curve(n_front: int = 5) -> dict:
    """Latest CFE settlement curve — walks back up to a week to find the
    most recent business day with rows (settlement publishes after the
    close, so intraday the newest file is yesterday's). Returns
    {'error': ...} instead of raising: the VX gate degrades to
    advisory-off when the feed is down, mirroring the vxn convention."""
    today = datetime.now(ET).date()
    last_err = "no settlement rows found"
    for back in range(7):
        dt = today - timedelta(days=back)
        if dt.weekday() >= 5:
            continue
        try:
            req = urllib.request.Request(VX_SETTLE_URL.format(dt.isoformat()),
                                         headers={"User-Agent": "Mozilla/5.0"})
            text = urllib.request.urlopen(req, timeout=30).read().decode()
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            continue
        rows = parse_vx_settlement(text)
        # VX 月度到期日当天上午结算之后, 前一交易日的文件里那份**已到期**
        # 合约仍在, sorted 之后会被当成 M1。临到期合约收敛到现货 VIX,
        # VIX 一跳就把曲线前端顶起来 — 长得像倒挂, 而它已经不可交易 →
        # 误报硬停牌。必须在完整性检查**之前**滤掉 (顺序反了的话, 滤完
        # 不足 n_front 会被当成"结算未发布"而多回看一天)
        rows = [(e, px) for e, px in rows if e > today.isoformat()]
        # 盘中/假日/未来日期该端点会回 1-2 行的 stub (HTTP 200) — 不足
        # n_front 个月度合约视为"当日结算未发布", 回看上一交易日, 绝不
        # 拿残缺曲线宣判 FULL_BACKWARDATION 硬停牌
        if len(rows) >= n_front:
            prices = [p for _e, p in rows]
            return {
                "as_of": dt.isoformat(),
                "state": vx_curve_state(prices, n_front),
                "m1": prices[0], "m2": prices[1],
                "m1_exp": rows[0][0], "m2_exp": rows[1][0],
                "m1_m2_pct": (prices[1] / prices[0] - 1) * 100,
                "n_contracts": len(rows),
            }
    return {"error": last_err}


def fetch_vvix() -> dict:
    """VVIX (VIX 期权隐含的 vol-of-vol) — CBOE 日收盘 + 同日盘中临时点,
    与 VIX 的 intraday graft 同约定. -> {'value','as_of'} or {'error'}.
    历史 CSV 冻结 (>5 交易日) 且盘中点也拿不到时按 error 报 — 这是唯一
    在 NORMAL 期硬拦 CSP 的门, 绝不能拿旧数当读数 (与 fetch_move 同约定;
    CBOE/Yahoo 指数 feed 断更有前科)."""
    # 两条路径必须**独立**: 历史 CSP 请求失败时盘中点仍可能是健康的,
    # 把它嵌在 CSV 成功之后的内层 try 里, 等于把文档写的"且"做成了"或"。
    # 而且失效方向是 fail-open — 这是 NORMAL 期唯一硬拦 CSP 的门, CSV
    # 端点打个嗝就静默关掉整道门 (三轮评审)
    val = as_of = None
    fresh = False
    errs = []
    try:
        ser = _cboe_series("VVIX")
        val, as_of = float(ser.iloc[-1]), str(ser.index[-1].date())
        fresh = int(np.busday_count(ser.index[-1].date(),
                                    datetime.now(ET).date())) <= 5
        if not fresh:
            errs.append(f"history stale (最新 {as_of})")
    except Exception as e:
        errs.append(f"history {type(e).__name__}: {e}")
    try:
        v_now, v_ts, v_src = _intraday_level("VVIX")
        if v_ts.date() == datetime.now(ET).date():
            val, as_of, fresh = v_now, f"{v_ts.date()} 盘中 {v_src}", True
        else:
            errs.append(f"delayed 非当日 ({v_ts.date()})")
    except Exception as e:
        errs.append(f"delayed {type(e).__name__}: {e}")
    if not fresh or val is None:
        return {"error": "; ".join(errs) or "no reading"}
    return {"value": val, "as_of": as_of}


def fetch_move() -> dict:
    """^MOVE (ICE BofA 美债波动率) — 只有 Yahoo 源, 无 CBOE 兜底。
    只在市场状态行显示读数, 不进门控 (见 assess_vol_gates 末尾注释)。
    Yahoo 指数 feed 会断更 (见 ^VIX3M 前科): 最新点老于 5 个交易日
    按 error 报, 不当读数用. -> {'value','as_of'} or {'error'}."""
    try:
        ser = yf.download("^MOVE", period="3mo", interval="1d",
                          auto_adjust=False, progress=False)["Close"]
        if hasattr(ser, "columns"):     # 单 ticker 也可能回 DataFrame
            ser = ser.iloc[:, 0]
        ser = ser.dropna()
        if ser.empty:
            return {"error": "empty feed"}
        last_date = ser.index[-1].date()
        age = int(np.busday_count(last_date, datetime.now(ET).date()))
        if age > 5:
            return {"error": f"stale (最新 {last_date})"}
        return {"value": float(ser.iloc[-1]), "as_of": str(last_date)}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


def assess_vol_gates(stage: str, vx: dict, vvix: dict, s: dict) -> dict:
    """Cross-signal gates layered on top of the VIX/VIX3M stage machine.
    -> {"halt_csp": str|None, "halt_new_longs": str|None, "warnings": [...]}
    halt_csp 拦新 CSP 票, halt_new_longs 拦 LEAP/回踩 spread —
    票据以 skip_reason 呈现, 原因随票可见。数据缺失 (error dict) 不拦:
    门控宁可漏也不能靠坏数据硬拦。"""
    halt_csp, halt_longs, warnings = None, None, []
    if vx.get("state") == "FULL_BACKWARDATION":
        # FULL 容忍相邻平价, 前端可能 m1 == m2 — 只渲染观测值, 不写 ">"
        base = (f"VX 期货全曲线倒挂 (M1 {vx['m1']:.2f} / M2 {vx['m2']:.2f}, "
                f"结算 {vx['as_of']}) — 2004 年以来 22 次中 21 次在 30 天内 "
                "SPX 回撤 >5%")
        # 消息必须与实际拦截范围一致 — 开关关闭时 CSP 在流, 不能仍写"停开新票"
        # 开关的语义是"放行**剧本恐慌档** CSP" (README) — 而 VX 全曲线
        # 倒挂恰恰可以与 VIX/VIX3M NORMAL 并存 (这正是本门存在的理由),
        # 所以不能让它在 NORMAL 期放行普通 CSP: 那正是本门要拦的场景
        if s["vx_full_backwardation_halt"]:
            halt_csp = halt_longs = (
                base + ": 停开新 CSP/LEAP/回踩 spread, 持有对冲 "
                "(恢复剧本恐慌档 CSP 关 vx_full_backwardation_halt)")
        elif stage.startswith("STAGE1"):
            halt_longs = (
                base + ": 停开新 LEAP/回踩 spread, 持有对冲 — CSP 已按 "
                "vx_full_backwardation_halt=false 放行 (剧本恐慌档)")
        else:
            halt_csp = halt_longs = (
                base + ": 停开新 CSP/LEAP/回踩 spread, 持有对冲 — "
                f"vx_full_backwardation_halt=false 只放行剧本恐慌档 "
                f"(STAGE1) CSP, 当前 {stage} 不适用")
    elif vx.get("state") == "PARTIAL_BACKWARDATION":
        warnings.append(
            f"VX 期货 M1 {vx['m1']:.2f} > M2 {vx['m2']:.2f} 局部倒挂 — "
            "前端承压, 关注是否蔓延成全曲线 (全曲线 = 硬停牌)")

    # VVIX 停牌线: 只管 NORMAL — 平静表面下 vol-of-vol 抢跑 = 对冲拥挤/
    # 裂缝先兆, 不该再开新短 put。STAGE1 恐慌档 (16法则) 与 STAGE2 解除窗
    # (统计加成) 都按剧本走, VVIX 高是那两个 regime 的常态, 不加拦。
    v = vvix.get("value")
    if halt_csp is None and stage == "NORMAL" \
            and v is not None and v >= s["vvix_halt"]:
        halt_csp = (f"VVIX {v:.1f} (as of {vvix.get('as_of', '?')}) >= "
                    f"{s['vvix_halt']:g} 而 regime 仍 NORMAL — vol-of-vol "
                    "抢跑 (对冲拥挤/裂缝先兆): 停开新 CSP, 等 VVIX 回落"
                    "或 regime 表态")
    # MOVE 不进门控。原"MOVE > 100 且 VIX < 18 = 债波先行"预警 2026-10-28
    # 删除: 2002 年以来 11 段预警后 63 天内 VIX >= 25 的比例低于对照
    # (13% vs 31%), 卖 put 不差反好; 引用的 SVB / 2025-04 两例两次 VIX
    # 都 >= 18, 规则不会亮, 且是 VIX 先动 (lesson.md 2026-10-28)。
    return {"halt_csp": halt_csp, "halt_new_longs": halt_longs,
            "warnings": warnings}


def fetch_regime(s: dict) -> dict:
    try:
        vix, vix3m = _cboe_series("VIX"), _cboe_series("VIX3M")
        source = "CBOE"
    except Exception as e:
        print(f"  CBOE index feed failed ({type(e).__name__}) — Yahoo fallback",
              file=sys.stderr)
        vix, vix3m = _yahoo_vix_pair()
        source = "Yahoo"
    try:
        vxn_last = float(_cboe_series("VXN").iloc[-1])
    except Exception:
        vxn_last = None

    settled = (vix / vix3m).dropna()
    if len(settled) < 30:
        raise RuntimeError("VIX/VIX3M history too short — data problem")
    # staleness/as-of judged on SETTLED closes only (the honest date)
    age_days = (datetime.now(ET).date() - settled.index[-1].date()).days
    as_of = str(settled.index[-1].date())
    # CTA 状态段只用收盘对收盘: 记下嫁接盘中点之前的最后一个结算收盘
    _v, _v3 = float(vix.loc[settled.index[-1]]), float(vix3m.loc[settled.index[-1]])
    vix_close = {"as_of": as_of, "vix": round(_v, 2), "vix3m": round(_v3, 2),
                 "ratio": round(_v / _v3, 3)}

    # The daily file lags a session (CBOE settles after the close), so graft
    # a provisional intraday point on top — a day-one inversion must gate
    # TODAY's tickets, not tomorrow's.
    intraday = False
    intraday_date = intraday_src = intraday_error = intraday_stale = None
    try:
        v_now, v_ts, src1 = _intraday_level("VIX")
        v3_now, v3_ts, src3 = _intraday_level("VIX3M")
        today_et = datetime.now(ET).date()
        if v_ts.date() == today_et == v3_ts.date():
            stamp = pd.Timestamp(today_et)
            vix = pd.concat(
                [vix[vix.index < stamp], pd.Series([v_now], index=[stamp])])
            vix3m = pd.concat(
                [vix3m[vix3m.index < stamp], pd.Series([v3_now], index=[stamp])])
            intraday = True
            intraday_date = str(today_et)
            intraday_src = src1 if src1 == src3 else f"{src1}/{src3}"
        else:
            # 没报错但不是今天的点 (开盘前正常; 盘中出现 = 源在回旧数据)。
            # 记下来, 由调用方按"此刻该不该有盘中点"决定要不要告警。
            intraday_stale = (f"VIX {v_ts:%m-%d %H:%M} {src1}, "
                              f"VIX3M {v3_ts:%m-%d %H:%M} {src3}")
    except Exception as e:
        # 结算序列照用; 但两个源都挂要在报告里写出来 —— 之前这里静默 pass,
        # CBOE 403 了一整天报告上看不出来。开盘前取到昨天的点不算错。
        intraday_error = str(e)

    ratio = (vix / vix3m).dropna()
    stage, episodes = classify_regime(ratio, s)
    prev = float(ratio.iloc[-2])
    cur = float(ratio.iloc[-1])
    vx = fetch_vx_curve(s["vx_curve_contracts"])
    vvix = fetch_vvix()
    move = fetch_move()
    gates = assess_vol_gates(stage, vx, vvix, s)
    return {
        "vix": float(vix.iloc[-1]), "vix3m": float(vix3m.iloc[-1]),
        "vxn": vxn_last,
        "vvix": vvix, "move": move,
        "gate_lines": {"vvix_halt": s["vvix_halt"]},
        "ratio": cur, "ratio_prev": prev,
        "crossed_up": prev <= 1.0 < cur, "crossed_down": prev > 1.0 >= cur,
        "stage": stage,
        "last_episode": episodes[-1] if episodes else None,
        "window_day": relief_window_day(ratio, episodes, s),
        "window_bars": s["stage2_window_bars"],
        "qual_episode": qualifying_episode(episodes, s),
        "episode_min_days": s["episode_min_days"],
        "episode_milestones": s["episode_milestones"],
        "as_of": as_of, "vix_close": vix_close,
        "source": source, "stale_days": age_days, "intraday": intraday,
        "intraday_date": intraday_date, "intraday_src": intraday_src,
        "intraday_error": intraday_error, "intraday_stale": intraday_stale,
        "vx": vx,
        "halt_csp": gates["halt_csp"],
        "halt_new_longs": gates["halt_new_longs"],
        "gate_warnings": gates["warnings"],
    }


# 解除窗口的依据 (2009-09 起 CBOE 日收盘, 解除当日收盘买 SPX, 只用当天已知的信息)。
# 旧文案的 "5日 +3.04%/88%, 21日 +4.38%/91%" (options.cafe 43 次事件) 以"最后一个
# 倒挂日"为买点, 当天无法知道 —— 未来数据, 见 lesson.md 2026-09-28。
RELIEF_EVIDENCE = ("2009 年以来持续 ≥3 日的倒挂 29 次, 解除当日买 SPX 21日 +2.97%/79%, "
                   "63日 +6.32%/86% (基线 +1.07%/68%, +3.17%/75%)")
RELIEF_RISK = ("21 日内回撤 ≥5% 的概率 17%, 与平时相当 — 优势在方向和权利金, 不是更安全; "
               "约一半在 10 日内再倒挂")

# 持续倒挂里程碑 (2009-09 起 105 次倒挂, 与 TV 指标 VIX_VIX3M 同口径)
EPISODE_MILESTONE_NOTES = {
    5: "不是单日噪音, 状态已转换 (105 次里 52 次只有 1 天, 走到 5 日的 15 次)",
    10: ("约两周: 只有 5 次走到这里 (2011-07 / 2011-09 / 2018-12 / 2020-02 / "
         "2025-04), 其中 3 次持续到 15 日 — 准备修正预案"),
    15: ("约三周: 按标普至少 5-10% 修正管理仓位, 抄底轻仓等止跌 "
         "(只有 2011-07 / 2020-02 / 2025-04 走到这里)"),
}

REGIME_NOTES = {
    "NORMAL": "正常结构 — 左侧看个股价值区, 右侧按确认信号走",
    "STAGE1": "倒挂 (阶段1) — 剧本: 只做卖方 (CSP 第一档), 不加右侧仓",
    "STAGE1_DEEP": "倒挂 >1.1 (显著压力) — 剧本: CSP 加第二/三档, 周权+16法则, 右侧仍停",
    "STAGE2_WINDOW": ("倒挂解除窗口 (阶段2) — 剧本: buy the relief — 价格确认后 "
                      "LEAP/risk reversal; CSP 常规档解锁 (解除当日起 SPX 21日 "
                      "+2.97%/79% vs 基线 +1.07%/68%; 回撤风险与平时相当)"),
}


# --------------------------------------------------------------------------
# Technical signals — pure functions over daily OHLCV (unit-testable)
# --------------------------------------------------------------------------

def no_new_low(low: pd.Series) -> bool:
    """不再新低: last 5 sessions' low holds above the prior 15 sessions' low."""
    if len(low) < 20:
        return False
    return float(low.iloc[-5:].min()) > float(low.iloc[-20:-5].min())


def reclaimed_20dma(close: pd.Series, vol_ratio: float, surge: float) -> bool:
    """放量收复20日线: above the 20dma today, was below it within the last
    10 sessions, and today's volume runs >= surge x the 20d average."""
    if len(close) < 31:
        return False
    sma20 = close.rolling(20).mean()
    above_now = float(close.iloc[-1]) > float(sma20.iloc[-1])
    was_below = bool((close.iloc[-11:-1] < sma20.iloc[-11:-1]).any())
    return above_now and was_below and vol_ratio >= surge


def broke_20d_high(close: pd.Series, high: pd.Series) -> bool:
    """突破: close above the prior 20 sessions' high (trendline-break proxy)."""
    if len(high) < 21:
        return False
    return float(close.iloc[-1]) > float(high.iloc[-21:-1].max())


def had_pullback(close: pd.Series) -> bool:
    """Confirmation only means something after an actual decline: closed
    below the 20dma within the last 15 sessions, or 60d drawdown >= 8%."""
    if len(close) < 61:
        return False
    sma20 = close.rolling(20).mean()
    below_recent = bool((close.iloc[-16:-1] < sma20.iloc[-16:-1]).any())
    dd60 = float(close.iloc[-1]) / float(close.iloc[-60:].max()) - 1.0
    return below_recent or dd60 <= -0.08


def confirmation(close, high, low, vol_ratio, surge) -> dict:
    """右侧确认 (三选二), gated on a real pullback having happened."""
    a = no_new_low(low)
    b = reclaimed_20dma(close, vol_ratio, surge)
    c = broke_20d_high(close, high)
    pullback = had_pullback(close)
    return {"no_new_low": a, "reclaim20": b, "breakout": c,
            "pullback_context": pullback,
            "confirmed": pullback and (a + b + c) >= 2}


def next_state(prev: str, *, close: float, sma20: float, confirmed: bool,
               zone, near_pct: float) -> tuple[str, list[str]]:
    """State machine. Right-side states trail the 20dma; the trailing stop
    fires as a note on the transition day.

    左侧状态要求真实弱势 (收盘在20日线下): 价格从下方涨穿价值区不算左侧,
    那是趋势 (UPTREND)。CSP 触发与状态标签解耦 — 只要价格在/近价值区就
    出票 (在接货价挂收钱限价单, 与趋势方向无关)。"""
    notes = []
    in_zone = zone is not None and close <= zone[1]
    near_zone = (zone is not None and not in_zone
                 and close <= zone[1] * (1 + near_pct / 100))
    if prev in ("CONFIRMED", "TREND"):
        if close < sma20:
            notes.append("右侧止损触发: 收盘跌破20日线 (剧本: 移动止损, 凸性档减半/结构破清仓)")
            state = "PULLBACK"
        else:
            state = "TREND"
    elif confirmed:
        state = "CONFIRMED"
    elif close < sma20:
        if in_zone:
            state = "LEFT_ZONE"
        elif near_zone:
            state = "NEAR_ZONE"
        else:
            state = "PULLBACK"
    else:
        state = "UPTREND"
    # 破下沿 = 论点检查, 纯价格判定, 与状态标签解耦 — 原来绑在 LEFT_ZONE
    # 分支里, 破下沿后反弹站上塌陷的 20 日线 (UPTREND/TREND) 或止损转
    # PULLBACK 当日就一声不响, 而 CSP/分批档位照常可执行 (zone 评审):
    # 警告必须跟着价格走, 不跟状态标签走
    if zone is not None and close < zone[0]:
        notes.append("已跌破价值区下沿 — 剧本: 检查论点是否失效, 而不是继续摊")
    return state, notes


STATE_LABEL = {
    "UPTREND": "趋势上方", "PULLBACK": "回调中(20日线下)",
    "NEAR_ZONE": "接近价值区", "LEFT_ZONE": "价值区内(左侧)",
    "CONFIRMED": "右侧确认", "TREND": "右侧持仓(跟踪20日线)",
    "NO_DATA": "数据不足",
}


def split_after(hist, asof_iso: str | None, fallback_days: int = 30):
    """zone_asof 之后 (缺失时: 最近 fallback_days 日历日内) 的拆股事件
    -> (date_iso, ratio) | None。

    auto_adjust=True 让历史价格自洽, 但手工 zone 是按旧股本写的 — 拆股
    后 in_zone 恒真/恒假、strike<=上沿的硬 cap 失去束缚力, 会铸出标着
    "愿意接货档"的近价 put (zone 评审: 唯一让 zone 一夜作废的路径)。
    需要 batch_history 的 actions=True 才有 Stock Splits 列; 列缺失时
    静默返回 None (VIX 侧等其他抓取路径不带该列)。"""
    if hist is None or "Stock Splits" not in getattr(hist, "columns", ()):
        return None
    sp = hist["Stock Splits"]
    sp = sp[sp.notna() & (sp != 0)]
    if sp.empty:
        return None
    cutoff = (date.fromisoformat(asof_iso) if asof_iso
              else hist.index[-1].date() - timedelta(days=fallback_days))
    ev = sp[[ts.date() > cutoff for ts in sp.index]]
    if ev.empty:
        return None
    return ev.index[-1].date().isoformat(), float(ev.iloc[-1])


def split_history_covers(hist, asof_iso: str | None) -> bool:
    """日线窗是否覆盖到 zone_asof — batch_history 只取 1 年, 校准日更早时
    split_after 的 None 是"查不到"而非"没有", 旧股本 zone 会带着失束的
    CSP 硬 cap 继续生效 (PR #11 评审)。缺 asof 时按 30 日 fallback 窗算,
    正常 hist 必然覆盖。"""
    if not asof_iso or hist is None or getattr(hist, "empty", True):
        return True
    return hist.index[0].date() <= date.fromisoformat(asof_iso)


def identity_mismatch_note(kind: str, earnings) -> str | None:
    """kind=etf/index 却查到真实财报日 = 标的身份可能已变 — ETF/指数没有
    财报日历 (代码在两处都依赖"ETF 日历 404 是常态"这一事实), 反过来就是
    零成本的身份体检。SPCX 案: 私募 ETF ticker 被 SpaceX 普通股顶替,
    ~85 天无人发现。"""
    if earnings and kind in ("etf", "index"):
        return (f"⚠️ kind={kind} 但查到真实财报日 {earnings} — 标的身份"
                "可能已变 (退市换牌/ETF 清盘后 ticker 被新股顶替), 复核 "
                "watchlist.toml 的 kind/value_zone/notes")
    return None


def zone_sig(zone, zone_asof) -> str | None:
    """zone 配置身份 — 数值或 zone_asof 变了 = 人已重校: 漂移计数与
    提示频控全部归零, 新身份从零开始观察。"""
    if zone is None:
        return None
    # repr 而非 :g — :g 只给 6 位有效数字, [1000000,1100000] 与
    # [1000001,1100000] 会共用身份 "1e+06-1.1e+06": 改了区间却不归零漂移
    # 计数, 还可能让上一版的粘性拆股作废挂在新区间上 (PR #11 评审)
    return f"{zone[0]!r}-{zone[1]!r}@{zone_asof or '未标'}"


def _zone_flag_due(flags: dict, name: str, today_iso: str,
                   repeat_days: int) -> bool:
    """同一提示首发 + 每 repeat_days 天一次 — 命中即更新 flags[name]。"""
    last = flags.get(name)
    if last is not None and (date.fromisoformat(today_iso)
                             - date.fromisoformat(last)).days < repeat_days:
        return False
    flags[name] = today_iso
    return True


def zone_ref_from_hist(hist, zone, zone_asof):
    """确定性的漂移基准: zone_asof 当日 (或其前最后一根) 的收盘距上沿的
    距离 — state.json 删除/换机器重建 watch 时 ref 可复现, 一个已经漂移
    很远的 zone 不会被"重新校准"成永久静默 (auto_adjust 的分红微调可
    忽略; 拆股情形 zone 反正已作废)。asof 缺失或早于 hist 起点 → None
    (退回首见收盘口径, 由 60d 超龄提醒兜底)。"""
    if zone is None or not zone_asof or hist is None or hist.empty:
        return None
    cut = date.fromisoformat(zone_asof)
    sel = hist["Close"][[ts.date() <= cut for ts in hist.index]]
    if sel.empty:
        return None
    return max(0.0, (float(sel.iloc[-1]) / zone[1] - 1) * 100)


def zone_watch_update(prev_watch, *, close: float, zone, zone_asof,
                      today_iso: str, s: dict,
                      ref_hint=None) -> tuple[dict | None, list[str]]:
    """zone 生命周期监控 (纯函数, close 口径) -> (新 watch 状态, notes)。

    手工维护的 zone 会腐烂而扫描器此前完全无感 (2026-09-05 zone 评审
    实证: AAPL 旧带被实价击穿 +21% 一个月, 过时警告只写在 config notes
    这个 write-only 字段里从未上报)。watch 存 state.json 随
    next_persisted_state 跨日携带 (manual/stale 日不落盘 — 计数只按
    正式收盘推进); ref_pct 记本 zone 身份首个收盘距上沿的距离, 给漂移
    阈值做自校准基准 (故意设深的接货带不该在校准日就报警)。"""
    if zone is None:
        return None, []
    sig = zone_sig(zone, zone_asof)
    # ref 优先用 zone_ref_from_hist 的确定性口径 (zone_asof 当日收盘),
    # 拿不到才退回首见收盘 — 后者在 state.json 重建时会把已漂移的 zone
    # "重新校准"成静默, 只能当兜底
    ref0 = ref_hint if ref_hint is not None \
        else max(0.0, (close / zone[1] - 1) * 100)
    w = dict(prev_watch) if prev_watch and prev_watch.get("sig") == sig \
        else {"sig": sig, "ref_pct": ref0}
    # 手编/损坏的 state.json 可能丢 ref_pct — 缺失按同口径重锚, 单日
    # 自愈, 别让 KeyError 经宽 except 把整个标的吞成 r[error]
    w.setdefault("ref_pct", ref0)
    w["flags"] = dict(w.get("flags") or {})
    notes = []
    if zone_asof is None:
        if "no_asof" not in w["flags"]:      # 每个 zone 身份只提示一次
            w["flags"]["no_asof"] = today_iso
            notes.append("zone 未标 zone_asof — 在 watchlist.toml 补上校准"
                         "日期 (YYYY-MM-DD) 才能启用超龄复核提醒")
    else:
        age = (date.fromisoformat(today_iso)
               - date.fromisoformat(zone_asof)).days
        if age > s["zone_asof_stale_days"] and _zone_flag_due(
                w["flags"], "age", today_iso, s["zone_flag_repeat_days"]):
            notes.append(f"zone 校准已 {age} 天 (zone_asof {zone_asof}) — "
                         "剧本: 对照最新估值带/支撑复核区间, 复核后更新 "
                         "zone_asof")
    # 上沿漂移: 价格涨着涨着把 zone 抛在身后 = zone 过时(偏低)。阈值
    # 自校准 (max(基线, ref+余量)): 故意设深的接货带在校准日静默, 只有
    # "此后又拉开了余量以上的距离"且持续 run 个收盘才报
    dist = (close / zone[1] - 1) * 100
    threshold = max(s["zone_drift_base_pct"],
                    w["ref_pct"] + s["zone_drift_margin_pts"])
    w["above_run"] = (w.get("above_run", 0) + 1) if dist > threshold else 0
    if w["above_run"] == 0:
        w["flags"].pop("upper", None)   # 条件解除 → 下一轮漂移重新首发
    elif w["above_run"] >= s["zone_drift_run"] and _zone_flag_due(
            w["flags"], "upper", today_iso, s["zone_flag_repeat_days"]):
        notes.append(
            f"现价高于接货带上沿 {dist:+.1f}%, 连续 {w['above_run']} 个收盘"
            f"超过漂移阈值 {threshold:.1f}% — zone 可能过时(偏低): "
            "重校区间, 或明确接受长期不接货")
    # 下沿漂移: L703 的"检查论点"是单日提示 — 持续 run 个收盘破下沿,
    # 或单日深破 (下沿再 -instant%), 升格为"zone 重锚"级别
    below = close < zone[0]
    w["below_run"] = (w.get("below_run", 0) + 1) if below else 0
    instant = close < zone[0] * (1 - s["zone_floor_instant_pct"] / 100)
    if w["below_run"] == 0:
        w["flags"].pop("lower", None)
    elif (w["below_run"] >= s["zone_drift_run"] or instant) \
            and _zone_flag_due(w["flags"], "lower", today_iso,
                               s["zone_flag_repeat_days"]):
        how = (f"收盘已深破下沿 {s['zone_floor_instant_pct']:g}%+"
               if instant and w["below_run"] < s["zone_drift_run"]
               else f"连续 {w['below_run']} 个收盘破下沿")
        notes.append(
            f"{how} — 论点检查升格为 zone 重锚: 论点失效则离场, "
            "仍成立则按新支撑/估值重画区间; 重锚前下方档位只当参考价, "
            "先过论点检查再执行")
    return w, notes


def yang_zhang(price_data, window=30, trading_periods=252):
    """30d realized vol — copied unchanged from earnings-iv-scanner."""
    log_ho = (price_data["High"] / price_data["Open"]).apply(np.log)
    log_lo = (price_data["Low"] / price_data["Open"]).apply(np.log)
    log_co = (price_data["Close"] / price_data["Open"]).apply(np.log)
    log_oc = (price_data["Open"] / price_data["Close"].shift(1)).apply(np.log)
    log_cc = (price_data["Close"] / price_data["Close"].shift(1)).apply(np.log)
    rs = log_ho * (log_ho - log_co) + log_lo * (log_lo - log_co)
    close_vol = (log_cc ** 2).rolling(window).sum() / (window - 1.0)
    open_vol = (log_oc ** 2).rolling(window).sum() / (window - 1.0)
    window_rs = rs.rolling(window).sum() / (window - 1.0)
    k = 0.34 / (1.34 + ((window + 1) / (window - 1)))
    result = (open_vol + k * close_vol + (1 - k) * window_rs).apply(np.sqrt) \
        * math.sqrt(trading_periods)
    return float(result.iloc[-1])


# --------------------------------------------------------------------------
# Options math (BS bits from forward-volatility-calculator)
# --------------------------------------------------------------------------

def _norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price(S, K, T, r, sigma, is_call):
    if sigma <= 0 or T <= 0:
        fwd = S - K * math.exp(-r * T)
        return max(fwd, 0.0) if is_call else max(-fwd, 0.0)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    if is_call:
        return S * _norm_cdf(d1) - K * math.exp(-r * T) * _norm_cdf(d2)
    return K * math.exp(-r * T) * _norm_cdf(-d2) - S * _norm_cdf(-d1)


def bs_delta(S, K, T, r, sigma, is_call):
    if sigma <= 0 or T <= 0:
        itm = S > K if is_call else S < K
        return (1.0 if itm else 0.0) if is_call else (-1.0 if itm else 0.0)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * math.sqrt(T))
    return _norm_cdf(d1) if is_call else _norm_cdf(d1) - 1.0


def implied_vol(price, S, K, T, r, is_call, lo=1e-3, hi=5.0):
    if price <= bs_price(S, K, T, r, lo, is_call) + 1e-8:
        return None
    if price >= bs_price(S, K, T, r, hi, is_call):
        return None
    for _ in range(100):
        mid = (lo + hi) / 2.0
        if bs_price(S, K, T, r, mid, is_call) < price:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


def sixteen_rule_distance(iv: float, dte: int, mult: float) -> float:
    """恐慌期 CSP 距离 (fraction of spot): mult x IV/16 x sqrt(DTE).
    iv is a decimal (0.45 = 45%): 0.45/16 = daily move fraction."""
    return mult * (iv / 16.0) * math.sqrt(dte)


def csp_annualized(mid: float, strike: float, dte: int) -> float:
    """moomoo 口径: 权利金/(行权价-权利金) x 365/DTE, per share."""
    return mid / (strike - mid) * 365.0 / max(dte, 1) * 100


def _mark(row, stale_cutoff):
    """Usable option price: live bid/ask mid, else a recent last trade.

    crossed 报价 (bid > ask, Yahoo 实测会出) 不算有盘口 — mid 无意义,
    落到 lastPrice 路径 (src=\"last\" 自动带\"下单前实查\"提示)。此前只有
    _rr_mark 拒 crossed, CSP/LEAP/spread 的票价照收: 一档 bid 10.60 /
    ask 10.00 出来的 mid 10.30 标成 \"live\", 派生的 delta/外在/年化全
    是编的, 且负 spread_pct 反而通过 LEAP 的 <=5% 清洁过滤 (五轮评审)。"""
    bid = float(row.get("bid") or 0)
    ask = float(row.get("ask") or 0)
    if 0 < bid <= ask:
        return (bid + ask) / 2.0, "live"
    last = float(row.get("lastPrice") or 0)
    traded = row.get("lastTradeDate")
    if last > 0 and traded is not None and traded.to_pydatetime() >= stale_cutoff:
        return last, "last"
    return None, None


def _stale_cutoff():
    return datetime.now(timezone.utc) - timedelta(days=MAX_STALE_TRADE_DAYS)


def _oi(row) -> int:
    """openInterest as int; Yahoo omits the field for some contracts (NaN)."""
    oi = row.get("openInterest")
    return 0 if oi is None or pd.isna(oi) else int(oi)


def contract_iv(row, mid, spot, T, is_call):
    """Yahoo's impliedVolatility column when the row has a live quote, else invert from mid.

    没有实时盘口 (bid/ask 为 0) 时 Yahoo 的 IV 列是占位值, 不止 1e-05, 还有
    0.125 / 0.0625 这类 2 的负幂, 能穿过 0.01 的下限 (2026-09-28 实测 HOOD
    10/16 105P: 列 12.5%, 按成交价 1.57 反解 64%, delta 0.00 vs 0.16 —— 区内远档
    的 delta <= 0.10 只设上限, 这张票就这样混了过去, lesson.md 同日)。
    Yahoo 的列是按它自己的盘口算的, 没盘口就不认。"""
    iv = row.get("impliedVolatility")
    bid, ask = float(row.get("bid") or 0), float(row.get("ask") or 0)
    if 0 < bid <= ask and iv is not None and not pd.isna(iv) and 0.01 < float(iv) < 5.0:
        return float(iv)
    if mid is not None:
        return implied_vol(mid, spot, float(row["strike"]), T, RATE, is_call)
    return None


def mid_first_iv(row, mid, spot, T, is_call) -> tuple[float | None, str | None]:
    """先从 mid 反解, 反解不出才退回 Yahoo 的 impliedVolatility 列 -> (iv, "mid"/"yahoo")。

    参数 mid 可能是最近成交价 (_mark 的 "last" 路径), 这时来源仍返回 "mid",
    由调用方按 _mark 的来源改标成 "last" —— 标注要说实话 (lesson.md 2026-09-25)。

    与 contract_iv 的优先级相反, 目前只给 LEAP 用 (lesson.md 2026-09-24):
    Yahoo 列对深度实值 LEAP 系统性偏高 ~9 pts (NVDA 2028-01 170C: Yahoo
    51.7% / mid 反解 42.0% / CBOE 40.5%), 而 delta 就是拿这个 IV 算的。
    代价是 mid 反解对 spot 敏感 (深度实值每 1% spot 误差 ~2.7 vol pts),
    LEAP 票靠 daily_bar_stale 门保证 spot 与报价同步。反解失败的典型是有
    股息的深度实值: mid 低于无股息 BS 下界 (KO 65C: 26.82 < 27.65)。"""
    if mid is not None:
        iv = implied_vol(mid, spot, float(row["strike"]), T, RATE, is_call)
        if iv is not None:
            return iv, "mid"
    iv = row.get("impliedVolatility")
    if iv is not None and not pd.isna(iv) and 0.01 < float(iv) < 5.0:
        return float(iv), "yahoo"
    return None, None


class ChainCache:
    """One yf.Ticker per symbol; option chains fetched at most once."""

    def __init__(self, symbol: str):
        self.symbol = symbol
        self.tk = yf.Ticker(symbol)
        self._chains: dict[str, object] = {}
        self._expiries: list[str] | None = None
        self._occ: dict[str, int] | Exception | None = None

    def expiries(self) -> list[tuple[str, int]]:
        if self._expiries is None:
            self._expiries = list(self.tk.options)
        today = datetime.now(ET).date()
        out = []
        for exp in self._expiries:
            dte = (datetime.strptime(exp, "%Y-%m-%d").date() - today).days
            if dte > 0:
                out.append((exp, dte))
        return sorted(out, key=lambda x: x[1])

    def all_expiries(self) -> list[str]:
        """含 0DTE 的全部到期日 (期权异动要算当天到期的成交; expiries() 排除 0DTE)。"""
        if self._expiries is None:
            self._expiries = list(self.tk.options)
        today = datetime.now(ET).date().isoformat()
        return sorted(e for e in self._expiries if e >= today)

    def chain(self, exp: str):
        if exp not in self._chains:
            self._chains[exp] = self.tk.option_chain(exp)
        return self._chains[exp]

    def occ_oi(self) -> dict[str, int]:
        """OCC 的 OI 全表, 期权异动和期权大单共用一次请求。失败也记住: 超时要等一分钟,
        不为同一个标的等两遍。"""
        if self._occ is None:
            try:
                self._occ = fetch_occ_oi(self.symbol)
            except Exception as e:
                self._occ = e
        if isinstance(self._occ, Exception):
            raise self._occ
        return self._occ


def optflow_summary(cc: ChainCache, spot: float, s: dict,
                    iv30: float | None = None) -> dict:
    """所有到期日 (含 0DTE, 上限 optflow_max_expiries) 的当天成交汇总。
    OCC 取不到只少 OI 那两列 (原因记在 oi_error), 成交照算。"""
    exps = cc.all_expiries()
    take = exps[:int(s["optflow_max_expiries"])]
    frames = []
    for exp in take:
        ch = cc.chain(exp)
        frames.append((exp, ch.calls, ch.puts))
    occ = err = None
    try:
        occ = cc.occ_oi()
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
    out = optflow.summarize_chain(frames, spot, datetime.now(ET),
                                  s["optflow_cheap_px"], fallback_iv=iv30, occ=occ)
    out["truncated"] = len(exps) - len(take)
    out["oi_error"] = err
    return out


def attach_optflow(results, df: pd.DataFrame | None, s: dict, d: str) -> None:
    """每个有汇总的标的挂 r["optflow"] = {summary, cmp} (对比早于今天的历史)。"""
    for r in results:
        sm = r.get("optflow_summary")
        if sm is None:
            continue
        hist = optflow.history_rows(df, r["symbol"], d)
        ex = r.get("exdiv")
        r["optflow"] = {
            "summary": sm, "cmp": optflow.compare(sm, hist, s),
            "exdiv_days": ((date.fromisoformat(ex) - date.fromisoformat(d)).days
                           if ex else None)}


def load_optflow_history() -> pd.DataFrame:
    if OPTFLOW_HISTORY.exists():
        return pd.read_csv(OPTFLOW_HISTORY)
    return pd.DataFrame(columns=optflow.HISTORY_COLS)


_OCC_FAILS = [0]        # 连续几个标的连不上 OCC; 每次扫描是新进程, 从 0 开始
OCC_GIVE_UP = 3


def fetch_occ_oi(symbol: str, timeout: int = 30, tries: int = 2) -> dict[str, int]:
    """{合约代码: OI}, 截至上一个交易日收盘。一个标的一次请求 (SPX 约 1.4MB, 其余 <0.5MB)。

    Series Search 是 OCC 列在 Batch Processing 页上、给脚本用的报表; 数据限非商业用途。
    网站整个挂掉时 (2027-01-01 实测: 超时和 520) 每个标的要等满一分钟, 二十几个标的会把
    尾盘报告拖晚好几分钟: 连续 OCC_GIVE_UP 个标的失败后, 这次扫描剩下的直接算取不到。"""
    if _OCC_FAILS[0] >= OCC_GIVE_UP:
        raise OSError("OCC 连不上, 这次不再试")
    url = ("https://marketdata.theocc.com/series-search?symbolType=U&symbol="
           + bigtrades.occ_symbol(symbol))
    req = urllib.request.Request(url, headers={"User-Agent": "watchlist-scanner"})
    for i in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as f:
                text = f.read().decode("latin-1")
            _OCC_FAILS[0] = 0
            return bigtrades.parse_occ(text)
        except OSError:                     # 网络错误重试一次; 没有数据 (ValueError) 不重试
            if i + 1 == tries:
                _OCC_FAILS[0] += 1
                raise
            time.sleep(2)


def bigtrade_snapshot(cc: ChainCache, spot: float | None, s: dict) -> pd.DataFrame:
    """一个标的的逐合约快照 (bigtrades.py)。到期日范围和期权异动相同, 链已在缓存里。

    成交量和价格来自 Yahoo 的链, OI 来自 OCC; OCC 取不到就抛错, 这个标的今天不算
    (不退回 Yahoo 的 OI, 它会整个合约停在几天前)。
    spot=None (只拉期权链的指数 / 宏观标的): 用链自带的标的现价。"""
    frames = []
    for exp in cc.all_expiries()[:int(s["optflow_max_expiries"])]:
        ch = cc.chain(exp)
        frames.append((exp, ch.calls, ch.puts))
        if spot is None:
            spot = (ch.underlying or {}).get("regularMarketPrice")
    if not spot:
        raise ValueError("没有标的现价")
    return bigtrades.snapshot(cc.symbol, frames, float(spot),
                              datetime.now(ET).date().isoformat(), ET,
                              cc.occ_oi())


def _bigtrade_pool(symbols, job, workers: int) -> tuple[dict, dict[str, str]]:
    """→ ({symbol: job(symbol)}, {取不到的 symbol: 原因})。单个标的失败不影响其他。"""
    snaps, errs = {}, {}
    if not symbols:
        return snaps, errs
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(job, sym): sym for sym in symbols}
        for fut in as_completed(futs):
            try:
                snaps[futs[fut]] = fut.result()
            except Exception as e:
                errs[futs[fut]] = f"{type(e).__name__}: {e}"
    return snaps, errs


def fetch_bigtrade_extras(symbols, s: dict, workers: int = 4) -> tuple[dict, dict[str, str]]:
    return _bigtrade_pool(symbols, lambda x: bigtrade_snapshot(ChainCache(x), None, s), workers)


def fetch_bigtrade_oi(symbols, workers: int = 4) -> tuple[dict, dict[str, str]]:
    return _bigtrade_pool(symbols, fetch_occ_oi, workers)


def _print_bigtrade_errs(errs: dict[str, str]) -> None:
    if errs:
        print("  bigtrades 取不到: " + ", ".join(f"{k}({v})" for k, v in errs.items()))


def load_prev_bigtrade_snap(d: str) -> pd.DataFrame | None:
    """早于 d 的最近一份快照 (同一天重跑时不会拿自己当昨天)。"""
    old = sorted(p for p in BIGTRADE_SNAPS.glob("*.csv.gz") if p.name[:10] < d)
    return pd.read_csv(old[-1]) if old else None


def save_bigtrades(snaps: dict, res: dict, d: str, keep: int = 5) -> None:
    """落盘今天的快照 (只留最近 keep 份) 和流水。只有定时尾盘调用。"""
    frames = [v for v in snaps.values() if len(v)]
    if frames:
        BIGTRADE_SNAPS.mkdir(parents=True, exist_ok=True)
        path = BIGTRADE_SNAPS / f"{d}.csv.gz"
        tmp = path.with_suffix(".tmp")       # 写一半被杀不能留下半份快照
        pd.concat(frames, ignore_index=True).to_csv(tmp, index=False, compression="gzip")
        tmp.replace(path)
        for p in sorted(BIGTRADE_SNAPS.glob("*.csv.gz"))[:-keep]:
            p.unlink()
    log = bigtrades.log_rows(res)
    if len(log):
        if BIGTRADE_LOG.exists():
            log = pd.concat([pd.read_csv(BIGTRADE_LOG), log], ignore_index=True)
            keys = ["date", "kind", "contract"]
            # 开盘那次没取到方向, 尾盘取到了 = 补进第一次记的那行
            log["flow"] = log.groupby(keys)["flow"].transform("first")
            log = log.drop_duplicates(keys, keep="first")
        _replace_csv(log, BIGTRADE_LOG)
    kept = bigtrades.kept_rows(res)
    if len(kept):
        if BIGTRADE_KEPT.exists():              # 开盘先记, 尾盘只补开盘时没算成的
            kept = pd.concat([pd.read_csv(BIGTRADE_KEPT), kept], ignore_index=True)
            kept = kept.drop_duplicates(["date", "symbol"], keep="first")
        _replace_csv(kept, BIGTRADE_KEPT)
    if res.get("flow_log"):
        new = pd.DataFrame(res["flow_log"], columns=tradeflow.LOG_COLS)
        if BIGTRADE_FLOW_LOG.exists():
            # 第二天的版本有全天成交和开平仓, 整个换掉这只票当天记的那些
            old = pd.read_csv(BIGTRADE_FLOW_LOG)
            done = set(zip(new["date"], new["symbol"]))
            keep = [k not in done for k in zip(old["date"], old["symbol"])]
            new = pd.concat([old[keep], new], ignore_index=True)
        _replace_csv(new, BIGTRADE_FLOW_LOG)


def _replace_csv(df: pd.DataFrame, path) -> None:
    tmp = path.with_suffix(".tmp")           # 写一半被杀不能毁掉攒下来的历史
    df.to_csv(tmp, index=False)
    tmp.replace(path)


def moomoo_ready() -> bool:
    return bool(os.environ.get("SCAN_MOOMOO_APP_KEY", "").strip()
                and os.environ.get("SCAN_MOOMOO_KEY_FILE", "").strip())


def moomoo_sign(text: str, key_file: str) -> str:
    """Ed25519 签名 (base64)。用系统的 openssl, 不为它多装一个包。"""
    with tempfile.TemporaryDirectory() as tmp:          # openssl 签 Ed25519 不认标准输入
        f = Path(tmp) / "m"
        f.write_bytes(text.encode())
        r = subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", key_file,
                            "-in", str(f)], capture_output=True, timeout=15)
    if r.returncode or not r.stdout:
        raise OSError("moomoo 签名失败 (看 SCAN_MOOMOO_KEY_FILE 和 openssl 版本)")
    return base64.b64encode(r.stdout).decode()


def moomoo_get(path: str, params: dict, tries: int = 2) -> dict:
    """moomoo OpenAPI 的 GET, AppKey 签名。业务限频回的是 HTTP 200 + ret_code -11。"""
    query = urllib.parse.urlencode(params)
    for i in range(tries):
        ts = str(int(time.time() * 1000))
        req = urllib.request.Request(f"https://webapi.moomoo.com{path}?{query}", headers={
            "X-Api-Key": os.environ["SCAN_MOOMOO_APP_KEY"].strip(), "X-Timestamp": ts,
            "X-Nonce": secrets.token_hex(16), "User-Agent": "watchlist-scanner",
            "Authorization": moomoo_sign(f"{ts}\nGET\n{path}\n{query}\n",
                                         os.environ["SCAN_MOOMOO_KEY_FILE"].strip())})
        with urllib.request.urlopen(req, timeout=20) as f:
            j = json.loads(f.read())
        code = j.get("ret_code", j.get("code"))
        if code == 0:
            return j
        if code not in (-11, -13) or i + 1 == tries:
            raise ValueError(f"moomoo 返回 {code}")     # 只写错误码, 不带请求内容
        time.sleep(3)


def fetch_option_events(symbol: str, day: str, max_pages: int = 12) -> list[dict]:
    """一个标的某天的全部大单。接口按时间从新到旧翻页, 翻到这天之前为止。"""
    market, code = tradeflow.moomoo_code(symbol)
    start = int(datetime.fromisoformat(day).replace(tzinfo=ET).timestamp() * 1e6)
    out, flag = [], ""
    for _ in range(max_pages):
        j = moomoo_get("/api/v1.0/quote/option-event",
                       {"option_market": market, "code": code, "page_size": 300,
                        **({"page_flag": flag} if flag else {})})
        ev, page = (j.get("data") or {}).get("events") or [], j.get("pagination") or {}
        out += ev
        flag = page.get("page_flag") or ""
        if (not ev or page.get("completed") or not flag
                or int(ev[-1]["fill_timestamp"]) < start):
            return tradeflow.parse(out, symbol, day, ET)
    raise ValueError(f"{max_pages} 页还没翻到 {day}")       # 只有半天的数据会配错, 不用


def _occ_oi_lookup(symbols):
    """查一条腿现在的 OI, 直接用 OCC 全表。不看快照: Yahoo 的链里缺 SPX 上午结算的那些
    和一部分行权价, 缺了会被当成 0, 平仓就写成了开仓。取不到 = None, 不下结论。
    快照时拉过的全表没留着 (28 个标的都留太占内存), 这里只为有大单的几个再拉一次。"""
    books, errs = _bigtrade_pool(symbols, fetch_occ_oi, 4)
    if errs:
        print("  bigtrades 开平仓的 OI 取不到: " + ", ".join(errs))
    return lambda x: (float(books[x["symbol"]].get(x["contract"], 0))
                      if x["symbol"] in books else None)


def bigtrade_notes(pkgs: list[dict], day: str, manual: bool) -> dict[int, dict]:
    """AI 解读。没设 key = 没有; 两个模型都失败 = 只少这几句。同一组只问一次。"""
    key = os.environ.get("SCAN_BIGTRADE_LLM_API_KEY", "").strip()
    if not key or not pkgs:
        return {}
    cache = insider._load_json(BIGTRADE_NOTES, {})
    cache = cache if isinstance(cache, dict) else {}
    keys = [tradeflow.note_key(p, day) for p in pkgs]
    todo = [i for i, k in enumerate(keys) if k not in cache]
    for model in fulltext.models() if todo else []:
        try:
            resp = fulltext._post(tradeflow.payload([pkgs[i] for i in todo], model), key, 60)
            got = tradeflow.parse_notes(resp["choices"][0]["message"]["content"],
                                        [pkgs[i] for i in todo])
        except Exception as e:                          # 错误正文可能带 key, 只记类型
            print(f"  bigtrades AI 解读失败: {model} {type(e).__name__}"
                  f" {getattr(e, 'code', '')}".rstrip())
            continue
        if len(got) < len(todo):
            print(f"  bigtrades AI 解读: {len(todo) - len(got)} 组不合规, 没用")
        # 不合规的记 None: 同一组事实再问一遍多半还是不合规, 不为它再付一次钱
        cache.update({keys[i]: got.get(j) for j, i in enumerate(todo)})
        if not manual:
            insider._save_json(BIGTRADE_NOTES, dict(list(cache.items())[-60:]))
        break
    return {i: cache[k] for i, k in enumerate(keys) if cache.get(k)}


def add_trade_flow(res: dict, prev, after, d: str, s: dict, manual: bool) -> None:
    """给期权大单补上方向、配对、开平仓和 AI 解读 (tradeflow.py)。after = 一条腿 → 今天的
    OI, None = 去 OCC 查 (开盘报告手上已有全表, 尾盘没有)。没配 moomoo 的 key =
    原样不动; 出错只记日志, 大单表照出。"""
    if not moomoo_ready():
        return
    for day, tables, slot in ((res["prev_day"], ("confirmed", "late"), "flow_prev"),
                              (d, ("pending",), "flow_today")):
        try:
            dfs = [res[t] for t in tables if res.get(t) is not None and len(res[t])]
            if not day or not dfs:
                continue
            syms = list(dict.fromkeys(x for df in dfs for x in df["symbol"]))
            got, errs = _bigtrade_pool(syms, lambda x: fetch_option_events(x, day), 4)
            if errs:
                print("  moomoo 取不到: " + ", ".join(f"{k}({v})" for k, v in errs.items()))
            rows = [r for v in got.values() for r in v]
            if slot == "flow_prev":
                traded = dict(zip(prev["contract"], prev["volume"]))
            for df in dfs:
                df["flow"] = [tradeflow.flow_label(
                    [r for r in rows if r["symbol"] == y], c,
                    size if slot == "flow_today" else max(size, traded.get(c, 0)))
                    for y, c, size in zip(df["symbol"], df["contract"], df["size"])]
            pkgs = tradeflow.packages(rows)
            if slot == "flow_prev":
                # 成交前的 OI 用 moomoo 每笔自带的 (2026-12-30/31 共 533 笔和 OCC 全部一致)
                tradeflow.mark_effect(pkgs, lambda x: x["oi"], after or _occ_oi_lookup(syms))
            res.setdefault("flow_log", []).extend(tradeflow.log_rows(
                tradeflow.select(pkgs, s, 10 ** 6), day,
                "confirmed" if slot == "flow_prev" else "pending"))
            pkgs = tradeflow.select(pkgs, s)
            notes = bigtrade_notes(pkgs, day, manual) if slot == "flow_prev" else {}
            res[slot] = tradeflow.lines(pkgs, day, notes)
        except Exception as e:
            print(f"  bigtrades 方向失败: {type(e).__name__}: {e}")


def bigtrade_section(results, s: dict, d: str, manual: bool,
                     workers: int = 4) -> list[str]:
    """期权大单段。附加信息, 出错只记日志, 不能拖垮整份报告。"""
    try:
        snaps = {r["symbol"]: r.pop("bigtrade_snap") for r in results
                 if r.get("bigtrade_snap") is not None}
        extra = [x for x in s["bigtrade_extra"] if x not in {r["symbol"] for r in results}]
        more, errs = fetch_bigtrade_extras(extra, s, workers)
        snaps.update(more)
        errs |= {r["symbol"]: r["bigtrade_error"] for r in results if r.get("bigtrade_error")}
        _print_bigtrade_errs(errs)
        # 读写各自兜底: 一个坏文件只该少一天确认 / 少记一天, 不能让整段从此不出
        try:
            prev = load_prev_bigtrade_snap(d)
        except Exception as e:
            print(f"  bigtrades 快照读不了: {type(e).__name__}: {e}")
            prev = None
        res = bigtrades.run(prev, snaps, d, s, NYSE_HOLIDAYS, failed=errs)
        add_trade_flow(res, prev, None, d, s, manual)
        if not manual:
            try:
                save_bigtrades(snaps, res, d)
            except Exception as e:
                print(f"  bigtrades 没存上: {type(e).__name__}: {e}")
        return bigtrades.block(
            res, s, manual_note=("手工跑: 成交量是运行时刻的盘中累计; 这次不存快照"
                                 if manual else None))
    except Exception as e:
        print(f"  bigtrades 失败: {type(e).__name__}: {e}")
        return []


def bigtrade_open_section(s: dict, d: str, manual: bool, only=None,
                          workers: int = 4) -> list[str]:
    """开盘报告的期权大单确认: 昨天尾盘的快照对今天的 OI。没有快照 = 整段不出。
    only = --tickers 指定的标的。只记流水, 不写快照 (那是尾盘的事)。"""
    try:
        prev = load_prev_bigtrade_snap(d)
        if prev is None or prev.empty:
            return []
        targets = []
        want = bigtrades.prev_trading_day(date.fromisoformat(d), NYSE_HOLIDAYS).isoformat()
        if str(prev["date"].iloc[0]) == want:       # 漏扫过就不用拉了, 反正不能比
            targets = [x for x in dict.fromkeys(bigtrades.confirm_targets(prev, s)
                                                + list(prev["symbol"].unique()))
                       if only is None or x in only]
            if not targets:
                return []
        oi, errs = fetch_bigtrade_oi(targets, workers)
        _print_bigtrade_errs(errs)
        snaps = {x: bigtrades.with_oi(prev[prev["symbol"] == x], v, d) for x, v in oi.items()}
        if targets and not snaps:
            return []                               # 全取不到: 日志有原因, 尾盘会再确认
        res = bigtrades.run(prev, snaps, d, s, NYSE_HOLIDAYS, confirm_only=True,
                            failed=errs)
        add_trade_flow(res, prev,
                       lambda x: oi[x["symbol"]].get(x["contract"], 0) if x["symbol"] in oi else None,
                       d, s, manual)
        if not manual:
            try:
                save_bigtrades({}, res, d)
            except Exception as e:
                print(f"  bigtrades 没存上: {type(e).__name__}: {e}")
        return bigtrades.open_block(res, s)
    except Exception as e:
        print(f"  bigtrades 失败: {type(e).__name__}: {e}")
        return []


def atm_iv30(cc: ChainCache, spot: float, legacy: bool = False) -> float | None:
    """ATM IV interpolated to 30 DTE from the two bracketing expiries
    (nearest expiry alone when only one side exists in 7..90 DTE).

    每腿先 mid 反解 (mid_first_iv), 2026-09-28 起; 之前用 contract_iv (Yahoo 列
    优先)。9/25 收盘 60 张实测: Yahoo 列 − mid 中位 +0.3 点但四分位 [-1.1, +2.2],
    73% 差 > 1 点; mid − CBOE 是稳定的 +1.4 点常数 [0.9, 2.0] —— 自建 IVP 是
    自己跟自己比, 要的是稳定, 不是绝对水平 (research/yahoo_iv_bias.py)。
    legacy=True 按旧算法算, 只供 iv_history 的影子列 iv30_ycol 做对照。"""
    usable = [(e, d) for e, d in cc.expiries() if 7 <= d <= 90]
    if not usable:
        return None
    below = [x for x in usable if x[1] <= 30]
    above = [x for x in usable if x[1] > 30]
    picks = ([below[-1]] if below else []) + ([above[0]] if above else [])
    pts = []
    cutoff = _stale_cutoff()
    for exp, dte in picks:
        ch = cc.chain(exp)
        T = dte / 365.0
        ivs = []
        for df, is_call in ((ch.calls, True), (ch.puts, False)):
            if df is None or df.empty:
                continue
            idx = (df["strike"] - spot).abs().idxmin()
            row = df.loc[idx]
            mid, _src = _mark(row, cutoff)
            if legacy:
                iv = contract_iv(row, mid, spot, T, is_call)
            else:
                iv, _iv_src = mid_first_iv(row, mid, spot, T, is_call)
            if iv:
                ivs.append(iv)
        if ivs:
            pts.append((dte, sum(ivs) / len(ivs)))
    if not pts:
        return None
    if len(pts) == 1:
        return pts[0][1]
    (d1, v1), (d2, v2) = pts
    if d1 == d2:
        return (v1 + v2) / 2
    return v1 + (v2 - v1) * (30 - d1) / (d2 - d1)


def closest_delta_row(rows: list[dict], target: float,
                      tol: float = 0.10) -> dict | None:
    """|delta| 最接近 target 的行; 链稀疏到 tol 以外 = 无读数 (None),
    不硬凑 — 25Δ 读数宁缺毋错。"""
    if not rows:
        return None
    best = min(rows, key=lambda c: abs(abs(c["delta"]) - target))
    return best if abs(abs(best["delta"]) - target) <= tol else None


def rr25(call_rows: list[dict], put_rows: list[dict],
         tol: float = 0.10, invert_floor: float = 0.0) -> dict | None:
    """25Δ risk reversal = put IV - call IV (vol pts, OTM 两侧)。
    正常 skew 为正 (put 更贵); 负数 = call skew 倒挂 — 上涨追逐压过
    下跌对冲 (meme/挤仓形态, 2026-07 曾有 ~55% 的 SPX 成分股 1 月期
    倒挂, 超过 2021 meme 峰值口径)。"""
    c = closest_delta_row(call_rows, 0.25, tol)
    p = closest_delta_row(put_rows, 0.25, tol)
    if c is None or p is None or not c.get("iv") or not p.get("iv"):
        return None
    rr = (p["iv"] - c["iv"]) * 100
    # 噪声地板: Yahoo 延迟报价的 RR 读数有 ~1 vol pt 的 run-to-run 漂移
    # (2026-09-02 实测), 零阈值会在真实 skew ≈ 0 时反复亮假旗标 —
    # 倒挂旗标是"少卖 CSP/别买 LEAP"的行动信号, 假阳性直接烧权利金收入
    return {"call_iv": c["iv"], "put_iv": p["iv"],
            "call_strike": c["strike"], "put_strike": p["strike"],
            "call_delta": c["delta"], "put_delta": p["delta"],
            "rr": rr, "inverted": rr < -invert_floor}


def _rr_mark(row, cutoff, s: dict) -> float | None:
    """RR 专用的报价过滤 — 比 _mark 严得多, 因为 RR 是两腿 IV 的**符号
    敏感差值**, 一腿的坏报价就能凭空造出倒挂旗标:

    - 只认 live bid/ask mid (陈旧 lastPrice 与另一腿的实时 mid 不同源;
      crossed 报价已在 _mark 统一拒掉 — 不再有 \"live\" 的 crossed mid)
    - 相对价差上限: bid>0 and ask>0 只证明"有两个正数", 不证明 mid 可用;
      任意宽的报价照样过, 而宽报价的 mid 正是假倒挂的来源 (三轮评审)
    - 未平仓量地板: 无人持有的行权价报价不可信"""
    mid, src = _mark(row, cutoff)
    if mid is None or src != "live":
        return None
    bid, ask = float(row.get("bid") or 0), float(row.get("ask") or 0)
    if mid <= 0 or (ask - bid) / mid > s["rr_max_rel_spread"]:
        return None
    if _oi(row) < s["rr_min_oi"]:
        return None
    return mid


def parity_forwards(calls, puts, T: float, cutoff, s: dict) -> list[float]:
    """初判 F₀ 附近的 rr_forward_pairs 个候选 forward, 已排序。

    调用方对每个候选各算一次 RR, 用**读数本身的散布**判可信度 —— 见
    rr_max_dispersion_pts 的注释: 以 forward 百分比表述的门放行了远超
    RR 地板的噪声。可用档 <2 (无从交叉验证) 时返回空表。"""
    if calls is None or puts is None or calls.empty or puts.empty:
        return []
    cmid, pmid = {}, {}
    for df, out in ((calls, cmid), (puts, pmid)):
        for _, row in df.iterrows():
            mid = _rr_mark(row, cutoff, s)
            if mid is not None:
                out[float(row["strike"])] = mid
    common = set(cmid) & set(pmid)
    if len(common) < 2:
        return []
    carry = math.exp(RATE * T)
    k0 = min(common, key=lambda x: abs(cmid[x] - pmid[x]))
    f0 = k0 + carry * (cmid[k0] - pmid[k0])
    picks = sorted(common, key=lambda x: abs(x - f0))[:s["rr_forward_pairs"]]
    return sorted(k + carry * (cmid[k] - pmid[k]) for k in picks)


def forward_from_parity(calls, puts, T: float, cutoff, s: dict) -> float | None:
    """由 put-call parity 反解该到期日的 forward: C - P = e^(-rT)(F - K)
    → F = K + e^(rT)(C - P)。

    这样 IV 与 delta 都从**期权市场自己**出发, 一次性消掉两个偏置:
    ① 零股息 BS 用 S 而非 S·e^(-qT), 会压低 call IV/抬高 put IV, 把
       RR 系统性推向"不倒挂", 可能盖掉真信号;
    ② 更要命的是外部 spot 本身可能陈旧 — 实测 yfinance 日线最新一根
       返回 NaN 时会退回前一日收盘, 用昨天的股价去反解今天的期权报价,
       spot 偏低使 call 抬高/put 压低, 恰好是 RR 倒挂的形态 (2026-09-04
       盘后 11 个标的亮了 10 个假旗标, 见 lesson.md)。

    但**单档**反解 (取 |C-P| 最小的那档) 对该档报价噪声全暴露 — F 误差
    以 ~5 vol pts / 1% 的杠杆对称搬进两腿 (与陈旧 spot 同一机制, 误差源
    换成了报价噪声), 而 rr_max_rel_spread 允许的单腿 mid 偏移就足以越过
    rr_invert_min_pts 的地板; 更阴险的是坏档的 |C-P| 常常恰好因此变小,
    被"取最小"优先选中 (09-04 修复自身引入的新依赖, 五轮评审)。所以:
    先用 |C-P| 最小档定初判 F₀, 再取离 F₀ 最近的 rr_forward_pairs 档
    各自反解, **中位数**当 F (灭 <=2 个离群档); 档间极差超
    rr_forward_max_disp 或只剩一档 (无从交叉验证) = 报价面自相矛盾,
    返回 None — 与 25Δ 容差同一取舍: 宁缺毋错。借券费是全曲线一致的
    平移, 极差不受影响, 难借券标的照常有读数。"""
    fwds = parity_forwards(calls, puts, T, cutoff, s)
    if not fwds:
        return None
    n = len(fwds)
    med = fwds[n // 2] if n % 2 else (fwds[n // 2 - 1] + fwds[n // 2]) / 2
    if med <= 0 or (fwds[-1] - fwds[0]) / med > s["rr_forward_max_disp"]:
        return None
    return med


def rr25_snapshot(cc: ChainCache, spot: float, s: dict) -> dict | None:
    """~35 DTE 的 25Δ risk reversal 快照 (call/put 各取 OTM 侧
    |Δ| 最接近 0.25 的行权价)。链/报价不可用时返回 None — 例外才
    报告, 正常 skew 不进报告。"""
    lo, hi = s["rr_dte"]
    window = [(e, d) for e, d in cc.expiries() if lo <= d <= hi]
    if not window:
        return None
    exp, dte = min(window, key=lambda x: abs(x[1] - 35))
    ch = cc.chain(exp)
    cutoff = _stale_cutoff()
    T = dte / 365.0
    # 逐个候选 forward 各算一份读数, 用**读数散布**判可信度 (见
    # rr_max_dispersion_pts): 以 forward 百分比表述的门量纲错了, 放行的
    # 噪声可达地板的四倍。拿不到候选就没有读数 — 绝不退回可能陈旧的外部 spot
    fwds = parity_forwards(ch.calls, ch.puts, T, cutoff, s)
    if not fwds:
        return None
    if forward_from_parity(ch.calls, ch.puts, T, cutoff, s) is None:
        return None                      # 粗筛: 报价面整体自相矛盾
    readings = [(f, _rr_at_forward(ch, f, T, cutoff, s)) for f in fwds]
    readings = [(f, o) for f, o in readings if o is not None]
    if not readings:
        return None
    rr_vals = [o["rr"] for _f, o in readings]
    disp = max(rr_vals) - min(rr_vals)
    if len({o["inverted"] for _f, o in readings}) > 1:
        # 候选之间对"是否倒挂"意见不一 —— 结论取决于挑了哪个 forward,
        # 那不是市场事实。**散布多大本身无所谓, 跨过判定边界才致命**:
        # 2026-09-05 实测 GOOG 五个候选 -1.96/-1.14/-0.95/-0.73/-0.29,
        # 两个越过 1.0 地板三个没越过 (当天报告里它以 -1.1 亮了旗标);
        # 同日 GLD 五个全在 -1.85 附近、SOFI 全在 -1.2 以下 —— 那才是
        # 稳的读数。用散布数值当门会两头不讨好: 极差 (max-min) 对单个
        # 离群档过敏, 等于把中位数的鲁棒性又扔掉; 截尾极差则所有标的
        # 都 <=0.41, 门形同虚设
        return None
    fwd, out = readings[len(readings) // 2]      # 取中位 forward 的那份
    s_eff = fwd * math.exp(-RATE * T)
    out["rr_dispersion"] = disp
    return _finish_rr(out, exp, dte, fwd, s_eff, spot)


def _rr_at_forward(ch, fwd: float, T: float, cutoff, s: dict) -> dict | None:
    """给定一个 forward, 算一份 25Δ RR 读数 (纯计算, 不再取数)。"""
    s_eff = fwd * math.exp(-RATE * T)
    sides = []
    for df, is_call in ((ch.calls, True), (ch.puts, False)):
        rows = []
        if df is not None and not df.empty:
            # OTM 的分界是 forward 而不是现货 — 两腿必须对称于同一个中心
            otm = df[df["strike"] > fwd] if is_call else df[df["strike"] < fwd]
            for _, row in otm.iterrows():
                mid = _rr_mark(row, cutoff, s)
                if mid is None:
                    continue
                strike = float(row["strike"])
                # RR 是两腿 IV 的**符号敏感差值** — 两腿必须同源: 一律从
                # bid/ask mid 反解, 不用 Yahoo 预算的 impliedVolatility 列
                # (实测与 mid 反解值差 +1.9~2.3 pts 且方向恰在 put-call 上,
                # 曾把 MSFT/GOOG 的正常 skew 翻成假倒挂)。contract_iv 只留
                # 给关心绝对水平的 atm_iv30。
                iv = implied_vol(mid, s_eff, strike, T, RATE, is_call)
                if iv is None:
                    continue
                rows.append({"strike": strike, "iv": iv,
                             "delta": bs_delta(s_eff, strike, T, RATE, iv,
                                               is_call)})
        sides.append(rows)
    return rr25(sides[0], sides[1], s["rr_delta_tol"], s["rr_invert_min_pts"])


def _finish_rr(out: dict, exp: str, dte: int, fwd: float, s_eff: float,
               spot: float) -> dict:
    # forward 反解出的现货 vs 传进来的日线收盘 — 正常只差个股息/借券,
    # 差得多就是那根日线陈旧/缺失, 意味着**整份报告**的价格与状态都不
    # 可信 (RR 本身已改用 forward, 不受影响)
    gap = (s_eff / spot - 1) * 100 if spot else None
    out.update({"exp": exp, "dte": dte, "forward": fwd,
                "fwd_spot": s_eff, "spot_gap_pct": gap})
    return out


# --------------------------------------------------------------------------
# Tickets
# --------------------------------------------------------------------------

def daily_bar_stale(cc: ChainCache, bar_date: str) -> str | None:
    """日线是否落后于期权链的最新成交 -> 落后时给出说明, 否则 None。

    判据是**日期比对**, 不是"forward 反解现货 vs 日线收盘"的价差。价差
    判据分不开两件事: 借券费在定价上等同于股息 (F = S·e^((r-q-b)T)), 难
    借券的高借券费会让 forward 合法地低于现货好几个百分点, 拿价差硬拦会
    把那些标的永久静音, 而且给出的理由还是错的。日期不一样 —— 借券费再
    贵也不会让"日线停在哪天"和"期权链最新成交在哪天"对不上 (三轮评审)。

    单向判断: 只有期权**比日线新**才算陈旧。反过来 (期权好几天没成交)
    是流动性问题, 不是数据问题, 不报。

    到期日取**最近的**, 不借用 rr_dte 的 20-60 DTE 窗口: 借用的话, 没有
    到期日落在窗口内的标的会让整道门静默失效, 而它照样能出 CSP/LEAP 票 —
    那些票就建立在过期价格上 (四轮评审)。最近的一档没有成交记录时往后
    再试两档就停, 免得为一道校验多拉一堆链。"""
    chain_date = None
    for exp, _dte in cc.expiries()[:3]:
        dates = []
        ch = cc.chain(exp)
        for df in (ch.calls, ch.puts):
            if df is None or df.empty or "lastTradeDate" not in df:
                continue
            ts = pd.to_datetime(df["lastTradeDate"], errors="coerce",
                                utc=True).max()
            if pd.notna(ts):
                dates.append(ts.tz_convert(ET).date())
        if dates:
            chain_date = max(dates)
            break
    if chain_date is None:
        return None
    if str(chain_date) <= bar_date:
        return None
    # 短句: 这条会按标的 (乃至票种) 重复, 长解释只放在"今日动作"的合并行
    # 里一次 — 和 regime halt 同一个教训 (三轮评审 :1640)
    return (f"日线陈旧: 停在 {bar_date}, 而期权链已有 {chain_date} 的成交 "
            "— 停出票直到日线补齐")


def blocked_ticket(stale_msg: str | None, regime_msg: str | None) -> dict:
    """被拦票的统一构造。

    陈旧数据优先于市场门 — 价格都不可信时, 市场门拦没拦这一票已无意义。
    且陈旧是**每标的**问题: 不打 regime_halt 标记, 免得被 action_block
    合并进"全市场"那一行 (那行专给市场级硬停牌去重)。"""
    if stale_msg:
        return {"skip_reason": stale_msg, "stale_data": True}
    return {"skip_reason": regime_msg, "regime_halt": True}


def _put_candidates(cc: ChainCache, exp: str, dte: int, spot: float):
    ch = cc.chain(exp)
    puts = ch.puts
    if puts is None or puts.empty:
        return []
    cutoff = _stale_cutoff()
    out = []
    T = dte / 365.0
    for _, row in puts[puts["strike"] < spot].iterrows():
        mid, src = _mark(row, cutoff)
        if mid is None:
            continue
        strike = float(row["strike"])
        iv = contract_iv(row, mid, spot, T, is_call=False)
        if iv is None:
            continue
        delta = abs(bs_delta(spot, strike, T, RATE, iv, is_call=False))
        bid, ask = float(row.get("bid") or 0), float(row.get("ask") or 0)
        out.append({
            "exp": exp, "dte": dte, "strike": strike, "mid": mid, "src": src,
            "iv": iv, "delta": delta,
            "oi": _oi(row),
            # crossed 行经 lastPrice 路径进来时 bid/ask 仍是脏的 — 价差
            # 只对健康盘口有意义 (负价差曾冒充"干净"通过过滤)
            "spread_pct": (ask - bid) / mid * 100 if 0 < bid <= ask else None,
        })
    return out


def _finish_csp(c: dict, spot: float, s: dict, zone, panic: bool,
                extra_notes: list[str]) -> dict:
    c["annualized_pct"] = csp_annualized(c["mid"], c["strike"], c["dte"])
    c["cushion_pct"] = (spot - c["strike"]) / spot * 100
    c["breakeven"] = c["strike"] - c["mid"]
    c["panic_mode"] = panic
    notes = list(extra_notes)
    if c["mid"] < s["csp_min_mid"]:
        notes.append(f"权利金 {c['mid']:.2f} < {s['csp_min_mid']:.2f} — 手续费占比过高, 仅供参考")
    if c["oi"] < s["csp_min_oi"]:
        notes.append(f"OI {c['oi']} < {s['csp_min_oi']} — 流动性弱")
    if c["spread_pct"] is not None and c["spread_pct"] > 10:
        notes.append(f"价差 {c['spread_pct']:.0f}% mid — 挂 mid 磨, 别市价")
    if c["src"] == "last":
        notes.append("盘口不可用, 按最近成交价估算 — 下单前实查")
    if zone is not None and c["strike"] > zone[1]:
        notes.append(f"行权价高于价值区上沿 {zone[1]:g} — 被行权成本不在接货区, 可下移到 <= {zone[1]:g}")
    if zone is not None and spot < zone[0]:
        # 破下沿的票必须自带论点检查前置 — strike<=上沿的硬 cap 只保证接货
        # 价不高, 保证不了论点还活着 (zone 评审: RKLB [45,57.5] 跌到 40 时
        # 照常铸 32-34P 置顶, 全报告可以零警告)
        notes.insert(0, "⚠️ 现价已破价值区下沿 — 剧本: 先过论点检查再卖; "
                        "论点失效则跳过, 仍成立则重锚 zone 后再挂")
    c["notes"] = notes
    return c


def stage2_leap_gate(price_ok: bool, prev_leap_window, ep_end: str) -> bool:
    """阶段2 LEAP 决策 (纯函数): 价格条件满足且本窗口还没出过真票。

    每窗口一次的 leap_window dedup key 由**调用方在真票发出后**才烧 —
    任何形式的没出成票都不烧:
    - halt (VX 全曲线倒挂等硬门) / 日线陈旧: 暂态市场条件, 且 VX 结算
      滞后一个交易日, 解除窗第一天常读到恐慌尾巴的旧曲线;
    - 票据级临时 skip (财报缓冲/无可用到期/无报价): 之前在门口就烧 key,
      leap_ticket 一句\"财报 5 天后\"就让整个 10 天解除窗的补发静默丢失
      — NORMAL 路径的 leap_pending 补偿明确 gate 在 stage==NORMAL, 从
      不护这里, 而阶段2是剧本里方向占优的入场窗 (五轮评审)。
    代价是永久性 skip (标的没有 LEAP) 在窗口内每天重复一条 ⏸ 行 —
    与 NORMAL 路径对非 emitted 票的现状一致, 可见的重复好过静默丢失。"""
    return price_ok and prev_leap_window != ep_end


def normal_leap_gate(fresh_confirm: bool, prev_leap_pending: bool,
                     state: str) -> bool:
    """NORMAL 期 LEAP 决策 (纯函数)。

    fresh_confirm 是一次性转换, 硬停牌当天会被 state.json 无条件消耗 —
    leap_pending 把被拦的确认带到解除后补发。补发前必须复核**当日**右侧
    状态: 标的在 halt 期间跌破 20 日线时 next_state 已经给出 PULLBACK,
    而 state.json 里的失效要等本次扫描之后才写 — 不复核就会在止损出局
    当天补一张新多头票 (三轮评审)。"""
    return fresh_confirm or (prev_leap_pending
                             and state in ("CONFIRMED", "TREND"))


def retest_gate(state: str, touched_20dma: bool, prev_retested: bool,
                prev_retest_pending: bool, stage: str) -> bool:
    """首次回踩提示决策 (纯函数)。

    touched_20dma 是**当日**事件: 只看它的话, 价格在 halt 期间离开 20 日
    线之后这轮回踩就再也发不出来, 承诺的"解除后再提示"落空 — 被拦当日落
    retest_pending, 跨日沿用, 解除后补发 (三轮评审)。STAGE1 不提示 (纪律:
    倒挂持续期间不加右侧仓), 且每轮确认只提示一次。"""
    return state == "TREND" and not stage.startswith("STAGE1") \
        and not prev_retested and (touched_20dma or prev_retest_pending)


def retest_tool(cfg: dict) -> str:
    """首次回踩 20 日线的工具: 出期权票的标的是 3-6 个月 call spread (票见下);
    options = false 不提期权策略, 只按股价操作 (COIN: 只考虑正股与 2x, PR #28 评审)。"""
    return "3-6个月 call spread, 票见下" if cfg["options"] else "不出期权票 — 按股价操作"


def trend_tools(cfg: dict) -> str:
    """趋势中段的加仓工具 (剧本: 2x / PMCC)。options = false 的标的不出 PMCC, 只剩
    2x ETF 和正股 (COIN -> "2x ETF CONL / 正股"; PR #28 评审)。"""
    return " / ".join(([f"2x ETF {cfg['two_x']}"] if cfg.get("two_x") else [])
                      + ["PMCC" if cfg["options"] else "正股"])


def csp_window_open(zone, in_or_near_zone: bool, stage: str) -> bool:
    """CSP 出票窗口: 有接货价, 且 (价格在/近区 或 恐慌档 或 阶段2解除窗口)。

    阶段2 加入依据 (2026-09-28 用 CBOE 日收盘重算, 只用当天已知的信息):
    持续 >=3 日的倒挂 2009 年以来 29 次, 解除当日买 SPX 21日 +2.97%/79%,
    63日 +6.32%/86%, 好于基线 (+1.07%/68%, +3.17%/75%), 且 IV 尚未塌完时
    权利金厚。但 21 日内回撤 >=5% 的概率 17%, 与平时 (16%) 相当 — 解除窗
    的优势在方向和权利金, 不是更安全。(此前引用的 options.cafe "5日
    +3.04%/88%" 以最后一个倒挂日为买点, 属未来数据, 见 lesson.md。)"""
    return zone is not None and (
        in_or_near_zone or stage.startswith("STAGE1")
        or stage == "STAGE2_WINDOW")


def _csp_expiry(cc: ChainCache, earnings_iso: str | None, lo: int, hi: int,
                target_dte: int):
    """CSP 的到期选择 (常规 / 恐慌 / 区内远档共用): 窗口内剔除跨财报的到期
    (short 不跨财报), 取最接近 target_dte 的 -> (exp, dte, notes) 或 {"skip_reason"}。"""
    window = [(e, d) for e, d in cc.expiries() if lo <= d <= hi]
    blocked = []
    if earnings_iso:
        blocked = [e for e, _d in window if earnings_iso <= e]
        window = [(e, d) for e, d in window if earnings_iso > e]
    if not window:
        if blocked:
            return {"skip_reason": f"窗口内到期日都在财报 {earnings_iso} 之后 — 跳过 (short 不跨财报)"}
        return {"skip_reason": f"无 {lo}-{hi} DTE 到期日"}
    notes = []
    if earnings_iso is None:
        notes.append("财报日期获取失败 — 下单前自查该到期日是否跨财报")
    if blocked:
        notes.append(f"财报 {earnings_iso}: 已剔除跨财报到期日 {', '.join(blocked)}")
    exp, dte = min(window, key=lambda x: abs(x[1] - target_dte))
    return exp, dte, notes


def csp_zone_far_ticket(cc: ChainCache, spot: float, earnings_iso: str | None,
                        zone, s: dict) -> dict | None:
    """区内远档 CSP: 价格在价值区上方较远时, 区内行权价 + 低 delta + 年化达标才出。

    与常规档的区别只在选行权价: 只看行权价 <= 价值区上沿且 |delta| <=
    csp_zone_far_max_delta 的 put, 过年化/权利金下限后取最高行权价 (离现价最近、
    delta 最接近上限、权利金最厚)。到期选择、财报剔除、票据 notes 与常规档共用。
    不达标返回 None —— 这是机会型的票, 不每天挂一条 ⏸ 占版面。"""
    picked = _csp_expiry(cc, earnings_iso, *s["csp_dte_normal"], 21)
    if isinstance(picked, dict):
        return None
    exp, dte, notes = picked
    ok = [c for c in _put_candidates(cc, exp, dte, spot)
          if c["strike"] <= zone[1] and c["delta"] <= s["csp_zone_far_max_delta"]
          and csp_annualized(c["mid"], c["strike"], c["dte"]) >= s["csp_min_annualized"]
          and c["mid"] >= s["csp_min_mid"]]
    if not ok:
        return None
    liquid = [c for c in ok if c["oi"] >= s["csp_min_oi"]]
    pick = max(liquid or ok, key=lambda c: c["strike"])
    above = (spot / zone[1] - 1) * 100
    notes.insert(0, (
        f"区内远档: 现价高于价值区上沿 {zone[1]:g} 约 {above:.0f}%, 常规档不出票; 行权价 "
        f"{pick['strike']:g} 在区内、delta {pick['delta']:.2f} <= "
        f"{s['csp_zone_far_max_delta']:.2f}, 靠 IV 撑起年化 —— IV 回落时这类票会消失"))
    ticket = _finish_csp(dict(pick), spot, s, zone, False, notes)
    ticket["zone_far"] = True
    return ticket


def csp_ticket(cc: ChainCache, spot: float, iv30: float | None,
               earnings_iso: str, stage: str, zone, s: dict) -> dict | None:
    """One cash-secured-put suggestion. Normal: 12-31 DTE, delta 0.10-0.15.
    Panic (stage 1): weekly, strike at the 16-rule distance. Expiries that
    contain an earnings date are excluded outright (short 不跨财报)."""
    panic = stage.startswith("STAGE1")
    lo, hi = s["csp_dte_panic"] if panic else s["csp_dte_normal"]
    picked = _csp_expiry(cc, earnings_iso, lo, hi, 7 if panic else 21)
    if isinstance(picked, dict):
        return picked
    exp, dte, notes = picked
    cands = _put_candidates(cc, exp, dte, spot)
    if not cands:
        return {"skip_reason": f"{exp} put 链无可用报价 (市场关闭/流动性)"}

    # 16法则参考 IV 用截断前的完整链 — zone 截断后只剩深 OTM, put skew 会
    # 把参考 IV 系统性抬高 (spot 远在接货带上方时 near_atm 取空, 距离虚增)
    full_chain = cands

    # 行权价 = 愿意接货的价位, 是硬约束不是警告 — 接货带上沿以上的 put
    # 不在考虑范围 (剧本 ORCL 教训)
    if zone is not None:
        capped = [c for c in cands if c["strike"] <= zone[1]]
        if not capped:
            return {"skip_reason": f"{exp} 接货带上沿 {zone[1]:g} 以下无可用行权价"}
        cands = capped

    if panic:
        # 纪律: 距离以所卖周权链上自身的 IV 为准 — 倒挂期 30 天口径系统性
        # 低估周权 IV, 会把行权价放得太近 (剧本: IVR/IVP 30天口径会骗人)
        near_atm = [c["iv"] for c in full_chain if c["strike"] >= spot * 0.9]
        weekly_iv = float(np.median(near_atm or [c["iv"] for c in full_chain]))
        ref_iv = max(iv30 or 0.0, weekly_iv)
        dist = sixteen_rule_distance(ref_iv, dte, s["sixteen_rule_mult"])
        max_strike = spot * (1 - dist)
        ok = [c for c in cands if c["strike"] <= max_strike]
        if not ok:
            return {"skip_reason": f"16法则距离 {dist * 100:.1f}% 外无可用行权价"}
        pick = max(ok, key=lambda c: c["strike"])
        notes.append(f"恐慌模式: 16法则距离 {dist * 100:.1f}% (mult {s['sixteen_rule_mult']}, iv {ref_iv * 100:.0f}%)")
    else:
        band = [c for c in cands
                if s["csp_delta_lo"] <= c["delta"] <= s["csp_delta_hi"]]
        pool = band or cands
        # 年化下限先筛后选: 年化随 delta 单调升, 0.12 目标常差一档落在线下 —
        # 带内有达标行权价时不该整票跳过
        ok = [c for c in pool
              if csp_annualized(c["mid"], c["strike"], c["dte"])
              >= s["csp_min_annualized"] and c["mid"] >= s["csp_min_mid"]]
        pool = ok or pool
        liquid = [c for c in pool if c["oi"] >= s["csp_min_oi"]]
        pick = min(liquid or pool,
                   key=lambda c: abs(c["delta"] - s["csp_delta_target"]))
        if not band:
            notes.append(f"目标 delta 带 {s['csp_delta_lo']:.2f}-"
                         f"{s['csp_delta_hi']:.2f} 内无行权价 — 取最接近的 "
                         f"(delta {pick['delta']:.2f})")
    ticket = _finish_csp(dict(pick), spot, s, zone, panic, notes)
    # 年化下限: IV 低/离接货价远 => 权利金太薄, 卖方三需求不齐, 不出票。
    # 恐慌档同样适用 — STAGE1 是市场级旗标, 浅倒挂里低 IV 标的的周权照样薄;
    # 真恐慌时周权 IV 全曲线最肥 (剧本), 年化天然过线, 此门不拦
    if (ticket["annualized_pct"] < s["csp_min_annualized"]
            or ticket["mid"] < s["csp_min_mid"]):
        # 两道闸分开写原因: 年化过线、只是 mid 太小时不能说"年化仅 X% (< 线)"
        why = []
        if ticket["annualized_pct"] < s["csp_min_annualized"]:
            why.append(f"年化仅 {ticket['annualized_pct']:.1f}% "
                       f"(< {s['csp_min_annualized']:g}%)")
        if ticket["mid"] < s["csp_min_mid"]:
            why.append(f"权利金 {ticket['mid']:.2f} < {s['csp_min_mid']:.2f} (手续费占比过高, "
                       f"年化 {ticket['annualized_pct']:.1f}%)")
        return {"skip_reason": (
            f"接货档权利金太薄: {exp} {ticket['strike']:g}P @ ~{ticket['mid']:.2f} "
            f"{'; '.join(why)} — "
            + ("IV 低/距离远" if ticket["annualized_pct"] < s["csp_min_annualized"]
               else "单张权利金太小")
            + ", 剧本: 左侧改正股限价单或等 IV 回升再卖")}
    return ticket


def _chain_depth(cc: ChainCache, exp: str) -> int:
    """这条链上 call 的 OI 总量 = 到期周期的成熟度 (不是某一档的质量)。

    刚上市的 LEAP 周期整条链接近 0; 挂了一年的周期是几万起。用总量而不是
    单档, 是因为要判断的是"这个周期开张了没有", 与选哪个行权价无关。"""
    ch = cc.chain(exp)
    calls = getattr(ch, "calls", None)
    if calls is None or calls.empty or "openInterest" not in calls:
        return 0
    return int(pd.to_numeric(calls["openInterest"], errors="coerce")
               .fillna(0).sum())


def _pick_leap_expiry(cc: ChainCache, pool: list[tuple[str, int]],
                      s: dict) -> tuple[str, int, str | None]:
    """在 pool 里选到期: 最接近 730 DTE, 但**避开刚上市的空链**。

    2026-09-21 的 TSM: 2028-01-21 是 487 天、2029-01-19 是 851 天, 而
    |851-730| = 121 < |487-730| = 243 —— 于是扫描器在 2029 周期上市的当天
    就跳了过去, 选中一张 OI=1 的合约; 成熟的 2028 链 (OI 2816、价差 2.2%)
    就在旁边。这不是"合约不好", 是"周期还没开张"。

    规则: 从最近的那个到期起, 在 slack 窗口内按距离顺序看; 只要有一条链比
    它厚 ratio 倍, 就让给那条。两条都成熟时厚度差不到一个量级, 730 的偏好
    照旧生效 —— 这条规则只在"一条几乎是空的"时才咬合。

    返回 (exp, dte, note): note 非空表示发生了让位, 要写进票据的 notes。
    """
    ranked = sorted(pool, key=lambda x: abs(x[1] - 730))
    best_dist = abs(ranked[0][1] - 730)
    near = [x for x in ranked
            if abs(x[1] - 730) <= best_dist + s["leap_exp_dte_slack"]
            ][:s["leap_exp_max_probe"]]
    exp, dte = near[0]
    if len(near) == 1:
        return exp, dte, None
    depth = _chain_depth(cc, exp)
    for alt_exp, alt_dte in near[1:]:
        alt_depth = _chain_depth(cc, alt_exp)
        if alt_depth > 0 and alt_depth >= max(depth, 1) * s["leap_exp_depth_ratio"]:
            return alt_exp, alt_dte, (
                f"{exp} ({dte}DTE) 更接近 730 但整条链 OI 仅 {depth} — "
                f"周期新上市, 改用 {alt_exp} ({alt_dte}DTE, 链 OI {alt_depth})")
    return exp, dte, None


def leap_ticket(cc: ChainCache, spot: float, cfg: dict,
                earnings_iso: str | None, s: dict) -> dict | None:
    """Deep-ITM LEAP call per the playbook: 450-1100 DTE (Jan cycle
    preferred), delta 0.70-0.80 index / 0.75-0.85 single names, OI >= 500,
    spread <= 5% of mid, extrinsic <= 40% of premium, breakeven <= 12% above
    spot. Earnings inside the buffer is a hard gate (剧本: 默认财报后入场),
    not a footnote.

    **全部是软门**: 不过滤就带旗标照出, 由人判断 —— 没有哪一条会替人拒单。
    唯一的硬门是财报缓冲。低 OI 的代价在平仓端 (无二级市场深度), 能不能成交
    看的是价差; 两者别混。

    到期的选法不只是"最接近 730 DTE": 新上市的 LEAP 周期整条链 OI 接近 0,
    而它可能恰好更接近 730 —— 见 `_pick_leap_expiry`。"""
    days_to_earnings = None
    if earnings_iso:
        days_to_earnings = (date.fromisoformat(earnings_iso)
                            - datetime.now(ET).date()).days
        if 0 <= days_to_earnings <= s["leap_earnings_buffer_days"]:
            return {"skip_reason": (
                f"财报 {earnings_iso} 就在 {days_to_earnings} 天后 — 财报前 <="
                f"{s['leap_earnings_buffer_days']} 天不进 LEAP; "
                "crush 落地即解禁 (通常隔天), 不是再等两周")}
    lo, hi = s["leap_dte"]
    cands_exp = [(e, d) for e, d in cc.expiries() if lo <= d <= hi]
    if not cands_exp:
        return {"skip_reason": f"无 {lo}-{hi} DTE 到期日 (标的可能没有 LEAP)"}
    jan = [(e, d) for e, d in cands_exp if e[5:7] == "01"]
    pool = jan or cands_exp
    exp, dte, exp_note = _pick_leap_expiry(cc, pool, s)

    dlo, dhi = (s["leap_delta_index"] if cfg["kind"] == "index"
                else s["leap_delta_stock"])
    target = (dlo + dhi) / 2
    ch = cc.chain(exp)
    calls = ch.calls
    if calls is None or calls.empty:
        return {"skip_reason": f"{exp} call 链为空"}
    cutoff = _stale_cutoff()
    T = dte / 365.0
    rows = []
    for _, row in calls[calls["strike"] < spot].iterrows():
        mid, src = _mark(row, cutoff)
        if mid is None:
            continue
        strike = float(row["strike"])
        iv, iv_src = mid_first_iv(row, mid, spot, T, is_call=True)
        if iv is None:
            continue
        if iv_src == "mid" and src == "last":
            iv_src = "last"             # 盘口不可用, 反解的是最近成交价
        delta = bs_delta(spot, strike, T, RATE, iv, is_call=True)
        intrinsic = max(spot - strike, 0.0)
        extrinsic = max(mid - intrinsic, 0.0)
        bid, ask = float(row.get("bid") or 0), float(row.get("ask") or 0)
        rows.append({
            "exp": exp, "dte": dte, "strike": strike, "mid": mid, "src": src,
            "iv": iv, "iv_src": iv_src, "delta": delta,
            "oi": _oi(row),
            # 同 _put_candidates: 价差只对健康盘口有意义
            "spread_pct": (ask - bid) / mid * 100 if 0 < bid <= ask else None,
            "extrinsic_pct": extrinsic / mid * 100 if mid > 0 else None,
            "lam": spot * delta / mid if mid > 0 else None,
            "breakeven": strike + mid,
            # 到盈亏平衡还要涨多少 (按现价). ITM call 有 BE = 现价 + 外在价值,
            # 所以这就是"外在价值占现价的比例" —— 存下来而不是在 render 里现算,
            # 是为了让 passes()/报告/流水账三处读同一个数。
            "be_pct": (strike + mid) / spot * 100 - 100,
            "insurance_pct_yr": extrinsic / spot / (dte / 365.0) * 100,
        })
    if not rows:
        return {"skip_reason": f"{exp} 无可用 ITM call 报价"}

    ext_gate = cfg["kind"] != "index" or s["leap_extrinsic_gate_index"]

    def passes(c):
        return (dlo <= c["delta"] <= dhi and c["oi"] >= s["leap_min_oi"]
                and (c["extrinsic_pct"] is None or not ext_gate
                     or c["extrinsic_pct"] <= s["leap_max_extrinsic_pct"])
                and c["be_pct"] <= s["leap_max_be_pct"]
                and (c["spread_pct"] is None
                     or c["spread_pct"] <= s["leap_max_spread_pct"]))

    clean = [c for c in rows if passes(c)]
    pick = min(clean or rows, key=lambda c: abs(c["delta"] - target))
    notes = []
    if exp_note:
        notes.append(exp_note)
    if not clean:
        notes.append("无合约同时满足 delta带/OI/价差/外在价值/BE% 全部过滤 — 取最接近目标 delta 的, 自查旗标")
    if pick["oi"] < s["leap_min_oi"]:
        # 低 OI 的后果是**平仓端**的, 不是开仓端: 价差 (上面那条) 才说明现在
        # 能不能成交。所以这里只说清楚代价, 不替人拒单。
        notes.append(
            f"OI {pick['oi']} < {s['leap_min_oi']} — "
            + ("几乎无二级市场, 早期平仓大概率只能对做市商, 成本按 ask 估不是 mid"
               if pick["oi"] < s["leap_thin_oi"] else "流动性弱, 挂 mid 磨"))
    if pick["be_pct"] > s["leap_max_be_pct"]:
        notes.append(
            f"到盈亏平衡 {pick['be_pct']:+.1f}% > {s['leap_max_be_pct']:g}% — "
            f"这条门是按绝对幅度设的, 对长年份 LEAP 偏严: 这张折成 "
            f"~{pick['insurance_pct_yr']:.1f}%/年, 先看这个再决定")
    if pick["spread_pct"] is not None and pick["spread_pct"] > s["leap_max_spread_pct"]:
        notes.append(f"价差 {pick['spread_pct']:.1f}% > {s['leap_max_spread_pct']}% — 挂 mid 磨或换行权价")
    if pick["extrinsic_pct"] is not None and pick["extrinsic_pct"] > s["leap_max_extrinsic_pct"]:
        if ext_gate:
            notes.append(f"外在价值 {pick['extrinsic_pct']:.0f}% > {s['leap_max_extrinsic_pct']}% — 深度不够")
        else:
            notes.append(
                f"⚠️ 外在价值 {pick['extrinsic_pct']:.0f}% (指数不设 "
                f"{s['leap_max_extrinsic_pct']:g}% 门, 只提示) — 折成保险费率 "
                f"~{pick['insurance_pct_yr']:.1f}%/年, 到盈亏平衡 {pick['be_pct']:+.1f}%; "
                f"想更稳就取 delta 带上沿 ~{dhi:.2f}")
    if pick["src"] == "last":
        notes.append("盘口不可用, 按最近成交价估算 — 下单前实查")
    if pick["iv_src"] == "yahoo":
        notes.append("合约 IV 取自 Yahoo 列 (mid 低于无股息 BS 下界, 反解不出, 多见于"
                     "有股息的深度实值) — Yahoo 列对深度实值偏高, delta 随之偏低, 下单前实查")
    if days_to_earnings is not None and s["leap_earnings_buffer_days"] \
            < days_to_earnings <= s["leap_earnings_note_days"]:
        notes.append(f"财报 {earnings_iso} 在 {days_to_earnings} 天后, 持有期内 — "
                     "想完全避事件可等 crush 后进")
    if earnings_iso is None:
        notes.append("财报日期获取失败 — 自查 2 周内无二元事件 (财报/发布会/FDA)")
    if cfg["high_beta"]:
        notes.append("高 beta 个股 — 剧本: 仓位折半 + 财报后入场")
    notes.append("仓位: 单次事件权利金 <= 组合 3-5%; 剩 6-9 个月 roll; delta>0.9 roll up 提现")
    pick = dict(pick)
    pick["notes"] = notes
    return pick


IV_BAND_TEXT = {
    "A": "IV 便宜: 剧本允许 ATM 凸性档 (长期限 ~0.60δ), 本票是 deep ITM, 也可改用平值",
    "B": "IV 正常: deep ITM 正合剧本",
    # C 档 (2026-09-25 回测后改, lesson.md "C 档动作"): 深度实值对 IV 贵几乎不
    # 敏感, "等回落"中位要等 5 个月、期间指数已涨 6-8% —— 所以照出本票, 不改 spread
    "C": "IV 贵: 只做本票这类深度实值 (想控制风险金额可换同风险的深度实值价差), "
         "不买平值/虚值, 不等回落",
    "D": "合约 IV 过绝对门: 剧本不用 LEAP 表达, 改 spread / sell put / 正股",
}


def leap_iv_band(atm_iv: float, closes, dte: int, s: dict,
                 index: bool = False) -> dict | None:
    """LEAP 到期日的平值 IV 贵不贵 (纯函数) -> 档位读数, 历史不够时 None。

    比值 = atm_iv ÷ "滚动实际波动"的中位数: 窗口长度 = 合约剩余期限 (上限
    24 个月) 的交易日数, 每 5 个交易日取一个窗口, 收盘对收盘对数收益。拿**同一
    只票自己的**历史比, 因为 IV 绝对值不跨标的可比。用中位数不用均值: 2020 年
    那种崩盘窗口会把均值抬高, 中位数不受几个极端窗口左右 (代价是比值略偏严)。
    比值衡量的是"相对自己的历史贵不贵", 不是"市场定错了价" —— 基本面真变了
    (COHR 型), 高比值可以是合理的, 但买方照样要付这个价。

    两道修正:
      - 升档: IV > C线 x max(近1年, 近2年实际波动)。波动 regime 下移的标的
        (NVDA 十年前体量小、波动高), 长历史中位数会把 IV 显得便宜 —— 相对近期
        实际波动也过了 C 线的 IV 不算便宜。用同一条 C 线而不是另设倍数, 见
        leap_iv_ratio_bands_index 的注释。指数 (index=True) 用指数那组阈值。
      - D 档: 合约 IV >= leap_iv_abs_gate 时与比值无关。平值 LEAP 价格约等于
        0.4 x IV x sqrt(T) x 股价, IV 60% 时 16 个月平值要付股价 ~28%,
        便不便宜都救不回盈亏平衡 (IONQ 77% 只有自身实际波动中位数的 0.8 倍, 照样不行)。
    反向情况 (IV 低于近 1-2 年实际波动的较高者 = regime 上移, 长期中位数可能
    已过时) 只标 regime_up, 不自动降档 —— 买方默认保守, 降不降由人写理由。
    条件用较高者不用较低者: 9/25 的 GLD 近1年 30% / 近2年 24%, IV 24.3% 夹在
    中间, 按"低于两者"不报, 而黄金波动近两年已翻倍, 10 年中位数 14% 明显过时。"""
    px = [float(x) for x in closes if x is not None and x > 0 and math.isfinite(x)]
    rets = [math.log(px[i] / px[i - 1]) for i in range(1, len(px))]
    h = max(21, round(min(dte, 730) * 252 / 365))
    if atm_iv is None or len(rets) < h + 60:
        return None

    def rv(xs):
        m = sum(xs) / len(xs)
        return math.sqrt(sum((x - m) ** 2 for x in xs) / len(xs) * 252)

    windows = sorted(rv(rets[i:i + h]) for i in range(0, len(rets) - h + 1, 5))
    n = len(windows)
    med_rv = (windows[n // 2] if n % 2
              else (windows[n // 2 - 1] + windows[n // 2]) / 2)
    ratio = atm_iv / med_rv
    rv1y, rv2y = rv(rets[-252:]), rv(rets[-504:])
    lo, hi = s["leap_iv_ratio_bands_index" if index else "leap_iv_ratio_bands"]
    idx = 0 if ratio < lo else 1 if ratio <= hi else 2
    bump = hi
    bumped = atm_iv > bump * max(rv1y, rv2y) and idx < 2
    band = "ABC"[idx + bumped]
    if atm_iv >= s["leap_iv_abs_gate"]:
        band = "D"
    return {"band": band, "atm_iv": atm_iv, "med_rv": med_rv, "ratio": ratio,
            "rv1y": rv1y, "rv2y": rv2y, "bumped": bumped,
            "bump": bump, "index": index,
            "regime_up": atm_iv < max(rv1y, rv2y), "lo": lo,
            "years": len(rets) / 252, "windows": n}


def leap_atm_iv(cc: ChainCache, exp: str, dte: int,
                spot: float) -> tuple[float | None, str | None]:
    """LEAP 到期日的平值 IV: 离现价最近的行权价, call/put 各反解再取均值
    -> (iv, 来源)。来源 "mid" = 两腿都是 mid 反解; 有腿退回了 Yahoo 列就是
    "yahoo" (见 mid_first_iv); 否则有腿用的是最近成交价就是 "last"。

    两腿平均是为了抵掉股息: BS 不计股息时 call 的 IV 偏高、put 偏低,
    幅度相近 (KO 2028-01 平值 call 19.5% / put 23.2%, 均值 21.3% = CBOE)。"""
    ch = cc.chain(exp)
    cutoff = _stale_cutoff()
    T = dte / 365.0
    ivs = []
    for df, is_call in ((ch.calls, True), (ch.puts, False)):
        if df is None or df.empty:
            continue
        row = df.loc[(df["strike"] - spot).abs().idxmin()]
        mid, px_src = _mark(row, cutoff)
        iv, iv_src = mid_first_iv(row, mid, spot, T, is_call)
        if iv_src == "mid" and px_src == "last":
            iv_src = "last"
        if iv:
            ivs.append((iv, iv_src))
    if not ivs:
        return None, None
    srcs = {x for _, x in ivs}
    src = "yahoo" if "yahoo" in srcs else "last" if "last" in srcs else "mid"
    return sum(v for v, _ in ivs) / len(ivs), src


CBOE_CHAIN_URL = "https://cdn.cboe.com/api/global/delayed_quotes/options/{}.json"


def fetch_cboe_chain(sym: str, timeout: float) -> dict:
    """CBOE 免费延迟期权链 (15 分钟延迟; 盘后/周末给上一交易日收盘报价)。
    非官方公开接口, 格式可能变 —— 调用方必须有 fallback。"""
    req = urllib.request.Request(CBOE_CHAIN_URL.format(sym),
                                 headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as f:
        return json.load(f)["data"]


def cboe_atm_iv(data: dict, sym: str, exp: str, spot: float,
                as_of: str | None, s: dict) -> tuple[float | None, str]:
    """CBOE 链 -> (平值 IV, "") 或 (None, 退回原因) (纯函数)。

    每档行权价 call/put 的 CBOE IV 取均值; 现价两侧都有档位时按距离线性插值,
    只有一侧时取最近一档 (须在现价 5% 以内)。任一校验不过就退回, 不硬凑:
      - 报价日 != 日线日期 (不是同一时点, lesson.md 2026-09-25 "回放要用同一时点的报价")
      - CBOE 现价与日线收盘差 > cboe_max_spot_gap
      - 链上没有该到期的 IV; 两侧档位间隔 > 现价 25%; 只有一侧且最近一档离现价 > 5%"""
    stamp = str(data.get("last_trade_time") or "")[:10]
    if as_of and stamp != as_of:
        return None, f"CBOE 报价日 {stamp or '?'} 与日线 {as_of} 不一致"
    c_spot = data.get("current_price") or data.get("close")
    if not c_spot or abs(c_spot / spot - 1) > s["cboe_max_spot_gap"]:
        return None, f"CBOE 现价 {c_spot} 与日线收盘 {spot:.2f} 相差过大"
    yymmdd = exp[2:4] + exp[5:7] + exp[8:10]
    pat = re.compile(rf"{re.escape(sym)}{yymmdd}([CP])(\d{{8}})$")
    by_k: dict[float, list[float]] = {}
    for o in data.get("options") or []:
        m = pat.match(str(o.get("option", "")))
        iv = o.get("iv")
        if m and iv and 0.01 < float(iv) < 3.0:
            by_k.setdefault(int(m.group(2)) / 1000, []).append(float(iv))
    if not by_k:
        return None, f"CBOE 链上没有 {exp} 的 IV"
    iv_at = {k: sum(v) / len(v) for k, v in by_k.items()}
    below = [k for k in iv_at if k <= spot]
    above = [k for k in iv_at if k >= spot]
    if below and above:
        # 现价两侧都有: 按距离线性插值。低价股 LEAP 行权价间隔大 (SOFI 16.58 两侧是
        # 15 / 18), 只取最近一档会偏离 8% 以上; 两侧间隔过宽说明链不全, 不硬插
        k1, k2 = max(below), min(above)
        if k1 == k2:
            return iv_at[k1], ""
        if (k2 - k1) / spot > 0.25:
            return None, f"CBOE {exp} 现价两侧的行权价 {k1:g} / {k2:g} 间隔过宽"
        w = (spot - k1) / (k2 - k1)
        return (1 - w) * iv_at[k1] + w * iv_at[k2], ""
    k = min(iv_at, key=lambda x: abs(x - spot))
    if abs(k / spot - 1) > 0.05:
        return None, f"CBOE {exp} 离现价最近的行权价 {k:g} 偏离超过 5%"
    return iv_at[k], ""


def leap_atm_iv_sourced(cc, ticket: dict, spot: float, s: dict,
                        as_of: str | None) -> tuple[float | None, str | None, str]:
    """LEAP 平值 IV: 先 CBOE, 不行就退回 Yahoo -> (iv, 来源, CBOE 退回原因)。
    来源: "cboe" / "mid" / "last" / "yahoo" (后三个见 leap_atm_iv)。"""
    why = ""
    sym = getattr(cc, "symbol", None)
    if s["leap_iv_source"] == "cboe" and sym:
        try:
            iv, why = cboe_atm_iv(fetch_cboe_chain(sym, s["cboe_timeout_s"]), sym,
                                  ticket["exp"], spot, as_of, s)
            if iv:
                return iv, "cboe", ""
        except Exception as e:
            why = f"CBOE 取数失败 ({type(e).__name__})"
    atm, src = leap_atm_iv(cc, ticket["exp"], ticket["dte"], spot)
    return atm, src, why


def attach_leap_iv_band(ticket: dict, cc: ChainCache, spot: float, s: dict,
                        index: bool = False, as_of: str | None = None,
                        kind: str = "stock") -> None:
    """给已出的 LEAP 真票挂上 iv_gauge 与一条档位 note (原地修改)。

    多一次 10 年日线请求, 只在真票发出时才付。取不到就明说, 不回落到
    30 天自建 IVP —— 那正是被这条规则取代的口径。"""
    try:
        atm, atm_src, cboe_why = leap_atm_iv_sourced(cc, ticket, spot, s, as_of)
        hist = cc.tk.history(period=f"{s['leap_iv_hist_years']}y",
                             interval="1d", auto_adjust=True)
        g = leap_iv_band(atm, list(hist["Close"]), ticket["dte"], s, index=index)
    except Exception as e:
        ticket["notes"].insert(0, f"IV 档位计算失败 ({type(e).__name__}) — "
                                  "下单前用 stock-analysis 的 leap_iv_gauge.py 实查")
        return
    if g is None:
        ticket["notes"].insert(0, "IV 档位无读数 (平值报价或历史不足) — "
                                  "下单前用 stock-analysis 的 leap_iv_gauge.py 实查")
        return
    g["atm_src"] = atm_src
    # 两处口径标注 (lesson.md 2026-09-24): 指数用单独的升档线; 平值 IV 若有腿
    # 退回了 Yahoo 列要说出来 —— 以后重构时这两条是最容易被"统一"掉的
    head = (f"IV 档位 {g['band']}: 平值 IV {g['atm_iv'] * 100:.0f}%"
            + {"cboe": " (CBOE)", "mid": " (Yahoo)", "last": " (Yahoo·含成交价)"
               }.get(atm_src, " (Yahoo·含 Yahoo 列)")
            + f" = 自身{g['years']:.0f}年实际波动中位数 {g['med_rv'] * 100:.0f}% 的 "
            f"{g['ratio']:.2f} 倍 (近1年 {g['rv1y'] * 100:.0f}% / 近2年 "
            f"{g['rv2y'] * 100:.0f}%"
            + (f", 指数口径 C 线 {g['bump']:g} 倍" if index else "") + ")"
            + (f" → IV 超过近 1-2 年实际波动的 {g['bump']:g} 倍, 升一档"
               if g["bumped"] else "")
            + f" — {IV_BAND_TEXT[g['band']]}"
            + (f"; {'ETF' if kind == 'etf' else '个股'}未经回测, 仓位减半"
               if g["band"] == "C" and not index else ""))
    extra = []
    if cboe_why:
        extra.append(f"CBOE 不可用, 平值 IV 退回 Yahoo: {cboe_why}")
    if g["years"] < s["leap_iv_min_years"]:
        extra.append(f"历史只有 {g['years']:.1f} 年, 中位数只代表一个 regime, 比值仅供参考")
    if g["regime_up"] and g["band"] == "C":
        extra.append(f"IV 只有近 1-2 年实际波动较高者的 {g['atm_iv'] / max(g['rv1y'], g['rv2y']):.2f} 倍 "
                     "(波动 regime 上移, 长期中位数可能过时), 可人工降一档但要写理由")
    edge = s["leap_iv_edge_ratio"]
    near = [x for x in (g["lo"], g["bump"]) if abs(g["ratio"] - x) < edge]
    if near:
        extra.append(f"比值贴近 {near[0]:g} 分界 (±{edge:g} 内), 读数噪声就能翻档")
    if abs(g["atm_iv"] - s["leap_iv_abs_gate"]) < s["leap_iv_edge_abs"]:
        extra.append(f"平值 IV 贴近 {s['leap_iv_abs_gate']:.0%} 绝对门 "
                     f"(±{s['leap_iv_edge_abs'] * 100:.0f} 点内), 读数噪声就能进出 D 档")
    g["note"] = head + ("; " + "; ".join(extra) if extra else "")
    g["kind"] = kind
    ticket["iv_gauge"] = g
    ticket["notes"].insert(0, g["note"])


def iv_src_tag(ticket: dict) -> str:
    """合约 IV 后面的来源标注 (lesson.md 2026-09-24)。紧跟在 "合约 IV N%" 之后,
    review.py 的 CIV_RE 只认前半段, 不受影响。"""
    return {"mid": " (mid反解)", "last": " (成交价反解)",
            "yahoo": " (⚠Yahoo列)"}.get(ticket.get("iv_src"), "")


def leap_iv_over_gate(leap) -> bool:
    """报告层的 IV 门: 真票且档位 D (平值 IV 过 58% 绝对门) = 不用 LEAP 表达。

    C 档不再改写 (2026-09-25): 指数代理回测显示深度实值在 C 档几乎不多付,
    改 spread 封顶、"等回落"错过反弹 —— C 档照出 🟢, 由档位 note 写明做法。"""
    return (bool(leap) and "skip_reason" not in leap
            and (leap.get("iv_gauge") or {}).get("band") == "D")


def leap_band_tag(leap) -> str:
    """🟢 行尾的档位提示: 只有 C 档需要在第一屏就看到做法 (A/B 照常)。"""
    g = (leap or {}).get("iv_gauge") or {}
    if g.get("band") != "C":
        return ""
    if g.get("index"):
        return " · IV C 档: 只做深度实值"
    return f" · IV C 档: 只做深度实值, {'ETF' if g.get('kind') == 'etf' else '个股'}仓位减半"


def stock_ladder(zone, s: dict) -> list[float]:
    """正股分批档位: ① 接货带上沿 ② 下沿 ③ 恐慌档 (下沿再打折) —
    末档留给真正的恐慌价; 间距是否递增取决于区间宽度, render 侧核对."""
    lo, hi = zone
    return [hi, lo, round(lo * (1 - s["ladder_panic_discount"]), 2)]


def call_spread_ticket(cc: ChainCache, spot: float, s: dict,
                       earnings_iso: str | None = None) -> dict:
    """突破后首次回踩的 3-6 个月 call spread (剧本工具切换表):
    买 ~0.60 delta / 卖 ~0.30 delta 同到期.

    财报在 spread_earnings_buffer_days 内不出票 (skip_reason 带 earnings_buffer
    标记, 调用方据此不消耗一次性回踩标记)。"""
    if earnings_iso:
        days = (date.fromisoformat(earnings_iso) - datetime.now(ET).date()).days
        if 0 <= days <= s["spread_earnings_buffer_days"]:
            return {"skip_reason": (
                f"财报 {earnings_iso} 就在 {days} 天后 — 财报前 <="
                f"{s['spread_earnings_buffer_days']} 天不开回踩 spread (净买 vega, "
                "财报后 IV 回落吃亏); 财报后再回踩 20 日线不破会重新提示"),
                "earnings_buffer": True}
    lo, hi = s["spread_dte"]
    exps = [(e, d) for e, d in cc.expiries() if lo <= d <= hi]
    if not exps:
        return {"skip_reason": f"无 {lo}-{hi} DTE 到期日"}
    exp, dte = min(exps, key=lambda x: abs(x[1] - 135))
    ch = cc.chain(exp)
    calls = ch.calls
    if calls is None or calls.empty:
        return {"skip_reason": f"{exp} call 链为空"}
    cutoff = _stale_cutoff()
    T = dte / 365.0
    rows = []
    for _, row in calls.iterrows():
        mid, src = _mark(row, cutoff)
        if mid is None:
            continue
        strike = float(row["strike"])
        # mid 优先 (2026-09-28, research/yahoo_iv_bias.py): ~135 天 call 上 Yahoo 列
        # 比 mid 反解系统性高 +2.8 点 (222 张全部 > 1 点), 与 LEAP 同向; CSP 的
        # 短期限 put 只差 -0.4 点、delta 几乎不变, 那边维持 contract_iv
        iv, iv_src = mid_first_iv(row, mid, spot, T, is_call=True)
        if iv is None:
            continue
        rows.append({"strike": strike, "mid": mid, "src": src, "iv": iv,
                     "iv_src": "last" if (iv_src == "mid" and src == "last") else iv_src,
                     "delta": bs_delta(spot, strike, T, RATE, iv, True),
                     "oi": _oi(row)})
    if len(rows) < 2:
        return {"skip_reason": f"{exp} 可用报价不足"}
    long_leg = min(rows, key=lambda c: abs(c["delta"] - s["spread_long_delta"]))
    shorts = [c for c in rows if c["strike"] > long_leg["strike"]]
    if not shorts:
        return {"skip_reason": "长腿上方无行权价"}
    short_leg = min(shorts, key=lambda c: abs(c["delta"] - s["spread_short_delta"]))
    debit = long_leg["mid"] - short_leg["mid"]
    width = short_leg["strike"] - long_leg["strike"]
    if debit <= 0 or width <= 0:
        return {"skip_reason": "价差腿报价异常 (debit <= 0)"}
    stale = "last" in (long_leg["src"], short_leg["src"])
    stale_hint = "有腿无盘口按旧成交价估算, " if stale else ""
    # 旧成交价 mark 会把 debit 顶到甚至超过宽度 — 数学上必亏/赔率失真, 不出票
    if debit >= width:
        return {"skip_reason": (f"净支出 {debit:.2f} >= 宽度 {width:g}, "
                                f"最大盈利为负 — {stale_hint}报价失真")}
    rr = (width - debit) / debit
    if rr < s["spread_min_reward_risk"]:
        return {"skip_reason": (
            f"赔率 {rr:.2f}:1 < {s['spread_min_reward_risk']:g}:1 — "
            f"{stale_hint}报价可疑, 下单前实查盘口再手动构造")}
    notes = []
    if abs(long_leg["delta"] - s["spread_long_delta"]) > 0.10 \
            or abs(short_leg["delta"] - s["spread_short_delta"]) > 0.10:
        notes.append(
            f"腿 delta {long_leg['delta']:.2f}/{short_leg['delta']:.2f} 偏离目标 "
            f"{s['spread_long_delta']:.2f}/{s['spread_short_delta']:.2f} — "
            "链稀疏, 结构已变形, 下单前自查")
    if min(long_leg["oi"], short_leg["oi"]) < s["csp_min_oi"]:
        notes.append(f"OI {long_leg['oi']}/{short_leg['oi']} < "
                     f"{s['csp_min_oi']} — 流动性弱, 挂 mid 磨")
    return {
        "exp": exp, "dte": dte,
        "long_strike": long_leg["strike"], "long_mid": long_leg["mid"],
        "long_delta": long_leg["delta"], "long_oi": long_leg["oi"],
        "short_strike": short_leg["strike"], "short_mid": short_leg["mid"],
        "short_delta": short_leg["delta"], "short_oi": short_leg["oi"],
        "debit": debit, "width": width, "max_profit": width - debit,
        "reward_risk": rr,
        "breakeven": long_leg["strike"] + debit,
        "notes": notes,
        "src": "last" if stale else "live",
    }


def next_earnings(tk) -> str | None:
    """Next earnings date as ISO string; '' = fetched fine, none upcoming;
    None = lookup FAILED — callers must warn, not treat as no-earnings.
    yfinance swallows HTTP errors and hands back calendar == {}, so an
    empty/non-dict calendar counts as failed (ETFs legitimately 404 — the
    caller downgrades None to '' for kind etf/index).

    "今天"必须是 ET 日历日, 不是本机的 — 布里斯班机器上跑 close 扫描
    (15:45 ET = 本地次日 05:45/06:45) 时 date.today() 已经是 ET+1,
    会把**当天 AMC 财报**当过去过滤掉: earnings_iso 变成下季/空,
    csp_ticket 的"short 不跨财报"剔除失效, 在财报公布前几小时放行
    跨财报的 CSP 票 (五轮评审; 全文件唯一一处非 ET 时钟)。UTC 主机上
    扫描窗内两个日历日恰好相等, 所以 droplet 上潜伏未爆。"""
    try:
        cal = tk.calendar
        if not isinstance(cal, dict) or not cal:
            return None
        dates = cal.get("Earnings Date")
        today_et = datetime.now(ET).date()
        future = [d for d in dates or [] if d >= today_et]
        return min(future).isoformat() if future else ""
    except Exception:
        return None


# --------------------------------------------------------------------------
# Per-ticker analysis
# --------------------------------------------------------------------------

def technical_snapshot(hist: pd.DataFrame, s: dict) -> dict | None:
    """Levels + signals from daily OHLCV (today's bar may be partial).

    新上市标的降级模式: 25-60 根日线时价格/20日线/量比/价值区照算,
    右侧确认自动关闭 (confirmation 内部的长度门各自兜底 — had_pullback
    需要 61 根, 不满足时 confirmed 恒为 False)。<25 根才整体放弃。"""
    hist = hist.dropna(subset=["Close"])
    if len(hist) < 25:
        return None
    close, high, low, vol = hist["Close"], hist["High"], hist["Low"], hist["Volume"]
    last = float(close.iloc[-1])
    prev = float(close.iloc[-2])
    sma20 = float(close.rolling(20).mean().iloc[-1])
    sma200 = float(close.rolling(200).mean().iloc[-1]) if len(close) >= 200 else None
    vol20 = float(vol.rolling(20).mean().shift(1).iloc[-1])
    vol_ratio = float(vol.iloc[-1]) / vol20 if vol20 > 0 else 0.0
    sig = confirmation(close, high, low, vol_ratio, s["volume_surge"])
    hi52 = float(close.iloc[-252:].max())
    low_today = float(low.iloc[-1])
    return {
        "bars": len(hist),
        # 最后一根**有效**日线的日期 (dropna 之后取, NaN 行不会冒充"今天的
        # 价") — 与期权链的 lastTradeDate 比对即可直接证明日线陈旧
        "as_of": str(hist.index[-1].date()),
        # 当日下探过20日线但收盘守住 — 回踩提示的原料
        "touched_20dma": low_today <= sma20 <= last,
        "low_today": low_today,
        "close": last, "prev_close": prev,
        "change_pct": (last / prev - 1) * 100,
        "gap_pct": (float(hist["Open"].iloc[-1]) / prev - 1) * 100,
        "sma20": sma20, "sma200": sma200,
        "vs_sma20_pct": (last / sma20 - 1) * 100,
        "vs_sma200_pct": (last / sma200 - 1) * 100 if sma200 else None,
        "vol_ratio": vol_ratio,
        "from_52w_high_pct": (last / hi52 - 1) * 100,
        "signals": sig,
        "rv30": yang_zhang(hist) if len(hist) >= 40 else None,
        # 3/6/12 个月成交量分布 (POC/价值区/厚区); 算不出来是 None, 不影响别的
        "vp": volprofile.profiles(hist),
    }


# --------------------------------------------------------------------------
# 风险灯: 三个最简单的"大跌概率变高了"信号, 用来减仓 / 降杠杆, 不是买卖点
# --------------------------------------------------------------------------
# 口径 (三个仓库一致: watchlist-scanner / ibkr-portfolio / tickerwing):
#   回撤灯 收盘距 252 日最高收盘跌了 ≥ 15%
#   趋势灯 收盘 < 200 日均线
#   大盘灯 VIX > 25 或 VIX/VIX3M ≥ 1 (倒挂) — 全市场同一盏
#   亮 0 盏 = 正常, 1 盏 = 留意, ≥ 2 盏 = 降敞口
# 回测 (2026-12-06, watchlist 22 只 2012-2026 日线, 7.1 万个交易日): 之后 20 个交易日
# 盘中最低跌超 10% 的概率 — 0 盏 14% / 1 盏 23% / 2 盏 29% / 3 盏 37%;
# 各灯单独 (按各标的自己最差 10% 的 20 日回撤算) 是不亮时的 1.9 / 1.6 / 1.6 倍。
# 但 20 日平均收益并不更低 (0 盏 +1.8%, 3 盏 +3.6%): 灯亮 = 尾部变肥, 不是方向,
# 所以对应的动作是降杠杆 / 卖 put 走远一点, 不是清仓或做空。都是跌了之后才亮, 不是预警。
RISK_DD52_PCT = -15.0
RISK_VIX = 25.0
RISK_VIX_RATIO = 1.0
RISK_LEVELS = {0: ("normal", "正常"), 1: ("watch", "留意"), 2: ("reduce", "降敞口")}


def market_risk_light(regime: dict | None) -> bool | None:
    """大盘灯: VIX > 25 或 VIX/VIX3M ≥ 1。regime 取不到 = None (不算亮也不算灭)。"""
    if not regime:
        return None
    vix, ratio = regime.get("vix"), regime.get("ratio")
    if not _finite_num(vix) or not _finite_num(ratio):
        return None
    return vix > RISK_VIX or ratio >= RISK_VIX_RATIO


def risk_lights(tech: dict | None, regime: dict | None) -> dict | None:
    """-> {"dd52", "below200", "market": bool | None, "count", "level", "label"}。
    None 的灯 = 数据不够 (上市不满 200 日没有 200 日线) 不计数; tech 为空返回 None。"""
    if not tech:
        return None
    dd = tech.get("from_52w_high_pct")
    v200 = tech.get("vs_sma200_pct")
    lights = {
        "dd52": (dd <= RISK_DD52_PCT) if _finite_num(dd) else None,
        "below200": (v200 < 0) if _finite_num(v200) else None,
        "market": market_risk_light(regime),
    }
    n = sum(1 for v in lights.values() if v)
    key, label = RISK_LEVELS[min(n, 2)]
    return {**lights, "count": n, "level": key, "label": label}


RISK_NAMES = (("dd52", "回撤"), ("below200", "趋势"), ("market", "大盘"))


def risk_cell(risk: dict | None) -> str:
    """概览表的一格: 等级 + 亮着的灯名, 如 "**降敞口** 回撤+趋势"; 取不到的灯
    写 "缺X" (不计数)。不用 ●○: 邮件字体里两个圆点大小差很多, 读不出哪盏亮。"""
    if not risk:
        return "—"
    lit = "+".join(n for k, n in RISK_NAMES if risk[k])
    miss = "/".join(n for k, n in RISK_NAMES if risk[k] is None)
    label = f"**{risk['label']}**" if risk["level"] == "reduce" else risk["label"]
    return " ".join(x for x in (label, lit, miss and f"(缺{miss})") if x)


def analyze_ticker(sym: str, cfg: dict, hist: pd.DataFrame | None,
                   prev_state: dict, regime: dict, s: dict, mode: str,
                   fetch_options: bool) -> dict:
    r = {"symbol": sym, "cfg": cfg, "state": "NO_DATA", "notes": [],
         "tech": None, "earnings": "", "iv30": None, "self_ivp": None,
         "csp": None, "leap": None, "spread": None, "ladder": None,
         "rr25": None, "risk": None, "error": None}
    try:
        tech = technical_snapshot(hist, s) if hist is not None else None
        if tech is None:
            r["error"] = "insufficient price history"
            return r
        r["tech"] = tech
        r["risk"] = risk_lights(tech, regime)
        zone = cfg["value_zone"]
        # 拆股 = zone 一夜作废: auto_adjust 后价格自洽而手工 zone 还是
        # 旧股本口径, strike<=上沿失去束缚力 — 置 zone_invalid 并按无
        # zone 分析 (状态机/CSP/ladder/watch 全部停用)。作废是**粘性**的:
        # 首次检出写进 state (zone_split, 键上 sig), 事件滑出 split_after
        # 的检测窗也不复活 — 只有重锚 (区间数值或 zone_asof 变 → sig 变)
        # 才解除; 否则无 zone_asof 的标的在 30 日 fallback 窗过后旧 zone
        # 会带着失束的硬 cap 静默复活
        cur_sig = zone_sig(zone, cfg.get("zone_asof"))
        prev_split = prev_state.get("zone_split")
        if zone is not None and prev_split \
                and prev_split.get("sig") == cur_sig:
            r["zone_invalid"] = prev_split["info"]
            r["zone_split"] = prev_split
            r["notes"].append(f"⛔ {prev_split['info']} — value_zone 仍处"
                              "作废状态, 重锚 zone (并更新 zone_asof) 后恢复")
            zone = None
        else:
            if (zone is not None and mode == "close"
                    and not split_history_covers(
                        hist, cfg.get("zone_asof"))):
                # 不作废 (旧 zone 未必错), 但别让"没报拆股"读成"确认没拆股"
                r["notes"].append(
                    f"拆股检测只覆盖到 {hist.index[0].date()} (日线窗 1 年), "
                    f"zone_asof {cfg['zone_asof']} 更早 — 这段空窗里的拆股"
                    "查不到, 复核 zone 时一并确认")
            split = split_after(hist, cfg.get("zone_asof")) \
                if zone is not None else None
            if split:
                sd, ratio = split
                info = (f"拆股 {ratio:g}:1 @ {sd}" if ratio >= 1
                        else f"合股 1:{1 / ratio:g} @ {sd}")
                r["zone_invalid"] = info
                r["zone_split"] = {"sig": cur_sig, "info": info}
                r["notes"].append(
                    f"⛔ {info} — value_zone 按旧股本写的, 已作废: "
                    "行权价<=上沿的硬门失去束缚力, CSP/分批档/左侧状态"
                    "全部停用, 重锚 zone (并更新 zone_asof) 后恢复")
                zone = None
        # 没有历史 (新加的票第一次扫) 就是没有: 算状态时当 UPTREND 起步, 但
        # 写出去的是 None — 不然读结果的手机动态会报一条没发生过的
        # "趋势上方 → 回调中"
        prev = prev_state.get("state")
        state, notes = next_state(
            prev or "UPTREND", close=tech["close"], sma20=tech["sma20"],
            confirmed=tech["signals"]["confirmed"], zone=zone,
            near_pct=s["near_zone_pct"])
        r["state"], r["prev_state"] = state, prev
        r["notes"].extend(notes)
        if tech["bars"] < 61:
            r["notes"].append(
                f"数据仅 {tech['bars']} 个交易日 (Yahoo 起点晚/新上市) — "
                "右侧确认需 61 根日线, 当前只看价格/20日线/价值区")
        if zone is not None:
            r["zone_dist_pct"] = (tech["close"] / zone[1] - 1) * 100
        # 与 next_state/_finish_csp 的下沿判定同一口径 — note 给人读,
        # 这个旗标给 action_block 等渲染路由用
        r["below_floor"] = zone is not None and tech["close"] < zone[0]
        # zone 生命周期监控 — 放在 fetch_options 返回之前: --no-options
        # 的非 manual 收盘跑也要携带 watch, 否则持久化循环会把它抹掉
        # (与 leap_pending 同一个坑, 见 next_persisted_state docstring)。
        # notes 只在 close 出 (open 报告不渲染 notes, 且计数以收盘为准)
        r["zone_watch"], zw_notes = zone_watch_update(
            prev_state.get("zone_watch"), close=tech["close"], zone=zone,
            zone_asof=cfg.get("zone_asof"),
            today_iso=datetime.now(ET).date().isoformat(), s=s,
            ref_hint=zone_ref_from_hist(hist, zone, cfg.get("zone_asof")))
        if mode == "close":
            r["notes"].extend(zw_notes)

        if not fetch_options:
            return r

        cc = ChainCache(sym)
        # 日线陈旧 = 本标的的价格/状态/票据全部建立在过期价格上 → 硬拦
        # (⏸), 不是提示。判据见 daily_bar_stale 的 docstring
        stale_msg = daily_bar_stale(cc, tech["as_of"]) \
            if cfg["options"] else None
        if stale_msg:
            # 硬拦只在"本来就要出票"时才看得见 — 而多数标的当天并不出票,
            # 那时陈旧会完全静默, 而概览表照样印着过期的收盘价和据此判定
            # 的右侧状态。陈旧本身就是结论, 必须无条件出声
            r["stale_data"] = True
            r["notes"].append(f"⛔ {stale_msg}")

        # 首次回踩 (收盘口径, 每轮确认只提示一次): 剧本首选入场/加仓点
        # 倒挂期不提示也不烧一次性标记 (纪律: 阶段1不加右侧仓) — 解除后的
        # 首次回踩才算这轮的"首次"
        retest_seen = retest_gate(
            state, tech["touched_20dma"], bool(prev_state.get("retested")),
            bool(prev_state.get("retest_pending")), regime["stage"])
        if retest_seen and (stale_msg or regime.get("halt_new_longs")):
            r["retest_pending"] = True
            # 呈现被拦的回踩 (⏸ skip_reason) 但不烧一次性 retested 标记 —
            # 恢复后同一轮回踩仍可提示, 不是静默消失
            if cfg["options"]:
                r["spread"] = blocked_ticket(stale_msg,
                                             regime.get("halt_new_longs"))
            else:
                r["notes"].append(
                    "首次回踩20日线不破, 但"
                    + ("日线数据陈旧" if stale_msg else "硬停牌中 (见市场状态 ⛔)")
                    + " — 恢复后再按股价操作")
        elif retest_seen:
            r["retest"] = True
            r["notes"].append("首次回踩20日线不破 — 剧本首选入场/加仓点 "
                              f"({retest_tool(cfg)})")

        # 趋势中段工具切换 (剧本: 趋势确立、**波动收敛**后 -> 2x/PMCC 加仓)
        # 波动收敛门: 环境止损 (VIX持续>25 / 破200日线) 成立时不得建议进场
        vol_contracted = regime["vix"] < s["two_x_vix_max"] and (
            tech["sma200"] is None or tech["close"] > tech["sma200"])
        if state == "TREND" and regime["stage"] == "NORMAL" \
                and vol_contracted and prev_state.get("since"):
            days_in = (datetime.now(ET).date()
                       - date.fromisoformat(prev_state["since"])).days
            if days_in >= s["trend_middle_days"]:
                if regime.get("halt_new_longs"):
                    # PMCC/2x 都是开新多头 — 硬停牌期间不给可执行建议
                    r["notes"].append(
                        f"趋势中段条件已满足 (右侧已 {days_in} 天) 但硬停牌中 "
                        f"(见市场状态 ⛔) — 解除后再切换 {trend_tools(cfg)}")
                else:
                    r["notes"].append(
                        f"趋势中段 (右侧已 {days_in} 天): 剧本工具切换 → {trend_tools(cfg)} "
                        "金字塔加仓 — 绝不摊低成本; 硬止损: 破20日线无条件; "
                        "环境止损: 指数破200日线 / VIX 持续>25 / 倒挂重现即清")

        # 正股分批档位只要 zone, 不依赖期权链 — options=false 的标的也要出
        in_or_near_zone = zone is not None \
            and tech["close"] <= zone[1] * (1 + s["near_zone_pct"] / 100)
        if in_or_near_zone:
            r["ladder"] = stock_ladder(zone, s)

        r["earnings"] = next_earnings(cc.tk)
        if r["earnings"] is None and cfg["kind"] in ("etf", "index"):
            r["earnings"] = ""  # ETF/指数无财报 — 404 是常态不是失败
        # 事件表用 (calendar_events): 同一份 calendar 已缓存, 不多发请求
        r["exdiv"] = calendar_events.next_exdiv(cc.tk, datetime.now(ET).date())
        id_note = identity_mismatch_note(cfg["kind"], r["earnings"])
        if id_note:
            r["notes"].append(id_note)
        if not cfg["options"]:
            return r
        try:
            r["iv30"] = atm_iv30(cc, tech["close"])
            r["iv30_ycol"] = atm_iv30(cc, tech["close"], legacy=True)   # 影子列, 链已缓存
        except Exception as e:
            r["notes"].append(f"iv30 获取失败: {type(e).__name__}")
        # 25Δ RR 倒挂 = 每标的 froth 旗标 — 例外才报告 (正常 skew 沉默);
        # 获取失败也沉默 (纯提示信号, 不值得占报告版面)
        try:
            r["rr25"] = rr25_snapshot(cc, tech["close"], s)
        except Exception:
            pass
        # 期权异动: 陈旧日线时 spot 对不上期权报价, delta 口径失真 — 不算
        # (该标的这天不进基线, 表里也不出行)。获取失败同样沉默, 记原因供日志
        if s["optflow_enabled"] and not stale_msg:
            try:
                r["optflow_summary"] = optflow_summary(cc, tech["close"], s,
                                                       r["iv30"])
            except Exception as e:
                r["optflow_error"] = f"{type(e).__name__}: {e}"
        # 大单只用现价算"距现价"和深度实值: 日线陈旧就换成链自带的现价, 不整个丢掉
        # (丢掉时报告里什么都不写, 会读成"没有大单")
        if s["bigtrade_enabled"]:
            try:
                r["bigtrade_snap"] = bigtrade_snapshot(
                    cc, None if stale_msg else tech["close"], s)
            except Exception as e:
                r["bigtrade_error"] = f"{type(e).__name__}: {e}"
        rr = r["rr25"]
        gap = (rr or {}).get("spot_gap_pct")
        # 日线**不**陈旧 (日期对得上) 却仍有大幅 forward/现货背离 = 持有成本
        # 异常, 最常见的原因是难借券的高借券费 (F = S·e^((r-q-b)T))。这不是
        # 数据问题而是信息: 借券贵 = 做空拥挤, 且卖 put 的净收益会被这块成本
        # 侵蚀。陈旧那条路已经在上面硬拦掉了, 到这里的都是真背离
        if stale_msg is None and gap is not None \
                and abs(gap) >= s["rr_spot_gap_warn"] * 100:
            # 前缀是 attach_shortside 找这条的钩子: 拿到 IBKR 费率后在它后面接一行
            r["notes"].append(
                f"{CARRY_NOTE_PREFIX} ~{rr['fwd_spot']:.2f} vs 日线收盘 "
                f"{tech['close']:.2f} ({gap:+.1f}%), 而日线并不陈旧 — 持有成本"
                "异常, 常见于难借券的高借券费: 做空拥挤的信号, 且卖 put 的净"
                "收益会被借券成本侵蚀, 下单前核对券商的借券费率")
        if rr and rr["inverted"]:
            r["notes"].append(
                f"⚠️ 25Δ risk reversal 倒挂 ({rr['exp']}: "
                f"{rr['call_strike']:g}C IV {rr['call_iv'] * 100:.1f}% > "
                f"{rr['put_strike']:g}P IV {rr['put_iv'] * 100:.1f}%, "
                f"RR {rr['rr']:+.1f} pts, 跨 forward 散布 "
                f"{rr.get('rr_dispersion', 0):.1f}) — 上涨追逐挤压 (2021 meme 形态): "
                "CSP 对下行风险结构性少收钱 (行权价放更远或跳过); "
                "OTM/ATM LEAP 在付倒挂税, 只用 deep ITM/正股; "
                "covered call/PMCC 短腿溢价异常肥 — 只 covered 不裸卖")

        stage = regime["stage"]
        # CSP = 在愿意接货的价位卖 put — 没设价值区就没有接货价, 不出票
        # (剧本 ORCL 教训: 不想接货的 put 本来就不该卖)。与状态标签解耦:
        # 价格在/近价值区就出, 趋势上方也一样 — 接货限价单与趋势方向无关。
        want_csp = csp_window_open(zone, in_or_near_zone, stage)
        # zone_invalid (拆股作废) 时 zone 局部变量也是 None — 但"设好
        # value_zone"的提示对已设区间的标的字面为假, 且与 ⛔ 重锚指令
        # 矛盾, 两条"未设价值区"提示都要让位给 ⛔ 行
        if zone is None and stage.startswith("STAGE1") \
                and not r.get("zone_invalid"):
            r["notes"].append("倒挂期但未设价值区 — 剧本: 不想接货的 put 不该卖; "
                              "在 watchlist.toml 设好 value_zone 才出 CSP 票")
        if stage == "STAGE2_WINDOW":
            if want_csp and not in_or_near_zone:
                r["notes"].append(
                    "阶段2解除窗口 (方向占优、权利金厚, 回撤风险与平时相当): "
                    "价格虽在接货带上方仍试出 CSP 常规档, "
                    "行权价仍卡接货带上沿, 年化不过线自然拦")
            elif zone is None and not r.get("zone_invalid"):
                r["notes"].append(
                    "阶段2解除窗口 (方向占优、权利金厚) "
                    "但未设价值区 — 设好 value_zone 才出 CSP 票")

        fresh_confirm = state == "CONFIRMED" and prev not in ("CONFIRMED", "TREND")
        if stage == "STAGE2_WINDOW":
            # 阶段2: 倒挂解除 + 价格确认二选一 (收上20日线 / 不再新低, 无量能
            # 条件) → LEAP。历史典型序列是价格先确认、倒挂后解除, 所以不能
            # 依赖 CONFIRMED 的一次性转换 — 以 episode 结束日为 key, 每个
            # 解除窗口重挂一次。
            ep_end = str(regime["last_episode"]["end"].date())
            price_ok = tech["close"] > tech["sma20"] \
                or tech["signals"]["no_new_low"]
            # dedup key 在下方真票发出后才烧 (见 stage2_leap_gate docstring):
            # halt/陈旧/票据级临时 skip 都不烧, 否则约束解除后整个 episode
            # 的 LEAP 补发窗静默丢失
            want_leap = stage2_leap_gate(
                price_ok, prev_state.get("leap_window"), ep_end)
            if want_leap and not (stale_msg or regime.get("halt_new_longs")):
                r["notes"].append("阶段2解除窗口 — buy the relief: 价格条件"
                                  "(收上20日线/不再新低 二选一)已满足; 工具: "
                                  "deep ITM LEAP / risk reversal (卖put融资买call)")
        else:
            # fresh_confirm 是一次性转换, 硬停牌那天会被 state.json 无条件
            # 消耗 — leap_pending 把被拦的确认带到 halt 解除后补发
            want_leap = stage == "NORMAL" and normal_leap_gate(
                fresh_confirm, bool(prev_state.get("leap_pending")), state)
        if fresh_confirm and stage.startswith("STAGE1"):
            r["notes"].append("右侧信号出现但倒挂未解除 — 剧本: 倒挂持续期间不加右侧仓, 等阶段2")
        vvix_now = (regime.get("vvix") or {}).get("value")
        if want_leap and vvix_now is not None and vvix_now >= s["vvix_halt"]:
            r["notes"].append(
                f"VVIX {vvix_now:.0f} >= {s['vvix_halt']:g} — vega 贵: LEAP "
                "只要 deep ITM 低外在档 (票内过滤器已管), 或等 VVIX 回落; "
                "<90 才是囤凸性的窗口")

        # 倒挂门控矩阵的硬门: 拦截以 skip_reason 呈现, 原因随票可见 —
        # 不是静默消失 (被拦的票在报告里显示 ⏸ + 原因)。regime_halt 标记
        # 让 action_block 把全市场硬停牌合并成一行, 免得每票重复长文
        if want_csp:
            if stale_msg or regime.get("halt_csp"):
                r["csp"] = blocked_ticket(stale_msg, regime.get("halt_csp"))
            else:
                r["csp"] = csp_ticket(cc, tech["close"], r["iv30"],
                                      r["earnings"], stage, zone, s)
        elif (s["csp_zone_far"] and zone is not None and not in_or_near_zone
              and stage == "NORMAL" and not (stale_msg or regime.get("halt_csp"))):
            # 区内远档: 机会型, 不达标/被拦都静默 (见 csp_zone_far_ticket)
            r["csp"] = csp_zone_far_ticket(cc, tech["close"], r["earnings"], zone, s)
        if want_leap:
            if stale_msg or regime.get("halt_new_longs"):
                r["leap"] = blocked_ticket(stale_msg,
                                           regime.get("halt_new_longs"))
                if stage == "NORMAL":
                    r["leap_pending"] = True
            else:
                r["leap"] = leap_ticket(cc, tech["close"], cfg,
                                        r["earnings"], s)
                # 只有**真票**才算消耗 pending — 财报缓冲期内/无可用合约都
                # 是临时约束, 清掉标记就等于约束解除后不再补发, 与"显式消耗"
                # 的生命周期自相矛盾 (三轮评审)。仍由"状态离开 CONFIRMED/
                # TREND"兜底失效, 不会无限挂着
                emitted = "skip_reason" not in r["leap"]
                r["leap_emitted"] = emitted
                if emitted:
                    # IV 档位只给真票算 (多一次 10 年日线请求)。C/D 档仍然
                    # 算"已发" —— 票照出、由报告改写成 spread 提示, 和原来
                    # 自建 IVP>60 的处理一致, 不影响 pending/窗口的生命周期
                    attach_leap_iv_band(r["leap"], cc, tech["close"], s,
                                        index=cfg["kind"] == "index",
                                        as_of=tech["as_of"], kind=cfg["kind"])
                if emitted and stage == "STAGE2_WINDOW":
                    # 真票已发 — 现在才烧每窗口一次的 dedup key。ep_end
                    # 只在 STAGE2 分支里绑定, 由 stage 判断护住
                    r["leap_window"] = ep_end
                # leap_emitted=False 只保住**已存在**的标记, 不会新建一个 —
                # 首次 NORMAL 确认当天就撞上财报缓冲/暂无合约时, 一次性的
                # fresh_confirm 会被 state.json 消耗掉而没有任何补发标记,
                # 约束解除后再也发不出来 (四轮评审)
                if not emitted and stage == "NORMAL":
                    r["leap_pending"] = True
        if r.get("retest"):  # STAGE1 已在回踩检测处拦掉
            r["spread"] = call_spread_ticket(cc, tech["close"], s, r["earnings"])
            if r["spread"].get("earnings_buffer"):
                r["retest_deferred"] = True     # 财报缓冲: 不消耗一次性回踩标记
            if "skip_reason" not in r["spread"]:
                # 剧本工具切换表: 止损放回踩低点下方
                r["spread"]["retest_low"] = tech["low_today"]
        # RR 倒挂时给已出的票追加短提示 (完整解释在上面的 notes 行)
        if rr and rr["inverted"]:
            if r["csp"] and "skip_reason" not in r["csp"]:
                r["csp"]["notes"].append(
                    "call skew 倒挂中 — 本票对下行风险结构性少收钱: "
                    "宁可行权价更远/仓位更小, 或跳过这轮")
            if r["leap"] and "skip_reason" not in r["leap"]:
                r["leap"]["notes"].append(
                    "call skew 倒挂中 — 核对外在价值占比, 只要 deep ITM 档 "
                    "(OTM/ATM 在付倒挂税)")
    except Exception as e:
        r["error"] = f"{type(e).__name__}: {e}"
    return r


# --------------------------------------------------------------------------
# IV history (self-built percentile — moomoo IVP stays authoritative)
# --------------------------------------------------------------------------

def load_iv_history() -> pd.DataFrame:
    if IV_HISTORY.exists():
        return pd.read_csv(IV_HISTORY)
    return pd.DataFrame(columns=["date", "symbol", "iv30", "rv30", "iv_src", "iv30_ycol"])


def append_iv_history(results: list[dict], scan_date: str) -> pd.DataFrame:
    df = load_iv_history()
    rows = []
    for r in results:
        # iv30 的 ATM 档位是按 tech["close"] 选的 — 陈旧价选出的档位和据此
        # 算的 IV 一样不可信, 不能进自建 IVP 的历史样本 (四轮评审)
        if r["iv30"] is None or r.get("stale_data"):
            continue
        dup = ((df["date"] == scan_date) & (df["symbol"] == r["symbol"])).any()
        if not dup:
            rv = r["tech"]["rv30"] if r["tech"] else None
            rows.append({"date": scan_date, "symbol": r["symbol"],
                         "iv30": round(r["iv30"], 4),
                         "rv30": round(rv, 4) if rv else None,
                         "iv_src": IV30_METHOD,
                         "iv30_ycol": (round(r["iv30_ycol"], 4)
                                       if r.get("iv30_ycol") else None)})
    if rows:
        df = pd.concat([df, pd.DataFrame(rows)], ignore_index=True)
        DATA.mkdir(exist_ok=True)
        df.to_csv(IV_HISTORY, index=False)
    return df


def self_ivp(df: pd.DataFrame, symbol: str, iv30: float) -> float | None:
    """自建 30 天 IVP: 只拿与当前算法同版本 (IV30_METHOD) 的历史行排位, 满 60 条才出。"""
    same = df["iv_src"] == IV30_METHOD if "iv_src" in df else pd.Series(False, index=df.index)
    hist = df[(df["symbol"] == symbol) & df["iv30"].notna() & same]["iv30"]
    if len(hist) < 60:
        return None
    return float((hist < iv30).mean() * 100)


# --------------------------------------------------------------------------
# Reports
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# 内部人公开市场买入 (insider.py) — 只做提示, 不进状态机/门控/票据
# --------------------------------------------------------------------------

def _close_lookup(hist):
    """交易日 -> 当天 (或之前最近一个交易日) 的收盘价, 给 insider 校验价格
    单位用。没有日线 = 一律 None —— 宁可不比价值区, 也不能拿 TSM 的台股
    普通股价去比 ADR 的接货带。"""
    if hist is None or hist.empty:
        return lambda d: None
    close = hist["Close"].dropna()
    tz = getattr(close.index, "tz", None)

    def at(d: str):
        ts = pd.Timestamp(d)
        if tz is not None:
            ts = ts.tz_localize(tz)
        sub = close[close.index <= ts]
        return float(sub.iloc[-1]) if len(sub) else None
    return at


def sec_client():
    """内部人与 8-K 共用一个 SEC 客户端 (同一份 submissions 只拉一次)。
    没配 SEC_EMAIL = None, 两个模块各自降级成"未启用"。"""
    email = insider.sec_email()
    return insider.SecClient(email) if email else None


def attach_insider(results, tickers, hist, today: date, client=None) -> dict:
    """给每个个股结果挂上 r["insider"] (ETF/指数 = None), 返回运行概况.

    整段包在 try 里: 内部人数据是附加信息, 它自己出 bug 也只能降级成
    报告里一行 ⚠️, 不能拖垮扫描。"""
    stocks = [r["symbol"] for r in results
              if tickers[r["symbol"]]["kind"] == "stock"]
    try:
        meta = insider.run(
            stocks, today, data_dir=DATA,
            ref_closes={s_: _close_lookup(hist.get(s_)) for s_ in stocks},
            client=client)
    except Exception as e:      # noqa: BLE001
        meta = {"enabled": True, "reason": None, "requests": 0,
                "by_symbol": {s_: {"error": f"内部人模块异常: "
                                            f"{type(e).__name__}: {e}"}
                              for s_ in stocks}}
    for r in results:
        r["insider"] = meta["by_symbol"].get(r["symbol"])
    return meta


def usd_short(v) -> str:
    """$25.1万 / $5,530万 / $1.55亿 —— 报告是中文, 金额按万/亿读得快。"""
    if v is None:
        return "—"
    if v >= 1e8:
        return f"${v / 1e8:.2f}亿"
    if v >= 1e4:
        w = v / 1e4
        return f"${w:,.1f}万" if w < 100 else f"${w:,.0f}万"
    return f"${v:,.0f}"


def _live_zone(r):
    """作废的 zone 不能拿来给内部人买入定位 (同概览表的处理)。"""
    return None if r.get("zone_invalid") else (r.get("cfg") or {}).get("value_zone")


def _ratio_hint(alt) -> str:
    """换算提示。已知 ADR 比例 (TSM 1 ADR = 5 股) 按比例折 ADR, 再给成交日
    ADR 的实际溢价; 不知道比例就只给"约美股收盘的几倍", 不硬凑整数 ——
    TSM 价格比约 1/6 (ADR 溢价), 四舍五入会折错。"""
    px, ratio, n = alt.get("avg_price"), alt.get("ratio"), alt.get("adr_shares")
    if n and px:
        out = f"1 ADR = {n} 股, ×{n} ≈ {px * n:.2f}"
        if ratio:
            out += f" (成交日 ADR 溢价约 {1 / (ratio * n) - 1:+.0%})"
        return out
    return f"约成交日美股收盘的 {ratio:.2f} 倍" if ratio else ""


def _local_text(loc) -> str:
    if not loc:
        return ""
    cur, lo, hi = loc
    fmt = (lambda v: f"{v:,.0f}") if hi >= 100 else (lambda v: f"{v:,.2f}")
    return f"原币 {cur}{fmt(lo)}" + (f"-{fmt(hi)}" if hi - lo > 0.005 else "")


def insider_alt_text(alt) -> str:
    """单位不同的成交: 原始成交价 + 原币价 + 换算提示, 不进均价、不比价值区。"""
    rng = f" ({alt['lo']:.2f}-{alt['hi']:.2f})" if alt["hi"] - alt["lo"] > 0.005 else ""
    sec = f" {alt['security']}" if alt.get("security") else ""
    bits = [f"另 {alt['n']} 笔{sec} 成交价 ${alt['avg_price']:.2f}{rng}"]
    for extra in (_local_text(alt.get("local")),
                  _ratio_hint(alt)):
        if extra:
            bits.append(extra)
    return ", ".join(bits) + " — 单位不同, 未计入均价"


def insider_event_line(sym: str, e: dict, zone) -> str:
    """一份新申报 = 一行。"""
    when = (e["date_hi"][5:] if e["date_lo"] == e["date_hi"]
            else f"{e['date_lo'][5:]}~{e['date_hi'][5:]}")
    px = f" @{e['avg_price']:.2f}" if e["avg_price"] else ""
    via = ""
    if e["indirect"]:
        via = f" (间接: {e['nature']})" if e["nature"] else " (间接持有)"
    line = (f"- 🆕 **{sym}** 内部人买入: {e['owner']} ({e['role']}) "
            f"{e['shares']:,.0f} 股{px} ≈ {usd_short(e['value'])}{via} · "
            f"成交 {when} · 申报 {e['filed'][5:]}")
    if e["plan"]:
        line += " · 10b5-1 计划内"
    if e["avg_price"] and zone is not None:
        if e["units_ok"] is True:
            line += (f" · 价值区 {zone[0]:g}-{zone[1]:g}: "
                     f"{zone_position(e['avg_price'], zone)}")
        elif e["units_ok"] is False:
            line += " · 成交价与美股报价单位不同 (如台股普通股 vs ADR), 不对比价值区"
            alt = e.get("alt")
            if alt:
                extra = [x for x in (_local_text(alt.get("local")),
                                     _ratio_hint(alt)) if x]
                if extra:
                    line += " (" + ", ".join(extra) + ")"
        else:
            line += " · 查不到成交日收盘价, 无法确认价格单位, 不对比价值区"
    return line


def insider_digest_line(sym: str, s: dict, zone) -> str:
    """近 180 天汇总 = 一行。"""
    parts = [f"{s['n_buyers']} 人 {s['n']} 笔 {usd_short(s['value'])}"]
    if s["avg_price"]:
        rng = (f" ({s['lo']:.2f}-{s['hi']:.2f})"
               if s["lo"] is not None and s["hi"] - s["lo"] > 0.005 else "")
        avg = f"均价 {s['avg_price']:.2f}{rng}"
        if zone is not None:
            avg += (f", 价值区 {zone[0]:g}-{zone[1]:g}: "
                    f"{zone_position(s['avg_price'], zone)}")
        parts.append(avg)
        if s["units_mismatch"]:
            parts.append(insider_alt_text(s["alt"]) if s.get("alt")
                         else "部分成交单位不同, 未计入均价")
        if s["units_unknown"]:
            parts.append("部分成交查不到当天收盘价, 未计入均价")
    elif s["units_mismatch"] and not s["units_unknown"]:
        parts.append(insider_alt_text(s["alt"]).replace("另 ", "", 1)
                     if s.get("alt") else "成交价与美股报价单位不同, 不算均价")
    elif s["units_unknown"] and not s["units_mismatch"]:
        parts.append("查不到成交日收盘价, 不算均价")
    elif s["units_mismatch"]:
        parts.append("成交价单位不同或查不到当天收盘价, 不算均价")
    last = s["last"]
    parts.append(f"最近 {last['date_hi'][5:]} {last['owner']} ({last['role']}) "
                 f"{usd_short(last['value'])}")
    if s["cluster"]:
        parts.append("30 天内多人买入")
    return f"- **{sym}** " + " · ".join(parts)


def insider_status_lines(results, meta) -> list[str]:
    """取数失败 / 不完整 / 未启用 —— 失败不等于没有买入, 必须写出来。"""
    if meta is None:
        return []
    if not meta.get("enabled"):
        return [f"- ⚠️ 内部人数据未启用 ({meta.get('reason')})"]
    failed: dict[str, list[str]] = {}
    partial = []
    for r in results:
        info = r.get("insider") or {}
        if info.get("error"):
            failed.setdefault(info["error"], []).append(r["symbol"])
        elif info.get("missing") or info.get("partial_history"):
            partial.append(r["symbol"])
    lines = [f"- ⚠️ 内部人数据获取失败: {', '.join(syms)} — {why}; "
             "不等于没有买入, 下次扫描重试" for why, syms in failed.items()]
    if partial:
        lines.append(f"- ⚠️ 内部人数据不完整: {', '.join(partial)} — "
                     "有申报本次没拉到, 下次扫描补齐")
    return lines


def insider_new_lines(results) -> list[str]:
    out = []
    for r in results:
        for e in (r.get("insider") or {}).get("new", []):
            out.append(insider_event_line(r["symbol"], e, _live_zone(r)))
    return out


def insider_block(results, meta) -> list[str]:
    """尾盘报告的内部人段: 新申报 → 各标的 180 天汇总 → 失败/不完整。
    meta=None (--no-insider) 整段不出。"""
    if meta is None:
        return []
    lines = [f"## 内部人买入 (公开市场, 近 {insider.WINDOW_DAYS} 天)", ""]
    news = insider_new_lines(results)
    summ = [(r, (r.get("insider") or {}).get("summary")) for r in results]
    summ = sorted([(r, s_) for r, s_ in summ if s_], key=lambda x: -x[1]["value"])
    digest = [insider_digest_line(r["symbol"], s_, _live_zone(r)) for r, s_ in summ]
    status = insider_status_lines(results, meta)
    lines += news + digest + status
    if not (news or digest or status):
        lines.append("- 无")
    lines += ["",
              f"> 只统计公开市场买入 (Form 4 代码 P), 单笔或同一人同一周合计 "
              f"≥{usd_short(insider.FLOOR_USD)}, 已剔除员工购股计划和私募/认购; 卖出不统计。"
              "🆕 = 上次扫描以来的新申报。只做参考, 不影响任何信号和票据。",
              ""]
    return lines


# --------------------------------------------------------------------------
# 非业绩 8-K 重大事件 (filings8k.py) — 只做提示, 不进状态机/门控/票据
# --------------------------------------------------------------------------

def attach_8k(results, tickers, today: date, client=None, prices=None) -> dict:
    """给每个个股结果挂上 r["8k"] (ETF/指数 = None), 返回运行概况.

    近 7 天有 🔴 的标的在 notes 里加一句"开仓前先读原文" —— 尾盘报告的
    详情段会带上它 (2026-11-16 用户拍板: 只提示, 不暂停开仓)。整段包在
    try 里, 同 attach_insider。"""
    stocks = [r["symbol"] for r in results
              if tickers[r["symbol"]]["kind"] == "stock"]
    try:
        meta = filings8k.run(
            stocks, today, data_dir=DATA, client=client,
            mutes={s_: list(tickers[s_].get("mute_8k") or ()) for s_ in stocks},
            # 增发占总股本: 封面只给金额 (ATM 上限) 时按现价折股
            prices={**(prices or {}),
                    **{r["symbol"]: r["tech"]["close"] for r in results
                       if (r.get("tech") or {}).get("close")}})
    except Exception as e:      # noqa: BLE001
        meta = {"enabled": True, "reason": None, "requests": 0,
                "by_symbol": {s_: {"error": f"8-K 模块异常: "
                                            f"{type(e).__name__}: {e}"}
                              for s_ in stocks}}
    for r in results:
        info = meta["by_symbol"].get(r["symbol"])
        r["8k"] = info
        urgent = [e for e in (info or {}).get("events", []) if e["tier"] == "urgent"]
        if urgent and isinstance(r.get("notes"), list):
            e = urgent[0]
            what = "、".join(n for _i, n, lv in e["labels"] if lv == "urgent")
            r["notes"].append(f"🔴 近 {filings8k.WINDOW_DAYS} 天有重大 8-K: {what} "
                              f"(申报 {e['filed'][5:]}) — 新开 CSP/LEAP 前先读原文")
    return meta


def last_closes(hist) -> dict[str, float]:
    """日线最后一个有效收盘价 (晚间检查没有 tech 快照, 增发折股用)。"""
    out = {}
    for s_, h in (hist or {}).items():
        try:
            c = h["Close"].dropna()
            if len(c):
                out[s_] = float(c.iloc[-1])
        except (KeyError, TypeError, AttributeError):
            continue
    return out


def k8_status_lines(results, meta) -> list[str]:
    """取数失败 / 正文没拉全 / 外国发行人 —— 失败不等于没有 8-K。"""
    if meta is None:
        return []
    if not meta.get("enabled"):
        return [f"- ⚠️ 8-K 数据未启用 ({meta.get('reason')})"]
    failed: dict[str, list[str]] = {}
    partial, foreign, partial13 = [], [], []
    for r in results:
        info = r.get("8k") or {}
        if info.get("error"):
            failed.setdefault(info["error"], []).append(r["symbol"])
        elif info.get("foreign"):
            foreign.append(r["symbol"])
        elif info.get("missing"):
            partial.append(r["symbol"])
        # 13D 单独报 (外国发行人也可能有 13D)
        if not info.get("error") and info.get("missing_13d"):
            partial13.append(r["symbol"])
    lines = [f"- ⚠️ 8-K 数据获取失败: {', '.join(syms)} — {why}; "
             "不等于没有申报, 下次扫描重试" for why, syms in failed.items()]
    if partial:
        lines.append(f"- ⚠️ 8-K 正文 / 招股书封面没拉全: {', '.join(partial)} — 照列, "
                     "下次扫描补齐 (5.02 没法判断是否 CEO/CFO 离任; 424B 分不出发股还是发债)")
    if partial13:
        lines.append(f"- ⚠️ 13D 原文没拉全: {', '.join(partial13)} — 先按 ⚪ 列, 下次扫描补齐")
    if foreign:
        lines.append(f"- {', '.join(foreign)}: 外国发行人交 6-K (没有条目编号), "
                     "8-K 部分不在覆盖范围 (424B 增发照看)")
    return lines


def k8_event_lines(results, only_new: bool = False,
                   tiers=("urgent", "important", "headline")) -> list[str]:
    """按级别 (🔴 → 🟠 → ⚪)、再按申报日新到旧。"""
    rows = []
    for r in results:
        info = r.get("8k") or {}
        new = {e["acc"] for e in info.get("new", [])}
        for e in info.get("events", []):
            if e["tier"] not in tiers or (only_new and e["acc"] not in new):
                continue
            rows.append((filings8k.TIER_ORDER[e["tier"]], e["filed"], r["symbol"],
                         e, e["acc"] in new))
    rows.sort(key=lambda x: (x[0], [-ord(c) for c in x[1]]))
    return [filings8k.event_line(sym, e, is_new) for _t, _f, sym, e, is_new in rows]


def k8_fulltext_lines(results, client, today: date) -> list[str]:
    """快查 / 晚间邮件里新的 🔴 / 🟠 8-K 的全文 + 翻译 (fulltext.py)。附加信息: 自己出 bug
    也只降级成一行 ⚠️, 不能拦住提醒。"""
    items = [(r["symbol"], e) for r in results for e in (r.get("8k") or {}).get("new", [])]
    items.sort(key=lambda x: filings8k.TIER_ORDER[x[1]["tier"]])
    try:
        return fulltext.block(items, client, DATA, today)
    except Exception as e:      # noqa: BLE001
        return [f"- ⚠️ 8-K 全文模块异常: {type(e).__name__}: {e}", ""]


K8_TITLE = "重大事件 8-K / 增发 / 13D"
K8_FOOTER = ("> 🔴 紧急 (破产/减值/退市/换审计/财报不可依赖/控制权变更/CEO·CFO 离任) · "
             "🟠 重要 (重大协议/并购/新增债务/未登记增发/重组/高管董事变动; 增发、ATM 新额度、"
             "可转换优先股/可转债, 含 7.01/8.01 里的融资公告) · "
             "⚪ 其他事项与 Reg FD 只列正文第一句; 发债、ATM 修订/续展、转售登记、储架注册"
             "只列不发信。业绩 8-K (2.02)、投票结果 (5.07) 不列。"
             "13D = 持股 5% 以上的非被动大股东: 减持/清仓/10b5-1 卖出计划/增持/新进/Item 4 表态 🟠, "
             "捐赠/股份转换/基金实物分配 ⚪; 公司自己申报持有别家的不列。"
             "🆕 = 上次扫描以来的新申报。只做参考, 不影响任何信号和票据。")


def k8_block(results, meta) -> list[str]:
    """开盘/尾盘报告的 8-K / 增发段。meta=None (--no-8k) 整段不出。"""
    if meta is None:
        return []
    lines = [f"## {K8_TITLE} (近 {filings8k.WINDOW_DAYS} 天)", ""]
    body = k8_event_lines(results) + k8_status_lines(results, meta)
    lines += body or ["- 无"]
    lines += ["", K8_FOOTER, ""]
    return lines


# --------------------------------------------------------------------------
# 分析师预期修正 (revisions.py) — 只做提示, 不进状态机/门控/票据
# --------------------------------------------------------------------------

def attach_revisions(results, tickers, workers: int = 4) -> dict:
    """给每个个股结果挂上 r["revisions"] (ETF/指数 = None, 不查), 返回
    {"by_symbol": ...}。整段包在 try 里, 同 attach_insider: 附加信息自己出
    bug 也只能降级成报告里一行 ⚠️, 不能拖垮扫描。"""
    stocks = [r["symbol"] for r in results
              if tickers[r["symbol"]]["kind"] == "stock"]
    try:
        meta = revisions.run(stocks, workers=workers)
    except Exception as e:      # noqa: BLE001
        meta = {"by_symbol": {s_: {"error": f"修正模块异常: "
                                            f"{type(e).__name__}: {e}"}
                              for s_ in stocks}}
    for r in results:
        r["revisions"] = meta["by_symbol"].get(r["symbol"])
    return meta


def revisions_block(results, meta, today: date | None = None) -> list[str]:
    """开盘/尾盘报告的修正段。meta=None (--no-revisions) 整段不出。"""
    if meta is None:
        return []
    today = today or datetime.now(ET).date()
    stale = revisions.status_warning(DATA / revisions.STATUS_NAME, today)
    # 下次财报日: 修正扎堆在财报后, 读家数要知道它在财报周期的哪一段。
    # 收盘 --no-options 不拉财报日 (analyze_ticker 在期权链之前返回), 那时不写
    return revisions.report_block([(r["symbol"], r.get("revisions")) for r in results],
                                  {r["symbol"]: r.get("earnings") for r in results},
                                  [stale] if stale else None)


def snapshot_revisions(meta, d: str) -> None:
    """定时尾盘扫描把当天的修正存一行 (雅虎没有历史, 这是以后回测的唯一
    来源)。写不进去只告警 —— 少一天快照不值得让扫描失败。"""
    try:
        n = revisions.append_snapshot(
            revisions.snapshot_rows(meta["by_symbol"], d),
            DATA / revisions.SNAPSHOT_NAME)
    except Exception as e:      # noqa: BLE001
        print(f"  revisions: 快照写入失败 ({type(e).__name__}: {e})",
              file=sys.stderr)
        return
    if n:
        print(f"  revisions: +{n} 行快照 -> {revisions.SNAPSHOT_NAME}")


def snapshot_universe(meta, tickers, d: str, workers: int = 2) -> None:
    """定时尾盘扫描的最后一步: 扩展股票池 (标普 100) 里 watchlist 之外的个股也存
    一行快照, 只进 csv 不进报告。放在报告和邮件之后, 85 个额外请求不拖慢报告;
    并发压到 2, 少惹 Yahoo 限流。watchlist 个股前面已经取过, 失败的也不在这里重试
    (同一天再撞一次没意义)。结果记进状态文件, 缺口由下一份报告出 ⚠️。"""
    extra = [s_ for s_ in revisions.load_universe(BASE / revisions.UNIVERSE_NAME)
             if s_ not in meta["by_symbol"] and s_ not in tickers]
    if not extra:
        return
    status = DATA / revisions.STATUS_NAME
    try:
        res = revisions.run(extra, workers=workers)["by_symbol"]
        n = revisions.append_snapshot(revisions.snapshot_rows(res, d),
                                      DATA / revisions.SNAPSHOT_NAME)
        revisions.write_status(status, d, extra, res)
        fallback = sum(1 for v in res.values() if v.get("src") == "yf")
        print(f"  revisions: 扩展快照 +{n} 行 "
              f"({sum(1 for v in res.values() if v.get('data'))}/{len(extra)} 只"
              + (f", 退回公开接口 {fallback}" if fallback else "") + ")")
    except Exception as e:      # noqa: BLE001
        why = f"{type(e).__name__}: {e}"
        print(f"  revisions: 扩展快照失败 ({why})", file=sys.stderr)
        try:
            revisions.write_status(status, d, extra, {}, crash=why)
        except OSError:
            pass


# --------------------------------------------------------------------------
# 空头面 (shortside.py) — FINRA 空头股数 + IBKR 借券费, 只做提示, 不进状态机/门控/票据
# --------------------------------------------------------------------------

# analyze_ticker 的"持有成本异常"提示以此开头; attach_shortside 按它找到那一条,
# 在后面接上 IBKR 的实际借券费 (那条提示原本只能说"下单前核对券商的借券费率")
CARRY_NOTE_PREFIX = "期权 forward 反解现货"


def attach_shortside(results, s: dict, today: date) -> dict:
    """给每个结果挂上 r["shortside"] = {"borrow", "si"}; 难借券的在详情里加一行 ⚠️,
    "持有成本异常"那条后面接一行实际费率 (按 r["rr25"] 的背离方向和期限核对借券能解释
    多少); 返回 meta (报告段用)。取数整段包在 try
    里, 同 attach_insider: 附加信息自己出 bug 也只能降级成报告里一行 ⚠️。"""
    syms = [r["symbol"] for r in results]
    try:
        meta = shortside.run(syms, today, timeout=s["short_timeout_s"])
    except Exception as e:      # noqa: BLE001
        why = f"空头面模块异常: {type(e).__name__}: {e}"
        meta = {"by_symbol": {s_: {"borrow": None, "si": None} for s_ in syms},
                "borrow_asof": None, "si_date": None,
                "errors": {"borrow": why, "si": why}}
    meta["settings"] = s
    for r in results:
        info = meta["by_symbol"].get(r["symbol"]) or {"borrow": None, "si": None}
        r["shortside"] = info
        notes = r.setdefault("notes", [])
        if "borrow" not in meta["errors"]:
            carry = [i for i, n in enumerate(notes) if n.startswith(CARRY_NOTE_PREFIX)]
            if carry:
                rr = r.get("rr25") or {}
                notes.insert(carry[0] + 1, shortside.carry_line(
                    info["borrow"], rr.get("spot_gap_pct"), rr.get("dte")))
        why = shortside.borrow_flag(info["borrow"], s)
        if why:
            notes.append(shortside.borrow_note(info["borrow"], why))
    return meta


def shortside_block(results, meta, today: date | None = None) -> list[str]:
    """开盘/尾盘报告的空头面段。meta=None (--no-shortside) 整段不出。"""
    if meta is None:
        return []
    items = [(r["symbol"], (r.get("cfg") or {}).get("kind", "stock"), r.get("shortside"))
             for r in results]
    notes = {r["symbol"]: (r.get("cfg") or {}).get("short_note") for r in results}
    return shortside.report_block(items, meta, meta["settings"],
                                  today or datetime.now(ET).date(), notes)


def snapshot_shortside(meta, d: str) -> None:
    """定时尾盘扫描把当天的借券费存一行 (IBKR 只给当下、没有历史; FINRA 有历史
    不用存)。写不进去只告警 —— 少一天快照不值得让扫描失败。"""
    if meta is None or "borrow" in meta["errors"]:
        return
    try:
        n = shortside.append_snapshot(
            shortside.snapshot_rows(meta["by_symbol"], d, meta.get("borrow_asof")),
            DATA / shortside.SNAPSHOT_NAME)
    except Exception as e:      # noqa: BLE001
        print(f"  shortside: 快照写入失败 ({type(e).__name__}: {e})", file=sys.stderr)
        return
    if n:
        print(f"  shortside: +{n} 行借券快照 -> {shortside.SNAPSHOT_NAME}")


# --------------------------------------------------------------------------
# BTC 财库 mNAV (mnav.py) — 只做提示, 不进状态机/门控/票据
# --------------------------------------------------------------------------

def attach_mnav(settings: dict, results, today: date) -> dict | None:
    """[mnav.*] 配了才跑 -> mnav.run 的 meta (含 cfgs); 没配 = None (整段不出)。
    标的恰好也在 watchlist 里时, 今天的股价用扫描器自己的收盘 (网站的是延迟的);
    陈旧日线不用 —— 只看 stale_data 不够: 开盘 / --no-options 扫描不跑 daily_bar_stale,
    批量日线缺今天那根时昨天的收盘会被当成今天的价, 所以还要日线最后一根就是今天
    (PR #28 评审在 attach_btcratio 上指出的同一个问题)。整段包在 try 里, 同
    attach_insider / attach_revisions: 附加信息自己出 bug 也只能降级成报告里一行 ⚠️。"""
    cfgs = settings.get("mnav") or {}
    if not cfgs:
        return None
    live = {r["symbol"]: r["tech"]["close"] for r in results
            if r["symbol"] in cfgs and r.get("tech") and not r.get("stale_data")
            and r["tech"].get("as_of") == today.isoformat()}
    try:
        return mnav.run(cfgs, cache_path=DATA / mnav.CACHE_NAME, today=today,
                        holidays=NYSE_HOLIDAYS, live_px=live)
    except Exception as e:      # noqa: BLE001
        return {"by_symbol": {s_: {"error": f"mNAV 模块异常: {type(e).__name__}: {e}"}
                              for s_ in cfgs},
                "cfgs": cfgs, "version": None, "timestamp": None, "warnings": [],
                "from_cache": False}


def mnav_block(meta) -> list[str]:
    """开盘/尾盘报告的 mNAV 段。meta=None (--no-mnav / 未配置) 整段不出。"""
    return mnav.report_block(meta)


def snapshot_mnav(meta, d: str) -> None:
    """每天一行 data/mnav_history.csv —— 网站的股本会事后跳变, 留一份"当天看到
    的"读数; 闸同 iv_history / 修正快照: 只有定时尾盘扫描写。"""
    if not meta:
        return
    try:
        n = mnav.append_history(mnav.history_rows(meta, d), DATA / mnav.HISTORY_NAME)
    except Exception as e:      # noqa: BLE001
        print(f"  mnav: 历史写入失败 ({type(e).__name__}: {e})", file=sys.stderr)
        return
    if n:
        print(f"  mnav: +{n} 行 -> {mnav.HISTORY_NAME}")


# --------------------------------------------------------------------------
# BTC 平台股 / BTC 比值 (btcratio.py) — 只做提示, 不进状态机/门控/票据; 只考虑正股与 2x
# --------------------------------------------------------------------------

def attach_btcratio(settings: dict, results, today: date) -> dict | None:
    """[btcratio.*] 配了才跑 -> btcratio.run 的 meta (含 cfgs); 没配 = None (整段不出)。
    标的也在 watchlist 里时, 今天的股价用扫描器自己的收盘 (yfinance 日线的今天那行
    盘中是半根 bar); 陈旧日线不用 —— 只看 stale_data 不够: options = false 的标的 (COIN)
    和开盘 / --no-options 扫描不跑 daily_bar_stale, 批量日线缺今天那根时昨天的收盘会被当成
    今天的价, 还盖掉比值模块自己下到的今天的价, 所以还要日线最后一根就是今天 (PR #28
    评审)。整段包在 try 里, 同 attach_mnav。"""
    cfgs = settings.get("btcratio") or {}
    if not cfgs:
        return None
    live = {r["symbol"]: r["tech"]["close"] for r in results
            if r["symbol"] in cfgs and r.get("tech") and not r.get("stale_data")
            and r["tech"].get("as_of") == today.isoformat()}
    try:
        return btcratio.run(cfgs, cache_dir=DATA, today=today, live_px=live)
    except Exception as e:      # noqa: BLE001
        return {"by_symbol": {s_: {"error": f"比值模块异常: {type(e).__name__}: {e}"}
                              for s_ in cfgs},
                "cfgs": cfgs, "warnings": [], "from_cache": False, "fetched": None}


def btcratio_block(meta) -> list[str]:
    """开盘/尾盘报告的比值段。meta=None (--no-btcratio / 未配置) 整段不出。"""
    return btcratio.report_block(meta)


def snapshot_btcratio(meta, d: str) -> None:
    """每天一行 data/btcratio_history.csv; 闸同 mnav_history: 只有定时尾盘扫描写。"""
    if not meta:
        return
    try:
        n = btcratio.append_history(btcratio.history_rows(meta, d), DATA / btcratio.HISTORY_NAME)
    except Exception as e:      # noqa: BLE001
        print(f"  btcratio: 历史写入失败 ({type(e).__name__}: {e})", file=sys.stderr)
        return
    if n:
        print(f"  btcratio: +{n} 行 -> {btcratio.HISTORY_NAME}")


def zone_invalid_for(cfg: dict, hist, prev_state: dict | None) -> str | None:
    """晚间检查用的 zone 作废判定 —— 与 analyze_ticker 同一口径 (state 里
    的粘性作废 + zone_asof 之后的拆股), 只读不写: 晚间不推进任何状态。"""
    zone = cfg.get("value_zone")
    if zone is None:
        return None
    prev_split = (prev_state or {}).get("zone_split")
    if prev_split and prev_split.get("sig") == zone_sig(zone, cfg.get("zone_asof")):
        return prev_split["info"]
    split = split_after(hist, cfg.get("zone_asof"))
    if split:
        sd, ratio = split
        return (f"拆股 {ratio:g}:1 @ {sd}" if ratio >= 1
                else f"合股 1:{1 / ratio:g} @ {sd}")
    return None


def render_insider_evening(results, meta, now_et, k8_meta=None, full=()) -> str:
    """晚间邮件: 只在有新内部人买入或新的 🔴/🟠 8-K / 增发时才发 —— 正文就是这些
    新申报 (+ 买入那几只的 180 天汇总)。只有内部人的晚上, 版式与加 8-K 前一样。"""
    d = now_et.strftime("%Y-%m-%d")
    k8_new = (k8_event_lines(results, only_new=True, tiers=("urgent", "important"))
              if k8_meta is not None and k8_has_alert(results) else [])
    ins_new = insider_new_lines(results)
    if k8_new and not ins_new:
        lines = [f"# {K8_TITLE} — {d} 晚间 ({now_et:%H:%M} ET)", ""]
        lines += k8_new + k8_status_lines(results, k8_meta)
        lines += ["", *full, K8_FOOTER]
        return "\n".join(lines)
    if k8_new:
        lines = [f"# 晚间 SEC 申报 — {d} ({now_et:%H:%M} ET)", "",
                 "## 内部人买入", ""]
    else:
        lines = [f"# 内部人买入 — {d} 晚间 ({now_et:%H:%M} ET)", ""]
    lines += ins_new
    lines += insider_status_lines(results, meta)
    digest = [insider_digest_line(r["symbol"], r["insider"]["summary"], _live_zone(r))
              for r in results
              if (r.get("insider") or {}).get("new") and r["insider"].get("summary")]
    if digest:
        lines += ["", f"## 这几只近 {insider.WINDOW_DAYS} 天的汇总", ""] + digest
    lines += ["",
              f"> SEC 每天美东 22:00 停止收件, 以上是今天新收到的公开市场买入 "
              f"(单笔或同一人同一周合计 ≥{usd_short(insider.FLOOR_USD)}, 已剔除员工"
              "购股计划和私募/认购)。明早开盘报告不再重复。只做参考, 不影响任何信号和票据。"]
    if k8_new:
        lines += ["", f"## {K8_TITLE}", ""] + k8_new + k8_status_lines(results, k8_meta)
        lines += ["", *full, K8_FOOTER]
    return "\n".join(lines)


def k8_has_alert(results) -> bool:
    return any(filings8k.has_alert(r.get("8k")) for r in results)


# 邮件主题里的紧急标记 (2026-11-29): 推送不另接 Telegram/ntfy, 就用邮件 —— 手机 Gmail
# 只对带这个词的邮件发通知 (过滤规则 subject:"watchlist ALERT")。必须是独立的英文
# 单词: Gmail 搜索忽略标点, "[watchlist!]" 和 "[watchlist]" 分不开; emoji 也匹配不稳
ALERT_WORD = "ALERT"


def alert_subject(subject: str) -> str:
    """"[watchlist] …" -> "[watchlist] ALERT …"。"""
    return subject.replace("[watchlist] ", f"[watchlist] {ALERT_WORD} ", 1)


def report_alert_reasons(results, regime: dict, k8_meta=None,
                         stops: bool = True) -> list[str]:
    """开盘/尾盘报告要不要带 ALERT: 右侧止损 (只看尾盘 —— 止损以收盘为准)、VIX/VIX3M
    当天穿过 1.0 (倒挂开始/解除)、尾盘按现价收盘 CTA 大幅减仓 (PROJ_ALERT_SYMBOLS 里的指数, 现为空)、新的 🔴 8-K 或增发 🟠 (盘前受理的只有开盘报告能
    第一时间接上)。普通日子 = []。"""
    out = []
    stops = [r["symbol"] for r in results if stops and _has_stop(r)]
    if stops:
        out.append(f"⚠️止损 {', '.join(stops)}")
    if regime.get("crossed_up"):
        out.append("VIX 倒挂开始")
    if regime.get("crossed_down"):
        out.append("VIX 倒挂解除")
    out += cta_state.alert_reasons(regime.get("cta"))   # 只有尾盘有推算
    if k8_meta is not None:
        hits = k8_alert_hits(results)
        for key, label in ((("8-K", "urgent"), "8-K🔴"), (("增发", "important"), "增发🟠"),
                           (("13D", "important"), "13D🟠")):
            if key in hits:
                out.append(f"{label} {', '.join(hits[key])}")
    return out


def _sec_kind(e: dict) -> str:
    """晚间邮件主题里的分类: 424B / S-3 和升级成融资公告的 8-K 记"增发", 其余记
    "8-K" (同一份 8-K 里还有 🔴 条目的照记 8-K🔴)。"""
    if e.get("src") == "13d":
        return "13D"
    if e.get("src") == "offering" or (e.get("fin") and e["tier"] != "urgent"):
        return "增发"
    return "8-K"


def k8_alert_hits(results) -> dict[tuple[str, str], list[str]]:
    """新的 🔴/🟠 -> {("8-K" / "增发", 级别): [标的]}, 按主题里的顺序排。"""
    hits: dict[tuple[str, str], list[str]] = {}
    for r in results:
        for e in (r.get("8k") or {}).get("new", []):
            if e["tier"] in ("urgent", "important"):
                syms = hits.setdefault((_sec_kind(e), e["tier"]), [])
                if r["symbol"] not in syms:
                    syms.append(r["symbol"])
    order = [("8-K", "urgent"), ("8-K", "important"), ("增发", "important"),
             ("13D", "important")]
    return {k: hits[k] for k in order if k in hits}


def run_insider_check(args, now_et: datetime) -> int:
    """--mode insider: 晚间只查内部人买入, 有新买入才写报告、发邮件.

    比次日开盘报告早约 11 小时 (布里斯班中午), 赶在盘前。没有新买入 = SKIP,
    不发信; 取数失败也只进日志 —— 次日开盘报告会照常重试并写出失败。

    "已报过"只在邮件**发送成功之后**才记: 发信失败时这几条留给次日开盘报告
    再报一次 (补发只管 open/close, 晚间报告靠这条兜底)。手工 --force /
    --tickers 不记, 理由同扫描。"""
    if not args.force and (now_et.weekday() >= 5
                           or not in_window(now_et, INSIDER_WINDOW)):
        print(f"outside insider window ({now_et:%a %H:%M} ET) — skip")
        return SKIP
    manual = args.force or bool(args.tickers)
    d = now_et.strftime("%Y-%m-%d")
    settings, tickers = load_config()
    if args.tickers:
        keep = {t.strip().upper() for t in args.tickers.split(",")}
        tickers = {k: v for k, v in tickers.items() if k in keep}
    stocks = [s_ for s_, c in tickers.items() if c["kind"] == "stock"]
    hist = batch_history(stocks) if stocks else {}
    state = load_state()
    results = []
    for s_ in stocks:
        r = {"symbol": s_, "cfg": tickers[s_]}
        why = zone_invalid_for(tickers[s_], hist.get(s_), state.get(s_))
        if why:
            r["zone_invalid"] = why
        results.append(r)

    client = sec_client()
    meta = attach_insider(results, tickers, hist, now_et.date(), client=client)
    print(f"insider {d} {now_et:%H:%M} ET — {len(stocks)} tickers, "
          f"{meta.get('requests', 0)} SEC 请求"
          + ("" if meta.get("enabled") else f" (未启用: {meta.get('reason')})"))
    # 8-K 与内部人共用这次的 submissions —— 只多出几份正文请求
    k8_meta = None
    if not getattr(args, "no_8k", False):   # 测试里手搓的 Namespace 没这个键
        k8_meta = attach_8k(results, tickers, now_et.date(), client=client,
                            prices=last_closes(hist))
        print(f"8-K: {k8_meta.get('requests', 0)} SEC 请求"
              + ("" if k8_meta.get("enabled") else f" (未启用: {k8_meta.get('reason')})"))
    hits = [r["symbol"] for r in results if (r.get("insider") or {}).get("new")]
    k8_hits = k8_alert_hits(results)
    if not hits and not k8_hits:
        for line in insider_status_lines(results, meta) + k8_status_lines(results, k8_meta):
            print(line)
        print("no new insider buys / 8-K / offering alerts — skip")
        return SKIP

    report_path = REPORTS / f"{d}-insider{'-manual' if manual else ''}.md"
    full = k8_fulltext_lines(results, client, now_et.date()) if k8_hits else []
    report = render_insider_evening(results, meta, now_et, k8_meta, full)
    REPORTS.mkdir(exist_ok=True)
    report_path.write_text(report + "\n", encoding="utf-8")
    print(render_insider_evening(results, meta, now_et, k8_meta))   # 日志里不打全文, 同快查
    print(f"\nREPORT {report_path}")
    if not args.email:
        return 0            # 没发信就不算报过, 明早开盘报告照常报
    if k8_hits:
        parts = ([f"内部人买入 {', '.join(hits)}"] if hits else []) + [
            f"{kind}{filings8k.TIER_MARK[lv]} {', '.join(syms)}"
            for (kind, lv), syms in k8_hits.items()]
        subject = f"[watchlist] {d} 晚间 SEC — " + " · ".join(parts)
    else:
        subject = f"[watchlist] {d} 内部人买入 — {', '.join(hits)}"
    subject += " manual" if manual else ""
    # 只有 8-K🟠 (如董事变动) 的晚上照发, 但不带 ALERT —— 手机不响
    if hits or ("8-K", "urgent") in k8_hits or ("增发", "important") in k8_hits \
            or ("13D", "important") in k8_hits:
        subject = alert_subject(subject)
    try:
        send_email_report(report_path, subject)
        _sent_marker(report_path).write_text(now_et.isoformat(), encoding="utf-8")
        print(f"email sent to {os.environ.get('SCAN_EMAIL_TO')}")
    except Exception as e:
        print(f"EMAIL FAILED: {e} — 未记已报过, 明早开盘报告会再报",
              file=sys.stderr)
        return 1
    if not manual:
        try:
            insider.mark_seen(meta, now_et.date(), DATA)
        except OSError as e:
            print(f"  insider: 记录已报过失败 ({e}) — 明早会重报", file=sys.stderr)
        # 只记邮件里报过的 🔴/🟠; ⚪ 没进邮件, 留给明早开盘报告带 🆕 出
        if k8_meta is not None and k8_hits:
            try:
                filings8k.mark_seen(_only_alerts(k8_meta), now_et.date(), DATA)
            except OSError as e:
                print(f"  8-K: 记录已报过失败 ({e}) — 明早会重报", file=sys.stderr)
    return 0


# 会让邮件主题带 ALERT 的那几类 (同 report_alert_reasons / run_insider_check)
FAST_ALERT_KEYS = (("8-K", "urgent"), ("增发", "important"), ("13D", "important"))


def _is_fast_alert(e: dict) -> bool:
    return (_sec_kind(e), e["tier"]) in FAST_ALERT_KEYS


def _is_fast_item(e: dict) -> bool:
    """快查发信的范围: 🔴 和全部 🟠 (2026-12-10 用户: 红橙都及时发)。主题带不带
    ALERT 另看 FAST_ALERT_KEYS —— 只有 🟠 8-K (董事变动、信贷协议…) 的那封不响。"""
    return e["tier"] in ("urgent", "important")


def _keep_new(k8_meta: dict, keep) -> dict:
    """k8_meta 的浅拷贝, 每只的 new 只留 keep(e) 为真的 (events 不动)。"""
    return {**k8_meta, "by_symbol": {
        s_: ({**info, "new": [e for e in info.get("new", []) if keep(e)]}
             if isinstance(info, dict) else info)
        for s_, info in (k8_meta.get("by_symbol") or {}).items()}}


def run_sec_fast(args, now_et: datetime) -> int:
    """--mode sec-fast: 盘后 16:10-21:59 / 盘前 04:00-09:29 ET 每 15 分钟查一次 SEC,
    有新的 🔴 / 🟠 就发信; 主题带 ALERT (手机会响) 的只有 🔴 8-K、🟠 增发、🟠 13D,
    只有 🟠 8-K 的那封不带 (同晚间检查)。

    只查 8-K / 增发 / 13D, 不查内部人 (Form 4 等 22:15 晚间检查一次看齐)。发信成功后
    只把邮件里报过的记"已报过", 22:15 晚间检查和开盘报告就不再重复; ⚪ 照旧留给开盘
    报告。没有新的 = SKIP 静默; 取数失败
    也只进日志 (下一个 15 分钟、晚间检查都会重试)。"""
    if not args.force:
        if now_et.weekday() >= 5 or not any(in_window(now_et, w) for w in SEC_FAST_WINDOWS):
            print(f"outside sec-fast windows ({now_et:%a %H:%M} ET) — skip")
            return SKIP
    if getattr(args, "no_8k", False):
        print("sec-fast with --no-8k — nothing to do")
        return SKIP
    manual = args.force or bool(args.tickers)
    d = now_et.strftime("%Y-%m-%d")
    when = "盘后" if now_et.hour >= 12 else "盘前"
    settings, tickers = load_config()
    if args.tickers:
        keep = {t.strip().upper() for t in args.tickers.split(",")}
        tickers = {k: v for k, v in tickers.items() if k in keep}
    stocks = [s_ for s_, c in tickers.items() if c["kind"] == "stock"]
    results = [{"symbol": s_, "cfg": tickers[s_]} for s_ in stocks]
    client = sec_client()
    # 先不拉日线 (每 15 分钟一次, 能省则省); 只有新的 🟠 增发要按现价折股时再拉一次,
    # 正文/封面都已进缓存, 第二遍只多一次 submissions
    k8_meta = attach_8k(results, tickers, now_et.date(), client=client)
    if ("增发", "important") in k8_alert_hits(results):
        hist = batch_history(stocks) if stocks else {}
        k8_meta = attach_8k(results, tickers, now_et.date(), client=client,
                            prices=last_closes(hist))
    print(f"sec-fast {d} {now_et:%H:%M} ET — {len(stocks)} tickers, "
          f"{k8_meta.get('requests', 0)} SEC 请求"
          + ("" if k8_meta.get("enabled") else f" (未启用: {k8_meta.get('reason')})"))
    alert_meta = _keep_new(k8_meta, _is_fast_item)
    for r in results:
        r["8k"] = alert_meta["by_symbol"].get(r["symbol"])
    hits = k8_alert_hits(results)
    if not hits:
        for line in k8_status_lines(results, k8_meta):
            print(line)
        print("no new 🔴 / 🟠 — skip")
        return SKIP

    lines = [f"# {K8_TITLE} — {d} {when} ({now_et:%H:%M} ET)", ""]
    lines += k8_event_lines(results, only_new=True, tiers=("urgent", "important"))
    lines += k8_status_lines(results, k8_meta)
    full = k8_fulltext_lines(results, client, now_et.date())
    foot = [f"> {when}快查: 每 15 分钟一次, 报新的 🔴 / 🟠 (⚪ 留给开盘报告)。"
              "这里报过的晚间检查和开盘报告不再重复。", K8_FOOTER]
    report_path = REPORTS / f"{d}-sec-{now_et:%H%M}{'-manual' if manual else ''}.md"
    REPORTS.mkdir(exist_ok=True)
    report_path.write_text("\n".join(lines + [""] + full + foot) + "\n", encoding="utf-8")
    # 日志里不打全文: 发信失败时告警只带日志最后 50 行, 全文会把 EMAIL FAILED 挤掉
    print("\n".join(lines + [""] + foot))
    print(f"\nREPORT {report_path}")
    if not args.email:
        return 0
    parts = [f"{kind}{filings8k.TIER_MARK[lv]} {', '.join(syms)}"
             for (kind, lv), syms in hits.items()]
    subject = (f"[watchlist] {d} {when} SEC — " + " · ".join(parts)
               + (" manual" if manual else ""))
    # 只有 🟠 8-K 的那封不带 ALERT —— 手机不响 (同晚间检查)
    if any(k in hits for k in FAST_ALERT_KEYS):
        subject = alert_subject(subject)
    try:
        send_email_report(report_path, subject)
        _sent_marker(report_path).write_text(now_et.isoformat(), encoding="utf-8")
        print(f"email sent to {os.environ.get('SCAN_EMAIL_TO')}")
    except Exception as e:
        print(f"EMAIL FAILED: {e} — 未记已报过, 下一次快查 / 晚间检查会再报",
              file=sys.stderr)
        return 1
    if not manual:
        try:
            filings8k.mark_seen(alert_meta, now_et.date(), DATA)
        except OSError as e:
            print(f"  8-K: 记录已报过失败 ({e}) — 会再报一次", file=sys.stderr)
    return 0


def _only_alerts(k8_meta: dict) -> dict:
    """k8_meta 里每只的 new 只留 🔴/🟠 (晚间邮件只报了这些)。"""
    return {"by_symbol": {
        s_: {**info, "new": [e for e in info.get("new", [])
                             if e["tier"] in ("urgent", "important")]}
        for s_, info in k8_meta.get("by_symbol", {}).items()}}


def fmt(x, spec=".2f", suffix=""):
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "—"
    return f"{x:{spec}}{suffix}"


# 概览表/详情段排序: 可操作的在上, 观望垫底 (止损提示额外置顶)
STATE_ORDER = {"CONFIRMED": 0, "LEFT_ZONE": 1, "NEAR_ZONE": 2, "TREND": 3,
               "PULLBACK": 4, "UPTREND": 5, "NO_DATA": 6}


def _has_stop(r) -> bool:
    return any("止损触发" in n for n in r["notes"])


def by_actionability(results: list[dict]) -> list[dict]:
    return sorted(results, key=lambda r: (0 if _has_stop(r) else 1,
                                          STATE_ORDER.get(r["state"], 9)))


def action_label(r: dict) -> str:
    """概览表"操作"列的短词 — 细节永远在下方票据里, 这里只指路."""
    if r["error"] or r["tech"] is None:
        return "—"
    if _has_stop(r):
        return "⚠️止损"
    leap, csp = r["leap"], r["csp"]
    if leap and "skip_reason" not in leap:
        return "IV过门·不用LEAP" if leap_iv_over_gate(leap) else "LEAP票👇"
    if leap and "skip_reason" in leap:
        return "等财报后" if "财报" in leap["skip_reason"] else "LEAP被拦"
    if any("等阶段2" in n for n in r["notes"]):
        return "等阶段2"
    if csp and "skip_reason" not in csp:
        return "区内CSP👇" if csp.get("zone_far") else "CSP票👇"
    if csp and "skip_reason" in csp:
        return "CSP被拦"
    spread = r.get("spread")
    if spread and "skip_reason" not in spread:
        return "spread票👇"
    if r.get("retest"):
        return "回踩中👀"
    if r.get("zone_invalid"):
        # 必须排在纯状态标签之前: 拆股不清右侧状态, 右侧持仓 (TREND) 撞上
        # 拆股时原来会显示"持有·跟20日线", 操作列一个字不提区间已作废
        # (PR #11 评审)。止损/真票等更高优先级的标签仍在其上
        return "拆股·重锚区间"  # zone 已作废, 左侧工具停用直到重锚
    state = r["state"]
    if state == "TREND":
        return "持有·跟20日线"
    if state == "CONFIRMED":
        return "确认·看下文"
    if r.get("ladder") and not csp:
        return "分批档👇"  # 无期权链但在接货带内 — 正股分批是唯一工具
    zone = r["cfg"]["value_zone"]
    if zone is not None and r["tech"]["close"] > zone[1]:
        return "等回落入区"  # 设了接货带, 现价还在上方 — 等价格回来
    if state in ("LEFT_ZONE", "NEAR_ZONE", "PULLBACK") and zone is None:
        return "设区间"  # 设了才解锁左侧工具 (CSP 票 / 正股分批档)
    return "别追·等回调"  # 趋势里无入场事件: 空仓不追高, 持有继续拿


def _regime_halted(ticket) -> bool:
    return bool(ticket) and "skip_reason" in ticket and ticket.get("regime_halt")


def ticket_skip_line(label: str, ticket: dict) -> str:
    """被拦票在明细区的一行。

    全市场硬停牌的 ~150 字理由只在市场状态的 ⛔ 行出现一次 — 明细区按
    标的 x 票种 重复 (10 个标的各有 CSP+LEAP 就是 20 遍) 会把报告淹掉,
    而手机上扫一眼就能看懂正是当初做合并的初衷 (三轮评审)。"""
    if _regime_halted(ticket):
        return f"- {label}: ⏸ 市场门拦下 — 完整理由见市场状态 ⛔ 行"
    return f"- {label}: {ticket['skip_reason']}"


def action_block(results: list[dict]) -> list[str]:
    """报告最顶上的 3-6 行 — 手机上扫一眼就知道今天要不要动手.
    全市场硬停牌 (regime_halt 票) 合并成一行 — 同一段 ~150 字的拦截
    理由不逐票重复, 全文只在市场状态的 ⛔ 行出现一次."""
    lines = ["## 今日动作", ""]
    items: list[tuple[str, str]] = []
    halted: list[str] = []
    stale: list[str] = []
    for r in by_actionability(results):
        sym = r["symbol"]
        if r.get("stale_data"):
            stale.append(sym)
        if _has_stop(r):
            items.append((sym, f"- ⚠️ **{sym}** 右侧止损: 收盘跌破20日线 — "
                               "凸性档减半 / 结构破清仓"))
        # 破下沿的可执行票在第一屏就要带着论点检查, 不能只藏在详情区
        # note 里; CSP/LEAP/spread 同权 — 破自己接货带下沿时开新多头的
        # 论点检查分量不低于卖 put (CONFIRMED+破下沿实测可达: 深跌后
        # 不再新低+突破前20日高即三选二)
        floor_tag = ("⚠️破下沿·先过论点检查 — " if r.get("below_floor") else "")
        floor_tagged = False
        leap, csp = r["leap"], r["csp"]
        if leap and "skip_reason" not in leap:
            if leap_iv_over_gate(leap):
                g = leap["iv_gauge"]
                items.append((sym, f"- 🟡 **{sym}** 右侧确认但平值 IV "
                                   f"{g['atm_iv'] * 100:.0f}% 过绝对门 (IV 档位 D) — "
                                   "不用 LEAP, 改 spread/sell put/正股 (见下)"))
            else:
                items.append((sym, f"- 🟢 **{sym}** LEAP: {floor_tag}BUY {leap['exp']} "
                                   f"{leap['strike']:g}C @ ~{leap['mid']:.2f} "
                                   f"(delta {leap['delta']:.2f}{leap_band_tag(leap)}, 详见下)"))
                floor_tagged = floor_tagged or bool(floor_tag)
        elif _regime_halted(leap):
            if sym not in halted:
                halted.append(sym)
        elif leap:
            items.append((sym, f"- ⏸ **{sym}** LEAP: {leap['skip_reason']}"))
        if csp and "skip_reason" not in csp:
            items.append((sym, f"- 🔵 **{sym}** CSP{'[区内远档]' if csp.get('zone_far') else ''}: "
                               f"{floor_tag}SELL {csp['exp']} "
                               f"{csp['strike']:g}P @ ~{csp['mid']:.2f} "
                               f"(delta {csp['delta']:.2f}, 年化 "
                               f"~{csp['annualized_pct']:.0f}%, 详见下)"))
            floor_tagged = floor_tagged or bool(floor_tag)
        elif _regime_halted(csp):
            if sym not in halted:
                halted.append(sym)
        elif csp:
            items.append((sym, f"- ⏸ **{sym}** CSP: {csp['skip_reason']}"))
        spread = r.get("spread")
        if spread and "skip_reason" not in spread:
            items.append((sym, f"- 🟣 **{sym}** 回踩 spread: {floor_tag}BUY {spread['exp']} "
                               f"{spread['long_strike']:g}C / SELL "
                               f"{spread['short_strike']:g}C 净支出 "
                               f"~{spread['debit']:.2f} (详见下)"))
            floor_tagged = floor_tagged or bool(floor_tag)
        elif _regime_halted(spread):
            if sym not in halted:
                halted.append(sym)
        elif spread:
            items.append((sym, f"- ⏸ **{sym}** 回踩 spread: {spread['skip_reason']}"))
        elif r.get("retest"):
            items.append((sym, f"- 👀 **{sym}** 首次回踩20日线不破 — 剧本首选"
                               "加仓点 (3-6个月 call spread, 手动构造)"))
        if r.get("below_floor") and not floor_tagged:
            # 没有任何带前置的真票 (ladder-only 的 options=false 标的、
            # CSP 被 skip/halt) — 破下沿恰是剧本要求做论点检查的日子,
            # 不能让它落进"其余今日无动作"
            items.append((sym, f"- ⚠️ **{sym}** 已破价值区下沿 — 剧本: 先过"
                               "论点检查; 分批档/被拦票见下, 别按旧接货档继续摊"))
    if stale:
        # 手机上扫一眼的那一屏必须看得到 — 概览表里这些标的的收盘价与
        # 右侧状态都建立在过期日线上
        items.append(("", f"- ⛔ 日线陈旧, 已停出票: {', '.join(stale)} — "
                          "Yahoo 日线与期权链是两个端点, 会不同步; 这些标的"
                          "的收盘价、概览表里的右侧状态判定与全部票据读数"
                          "都建立在过期价格上, 等日线补齐再看"))
    if halted:
        # regime_halt 也可能是 VVIX 的"只拦 CSP"或 VX 开关下的"只拦 LEAP/
        # spread" — 同一标的可以一边被拦一边有别的有效票, 写死"全市场/新票
        # 暂停"会与上面刚发出的票自相矛盾 (三轮评审)
        items.append(("", f"- ⏸ 市场门拦下部分新票 ({', '.join(halted)}) "
                          "— 拦截范围与原因见下方市场状态 ⛔ 行"))
    if items:
        lines += [line for _sym, line in items]
        mentioned = {sym for sym, _line in items} | set(halted) | set(stale)
        others = [r["symbol"] for r in results if r["symbol"] not in mentioned]
        if others:
            lines.append(f"- 其余今日无动作: {', '.join(others)}")
    else:
        lines.append("- 今日无动作 (无止损 / 无票 / 无新信号)")
    lines.append("")
    return lines


# --------------------------------------------------------------------------
# 邮件主题摘要 (2026-11-28)
# --------------------------------------------------------------------------
# 主题原来只有"日期 mode 时刻 — 阶段", 手机锁屏上每封长得一样, 得点开才知道
# 今天有没有事。这里把"今日动作"那一屏压成主题里的一句话, 并和上一份定时尾盘
# 报告比一遍: 区内 CSP 这类票在区间里每天重出, 不比的话几乎天天"有动作"。
# 只读 results, 不碰 state/流水账 — 主题算错最多是主题不准, 不影响任何信号。

SUBJECT_KINDS = (       # (键, 主题里的短词); 顺序即主题里的顺序: 先问题后机会
    ("error", "取数失败"), ("stale", "日线陈旧"), ("stop", "止损"),
    ("floor", "破下沿"), ("leap", "LEAP"), ("leap_iv", "IV过门"),
    ("csp", "CSP"), ("spread", "spread"), ("retest", "回踩"),
    ("insider", "内部人买入"),
)
# 这几类不和上一份比, 出现就算新: 止损和内部人申报本来就是一次性事件;
# 取数失败/日线陈旧是数据问题, 修好之前每天都该留在主题里
SUBJECT_ALWAYS_NEW = frozenset({"error", "stale", "stop", "insider"})
SUBJECT_MAX_SYMS = 4    # 每类最多列几个代码, 其余 "+N" (锁屏只显示一行)

OPEN_SUBJECT_KINDS = (  # 开盘报告: 当天才有的事
    ("error", "取数失败"), ("gap", "gap"), ("move", "波动"),
    ("sma20", "20日线下"), ("earnings", "财报"), ("insider", "内部人买入"),
)
OPEN_SUBJECT_STANDING = (   # 开盘报告: 天天都在的状态, 只报个数
    ("zone_invalid", "区间作废"), ("floor", "破下沿"), ("zone", "区内"),
)


def action_keys(results: list[dict]) -> list[tuple[str, str]]:
    """"今日动作"里每一条的 (类别, 代码) — 判定与 action_block 一一对应。

    也拿来读上一份 latest-close.json 的 results (那里没有 cfg, 键也可能
    比现在少), 所以一律 .get()。被拦的票 (skip_reason) 不算动作。"""
    keys: list[tuple[str, str]] = []
    for r in results:
        sym = r.get("symbol")
        if not sym:
            continue
        if r.get("error") or r.get("tech") is None:
            keys.append(("error", sym))
            continue
        if r.get("stale_data"):
            keys.append(("stale", sym))
        if any("止损触发" in n for n in r.get("notes") or []):
            keys.append(("stop", sym))
        if r.get("below_floor"):
            keys.append(("floor", sym))
        leap, csp, spread = r.get("leap"), r.get("csp"), r.get("spread")
        if leap and "skip_reason" not in leap:
            keys.append(("leap_iv" if leap_iv_over_gate(leap) else "leap", sym))
        if csp and "skip_reason" not in csp:
            keys.append(("csp", sym))
        if spread and "skip_reason" not in spread:
            keys.append(("spread", sym))
        elif not spread and r.get("retest"):
            keys.append(("retest", sym))
        if (r.get("insider") or {}).get("new"):
            keys.append(("insider", sym))
    return keys


def _subject_groups(keys, kinds, with_syms: bool = True) -> str:
    parts = []
    for kind, label in kinds:
        syms = [s_ for k, s_ in keys if k == kind]
        if not syms:
            continue
        if with_syms:
            more = len(syms) - SUBJECT_MAX_SYMS
            parts.append(f"{label} {','.join(syms[:SUBJECT_MAX_SYMS])}"
                         + (f"+{more}" if more > 0 else ""))
        else:
            parts.append(f"{label}×{len(syms)}")
    return " · ".join(parts)


def close_subject_summary(results, regime, prev=None) -> tuple[str, bool]:
    """尾盘主题摘要 -> (一句话, quiet)。

    prev = 上一份定时尾盘的 latest-close.json 内容; None = 没有可比的 (第一次
    跑 / 手工跑), 这时全部列出、不分新旧。quiet = 相对上一份没有新东西
    (延续的票不算新; VIX 阶段变了算新)。"""
    keys = action_keys(results)
    if prev is None:
        return (_subject_groups(keys, SUBJECT_KINDS) or "无动作"), not keys
    prev_keys = set(action_keys(prev.get("results") or []))
    new = [k for k in keys if k[0] in SUBJECT_ALWAYS_NEW or k not in prev_keys]
    cont = [k for k in keys if k not in new]
    head = []
    stage = (regime or {}).get("stage")
    prev_stage = (prev.get("regime") or {}).get("stage")
    if stage and prev_stage and stage != prev_stage:
        head.append(f"阶段 {prev_stage}→{stage}")
    grouped = _subject_groups(new, SUBJECT_KINDS)
    if grouped:
        head.append(grouped)
    tail = _subject_groups(cont, SUBJECT_KINDS, with_syms=False)
    summary = ("新: " + " · ".join(head)) if head else (
        "无新动作" if tail else "无动作")
    if tail:
        summary += f" | 延续 {tail}"
    return summary, not head


def open_subject_summary(alerts, results) -> tuple[str, bool]:
    """开盘主题摘要 -> (一句话, quiet)。alerts = open_alerts() 的返回值。

    开盘报告没有"上一份"可比 (gap/波动是当天的事), 所以只分两堆: 当天才有的
    (gap/波动/20日线下/财报/内部人) 列代码; 天天都在的 (区内/破下沿/区间
    作废) 只报个数。quiet = 前一堆为空。"""
    keys = [(kind, sym) for kind, sym, _line in alerts]
    keys += [("error", r["symbol"]) for r in results if r.get("tech") is None]
    keys += [("insider", r["symbol"]) for r in results
             if (r.get("insider") or {}).get("new")]
    events = _subject_groups(keys, OPEN_SUBJECT_KINDS)
    standing = _subject_groups(keys, OPEN_SUBJECT_STANDING, with_syms=False)
    summary = events or "无异动"
    if standing:
        summary += f" | {standing}"
    return summary, not events


def email_subject(d: str, mode: str, now_et: datetime, stage: str = "",
                  summary: str | None = None, manual: bool = False,
                  resend: bool = False, quiet: bool = False) -> str:
    """扫描邮件的主题。

    有摘要时摘要放最前 — 锁屏通知只显示主题开头的三四十个字。日期和时刻
    仍然每封都带: 主题重复时 Gmail 会把多封归进同一会话, 再把"重复"的正文
    折叠成三个点 (报告正文每天高度相似, 极易命中)。
    quiet 的那封末尾多一个 ASCII 的 "quiet" — 邮箱过滤器按它分流最稳
    (中文主题的匹配要看邮箱怎么分词)。
    summary=None (摘要没算出来 / 旧的 latest json) 时退回原格式, 一字不差。"""
    stamp = (f"{d} {mode} {now_et:%H:%M} ET"
             + (" manual" if manual else "") + (" resend" if resend else ""))
    if summary:
        return (f"[watchlist] {summary} — {stamp}"
                + (f" · {stage}" if stage else "") + (" · quiet" if quiet else ""))
    return f"[watchlist] {stamp}" + (f" — {stage}" if stage else "")


def load_prev_close() -> dict | None:
    """上一份定时尾盘的 latest-close.json — 必须在本次覆盖它之前读。
    读不到/读坏了返回 None (主题退回"不分新旧"), 绝不让主题弄死扫描。
    不分新旧 = 全部列出, 比退回旧格式信息多, 所以"不存在"和"读坏了"同样处理;
    但读坏了说明哪里出了问题, 打一行 stderr 留痕 (PR #40 评审)。"""
    path = REPORTS / "latest-close.json"
    try:
        prev = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        print(f"  subject: {path.name} 读不了 ({e!r}) — 本次主题不分新旧",
              file=sys.stderr)
        return None
    if not isinstance(prev, dict):
        print(f"  subject: {path.name} 不是 JSON 对象 — 本次主题不分新旧",
              file=sys.stderr)
        return None
    return prev


def sig_marks(sig: dict) -> str:
    m = lambda b: "✓" if b else "·"
    return (f"低{m(sig['no_new_low'])} 收{m(sig['reclaim20'])} "
            f"破{m(sig['breakout'])}")


CTA_CACHE = "cta_closes.json"


def attach_cta(regime: dict, now_et: datetime, fetch=None,
               with_projection: bool = False) -> None:
    """QQQ/SPY 的 CTA 状态 (cta_state.py) 挂到 regime["cta"]; 取不到记在
    regime["cta_error"], 不让整次扫描失败。VIX 用结算收盘, 不用盘中点。
    with_projection (尾盘): 再按现价收盘推算仓位变化。
    fetch=None (正常运行): Yahoo 不通时退到 data/ 里的缓存 + Nasdaq 现价;
    测试传 fetch= 时不碰缓存和 Nasdaq。"""
    try:
        note = None
        if fetch is None:
            data, note = cta_state.load_closes(list(cta_state.INDEXES), now_et,
                                               DATA / CTA_CACHE, NYSE_HOLIDAYS)
            fetch = lambda _syms: data          # noqa: E731
        regime["cta"] = cta_state.compute(regime.get("vix_close"), now_et,
                                          fetch=fetch, with_projection=with_projection)
        regime["cta"]["source_note"] = note
    except Exception as e:
        regime["cta"] = None
        regime["cta_error"] = f"{type(e).__name__}: {e}"


def cta_block(regime: dict) -> list[str]:
    """报告开头的「市场状态（CTA）」段。regime 里没有 cta 键 (没跑 attach_cta)
    时不出这段。"""
    if "cta" not in (regime or {}):
        return []
    return cta_state.block(regime["cta"], regime.get("cta_error"))


def regime_block(regime: dict) -> list[str]:
    lines = [
        "## 市场状态 (VIX/VIX3M)",
        "",
        f"- VIX **{regime['vix']:.2f}** | VIX3M {regime['vix3m']:.2f} | "
        f"ratio **{regime['ratio']:.3f}**"
        + (f" | VXN {regime['vxn']:.2f}" if regime["vxn"] else "")
        # 与 VVIX/MOVE 同口径: 嫁接了盘中点就报盘中日期, 结算日放括号里。
        # 此前这行固定显示结算日 (前一交易日), 而相邻的 VVIX 行显示当日
        # "盘中" —— 同一段里两套写法, 驱动整个 regime 判定的那行看起来最旧
        + (f"  (as of {regime['intraday_date']} 盘中 "
           + ("Yahoo" if regime.get("intraday_src") == "Yahoo"
              else "延迟15min")
           + f" [结算 {regime['as_of']}], {regime['source']})"
           if regime.get("intraday")
           else f"  (as of {regime['as_of']}, {regime['source']})"),
        f"- 阶段: **{regime['stage']}** — {REGIME_NOTES[regime['stage']]}",
        {True: "- 大盘风险灯: **亮** (VIX>25 或 VIX/VIX3M≥1) — 每只票的风险灯都多算一盏",
         False: "- 大盘风险灯: 灭 (VIX≤25 且未倒挂)",
         None: "- 大盘风险灯: 数据不够 (VIX/VIX3M 取不到) — 不计数, 别当成灭"}[
            market_risk_light(regime)],
    ]
    vx = regime.get("vx") or {}
    if vx.get("error"):
        lines.append(f"- VX 期货曲线: 获取失败 ({vx['error']}) — 全曲线倒挂门"
                     "未生效, 手动核对 volchart.io/moomoo")
    elif vx:
        vx_label = {"CONTANGO": "contango",
                    "PARTIAL_BACKWARDATION": "**局部倒挂**",
                    "FULL_BACKWARDATION": "**全曲线倒挂**"}.get(
            vx.get("state"), str(vx.get("state")))
        lines.append(
            f"- VX 期货: M1 {vx['m1']:.2f} ({vx['m1_exp']}) → "
            f"M2 {vx['m2']:.2f} ({vx['m2_exp']}), M1→M2 {vx['m1_m2_pct']:+.1f}% "
            f"— {vx_label} (结算 {vx['as_of']})")
    vvix, move = regime.get("vvix") or {}, regime.get("move") or {}
    if vvix or move:
        def _gauge(d, name, line_val=None, line_label=None):
            if line_label is None:   # 纯读数 (MOVE): 没有门, 取不到也不影响门控
                if d.get("error"):
                    return f"{name} 获取失败 ({d['error']})"
                return (f"{name} {d['value']:.1f} (读数, 不进门控, "
                        f"as of {d['as_of']})")
            if d.get("error"):
                # 与 VX 错误行同规格: 带原因 + 明示门未生效 (README 承诺)
                return (f"{name} 获取失败 ({d['error']}) — "
                        f"{line_label}门未生效, 手动核对")
            return (f"{name} **{d['value']:.1f}** ({line_label} {line_val:g}, "
                    f"as of {d['as_of']})")
        gl = regime.get("gate_lines", SETTINGS_DEFAULTS)
        lines.append(
            "- " + _gauge(vvix, "VVIX", gl["vvix_halt"], "停牌线")
            + " | " + _gauge(move, "MOVE"))
    for w in regime.get("gate_warnings", []):
        lines.append(f"- ⚠️ {w}")
    # 两道硬门可能同时活跃且消息不同 (如 VVIX 拦 CSP + VX 拦 LEAP/spread
    # 当 vx_full_backwardation_halt=false) — 各渲染一行, 相同消息去重
    seen_halts = []
    for h in (regime.get("halt_csp"), regime.get("halt_new_longs")):
        if h and h not in seen_halts:
            seen_halts.append(h)
            lines.append(f"- ⛔ {h}")
    # 盘中点该有却没有: 两个源都报错, 或 (自动开盘/收盘扫描, 已确认 SPY 在交易)
    # 拿到的点不是今天的。11/20-11/30 CBOE 被封时只少了"盘中"两个字, 没人看见。
    missing = regime.get("intraday_error") or (
        regime.get("expect_intraday") and not regime.get("intraday")
        and (f"拿到的不是今天的点: {regime.get('intraday_stale')}"
             if regime.get("intraday_stale") else "没有盘中点"))
    if missing:
        lines.append("- ⚠️ 盘中 VIX/VIX3M 取不到 (" + str(missing)[:200]
                     + ") — ratio 用的是上一结算日, 今天新出的倒挂要等明天才算进门控")
    if regime["stale_days"] > 5:
        lines.append(f"- ⚠️ **VIX 数据已 {regime['stale_days']} 天未更新** — "
                     "阶段判定不可信, 手动核对 CBOE/moomoo")
    if regime["crossed_up"]:
        lines.append("- ⚠️ **ratio 上穿 1.0** — 新一轮倒挂开始: CSP 第一档启动, 右侧停")
    min_days = regime.get("episode_min_days", SETTINGS_DEFAULTS["episode_min_days"])
    if regime["crossed_down"]:
        if regime["stage"] == "STAGE2_WINDOW":
            lines.append(
                f"- ⚠️ **ratio 下穿 1.0** — 倒挂解除, 进入阶段2解除窗口: CSP 常规档 + "
                f"价格确认后 LEAP。{RELIEF_EVIDENCE}; {RELIEF_RISK}")
        else:
            lines.append(
                f"- ⚠️ **ratio 下穿 1.0** — 短倒挂 (< {min_days} 日) 解除, 不开阶段2"
                "窗口; 右侧照常按确认信号走")
    ep = regime["last_episode"]
    if ep and ep["ongoing"]:
        lines.append(
            f"- 最近倒挂: {ep['start'].date()} → {ep['end'].date()}"
            f" ({ep['days']} 日, 峰值 {ep['peak']:.3f}, 进行中)")
        milestones = regime.get("episode_milestones",
                                SETTINGS_DEFAULTS["episode_milestones"])
        reached = [m for m in milestones if ep["days"] >= m]
        if reached:
            m = max(reached)
            when = f"今日满 {m} 日" if ep["days"] == m else f"已过 {m} 日线"
            note = EPISODE_MILESTONE_NOTES.get(m, "持续倒挂")
            lines.append(f"- ⚠️ **持续倒挂第 {ep['days']} 日** ({when}) — {note}")
    window_day = regime.get("window_day")
    if regime["stage"] == "STAGE2_WINDOW" and window_day:
        qe = regime.get("qual_episode")
        src = (f" — 来自 {qe['start'].date()} → {qe['end'].date()} 那轮 "
               f"({qe['days']} 日, 峰值 {qe['peak']:.3f})" if qe else "")
        lines.append(f"- 解除窗口: 第 **{window_day} / "
                     f"{regime.get('window_bars', SETTINGS_DEFAULTS['stage2_window_bars'])}**"
                     f" 日{src}")
    lines.append("")
    return lines


def zone_position(close: float, zone) -> str:
    """概览表里"现价相对接货带"的那半句。

    贴边时 0 位小数会自相矛盾 — ISRG 收 366.70 距上沿 365 只有 0.46%,
    显示 "上方+0%" 却挂着"接近价值区"的状态。|X| < 1% 时给一位小数,
    其余照旧取整 (带子本身是手估的, 两位小数是假精度)。"""
    def pct(v: float) -> str:
        return f"{v:+.1f}%" if abs(v) < 1 else f"{v:+.0f}%"
    if close > zone[1]:
        return f"上方{pct((close / zone[1] - 1) * 100)}"
    if close < zone[0]:
        return f"破下沿{pct((close / zone[0] - 1) * 100)}"
    return "区内"


def _calendar_info(tk) -> dict | None:
    """持仓里不在 watchlist 的票: 财报 + 除息。ETF 没有 calendar (404) = 没有, 不算失败。"""
    e = next_earnings(tk)
    return {"earnings": e or "", "exdiv": calendar_events.next_exdiv(
        tk, datetime.now(ET).date())} if e is not None else None


def events_block(results, tickers, today: date) -> list[str]:
    """尾盘报告的"未来 10 个交易日"段。整段包在 try 里: 附加信息, 出错只降级。"""
    try:
        holdings = calendar_events.load_holdings(os.environ.get("SCAN_IBKR_DIR"))
        stocks = [r for r in results if tickers.get(r["symbol"], {}).get("kind") == "stock"]
        # analyze_ticker 在 --no-options / 数据不足时提前返回, 没抓日历 ("exdiv" 键不在)
        # —— 这些票在这里补抓, 和持仓里不在 watchlist 的票一起
        info = {r["symbol"]: {"earnings": r.get("earnings"), "exdiv": r.get("exdiv")}
                for r in stocks if "exdiv" in r}
        failed = [s_ for s_, v in info.items() if v["earnings"] is None]
        prices = {r["symbol"]: r["tech"]["close"] for r in results if r.get("tech")}
        extra = sorted((calendar_events.held_symbols(holdings) - set(tickers))
                       | {r["symbol"] for r in stocks if "exdiv" not in r})
        if extra:
            with ThreadPoolExecutor(max_workers=4) as pool:
                got = dict(zip(extra, pool.map(
                    lambda s_: _calendar_info(yf.Ticker(s_.replace(".", "-"))), extra)))
            for s_, v in got.items():
                if v is not None:
                    info[s_] = v
                elif s_ in tickers:
                    failed.append(s_)       # watchlist 个股: 取数失败要写出来
                # 持仓里的 ETF 没有 calendar (404), 和真失败分不开 —— 不报, 只是不列
        return calendar_events.block(today, NYSE_HOLIDAYS, NYSE_HALF_DAYS, info,
                                     holdings, prices, failed)
    except Exception as e:  # noqa: BLE001
        return [f"## 未来 {calendar_events.WINDOW_TRADING_DAYS} 个交易日", "",
                f"- ⚠️ 事件表异常: {type(e).__name__}: {e}", ""]


# 暂时不写进报告的段 (12/11 用户: 信息太多, 先只看最重要的)。数据照常抓取、照常存
# 快照, 只是不出现在报告/邮件里 —— 想恢复就把名字从这里删掉。
REPORT_HIDDEN = frozenset({"shortside", "volprofile", "revisions"})


def _report_section(name: str, lines: list[str]) -> list[str]:
    return [] if name in REPORT_HIDDEN else lines


def render_close(results, regime, ivdf, now_et, insider_meta=None,
                 revisions_meta=None, mnav_meta=None, shortside_meta=None,
                 btcratio_meta=None, k8_meta=None, events_lines=None,
                 optflow_lines=None, why_lines=None, bigtrade_lines=None) -> str:
    d = now_et.strftime("%Y-%m-%d")
    lines = [f"# 左右侧 watchlist 扫描 — {d} 尾盘 "
             f"({now_et:%H:%M} ET)", ""]
    lines += cta_block(regime)
    lines += action_block(results)
    lines += regime_block(regime)
    # 空头面紧跟市场状态 (10/28 用户要的): 和市场状态一样是背景读数, 先看再看个股
    lines += _report_section(
        "shortside", shortside_block(results, shortside_meta, now_et.date()))

    ordered = by_actionability(results)
    lines += ["## 概览 (按可操作性排序)", "",
              "| 标的 | 价值区 | 风险灯 | 收盘 | 状态 | 操作 | Δ% | vs20日 "
              "| 量比 | 三选二 | iv/rv | IVP(30天) | 期权异动 |",
              "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in ordered:
        t = r["tech"]
        if t is None:
            lines.append(f"| {r['symbol']} | — | — "
                         f"| {STATE_LABEL['NO_DATA']} "
                         f"| — | — | — | — | — | — | — | — | — |")
            continue
        zone = r["cfg"]["value_zone"]
        if r.get("zone_invalid"):
            # cfg 里的数字还在, 但分析已按无 zone 跑 — 概览不能照印旧区间
            zone_s = f"⛔作废({r['zone_invalid']})"
        elif zone:
            zone_s = (f"{zone[0]:g}-{zone[1]:g} "
                      f"({zone_position(t['close'], zone)})")
        else:
            zone_s = "未设"
        ivp = self_ivp(ivdf, r["symbol"], r["iv30"]) if r["iv30"] else None
        ivrv = (f"{r['iv30'] * 100:.0f}/{t['rv30'] * 100:.0f}%"
                if r["iv30"] and t["rv30"]
                else fmt(r["iv30"] and r["iv30"] * 100, ".0f", "%"))
        lines.append(
            # 风险灯紧跟价值区: 邮件里 13 列放不下, 放最后一列要横滑才看得到
            f"| {r['symbol']} | {zone_s} | {risk_cell(r.get('risk'))} "
            f"| {t['close']:.2f} "
            f"| {STATE_LABEL[r['state']]} | {action_label(r)} "
            f"| {t['change_pct']:+.1f} | {t['vs_sma20_pct']:+.1f}% "
            f"| {t['vol_ratio']:.1f}x | {sig_marks(t['signals'])} "
            f"| {ivrv} | {fmt(ivp, '.0f')} "
            f"| {optflow.overview_cell(r.get('optflow'))} |")
    lines += [
        "",
        "> 三选二: **低**=不再新低(近5日低点 > 前15日低点) · **收**=放量收复"
        "20日线(收盘上穿 + 量比≥1.5) · **破**=突破前20日高 — ✓成立/·未成立, "
        "≥2个✓且有真实回调前提才算确认。价值区: 上方+X% = 现价高于接货带"
        "上沿X%(等回落), 区内 = 可接货, 破下沿 = 检查论点。",
        "> 风险灯 (写出亮着的灯, 缺X = 那盏取不到数据、不计数): 回撤 = 距52周高 ≤-15% · "
        "趋势 = 收盘<200日线 · 大盘 = VIX>25 或倒挂。亮 1 盏留意, ≥2 盏降敞口 (减仓 / 降杠杆 / "
        "put 走远) — 2012-2026 回测 20 日内跌超 10% 的概率 0/1/2/3 盏 = "
        "14/23/29/37%, 但平均收益不更低: 是风险不是方向, 不清仓不做空。",
        ""]
    # 概览表里 Δ% 大的那几只, 紧接着给线索
    lines += why_lines or []
    lines += _report_section("volprofile", volprofile.block(ordered))
    lines += optflow_lines or []
    lines += bigtrade_lines or []
    lines += events_lines or []
    lines += insider_block(results, insider_meta)
    lines += k8_block(results, k8_meta)
    lines += _report_section("revisions", revisions_block(results, revisions_meta))
    lines += mnav_block(mnav_meta)
    lines += btcratio_block(btcratio_meta)

    detail = [r for r in ordered
              if r["state"] in ("CONFIRMED", "TREND", "LEFT_ZONE", "NEAR_ZONE")
              or r["notes"] or r["csp"] or r["leap"] or r.get("spread")
              or r.get("ladder") or r["error"]]
    if detail:
        lines += ["## 信号与建议", ""]
    for r in detail:
        since = f" (自 {r.get('state_since')})" if r.get("state_since") else ""
        lines.append(f"### {r['symbol']} — {STATE_LABEL.get(r['state'], r['state'])}{since}")
        if r["error"]:
            lines += [f"- 错误: {r['error']}", ""]
            continue
        t = r["tech"]
        lines.append(f"- 位置: 收盘 {t['close']:.2f} ({t['change_pct']:+.1f}%) · "
                     f"20日线 {t['vs_sma20_pct']:+.1f}% · "
                     f"200日线 {fmt(t['vs_sma200_pct'], '+.1f', '%')} · "
                     f"距52w高 {t['from_52w_high_pct']:+.1f}%")
        if r["state"] == "CONFIRMED" and r.get("prev_state") not in ("CONFIRMED", "TREND"):
            s_ = t["signals"]
            parts = [n for n, k in (("不再新低", "no_new_low"),
                                    ("放量收复20日线", "reclaim20"),
                                    ("突破20日高", "breakout")) if s_[k]]
            lines.append(f"- **今日右侧确认**: {' + '.join(parts)} (量比 {t['vol_ratio']:.1f}x)")
            lines.append("- 剧本: 突破入场假信号多 — 首次回踩突破位/20日线不破再走强时进, 止损放确认结构下方")
        for n in r["notes"]:
            lines.append(f"- {n}")
        if r["earnings"]:
            lines.append(f"- 下次财报: {r['earnings']}")
        csp = r["csp"]
        if csp:
            if "skip_reason" in csp:
                lines.append(ticket_skip_line("CSP", csp))
            else:
                tag = ("区内远档" if csp.get("zone_far")
                       else "恐慌档" if csp["panic_mode"] else "常规")
                lines.append(
                    f"- **CSP ({tag})**: SELL {r['symbol']} {csp['exp']} "
                    f"{csp['strike']:g}P @ ~{csp['mid']:.2f} — delta {csp['delta']:.2f}, "
                    f"{csp['dte']}DTE, 年化 ~{csp['annualized_pct']:.0f}%, "
                    f"缓冲 {csp['cushion_pct']:.1f}%, BE {csp['breakeven']:.2f}, "
                    f"OI {csp['oi']}"
                    + (f", 价差 {csp['spread_pct']:.0f}%" if csp["spread_pct"] is not None else ""))
                for n in csp["notes"]:
                    lines.append(f"  - {n}")
                zone = r["cfg"]["value_zone"]
                if zone is not None and csp["strike"] < zone[0]:
                    # GOOG [315,340] 在区内时 delta 带常选到 310-312.5P —
                    # 低于下沿, 说"在价值区内"字面为假
                    lines.append(f"  - 愿意接货档 (行权价已低于价值区下沿 "
                                 f"{zone[0]:g}): 拿到到期, 跌破行权价 = 接货"
                                 "流程; 赚 50-60% 权利金可提前收")
                elif zone is not None and csp["strike"] <= zone[1]:
                    lines.append("  - 愿意接货档 (行权价在价值区内): 拿到到期, "
                                 "跌破行权价 = 接货流程; 赚 50-60% 权利金可提前收")
                else:
                    lines.append("  - GTC 三角 (不想接货档): 赚 50-60% 权利金平 / "
                                 "权利金翻 3 倍或收盘跌破行权价平/roll / 剩 21 DTE 离场")
        ladder = r.get("ladder")
        if ladder:
            # 剧本要求间距递增 — 区间宽时固定折扣的末档间距反而更窄, 不谎报
            widening = (ladder[1] - ladder[2]) > (ladder[0] - ladder[1])
            spacing_note = ("间距递增" if widening else
                            "区间较宽, 末档间距未递增 — 剧本要求间距递增, 自行加深恐慌档")
            # 档位是 GTC 限价买单位 — 已在现价上方的档挂上去会立即成交,
            # 必须点名 (区内标的的 ① 档天然高于现价; 破下沿时 ①② 都是)
            above = sum(1 for x in ladder if x > t["close"])
            pos_note = (f"前 {above} 档已在现价上方, 挂 GTC 会立即成交 — "
                        "按现价决策, 别机械挂单; " if above else "")
            lines.append(
                f"- 正股分批档位: ① {ladder[0]:g} ② {ladder[1]:g} "
                f"③ {ladder[2]:g} (恐慌档) — {pos_note}{spacing_note}; 总仓位按\"还能再跌"
                f"30-50%\"定, 打完末档仍扛得住再跌; 止损靠论点失效不靠价格")
        leap = r["leap"]
        if leap:
            if "skip_reason" in leap:
                lines.append(ticket_skip_line("LEAP", leap))
            elif leap_iv_over_gate(leap):
                # D 档: 不用 LEAP 表达。C 档照常出票 (走下面的分支), 做法写在档位
                # note 里。档位读数那条 note 照印 —— 比值/近两年实际波动是判断依据
                g = leap["iv_gauge"]
                lines.append(
                    f"- LEAP: IV 档位 {g['band']} — 剧本: 不用 LEAP 表达, 改 spread / sell put / 正股"
                    + f" (候选 {leap['exp']} {leap['strike']:g}C @ "
                    f"~{leap['mid']:.2f}, 合约 IV {leap['iv'] * 100:.0f}%"
                    f"{iv_src_tag(leap)})")
                lines.append(f"  - {g['note']}")
            else:
                lines.append(
                    f"- **LEAP**: BUY {r['symbol']} {leap['exp']} {leap['strike']:g}C "
                    f"@ ~{leap['mid']:.2f} — delta {leap['delta']:.2f}, "
                    f"外在 {fmt(leap['extrinsic_pct'], '.0f', '%')}, "
                    f"λ {fmt(leap['lam'], '.1f', 'x')}, BE {leap['breakeven']:.2f} "
                    f"({leap['be_pct']:+.1f}%), "
                    f"保险费率 ~{leap['insurance_pct_yr']:.1f}%/年, "
                    f"合约 IV {leap['iv'] * 100:.0f}%{iv_src_tag(leap)}, OI {leap['oi']}"
                    + (f", 价差 {leap['spread_pct']:.1f}%" if leap["spread_pct"] is not None else ""))
                for n in leap["notes"]:
                    lines.append(f"  - {n}")
        spread = r.get("spread")
        if spread:
            if "skip_reason" in spread:
                lines.append(ticket_skip_line("回踩 spread", spread))
            else:
                lines.append(
                    f"- **Call spread (回踩)**: BUY {r['symbol']} {spread['exp']} "
                    f"{spread['long_strike']:g}C @ ~{spread['long_mid']:.2f} / "
                    f"SELL {spread['short_strike']:g}C @ ~{spread['short_mid']:.2f} "
                    f"— 净支出 ~{spread['debit']:.2f}, 最大盈利 "
                    f"{spread['max_profit']:.2f} (赔率 {spread['reward_risk']:.1f}:1), "
                    f"BE {spread['breakeven']:.2f}, {spread['dte']}DTE, delta "
                    f"{spread['long_delta']:.2f}/{spread['short_delta']:.2f}, "
                    f"OI {spread['long_oi']}/{spread['short_oi']}")
                if spread.get("retest_low") is not None:
                    lines.append(
                        f"  - 止损: 收盘跌破回踩低点 {spread['retest_low']:.2f} → 平, "
                        "回收剩余权利金 (右侧止损必挂必执行)")
                lines.append("  - 仓位: 权利金 <= 0.5-1% NAV, 计入该标的总敞口")
                if r["earnings"] and r["earnings"] <= spread["exp"]:
                    lines.append(f"  - 财报 {r['earnings']} 在到期前 — 事件重估, 自查缺口风险")
                for n in spread.get("notes", []):
                    lines.append(f"  - {n}")
                if spread["src"] == "last":
                    lines.append("  - 盘口不可用, 按最近成交价估算 — 下单前实查")
        lines.append("")

    lines += [
        "---",
        "执行提醒: 左侧三条件齐才进 (价值区+被迫卖出证据+右侧确认); 加仓只加在强势上; "
        "LEAP 的 IV 档位 = 平值 IV ÷ 自身多年实际波动中位数 (A 便宜/B 正常/C 贵/D 过绝对门); "
        "概览表的 IVP 是 30 天口径的自建样本, 只供 CSP 参考。",
        "数据: yfinance ~15min 延迟。合约价为 mid 估算, 下单前实查盘口。非投资建议。",
    ]
    return "\n".join(lines)


def open_alerts(results, now_et, s: dict) -> list[tuple[str, str, str]]:
    """开盘异动 -> [(类别, 代码, 报告里的那一行)]。

    从 render_open 里原样搬出来 (2026-11-28): 正文印第三项, 邮件主题按前两项
    归类 — 两边读同一份判定, 主题和正文不会各说各的。内部人买入不在这里
    (它由 insider_meta 开关控制, render_open 自己追加)。"""
    alerts: list[tuple[str, str, str]] = []
    for r in results:
        t = r["tech"]
        sym = r["symbol"]
        if t is None:
            continue
        if abs(t["gap_pct"]) >= s["gap_alert_pct"]:
            alerts.append(("gap", sym,
                           f"- **{sym}** 开盘 gap {t['gap_pct']:+.1f}% "
                           f"(现价 {t['close']:.2f}, 较昨收 {t['change_pct']:+.1f}%)"))
        elif abs(t["change_pct"]) >= s["move_alert_pct"]:
            alerts.append(("move", sym,
                           f"- **{sym}** 盘初波动 {t['change_pct']:+.1f}% "
                           f"(现价 {t['close']:.2f})"))
        zone = r["cfg"]["value_zone"]
        if r.get("zone_invalid"):
            # cfg 里的旧区间已作废 — 开盘警报不能照常催接货
            alerts.append(("zone_invalid", sym,
                           f"- **{sym}** ⛔ {r['zone_invalid']} — value_zone "
                           "已作废, 重锚 (并更新 zone_asof) 后恢复"))
        elif zone and t["close"] < zone[0]:
            # 破下沿 ≠ 在价值区内 — 剧本这时要的是论点检查, 不是接货动作;
            # 原来两种情形同一句"核对 CSP 挂单/接货档位"会催人继续摊
            alerts.append(("floor", sym,
                           f"- **{sym}** 已跌破价值区下沿 ({zone[0]:g}-{zone[1]:g}, "
                           f"现价 {t['close']:.2f}) — 剧本: 检查论点是否失效, "
                           f"而不是按旧接货档继续摊"))
        elif zone and t["close"] <= zone[1]:
            alerts.append(("zone", sym,
                           f"- **{sym}** 在价值区内 ({zone[0]:g}-{zone[1]:g}, "
                           f"现价 {t['close']:.2f}) — 核对 CSP 挂单/接货档位"))
        if r.get("prev_state") in ("CONFIRMED", "TREND") and t["close"] < t["sma20"]:
            alerts.append(("sma20", sym,
                           f"- **{sym}** 盘中在20日线下 ({t['sma20']:.2f}) — "
                           f"右侧移动止损以**收盘**为准, 尾盘扫描确认"))
        if r["earnings"]:
            days = (date.fromisoformat(r["earnings"]) - now_et.date()).days
            if 0 <= days <= s["earnings_alert_days"]:
                when = "今天" if days == 0 else f"{days} 天内"
                alerts.append(("earnings", sym,
                               f"- **{sym}** 财报 {when} ({r['earnings']}) — "
                               f"short option 不跨财报; LEAP 等财报后"))
    return alerts


def render_open(results, regime, now_et, s: dict, insider_meta=None,
                revisions_meta=None, mnav_meta=None, shortside_meta=None,
                btcratio_meta=None, k8_meta=None, why_lines=None,
                bigtrade_lines=None) -> str:
    d = now_et.strftime("%Y-%m-%d")
    lines = [f"# 开盘异动 — {d} ({now_et:%H:%M} ET)", ""]
    lines += cta_block(regime)
    lines += regime_block(regime)
    alerts = [line for _kind, _sym, line in open_alerts(results, now_et, s)]
    if insider_meta is not None:
        # 新申报的内部人买入: Form 4 大多在美东收盘后提交, 开盘报告正好接上
        alerts += insider_new_lines(results)
        alerts += insider_status_lines(results, insider_meta)
    lines += alerts or [("- 无异动 (gap/波动/价值区/财报/内部人买入 均未触发)"
                         if insider_meta is not None else
                         "- 无异动 (gap/波动/价值区/财报 均未触发)")]
    # 为什么在动紧跟异动列表: gap/波动那几行的线索
    if why_lines:
        lines += [""] + why_lines[:-1]
    # 8-K 紧跟异动列表单独成节: 近 7 天每天都可能有 ⚪, 混进异动列表"无异动"就
    # 永远不出了; 盘前受理的 (约三成) 只有开盘报告能第一时间接上
    k8 = k8_block(results, k8_meta)
    if k8:
        lines += [""] + k8[:-1]
    if bigtrade_lines:
        lines += [""] + bigtrade_lines[:-1]
    # 空头面紧跟市场状态 (这里市场状态下面就是异动列表, 不能插在两者之间, 否则异动会
    # 落进空头面的标题下)。和修正段一样单独成节、不进异动列表
    ss = _report_section(
        "shortside", shortside_block(results, shortside_meta, now_et.date()))
    if ss:
        lines += [""] + ss[:-1]
    # 修正段单独成节, 不进异动列表 —— 每天都有内容, 混进去"无异动"就永远不出了
    rev = _report_section("revisions", revisions_block(results, revisions_meta))
    if rev:
        lines += [""] + rev[:-1]
    # mNAV 段同理: 每天都有内容, 单独成节
    mn = mnav_block(mnav_meta)
    if mn:
        lines += [""] + mn[:-1]
    # 比值段同理
    br_ = btcratio_block(btcratio_meta)
    if br_:
        lines += [""] + br_[:-1]
    lines += ["", "---",
              "开盘扫描只做提醒 — 右侧确认以收盘为准, 见尾盘报告。数据 ~15min 延迟。"]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# Email rendering
# --------------------------------------------------------------------------

# 邮件客户端 (尤其 Gmail 手机版) 会剥掉 <style> 块, 所以样式一律内联。
# 也不用 flex/grid —— 老客户端不认。
_FONT = ("-apple-system,BlinkMacSystemFont,'Segoe UI',"
         "'PingFang SC','Microsoft YaHei',Roboto,sans-serif")
_MONO = "ui-monospace,SFMono-Regular,Menlo,Consolas,monospace"

# 行首状态标记 -> 卡片色 (手机上扫一眼靠它)
_MARK_COLORS = {
    "⛔": ("#fef2f2", "#dc2626"),   # 硬拦/停牌 — 红
    "🔴": ("#fef2f2", "#dc2626"),
    "⚠️": ("#fffbeb", "#d97706"),   # 预警 — 琥珀
    "🟡": ("#fffbeb", "#d97706"),
    "⏸": ("#f8fafc", "#94a3b8"),   # 被拦的票 — 灰
    "🟢": ("#f0fdf4", "#16a34a"),   # LEAP 票 — 绿
    "🔵": ("#eff6ff", "#2563eb"),   # CSP 票 — 蓝
    "👀": ("#f5f3ff", "#7c3aed"),   # 关注 — 紫
    "🆕": ("#ecfeff", "#0891b2"),   # 内部人买入新申报 — 青
    "🟠": ("#fffbeb", "#d97706"),   # 重要 8-K — 琥珀
}


def _md_inline(text: str) -> str:
    """**粗体** / `代码` / [文字](https://…) -> HTML, 其余转义。

    链接只认 http(s): 8-K / 增发每行末尾的 [原文](SEC 链接), 不转的话邮件里
    显示成一长串网址、点不了。"""
    import html as _html
    import re
    out = _html.escape(text)
    out = re.sub(r"\[([^\]]+)\]\((https?://[^)\s\"<>]+)\)",
                 r'<a href="\2" style="color:#2563eb">\1</a>', out)
    out = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", out)
    out = re.sub(
        r"`(.+?)`",
        r"<code style=\"font-family:" + _MONO +
        r";font-size:12px;background:#f1f5f9;padding:1px 4px;"
        r"border-radius:3px\">\1</code>", out)
    return out


def _mark_style(text: str):
    """行首若是状态标记, 返回 (背景色, 左边框色), 否则 None。"""
    for mark, colors in _MARK_COLORS.items():
        if text.startswith(mark):
            return colors
    return None


def _is_numeric_cell(s: str) -> bool:
    """17.2% / +2% / -0.0% / 3.6x / 16.40 / >1000万 / 280万 这类。"""
    import re
    return bool(re.fullmatch(r"[><~]?[+\-−–]?\d[\d,]*(?:\.\d+)?(?:%|x|万|亿)?",
                             s.strip()))


_CELL_BLANK = ("", "—", "-")


def _col_right(head: list[str], body: list[list[str]],
               aligns: list[str | None] | None = None) -> list[bool]:
    """每列右对齐与否 —— **按列定, 表头跟着列走** (10/28 用户截图: 表头一律左对齐、
    数字格右对齐, 整列对不上; ">1000万" 又不算数字, 那一列左右乱跳)。分隔行写了
    `--:` / `:--` 就听它的; 没写就看数据: 这一列非空的格子全是数字才右对齐。"""
    out = []
    for j in range(len(head)):
        a = aligns[j] if aligns and j < len(aligns) else None
        if a is not None:
            out.append(a == "right")
            continue
        vals = [r[j].strip() for r in body if j < len(r) and r[j].strip() not in _CELL_BLANK]
        out.append(bool(vals) and all(_is_numeric_cell(v) for v in vals))
    return out


def _sep_aligns(line: str) -> list[str | None]:
    """markdown 分隔行 -> 每列 "right" (--:) / "left" (:--) / None (没写)。"""
    out = []
    for c in _split_row(line):
        c = c.strip()
        out.append("right" if c.endswith(":") and not c.startswith(":")
                   else "left" if c.startswith(":") else None)
    return out


# 宽表的单元格样式放进 <head> 的 <style>, 而且就放在那条 min-width 媒体查询里:
# 宽表本来就只在这条媒体查询生效时才显示 (默认 display:none), 样式和"显示"同生
# 同灭, 不会出现"表出来了样式没了"。逐格内联要 100+ 字节, 10/28 加空头面表后
# 邮件涨到 102KB, 正好压在 Gmail 截断线上 (test_html_stays_well_under_gmail_clip_limit)
_WIDE_TABLE_CSS = (
    ".wl-h{padding:6px 8px;font-weight:600;font-size:13px;color:#475569;"
    "border-bottom:2px solid #cbd5e1;text-align:left}"
    ".wl-c{padding:6px 8px;border-bottom:1px solid #e2e8f0}"
    ".wl-z{background:#f8fafc}"
    ".wl-r{text-align:right!important}"
    f".wl-n{{font-family:{_MONO}}}")


def _html_table(rows: list[list[str]], aligns: list[str | None] | None = None) -> str:
    """真表格 + 横向滚动。概览表有 11 列, 手机上必须能横拖, 否则挤成一团。"""
    head, body = rows[0], rows[1:]
    right = _col_right(head, body, aligns)
    # 字体/字号/颜色由 <table> 继承下去, 单元格只挂 class (样式见 _WIDE_TABLE_CSS)
    th = "".join(
        f'<th class="wl-h{" wl-r" if right[j] else ""}">{_md_inline(c)}</th>'
        for j, c in enumerate(head))
    trs = []
    for i, row in enumerate(body):
        tds = "".join(
            f'<td class="wl-c{" wl-r wl-n" if j < len(right) and right[j] else ""}">'
            f'{_md_inline(c)}</td>' for j, c in enumerate(row))
        zebra = ' class="wl-z"' if i % 2 else ""
        trs.append(f"<tr{zebra}>{tds}</tr>")
    # 默认给**卡片**, 宽表靠 @media (min-width) 在大屏才出现 —— 默认状态
    # 要选那个"CSS 全被剥掉时仍然可读"的。反过来 (默认宽表) 实测在 Gmail
    # 手机版就是一张截断的表, 而卡片在桌面上只是不如表格紧凑, 仍然能读。
    # 失败方向要倒向影响小的那边。
    return (
        '<div class="wl-wide" style="display:none;overflow-x:auto;'
        '-webkit-overflow-scrolling:touch;margin:12px 0;'
        'border:1px solid #e2e8f0;border-radius:6px">'
        '<table cellpadding="0" cellspacing="0" border="0" '
        f'style="border-collapse:collapse;width:100%;min-width:560px;'
        f'text-align:left;white-space:nowrap;font-size:13px;color:#0f172a;'
        f'font-family:{_FONT}">'
        f'<thead><tr style="background:#f1f5f9">{th}</tr></thead>'
        f'<tbody>{"".join(trs)}</tbody></table></div>'
        f'<div class="wl-narrow" style="margin:12px 0">'
        f'{_html_cards(rows)}</div>')


def _html_cards(rows: list[list[str]]) -> str:
    """同一份表格的窄屏版: 每行摊成一张卡片, 任何宽度都不用横拖。

    概览表 11 列, 375px 的手机上每列只能分到 ~30px, 表格无论如何压不下。
    横向滚动在 Gmail 手机版又经常退化成"整封邮件横向滚动"—— 比不滚更糟。
    所以窄屏直接换布局: 首列 (标的) 当标题, 其余列摊成 `标签 值` 的流式
    文本, 自然换行。"""
    head, body = rows[0], rows[1:]
    # 副标题认"状态"这一列, 不认列序 — 概览表把价值区提到了第二列
    # (2026-09-06: 手机上标的与接货带要挨着看), 位置写死会把卡片标题
    # 变成 "NVDA 未设", NO_DATA 行更是变成 "SYM —"
    sub_i = head.index("状态") if "状态" in head else 1
    cards = []
    for row in body:
        title = _md_inline(row[0]) if row else ""
        state = _md_inline(row[sub_i]) if len(row) > sub_i else ""
        bits = []
        for i, (label, val) in enumerate(zip(head, row)):
            if i in (0, sub_i):
                continue
            v = val.strip()
            if not v or v in ("—", "-", "未设"):
                continue
            # 值用 <b>, 标签色由卡片外层继承 — 少一层 span 少一串内联样式
            bits.append(f'<span style="white-space:nowrap">{_md_inline(label)} '
                        f'<b style="color:#0f172a">{_md_inline(v)}</b></span>')
        cards.append(
            f'<div style="margin:8px 0;padding:10px 12px;background:#f8fafc;'
            f'border:1px solid #e2e8f0;border-radius:6px">'
            f'<div style="font-size:15px;font-weight:700;color:#0f172a">'
            f'{title} <span style="font-size:12px;font-weight:500;'
            f'color:#475569">{state}</span></div>'
            f'<div style="margin-top:5px;font-size:12px;line-height:1.9;'
            f'color:#94a3b8">' + " · ".join(bits) + '</div></div>')
    return "".join(cards)


def _split_row(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _is_table_sep(line: str) -> bool:
    body = line.replace("|", "").replace("-", "").replace(":", "").strip()
    return "|" in line and "-" in line and body == ""


def md_to_email_html(md: str) -> str:
    """把报告的 markdown 子集转成邮件 HTML。

    纯文本邮件里 11 列的表格就是一堆竖线, **粗体** 显示成星号 —— 手机上
    基本没法读。这里只处理 render_close/render_open 实际会产出的子集:
    #/##/### 标题、- 与两级缩进列表、表格、> 引用、--- 分隔线、行内
    **粗体** 和 `代码`。不引第三方 markdown 库: 子集是我们自己生成的,
    而且 droplet 上少一个依赖少一处会坏的地方。"""
    lines = md.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        ln = lines[i]
        stripped = ln.strip()
        if not stripped:
            i += 1
            continue

        # 表格
        if stripped.startswith("|") and i + 1 < len(lines) \
                and _is_table_sep(lines[i + 1]):
            rows = [_split_row(stripped)]
            aligns = _sep_aligns(lines[i + 1])
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(_split_row(lines[i]))
                i += 1
            out.append(_html_table(rows, aligns))
            continue

        # 标题
        if stripped.startswith("### "):
            out.append(
                f'<h3 style="margin:22px 0 6px;font-size:15px;font-weight:600;'
                f'color:#0f172a;border-left:3px solid #334155;padding-left:8px">'
                f'{_md_inline(stripped[4:])}</h3>')
            i += 1
            continue
        if stripped.startswith("## "):
            out.append(
                f'<h2 style="margin:26px 0 8px;font-size:17px;font-weight:700;'
                f'color:#0f172a">{_md_inline(stripped[3:])}</h2>')
            i += 1
            continue
        if stripped.startswith("# "):
            out.append(
                f'<h1 style="margin:0 0 4px;font-size:19px;font-weight:700;'
                f'color:#0f172a;line-height:1.35">'
                f'{_md_inline(stripped[2:])}</h1>')
            i += 1
            continue

        # 分隔线
        if stripped == "---":
            out.append('<hr style="border:0;border-top:1px solid #e2e8f0;'
                       'margin:22px 0">')
            i += 1
            continue

        # 引用 (表格下面那行图例)
        if stripped.startswith("> "):
            buf = []
            while i < len(lines) and lines[i].strip().startswith("> "):
                buf.append(lines[i].strip()[2:])
                i += 1
            out.append(
                f'<div class="wl-s" style="margin:10px 0;padding:9px 11px;background:#f8fafc;'
                f'border-left:3px solid #cbd5e1;font-size:12px;color:#475569;'
                f'line-height:1.6">{_md_inline(" ".join(buf))}</div>')
            continue

        # 列表 (含两级缩进)
        if stripped.startswith("- "):
            items = []
            while i < len(lines) and lines[i].strip().startswith("- "):
                indent = len(lines[i]) - len(lines[i].lstrip())
                items.append((indent, lines[i].strip()[2:]))
                i += 1
            for indent, text in items:
                colors = _mark_style(text)
                if indent >= 2:
                    out.append(
                        f'<div class="wl-s" style="margin:2px 0 2px 20px;font-size:12px;'
                        f'color:#64748b;line-height:1.65">· '
                        f'{_md_inline(text)}</div>')
                elif colors:
                    bg, bar = colors
                    out.append(
                        f'<div style="margin:6px 0;padding:9px 11px;'
                        f'background:{bg};border-left:4px solid {bar};'
                        f'border-radius:0 4px 4px 0;font-size:13px;'
                        f'color:#0f172a;line-height:1.6">'
                        f'{_md_inline(text)}</div>')
                else:
                    out.append(
                        f'<div style="margin:4px 0;padding-left:14px;'
                        f'font-size:13px;color:#1e293b;line-height:1.65;'
                        f'text-indent:-14px">• {_md_inline(text)}</div>')
            continue

        # 其余按段落
        out.append(f'<p style="margin:8px 0;font-size:13px;color:#475569;'
                   f'line-height:1.65">{_md_inline(stripped)}</p>')
        i += 1

    # 必须输出**完整 HTML 文档**: Gmail 只认 <head> 里的 <style>, 正文里
    # 的 <style> 会被直接剥掉 (实测: 手机上媒体查询完全不生效, 看到的是
    # 一张截断的宽表)。唯一的 <style> 只做增强 —— 大屏才把卡片换成表格,
    # 剥掉了也只是所有设备都用卡片。
    style = (
        "<style>@media only screen and (min-width:601px){"
        ".wl-wide{display:block!important}"
        ".wl-narrow{display:none!important}"
        ".wl-outer{padding:14px!important}"
        # 大屏放宽到 1400px: 概览表 13 列 (加了风险灯) 实测要 1117px, 680 里
        # 要横拖 (12/11 用户要 PC 端少滑动; 1200 余量不够)。只写在媒体查询里,
        # 手机 (≤600px) 和 CSS 被剥掉时仍是 680
        ".wl-inner{padding:18px 20px!important;max-width:1400px!important}"
        # 大屏字号整体 +2px (12/11 用户: 桌面字体调大): 正文 13→15、小字 12→14、
        # 表格 13→14、标题 19/17/15→22/19/17。内联字号是手机版, 不动
        ".wl-inner p,.wl-inner div{font-size:15px!important}"
        ".wl-inner .wl-s{font-size:14px!important}"
        ".wl-inner .wl-f{font-size:12px!important}"
        ".wl-inner h1{font-size:22px!important}"
        ".wl-inner h2{font-size:19px!important}"
        ".wl-inner h3{font-size:17px!important}"
        ".wl-wide table{font-size:14px!important}"
        + _WIDE_TABLE_CSS +
        "}</style>")
    body = (
        f'<div class="wl-outer" style="margin:0;padding:8px;'
        f'background:#f1f5f9">'
        f'<div class="wl-inner" style="max-width:680px;margin:0 auto;'
        f'background:#ffffff;padding:16px 14px;border-radius:8px;'
        f'font-family:{_FONT};-webkit-text-size-adjust:100%">'
        + "".join(out) +
        f'<p class="wl-f" style="margin:20px 0 0;padding-top:12px;'
        f'border-top:1px solid #e2e8f0;font-size:11px;color:#94a3b8">'
        f'watchlist-scanner · 自动发送, 请勿回复</p>'
        f'</div></div>')
    return ('<!DOCTYPE html><html><head>'
            '<meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,'
            'initial-scale=1">'
            '<meta name="color-scheme" content="light only">'
            '<meta name="supported-color-schemes" content="light only">'
            + style + '</head><body style="margin:0;padding:0;'
            'background:#f1f5f9">' + body + '</body></html>')


def send_via_resend(api_key: str, sender: str, to: str, subject: str,
                    body: str) -> None:
    """Resend 的 HTTPS API (443)。

    DigitalOcean 默认封锁 droplet 的出站 SMTP —— 25/465/587/2525 一律
    超时 (不是拒绝, 是静默丢包), 而 443 正常。所以云上唯一能把报告发出去
    的通道是 HTTPS 邮件 API, Gmail SMTP 在那种机器上永远连不上。
    sender 必须是 Resend 已验证的域名, 或沙箱地址 onboarding@resend.dev
    (沙箱只能发给账号自己的邮箱)。"""
    import json as _json
    import urllib.error

    # text + html 都带: html 给正常客户端 (markdown 纯文本在手机上没法读),
    # text 作为纯文本客户端和摘要预览的回落
    payload = _json.dumps({"from": sender, "to": [to], "subject": subject,
                           "text": body,
                           "html": md_to_email_html(body)}).encode("utf-8")
    req = urllib.request.Request(
        "https://api.resend.com/emails", data=payload, method="POST",
        headers={"Authorization": f"Bearer {api_key}",
                 "Content-Type": "application/json",
                 # 必须显式给 UA: urllib 默认发 "Python-urllib/3.x", 会被
                 # Resend 前面的 Cloudflare 按 UA 签名拦掉, 返回 403 且正文
                 # 是 "error code: 1010" —— 那是 Cloudflare 的码不是 Resend
                 # 的业务码, 很容易被误读成 api key 有问题
                 "User-Agent": "watchlist-scanner/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            if resp.status not in (200, 201):
                raise RuntimeError(f"Resend HTTP {resp.status}")
    except urllib.error.HTTPError as e:
        # 正文带的是 Resend 的错误说明 (未验证发件域/额度等), 不含 api key
        raise RuntimeError(
            f"Resend HTTP {e.code}: {e.read()[:300].decode('utf-8', 'replace')}"
        ) from e


def send_email_report(report_path: Path, subject: str) -> None:
    """Push the report for headless (droplet) deployments.

    两条通道, 有 SCAN_RESEND_API_KEY 就优先走 HTTPS:
    - Resend (HTTPS 443): SCAN_RESEND_API_KEY, SCAN_EMAIL_FROM, SCAN_EMAIL_TO
    - SMTP (STARTTLS):    SCAN_SMTP_HOST, SCAN_SMTP_PORT (默认 587),
                          SCAN_SMTP_USER, SCAN_SMTP_PASS, SCAN_EMAIL_TO
    云主机 (DigitalOcean 等) 普遍封锁出站 SMTP 端口, 那里必须用 HTTPS 那条;
    SMTP 留给本机/自建机器。任何失败都抛异常 —— 在无人值守的机器上, 邮件
    就是唯一的交付通道, 静默失败等于报告没跑。"""
    import smtplib
    from email.message import EmailMessage

    to = os.environ.get("SCAN_EMAIL_TO")
    if not to:
        raise RuntimeError("SCAN_EMAIL_TO not set (see deploy/.env.example)")
    api_key = os.environ.get("SCAN_RESEND_API_KEY")
    if api_key:
        send_via_resend(
            api_key, os.environ.get("SCAN_EMAIL_FROM", "onboarding@resend.dev"),
            to, subject, report_path.read_text(encoding="utf-8"))
        return

    host = os.environ.get("SCAN_SMTP_HOST")
    if not host:
        raise RuntimeError("SCAN_RESEND_API_KEY 或 SCAN_SMTP_HOST 至少要设一个 "
                           "(see deploy/.env.example)")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ.get(
        "SCAN_EMAIL_FROM", os.environ.get("SCAN_SMTP_USER", "watchlist-scanner"))
    msg["To"] = to
    report_md = report_path.read_text(encoding="utf-8")
    msg.set_content(report_md)
    msg.add_alternative(md_to_email_html(report_md), subtype="html")
    with smtplib.SMTP(host, int(os.environ.get("SCAN_SMTP_PORT", "587")),
                      timeout=30) as smtp:
        smtp.starttls()
        user = os.environ.get("SCAN_SMTP_USER")
        if user:
            smtp.login(user, os.environ["SCAN_SMTP_PASS"])
        smtp.send_message(msg)


def _sent_marker(report_path: Path) -> Path:
    """{date}-{mode}.md 的投递凭证 — 只在 send_email_report 成功后写。
    dedup 门与 watchdog 都以它为准: \"报告文件存在\"证明的是扫描跑过,
    不证明报告到过收件箱, 两件事必须分开记账 (五轮评审)。"""
    return report_path.with_suffix(".sent")


def _alert_marker(report_path: Path) -> Path:
    """{date}-{mode}.alert = 这份报告的 ALERT 原因 (一行)。写报告时就落盘, 补发读它 ——
    首发失败、靠补发送达的那封也要带 ALERT, 否则止损那天手机静默 (PR #39 评审)。"""
    return report_path.with_suffix(".alert")


def email_skip_quiet() -> bool:
    """SCAN_EMAIL_SKIP_QUIET=1: quiet 的开盘/尾盘报告不发邮件 (默认关)。

    quiet 只看"今日动作"那一屏 + VIX 阶段 + 内部人新申报 + 取数问题 (见
    close_subject_summary / open_subject_summary)。空头面进档、mNAV/比值破线、
    区间过期/漂移提示不在判定里 — 开了这个开关, 只有这几段有动静的日子收不到
    邮件 (报告照常写盘)。不想漏就别开, 改用邮箱过滤器按主题里的 quiet 分流。"""
    return os.environ.get("SCAN_EMAIL_SKIP_QUIET", "").strip() == "1"


def resend_pending_reports(d: str, now_et: datetime) -> None:
    """补发当日已写盘但没发出去的 canonical 报告 (.md 在而 .sent 不在)。

    没有这条, 一次 Resend/SMTP 抖动 = 当天报告静默丢失: 发信失败的 run
    以 exit 1 收场, DST 双保险的下一次 fire 又被\"报告已存在\"的 dedup
    拦回 (exit 3), watchdog 只看得到文件存在, 而 FAILED 告警本身走的还是
    同一条坏通道。补发挂在每次 --email 定时运行的最前面、窗口门之前 —
    投递不需要市场在开盘, 窗口外的 fire 正好当补发班车。

    只补投递, 绝不重扫: state.json 在上一轮已推进, 重扫会把 fresh_confirm
    这类一次性转换当场消耗掉 (等价于 R1 那个事故的自制版)。主题取
    latest-{mode}.json 里的 regime 阶段, 拿不到就裸主题 — 补发标题带
    resend 字样, 与原始邮件区分且不进同一 Gmail 会话。"""
    for mode in ("open", "close"):
        p = REPORTS / f"{d}-{mode}.md"
        marker = _sent_marker(p)
        if not p.exists() or marker.exists():
            continue
        stage, summary, quiet = "", None, False
        try:
            latest = json.loads(
                (REPORTS / f"latest-{mode}.json").read_text(encoding="utf-8"))
            stage = (latest.get("regime") or {}).get("stage", "")
            # 摘要只在 latest json 确是这一天写的时候才用 — 它是"最近一份",
            # 不保证和待补发的那份报告同一天
            if str(latest.get("generated_et", "")).startswith(d):
                summary = latest.get("subject_summary") or None
                quiet = bool(latest.get("quiet"))
        except Exception:
            pass
        subject = email_subject(d, mode, now_et, stage, summary, resend=True,
                                quiet=quiet)
        try:
            why = _alert_marker(p).read_text(encoding="utf-8").strip()
        except OSError:
            why = ""
        if why:
            subject = alert_subject(subject) + " · " + why
        if quiet and not why and email_skip_quiet():
            # 和 main() 同一个判定: quiet 的那份首发时本就不该发。只有首发进程死在
            # 写 .sent 之前才会走到这里 — 照样记"没发", 不补寄 (PR #40 评审)
            marker.write_text(
                f"quiet — not sent (SCAN_EMAIL_SKIP_QUIET=1, resend): {summary} "
                f"{now_et.isoformat()}", encoding="utf-8")
            print(f"quiet {p.name} — resend skipped (SCAN_EMAIL_SKIP_QUIET=1)")
            ping_heartbeat()
            continue
        try:
            send_email_report(p, subject)
            marker.write_text(now_et.isoformat(), encoding="utf-8")
            print(f"resent {p.name}")
            ping_heartbeat()
        except Exception as e:
            # 不让补发失败弄死本次运行 — 当前窗口的正式扫描照跑;
            # 未送达状态由 watchdog 的 .sent 检查兜底
            print(f"EMAIL RESEND FAILED ({p.name}): {e}", file=sys.stderr)


def ping_heartbeat() -> None:
    """SCAN_HEARTBEAT_URL (healthchecks.io / ntfy 等) — 邮件之外的独立
    活性信号。邮件商故障时 FAILED/MISSED 告警会跟着一起哑 (同通道),
    心跳服务按\"没收到 ping\"从它那边报警, 不依赖本机任何出站邮件。
    只在**投递成功**后 ping — 心跳的语义是\"报告送达\", 不是\"进程活着\"。
    未配置时是 no-op。"""
    url = os.environ.get("SCAN_HEARTBEAT_URL")
    if not url:
        return
    try:
        urllib.request.urlopen(url, timeout=10)
    except Exception as e:
        print(f"heartbeat ping failed: {e}", file=sys.stderr)


def previous_extra_results(path: Path) -> list:
    """上一份同名 latest json 里的 extra_results; 没有 / 读不了 = []。"""
    try:
        old = json.loads(path.read_text(encoding="utf-8")).get("extra_results")
        return old if isinstance(old, list) else []
    except (OSError, ValueError, AttributeError):
        return []


def attach_extras(tickers: dict, regime: dict, settings: dict, mode: str, manual: bool,
                  d: str, today: date, client, workers: int = 4,
                  no_insider: bool = False, no_8k: bool = False):
    """手机用户自己加的票 -> (extra_results | None, meta | None)。

    meta None = 没配 (SCAN_EXTRA_TICKERS_URL / _KEY), 整段不跑, latest json 不动。
    extra_results None = 名单取不到: 沿用上一份的, meta 里写原因。
    形状和主名单的 results 一样 (analyze_ticker, 不拉期权链), 外加 "extra": True;
    没有价值区 (用户的区间在 app 那边套)。整段包在 try 里: 附加信息, 出错只降级。
    no_insider / no_8k 跟着命令行的 --no-insider / --no-8k: 关了就不发这两类 SEC 请求。
    申报不记"已报过" (mark_seen): app 不读 new 旗标; 记了的话这只票以后挪进主名单,
    它的申报在邮件里就不再标 🆕。"""
    if not extras.configured():
        return None, None
    syms, err = extras.fetch_list(exclude=tickers)
    if err:
        return None, {"n": 0, "error": f"名单取不到: {err}"}
    if not syms:
        # 名单成功取到但是空的 (用户把自己加的票都删了): 定时尾盘照样清状态,
        # 不然以后重新加回来会接着用很久以前的 state/since
        if mode == "close" and not manual:
            extras.save_state(DATA, {}, [])
        return [], {"n": 0, "error": None}
    try:
        ysym = {s_: extras.yahoo_symbol(s_) for s_ in syms}
        by_y = batch_history(sorted(set(ysym.values())))
        hist = {s_: by_y.get(ysym[s_]) for s_ in syms}
        prev = extras.load_state(DATA)
        cfg = {**TICKER_DEFAULTS, "options": False}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(analyze_ticker, s_, cfg, hist.get(s_), prev.get(s_, {}),
                                regime, settings, mode, False): s_ for s_ in syms}
            by_sym = {futs[f]: f.result() for f in as_completed(futs)}
            # 财报 / 除息: analyze_ticker 不拉期权链时不取日历。None = 取不到, 不是没有
            def _cal(s_):
                try:
                    return _calendar_info(yf.Ticker(ysym[s_]))
                except Exception:   # noqa: BLE001 —— 一只取不到不连累整批
                    return None
            cal = dict(zip(syms, pool.map(_cal, syms)))
        out = [by_sym[s_] for s_ in syms]
        for r in out:
            r["extra"] = True
            info = cal.get(r["symbol"])
            r["earnings"] = info["earnings"] if info else None
            r["exdiv"] = info["exdiv"] if info else None
        # 8-K / 内部人只查名单最前面的 (看的人多的在前); 其余明确写 None = 没查
        top = out[:extras.EVENTS_TOP]
        tmap = {r["symbol"]: cfg for r in top}
        if not no_insider:
            attach_insider(top, tmap, hist, today, client=client)
        if not no_8k:
            attach_8k(top, tmap, today, client=client)
        for r in out:
            r.setdefault("insider", None)
            r.setdefault("8k", None)
        # 状态机的上一状态: 同主名单的闸, 只有定时尾盘扫描推进
        if mode == "close" and not manual:
            for r in out:
                if r["error"] or r["tech"] is None:
                    continue
                prev[r["symbol"]] = next_persisted_state(prev.get(r["symbol"], {}), r, d)
                r["state_since"] = prev[r["symbol"]]["since"]
            extras.save_state(DATA, prev, syms)
        else:
            for r in out:
                r["state_since"] = prev.get(r["symbol"], {}).get("since")
        return ([{k: v for k, v in r.items() if k != "cfg"} for r in out],
                {"n": len(out), "error": None})
    except Exception as e:      # noqa: BLE001
        return None, {"n": 0, "error": f"模块异常 {type(e).__name__}: {e}"}


def batch_history(symbols: list[str]) -> dict[str, pd.DataFrame | None]:
    # actions=True: 附带 Dividends/Stock Splits 两列, 零额外请求 —
    # split_after 靠 Stock Splits 检测拆股 (zone 作废的唯一"一夜致死"路径)
    df = yf.download(symbols, period="1y", interval="1d", auto_adjust=True,
                     actions=True, group_by="ticker", progress=False,
                     threads=True)
    out = {}
    for sym in symbols:
        try:
            # yfinance with group_by="ticker" returns (Ticker, Price) MultiIndex
            # columns even for a single symbol — no special case needed
            sub = df[sym].dropna(subset=["Close"])
            out[sym] = sub if not sub.empty else None
        except KeyError:
            out[sym] = None
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="左右侧 watchlist 扫描器")
    ap.add_argument("--mode", choices=["open", "close", "auto", "insider", "sec-fast"],
                    default="auto",
                    help="insider = 晚间只查内部人买入 (美东 22:05-22:59); "
                         "sec-fast = 盘后/盘前每 15 分钟只查 🔴 8-K / 🟠 增发 / 🟠 13D")
    ap.add_argument("--force", action="store_true",
                    help="ignore window/duplicate/market-live gates")
    ap.add_argument("--tickers", help="comma-separated subset (testing)")
    ap.add_argument("--no-options", action="store_true",
                    help="skip option chains (fast technicals-only pass)")
    ap.add_argument("--email", action="store_true",
                    help="email the report after writing it (SCAN_SMTP_* env)")
    ap.add_argument("--no-insider", action="store_true",
                    help="skip SEC Form 4 insider-buy fetch")
    ap.add_argument("--no-8k", action="store_true",
                    help="skip SEC 8-K material-event + 424B/S-3 offering fetch "
                         "(filings8k.py / offerings.py)")
    ap.add_argument("--no-revisions", action="store_true",
                    help="skip Yahoo analyst EPS-revision fetch")
    ap.add_argument("--no-mnav", action="store_true",
                    help="skip StrategyTracker mNAV fetch ([mnav.*] in watchlist.toml)")
    ap.add_argument("--no-shortside", action="store_true",
                    help="skip FINRA short interest + IBKR borrow-fee fetch")
    ap.add_argument("--no-btcratio", action="store_true",
                    help="skip stock/BTC ratio fetch ([btcratio.*] in watchlist.toml)")
    ap.add_argument("--no-why", action="store_true",
                    help="skip 为什么在动 (whymove.py: β 拆解 + 申报/评级/新闻线索)")
    ap.add_argument("--no-optflow", action="store_true",
                    help="skip per-ticker option-flow summary (all expiries' volume; optflow.py)")
    ap.add_argument("--no-bigtrades", action="store_true",
                    help="skip per-contract big option trades (volume vs OI; bigtrades.py)")
    ap.add_argument("--no-events", action="store_true",
                    help="skip the next-10-trading-days event table in the close report "
                         "(calendar_events.py)")
    ap.add_argument("--no-extra", action="store_true",
                    help="skip tickers added in the mobile app (extras.py; "
                         "SCAN_EXTRA_TICKERS_URL / SCAN_EXTRA_TICKERS_KEY)")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()

    now_et = datetime.now(ET)
    # 补发在窗口门**之前**: 投递不需要市场开着, 窗口外的定时 fire (DST
    # 双保险的另一半、看门狗前的任意一发) 正好当补发班车。只看 canonical
    # 报告名, manual 报告不补
    if args.email and not args.force and not args.tickers:
        resend_pending_reports(now_et.strftime("%Y-%m-%d"), now_et)
    if args.mode == "insider":
        return run_insider_check(args, now_et)
    if args.mode == "sec-fast":
        return run_sec_fast(args, now_et)
    mode = resolve_mode(args.mode, now_et)
    if mode is None:
        if args.force:
            mode = "close" if now_et.hour >= 13 else "open"
        else:
            print(f"outside scan windows ({now_et:%a %H:%M} ET) — skip")
            return SKIP

    # --force/--tickers = manual test run: keep it off the canonical report
    # name (the auto run's dup gate checks it) and off state/iv history, so
    # a mid-session test never makes the real scheduled scan silently skip
    manual = args.force or bool(args.tickers)
    d = now_et.strftime("%Y-%m-%d")
    suffix = "-manual" if manual else ""
    report_path = REPORTS / f"{d}-{mode}{suffix}.md"
    if report_path.exists() and not args.force:
        print(f"{report_path.name} already exists — skip (DST double-fire)")
        return SKIP
    if not args.force and not market_is_live():
        print("US market not live (holiday/half-day/stale feed) — skip")
        return SKIP

    settings, tickers = load_config()
    if args.no_optflow:
        settings["optflow_enabled"] = False
    if args.no_bigtrades:
        settings["bigtrade_enabled"] = False
    if args.tickers:
        keep = {t.strip().upper() for t in args.tickers.split(",")}
        tickers = {k: v for k, v in tickers.items() if k in keep}
    symbols = list(tickers)

    print(f"mode={mode} {d} {now_et:%H:%M} ET — {len(symbols)} tickers")
    regime = fetch_regime(settings)
    # 走到这里且不是 --force = market_is_live() 刚确认 SPY 在交易, 盘中点必须是今天的
    regime["expect_intraday"] = not args.force
    attach_cta(regime, now_et, with_projection=(mode == "close"))
    if regime.get("cta"):
        print("  cta: " + ", ".join(f"{k} {v['state']}"
                                     for k, v in regime["cta"]["indexes"].items()))
    else:
        print(f"  cta: 取不到 ({regime.get('cta_error')})")
    hist = batch_history(symbols)
    state = load_state()

    fetch_options = (mode == "close") and not args.no_options
    fetch_earnings_only = mode == "open"
    results_by_sym = {}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {
            pool.submit(
                analyze_ticker, sym, cfg, hist.get(sym),
                state.get(sym, {}), regime, settings, mode,
                fetch_options) : sym
            for sym, cfg in tickers.items()}
        for fut in as_completed(futs):
            r = fut.result()
            results_by_sym[r["symbol"]] = r
            status = r["error"] or r["state"]
            print(f"  {r['symbol']:<6} {status}")
    results = [results_by_sym[s_] for s_ in symbols]

    # open pass still wants earnings dates for the alert block
    if fetch_earnings_only:
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = {pool.submit(next_earnings, yf.Ticker(sym)): sym
                    for sym in symbols}
            for fut in as_completed(futs):
                sym = futs[fut]
                e = fut.result()
                if e is None and tickers[sym]["kind"] in ("etf", "index"):
                    e = ""
                results_by_sym[sym]["earnings"] = e

    # 内部人买入: 两个模式都拉 (新申报哪次扫描先看到就哪次报), 顺序请求遵守
    # SEC 限速; 缓存后每次只有十几个请求。"已报过"在报告写盘后才记 (见下)
    client = sec_client()
    insider_meta = None
    if not args.no_insider:
        insider_meta = attach_insider(results, tickers, hist, now_et.date(),
                                      client=client)
        print(f"  insider: {insider_meta.get('requests', 0)} SEC 请求"
              + ("" if insider_meta.get("enabled")
                 else f" (未启用: {insider_meta.get('reason')})"))

    # 非业绩 8-K: 两个模式都拉, 与内部人共用 client (submissions 已在手, 只多几份
    # 正文)。要在渲染之前: 🔴 的"开仓前先读原文"是加在 notes 里的
    k8_meta = None
    if not args.no_8k:
        k8_meta = attach_8k(results, tickers, now_et.date(), client=client)
        print(f"  8-K: {k8_meta.get('requests', 0)} SEC 请求"
              + ("" if k8_meta.get("enabled")
                 else f" (未启用: {k8_meta.get('reason')})"))

    # 为什么在动: 要在 8-K 之后 (复用近两天的申报), 只对触发的票发请求
    why_lines = None
    if not getattr(args, "no_why", False):   # 测试里手搓的 Namespace 没这个键
        try:
            why_meta = whymove.run(results, tickers, hist, now_et.date(), settings,
                                   holidays=NYSE_HOLIDAYS)
        except Exception as e:      # noqa: BLE001
            why_meta = {"n": 0, "errors": {"bench": f"模块异常 {type(e).__name__}: {e}"}}
        why_lines = whymove.report_block(results, why_meta)
        print(f"  why: {why_meta['n']} 只触发"
              + (f" (失败: {why_meta['errors']})" if why_meta["errors"] else ""))

    # 分析师预期修正: 两个模式都拉 (报告都有这一段), 只有个股 (ETF/指数没有)
    revisions_meta = None
    if not args.no_revisions:
        revisions_meta = attach_revisions(results, tickers, args.workers)
        by = revisions_meta["by_symbol"].values()
        fallback = sum(1 for v in by if v.get("src") == "yf")
        print(f"  revisions: {sum(1 for v in by if v.get('data'))}/{len(by)} 只个股取到"
              f" (Normalized {sum(1 for v in by if v.get('normalized'))}"
              + (f", 退回公开接口 {fallback}" if fallback else "") + ")")

    # 空头面: 两个模式都拉 (报告都有这一段), 一共两个请求 —— FINRA 一次 POST 拿全部
    # 代码, IBKR 一个 1.8MB 的 FTP 文件。要在渲染之前: 详情里的提示行是这里加的
    shortside_meta = None
    if not args.no_shortside:
        shortside_meta = attach_shortside(results, settings, now_et.date())
        errs = shortside_meta["errors"]
        print(f"  shortside: FINRA {shortside_meta['si_date'] or '—'}"
              + (f" (失败: {errs['si']})" if "si" in errs else "")
              + f" · IBKR {shortside_meta['borrow_asof'] or '—'}"
              + (f" (失败: {errs['borrow']})" if "borrow" in errs else ""))

    # BTC 财库 mNAV: 两个模式都出 (开盘看的是前一日收盘的读数), 只在配了 [mnav.*] 时
    mnav_meta = None
    if not args.no_mnav:
        mnav_meta = attach_mnav(settings, results, now_et.date())
        if mnav_meta is not None:
            for sym, a in mnav_meta["by_symbol"].items():
                print(f"  mnav: {sym} "
                      + (f"取不到 ({a['error']})" if a.get("error") else
                         f"稀释 {a['m_dil']:.3f} 基本 {a['m_basic']:.3f} "
                         f"EV {a['m_ev']:.2f} 桶 {a['bucket']}"
                         + (" (缓存)" if mnav_meta.get("from_cache") else "")))

    # BTC 平台股 / BTC 比值: 两个模式都出, 只在配了 [btcratio.*] 时
    btcratio_meta = None
    if not args.no_btcratio:
        btcratio_meta = attach_btcratio(settings, results, now_et.date())
        if btcratio_meta is not None:
            for sym, a in btcratio_meta["by_symbol"].items():
                print(f"  btcratio: {sym} "
                      + (f"取不到 ({a['error']})" if a.get("error") else
                         f"比值 {a['ratio']:.3f} 分位 {a['pct']:.1f}% 桶 {a['bucket']}"
                         + (f" {a['flags']['tier']}" if a["flags"]["tier"] else "")
                         + (" (缓存)" if a.get("from_cache") else "")))

    ivdf = load_iv_history()
    optflow_lines = None
    if mode == "close" and fetch_options and settings["optflow_enabled"]:
        ofdf = load_optflow_history()
        attach_optflow(results, ofdf, settings, d)
        if not manual:
            # 与 iv_history 同一个 manual 闸: 手工跑的时点不是尾盘, 盘中累计
            # 的量进了基线会把均值拉低
            new_df = optflow.append_history(ofdf, results, d)
            if len(new_df) != len(ofdf):
                DATA.mkdir(exist_ok=True)
                new_df.to_csv(OPTFLOW_HISTORY, index=False)
        optflow_lines = optflow.block(
            results, settings,
            manual_note=("手工跑: 成交量是运行时刻的盘中累计, 倍数对比的是尾盘基线, "
                         "非尾盘时段会偏低; 这次不写进基线") if manual else None)
        errs = [f"{r['symbol']}({r['optflow_error']})" for r in results
                if r.get("optflow_error")]
        if errs:
            print("  optflow 取不到: " + ", ".join(errs))
        errs = [f"{r['symbol']}({r['optflow_summary']['oi_error']})" for r in results
                if (r.get("optflow_summary") or {}).get("oi_error")]
        if errs:
            print("  optflow 的 OI 取不到: " + ", ".join(errs))
    bigtrade_lines = None
    if mode == "close" and fetch_options and settings["bigtrade_enabled"]:
        bigtrade_lines = bigtrade_section(results, settings, d, manual, args.workers)
    elif mode == "open" and not args.no_options and settings["bigtrade_enabled"]:
        bigtrade_lines = bigtrade_open_section(
            settings, d, manual, set(symbols) if args.tickers else None, args.workers)
    if mode == "close":
        if manual:
            for r in results:
                r["state_since"] = state.get(r["symbol"], {}).get("since")
        else:
            ivdf = append_iv_history(results, d)
            # 修正快照与 iv_history 同一个闸: 只有定时尾盘扫描写, 手工
            # --force/--tickers 不写 (同一天手工跑的会占掉定时那一行)
            if revisions_meta is not None:
                snapshot_revisions(revisions_meta, d)
            snapshot_shortside(shortside_meta, d)
            snapshot_mnav(mnav_meta, d)
            snapshot_btcratio(btcratio_meta, d)
            # persist state transitions (close-basis only, per the playbook)
            for r in results:
                if r["error"] or r["tech"] is None:
                    continue
                if r.get("stale_data"):
                    # r["state"] 是拿过期价格算出来的 — 落盘会覆盖
                    # state/since 并消耗一次性转换, 等于用昨天的价把今天的
                    # 信号用掉。报告已声明这些读数不可信, 持久化更不能收
                    # (四轮评审)
                    r["state_since"] = state.get(r["symbol"], {}).get("since")
                    continue
                prev = state.get(r["symbol"], {})
                state[r["symbol"]] = next_persisted_state(prev, r, d)
                r["state_since"] = state[r["symbol"]]["since"]
            save_state(state)
            # 推荐流水账与 iv_history/state 共用同一个 manual 闸: --force /
            # --tickers 的手工重算是为了看一眼, 不是真发生的推荐, 记进去会给
            # 胜率的分母灌水 (且只灌在被手工跑过的那些天上)
            _n = append_journal(journal_rows(results, d, mode, regime))
            if _n:
                print(f"  journal: +{_n} 条推荐记录 -> {JOURNAL.name}")
        events_lines = (None if getattr(args, "no_events", False)
                        else events_block(results, tickers, now_et.date()))
        report = render_close(results, regime, ivdf, now_et, insider_meta,
                              revisions_meta, mnav_meta, shortside_meta, btcratio_meta,
                              k8_meta, events_lines, optflow_lines, why_lines,
                              bigtrade_lines)
    else:
        report = render_open(results, regime, now_et, settings, insider_meta,
                             revisions_meta, mnav_meta, shortside_meta, btcratio_meta,
                             k8_meta, why_lines, bigtrade_lines)

    REPORTS.mkdir(exist_ok=True)
    report_path.write_text(report + "\n", encoding="utf-8")
    # ALERT 原因要在"已报过"记账之前算 (新申报靠 new), 并随报告落盘给补发用
    alert_reasons = report_alert_reasons(results, regime, k8_meta,
                                         stops=(mode == "close"))
    try:
        if alert_reasons:
            _alert_marker(report_path).write_text(" · ".join(alert_reasons),
                                                  encoding="utf-8")
        else:
            _alert_marker(report_path).unlink(missing_ok=True)
    except OSError as e:
        print(f"  alert: 原因没落盘 ({e}) — 补发时不带 ALERT", file=sys.stderr)
    # 报告落盘之后才记内部人买入"已报过"; 手工跑不记 —— 与 state/iv history
    # 同一个 manual 闸, 免得定时扫描把真正的新申报当旧的吞掉
    if insider_meta and insider_meta.get("enabled") and not manual:
        try:
            insider.mark_seen(insider_meta, now_et.date(), DATA)
        except OSError as e:
            print(f"  insider: 记录已报过失败 ({e}) — 下次扫描会重报",
                  file=sys.stderr)
    if k8_meta and k8_meta.get("enabled") and not manual:
        try:
            filings8k.mark_seen(k8_meta, now_et.date(), DATA)
        except OSError as e:
            print(f"  8-K: 记录已报过失败 ({e}) — 下次扫描会重报", file=sys.stderr)
    # 邮件主题摘要: 要在下面覆盖 latest-close.json 之前算 (尾盘那份要和上一份
    # 比)。手工跑不比 — 当天的定时报告可能已经写过, 比出来全是"延续"。
    # 整段包在 try 里: 主题算不出来就退回原格式, 不能因为它丢掉报告和邮件
    subject_summary, quiet = None, False
    try:
        if mode == "close":
            subject_summary, quiet = close_subject_summary(
                results, regime, None if manual else load_prev_close())
        else:
            subject_summary, quiet = open_subject_summary(
                open_alerts(results, now_et, settings), results)
    except Exception as e:
        print(f"  subject summary failed ({e!r}) — 主题退回原格式",
              file=sys.stderr)
    # 带 ALERT 的那封 (止损 / VIX 穿 1.0 / 🔴8-K / 增发🟠) 不能同时标 quiet:
    # 8-K 和增发不在"今日动作"里, 摘要会判成没新东西, 结果主题既 ALERT 又 quiet,
    # 邮箱的 quiet 过滤器会把它挪出收件箱, SCAN_EMAIL_SKIP_QUIET 更会直接不发
    if alert_reasons:
        quiet = False
    latest_path = REPORTS / f"latest-{mode}{suffix}.json"
    latest = {
        "mode": mode, "generated_et": now_et.isoformat(), "regime": regime,
        "subject_summary": subject_summary, "quiet": quiet,
        "results": [{k: v for k, v in r.items() if k != "cfg"} for r in results],
        # 手机用户自己加的票在邮件之后才算 (见 main 末尾), 这之前先沿用上一份的,
        # 免得 app 里这些票空一两分钟
        "extra_results": previous_extra_results(latest_path),
    }
    latest_path.write_text(
        json.dumps(latest, indent=2, ensure_ascii=False, default=str),
        encoding="utf-8")

    print()
    print(report)
    print(f"\nREPORT {report_path}")
    rc = 0
    if args.email:
        # 带上扫描时间: 主题重复时 Gmail 会把多封归进同一会话, 然后把
        # "重复"的正文折叠成 "Show quoted text" / 三个点 —— 报告正文每天
        # 高度相似, 极易命中。每封主题唯一就不会归会话, 也就不会被折叠。
        subject = email_subject(d, mode, now_et, regime["stage"],
                                subject_summary, manual=manual, quiet=quiet)
        if alert_reasons:
            subject = alert_subject(subject) + " · " + " · ".join(alert_reasons)
        if quiet and not alert_reasons and not manual and email_skip_quiet():
            # 可选 (默认关): 没有新东西的那份不发。报告和 latest json 照常
            # 写盘; .sent 也照写 (内容注明没发) — 否则下一次 fire 的补发会把
            # 它补寄出去, 看门狗也会报"已写盘未送达"。心跳照 ping: 这一趟
            # 扫描是成功的, 只是按配置不出声
            _sent_marker(report_path).write_text(
                f"quiet — not sent (SCAN_EMAIL_SKIP_QUIET=1): {subject_summary} "
                f"{now_et.isoformat()}", encoding="utf-8")
            print(f"quiet ({subject_summary}) — email not sent (SCAN_EMAIL_SKIP_QUIET=1)")
            ping_heartbeat()
        else:
            try:
                send_email_report(report_path, subject)
                # 投递凭证与报告文件分开记账 — dedup 判"跑没跑过"看 .md,
                # watchdog 判"送没送到"看 .sent, 补发看两者之差
                _sent_marker(report_path).write_text(now_et.isoformat(),
                                                     encoding="utf-8")
                print(f"email sent to {os.environ.get('SCAN_EMAIL_TO')}")
                ping_heartbeat()
            except Exception as e:
                print(f"EMAIL FAILED: {e}", file=sys.stderr)
                rc = 1
    # 扩展快照 (标普 100) 排在报告和邮件之后 —— 发信失败也照存, 快照与投递无关;
    # 闸和 watchlist 那份快照一样: 只有定时尾盘扫描
    if mode == "close" and not manual and revisions_meta is not None:
        snapshot_universe(revisions_meta, tickers, d)
    # 手机用户自己加的票 (extras.py): 也排在邮件之后 —— 尾盘报告要赶在收盘前到,
    # 不能等这一两百只。算完把 latest json 再写一遍; 出错只记一句, 不影响 rc
    if not args.tickers and not getattr(args, "no_extra", False):
        extra, extra_meta = attach_extras(tickers, regime, settings, mode, manual, d,
                                          now_et.date(), client, args.workers,
                                          no_insider=args.no_insider, no_8k=args.no_8k)
        if extra_meta is not None:
            print(f"  extras: {extra_meta['n']} 只"
                  + (f" ({extra_meta['error']})" if extra_meta.get("error") else ""))
            if extra is not None:
                latest["extra_results"] = extra
            latest["extra_meta"] = extra_meta
            tmp = latest_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(latest, indent=2, ensure_ascii=False, default=str),
                           encoding="utf-8")
            tmp.replace(latest_path)
    return rc


if __name__ == "__main__":
    sys.exit(main())
