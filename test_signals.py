#!/usr/bin/env python3
"""Unit tests for the pure signal/state/ticket math in scanner.py.

Run:  .venv/bin/python test_signals.py
No network access needed — everything here is synthetic data.
"""

import base64
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error as _urlerr
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

import insider as ins
import revisions as rv
import scanner as sc
import cta_state


# scanner.main() 每次都会走 attach_cta → cta_state.fetch_closes (yfinance 真去 Yahoo 拉
# QQQ/SPY 全历史, 每次约 1s)。整个测试模块换成离线桩: 测试不联网, main() 拿到的是
# 「CTA 取不到」那条路径。要测 CTA 计算的测试自己传 fetch=。
def _cta_fetch_offline(symbols):
    raise RuntimeError("测试里不联网 (cta_state.fetch_closes 已被 test_signals 换成桩)")


_CTA_FETCH_REAL = cta_state.fetch_closes


_CTA_QUOTE_REAL, _CTA_CACHE_REAL = cta_state.nasdaq_quote, cta_state.read_cache


def setUpModule():
    # 备用路径 (缓存 + Nasdaq) 也断开: 开发机 data/ 里可能有真缓存, 不能让它进测试。
    cta_state.fetch_closes = _cta_fetch_offline
    cta_state.nasdaq_quote = _cta_fetch_offline
    cta_state.read_cache = lambda path: None


def tearDownModule():
    cta_state.fetch_closes = _CTA_FETCH_REAL
    cta_state.nasdaq_quote, cta_state.read_cache = _CTA_QUOTE_REAL, _CTA_CACHE_REAL


def series(vals):
    idx = pd.bdate_range("2026-01-01", periods=len(vals))
    return pd.Series(list(map(float, vals)), index=idx)


def downtrend_then_base(n_down=40, n_base=10, start=100.0, step=0.8):
    """Close path: steady decline then a flat base above the final low."""
    down = [start - i * step for i in range(n_down)]
    base = [down[-1] + 2.0] * n_base
    return down + base


class TestSignals(unittest.TestCase):
    def test_no_new_low_holds(self):
        lows = series(downtrend_then_base())
        self.assertTrue(sc.no_new_low(lows))

    def test_no_new_low_fails_on_fresh_low(self):
        vals = downtrend_then_base()
        vals[-1] = min(vals) - 5
        self.assertFalse(sc.no_new_low(series(vals)))

    def test_reclaim_needs_volume(self):
        # decline below the 20dma, then pop back above it on the last bar
        vals = [100 - i * 0.5 for i in range(40)] + [95.0]
        close = series(vals)
        self.assertTrue(sc.reclaimed_20dma(close, vol_ratio=2.0, surge=1.5))
        self.assertFalse(sc.reclaimed_20dma(close, vol_ratio=1.0, surge=1.5))

    def test_reclaim_requires_recent_cross(self):
        # always above the 20dma -> nothing to "reclaim"
        close = series([100 + i for i in range(60)])
        self.assertFalse(sc.reclaimed_20dma(close, vol_ratio=3.0, surge=1.5))

    def test_breakout(self):
        vals = [100.0] * 30 + [105.0]
        close = high = series(vals)
        self.assertTrue(sc.broke_20d_high(close, high))
        self.assertFalse(sc.broke_20d_high(series([100.0] * 31), series([100.0] * 31)))

    def test_uptrend_never_confirms(self):
        # grinding uptrend: signals may fire individually but the pullback
        # gate must keep `confirmed` False
        close = high = low = series([100 + i * 0.5 for i in range(80)])
        out = sc.confirmation(close, high, low, vol_ratio=2.0, surge=1.5)
        self.assertFalse(out["pullback_context"])
        self.assertFalse(out["confirmed"])

    def test_pullback_recovery_confirms(self):
        # slide well below the 20dma, base, then reclaim on volume:
        # no_new_low + reclaim20 = 2 of 3 with pullback context
        # (>= 61 bars so the pullback gate has enough history)
        vals = [100 - i * 0.5 for i in range(70)] + [66, 67, 68, 69, 80]
        close = series(vals)
        high = close + 1
        low = close - 1
        out = sc.confirmation(close, high, low, vol_ratio=2.0, surge=1.5)
        self.assertTrue(out["pullback_context"])
        self.assertTrue(out["no_new_low"])
        self.assertTrue(out["reclaim20"])
        self.assertTrue(out["confirmed"])


class TestStateMachine(unittest.TestCase):
    def test_confirmed_to_trend(self):
        state, notes = sc.next_state("CONFIRMED", close=110, sma20=100,
                                     confirmed=False, zone=None, near_pct=5)
        self.assertEqual(state, "TREND")
        self.assertEqual(notes, [])

    def test_trailing_stop_fires(self):
        state, notes = sc.next_state("TREND", close=95, sma20=100,
                                     confirmed=False, zone=None, near_pct=5)
        self.assertEqual(state, "PULLBACK")
        self.assertTrue(any("止损" in n for n in notes))

    def test_zone_states(self):
        # 左侧状态要求弱势: 收盘在20日线下 + 在价值区内
        state, _ = sc.next_state("UPTREND", close=250, sma20=260,
                                 confirmed=False, zone=[200, 260], near_pct=5)
        self.assertEqual(state, "LEFT_ZONE")
        state, _ = sc.next_state("UPTREND", close=268, sma20=280,
                                 confirmed=False, zone=[200, 260], near_pct=5)
        self.assertEqual(state, "NEAR_ZONE")
        state, notes = sc.next_state("UPTREND", close=190, sma20=260,
                                     confirmed=False, zone=[200, 260], near_pct=5)
        self.assertEqual(state, "LEFT_ZONE")
        self.assertTrue(any("下沿" in n for n in notes))

    def test_uptrend_through_zone_is_not_left_side(self):
        # MSFT case: 价格在20日线上方 18%, 只是还没涨出宽价值区 — 趋势,
        # 不是左侧 (CSP 触发与状态解耦, 由 analyze_ticker 的 zone 检查管)
        state, notes = sc.next_state("UPTREND", close=500, sma20=424,
                                     confirmed=False, zone=[460, 615], near_pct=5)
        self.assertEqual(state, "UPTREND")
        self.assertEqual(notes, [])

    def test_confirmation_beats_zone(self):
        state, _ = sc.next_state("LEFT_ZONE", close=250, sma20=240,
                                 confirmed=True, zone=[200, 260], near_pct=5)
        self.assertEqual(state, "CONFIRMED")

    def test_floor_break_note_decoupled_from_state(self):
        # zone 评审: 破下沿的"检查论点"跟价格走, 不跟状态标签走 — 深跌后
        # 反弹站上塌陷的 20 日线 (UPTREND) 时原实现一声不响, 而 CSP/档位
        # 照常可执行
        state, notes = sc.next_state("UPTREND", close=190, sma20=185,
                                     confirmed=False, zone=[200, 260], near_pct=5)
        self.assertEqual(state, "UPTREND")
        self.assertTrue(any("下沿" in n for n in notes))
        # TREND 持续期 (收盘在20日线上) 同理
        state, notes = sc.next_state("TREND", close=190, sma20=185,
                                     confirmed=False, zone=[200, 260], near_pct=5)
        self.assertEqual(state, "TREND")
        self.assertTrue(any("下沿" in n for n in notes))

    def test_floor_break_note_on_stop_day(self):
        # 止损转 PULLBACK 当日 (原实现只出止损, 下沿警告被状态分支吞掉):
        # 两条 note 并存, 且状态仍是 PULLBACK 不是 LEFT_ZONE (止损优先)
        state, notes = sc.next_state("TREND", close=190, sma20=195,
                                     confirmed=False, zone=[200, 260], near_pct=5)
        self.assertEqual(state, "PULLBACK")
        self.assertTrue(any("止损" in n for n in notes))
        self.assertTrue(any("下沿" in n for n in notes))

    def test_no_floor_note_inside_zone(self):
        # 在区内 (未破下沿) 不出论点检查 — 与既有 test_zone_states 的
        # 破下沿用例互为边界
        state, notes = sc.next_state("UPTREND", close=210, sma20=260,
                                     confirmed=False, zone=[200, 260], near_pct=5)
        self.assertEqual(state, "LEFT_ZONE")
        self.assertFalse(any("下沿" in n for n in notes))

    def test_near_zone_boundary_is_inclusive(self):
        # QQQ 上线态: zone [635,685], 685*1.05=719.25, 收 718.96 距边界
        # 0.04% — 边界语义 (<=) 必须钉死, 两份 in/near 实现 (next_state 与
        # analyze_ticker) 都以此为准
        state, _ = sc.next_state("PULLBACK", close=719.25, sma20=720,
                                 confirmed=False, zone=[635, 685], near_pct=5)
        self.assertEqual(state, "NEAR_ZONE")
        state, _ = sc.next_state("PULLBACK", close=719.26, sma20=720,
                                 confirmed=False, zone=[635, 685], near_pct=5)
        self.assertEqual(state, "PULLBACK")

    def test_stop_beats_zone_label(self):
        # 右侧持仓破 20 日线且落进价值区: 止损优先, 是 PULLBACK 不是
        # LEFT_ZONE — 止损日的动作是减/清多头, 不是接货打标签
        for prev in ("CONFIRMED", "TREND"):
            state, notes = sc.next_state(prev, close=250, sma20=255,
                                         confirmed=False, zone=[200, 260],
                                         near_pct=5)
            self.assertEqual(state, "PULLBACK", prev)
            self.assertTrue(any("止损" in n for n in notes), prev)


class TestOptionMath(unittest.TestCase):
    def test_sixteen_rule(self):
        # IV 45%, 7 DTE, mult 2.75: 2.75 * (0.45/16) * sqrt(7) ~= 20.5%
        d = sc.sixteen_rule_distance(0.45, 7, 2.75)
        self.assertAlmostEqual(d, 2.75 * 0.45 / 16 * math.sqrt(7), places=10)
        self.assertTrue(0.19 < d < 0.22)

    def test_csp_annualized(self):
        # 1.00 premium on a 100 strike, 30 DTE:
        # 1/(100-1) * 365/30 ~= 12.3% annualized
        self.assertAlmostEqual(sc.csp_annualized(1.0, 100.0, 30), 12.29, places=1)

    def test_bs_delta_bounds(self):
        atm = sc.bs_delta(100, 100, 1.0, 0.04, 0.3, is_call=True)
        self.assertTrue(0.5 < atm < 0.7)          # ATM call, r/vol drift
        deep = sc.bs_delta(100, 50, 1.0, 0.04, 0.3, is_call=True)
        self.assertGreater(deep, 0.95)
        otm_put = sc.bs_delta(100, 70, 0.05, 0.04, 0.3, is_call=False)
        self.assertGreater(otm_put, -0.05)        # far OTM put ~ 0

    def test_iv_roundtrip(self):
        price = sc.bs_price(100, 90, 1.5, 0.04, 0.42, is_call=True)
        iv = sc.implied_vol(price, 100, 90, 1.5, 0.04, is_call=True)
        self.assertAlmostEqual(iv, 0.42, places=3)

    def _quote_row(self, bid, ask, last=0.0, traded_days_ago=1):
        return pd.Series({
            "bid": bid, "ask": ask, "lastPrice": last,
            "lastTradeDate": pd.Timestamp.now(tz="UTC")
            - pd.Timedelta(days=traded_days_ago)})

    def test_mark_healthy_book(self):
        mid, src = sc._mark(self._quote_row(1.00, 1.10), sc._stale_cutoff())
        self.assertAlmostEqual(mid, 1.05)
        self.assertEqual(src, "live")

    def test_mark_rejects_crossed_book(self):
        # bid > ask (Yahoo 实测会出): mid 无意义 — 此前只有 _rr_mark 拒,
        # CSP/LEAP/spread 票价照收且负价差还通过 LEAP <=5% 过滤 (五轮评审)。
        # crossed 落到 lastPrice 路径 → src="last" 自动带"下单前实查"提示
        mid, src = sc._mark(self._quote_row(1.10, 1.00, last=1.02),
                            sc._stale_cutoff())
        self.assertEqual((mid, src), (1.02, "last"))
        # crossed 且无近期成交 → 无可用价
        mid, src = sc._mark(self._quote_row(1.10, 1.00, last=1.02,
                                            traded_days_ago=10),
                            sc._stale_cutoff())
        self.assertIsNone(mid)

    def test_stock_ladder(self):
        s = sc.SETTINGS_DEFAULTS
        ladder = sc.stock_ladder([380.0, 440.0], s)
        self.assertEqual(ladder[0], 440.0)
        self.assertEqual(ladder[1], 380.0)
        self.assertAlmostEqual(
            ladder[2], 380.0 * (1 - s["ladder_panic_discount"]), places=2)
        # 剧本: 间距递增, 末档留给恐慌价 (窄区间成立)
        self.assertGreater(ladder[1] - ladder[2], ladder[0] - ladder[1])
        # 宽区间 (AAPL 形状): 固定折扣末档间距不递增 — render 侧须走提示分支
        wide = sc.stock_ladder([176.0, 264.0], s)
        self.assertLess(wide[1] - wide[2], wide[0] - wide[1])


class TestRegime(unittest.TestCase):
    def _ratio(self, vals):
        idx = pd.bdate_range("2026-01-01", periods=len(vals))
        return pd.Series(vals, index=idx)

    def test_episode_detection(self):
        ratio = self._ratio([0.9] * 10 + [1.05, 1.12, 1.08, 1.11] + [0.95] * 5)
        eps = sc.inversion_episodes(ratio)
        self.assertEqual(len(eps), 1)
        self.assertEqual(eps[0]["days"], 4)
        self.assertAlmostEqual(eps[0]["peak"], 1.12)
        self.assertFalse(eps[0]["ongoing"])

    def test_stages(self):
        s = sc.SETTINGS_DEFAULTS
        stage, _ = sc.classify_regime(self._ratio([0.9] * 40), s)
        self.assertEqual(stage, "NORMAL")
        stage, _ = sc.classify_regime(self._ratio([0.9] * 39 + [1.02]), s)
        self.assertEqual(stage, "STAGE1")
        stage, _ = sc.classify_regime(self._ratio([0.9] * 39 + [1.15]), s)
        self.assertEqual(stage, "STAGE1_DEEP")
        # qualifying inversion (4d, peak 1.12) resolved 5 bars ago -> stage 2
        stage, _ = sc.classify_regime(
            self._ratio([0.9] * 30 + [1.05, 1.12, 1.08, 1.11] + [0.95] * 5), s)
        self.assertEqual(stage, "STAGE2_WINDOW")
        # same episode but 15 bars ago -> window closed
        stage, _ = sc.classify_regime(
            self._ratio([0.9] * 20 + [1.05, 1.12, 1.08, 1.11] + [0.95] * 15), s)
        self.assertEqual(stage, "NORMAL")
        # 2026-09-28: 窗口只看持续天数 — 浅倒挂 (峰值 <1.10) 持续 >=3 日也开窗
        stage, _ = sc.classify_regime(
            self._ratio([0.9] * 30 + [1.02, 1.03, 1.04, 1.05] + [0.95] * 5), s)
        self.assertEqual(stage, "STAGE2_WINDOW")
        # 只有 2 日的尖峰, 峰值再高也不开窗
        stage, _ = sc.classify_regime(
            self._ratio([0.9] * 30 + [1.20, 1.25] + [0.95] * 5), s)
        self.assertEqual(stage, "NORMAL")

    def test_exactly_one_is_not_inversion(self):
        s = sc.SETTINGS_DEFAULTS
        self.assertEqual(sc.inversion_episodes(self._ratio([0.9, 1.0, 0.9])), [])
        stage, _ = sc.classify_regime(self._ratio([0.9] * 39 + [1.0]), s)
        self.assertEqual(stage, "NORMAL")
        stage, _ = sc.classify_regime(self._ratio([0.9] * 39 + [1.10]), s)
        self.assertEqual(stage, "STAGE1")          # 1.10 本身不算 >1.1
        stage, _ = sc.classify_regime(self._ratio([0.9] * 39 + [1.1001]), s)
        self.assertEqual(stage, "STAGE1_DEEP")

    def test_window_day_counts_from_last_inverted_day(self):
        s = sc.SETTINGS_DEFAULTS
        base = [0.9] * 30 + [1.02, 1.03, 1.04]
        for after, expect in ((1, 1), (10, 10), (11, None)):
            ratio = self._ratio(base + [0.95] * after)
            eps = sc.inversion_episodes(ratio)
            self.assertEqual(sc.relief_window_day(ratio, eps, s), expect, after)

    def test_window_pauses_on_short_reinversion_then_resumes(self):
        # 合格倒挂 (3 日) 解除 -> 第 4 日单日再倒挂 -> 次日回到窗口, 按合格那轮计数
        s = sc.SETTINGS_DEFAULTS
        head = [0.9] * 30 + [1.02, 1.03, 1.04, 0.95, 0.96, 0.97]
        stage, _ = sc.classify_regime(self._ratio(head + [1.01]), s)
        self.assertEqual(stage, "STAGE1")
        ratio = self._ratio(head + [1.01, 0.98])
        eps = sc.inversion_episodes(ratio)
        self.assertEqual(sc.classify_regime(ratio, s)[0], "STAGE2_WINDOW")
        self.assertEqual(sc.relief_window_day(ratio, eps, s), 5)
        self.assertEqual(sc.qualifying_episode(eps, s)["days"], 3)


class TestRegimeBlock(unittest.TestCase):
    """市场状态段: 解除提示不再引用未来数据, 持续倒挂里程碑, 解除窗口第几日。"""

    def _ep(self, start, end, days, peak, ongoing):
        return {"start": pd.Timestamp(start), "end": pd.Timestamp(end),
                "days": days, "peak": peak, "ongoing": ongoing}

    def _regime(self, **kw):
        base = {"vix": 20.0, "vix3m": 19.0, "ratio": 1.05, "vxn": None,
                "as_of": "2026-09-25", "source": "CBOE", "stage": "STAGE1",
                "vx": {}, "vvix": {}, "move": {}, "stale_days": 0,
                "last_episode": None, "crossed_up": False, "crossed_down": False}
        base.update(kw)
        return "\n".join(sc.regime_block(base))

    def test_relief_text_uses_clean_numbers(self):
        ep = self._ep("2026-03-26", "2026-03-30", 3, 1.061, False)
        text = self._regime(stage="STAGE2_WINDOW", ratio=0.988, crossed_down=True,
                            last_episode=ep, qual_episode=ep, window_day=1)
        self.assertIn("+2.97%/79%", text)
        self.assertIn("回撤", text)
        for stale in ("3.04", "4.38", "统计最强", "历史级"):
            self.assertNotIn(stale, text)
        self.assertIn("解除窗口: 第 **1 / 10** 日", text)

    def test_short_inversion_relief_opens_no_window(self):
        ep = self._ep("2026-04-07", "2026-04-07", 1, 1.008, False)
        text = self._regime(stage="NORMAL", ratio=0.928, crossed_down=True,
                            last_episode=ep)
        self.assertIn("短倒挂 (< 3 日)", text)
        self.assertNotIn("解除窗口: 第", text)

    def test_milestones(self):
        cases = ((4, None), (5, "今日满 5 日"), (7, "已过 5 日线"),
                 (10, "今日满 10 日"), (16, "已过 15 日线"))
        for days, expect in cases:
            ep = self._ep("2025-04-02", "2025-04-24", days, 1.274, True)
            text = self._regime(last_episode=ep)
            if expect is None:
                self.assertNotIn("持续倒挂第", text)
            else:
                self.assertIn(f"持续倒挂第 {days} 日** ({expect})", text)

    def test_window_line_names_qualifying_episode(self):
        qual = self._ep("2026-03-26", "2026-03-30", 3, 1.061, False)
        last = self._ep("2026-04-07", "2026-04-07", 1, 1.008, False)
        text = self._regime(stage="STAGE2_WINDOW", ratio=0.93, last_episode=last,
                            qual_episode=qual, window_day=6)
        self.assertIn("第 **6 / 10** 日 — 来自 2026-03-26 → 2026-03-30 那轮", text)

    def test_notes_have_no_lookahead_numbers(self):
        for note in sc.REGIME_NOTES.values():
            self.assertNotIn("3.04", note)
            self.assertNotIn("历史级", note)

    def test_move_is_reading_only(self):
        # MOVE 只显示读数: 没有背离线, MOVE 再高也不出 ⚠️; 取不到时只报
        # 失败原因, 不写"门未生效" (它本来就没有门)
        text = self._regime(vix=15.0, vvix={"value": 95.0, "as_of": "2026-10-27"},
                            move={"value": 130.0, "as_of": "2026-10-27"})
        self.assertIn("MOVE 130.0 (读数, 不进门控, as of 2026-10-27)", text)
        self.assertIn("VVIX **95.0** (停牌线 110", text)
        self.assertNotIn("背离", text)
        self.assertFalse([ln for ln in text.splitlines()
                          if "⚠️" in ln and "MOVE" in ln])
        text = self._regime(vvix={"value": 95.0, "as_of": "2026-10-27"},
                            move={"error": "stale (最新 2026-10-20)"})
        self.assertIn("MOVE 获取失败 (stale (最新 2026-10-20))", text)
        self.assertNotIn("门未生效", text)


class TestActionLabel(unittest.TestCase):
    def _r(self, **kw):
        base = {"error": None, "tech": {"close": 100}, "notes": [],
                "leap": None, "csp": None, "state": "UPTREND",
                "cfg": {"value_zone": None, "options": True}}
        base.update(kw)
        return base

    def test_labels(self):
        leap = {"exp": "2028-01-21", "strike": 100, "mid": 1.0, "delta": 0.8}
        csp = {"exp": "2026-08-28", "strike": 90, "mid": 1.0, "delta": 0.12,
               "annualized_pct": 10}
        cases = [
            (self._r(notes=["右侧止损触发: 收盘跌破20日线"]), "⚠️止损"),
            (self._r(leap=leap), "LEAP票👇"),
            # 只有 D 档 (过 58% 绝对门) 改写; A/B/C 与无读数照常出票 (9/25 起 C 不改写)
            (self._r(leap={**leap, "iv_gauge": {"band": "B"}}), "LEAP票👇"),
            (self._r(leap={**leap, "iv_gauge": {"band": "C"}}), "LEAP票👇"),
            (self._r(leap={**leap, "iv_gauge": {"band": "D"}}), "IV过门·不用LEAP"),
            (self._r(leap={"skip_reason": "财报 2026-08-27 在 19 天内"}), "等财报后"),
            (self._r(csp=csp, state="LEFT_ZONE",
                     cfg={"value_zone": [80, 95], "options": True}), "CSP票👇"),
            (self._r(notes=["右侧信号出现但倒挂未解除 — 等阶段2"]), "等阶段2"),
            (self._r(state="TREND"), "持有·跟20日线"),
            (self._r(state="TREND", retest=True), "回踩中👀"),
            (self._r(state="TREND", retest=True,
                     spread={"exp": "2026-12-18", "long_strike": 500,
                             "short_strike": 550, "debit": 15.0}),
             "spread票👇"),
            (self._r(state="PULLBACK"), "设区间"),
            # 无期权链标的设区间同样解锁正股分批档 — 也要提示
            (self._r(state="PULLBACK",
                     cfg={"value_zone": None, "options": False}),
             "设区间"),
            # MSFT case: 设了接货带, 现价在上方 — 不是模糊的"观望"
            (self._r(state="UPTREND", tech={"close": 500},
                     cfg={"value_zone": [380, 440], "options": True}),
             "等回落入区"),
            (self._r(state="PULLBACK", tech={"close": 313},
                     cfg={"value_zone": [176, 264], "options": True}),
             "等回落入区"),
            # 无期权链但在接货带内 — 正股分批是唯一工具
            (self._r(state="LEFT_ZONE", ladder=[264, 176, 144.32],
                     cfg={"value_zone": [176, 264], "options": False},
                     tech={"close": 250}), "分批档👇"),
            (self._r(), "别追·等回调"),
            (self._r(error="boom", tech=None), "—"),
        ]
        for r, expect in cases:
            self.assertEqual(sc.action_label(r), expect)

    def test_sort_by_actionability(self):
        rs = [self._r(state="UPTREND"), self._r(state="CONFIRMED"),
              self._r(state="TREND", notes=["右侧止损触发"]),
              self._r(state="LEFT_ZONE")]
        ordered = [r["state"] for r in sc.by_actionability(rs)]
        self.assertEqual(ordered, ["TREND", "CONFIRMED", "LEFT_ZONE", "UPTREND"])


class TestPartialHistory(unittest.TestCase):
    def _frame(self, n):
        idx = pd.bdate_range("2026-06-01", periods=n)
        close = pd.Series([100 + i * 0.5 for i in range(n)], index=idx)
        return pd.DataFrame({"Open": close, "High": close + 1,
                             "Low": close - 1, "Close": close,
                             "Volume": [1e6] * n}, index=idx)

    def test_short_history_degrades_not_rejects(self):
        # SPCX case: 39 根日线 — 出快照但右侧确认关闭
        t = sc.technical_snapshot(self._frame(39), sc.SETTINGS_DEFAULTS)
        self.assertIsNotNone(t)
        self.assertEqual(t["bars"], 39)
        self.assertFalse(t["signals"]["confirmed"])
        self.assertIsNone(t["sma200"])

    def test_too_short_rejects(self):
        self.assertIsNone(
            sc.technical_snapshot(self._frame(20), sc.SETTINGS_DEFAULTS))


class TestPersistedState(unittest.TestCase):
    def test_carry_and_flags(self):
        prev = {"state": "TREND", "since": "2026-08-01",
                "leap_window": "2026-07-30"}
        e = sc.next_persisted_state(prev, {"state": "TREND", "retest": True},
                                    "2026-08-09")
        self.assertEqual(e["since"], "2026-08-01")        # 状态没变不刷新
        self.assertEqual(e["leap_window"], "2026-07-30")  # 跨日携带
        self.assertTrue(e["retested"])                    # 本日回踩置位

    def test_retested_resets_on_fresh_confirm(self):
        prev = {"state": "PULLBACK", "since": "2026-07-01", "retested": True}
        e = sc.next_persisted_state(prev, {"state": "CONFIRMED"}, "2026-08-09")
        self.assertEqual(e["since"], "2026-08-09")
        self.assertNotIn("retested", e)

    def test_retested_carries_forward(self):
        prev = {"state": "TREND", "since": "2026-08-01", "retested": True}
        e = sc.next_persisted_state(prev, {"state": "TREND"}, "2026-08-09")
        self.assertTrue(e["retested"])

    def test_leap_pending_lifecycle(self):
        # 二轮评审 finding: NORMAL 期 fresh_confirm 被硬停牌吞掉 —
        # 被拦当日置 leap_pending, 随右侧状态存活
        e = sc.next_persisted_state(
            {}, {"state": "CONFIRMED", "leap_pending": True}, "2026-09-03")
        self.assertTrue(e["leap_pending"])
        # 三轮评审 (Copilot): "结果没带标记" != 已消耗 — --no-options 的非
        # manual 收盘跑在期权分析前就 return, 不得静默抹掉在途标记
        e2 = sc.next_persisted_state(e, {"state": "TREND"}, "2026-09-04")
        self.assertTrue(e2["leap_pending"])
        # 真票发出 = 显式消耗
        e3 = sc.next_persisted_state(
            e, {"state": "TREND", "leap_emitted": True}, "2026-09-04")
        self.assertNotIn("leap_pending", e3)
        # 止损出局: 即使当日仍被拦, 标记不得跟进 PULLBACK (确认周期已死)
        e4 = sc.next_persisted_state(
            e, {"state": "PULLBACK", "leap_pending": True}, "2026-09-04")
        self.assertNotIn("leap_pending", e4)

    def test_temporary_skip_does_not_consume_leap_pending(self):
        # 三轮评审: leap_ticket 返回 skip_reason (财报缓冲期内 / 无可用合约)
        # 是**临时**约束 — 清掉补发标记等于约束解除后不再补发, 与"显式消耗"
        # 的生命周期自相矛盾。analyze 只在真票时置 leap_emitted=True
        e = sc.next_persisted_state(
            {}, {"state": "CONFIRMED", "leap_pending": True}, "2026-09-03")
        kept = sc.next_persisted_state(
            e, {"state": "TREND", "leap_emitted": False}, "2026-09-04")
        self.assertTrue(kept["leap_pending"])

    def test_retest_pending_lifecycle(self):
        # 三轮评审 (Copilot): 被拦的回踩若不落盘, 价格离开 20 日线后这轮
        # 就再也发不出来 — 承诺的"解除后再提示"落空
        prev = {"state": "TREND", "since": "2026-08-01"}
        e = sc.next_persisted_state(
            prev, {"state": "TREND", "retest_pending": True}, "2026-09-03")
        self.assertTrue(e["retest_pending"])
        self.assertNotIn("retested", e)        # 被拦不烧一次性标记
        e2 = sc.next_persisted_state(e, {"state": "TREND"}, "2026-09-04")
        self.assertTrue(e2["retest_pending"])  # 跨日沿用
        e3 = sc.next_persisted_state(
            e, {"state": "TREND", "retest": True}, "2026-09-04")
        self.assertTrue(e3["retested"])        # 补发 = 显式消耗
        self.assertNotIn("retest_pending", e3)
        e4 = sc.next_persisted_state(e, {"state": "PULLBACK"}, "2026-09-04")
        self.assertNotIn("retest_pending", e4)


class TestEmailHtml(unittest.TestCase):
    """纯文本邮件里 11 列表格就是一堆竖线, **粗体** 显示成星号 — 手机上
    没法读。转换只覆盖 render_close 实际产出的 markdown 子集。"""

    def test_table_becomes_real_table(self):
        md = "\n".join([
            "| 标的 | 收盘 | Δ% |",
            "|---|---|---|",
            "| QQQ | 709.24 | +0.2 |",
            "| MSFT | 496.82 | -0.8 |",
        ])
        h = sc.md_to_email_html(md)
        self.assertIn("<table", h)
        self.assertEqual(h.count("<tr"), 3)          # 表头 + 2 行
        self.assertIn("overflow-x:auto", h)          # 宽表在手机上要能横拖
        self.assertNotIn("|---|", h)

    def test_numeric_cells_right_aligned_and_monospaced(self):
        md = "| 标的 | 收盘 |\n|---|---|\n| QQQ | 709.24 |"
        h = sc.md_to_email_html(md)
        self.assertIn("text-align:right", h)         # 数字列右对齐才好比
        self.assertIn("text-align:left", h)          # 文本列仍左对齐
        self.assertIn('<td class="wl-c wl-r wl-n">709.24</td>', h)
        self.assertIn('<td class="wl-c">QQQ</td>', h)

    def test_header_follows_its_column_alignment(self):
        # 10/28 用户截图: 表头一律左对齐、数字格右对齐, 整列对不上; ">1000万" 不算
        # 数字, 那一列左右乱跳
        md = ("| 标的 | 空头占流通股 | 可借 |\n|---|---|---|\n"
              "| SOFI | 17.2% | >1000万 |\n| GLD (ETF) | — | 780万 |")
        h = sc.md_to_email_html(md)
        self.assertIn('<th class="wl-h">标的</th>', h)
        self.assertIn('<th class="wl-h wl-r">空头占流通股</th>', h)
        self.assertIn('<th class="wl-h wl-r">可借</th>', h)
        self.assertIn('<td class="wl-c wl-r wl-n">&gt;1000万</td>', h)
        self.assertIn('<td class="wl-c wl-r wl-n">—</td>', h)       # 占位格跟着列走

    def test_separator_markers_override_inference(self):
        md = "| 标的 | 较上期 |\n|---|--:|\n| SOFI | +2% |\n| XYZ | 拆股 |"
        h = sc.md_to_email_html(md)
        self.assertIn('<td class="wl-c wl-r wl-n">拆股</td>', h)    # 听 --: 的, 不因一格文字翻成左对齐
        md2 = "| 标的 | 收盘 |\n|:--|:--|\n| QQQ | 709.24 |"
        self.assertIn('<td class="wl-c">709.24</td>', sc.md_to_email_html(md2))

    def test_wide_table_styles_live_inside_the_media_query(self):
        # 宽表只在 min-width 媒体查询生效时显示, 单元格样式放在同一个媒体查询里:
        # 逐格内联每格 100+ 字节, 10/28 空头面表把邮件推到 102KB
        h = sc.md_to_email_html("| 标的 | 收盘 |\n|---|---|\n| QQQ | 709.24 |")
        style = h[h.index("<style>"):h.index("</style>")]
        media = style[style.index("@media"):]
        self.assertIn(".wl-c{", media)
        self.assertIn(".wl-r{text-align:right", media)
        table = h[h.index("<table"):h.index("</table>")]
        self.assertNotIn('<td style=', table)

    def test_status_marks_become_colored_cards(self):
        for mark, bar in (("⛔", "#dc2626"), ("🟢", "#16a34a"),
                          ("🔵", "#2563eb"), ("⏸", "#94a3b8")):
            h = sc.md_to_email_html(f"- {mark} 某某标的")
            self.assertIn(f"border-left:4px solid {bar}", h, mark)

    def test_plain_bullet_is_not_a_card(self):
        h = sc.md_to_email_html("- 位置: 收盘 63.10")
        self.assertNotIn("border-left:4px", h)
        self.assertIn("•", h)

    def test_nested_bullet_is_indented(self):
        h = sc.md_to_email_html("- 顶层\n  - 缩进项")
        self.assertIn("margin:2px 0 2px 20px", h)

    def test_inline_bold_and_headings(self):
        h = sc.md_to_email_html("# 标题\n## 小节\n- VIX **14.32** 收盘")
        self.assertIn("<h1", h)
        self.assertIn("<h2", h)
        self.assertIn("<strong>14.32</strong>", h)
        self.assertNotIn("**", h)

    def test_source_html_is_escaped(self):
        # 报告正文来自外部数据 (标的名/错误信息), 不能让它注入标签
        h = sc.md_to_email_html("- <script>alert(1)</script> & 收盘")
        self.assertNotIn("<script>", h)
        self.assertIn("&lt;script&gt;", h)
        self.assertIn("&amp;", h)

    def test_style_block_is_only_progressive_enhancement(self):
        # Gmail 手机版可能剥掉 <style> — 所以 <style> 里只放媒体查询,
        # 剥掉之后剩下的内联样式必须仍然是一份完整可读的桌面版
        h = sc.md_to_email_html("# 标题\n- 一行")
        self.assertIn("@media", h)
        _, _, rest = h.partition("</style>")
        self.assertNotIn("@media", rest)          # 媒体查询只此一处
        self.assertIn("style=", rest)             # 正文仍是内联样式

    def test_cards_are_the_default_table_needs_a_wide_screen(self):
        md = "| 标的 | 状态 | 收盘 |\n|---|---|---|\n| QQQ | 回调中 | 709.24 |"
        h = sc.md_to_email_html(md)
        # 默认状态必须选"CSS 全被剥掉时仍可读"的那个 = 卡片。实测默认给
        # 宽表时, Gmail 手机版看到的是一张截断的表 (媒体查询被剥掉)
        self.assertIn('class="wl-wide" style="display:none', h)
        self.assertNotIn('class="wl-narrow" style="display:none', h)
        self.assertIn("min-width:601px", h)
        self.assertIn(".wl-wide{display:block!important}", h)
        self.assertIn(".wl-narrow{display:none!important}", h)
        self.assertEqual(h.count("QQQ"), 2)       # 两版各一次

    def test_desktop_is_wider_mobile_keeps_680(self):
        # PC 大屏放宽到 1400px (概览表实测 1117px); 内联仍是 680 —— 手机和 CSS 被剥掉时不变
        h = sc.md_to_email_html("# 标题\n- 一行")
        media = h[h.index("@media"):h.index("</style>")]
        self.assertIn("max-width:1400px!important", media)
        self.assertIn('class="wl-inner" style="max-width:680px', h)
        self.assertNotIn("1400px", h[h.index("</style>"):])

    def test_desktop_fonts_are_larger_mobile_inline_unchanged(self):
        # 桌面字号只在媒体查询里放大; 内联 (手机 / CSS 被剥掉) 仍是 13px 正文
        h = sc.md_to_email_html("# 标题\n- 一行\n  - 子项\n> 说明")
        media = h[h.index("@media"):h.index("</style>")]
        self.assertIn(".wl-inner p,.wl-inner div{font-size:15px!important}", media)
        self.assertIn(".wl-inner .wl-s{font-size:14px!important}", media)
        self.assertIn(".wl-wide table{font-size:14px!important}", media)
        body = h[h.index("</style>"):]
        self.assertIn("font-size:13px", body)
        self.assertNotIn("!important", body)
        self.assertEqual(body.count('class="wl-s"'), 2)   # 子项 + 引用说明

    def test_html_stays_well_under_gmail_clip_limit(self):
        # Gmail 超过 ~102KB 会截断成 "[Message clipped]" — 报告被静默切掉
        # 一半比不发还糟。20 只标的的概览表 + 每只两行 note 是个偏悲观的
        # 规模, 留足余量。
        head = "| 标的 | 价值区 | 收盘 | 状态 | 操作 | Δ% | vs20日 | 量比 | 三选二 | iv/rv | IVP |"
        sep = "|" + "---|" * 11
        rows = ["| SYM%02d | 380-440 (上方+16%%) | 709.24 | 回调中(20日线下) "
                "| 设区间 | +1.2 | -0.0%% | 1.0x | 低✓ 收· 破· | 25/47%% | 62 |" % i
                for i in range(20)]
        notes = []
        for i in range(20):
            notes += [f"### SYM{i:02d} — 右侧确认",
                      "- 位置: 收盘 124.72 (+16.6%) · 20日线 +22.4% · 200日线 +31.2%",
                      "- **今日右侧确认**: 不再新低 + 突破20日高 (量比 2.8x)"]
        md = "\n".join(["# 标题", "", head, sep] + rows + [""] + notes)
        size = len(sc.md_to_email_html(md).encode("utf-8"))
        self.assertLess(size, 90_000, f"{size} 字节, 逼近 Gmail 102KB 截断线")

    def test_style_lives_in_head_of_a_full_document(self):
        # Gmail 只认 <head> 里的 <style>, 正文里的会被直接剥掉 —— 这正是
        # 手机端媒体查询完全不生效的原因
        h = sc.md_to_email_html("# 标题\n- 一行")
        self.assertTrue(h.startswith("<!DOCTYPE html>"))
        head = h[:h.index("</head>")]
        self.assertIn("<style>", head)
        self.assertIn("@media", head)
        self.assertIn('name="viewport"', head)
        self.assertNotIn("<style", h[h.index("</head>"):])

    def test_narrow_cards_label_each_value(self):
        md = ("| 标的 | 状态 | 收盘 | 量比 | 价值区 |\n|---|---|---|---|---|\n"
              "| QQQ | 回调中 | 709.24 | 1.0x | 未设 |")
        h = sc.md_to_email_html(md)
        cards = h.split('class="wl-narrow"')[1]
        self.assertIn("收盘", cards)               # 卡片里带列名当标签
        self.assertIn("709.24", cards)
        self.assertIn("量比", cards)
        self.assertNotIn("价值区", cards)          # 空值列不占位

    def test_narrow_card_subtitle_follows_state_column(self):
        # 概览表把价值区提到第二列后, 卡片标题旁的副标题必须还是状态 —
        # 按列序写死会变成 "QQQ 未设" (无 zone 的标的) 或 "SYM —"
        md = ("| 标的 | 价值区 | 状态 | 收盘 |\n|---|---|---|---|\n"
              "| QQQ | 未设 | 回调中 | 709.24 |")
        cards = sc.md_to_email_html(md).split('class="wl-narrow"')[1]
        title = cards[cards.index("QQQ"):cards.index("</div>")]
        self.assertIn("回调中", title)             # 副标题 = 状态
        self.assertNotIn("未设", title)            # 不是价值区, 更不是空值
        self.assertIn("收盘", cards)               # 其余列照常带标签摊开

    def test_resend_payload_carries_both_text_and_html(self):
        from unittest.mock import patch, MagicMock
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen.update(json.loads(req.data.decode()))
            m = MagicMock()
            m.status = 200
            m.__enter__ = lambda s: m
            m.__exit__ = lambda *a: False
            return m

        import tempfile
        from pathlib import Path
        # delete=False + 不清理 = 每跑一次测试就往仓库目录掉一个 tmpXXXX.md
        f = tempfile.NamedTemporaryFile("w", suffix=".md", delete=False,
                                        encoding="utf-8")
        self.addCleanup(Path(f.name).unlink, missing_ok=True)
        f.write("# 报告\n\n- 🟢 **AAA** LEAP: BUY\n")
        f.close()
        env = {"SCAN_EMAIL_TO": "me@example.com",
               "SCAN_RESEND_API_KEY": "re_test"}
        with patch.dict(sc.os.environ, env, clear=True), \
                patch.object(sc.urllib.request, "urlopen", fake_urlopen):
            sc.send_email_report(Path(f.name), "[watchlist] test")
        self.assertIn("**AAA**", seen["text"])       # 纯文本回落保持原样
        self.assertIn("<strong>AAA</strong>", seen["html"])
        self.assertIn("border-left:4px solid #16a34a", seen["html"])


class TestEmailTransport(unittest.TestCase):
    """DigitalOcean 封锁 droplet 的出站 SMTP (25/465/587/2525 全部静默超时,
    443 正常) — 云上必须走 HTTPS 邮件 API, 所以 transport 的选择要可测。"""

    def _report(self):
        import tempfile
        from pathlib import Path
        # delete=False + 不清理 = 每跑一次测试就往仓库目录掉一个 tmpXXXX.md
        f = tempfile.NamedTemporaryFile("w", suffix=".md", delete=False,
                                        encoding="utf-8")
        self.addCleanup(Path(f.name).unlink, missing_ok=True)
        f.write("# 报告正文\n")
        f.close()
        return Path(f.name)

    def test_resend_key_takes_priority_over_smtp(self):
        from unittest.mock import patch, MagicMock
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["url"] = req.full_url
            seen["auth"] = req.headers.get("Authorization")
            # urllib 的默认 UA 会被 Resend 前面的 Cloudflare 拦掉 (403 +
            # "error code: 1010"), 所以必须显式设置
            seen["ua"] = req.headers.get("User-agent")
            seen["body"] = json.loads(req.data.decode())
            m = MagicMock()
            m.status = 200
            m.__enter__ = lambda s: m
            m.__exit__ = lambda *a: False
            return m

        # 同时配了 SMTP 也不该走 SMTP — 云上那条根本连不通
        env = {"SCAN_EMAIL_TO": "me@example.com",
               "SCAN_RESEND_API_KEY": "re_test",
               "SCAN_EMAIL_FROM": "onboarding@resend.dev",
               "SCAN_SMTP_HOST": "smtp.gmail.com"}
        with patch.dict(sc.os.environ, env, clear=False), \
                patch.object(sc.urllib.request, "urlopen", fake_urlopen), \
                patch("smtplib.SMTP", side_effect=AssertionError("不该走 SMTP")):
            sc.send_email_report(self._report(), "[watchlist] test")
        self.assertEqual(seen["url"], "https://api.resend.com/emails")
        self.assertEqual(seen["auth"], "Bearer re_test")
        self.assertTrue(seen["ua"] and "urllib" not in seen["ua"].lower())
        self.assertEqual(seen["body"]["to"], ["me@example.com"])
        self.assertIn("报告正文", seen["body"]["text"])

    def test_missing_both_transports_raises(self):
        from unittest.mock import patch
        with patch.dict(sc.os.environ, {"SCAN_EMAIL_TO": "me@example.com"},
                        clear=True):
            with self.assertRaises(RuntimeError):
                sc.send_email_report(self._report(), "x")

    def test_resend_http_error_surfaces_reason_not_key(self):
        # 报错要能看出原因 (未验证域名/额度), 但绝不能把 api key 带进日志
        import urllib.error
        from unittest.mock import patch
        err = urllib.error.HTTPError(
            "https://api.resend.com/emails", 403, "Forbidden", {},
            io.BytesIO(b'{"message":"domain not verified"}'))
        env = {"SCAN_EMAIL_TO": "me@example.com",
               "SCAN_RESEND_API_KEY": "re_secret_do_not_leak"}
        with patch.dict(sc.os.environ, env, clear=True), \
                patch.object(sc.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(RuntimeError) as cm:
                sc.send_email_report(self._report(), "x")
        self.assertIn("domain not verified", str(cm.exception))
        self.assertNotIn("re_secret_do_not_leak", str(cm.exception))


class TestDeliveryLoop(unittest.TestCase):
    """发信失败的自愈闭环 (五轮评审): 报告先落盘、邮件后发 — 发信失败时
    dedup 门会把 DST 双保险的下一次 fire 拦回, watchdog 又只查 .md 存在,
    FAILED 告警走同一条坏通道 → 一次 Resend 抖动 = 当天报告静默丢失。
    修复 = .sent 投递凭证 + 每次 --email fire 先补发 + 只送达后 ping 心跳。"""

    D = "2026-09-04"

    def _reports(self, stage="NORMAL", with_marker=False):
        import tempfile
        from pathlib import Path
        import shutil
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / f"{self.D}-close.md").write_text("# 报告", encoding="utf-8")
        (tmp / "latest-close.json").write_text(
            json.dumps({"regime": {"stage": stage}}), encoding="utf-8")
        if with_marker:
            (tmp / f"{self.D}-close.sent").write_text("x", encoding="utf-8")
        return tmp

    def _now(self):
        return datetime.fromisoformat(f"{self.D}T16:45:00").replace(tzinfo=sc.ET)

    def test_resend_pending_sends_and_writes_marker(self):
        from unittest.mock import patch
        tmp = self._reports(stage="STAGE2_WINDOW")
        sent = {}
        with patch.object(sc, "REPORTS", tmp), \
                patch.object(sc, "send_email_report",
                             lambda p, subj: sent.update(path=p, subj=subj)):
            sc.resend_pending_reports(self.D, self._now())
        self.assertEqual(sent["path"].name, f"{self.D}-close.md")
        # 补发主题带 resend 字样 (不进原 Gmail 会话) 且带 regime 阶段
        self.assertIn("resend", sent["subj"])
        self.assertIn("STAGE2_WINDOW", sent["subj"])
        self.assertTrue((tmp / f"{self.D}-close.sent").exists())

    def test_resend_keeps_alert_from_marker(self):
        # 首发失败、靠补发送达的那封也要带 ALERT (PR #39 评审)
        from unittest.mock import patch
        tmp = self._reports()
        (tmp / f"{self.D}-close.alert").write_text("⚠️止损 SOFI", encoding="utf-8")
        sent = {}
        with patch.object(sc, "REPORTS", tmp), \
                patch.object(sc, "send_email_report",
                             lambda p, subj: sent.update(subj=subj)):
            sc.resend_pending_reports(self.D, self._now())
        self.assertTrue(sent["subj"].startswith("[watchlist] ALERT "), sent["subj"])
        self.assertTrue(sent["subj"].endswith(" · ⚠️止损 SOFI"), sent["subj"])
        self.assertIn("resend", sent["subj"])

    def test_already_sent_is_noop(self):
        from unittest.mock import patch
        tmp = self._reports(with_marker=True)
        with patch.object(sc, "REPORTS", tmp), \
                patch.object(sc, "send_email_report",
                             side_effect=AssertionError("不该重发")):
            sc.resend_pending_reports(self.D, self._now())

    def test_resend_failure_keeps_marker_absent_and_survives(self):
        # 补发失败不能弄死本次运行 (当前窗口的正式扫描还要跑), 也不能写
        # 凭证 — 留给下一个 fire 再试 + watchdog 报"已写盘未送达"
        from unittest.mock import patch
        tmp = self._reports()
        with patch.object(sc, "REPORTS", tmp), \
                patch.object(sc, "send_email_report",
                             side_effect=RuntimeError("Resend 500")):
            sc.resend_pending_reports(self.D, self._now())   # 不抛
        self.assertFalse((tmp / f"{self.D}-close.sent").exists())

    def test_heartbeat_only_when_configured(self):
        from unittest.mock import patch
        hits = []
        with patch.dict(sc.os.environ, {}, clear=True), \
                patch.object(sc.urllib.request, "urlopen",
                             lambda *a, **k: hits.append(a)):
            sc.ping_heartbeat()
        self.assertEqual(hits, [])
        with patch.dict(sc.os.environ,
                        {"SCAN_HEARTBEAT_URL": "https://hc-ping.com/x"},
                        clear=True), \
                patch.object(sc.urllib.request, "urlopen",
                             lambda url, timeout=None: hits.append(url)):
            sc.ping_heartbeat()
        self.assertEqual(hits, ["https://hc-ping.com/x"])

    def test_heartbeat_failure_is_swallowed(self):
        from unittest.mock import patch
        with patch.dict(sc.os.environ,
                        {"SCAN_HEARTBEAT_URL": "https://hc-ping.com/x"},
                        clear=True), \
                patch.object(sc.urllib.request, "urlopen",
                             side_effect=RuntimeError("down")):
            sc.ping_heartbeat()   # 心跳挂了不影响主流程


class TestClock(unittest.TestCase):
    def _et(self, h, m, weekday_date="2026-08-07"):  # a Friday
        return datetime.fromisoformat(f"{weekday_date}T{h:02d}:{m:02d}:00").replace(
            tzinfo=sc.ET)

    def test_windows(self):
        self.assertEqual(sc.resolve_mode("auto", self._et(9, 45)), "open")
        self.assertEqual(sc.resolve_mode("auto", self._et(10, 45)), "open")
        self.assertEqual(sc.resolve_mode("auto", self._et(15, 45)), "close")
        self.assertIsNone(sc.resolve_mode("auto", self._et(12, 0)))
        self.assertIsNone(sc.resolve_mode("auto", self._et(16, 45)))
        # weekend
        self.assertIsNone(sc.resolve_mode("auto", self._et(9, 45, "2026-08-08")))
        # explicit mode bypasses the clock
        self.assertEqual(sc.resolve_mode("close", self._et(3, 0)), "close")


class _FakeTk:
    def __init__(self, calendar):
        self.calendar = calendar


class TestNextEarnings(unittest.TestCase):
    def test_et_clock_not_host_clock(self):
        # 布里斯班机上 close 扫描时本机日历日 = ET+1 — date.today() 会把
        # 当天 AMC 财报当过去滤掉, 在公布前几小时放行跨财报 CSP (五轮评审)。
        # 把 scanner 的 date.today 钉成 ET+1 模拟那台机器: 修复后不再引用它
        from unittest.mock import patch
        et_today = datetime.now(sc.ET).date()

        class _BrisbaneDate(sc.date):
            @classmethod
            def today(cls):
                return et_today + timedelta(days=1)

        with patch.object(sc, "date", _BrisbaneDate):
            out = sc.next_earnings(_FakeTk({"Earnings Date": [et_today]}))
        self.assertEqual(out, et_today.isoformat())

    def test_no_upcoming_is_empty_string(self):
        past = datetime.now(sc.ET).date() - timedelta(days=30)
        self.assertEqual(sc.next_earnings(_FakeTk({"Earnings Date": [past]})), "")

    def test_failed_lookup_is_none(self):
        # yfinance 吞 HTTP 错回空 calendar — 契约: None=失败, caller 必须 warn
        self.assertIsNone(sc.next_earnings(_FakeTk({})))
        self.assertIsNone(sc.next_earnings(_FakeTk(None)))

    def test_nearest_of_multiple(self):
        t = datetime.now(sc.ET).date()
        cal = {"Earnings Date": [t + timedelta(days=95), t + timedelta(days=4)]}
        self.assertEqual(sc.next_earnings(_FakeTk(cal)),
                         (t + timedelta(days=4)).isoformat())


VX_SETTLE_SAMPLE = """Product,Symbol,Expiration Date,Price
VX,VX35/U6,2026-09-02,17.2528
VX,VX36/U6,2026-09-09,17.2528
VX,VX/U6,2026-09-16,17.2528
VX,VX38/U6,2026-09-23,17.2528
VX,VX40/V6,2026-10-07,17.2528
VX,VX/V6,2026-10-21,18.8535
VX,VX/X6,2026-11-18,19.3489
VX,VX/Z6,2026-12-16,19.4024
VX,VX/F7,2027-01-20,20.4496
VXM,VXM/U6,2026-09-16,17.2528
VXM,VXM/V6,2026-10-21,18.8535
VA,VA/U6,2026-09-18,194.25
"""


class TestVXCurve(unittest.TestCase):
    def test_parse_monthlies_only(self):
        # weekly 行 (VX35/U6 ...) 带的是前月填充价, 必须剔除; VXM/VA 同剔
        rows = sc.parse_vx_settlement(VX_SETTLE_SAMPLE)
        self.assertEqual([e for e, _p in rows],
                         ["2026-09-16", "2026-10-21", "2026-11-18",
                          "2026-12-16", "2027-01-20"])
        self.assertAlmostEqual(rows[0][1], 17.2528)
        self.assertAlmostEqual(rows[1][1], 18.8535)

    def test_parse_garbage_rows(self):
        text = ("Product,Symbol,Expiration Date,Price\n"
                "VX,VX/U6,2026-09-16,bad\nVX,VX/V6\n")
        self.assertEqual(sc.parse_vx_settlement(text), [])

    def test_curve_state(self):
        self.assertEqual(sc.vx_curve_state([17.25, 18.85, 19.35, 19.40, 20.45]),
                         "CONTANGO")                       # 2026-09-01 实况
        self.assertEqual(sc.vx_curve_state([21.0, 19.0, 19.5, 20.0]),
                         "PARTIAL_BACKWARDATION")          # M1>M2 但后端翘
        self.assertEqual(sc.vx_curve_state([28.0, 25.0, 23.5, 22.0, 21.0]),
                         "FULL_BACKWARDATION")             # 2020-03 形态
        # n_front 截断: 前5递减、第6个月翘起 → 仍算全曲线倒挂
        self.assertEqual(
            sc.vx_curve_state([28, 25, 23.5, 22, 21, 24], n_front=5),
            "FULL_BACKWARDATION")
        self.assertIsNone(sc.vx_curve_state([17.0]))       # 合约不足无读数

    def test_curve_state_ties(self):
        # 二轮评审 finding: feed 会填充未成交行造成相邻平价 (tie) —
        # 全程非升且至少一段真跌 = 实质全曲线倒挂, 不因 tie 降级/静默
        self.assertEqual(sc.vx_curve_state([28, 25, 25, 22, 21]),
                         "FULL_BACKWARDATION")             # tie 在中段
        self.assertEqual(sc.vx_curve_state([25, 25, 22, 21, 20]),
                         "FULL_BACKWARDATION")             # tie 开头
        self.assertEqual(sc.vx_curve_state([25.0, 25.0, 25.0, 25.0]),
                         "CONTANGO")                       # 全平 ≠ 倒挂

    def test_partial_needs_inverted_front_pair(self):
        # 三轮评审 (Copilot): 平价前端 + 后段单点回落但整体上行 = 混合曲线,
        # 判成"前端承压"会让警告渲染出 "25.00 > 25.00" 的自相矛盾读数
        self.assertEqual(sc.vx_curve_state([25, 25, 24, 30, 31]), "CONTANGO")
        self.assertEqual(sc.vx_curve_state([25, 24, 26, 27, 28]),
                         "PARTIAL_BACKWARDATION")

    @staticmethod
    def _gates(stage, vx, vvix=None, s=None):
        return sc.assess_vol_gates(stage, vx, vvix or {},
                                   s or sc.SETTINGS_DEFAULTS)

    def test_gates_full_backwardation_halts(self):
        vx = {"state": "FULL_BACKWARDATION", "m1": 28.0, "m2": 25.0,
              "as_of": "2026-09-01"}
        g = self._gates("STAGE1_DEEP", vx)
        self.assertIn("全曲线倒挂", g["halt_csp"])
        self.assertIn("全曲线倒挂", g["halt_new_longs"])
        # 开关只放行 CSP (剧本恐慌档), LEAP/spread 仍拦 — 且消息必须
        # 与实际拦截范围一致 (二轮评审: 不能一边发 CSP 票一边写"停开新票")
        s_off = {**sc.SETTINGS_DEFAULTS, "vx_full_backwardation_halt": False}
        g = self._gates("STAGE1_DEEP", vx, s=s_off)
        self.assertIsNone(g["halt_csp"])
        self.assertIn("CSP 已按", g["halt_new_longs"])
        self.assertIn("放行", g["halt_new_longs"])
        self.assertNotIn("停开新 CSP", g["halt_new_longs"])

    def test_gates_partial_warns_contango_silent(self):
        g = self._gates("NORMAL", {"state": "PARTIAL_BACKWARDATION",
                                   "m1": 21.0, "m2": 19.0, "as_of": "x"})
        self.assertIsNone(g["halt_csp"])
        self.assertTrue(any("局部倒挂" in w for w in g["warnings"]))
        g = self._gates("NORMAL", {"state": "CONTANGO", "m1": 17.0,
                                   "m2": 19.0, "as_of": "x"})
        self.assertEqual((g["halt_csp"], g["halt_new_longs"], g["warnings"]),
                         (None, None, []))

    def test_gates_degrade_on_feed_error(self):
        # 数据坏 = 门失效, 不硬拦
        g = self._gates("NORMAL", {"error": "HTTPError: 503"}, {"error": "x"})
        self.assertEqual((g["halt_csp"], g["halt_new_longs"], g["warnings"]),
                         (None, None, []))

    def test_vvix_halt_only_in_normal(self):
        # NORMAL 期 VVIX >= 110 = 平静表面下的对冲拥挤 → 停开新 CSP;
        # STAGE1 恐慌档 / STAGE2 解除窗 VVIX 高是常态, 不拦 (剧本优先)
        vx = {"state": "CONTANGO", "m1": 17.0, "m2": 19.0, "as_of": "x"}
        g = self._gates("NORMAL", vx, {"value": 115.0, "as_of": "x"})
        self.assertIn("VVIX", g["halt_csp"])
        self.assertIsNone(g["halt_new_longs"])
        for stage in ("STAGE1", "STAGE1_DEEP", "STAGE2_WINDOW"):
            g = self._gates(stage, vx, {"value": 150.0, "as_of": "x"})
            self.assertIsNone(g["halt_csp"], stage)
        g = self._gates("NORMAL", vx, {"value": 109.9, "as_of": "x"})
        self.assertIsNone(g["halt_csp"])

    def test_vx_halt_message_wins_over_vvix(self):
        g = self._gates("NORMAL",
                        {"state": "FULL_BACKWARDATION", "m1": 28.0,
                         "m2": 25.0, "as_of": "x"},
                        {"value": 150.0, "as_of": "x"})
        self.assertIn("全曲线倒挂", g["halt_csp"])

    def test_move_has_no_gate_settings(self):
        # 2026-10-28 删了 MOVE 背离预警 (回测无预警价值, lesson.md): MOVE
        # 只剩读数。再加 MOVE 门之前先补事件统计, 别凭案例上线
        self.assertFalse([k for k in sc.SETTINGS_DEFAULTS if "move_" in k
                          and k != "move_alert_pct"])


class TestVXHaltScope(unittest.TestCase):
    VX = {"state": "FULL_BACKWARDATION", "m1": 28.0, "m2": 25.0,
          "as_of": "2026-09-01"}

    def _gates(self, stage, halt=True, m1=28.0, m2=25.0):
        s = dict(sc.SETTINGS_DEFAULTS, vx_full_backwardation_halt=halt)
        vx = dict(self.VX, m1=m1, m2=m2)
        return sc.assess_vol_gates(stage, vx, {}, s)

    def test_override_only_releases_panic_stage_csp(self):
        # 三轮评审 (Copilot, critical): 开关的语义是"放行**剧本恐慌档**
        # CSP", 而 VX 全曲线倒挂可以与 VIX/VIX3M NORMAL 并存 — 让它在
        # NORMAL 期放行普通 CSP 正好放掉本门要拦的场景
        g1 = self._gates("STAGE1_DEEP", halt=False)
        self.assertIsNone(g1["halt_csp"])          # 恐慌档 CSP 放行
        self.assertIsNotNone(g1["halt_new_longs"])  # LEAP/spread 仍拦
        g2 = self._gates("NORMAL", halt=False)
        self.assertIsNotNone(g2["halt_csp"])       # NORMAL 期不放行
        self.assertIn("只放行剧本恐慌档", g2["halt_csp"])
        self.assertIn("NORMAL", g2["halt_csp"])
        g3 = self._gates("STAGE2_WINDOW", halt=False)
        self.assertIsNotNone(g3["halt_csp"])

    def test_full_message_never_asserts_strict_inequality(self):
        # FULL 容忍相邻平价 → 前端可能 m1 == m2, 消息只渲染观测值
        msg = self._gates("NORMAL", m1=25.0, m2=25.0)["halt_csp"]
        self.assertIn("M1 25.00 / M2 25.00", msg)
        self.assertNotIn("25.00 > ", msg)


class TestLeapAndRetestGates(unittest.TestCase):
    def test_pending_leap_rechecks_todays_state(self):
        # 三轮评审 (Copilot, critical): halt 期间跌破 20 日线 → 当日已是
        # PULLBACK, 而 state.json 的失效要等本次扫描之后才写 — 不复核就会
        # 在止损出局当天补一张新多头票
        self.assertTrue(sc.normal_leap_gate(False, True, "CONFIRMED"))
        self.assertTrue(sc.normal_leap_gate(False, True, "TREND"))
        self.assertFalse(sc.normal_leap_gate(False, True, "PULLBACK"))
        self.assertFalse(sc.normal_leap_gate(False, True, "LEFT_ZONE"))
        self.assertTrue(sc.normal_leap_gate(True, False, "CONFIRMED"))
        self.assertFalse(sc.normal_leap_gate(False, False, "TREND"))

    def test_retest_deferred_after_price_leaves_20dma(self):
        # 被拦当日落 pending; 次日价格已离开 20 日线仍要补发
        self.assertTrue(sc.retest_gate("TREND", True, False, False, "NORMAL"))
        self.assertTrue(sc.retest_gate("TREND", False, False, True, "NORMAL"))
        self.assertFalse(sc.retest_gate("TREND", False, False, False, "NORMAL"))
        self.assertFalse(sc.retest_gate("TREND", True, True, True, "NORMAL"))
        self.assertFalse(
            sc.retest_gate("TREND", True, False, True, "STAGE1_DEEP"))
        self.assertFalse(
            sc.retest_gate("PULLBACK", True, False, True, "NORMAL"))


class TestVXExpiryFilter(unittest.TestCase):
    def test_expired_front_contract_dropped(self):
        # 三轮评审 (critical): VX 月度到期日当天上午结算后, 前一交易日的
        # 文件里那份**当日到期**的合约仍在, sorted 后被当成 M1。它收敛到
        # 现货 VIX, VIX 一跳就把曲线前端顶起来 — 而它已经不可交易 →
        # 拿一个死合约误报硬停牌
        from unittest.mock import patch, MagicMock
        today = datetime.now(sc.ET).date()
        later = [(today + timedelta(days=30 * i)).isoformat()
                 for i in range(1, 6)]
        # 活曲线前段小幅递减、末月回升 = 局部倒挂 (只该给 warning)。
        # 当日到期那份被现货 VIX 顶到 34 顶在最前面, 整条链就变成逐对
        # 非升 = FULL_BACKWARDATION 硬停牌 — 一个已死合约把警告升级成停牌
        live = [20.0, 19.5, 19.0, 18.5, 21.0]
        rows = [(today.isoformat(), 34.0)] + list(zip(later, live))
        self.assertEqual(sc.vx_curve_state([px for _e, px in rows][:5]),
                         "FULL_BACKWARDATION")        # 不滤 = 误报硬停牌
        self.assertEqual(sc.vx_curve_state(live),
                         "PARTIAL_BACKWARDATION")     # 真实形态 = 仅警告
        fake = MagicMock()
        fake.read.return_value.decode.return_value = "csv"
        with patch.object(sc.urllib.request, "urlopen", return_value=fake), \
             patch.object(sc, "parse_vx_settlement", return_value=rows):
            out = sc.fetch_vx_curve()
        self.assertEqual(out["m1_exp"], later[0])   # 死合约不当 M1
        self.assertEqual(out["n_contracts"], 5)
        self.assertEqual(out["state"], "PARTIAL_BACKWARDATION")  # 降回警告


class TestTicketSkipLine(unittest.TestCase):
    def test_regime_halt_abbreviated(self):
        long_reason = "VX 期货全曲线倒挂 " + "详细理由" * 40
        line = sc.ticket_skip_line("CSP", {"skip_reason": long_reason,
                                           "regime_halt": True})
        self.assertIn("见市场状态", line)
        self.assertNotIn("详细理由" * 40, line)

    def test_ordinary_skip_keeps_full_reason(self):
        line = sc.ticket_skip_line(
            "LEAP", {"skip_reason": "财报 2026-09-09 就在 6 天后"})
        self.assertIn("财报 2026-09-09 就在 6 天后", line)


class TestDailyBarStale(unittest.TestCase):
    """三轮评审: 陈旧日线改成**日期比对 + 硬拦**。

    价差判据 (forward 反解现货 vs 日线收盘) 分不开"日线陈旧"和"难借券的
    高借券费" —— 后者让 forward 合法地低于现货好几个百分点, 拿它硬拦会把
    那些标的永久静音。日期不会骗人。"""

    def _cc(self, chain_day, expiries=None):
        ts = pd.Timestamp(f"{chain_day} 19:58", tz="UTC")   # = 当日 15:58 ET
        df = pd.DataFrame([{"strike": 100.0, "lastTradeDate": ts}])
        return _FakeCC(_FakeChain(df, df), expiries=expiries)

    def test_works_outside_the_rr_dte_window(self):
        # 四轮评审: 判据原本借用 rr_dte 的 20-60 DTE 窗口选到期日 — 没有
        # 到期日落在窗口内的标的会让整道门**静默失效**, 而它照样出 CSP/
        # LEAP 票, 那些票就建立在过期价格上
        cc = self._cc("2026-09-03", expiries=[("2026-09-11", 7)])
        self.assertIsNotNone(sc.daily_bar_stale(cc, "2026-09-02"))

    def test_falls_through_to_next_expiry_without_trades(self):
        # 最近一档没有成交记录时往后再试
        ts = pd.Timestamp("2026-09-03 19:58", tz="UTC")
        empty = _FakeChain(pd.DataFrame([{"strike": 100.0}]),
                           pd.DataFrame([{"strike": 100.0}]))
        traded = _FakeChain(
            pd.DataFrame([{"strike": 100.0, "lastTradeDate": ts}]),
            pd.DataFrame([{"strike": 100.0, "lastTradeDate": ts}]))

        class _CC:
            def expiries(self):
                return [("2026-09-11", 7), ("2026-09-18", 14)]

            def chain(self, exp):
                return empty if exp == "2026-09-11" else traded

        self.assertIsNotNone(sc.daily_bar_stale(_CC(), "2026-09-02"))

    def test_chain_newer_than_bar_is_stale(self):
        # 2026-09-04 事故的形态: 日线停在 9/2, 期权链已有 9/3 的成交
        msg = sc.daily_bar_stale(self._cc("2026-09-03"), "2026-09-02")
        self.assertIsNotNone(msg)
        self.assertIn("2026-09-02", msg)
        self.assertIn("2026-09-03", msg)

    def test_same_day_is_fresh(self):
        self.assertIsNone(sc.daily_bar_stale(self._cc("2026-09-03"), "2026-09-03"))

    def test_illiquid_chain_is_not_stale(self):
        # 单向判据: 期权好几天没成交是流动性问题, 不是数据问题 — 不能反过来报
        self.assertIsNone(sc.daily_bar_stale(self._cc("2026-08-28"), "2026-09-03"))

    def test_no_trade_dates_is_not_stale(self):
        df = pd.DataFrame([{"strike": 100.0}])
        self.assertIsNone(sc.daily_bar_stale(_FakeCC(_FakeChain(df, df)), "2026-09-03"))


class TestBlockedTicket(unittest.TestCase):
    def test_stale_beats_regime_and_stays_per_ticker(self):
        # 价格都不可信时, 市场门拦没拦这一票已无意义 → 陈旧优先。
        # 且陈旧是每标的问题, 不能被 action_block 合并进"全市场"那一行
        t = sc.blocked_ticket("日线停在 2026-09-02", "全市场硬停牌")
        self.assertIn("2026-09-02", t["skip_reason"])
        self.assertTrue(t["stale_data"])
        self.assertFalse(sc._regime_halted(t))

    def test_regime_path_keeps_merge_flag(self):
        t = sc.blocked_ticket(None, "VX 全曲线倒挂")
        self.assertTrue(sc._regime_halted(t))


class TestCSPWindow(unittest.TestCase):
    def test_no_zone_never_opens(self):
        # 没有接货价就没有 CSP — 任何 regime 都一样 (ORCL 教训)
        for stage in ("NORMAL", "STAGE1", "STAGE1_DEEP", "STAGE2_WINDOW"):
            self.assertFalse(sc.csp_window_open(None, False, stage))

    def test_normal_needs_zone_proximity(self):
        self.assertTrue(sc.csp_window_open([80, 95], True, "NORMAL"))
        self.assertFalse(sc.csp_window_open([80, 95], False, "NORMAL"))

    def test_stage1_and_stage2_open_regardless_of_price(self):
        # 恐慌档 (既有) 和解除窗加成 (新增): 价格在带上方也出票 —
        # 行权价仍被接货带上沿硬约束, 年化不过线自然拦
        self.assertTrue(sc.csp_window_open([80, 95], False, "STAGE1"))
        self.assertTrue(sc.csp_window_open([80, 95], False, "STAGE1_DEEP"))
        self.assertTrue(sc.csp_window_open([80, 95], False, "STAGE2_WINDOW"))


class TestStage2LeapGate(unittest.TestCase):
    """dedup key 的烧毁不再由 gate 决定 — 调用方在**真票发出后**才写
    r[\"leap_window\"] (五轮评审: 之前在门口就烧, leap_ticket 一句
    \"财报 5 天后\"的临时 skip 就吞掉整个 10 天解除窗的补发;
    NORMAL 的 leap_pending 补偿从不护 STAGE2)。gate 只回答一件事:
    价格条件满足且本窗口还没出过真票。"""

    def test_want_while_blocked_key_survives(self):
        # halt/陈旧/票据级 skip 期间: want=True (⏸ 行可见), key 不烧 —
        # 次日 prev_leap_window 仍是 None, 同窗口内继续想出票
        self.assertTrue(sc.stage2_leap_gate(True, None, "2026-08-28"))
        self.assertTrue(sc.stage2_leap_gate(True, None, "2026-08-28"))

    def test_key_burned_after_real_ticket_dedups(self):
        # 真票发出当日调用方写入 leap_window=ep_end → 之后同窗口不再出
        self.assertFalse(sc.stage2_leap_gate(True, "2026-08-28", "2026-08-28"))

    def test_new_episode_new_key(self):
        # 上一窗口烧过的 key 不影响新 episode (ep_end 不同)
        self.assertTrue(sc.stage2_leap_gate(True, "2026-08-28", "2026-09-15"))

    def test_price_not_ok(self):
        self.assertFalse(sc.stage2_leap_gate(False, None, "2026-08-28"))


class TestActionBlockHaltDedup(unittest.TestCase):
    def _r(self, sym, **kw):
        base = {"symbol": sym, "error": None, "tech": {"close": 100},
                "notes": [], "state": "LEFT_ZONE", "leap": None, "csp": None,
                "iv30": None,
                "cfg": {"value_zone": [80, 95], "options": True}}
        base.update(kw)
        return base

    def test_regime_halt_merges_into_one_line(self):
        # 二轮评审 finding: 全市场硬停牌逐票重复 ~150 字长文 — 合并一行,
        # 全文只留在市场状态 ⛔ 行
        halt = {"skip_reason": "VX 期货全曲线倒挂 (M1 28.00 > M2 25.00) — 停开新票",
                "regime_halt": True}
        rs = [self._r("AAA", csp=dict(halt)),
              self._r("BBB", csp=dict(halt), leap=dict(halt)),
              self._r("CCC", state="UPTREND")]
        text = "\n".join(sc.action_block(rs))
        self.assertEqual(text.count("市场门拦下部分新票"), 1)
        # 三轮评审 (Copilot): VVIX 只拦 CSP、VX 开关下只拦 LEAP/spread —
        # 同一标的可以一边被拦一边有别的有效票, 汇总行不得写死"全市场停牌"
        self.assertNotIn("全市场", text)
        self.assertIn("AAA", text)
        self.assertIn("BBB", text)
        self.assertNotIn("VX 期货全曲线倒挂", text)   # 长文不进今日动作
        self.assertIn("其余今日无动作: CCC", text)

    def test_stale_symbols_surface_even_without_tickets(self):
        # 硬拦只在"本来就要出票"时才看得见 — 多数标的当天并不出票, 那时
        # 陈旧会完全静默, 而概览表照样印着过期收盘价 (实测: HOOD 价格陈旧
        # 16.5%, 报告里零提示)。陈旧必须无条件出现在"今日动作"那一屏
        rs = [self._r("AAA", stale_data=True), self._r("BBB")]
        text = "\n".join(sc.action_block(rs))
        self.assertIn("日线陈旧", text)
        self.assertIn("AAA", text)
        self.assertNotIn("其余今日无动作: AAA", text)   # 不能被算进"无动作"
        self.assertIn("BBB", text)

    def test_non_regime_skip_still_itemized(self):
        # 普通 skip (年化不足等) 照旧逐票 ⏸, 且 LEAP 行带工具前缀
        rs = [self._r("AAA", csp={"skip_reason": "年化仅 6.0%"},
                      leap={"skip_reason": "财报 2026-09-09 就在 6 天后"})]
        text = "\n".join(sc.action_block(rs))
        self.assertIn("⏸ **AAA** CSP: 年化仅", text)
        self.assertIn("⏸ **AAA** LEAP: 财报", text)
        self.assertNotIn("全市场硬停牌", text)


class TestCSPTicketZoneCap(unittest.TestCase):
    """CSP 的接货带上沿硬 cap — 整个 CSP 设计的唯一硬门 — 此前在
    csp_ticket 内零直接断言 (9/4 评审 D2 的 zone 特化落地)。合成链按
    BS 定价, 复用 TestRR25Snapshot 的 fake 基建路数。

    对 SETTINGS_DEFAULTS 的耦合余量 (改这些参数前先看这里):
    - test_strike_hard_capped: cap 87 必须真 binding (无 cap 时 delta 带
      自己选 88) — 选中的 86.5 档年化 ~11.9%, csp_min_annualized 上调到
      12+ 会误红本测试; sigma 调高不可行 (0.6 起 delta 带滑到 85 以下,
      cap 又不 binding)
    - test_thin_premium_skips 有 mid<0.20 与年化双门兜底, 对阈值不敏感
    - csp_dte_normal 必须仍含 21 DTE"""

    T_DTE = 21
    EXPIRIES = [("2026-10-02", 21)]

    def _cc(self, spot=100.0, sigma=0.50, oi=500):
        T = self.T_DTE / 365.0
        traded = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=1)
        rows = []
        for i in range(30):
            k = round(spot * (0.55 + 0.015 * i), 2)   # 55 … 98.5
            px = sc.bs_price(spot, k, T, sc.RATE, sigma, is_call=False)
            half = max(px * 0.02, 0.005)
            rows.append({"strike": k, "lastPrice": px, "lastTradeDate": traded,
                         "openInterest": oi, "bid": px - half, "ask": px + half})
        df = pd.DataFrame(rows)
        return _FakeCC(_FakeChain(pd.DataFrame([]), df),
                       expiries=list(self.EXPIRIES))

    def test_strike_hard_capped_at_zone_top(self):
        # cap 必须真 binding: 此 fixture 下无 cap 时 delta 带选 88.0
        # (> 87), 有 cap 时退到 86.5 — cap 被删掉或放松 (如 *1.05)
        # 本断言都会红。zone [80,95] 之类宽带是空转 pin: delta 带自己
        # 就选在 cap 之下, 删 cap 照样绿
        t = sc.csp_ticket(self._cc(), 100.0, None, "2026-11-20", "NORMAL",
                          [70.0, 87.0], sc.SETTINGS_DEFAULTS)
        self.assertNotIn("skip_reason", t)
        self.assertLessEqual(t["strike"], 87.0)

    def test_no_strike_under_cap_skips_whole_ticket(self):
        # zone 上沿低于链上全部行权价 → 整票 skip, 不是退而求其次选高 strike
        t = sc.csp_ticket(self._cc(), 100.0, None, "2026-11-20", "NORMAL",
                          [40.0, 50.0], sc.SETTINGS_DEFAULTS)
        self.assertIn("skip_reason", t)
        self.assertIn("上沿", t["skip_reason"])

    def test_thin_premium_skips(self):
        # 低 IV → 接货档年化过不了下限 → 拒票 (剧本: 改正股限价单)
        t = sc.csp_ticket(self._cc(sigma=0.10), 100.0, None, "2026-11-20",
                          "NORMAL", [80.0, 95.0], sc.SETTINGS_DEFAULTS)
        self.assertIn("skip_reason", t)
        self.assertIn("太薄", t["skip_reason"])

    def test_cheap_mid_skip_does_not_blame_annualized(self):
        # 低价股: 年化过线、只是 mid < csp_min_mid (12-08 SOFI 11P @0.15 年化 21%) —
        # 原因要写 mid, 不能写"年化仅 21.2% (< 10%)"
        t = sc.csp_ticket(self._cc(spot=10.0, sigma=0.60), 10.0, None, "2026-11-20",
                          "NORMAL", [8.0, 9.5], sc.SETTINGS_DEFAULTS)
        self.assertIn("权利金 0.", t["skip_reason"])
        self.assertIn("单张权利金太小", t["skip_reason"])
        self.assertNotIn("年化仅", t["skip_reason"])

    def test_earnings_inside_window_blocks(self):
        # short 不跨财报: 窗口内唯一到期日在财报之后 → 整票 skip
        t = sc.csp_ticket(self._cc(), 100.0, None, "2026-09-20", "NORMAL",
                          [80.0, 95.0], sc.SETTINGS_DEFAULTS)
        self.assertIn("skip_reason", t)
        self.assertIn("财报", t["skip_reason"])


class TestLoadConfig(unittest.TestCase):
    """配置错误要在装载时炸 (zone 评审): 字符串 zone 此前能穿过校验,
    运行期变成被宽 except 吞掉的 TypeError; 拼错的键静默落回默认值;
    [tickers.spcx]+[tickers.SPCX] 合法共存, upper() 后 last-wins 丢条目。"""

    def _load(self, text):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "watchlist.toml"
            p.write_text(text, encoding="utf-8")
            return sc.load_config(p)

    def test_valid_config_loads_and_normalizes_zone(self):
        s, t = self._load(
            "[settings]\nnear_zone_pct = 4.0\n"
            "[tickers.rklb]\nhigh_beta = true\nvalue_zone = [45, 57.5]\n")
        self.assertEqual(s["near_zone_pct"], 4.0)
        self.assertEqual(t["RKLB"]["value_zone"], [45.0, 57.5])
        self.assertIsInstance(t["RKLB"]["value_zone"][0], float)

    def test_repo_watchlist_still_loads(self):
        # 白名单/类型门不得误伤真实配置文件
        s, t = sc.load_config()
        self.assertTrue(t)

    def test_unknown_settings_key_raises(self):
        # 已知 D1: vvix_halt 拼成 vivx_halt → 默认值顶着你以为改过的名字生效
        with self.assertRaises(ValueError):
            self._load("[settings]\nvivx_halt = 105\n[tickers.QQQ]\n")

    def test_settings_value_type_gated(self):
        # TOML 引号手滑: 键名合法、值是字符串 — 会在 render_open 的
        # abs(gap) >= s[...] 处裸崩 (宽 except 之外), 无报告无邮件
        with self.assertRaises(ValueError):
            self._load('[settings]\ngap_alert_pct = "1.5"\n[tickers.QQQ]\n')
        with self.assertRaises(ValueError):
            self._load("[settings]\nvvix_halt = true\n[tickers.QQQ]\n")
        with self.assertRaises(ValueError):
            self._load("[settings]\ncsp_dte_normal = [12]\n[tickers.QQQ]\n")
        # int 给 float 键是合法宽容 (TOML 里 5 与 5.0 都常见)
        s, _ = self._load("[settings]\nnear_zone_pct = 5\n[tickers.QQQ]\n")
        self.assertEqual(s["near_zone_pct"], 5)

    def test_unknown_ticker_key_raises(self):
        with self.assertRaises(ValueError):
            self._load("[tickers.QQQ]\nvalue_zon = [600, 700]\n")

    def test_string_zone_raises(self):
        with self.assertRaises(ValueError):
            self._load('[tickers.GOOG]\nvalue_zone = ["315", "340"]\n')

    def test_scalar_zone_raises_valueerror_not_typeerror(self):
        # 旧代码在 len(int) 处裸崩 TypeError, 整个 load 无提示炸掉
        with self.assertRaises(ValueError):
            self._load("[tickers.GOOG]\nvalue_zone = 315\n")

    def test_bool_zone_raises(self):
        with self.assertRaises(ValueError):
            self._load("[tickers.GOOG]\nvalue_zone = [true, 340]\n")

    def test_nonfinite_zone_raises(self):
        with self.assertRaises(ValueError):
            self._load("[tickers.GOOG]\nvalue_zone = [315, inf]\n")
        with self.assertRaises(ValueError):
            self._load("[tickers.GOOG]\nvalue_zone = [nan, 340]\n")

    def test_reversed_or_nonpositive_zone_raises(self):
        with self.assertRaises(ValueError):
            self._load("[tickers.GOOG]\nvalue_zone = [340, 315]\n")
        with self.assertRaises(ValueError):
            self._load("[tickers.GOOG]\nvalue_zone = [0, 340]\n")

    def test_nonfinite_settings_raise(self):
        # PR #10 评审: TOML 的 nan 是合法 float, 而 nan 参与的比较恒为
        # False — near_zone_pct = nan 会让 NEAR_ZONE 永远不成立, 报告
        # 照出、零错误, 信号静默消失
        with self.assertRaises(ValueError):
            self._load("[settings]\nnear_zone_pct = nan\n[tickers.QQQ]\n")
        with self.assertRaises(ValueError):
            self._load("[settings]\nvvix_halt = inf\n[tickers.QQQ]\n")
        with self.assertRaises(ValueError):
            self._load("[settings]\ncsp_dte_normal = [nan, 31]\n"
                       "[tickers.QQQ]\n")

    def test_ticker_value_types_gated(self):
        # options = "false" 是合法 TOML 字符串且非空为真 — 想关期权票,
        # 结果照常抓链出票, 与配置意图相反
        with self.assertRaises(ValueError):
            self._load('[tickers.QQQ]\noptions = "false"\n')
        with self.assertRaises(ValueError):
            self._load('[tickers.QQQ]\nhigh_beta = "true"\n')
        with self.assertRaises(ValueError):
            self._load("[tickers.QQQ]\nkind = 123\n")
        with self.assertRaises(ValueError):
            self._load("[tickers.QQQ]\ntwo_x = 2\n")

    def test_unknown_kind_raises(self):
        # kind 只在相等比较里出现: "ETF" 静默退化成个股 LEAP delta 带,
        # 并让 ETF/index 的财报豁免失效
        with self.assertRaises(ValueError):
            self._load('[tickers.QQQ]\nkind = "ETF"\n')
        _, tk = self._load('[tickers.QQQ]\nkind = "index"\n')
        self.assertEqual(tk["QQQ"]["kind"], "index")

    def test_unknown_toplevel_table_raises(self):
        # [setting] 手滑: 整段阈值连同你以为改过的每个键被静默忽略
        with self.assertRaises(ValueError):
            self._load("[setting]\nnear_zone_pct = 4.0\n[tickers.QQQ]\n")
        with self.assertRaises(ValueError):
            self._load('[ticker.QQQ]\nkind = "index"\n')

    def test_case_collision_raises(self):
        with self.assertRaises(ValueError):
            self._load("[tickers.spcx]\noptions = false\n"
                       "[tickers.SPCX]\nkind = \"stock\"\n")

    def test_empty_tickers_raises(self):
        with self.assertRaises(ValueError):
            self._load("[settings]\nnear_zone_pct = 5.0\n")

    def test_zone_asof_accepted_and_normalized(self):
        _, t = self._load('[tickers.NVDA]\nvalue_zone = [185, 205]\n'
                          'zone_asof = "2026-09-05"\n')
        self.assertEqual(t["NVDA"]["zone_asof"], "2026-09-05")
        # TOML 裸日期 (无引号) 解析成 date 对象 — 同样归一成 ISO 字符串
        _, t = self._load("[tickers.NVDA]\nvalue_zone = [185, 205]\n"
                          "zone_asof = 2026-09-05\n")
        self.assertEqual(t["NVDA"]["zone_asof"], "2026-09-05")
        # TOML 裸 datetime (带时间) 是 datetime 对象 — isinstance 分支
        # 顺序 (datetime 先于 date) 的 pin
        _, t = self._load("[tickers.NVDA]\nvalue_zone = [185, 205]\n"
                          "zone_asof = 2026-09-05T10:00:00\n")
        self.assertEqual(t["NVDA"]["zone_asof"], "2026-09-05")

    def test_zone_asof_without_zone_raises(self):
        with self.assertRaisesRegex(ValueError, "只在设了 value_zone"):
            self._load('[tickers.NVDA]\nzone_asof = "2026-09-05"\n')

    def test_zone_asof_bad_format_raises(self):
        with self.assertRaisesRegex(ValueError, "必须是日期"):
            self._load('[tickers.NVDA]\nvalue_zone = [185, 205]\n'
                       'zone_asof = "09/05/2026"\n')

    def test_zone_asof_future_raises(self):
        # 年份 typo (2026→2062) 会同时静默废掉超龄提醒与拆股检测
        with self.assertRaisesRegex(ValueError, "在未来"):
            self._load('[tickers.NVDA]\nvalue_zone = [185, 205]\n'
                       'zone_asof = "2062-09-05"\n')


class TestZoneWatchScaffold(unittest.TestCase):
    """zone 生命周期监控脚手架: sig 身份 / ref 自校准基准 / 提示频控 /
    超龄提醒 / state.json 携带 (zone 评审: AAPL 旧带带着自己写在 notes
    里的过时警告烂了 26 天, 因为 notes 是 write-only 字段)。"""

    S = sc.SETTINGS_DEFAULTS

    def test_no_zone_no_watch(self):
        w, notes = sc.zone_watch_update(None, close=100.0, zone=None,
                                        zone_asof=None,
                                        today_iso="2026-09-07", s=self.S)
        self.assertIsNone(w)
        self.assertEqual(notes, [])

    def test_init_captures_sig_and_ref(self):
        w, _ = sc.zone_watch_update(None, close=230.36, zone=[185.0, 205.0],
                                    zone_asof="2026-09-05",
                                    today_iso="2026-09-07", s=self.S)
        self.assertEqual(w["sig"], sc.zone_sig([185.0, 205.0], "2026-09-05"))
        self.assertAlmostEqual(w["ref_pct"], (230.36 / 205 - 1) * 100,
                               places=6)

    def test_ref_floored_at_zero_inside_zone(self):
        w, _ = sc.zone_watch_update(None, close=335.31, zone=[315.0, 340.0],
                                    zone_asof="2026-09-05",
                                    today_iso="2026-09-07", s=self.S)
        self.assertEqual(w["ref_pct"], 0.0)

    def test_sig_change_resets_flags(self):
        prev = {"sig": "185-205@2026-09-05", "ref_pct": 12.4,
                "flags": {"age": "2026-11-10"}}
        w, _ = sc.zone_watch_update(prev, close=230.0, zone=[185.0, 210.0],
                                    zone_asof="2026-11-15",
                                    today_iso="2026-11-16", s=self.S)
        self.assertEqual(w["sig"], sc.zone_sig([185.0, 210.0], "2026-11-15"))
        self.assertEqual(w["flags"], {})

    def test_age_reminder_fires_and_repeats_weekly(self):
        zone = [185.0, 205.0]
        w, notes = sc.zone_watch_update(None, close=230.0, zone=zone,
                                        zone_asof="2026-09-05",
                                        today_iso="2026-11-05", s=self.S)
        self.assertTrue(any("复核" in n for n in notes))     # 61 天 > 60
        w, notes2 = sc.zone_watch_update(w, close=230.0, zone=zone,
                                         zone_asof="2026-09-05",
                                         today_iso="2026-11-06", s=self.S)
        self.assertEqual(notes2, [])                          # 频控: 次日静默
        _, notes3 = sc.zone_watch_update(w, close=230.0, zone=zone,
                                         zone_asof="2026-09-05",
                                         today_iso="2026-11-12", s=self.S)
        self.assertTrue(any("复核" in n for n in notes3))     # 7 天后重复

    def test_fresh_zone_is_silent(self):
        _, notes = sc.zone_watch_update(None, close=230.0,
                                        zone=[185.0, 205.0],
                                        zone_asof="2026-09-05",
                                        today_iso="2026-09-07", s=self.S)
        self.assertEqual(notes, [])

    def test_no_asof_hint_once_per_sig(self):
        zone = [45.0, 57.5]
        w, notes = sc.zone_watch_update(None, close=64.0, zone=zone,
                                        zone_asof=None,
                                        today_iso="2026-09-07", s=self.S)
        self.assertTrue(any("zone_asof" in n for n in notes))
        _, notes2 = sc.zone_watch_update(w, close=64.0, zone=zone,
                                         zone_asof=None,
                                         today_iso="2026-10-07", s=self.S)
        self.assertEqual(notes2, [])          # 只提示一次, 一个月后也不再提

    def test_persisted_state_carries_watch(self):
        watch = {"sig": sc.zone_sig([45.0, 57.5], "2026-09-05"),
                 "ref_pct": 11.8, "flags": {}}
        entry = sc.next_persisted_state(
            {}, {"state": "PULLBACK", "zone_watch": watch}, "2026-09-07")
        self.assertEqual(entry["zone_watch"], watch)
        entry2 = sc.next_persisted_state(
            {"zone_watch": watch},
            {"state": "PULLBACK", "zone_watch": None}, "2026-09-08")
        self.assertNotIn("zone_watch", entry2)   # zone 删掉 → watch 消失

    def test_analyze_ticker_wires_watch(self):
        cfg = {**sc.TICKER_DEFAULTS, "value_zone": [45.0, 57.5],
               "zone_asof": "2026-09-05"}
        r = sc.analyze_ticker("XX", cfg, _ohlcv_downtrend(50.0), {},
                              {"stage": "NORMAL"}, sc.SETTINGS_DEFAULTS,
                              "close", fetch_options=False)
        self.assertEqual(r["zone_watch"]["sig"],
                         sc.zone_sig([45.0, 57.5], "2026-09-05"))

    def test_legacy_watch_missing_ref_self_heals(self):
        # 手编/损坏的 state.json 丢了 ref_pct — 按当日距离重锚, 不 KeyError
        w, _ = sc.zone_watch_update(
            {"sig": sc.zone_sig([45.0, 57.5], "2026-09-05")},
                                    close=64.0, zone=[45.0, 57.5],
                                    zone_asof="2026-09-05",
                                    today_iso="2026-09-08", s=self.S)
        self.assertAlmostEqual(w["ref_pct"], (64.0 / 57.5 - 1) * 100,
                               places=6)

    def test_open_pass_computes_watch_but_suppresses_notes(self):
        # zone_asof 用永久超龄的 2020 日期绕开 datetime.now 注入问题:
        # open pass 要携带 watch (持久化老坑) 但不出 notes (open 报告
        # 不渲染 notes, 且计数/提示以收盘为准); close pass 出提示
        cfg = {**sc.TICKER_DEFAULTS, "value_zone": [45.0, 57.5],
               "zone_asof": "2020-01-01"}
        r_open = sc.analyze_ticker("XX", cfg, _ohlcv_downtrend(50.0), {},
                                   {"stage": "NORMAL"}, sc.SETTINGS_DEFAULTS,
                                   "open", fetch_options=False)
        self.assertIsNotNone(r_open["zone_watch"])
        self.assertFalse(any("复核" in n for n in r_open["notes"]))
        r_close = sc.analyze_ticker("XX", cfg, _ohlcv_downtrend(50.0), {},
                                    {"stage": "NORMAL"}, sc.SETTINGS_DEFAULTS,
                                    "close", fetch_options=False)
        self.assertTrue(any("复核" in n for n in r_close["notes"]))


class TestZoneDrift(unittest.TestCase):
    """漂移检测: 上沿自校准阈值 max(基线 15%, 校准日 ref+8pts) × 连续
    zone_drift_run 个收盘; 下沿连续 run 个收盘或单日深破 -10% →
    "论点检查"升格"zone 重锚"。

    机制测试用 run=3 的显式 settings (与默认值解耦 — 调 run 参数不该
    红一片); AAPL 回代与 15 组新 zone 全量回放钉真实默认值 — 那两组是
    校准回归 pin, 默认值动了就应该红。"""

    S = sc.SETTINGS_DEFAULTS
    S3 = {**sc.SETTINGS_DEFAULTS, "zone_drift_run": 3}
    D0 = "2026-09-07"          # 周一

    def _seq(self, zone, asof, closes, s):
        """按**交易日**喂收盘序列 -> (最终 watch, [(idx, notes)]) —
        run 计的是收盘数、频控 7 天计的是日历日, 生产里两种计数并存,
        测试用 bdate 推进才分得开。"""
        days = pd.bdate_range(self.D0, periods=len(closes))
        w, fired = None, []
        for i, c in enumerate(closes):
            w, notes = sc.zone_watch_update(
                w, close=c, zone=zone, zone_asof=asof,
                today_iso=days[i].date().isoformat(), s=s)
            if notes:
                fired.append((i, notes))
        return w, fired

    def test_upper_drift_needs_consecutive_closes(self):
        # 校准日 close 100 (ref +5.3% → 阈值 15), 随后 +16.8% 三连
        closes = [100.0] + [111.0] * 3
        _, fired = self._seq([80.0, 95.0], "2026-09-05", closes, self.S3)
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0][0], 3)
        self.assertTrue(any("过时" in n for n in fired[0][1]))

    def test_upper_drift_interrupted_run_resets(self):
        closes = [100.0] + [111.0] * 2 + [100.0] + [111.0] * 2
        _, fired = self._seq([80.0, 95.0], "2026-09-05", closes, self.S3)
        self.assertEqual(fired, [])            # 两段 2 连都不够 3

    def test_upper_drift_repeats_weekly_while_sustained(self):
        # 持续漂移: 首发后按日历日周频重复 (7 日历日 ≈ 5 个交易日)
        closes = [100.0] + [111.0] * 12
        _, fired = self._seq([80.0, 95.0], "2026-09-05", closes, self.S3)
        idxs = [i for i, _ in fired]
        self.assertEqual(len(idxs), 2)
        self.assertEqual(idxs[0], 3)
        days = pd.bdate_range(self.D0, periods=len(closes))
        self.assertGreaterEqual((days[idxs[1]] - days[idxs[0]]).days, 7)

    def test_upper_drift_rearms_after_dip(self):
        # 首发 → 回落 (run 清零, flag 摘除) → 再漂移: 新一轮不等 7 天
        closes = [100.0] + [111.0] * 3 + [100.0] + [111.0] * 3
        _, fired = self._seq([80.0, 95.0], "2026-09-05", closes, self.S3)
        self.assertEqual([i for i, _ in fired], [3, 7])

    def test_deep_band_silent_flat_replay(self):
        # AAPL 新带风格: 校准日就 +18.5% — ref 自校准把阈值抬到 26.5,
        # 横盘 run+2 个收盘全程静默 (裸 15% 阈值会在第 run 个收盘误报)
        _, fired = self._seq([240.0, 270.0], "2026-09-05",
                             [319.97] * 5, self.S3)
        self.assertEqual(fired, [])

    def test_aapl_old_band_replay_fires_day_ten(self):
        # 真实默认值回代: 旧带 [176,264] 首见 close 290 (ref +9.8% →
        # 阈值 17.8), 涨到 313 (+18.6%) 后第 10 个超阈收盘报警 —
        # 早于人工发现 ~3 周
        closes = [290.0] + [313.0] * 12
        _, fired = self._seq([176.0, 264.0], None, closes, self.S)
        drift = [(i, n) for i, n in fired if any("过时" in x for x in n)]
        self.assertEqual(len(drift), 1)
        self.assertEqual(drift[0][0], 10)

    def test_floor_break_consecutive_closes_escalates(self):
        closes = [50.0] + [43.0] * 3           # 破下沿但不深 (-4.4%)
        _, fired = self._seq([45.0, 57.5], "2026-09-05", closes, self.S3)
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0][0], 3)
        self.assertTrue(any("重锚" in n for n in fired[0][1]))

    def test_instant_deep_floor_break_fires_same_day(self):
        closes = [50.0, 40.0]                  # 40 < 45×0.9=40.5 → 当日升格
        _, fired = self._seq([45.0, 57.5], "2026-09-05", closes, self.S3)
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0][0], 1)
        self.assertTrue(any("深破" in n for n in fired[0][1]))

    def test_floor_recovery_resets_run(self):
        closes = [43.0] * 2 + [50.0] + [43.0] * 2
        _, fired = self._seq([45.0, 57.5], "2026-09-05", closes, self.S3)
        self.assertEqual(fired, [])

    def test_all_15_new_zones_full_replay_silent(self):
        # 2026-09-05 校准的 15 组 (spot, zone) 按校准价横盘 run+2 个收盘
        # 全量回放 — 必须全程静默。这是自校准设计的真正回归 pin: 裸 15%
        # 阈值的实现会在 HOOD (+16.3%) 与 AAPL (+18.5%) 两行的第 run 个
        # 收盘出声 (单日单次调用对 run 门永远静默, 测不出任何东西)
        table = [
            (718.96, [635.0, 685.0]), (230.36, [185.0, 205.0]),
            (64.26, [45.0, 57.5]), (335.31, [315.0, 340.0]),
            (406.77, [365.0, 385.0]), (499.70, [380.0, 440.0]),
            (18.22, [13.0, 16.0]), (122.11, [85.0, 105.0]),
            (281.86, [220.0, 260.0]), (428.91, [325.0, 390.0]),
            (354.08, [260.0, 320.0]), (319.97, [240.0, 270.0]),
            (366.70, [320.0, 365.0]), (59.69, [45.0, 55.0]),
            (147.95, [105.0, 135.0]),
        ]
        n = self.S["zone_drift_run"] + 2
        for spot, zone in table:
            _, fired = self._seq(zone, "2026-09-05", [spot] * n, self.S)
            self.assertEqual(fired, [], f"{zone} @ {spot}")


class TestZoneRefFromHist(unittest.TestCase):
    """确定性 ref: state.json 删除/换机器重建时, 漂移基准从 hist 里按
    zone_asof 当日收盘复现 — 已漂移的 zone 不会被"重新校准"成永久静默。"""

    def test_ref_at_asof_close(self):
        hist = _ohlcv_downtrend(50.0)              # 单调下行收 50
        asof = hist.index[-11].date().isoformat()  # 10 根前, close = 55
        ref = sc.zone_ref_from_hist(hist, [30.0, 40.0], asof)
        self.assertAlmostEqual(ref, (55.0 / 40.0 - 1) * 100, places=6)

    def test_ref_none_when_underivable(self):
        hist = _ohlcv_downtrend(50.0)
        self.assertIsNone(sc.zone_ref_from_hist(hist, [30.0, 40.0], None))
        self.assertIsNone(
            sc.zone_ref_from_hist(hist, [30.0, 40.0], "2020-01-01"))
        self.assertIsNone(sc.zone_ref_from_hist(None, [30.0, 40.0],
                                                "2026-06-01"))

    def test_state_rebuild_does_not_grandfather_drift(self):
        # 灾后重建场景: 价已 +18.6% 时新建 watch。无 ref_hint (首见收盘
        # 口径) 会把 ref 重置成 18.6 → 阈值 26.6 → 永久静默; 带 hist
        # 推导的 ref_hint (+9.8%) 阈值仍 17.8 → 第 run 个收盘照样报
        s3 = {**sc.SETTINGS_DEFAULTS, "zone_drift_run": 3}
        zone = [176.0, 264.0]

        def replay(ref_hint):
            w, out = None, []
            for i, day in enumerate(("2026-09-07", "2026-09-08",
                                     "2026-09-09", "2026-09-10")):
                w, notes = sc.zone_watch_update(
                    w, close=313.0, zone=zone, zone_asof="2026-08-09",
                    today_iso=day, s=s3, ref_hint=ref_hint)
                out += notes
            return out

        self.assertTrue(any("过时" in n for n in replay(9.85)))
        self.assertFalse(any("过时" in n for n in replay(None)))


class TestActionBlockFloorTag(unittest.TestCase):
    """zone 评审: 破下沿铸出的 CSP 票在第一屏的 🔵 行必须自带论点检查前置
    — 原实现的 SELL 行不携带任何 note, 警告只可能藏在详情区。"""

    CSP = {"exp": "2026-10-02", "strike": 50.0, "mid": 0.60, "delta": 0.12,
           "annualized_pct": 15.0}

    def _r(self, **kw):
        base = {"symbol": "RKLB", "error": None, "tech": {"close": 40.0},
                "notes": [], "state": "LEFT_ZONE", "leap": None,
                "csp": dict(self.CSP), "iv30": None,
                "cfg": {"value_zone": [45.0, 57.5], "options": True}}
        base.update(kw)
        return base

    def test_below_floor_prefixes_sell_line(self):
        text = "\n".join(sc.action_block([self._r(below_floor=True)]))
        self.assertIn("破下沿", text)
        self.assertIn("论点检查", text)
        self.assertIn("SELL 2026-10-02 50P", text)

    def test_in_zone_sell_line_unprefixed(self):
        text = "\n".join(sc.action_block(
            [self._r(below_floor=False, tech={"close": 50.0})]))
        self.assertNotIn("破下沿", text)
        self.assertIn("SELL 2026-10-02 50P", text)

    def test_leap_line_carries_floor_tag(self):
        # CONFIRMED+破下沿可达 (深跌后不再新低+突破前20日高即三选二) —
        # 开新多头的论点检查分量不低于卖 put, 🟢 行同样带前置
        leap = {"exp": "2028-01-21", "strike": 30.0, "mid": 12.0,
                "delta": 0.80}
        text = "\n".join(sc.action_block(
            [self._r(below_floor=True, csp=None, leap=leap)]))
        self.assertIn("🟢", text)
        self.assertIn("破下沿", text)

    def test_ladder_only_below_floor_gets_standalone_warning(self):
        # DRAM/SPCX 场景 (options=false 只有分批档): 破下沿恰是剧本要求
        # 论点检查的日子, 不能被第一屏归进"其余今日无动作"
        r = self._r(below_floor=True, csp=None,
                    ladder=[57.5, 45.0, 36.9],
                    cfg={"value_zone": [45.0, 57.5], "options": False})
        text = "\n".join(sc.action_block([r]))
        self.assertIn("已破价值区下沿", text)
        self.assertNotIn("其余今日无动作", text)

    def test_csp_skipped_below_floor_gets_standalone_warning(self):
        # CSP 被 skip (权利金太薄) 时 ⏸ 行原文是"改正股限价单" — 破下沿
        # 当天这等于催继续摊, 独立 ⚠️ 行必须在场
        r = self._r(below_floor=True,
                    csp={"skip_reason": "接货档权利金太薄: 年化仅 4.1%"})
        text = "\n".join(sc.action_block([r]))
        self.assertIn("已破价值区下沿", text)


class TestFinishCSPFloorNote(unittest.TestCase):
    """_finish_csp: 现价破 zone 下沿时票面第一条 note = 论点检查前置。"""

    C = {"exp": "2026-10-02", "dte": 21, "strike": 34.0, "mid": 0.50,
         "src": "live", "iv": 0.8, "delta": 0.12, "oi": 500,
         "spread_pct": 4.0}

    def test_below_floor_prepends_thesis_check(self):
        t = sc._finish_csp(dict(self.C), spot=40.0, s=sc.SETTINGS_DEFAULTS,
                           zone=[45.0, 57.5], panic=False, extra_notes=[])
        self.assertTrue(t["notes"])
        self.assertIn("论点", t["notes"][0])
        self.assertIn("下沿", t["notes"][0])

    def test_in_zone_no_floor_note(self):
        t = sc._finish_csp(dict(self.C), spot=50.0, s=sc.SETTINGS_DEFAULTS,
                           zone=[45.0, 57.5], panic=False, extra_notes=[])
        self.assertFalse(any("下沿" in n for n in t["notes"]))

    def test_no_zone_no_floor_note(self):
        t = sc._finish_csp(dict(self.C), spot=40.0, s=sc.SETTINGS_DEFAULTS,
                           zone=None, panic=False, extra_notes=[])
        self.assertFalse(any("下沿" in n for n in t["notes"]))


class TestRenderOpenZoneAlert(unittest.TestCase):
    """开盘 pass 的价值区警报: 破下沿 ≠ 在价值区内 — 原实现对两种情形
    同一句"核对 CSP 挂单/接货档位", 对破下沿的标的是在催继续摊。"""

    REGIME = {"vix": 15.0, "vix3m": 17.0, "ratio": 0.882, "vxn": None,
              "as_of": "2026-09-04", "source": "CBOE", "stage": "NORMAL",
              "vx": {}, "vvix": {}, "move": {}, "stale_days": 0,
              "last_episode": None, "crossed_up": False,
              "crossed_down": False}

    def _r(self, sym, close, zone):
        return {"symbol": sym, "error": None, "earnings": "",
                "prev_state": "UPTREND", "notes": [],
                "tech": {"close": close, "sma20": close, "gap_pct": 0.0,
                         "change_pct": 0.0},
                "cfg": {"value_zone": zone, "options": True}}

    def _render(self, r):
        now = datetime(2026, 9, 4, 9, 45, tzinfo=sc.ET)
        return sc.render_open([r], dict(self.REGIME), now,
                              sc.SETTINGS_DEFAULTS)

    def test_below_floor_says_thesis_check_not_buy(self):
        text = self._render(self._r("RKLB", 40.0, [45.0, 57.5]))
        self.assertIn("已跌破价值区下沿", text)
        self.assertIn("论点", text)
        self.assertNotIn("核对 CSP 挂单", text)

    def test_in_zone_still_prompts_orders(self):
        text = self._render(self._r("GOOG", 335.31, [315.0, 340.0]))
        self.assertIn("在价值区内", text)
        self.assertIn("核对 CSP 挂单", text)


def _split(row: str) -> list[str]:
    return [c.strip() for c in row.strip().strip("|").split("|")]


def _ohlcv_downtrend(last_close: float, n: int = 70,
                     split=None) -> pd.DataFrame:
    """单调下行、收在 last_close 的合成 OHLCV — 喂 technical_snapshot 够用。
    split=(距最后一根的交易日数, 比率) 时附带 Stock Splits 列 (模拟
    batch_history 的 actions=True)。"""
    idx = pd.bdate_range("2026-05-01", periods=n)
    c = pd.Series([last_close + (n - 1 - i) * 0.5 for i in range(n)],
                  index=idx, dtype=float)
    df = pd.DataFrame({"Open": c, "High": c * 1.01, "Low": c * 0.99,
                       "Close": c, "Volume": 1_000_000.0}, index=idx)
    if split is not None:
        days_ago, ratio = split
        col = pd.Series(0.0, index=idx)
        col.iloc[-1 - days_ago] = ratio
        df["Stock Splits"] = col
    return df


class TestPrevStateWritten(unittest.TestCase):
    """写进结果 JSON 的 prev_state: 手机动态拿它和 state 比, 不同就报一条状态变化。"""

    def _run(self, prev, hist=None):
        return sc.analyze_ticker("XX", dict(sc.TICKER_DEFAULTS),
                                 _ohlcv_downtrend(50.0) if hist is None else hist,
                                 prev, {"stage": "NORMAL"}, sc.SETTINGS_DEFAULTS,
                                 "close", fetch_options=False)

    def test_first_scan_has_no_previous_state(self):
        # 早就在20日线下的票今天才加进名单: 今天没有发生"跌破"
        r = self._run({})
        self.assertEqual(r["state"], "PULLBACK")
        self.assertIsNone(r["prev_state"])

    def test_first_scan_is_classified_as_before(self):
        # 只改写出去的值: 状态和提示与"上次是 UPTREND"时一样
        a, b = self._run({}), self._run({"state": "UPTREND"})
        self.assertEqual((a["state"], a["notes"]), (b["state"], b["notes"]))
        self.assertEqual(b["prev_state"], "UPTREND")

    def test_known_previous_state_is_passed_through(self):
        r = self._run({"state": "TREND"})
        self.assertEqual((r["state"], r["prev_state"]), ("PULLBACK", "TREND"))
        self.assertTrue(any("右侧止损触发" in n for n in r["notes"]))


class TestAnalyzeTickerBelowFloor(unittest.TestCase):
    """below_floor 旗标的生产端接线 (fetch_options=False 纯离线路径)。
    消费端 (action_block) 只用 .get() — 生产端键名/逻辑被挪走时 get 会
    静默吞掉, 第一屏 ⚠️ 整体消失而全套件保绿, 必须钉住生产端本身。"""

    def _run(self, close, zone):
        cfg = {**sc.TICKER_DEFAULTS, "value_zone": zone}
        return sc.analyze_ticker("XX", cfg, _ohlcv_downtrend(close), {},
                                 {"stage": "NORMAL"}, sc.SETTINGS_DEFAULTS,
                                 "close", fetch_options=False)

    def test_flag_and_note_below_floor(self):
        r = self._run(40.0, [45.0, 57.5])
        self.assertTrue(r["below_floor"])
        self.assertTrue(any("下沿" in n for n in r["notes"]))

    def test_flag_false_in_zone(self):
        r = self._run(50.0, [45.0, 57.5])
        self.assertFalse(r["below_floor"])
        self.assertFalse(any("下沿" in n for n in r["notes"]))

    def test_flag_false_without_zone(self):
        r = self._run(40.0, None)
        self.assertFalse(r["below_floor"])


class TestSplitAfter(unittest.TestCase):
    """拆股检测: auto_adjust 让价格自洽而手工 zone 死掉 — zone 评审认定的
    唯一"一夜致死"路径。"""

    def test_no_split_column_none(self):
        self.assertIsNone(sc.split_after(_ohlcv_downtrend(50.0), "2026-01-01"))
        self.assertIsNone(sc.split_after(None, "2026-01-01"))

    def test_split_after_asof_detected(self):
        out = sc.split_after(_ohlcv_downtrend(50.0, split=(5, 10.0)),
                             "2026-01-01")
        self.assertIsNotNone(out)
        self.assertEqual(out[1], 10.0)

    def test_split_before_asof_ignored(self):
        hist = _ohlcv_downtrend(50.0, split=(60, 10.0))
        asof = hist.index[-30].date().isoformat()   # 重锚发生在拆股之后
        self.assertIsNone(sc.split_after(hist, asof))

    def test_no_asof_uses_fallback_window(self):
        self.assertIsNotNone(
            sc.split_after(_ohlcv_downtrend(50.0, split=(5, 4.0)), None))
        self.assertIsNone(     # ~2 个月前的拆股不在 30 日保守窗内
            sc.split_after(_ohlcv_downtrend(50.0, split=(45, 4.0)), None))

    def test_tz_aware_index(self):
        # 生产 hist 的 index 可能是交易所本地时区的 tz-aware Timestamp
        hist = _ohlcv_downtrend(50.0, split=(5, 10.0))
        hist.index = hist.index.tz_localize("America/New_York")
        self.assertIsNotNone(sc.split_after(hist, "2026-01-01"))

    def test_multi_split_returns_latest(self):
        hist = _ohlcv_downtrend(50.0, split=(20, 2.0))
        hist.loc[hist.index[-6], "Stock Splits"] = 10.0
        out = sc.split_after(hist, "2026-01-01")
        self.assertEqual(out[1], 10.0)


class TestZoneInvalidOnSplit(unittest.TestCase):
    def _run(self, split):
        cfg = {**sc.TICKER_DEFAULTS, "value_zone": [45.0, 57.5],
               "zone_asof": "2026-05-10"}
        return sc.analyze_ticker(
            "XX", cfg, _ohlcv_downtrend(50.0, split=split), {},
            {"stage": "NORMAL"}, sc.SETTINGS_DEFAULTS, "close",
            fetch_options=False)

    def test_split_invalidates_zone(self):
        r = self._run((5, 10.0))
        self.assertIn("拆股", r["zone_invalid"])
        self.assertTrue(any("作废" in n for n in r["notes"]))
        # 分析已按无 zone 跑: 不打左侧标签、无下沿旗标、watch 清空;
        # 粘性标记已铸造 (随 next_persisted_state 入 state.json)
        self.assertEqual(r["state"], "PULLBACK")
        self.assertFalse(r["below_floor"])
        self.assertIsNone(r["zone_watch"])
        self.assertEqual(r["zone_split"]["sig"],
                         sc.zone_sig([45.0, 57.5], "2026-05-10"))

    def test_no_split_zone_intact(self):
        r = self._run(None)
        self.assertIsNone(r.get("zone_invalid"))
        self.assertEqual(r["state"], "LEFT_ZONE")

    def test_invalidation_sticky_after_window(self):
        # 事件已滑出检测窗 (hist 里无 split 行) 但 state 里有粘性标记 →
        # 仍作废: 无 zone_asof 的标的不会在 30 日 fallback 窗过后静默复活
        cfg = {**sc.TICKER_DEFAULTS, "value_zone": [45.0, 57.5]}
        prev = {"zone_split": {"sig": sc.zone_sig([45.0, 57.5], None),
                               "info": "拆股 10:1 @ 2026-06-15"}}
        r = sc.analyze_ticker("XX", cfg, _ohlcv_downtrend(5.0), prev,
                              {"stage": "NORMAL"}, sc.SETTINGS_DEFAULTS,
                              "close", fetch_options=False)
        self.assertIn("拆股", r["zone_invalid"])
        self.assertEqual(r["zone_split"], prev["zone_split"])
        self.assertNotEqual(r["state"], "LEFT_ZONE")

    def test_reanchor_clears_sticky_invalidation(self):
        # 重锚 (区间数值变 → sig 变) → 标记不认: zone 恢复生效, r 不再
        # 携带 zone_split (next_persisted_state 里键自然掉落)
        cfg = {**sc.TICKER_DEFAULTS, "value_zone": [4.5, 5.75],
               "zone_asof": "2026-09-06"}
        prev = {"zone_split": {"sig": "45-57.5@未标",
                               "info": "拆股 10:1 @ 2026-06-15"}}
        r = sc.analyze_ticker("XX", cfg, _ohlcv_downtrend(5.0), prev,
                              {"stage": "NORMAL"}, sc.SETTINGS_DEFAULTS,
                              "close", fetch_options=False)
        self.assertIsNone(r.get("zone_invalid"))
        self.assertIsNone(r.get("zone_split"))
        self.assertEqual(r["state"], "LEFT_ZONE")   # 5.0 ∈ [4.5, 5.75]

    def test_persisted_state_carries_split_marker(self):
        zs = {"sig": "45-57.5@未标", "info": "拆股 10:1 @ 2026-06-15"}
        entry = sc.next_persisted_state(
            {}, {"state": "PULLBACK", "zone_split": zs}, "2026-09-07")
        self.assertEqual(entry["zone_split"], zs)
        entry2 = sc.next_persisted_state(
            {"zone_split": zs}, {"state": "PULLBACK"}, "2026-09-08")
        self.assertNotIn("zone_split", entry2)

    def test_reverse_split_wording(self):
        cfg = {**sc.TICKER_DEFAULTS, "value_zone": [45.0, 57.5],
               "zone_asof": "2026-05-10"}
        r = sc.analyze_ticker("XX", cfg,
                              _ohlcv_downtrend(200.0, split=(5, 0.25)), {},
                              {"stage": "NORMAL"}, sc.SETTINGS_DEFAULTS,
                              "close", fetch_options=False)
        self.assertIn("合股 1:4", r["zone_invalid"])
        self.assertNotIn("拆股 0.25", r["zone_invalid"])

    def test_action_label_and_overview_column(self):
        r = self._run((5, 10.0))
        self.assertEqual(sc.action_label(r), "拆股·重锚区间")
        ivdf = pd.DataFrame(columns=["date", "symbol", "iv30", "rv30"])
        now = datetime(2026, 9, 4, 15, 45, tzinfo=sc.ET)
        text = sc.render_close([r], dict(TestRenderOpenZoneAlert.REGIME),
                               ivdf, now)
        self.assertIn("作废", text)
        self.assertNotIn("45-57.5 (", text)   # 概览不照印已作废的旧区间

    def test_open_pass_alert_says_invalid_not_in_zone(self):
        # 开盘警报读的是 cfg 里的旧区间 — zone 作废后不能照常催接货
        r = self._run((5, 10.0))
        r["prev_state"] = "UPTREND"
        now = datetime(2026, 9, 4, 9, 45, tzinfo=sc.ET)
        text = sc.render_open([r], dict(TestRenderOpenZoneAlert.REGIME),
                              now, sc.SETTINGS_DEFAULTS)
        self.assertIn("作废", text)
        self.assertNotIn("在价值区内", text)
        self.assertNotIn("已跌破价值区下沿", text)


class TestZoneReviewFixes(unittest.TestCase):
    """PR #11 评审的三条 (逐条实测复现过)。"""

    def test_sig_survives_seven_significant_digits(self):
        # :g 只给 6 位有效数字 — 改了区间却共用身份, 漂移计数不归零,
        # 上一版的粘性拆股作废还会挂在新区间上
        a = sc.zone_sig([1000000.0, 1100000.0], "2026-09-05")
        b = sc.zone_sig([1000001.0, 1100000.0], "2026-09-05")
        self.assertNotEqual(a, b)
        c = sc.zone_sig([1.2345678, 2.0], "2026-09-05")
        d = sc.zone_sig([1.23456789, 2.0], "2026-09-05")
        self.assertNotEqual(c, d)

    def test_zone_invalid_beats_right_side_state_label(self):
        # 拆股不清右侧状态: TREND 撞上拆股, 操作列原来显示"持有·跟20日线",
        # 一个字不提区间已作废
        idx = pd.bdate_range("2026-05-01", periods=70)
        c = pd.Series([50.0 + i * 0.5 for i in range(70)], index=idx,
                      dtype=float)
        hist = pd.DataFrame({"Open": c, "High": c * 1.01, "Low": c * 0.99,
                             "Close": c, "Volume": 1_000_000.0}, index=idx)
        sp = pd.Series(0.0, index=idx)
        sp.iloc[-6] = 10.0
        hist["Stock Splits"] = sp
        cfg = {**sc.TICKER_DEFAULTS, "value_zone": [45.0, 57.5],
               "zone_asof": "2026-05-10"}
        r = sc.analyze_ticker("XX", cfg, hist, {"state": "TREND"},
                              {"stage": "NORMAL"}, sc.SETTINGS_DEFAULTS,
                              "close", fetch_options=False)
        self.assertEqual(r["state"], "TREND")      # 右侧状态确实还在
        self.assertEqual(sc.action_label(r), "拆股·重锚区间")

    def test_split_history_coverage_gap_is_reported(self):
        # 日线窗只有 1 年: 校准日更早时 split_after 的 None 是"查不到"
        # 而非"没有" — 不能装作已证伪
        hist = _ohlcv_downtrend(50.0)
        start = hist.index[0].date().isoformat()
        self.assertTrue(sc.split_history_covers(hist, start))
        self.assertFalse(sc.split_history_covers(hist, "2024-01-01"))
        self.assertTrue(sc.split_history_covers(hist, None))
        cfg = {**sc.TICKER_DEFAULTS, "value_zone": [45.0, 57.5],
               "zone_asof": "2024-01-01"}
        r = sc.analyze_ticker("XX", cfg, hist, {}, {"stage": "NORMAL"},
                              sc.SETTINGS_DEFAULTS, "close",
                              fetch_options=False)
        self.assertTrue(any("拆股检测只覆盖到" in n for n in r["notes"]))
        self.assertIsNone(r.get("zone_invalid"))   # 提示而非作废
        # 与其余 zone 生命周期提示同规矩: open pass 不出
        r_open = sc.analyze_ticker("XX", cfg, hist, {}, {"stage": "NORMAL"},
                                   sc.SETTINGS_DEFAULTS, "open",
                                   fetch_options=False)
        self.assertFalse(any("拆股检测只覆盖到" in n for n in r_open["notes"]))


class TestIdentityMismatch(unittest.TestCase):
    """kind=etf/index 却有真实财报日 = 身份体检 (SPCX 案 ~85 天无人发现)。"""

    def test_etf_with_real_earnings_flags(self):
        note = sc.identity_mismatch_note("etf", "2026-10-20")
        self.assertIsNotNone(note)
        self.assertIn("身份", note)

    def test_quiet_cases(self):
        self.assertIsNone(sc.identity_mismatch_note("etf", ""))
        self.assertIsNone(sc.identity_mismatch_note("etf", None))
        self.assertIsNone(sc.identity_mismatch_note("index", ""))
        self.assertIsNone(sc.identity_mismatch_note("stock", "2026-10-20"))


class TestZonePosition(unittest.TestCase):
    """概览表"现价 vs 接货带"那半句的措辞。"""

    def test_hairline_gets_one_decimal(self):
        # ISRG 实况: 收 366.70, 上沿 365 — 差 0.46%, 取整成 "上方+0%" 与
        # 同一行的"接近价值区"自相矛盾
        self.assertEqual(sc.zone_position(366.70, [320.0, 365.0]),
                         "上方+0.5%")
        self.assertEqual(sc.zone_position(363.5, [365.0, 400.0]),
                         "破下沿-0.4%")

    def test_normal_distance_stays_integer(self):
        self.assertEqual(sc.zone_position(499.70, [380.0, 440.0]),
                         "上方+14%")
        self.assertEqual(sc.zone_position(40.0, [45.0, 57.5]),
                         "破下沿-11%")

    def test_inside_zone(self):
        self.assertEqual(sc.zone_position(335.31, [315.0, 340.0]), "区内")
        self.assertEqual(sc.zone_position(340.0, [315.0, 340.0]), "区内")
        self.assertEqual(sc.zone_position(315.0, [315.0, 340.0]), "区内")


class TestRenderCloseZoneLines(unittest.TestCase):
    """render_close 的两处 zone 分支烟测: CSP 三档措辞 (strike<下沿不再说
    "在价值区内") 与 ladder 档位相对现价的计数 (挂 GTC 会立即成交的实钱
    footgun) — render_close 此前在本套件里从未被调用过。"""

    def _result(self, close, zone, strike, ladder=None):
        cfg = {**sc.TICKER_DEFAULTS, "value_zone": list(zone)}
        r = sc.analyze_ticker("XX", cfg, _ohlcv_downtrend(close), {},
                              {"stage": "NORMAL"}, sc.SETTINGS_DEFAULTS,
                              "close", fetch_options=False)
        base = {"exp": "2026-10-02", "dte": 21, "strike": strike, "mid": 0.60,
                "src": "live", "iv": 0.6, "delta": 0.12, "oi": 500,
                "spread_pct": 4.0}
        r["csp"] = sc._finish_csp(base, close, sc.SETTINGS_DEFAULTS,
                                  list(zone), False, [])
        if ladder is not None:
            r["ladder"] = ladder
        return r

    def _render(self, r):
        ivdf = pd.DataFrame(columns=["date", "symbol", "iv30", "rv30"])
        now = datetime(2026, 9, 4, 15, 45, tzinfo=sc.ET)
        return sc.render_close([r], dict(TestRenderOpenZoneAlert.REGIME),
                               ivdf, now)

    def test_csp_wording_below_floor_strike(self):
        # GOOG 在区内, delta 带选到下沿之下的 310P — 不再说"在价值区内"
        text = self._render(self._result(335.31, (315.0, 340.0), 310.0))
        self.assertIn("已低于价值区下沿", text)
        self.assertNotIn("行权价在价值区内", text)

    def test_csp_wording_in_zone_strike(self):
        text = self._render(self._result(335.31, (315.0, 340.0), 320.0))
        self.assertIn("行权价在价值区内", text)

    def test_ladder_counts_rungs_above_close(self):
        # 破下沿: ①② 档全在现价上方 (③ 恐慌档还在下方) → 前 2 档
        text = self._render(self._result(40.0, (45.0, 57.5), 34.0,
                                         ladder=[57.5, 45.0, 36.9]))
        self.assertIn("前 2 档已在现价上方", text)

    def test_ladder_first_rung_above_close_in_zone(self):
        # 区内: 只有 ① 档 (带上沿) 高于现价 → 前 1 档
        text = self._render(self._result(335.31, (315.0, 340.0), 310.0,
                                         ladder=[340.0, 315.0, 258.3]))
        self.assertIn("前 1 档已在现价上方", text)

    def test_overview_puts_zone_next_to_symbol(self):
        # 手机上"这票的接货带在哪"要和标的挨着 — 原来隔了 7 列 (状态/操作/
        # 收盘/Δ%/vs20日/量比/三选二), 横向扫过去才对得上
        text = self._render(self._result(335.31, (315.0, 340.0), 310.0))
        # 风险灯 (2026-12-06) 紧跟价值区: 邮件宽度放不下 13 列, 放最后要横滑才看得到
        self.assertIn("| 标的 | 价值区 | 风险灯 | 收盘 | 状态 |", text)
        row = next(l for l in text.splitlines() if l.startswith("| XX |"))
        self.assertEqual(_split(row)[1], "315-340 (区内)")
        self.assertTrue(_split(row)[2].startswith("正常"), _split(row)[2])
        self.assertEqual(_split(row)[3], "335.31")
        self.assertEqual(_split(row)[4], "价值区内(左侧)")
        # 第 12 列是 2026-12 加的期权异动
        self.assertEqual(len(_split(row)), 13)

    def test_ladder_all_rungs_below_close_no_note(self):
        text = self._render(self._result(400.0, (315.0, 340.0), 310.0,
                                         ladder=[340.0, 315.0, 258.3]))
        self.assertNotIn("已在现价上方", text)


class _FakeChain:
    def __init__(self, calls, puts):
        self.calls, self.puts = calls, puts


class _FakeCC:
    def __init__(self, chain, expiries=None):
        self._chain = chain
        self._expiries = expiries or [("2026-10-16", 35)]

    def expiries(self):
        return self._expiries

    def chain(self, exp):
        return self._chain


class TestRR25Snapshot(unittest.TestCase):
    """两腿按**同一个 sigma(K)** 定价 -> put-call parity 逐档精确成立,
    所以 forward_from_parity 必须还原出 F = S*e^((r-q)T)。"""

    T = 35 / 365.0
    NORMAL_SKEW = staticmethod(lambda m: 0.35 - 0.20 * (m - 1.0))
    CALL_SKEW = staticmethod(lambda m: 0.35 + 0.20 * (m - 1.0))

    def _chain(self, S, sigma_fn, live=True, oi=100, rel_width=0.04,
               crossed=False, q=0.0):
        s_eff = S * math.exp(-q * self.T)
        traded = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=1)
        rows = {True: [], False: []}
        for i in range(31):
            k = round(S * (0.70 + 0.02 * i), 2)
            sig = sigma_fn(k / S)
            for is_call in (True, False):
                px = sc.bs_price(s_eff, k, self.T, sc.RATE, sig, is_call)
                half = px * rel_width / 2
                bid, ask = px - half, px + half
                if crossed:
                    bid, ask = ask, bid
                rows[is_call].append(
                    {"strike": k, "lastPrice": px, "lastTradeDate": traded,
                     "openInterest": oi,
                     "bid": bid if live else 0.0,
                     "ask": ask if live else 0.0})
        return _FakeChain(pd.DataFrame(rows[True]), pd.DataFrame(rows[False]))

    def _snap(self, spot, **kw):
        S = kw.pop("S", spot)
        sigma_fn = kw.pop("sigma_fn", self.NORMAL_SKEW)
        ch = self._chain(S, sigma_fn, **kw)
        return sc.rr25_snapshot(_FakeCC(ch), spot, sc.SETTINGS_DEFAULTS)

    def test_forward_recovers_stale_spot(self):
        # 2026-09-04 事故的回归 (见 lesson.md): yfinance 日线最新一根 NaN,
        # scanner 退回前一日收盘当 spot, 用昨天的股价反解今天的期权报价 —
        # spot 偏低使 call 抬高/put 压低, 11 个标的亮了 10 个假倒挂旗标。
        # 现在 IV/delta 都从期权自己的 forward 出发, 陈旧 spot 不再传导。
        out = self._snap(106.99, S=125.0)          # 链是 125 的, 喂进 106.99
        self.assertIsNotNone(out)
        self.assertAlmostEqual(out["fwd_spot"], 125.0, delta=0.5)
        self.assertGreater(out["spot_gap_pct"], 15.0)
        self.assertFalse(out["inverted"])          # 正常 skew 不该被判倒挂
        self.assertGreater(out["rr"], 0)

    def test_genuine_inversion_still_flagged(self):
        # 过滤收紧后不能变成"永不报告" — 真倒挂仍要亮
        out = self._snap(100.0, sigma_fn=self.CALL_SKEW)
        self.assertIsNotNone(out)
        self.assertTrue(out["inverted"])
        self.assertLess(out["rr"], -sc.SETTINGS_DEFAULTS["rr_invert_min_pts"])

    def test_dividend_carry_no_longer_biases_iv(self):
        # 零股息 BS 会压低 call IV/抬高 put IV; forward 口径下两腿都该
        # 还原回输入的 sigma(K)
        out = self._snap(100.0, q=0.03)
        self.assertIsNotNone(out)
        self.assertAlmostEqual(out["fwd_spot"], 100.0 * math.exp(-0.03 * self.T),
                               delta=0.05)
        for leg in ("call", "put"):
            want = self.NORMAL_SKEW(out[f"{leg}_strike"] / 100.0)
            self.assertAlmostEqual(out[f"{leg}_iv"], want, delta=0.006)

    def test_stale_leg_kills_the_reading(self):
        # 二/三轮评审: _mark 会退回到最多 5 天前的 lastPrice — 一腿陈旧
        # 成交价 vs 另一腿实时 mid 能造出假倒挂。没有 live 报价 = 无读数
        ch = self._chain(100.0, self.NORMAL_SKEW, live=False)
        self.assertEqual(sc._mark(ch.puts.iloc[0], sc._stale_cutoff())[1],
                         "last")            # 仍是"可用价", 但 RR 不收
        self.assertIsNone(
            sc.rr25_snapshot(_FakeCC(ch), 100.0, sc.SETTINGS_DEFAULTS))

    def test_crossed_quotes_rejected(self):
        # bid > ask 的 mid 无意义 — bid>0 and ask>0 挡不住 (三轮评审)
        self.assertIsNone(self._snap(100.0, crossed=True))

    def _bump_call(self, ch, strike, dpx):
        m = ch.calls["strike"] == strike
        ch.calls.loc[m, ["bid", "ask", "lastPrice"]] += dpx

    def test_forward_median_survives_one_bad_parity_pair(self):
        # 单档 |C−P| 反解对该档噪声全暴露 (F 误差 ~5 pts/1% 地搬进 RR),
        # 且坏档的 |C−P| 常恰好因此变小、被"取最小"优先选中 — 把离 F 最近
        # 的档 (100, F≈100.38) 的 call mid 压 0.5: 老实现 F 偏 ~-0.5%
        # (≈-2.5 pts RR, 足以把正常 skew 翻成假倒挂), 中位数聚合下坏档
        # 被灭, forward 还原精确 (五轮评审)
        ch = self._chain(100.0, self.NORMAL_SKEW)
        self._bump_call(ch, 100.0, -0.5)
        out = sc.rr25_snapshot(_FakeCC(ch), 100.0, sc.SETTINGS_DEFAULTS)
        self.assertIsNotNone(out)
        self.assertAlmostEqual(out["fwd_spot"], 100.0, delta=0.15)
        self.assertFalse(out["inverted"])
        self.assertGreater(out["rr"], 0)

    @staticmethod
    def _leg(rr, inverted):
        return {"rr": rr, "inverted": inverted, "call_iv": 0.30,
                "put_iv": 0.30 + rr / 100, "call_strike": 108.0,
                "put_strike": 92.0, "call_delta": 0.25, "put_delta": -0.25}

    def test_split_verdict_across_forwards_is_no_reading(self):
        # 2026-09-05 实测 GOOG 的形态: 五个候选 forward 各自反解出
        # -1.96/-1.14/-0.95/-0.73/-0.29 — 两个越过 1.0 地板, 三个没越过。
        # "算不算倒挂"取决于挑了哪个 forward, 那不是市场事实。当天报告里
        # 它以 -1.1 亮了旗标 (五轮评审后的六轮观测)
        from unittest.mock import patch
        ch = self._chain(100.0, self.NORMAL_SKEW)
        seq = [self._leg(v, v < -1.0)
               for v in (-1.96, -1.14, -0.95, -0.73, -0.29)]
        with patch.object(sc, "_rr_at_forward",
                          side_effect=lambda *a, **k: seq.pop(0)):
            out = sc.rr25_snapshot(_FakeCC(ch), 100.0, sc.SETTINGS_DEFAULTS)
        self.assertIsNone(out)

    def test_unanimous_verdict_survives_and_reports_dispersion(self):
        # 同日 GLD 的形态: 五个候选全在 -1.85 附近 — 判定一致, 是真读数。
        # 散布随读数带出来, 让人能自己判置信度
        from unittest.mock import patch
        ch = self._chain(100.0, self.NORMAL_SKEW)
        vals = (-1.88, -1.85, -1.85, -1.84, -1.83)
        seq = [self._leg(v, True) for v in vals]
        with patch.object(sc, "_rr_at_forward",
                          side_effect=lambda *a, **k: seq.pop(0)):
            out = sc.rr25_snapshot(_FakeCC(ch), 100.0, sc.SETTINGS_DEFAULTS)
        self.assertIsNotNone(out)
        self.assertTrue(out["inverted"])
        self.assertAlmostEqual(out["rr"], -1.85, places=2)   # 取中位那份
        self.assertAlmostEqual(out["rr_dispersion"], 0.05, places=2)

    def test_unanimous_not_inverted_also_survives(self):
        # 一致判"不倒挂"同样是有效读数 — 门管的是判定分裂, 不是方向
        from unittest.mock import patch
        ch = self._chain(100.0, self.NORMAL_SKEW)
        seq = [self._leg(v, False) for v in (0.14, 0.23, 0.48, 0.55, 0.56)]
        with patch.object(sc, "_rr_at_forward",
                          side_effect=lambda *a, **k: seq.pop(0)):
            out = sc.rr25_snapshot(_FakeCC(ch), 100.0, sc.SETTINGS_DEFAULTS)
        self.assertIsNotNone(out)
        self.assertFalse(out["inverted"])

    def test_forward_chaotic_parity_is_no_reading(self):
        # 多数档都在漂 = 报价面自相矛盾 — 中位数救不了, 极差门拒掉整个
        # 读数 (宁缺毋错; 借券费是全曲线一致平移, 极差不受影响不会误伤)
        ch = self._chain(100.0, self.NORMAL_SKEW)
        self._bump_call(ch, 98.0, +1.2)
        self._bump_call(ch, 100.0, -1.2)
        self._bump_call(ch, 102.0, +0.8)
        self.assertIsNone(
            sc.rr25_snapshot(_FakeCC(ch), 100.0, sc.SETTINGS_DEFAULTS))

    def test_forward_single_pair_is_no_reading(self):
        # 只剩一档可用 = 无从交叉验证 — 之前单档照出读数, 正是噪声全
        # 暴露的形态
        traded = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=1)
        row = lambda px: {"strike": 100.0, "bid": px - 0.05, "ask": px + 0.05,
                          "lastPrice": px, "lastTradeDate": traded,
                          "openInterest": 100}
        fwd = sc.forward_from_parity(
            pd.DataFrame([row(4.5)]), pd.DataFrame([row(4.1)]),
            self.T, sc._stale_cutoff(), sc.SETTINGS_DEFAULTS)
        self.assertIsNone(fwd)

    def test_wide_quotes_rejected(self):
        # 任意宽的报价照样满足 bid>0 and ask>0, 其 mid 正是假倒挂来源
        self.assertIsNone(self._snap(100.0, rel_width=0.60))
        self.assertIsNotNone(self._snap(100.0, rel_width=0.20))

    def test_illiquid_strikes_rejected(self):
        self.assertIsNone(self._snap(100.0, oi=1))


class TestVVIXStaleness(unittest.TestCase):
    def _frozen_series(self, bdays_ago, val=118.0):
        end = pd.Timestamp(np.busday_offset(
            np.datetime64(datetime.now(sc.ET).date()), -bdays_ago,
            roll="backward"))
        idx = pd.bdate_range(end=end, periods=90)
        return pd.Series([val] * 90, index=idx)

    def test_frozen_feed_is_error_not_reading(self):
        # 冻结 15 个交易日 + 盘中点也挂 → error, 门自动失效 (评审 finding #2:
        # 这是唯一在 NORMAL 期硬拦 CSP 的门, 不能拿旧数当读数)
        from unittest.mock import patch
        with patch.object(sc, "_cboe_series",
                          return_value=self._frozen_series(15)), \
             patch.object(sc, "_intraday_level",
                          side_effect=RuntimeError("down")):
            out = sc.fetch_vvix()
        self.assertIn("error", out)
        self.assertIn("stale", out["error"])

    def test_fresh_close_passes(self):
        from unittest.mock import patch
        with patch.object(sc, "_cboe_series",
                          return_value=self._frozen_series(1, val=91.25)), \
             patch.object(sc, "_intraday_level",
                          side_effect=RuntimeError("down")):
            out = sc.fetch_vvix()
        self.assertAlmostEqual(out["value"], 91.25)

    def test_delayed_quote_rescues_failed_history(self):
        # 三轮评审: 历史 CSV **请求失败**但盘中点健康时, 原实现直接落到外层
        # except 报 error — docstring 写的是"且", 实现做成了"或"。而且失效
        # 方向是 fail-open: NORMAL 期唯一硬拦 CSP 的门被静默关掉
        from unittest.mock import patch
        today = datetime.now(sc.ET)
        with patch.object(sc, "_cboe_series",
                          side_effect=RuntimeError("csv 500")), \
             patch.object(sc, "_intraday_level", return_value=(112.0, today, "CBOE")):
            out = sc.fetch_vvix()
        self.assertNotIn("error", out)
        self.assertAlmostEqual(out["value"], 112.0)
        self.assertIn("盘中", out["as_of"])

    def test_both_paths_down_is_error(self):
        from unittest.mock import patch
        with patch.object(sc, "_cboe_series",
                          side_effect=RuntimeError("csv 500")), \
             patch.object(sc, "_intraday_level",
                          side_effect=RuntimeError("quote down")):
            out = sc.fetch_vvix()
        self.assertIn("error", out)
        self.assertIn("history", out["error"])
        self.assertIn("delayed", out["error"])

    def test_intraday_graft_rescues_frozen_history(self):
        # 历史 CSV 冻结但今天的盘中点拿得到 → 用盘中点, 不报 error
        from unittest.mock import patch
        today = datetime.now(sc.ET)
        with patch.object(sc, "_cboe_series",
                          return_value=self._frozen_series(15)), \
             patch.object(sc, "_intraday_level",
                          return_value=(95.5, today, "CBOE")):
            out = sc.fetch_vvix()
        self.assertAlmostEqual(out["value"], 95.5)
        self.assertIn("盘中", out["as_of"])


class TestIntradayLevel(unittest.TestCase):
    """盘中临时点: CBOE 延迟报价 403 (2026-11-30 起) 时退 Yahoo, 两边都挂要报出来。"""

    def test_cboe_first(self):
        from unittest.mock import patch
        ts = datetime(2026, 12, 1, 11, 0)
        with patch.object(sc, "_cboe_delayed", return_value=(20.0, ts)),              patch.object(sc, "_yahoo_intraday", side_effect=AssertionError("不该调")):
            self.assertEqual(sc._intraday_level("VIX"), (20.0, ts, "CBOE"))

    def test_yahoo_fallback_on_cboe_403(self):
        from unittest.mock import patch
        ts = datetime(2026, 12, 1, 11, 0)
        with patch.object(sc, "_cboe_delayed", side_effect=RuntimeError("HTTP 403")),              patch.object(sc, "_yahoo_intraday", return_value=(21.5, ts)):
            self.assertEqual(sc._intraday_level("VIX3M"), (21.5, ts, "Yahoo"))

    def test_both_down_raises_with_both_reasons(self):
        from unittest.mock import patch
        with patch.object(sc, "_cboe_delayed", side_effect=RuntimeError("HTTP 403")),              patch.object(sc, "_yahoo_intraday", side_effect=RuntimeError("empty")):
            with self.assertRaises(RuntimeError) as cm:
                sc._intraday_level("VIX")
        self.assertIn("CBOE", str(cm.exception))
        self.assertIn("Yahoo", str(cm.exception))

    def test_yahoo_intraday_last_bar_in_et(self):
        from unittest.mock import patch, MagicMock
        idx = pd.DatetimeIndex(["2026-12-01 10:58", "2026-12-01 10:59"],
                               tz="America/New_York")
        hist = pd.DataFrame({"Close": [22.0, 22.4]}, index=idx)
        with patch.object(sc.yf, "Ticker", return_value=MagicMock(
                history=MagicMock(return_value=hist))):
            v, ts = sc._yahoo_intraday("VIX")
        self.assertEqual((v, ts), (22.4, datetime(2026, 12, 1, 10, 59)))
        with patch.object(sc.yf, "Ticker", return_value=MagicMock(
                history=MagicMock(return_value=pd.DataFrame()))):
            with self.assertRaises(RuntimeError):
                sc._yahoo_intraday("VIX")

    def _regime(self, intraday_side_effect=None, intraday_value=None):
        from unittest.mock import patch
        idx = pd.bdate_range(end=pd.Timestamp(datetime.now(sc.ET).date())
                             - pd.offsets.BDay(1), periods=60)
        vix = pd.Series([20.0] * 60, index=idx)
        vix3m = pd.Series([21.0] * 60, index=idx)
        series = {"VIX": vix, "VIX3M": vix3m}
        kw = ({"side_effect": intraday_side_effect} if intraday_side_effect
              else {"side_effect": intraday_value})
        with patch.object(sc, "_cboe_series",
                          side_effect=lambda n: series[n] if n in series
                          else (_ for _ in ()).throw(RuntimeError("no vxn"))),              patch.object(sc, "_intraday_level", **kw),              patch.object(sc, "fetch_vx_curve", return_value={}),              patch.object(sc, "fetch_vvix", return_value={}),              patch.object(sc, "fetch_move", return_value={}):
            return sc.fetch_regime(sc.SETTINGS_DEFAULTS)

    def test_regime_grafts_yahoo_point_and_labels_it(self):
        now = datetime.now(sc.ET).replace(tzinfo=None)
        r = self._regime(intraday_value=lambda n: (
            {"VIX": 23.0, "VIX3M": 22.0}[n], now, "Yahoo"))
        self.assertTrue(r["intraday"])
        self.assertEqual(r["intraday_src"], "Yahoo")
        self.assertIsNone(r["intraday_error"])
        self.assertAlmostEqual(r["ratio"], 23.0 / 22.0)          # 今天的倒挂今天就算
        text = "\n".join(sc.regime_block(r))
        self.assertIn("盘中 Yahoo [结算", text)
        self.assertNotIn("盘中 VIX/VIX3M 取不到", text)

    def test_regime_reports_when_both_sources_down(self):
        r = self._regime(intraday_side_effect=RuntimeError(
            "CBOE HTTPError: HTTP Error 403; Yahoo RuntimeError: empty"))
        self.assertFalse(r["intraday"])
        self.assertIn("403", r["intraday_error"])
        text = "\n".join(sc.regime_block(r))
        self.assertIn("⚠️ 盘中 VIX/VIX3M 取不到", text)
        self.assertIn("等明天", text)

    def test_premarket_yesterday_point_is_not_an_error(self):
        y = datetime.now(sc.ET).replace(tzinfo=None) - timedelta(days=1)
        r = self._regime(intraday_value=lambda n: (20.0, y, "Yahoo"))
        self.assertFalse(r["intraday"])
        self.assertIsNone(r["intraday_error"])
        self.assertIn("Yahoo", r["intraday_stale"])
        # 盘前 / 手工跑: 不该有盘中点, 不告警
        self.assertNotIn("盘中 VIX/VIX3M 取不到", "\n".join(sc.regime_block(r)))

    def test_live_scan_with_stale_point_warns(self):
        # 自动开盘/收盘扫描 (SPY 已确认在交易) 却拿到昨天的点 = 源在回旧数据,
        # 没有任何异常 —— 11/20 那种静默只能靠这条抓
        y = datetime.now(sc.ET).replace(tzinfo=None) - timedelta(days=1)
        r = self._regime(intraday_value=lambda n: (20.0, y, "Yahoo"))
        r["expect_intraday"] = True
        text = "\n".join(sc.regime_block(r))
        self.assertIn("⚠️ 盘中 VIX/VIX3M 取不到 (拿到的不是今天的点: VIX", text)
        # 今天的点嫁接上了就不告警
        now = datetime.now(sc.ET).replace(tzinfo=None)
        ok = self._regime(intraday_value=lambda n: (20.0, now, "Yahoo"))
        ok["expect_intraday"] = True
        self.assertNotIn("盘中 VIX/VIX3M 取不到", "\n".join(sc.regime_block(ok)))


class TestRR25(unittest.TestCase):
    @staticmethod
    def _row(strike, iv, delta):
        return {"strike": strike, "iv": iv, "delta": delta}

    def test_closest_delta_row(self):
        rows = [self._row(110, 0.30, 0.35), self._row(115, 0.28, 0.24),
                self._row(120, 0.27, 0.15)]
        self.assertEqual(sc.closest_delta_row(rows, 0.25)["strike"], 115)
        # put 侧 delta 为负, 取绝对值
        puts = [self._row(90, 0.33, -0.26), self._row(85, 0.36, -0.15)]
        self.assertEqual(sc.closest_delta_row(puts, 0.25)["strike"], 90)
        # 链稀疏: tol 外 = 无读数, 不硬凑
        sparse = [self._row(150, 0.5, 0.05)]
        self.assertIsNone(sc.closest_delta_row(sparse, 0.25))
        self.assertIsNone(sc.closest_delta_row([], 0.25))

    def test_rr_normal_skew_positive(self):
        calls = [self._row(115, 0.28, 0.25)]
        puts = [self._row(90, 0.34, -0.25)]
        out = sc.rr25(calls, puts)
        self.assertAlmostEqual(out["rr"], 6.0, places=6)   # put 贵 = 正常
        self.assertFalse(out["inverted"])

    def test_rr_inverted_call_skew(self):
        # meme 形态: call 比 put 贵
        calls = [self._row(115, 0.42, 0.26)]
        puts = [self._row(90, 0.35, -0.24)]
        out = sc.rr25(calls, puts)
        self.assertAlmostEqual(out["rr"], -7.0, places=6)
        self.assertTrue(out["inverted"])
        self.assertEqual((out["call_strike"], out["put_strike"]), (115, 90))

    def test_rr_noise_floor(self):
        # 二轮评审 finding (high): 延迟报价 RR 有 ~1 pt run-to-run 漂移,
        # 零阈值在真实 skew≈0 时反复亮假旗标 — 地板内不亮, 地板外才亮
        calls = [self._row(115, 0.304, 0.25)]
        puts = [self._row(90, 0.300, -0.25)]
        out = sc.rr25(calls, puts, invert_floor=1.0)
        self.assertAlmostEqual(out["rr"], -0.4, places=6)
        self.assertFalse(out["inverted"])       # -0.4 pts = 噪声, 不亮
        out = sc.rr25([self._row(115, 0.315, 0.25)], puts, invert_floor=1.0)
        self.assertTrue(out["inverted"])        # -1.5 pts = 真倒挂

    def test_rr_missing_side_is_none(self):
        calls = [self._row(115, 0.28, 0.25)]
        self.assertIsNone(sc.rr25(calls, []))
        self.assertIsNone(sc.rr25([], [self._row(90, 0.3, -0.25)]))
        # iv 缺失同样无读数
        self.assertIsNone(
            sc.rr25([self._row(115, None, 0.25)], [self._row(90, 0.3, -0.25)]))


class TestWatchdogExpectation(unittest.TestCase):
    """看门狗"这天该不该有报告"的判定 — 2026-09-07 劳工节误报后补的。
    判据是 NYSE 日历; 盘面只有**否决沉默**的权力, 没有制造沉默的权力。"""

    @staticmethod
    def _bars(*stamps):
        idx = pd.DatetimeIndex([pd.Timestamp(s, tz=sc.ET) for s in stamps])
        return pd.DataFrame({"Close": [1.0] * len(idx)}, index=idx)

    @staticmethod
    def _tape(ret=None, exc=None):
        from unittest.mock import patch, MagicMock
        tk = MagicMock()
        if exc is not None:
            tk.history.side_effect = exc
        else:
            tk.history.return_value = ret
        return patch.object(sc.yf, "Ticker", return_value=tk)

    @staticmethod
    def _no_network():
        from unittest.mock import patch
        return patch.object(sc.yf, "Ticker",
                            side_effect=AssertionError("这条分支不该联网"))

    # --- 日历直接给答案, 一次网络都不该发 ---

    def test_ordinary_trading_day(self):
        with self._no_network():
            modes, why = sc.expected_report_modes("2026-09-04")   # 周五
        self.assertEqual(modes, ["open", "close"])
        self.assertIn("整日", why)

    def test_weekend(self):
        with self._no_network():
            modes, why = sc.expected_report_modes("2026-09-05")   # 周六
        self.assertEqual(modes, [])
        self.assertIn("周末", why)

    def test_beyond_calendar_coverage_assumes_full_day(self):
        beyond = (sc.NYSE_CALENDAR_THROUGH + timedelta(days=5)).isoformat()
        with self._no_network():
            modes, why = sc.expected_report_modes(beyond)
        self.assertEqual(modes, ["open", "close"])
        self.assertIn("按整日算", why)       # 表过期只会变吵, 不会变哑

    # --- 假日 / 半日市: 日历要沉默, 盘面有否决权 ---

    def test_holiday_expects_nothing(self):
        with self._tape(self._bars("2026-09-04 15:59")):    # 当天无 bar
            modes, why = sc.expected_report_modes("2026-09-07")   # 劳工节
        self.assertEqual(modes, [])
        self.assertIn("休市", why)

    def test_half_day_expects_open_only(self):
        with self._tape(self._bars("2026-11-27 12:59")):
            modes, why = sc.expected_report_modes("2026-11-27")   # 感恩节次日
        self.assertEqual(modes, ["open"])
        self.assertIn("半日市", why)

    def test_tape_vetoes_a_stale_holiday_entry(self):
        # 日历说休市, 盘面却显示当天交易了一整天 -> 表过期, 照常要两份
        with self._tape(self._bars("2026-09-07 09:30", "2026-09-07 15:59")):
            modes, why = sc.expected_report_modes("2026-09-07")
        self.assertEqual(modes, ["open", "close"])
        self.assertIn("日历过期", why)

    def test_tape_vetoes_a_stale_half_day_entry(self):
        with self._tape(self._bars("2026-11-27 15:59")):
            modes, why = sc.expected_report_modes("2026-11-27")
        self.assertEqual(modes, ["open", "close"])
        self.assertIn("日历过期", why)

    def test_broken_tape_cannot_undo_calendar_silence(self):
        # 否决权可以缺席: 盘面取不到就沿用日历的判定
        with self._tape(exc=RuntimeError("boom")):
            modes, _ = sc.expected_report_modes("2026-09-07")
        self.assertEqual(modes, [])

    # --- 第一版的 bug (PR #12 评审): 盘面不能用来制造沉默 ---

    def test_yahoo_outage_on_a_trading_day_still_alerts(self):
        # 普通交易日 Yahoo 抽风、当天一根 bar 都没有。第一版据此判"休市"
        # 返回 [], 而扫描器同一时刻也因 stale feed 两次全 skip —— 合起来
        # 就是整天静默丢报, 正好是看门狗存在的意义被绕过。现在日历说话。
        with self._tape(self._bars("2026-09-03 15:59")):
            modes, why = sc.expected_report_modes("2026-09-04")
        self.assertEqual(modes, ["open", "close"])
        self.assertIn("整日", why)

    # --- 日历表自身的体检 ---

    def test_calendar_entries_are_weekdays_within_coverage(self):
        # 假日抄成周末日期 = 那天的漏报会静默; 超出覆盖声明同理
        for d in sc.NYSE_HOLIDAYS | sc.NYSE_HALF_DAYS:
            self.assertLess(d.weekday(), 5, f"{d} 落在周末")
            self.assertLessEqual(d, sc.NYSE_CALENDAR_THROUGH, f"{d} 超出覆盖")
        self.assertFalse(sc.NYSE_HOLIDAYS & sc.NYSE_HALF_DAYS,
                         "同一天不能既全休又半日")

    def test_empty_week_is_a_feed_problem_not_a_closure(self):
        with self._tape(pd.DataFrame()):
            with self.assertRaises(RuntimeError):
                sc.last_session_bar("2026-09-04")



class TestRecommendationJournal(unittest.TestCase):
    """推荐流水账 (复盘用): 摊平 / 去重 / 回写。"""

    def _res(self, **over):
        r = {"symbol": "NVDA", "error": None, "state": "WATCH",
             "tech": {"close": 200.0}, "earnings": "2026-11-19", "iv30": 0.45,
             "cfg": {"value_zone": [185.0, 205.0], "zone_asof": "2026-09-05",
                     "high_beta": True},
             "csp": {"exp": "2026-10-16", "strike": 190.0, "mid": 2.4,
                     "delta": 0.12, "dte": 25, "oi": 900, "spread_pct": 3.0,
                     "iv": 0.44, "src": "mid", "annualized_pct": 18.4,
                     "cushion_pct": 5.0, "breakeven": 187.6,
                     "panic_mode": False, "notes": ["n1"]},
             "leap": {"exp": "2028-01-21", "strike": 170.0, "mid": 79.55,
                      "delta": 0.80, "oi": 3567, "iv": 0.52, "notes": []}}
        r.update(over)
        return r

    def test_flattens_both_legs(self):
        rows = sc.journal_rows([self._res()], "2026-09-21", "close",
                               {"stage": "NORMAL", "vix": 14.3})
        self.assertEqual([x["kind"] for x in rows], ["csp", "leap"])
        c = rows[0]
        self.assertEqual((c["symbol"], c["action"], c["strike"]),
                         ("NVDA", "SELL_PUT", 190.0))
        # 快照当时的现价与接货带 —— 事后 zone 会被重锚, 不存就对不回去了
        self.assertEqual(c["spot_at_rec"], 200.0)
        self.assertEqual(c["zone"], [185.0, 205.0])
        self.assertEqual((c["stage"], c["vix"]), ("NORMAL", 14.3))

    def test_skips_non_tickets(self):
        """skip_reason 的不是推荐, 没开的仓没有表现。"""
        r = self._res(csp={"skip_reason": "权利金太薄"}, leap=None)
        self.assertEqual(sc.journal_rows([r], "2026-09-21", "close", {}), [])

    def test_skips_error_and_stale(self):
        for over in ({"error": "boom"}, {"tech": None}, {"stale_data": True}):
            self.assertEqual(
                sc.journal_rows([self._res(**over)], "2026-09-21", "close", {}),
                [], over)

    def test_dedup_key_same_contract_same_day(self):
        a = {"date": "2026-09-21", "symbol": "NVDA", "kind": "csp",
             "exp": "2026-10-16", "strike": 190.0}
        b = dict(a, mid=9.9)                       # 报价变了仍是同一张票
        self.assertEqual(sc.journal_key(a), sc.journal_key(b))
        self.assertNotEqual(sc.journal_key(a), sc.journal_key(dict(a, strike=185.0)))
        self.assertNotEqual(sc.journal_key(a), sc.journal_key(dict(a, kind="leap")))

    def test_append_is_idempotent(self):
        """DST 双发 / 看门狗补发重跑同一天, 分母不该被灌水。"""
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "j.jsonl"
            rows = sc.journal_rows([self._res()], "2026-09-21", "close", {})
            self.assertEqual(sc.append_journal(rows, f), 2)
            self.assertEqual(sc.append_journal(rows, f), 0)
            self.assertEqual(len(sc.load_journal(f)), 2)

    def test_bad_line_does_not_block_append_or_load(self):
        """JSONL 选型的理由: 一行坏不影响其余行。"""
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "j.jsonl"
            f.write_text("\n".join(['{"date":"x"}', "NOT JSON", "", ""]),
                         encoding="utf-8")
            self.assertEqual(len(sc.load_journal(f)), 1)
            rows = sc.journal_rows([self._res()], "2026-09-21", "close", {})
            self.assertEqual(sc.append_journal(rows, f), 2)
            self.assertEqual(len(sc.load_journal(f)), 3)

    def test_append_empty_is_noop(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "j.jsonl"
            self.assertEqual(sc.append_journal([], f), 0)
            self.assertFalse(f.exists())
            self.assertEqual(sc.load_journal(f), [])


class TestReviewBackfill(unittest.TestCase):
    """从历史 .md 报告反解推荐 —— 有损但能把 droplet 上的历史捞回来。"""

    REPORT = """# 左右侧 watchlist 扫描 — 2026-08-09 尾盘

- **CSP (常规)**: SELL NVDA 2026-09-18 185P @ ~2.35 — delta 0.12, 26DTE, 年化 ~18%, 缓冲 7.5%, BE 182.65, OI 1200, 价差 2%
- **LEAP**: BUY NVDA 2028-01-21 170C @ ~79.55 — delta 0.80, 外在 32%, λ 2.3x, BE 249.55 (+11.4%), 保险费率 ~7.9%/年, 合约 IV 52%, OI 3567, 价差 2.3%
- **CSP (恐慌档)**: SELL GLD 2026-08-21 300P @ ~1.10 — delta 0.09, 12DTE, 年化 ~11%, 缓冲 9.0%, BE 298.90, OI 400
"""

    def _dir(self, td, name="2026-08-09-close.md"):
        import review
        (Path(td) / name).write_text(self.REPORT, encoding="utf-8")
        return review.backfill_rows(Path(td))

    def test_parses_csp_and_leap(self):
        with tempfile.TemporaryDirectory() as td:
            rows = self._dir(td)
        self.assertEqual(len(rows), 3)
        csp = [r for r in rows if r["kind"] == "csp"]
        leap = [r for r in rows if r["kind"] == "leap"][0]
        self.assertEqual({r["symbol"] for r in csp}, {"NVDA", "GLD"})
        self.assertEqual((leap["strike"], leap["mid"], leap["delta"]),
                         (170.0, 79.55, 0.80))
        self.assertEqual((leap["oi"], leap["iv"]), (3567, 0.52))
        n = [r for r in csp if r["symbol"] == "NVDA"][0]
        self.assertEqual((n["strike"], n["dte"], n["breakeven"]), (185.0, 26, 182.65))
        self.assertFalse(n["panic_mode"])
        self.assertTrue([r for r in csp if r["symbol"] == "GLD"][0]["panic_mode"])

    def test_backfill_is_marked_lossy(self):
        """回填缺 zone/stage —— 必须可与 scan 分开, 别混成同一种数据。"""
        with tempfile.TemporaryDirectory() as td:
            rows = self._dir(td)
        for r in rows:
            self.assertEqual(r["source"], "backfill")
            self.assertNotIn("zone", r)
            self.assertNotIn("stage", r)

    def test_leap_entry_spot_recovered_from_breakeven_pct(self):
        """报告行里有 "BE 249.55 (+11.4%)" -> spot = BE/(1+pct)。

        到盈亏平衡点的百分比正是筛选器的门槛 (moomoo: 0~12%), 缺了它复盘时
        看不出票当初合不合规 —— 而且入手价一并救回来, "正股涨跌"不再是 —。
        """
        with tempfile.TemporaryDirectory() as td:
            rows = self._dir(td)
        leap = [r for r in rows if r["kind"] == "leap"][0]
        self.assertAlmostEqual(leap["be_pct_at_rec"], 0.114, places=4)
        self.assertAlmostEqual(leap["spot_at_rec"], 249.55 / 1.114, places=1)
        # CSP 行的 BE 没有百分比, 但"缓冲 X%"同样能还原开仓现价
        csp = [r for r in rows if r["kind"] == "csp"][0]
        self.assertIsNotNone(csp["spot_at_rec"])

    def test_gate_violations_flagged(self):
        """扫描器在没有合约全过滤时回落到 clean or rows 并只加一条 note,
        而那条 note 进不了表格 —— 复盘必须能看出票当初踩了哪些线。"""
        import review
        self.assertEqual(review.leap_flags(
            {"oi": 3567, "extrinsic_pct": 32.0, "be_pct_at_rec": 0.114}), "—")
        f = review.leap_flags(
            {"oi": 2, "extrinsic_pct": 62.0, "be_pct_at_rec": 0.214})
        self.assertIn("OI2", f)
        self.assertIn("外在62%", f)
        self.assertIn("BE+21%", f)
        # 缺字段不该凭空报警
        self.assertEqual(review.leap_flags({}), "—")

    def test_spread_flagged_and_read_apart_from_oi(self):
        """价差才是"当下能不能成交"的直接证据, OI 量的是已累积持仓。

        2026-09-21 的真实数据: TSM OI=1 但价差 2.0% (做市商在真报价),
        同日 COHR OI=97 价差 5.7%。把 OI 当可成交性读会把这两张判反 ——
        这正是第一版 OI 硬拦被证伪的那组数。"""
        import review
        tsm = review.leap_flags({"oi": 1, "spread_pct": 2.0,
                                 "extrinsic_pct": 40.0, "be_pct_at_rec": 0.161})
        cohr = review.leap_flags({"oi": 97, "spread_pct": 5.7,
                                  "extrinsic_pct": 47.0, "be_pct_at_rec": 0.210})
        self.assertIn("OI1", tsm)
        self.assertNotIn("价差", tsm)        # 2.0% 没踩线
        self.assertIn("价差5.7%", cohr)      # 报价更松的是它
        self.assertEqual(review.leap_flags({"oi": 3567, "spread_pct": 2.3}), "—")

    def test_manual_reports_tagged_not_dropped(self):
        """手工跑的票当时真推荐过, 收进来但打标签 —— 采样偏差要可分离。"""
        with tempfile.TemporaryDirectory() as td:
            auto = self._dir(td, "2026-08-09-close.md")
        with tempfile.TemporaryDirectory() as td:
            man = self._dir(td, "2026-08-09-close-manual.md")
        self.assertEqual({r["run_type"] for r in auto}, {"auto"})
        self.assertEqual({r["run_type"] for r in man}, {"manual"})

    def test_open_reports_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(self._dir(td, "2026-08-09-open.md"), [])

    def test_settle_falls_back_to_prior_session(self):
        """到期日逢假/半日市取之前最近一个交易日。"""
        import review
        ser = pd.Series([10.0, 11.0], index=[date(2026, 8, 20), date(2026, 8, 21)])
        self.assertEqual(review._on_or_before(ser, date(2026, 8, 22)),
                         (date(2026, 8, 21), 11.0))
        self.assertEqual(review._on_or_before(ser, date(2026, 8, 19)), (None, None))



class TestDeltaBaseline(unittest.TestCase):
    """作废率必须对着 delta 隐含的理论值读, 否则高胜率会被误读成 edge。"""

    def _done(self, n_otm, n_assigned, delta=0.12):
        return ([{"status": "expired_otm", "delta": delta}] * n_otm
                + [{"status": "assigned", "delta": delta}] * n_assigned)

    def test_realized_equals_expected_is_zero_edge(self):
        """88 作废 / 12 被行权 @ delta 0.12 = 正好等于理论值, 超额应为 0。"""
        import review
        b = review.delta_baseline(self._done(88, 12))
        self.assertAlmostEqual(b["expected_otm"], 0.88, places=6)
        self.assertAlmostEqual(b["realized_otm"], 0.88, places=6)
        self.assertAlmostEqual(b["excess"], 0.0, places=6)
        self.assertAlmostEqual(b["sigma"], 0.0, places=6)

    def test_high_win_rate_can_still_be_noise(self):
        """mock 实测形态: 95% 作废看着很强, n=39 时只有 ~1.4σ。"""
        import review
        b = review.delta_baseline(self._done(37, 2))
        self.assertEqual(b["n"], 39)
        self.assertGreater(b["excess"], 0.05)          # 超额 +7pp
        self.assertLess(abs(b["sigma"]), 2.0)          # 但不显著
        self.assertEqual(b["n_for_half_se"], 156)

    def test_low_delta_makes_high_otm_rate_unremarkable(self):
        """同样 95% 的作废率, 卖 0.05 delta 时反而是**跑输**基准。"""
        import review
        b = review.delta_baseline(self._done(37, 2, delta=0.05))
        self.assertAlmostEqual(b["expected_otm"], 0.95, places=6)
        self.assertLess(b["excess"], 0.01)

    def test_guards(self):
        import review
        self.assertIsNone(review.delta_baseline([]))
        self.assertIsNone(review.delta_baseline(
            [{"status": "expired_otm", "delta": None}]))



class TestMockDemo(unittest.TestCase):
    """mock 数据的免责声明必须跟着**数据**走, 不跟着命令走。"""

    def test_caveats_print_whenever_mock_rows_present(self):
        """报表会被截图、复制、隔几周再翻出来 —— 那时命令行上下文早没了。"""
        import review
        res = [{"kind": "csp", "symbol": "X", "status": "open",
                "source": "mock", "strike": 10.0}]
        out = review.summarize(res)
        for line in review.MOCK_CAVEATS:
            self.assertIn(line, out)

    def test_caveats_absent_for_real_data(self):
        import review
        res = [{"kind": "csp", "symbol": "X", "status": "open",
                "source": "scan", "strike": 10.0}]
        self.assertNotIn(review.MOCK_CAVEATS[0], review.summarize(res))

    def test_caveats_survive_one_mock_row_among_real(self):
        """混进一行 mock 就得整块出声 —— 宁可吵, 不可静默混算。"""
        import review
        res = [{"kind": "csp", "symbol": "A", "status": "open",
                "source": "scan", "strike": 10.0},
               {"kind": "csp", "symbol": "B", "status": "open",
                "source": "mock", "strike": 10.0}]
        self.assertIn(review.MOCK_CAVEATS[0], review.summarize(res))

    def test_caveats_name_the_worst_bias_first(self):
        """前视偏差是这份 mock 最严重的问题, 不能埋在第四条。"""
        import review
        self.assertIn("前视偏差", review.MOCK_CAVEATS[1])
        self.assertIn("最严重", review.MOCK_CAVEATS[1])

    def test_strike_rounding_steps(self):
        import review
        self.assertEqual(review._round_strike(47.3), 47.0)
        self.assertEqual(review._round_strike(123.4), 122.5)
        self.assertEqual(review._round_strike(647.0), 645.0)

    def test_strike_for_delta_uses_production_bs(self):
        """反解出的行权价代回 scanner.bs_delta 必须落在目标 delta 上。"""
        import review
        for target in (0.10, 0.12, 0.30):
            k = review._strike_for_delta(200.0, 0.45, 21 / 365, target, sc.RATE)
            got = abs(sc.bs_delta(200.0, k, 21 / 365, sc.RATE, 0.45, False))
            self.assertAlmostEqual(got, target, places=3)
            self.assertLess(k, 200.0)      # OTM put



class TestLeapTable(unittest.TestCase):
    """LEAP 逐笔明细: 聚合数读不出可操作信息, 明细才是这段的用处。"""

    def _row(self, **o):
        r = {"symbol": "NVDA", "date": "2025-12-01", "exp": "2027-04-15",
             "kind": "leap", "strike": 180.0, "mid": 21.92, "spot_at_rec": 179.92,
             "last_px": 222.27, "underlying_ret": 0.2354, "itm_now": True,
             "dte_left": 206, "source": "scan"}
        r.update(o)
        return r

    def test_lists_the_fields_asked_for(self):
        import review
        out = chr(10).join(review.leap_table([self._row()]))
        for want in ("NVDA", "2025-12-01", "2027-04-15", "180", "179.92"):
            self.assertIn(want, out)

    def test_breakeven_is_strike_plus_premium(self):
        """多头 call 的盈亏平衡 = 行权价 + 权利金, 不是行权价。"""
        import review
        out = chr(10).join(review.leap_table([self._row()]))
        self.assertIn("201.92", out)                      # 180 + 21.92

    def test_itm_but_not_recovered_is_its_own_state(self):
        """ITM 不等于赚钱 —— 深 ITM 的 LEAP 权利金厚, 有内在价值 != 回本。"""
        import review
        r = self._row(strike=235.0, mid=27.04, last_px=253.71, itm_now=True)
        out = chr(10).join(review.leap_table([r]))
        self.assertIn("ITM 未回本", out)
        self.assertNotIn("✓ 越过平衡", out)

    def test_above_breakeven_marked(self):
        import review
        out = chr(10).join(review.leap_table([self._row()]))
        self.assertIn("✓ 越过平衡", out)

    def test_missing_spot_shows_dash_not_zero(self):
        """回填行没有推荐日现价 —— 显示 — 而不是补 0 或留空。"""
        import review
        out = chr(10).join(review.leap_table(
            [self._row(spot_at_rec=None, underlying_ret=None)]))
        self.assertIn("—", out)
        self.assertNotIn("0.00", out)

    def test_sorted_by_symbol_then_date(self):
        import review
        rows = [self._row(symbol="TSLA", date="2026-01-01"),
                self._row(symbol="AAPL", date="2026-06-01"),
                self._row(symbol="AAPL", date="2025-12-01")]
        body = review.leap_table(rows)[2:]
        self.assertEqual([l.split()[0] for l in body], ["AAPL", "AAPL", "TSLA"])
        self.assertEqual(body[0].split()[1], "2025-12-01")

    def test_empty_is_empty(self):
        import review
        self.assertEqual(review.leap_table([]), [])

    def test_columns_do_not_collide(self):
        """中文表头 + ASCII 数据混排要按显示宽度补齐, 否则数字列会贴死。"""
        import review
        rows = review.leap_table([self._row()])
        self.assertEqual(review._dw("正股涨跌"), 8)       # CJK 全角算 2
        self.assertEqual(review._dw("NVDA"), 4)
        # 表头与数据行显示宽度一致 = 列没错位
        self.assertEqual(review._dw(rows[0]), review._dw(rows[2]))
        self.assertNotIn("%✓", rows[2])                   # 修掉的那个贴死形态



class TestMarkdownRenderer(unittest.TestCase):
    """md 与纯文本必须同源 —— 两个渲染器各自算一遍就一定漂移。"""

    def _res(self):
        return [
            {"kind": "csp", "symbol": "NVDA", "date": "2026-07-21",
             "exp": "2026-08-21", "strike": 170.0, "mid": 2.5, "delta": 0.12,
             "dte": 31, "status": "expired_otm", "above_breakeven": True,
             "breached": False, "pnl_per_share": 2.5, "source": "scan"},
            {"kind": "csp", "symbol": "GLD", "date": "2026-07-21",
             "exp": "2026-08-21", "strike": 300.0, "mid": 1.1, "delta": 0.09,
             "dte": 31, "status": "assigned", "above_breakeven": False,
             "breached": True, "pnl_per_share": -2.0, "source": "scan"},
            {"kind": "leap", "symbol": "NVDA", "date": "2025-12-01",
             "exp": "2027-04-15", "strike": 180.0, "mid": 21.92,
             "spot_at_rec": 179.92, "last_px": 222.27, "underlying_ret": 0.2354,
             "itm_now": True, "dte_left": 206, "status": "open_unrealized",
             "source": "scan"},
        ]

    def test_same_numbers_in_both_renderers(self):
        """同一批数据, 两份报表的关键计数必须逐字一致。"""
        import review
        res = self._res()
        t, m = review.summarize(res), review.summarize_md(res)
        st = review.compute_stats(res)
        for frag in (f"{st['otm']}/{len(st['done'])}",
                     f"{st['leap_itm']}/{len(st['leap'])}",
                     f"{st['leap_be']}/{len(st['leap'])}"):
            self.assertIn(frag, t, frag)
            self.assertIn(frag, m, frag)

    def test_stats_computed_once(self):
        """compute_stats 是唯一的算数入口 —— 渲染器只排版。"""
        import review
        st = review.compute_stats(self._res())
        self.assertEqual(st["otm"], 1)
        self.assertEqual(st["above_be"], 1)
        self.assertEqual(st["breached"], 1)
        self.assertEqual(len(st["done"]), 2)
        self.assertEqual(st["leap_itm"], 1)
        self.assertEqual(st["leap_be"], 1)        # 222.27 > 180 + 21.92

    def test_md_tables_are_real_markdown(self):
        import review
        m = review.summarize_md(self._res())
        self.assertIn("| 标的 | 入手 | 到期 |", m)
        self.assertIn("|---|", m)
        self.assertTrue(m.startswith("# "))

    def test_mock_caveats_become_blockquote_not_dropped(self):
        """md 里免责声明改成引用块, 但一个字都不能少。"""
        import review
        res = [dict(r, source="mock") for r in self._res()]
        m = review.summarize_md(res)
        for line in review.MOCK_CAVEATS:
            self.assertIn(line.strip(), m)
        self.assertIn("> ⚠️", m)

    def test_md_has_no_caveats_for_real_data(self):
        import review
        self.assertNotIn("MOCK", review.summarize_md(self._res()))

    def test_empty_input_does_not_crash_either_renderer(self):
        import review
        self.assertIn("CSP", review.summarize([]))
        self.assertIn("# ", review.summarize_md([]))



class TestAssignedTable(unittest.TestCase):
    """被行权明细: 作废的单子没什么可看, 被行权的才带信息。"""

    def _done(self):
        return [
            {"kind": "csp", "symbol": "HOOD", "date": "2026-02-02",
             "exp": "2026-02-23", "strike": 75.0, "mid": 0.85,
             "breakeven": 74.15, "status": "assigned", "settle_close": 71.78,
             "min_close_in_window": 71.12, "pnl_per_share": -2.37,
             "above_breakeven": False, "breached": True},
            {"kind": "csp", "symbol": "NVDA", "date": "2026-07-21",
             "exp": "2026-08-21", "strike": 170.0, "mid": 2.5,
             "breakeven": 167.5, "status": "expired_otm", "settle_close": 185.0,
             "pnl_per_share": 2.5, "above_breakeven": True, "breached": False},
            # 被行权但仍不亏: 到期收盘落在行权价与盈亏平衡之间
            {"kind": "csp", "symbol": "GLD", "date": "2026-03-01",
             "exp": "2026-03-20", "strike": 300.0, "mid": 5.0,
             "breakeven": 295.0, "status": "assigned", "settle_close": 297.0,
             "min_close_in_window": 296.0, "pnl_per_share": 2.0,
             "above_breakeven": True, "breached": True},
        ]

    def test_only_assigned_rows(self):
        """作废的不进这张表。"""
        import review
        cells = review.assigned_cells(self._done())
        self.assertEqual({c[0] for c in cells}, {"HOOD", "GLD"})

    def test_sorted_worst_first(self):
        """最该复盘的排最前 —— 每股结果升序。"""
        import review
        cells = review.assigned_cells(self._done())
        self.assertEqual([c[0] for c in cells], ["HOOD", "GLD"])

    def test_assigned_can_still_be_profitable(self):
        """被行权 != 亏。GLD 到期 297 落在行权价 300 与盈亏平衡 295 之间。"""
        import review
        row = [c for c in review.assigned_cells(self._done()) if c[0] == "GLD"][0]
        self.assertEqual(row[-1], "+2.00")

    def test_drop_depth_and_path_low_both_shown(self):
        """落价幅度说明擦边还是砸穿, 持有期最低说明路径有多难受。"""
        import review
        row = [c for c in review.assigned_cells(self._done()) if c[0] == "HOOD"][0]
        self.assertIn("-4.3%", row)      # 71.78/75 - 1
        self.assertIn("71.12", row)      # 持有期最低

    def test_appears_in_both_renderers(self):
        """两个渲染器共用同一份 cells —— 加一张表不该写两遍。"""
        import review
        res = self._done() + []
        for r in res:
            r.setdefault("source", "scan")
        t, m = review.summarize(res), review.summarize_md(res)
        for frag in ("被行权明细", "HOOD", "71.12", "-2.37"):
            self.assertIn(frag, t, frag)
            self.assertIn(frag, m, frag)

    def test_absent_when_nothing_assigned(self):
        import review
        clean = [r for r in self._done() if r["status"] == "expired_otm"]
        for r in clean:
            r.setdefault("source", "scan")
        self.assertNotIn("被行权明细", review.summarize(clean))
        self.assertNotIn("被行权明细", review.summarize_md(clean))

    def test_leap_table_shares_one_column_spec(self):
        """LEAP 表的列定义只有一份 —— 文本与 md 用同一个 LEAP_HDR。"""
        import review
        leap = [{"kind": "leap", "symbol": "NVDA", "date": "2025-12-01",
                 "exp": "2027-04-15", "strike": 180.0, "mid": 21.92,
                 "spot_at_rec": 179.92, "last_px": 222.27,
                 "underlying_ret": 0.2354, "itm_now": True, "dte_left": 206}]
        cells = review.leap_cells(leap)
        txt = chr(10).join(review._table_text(review.LEAP_HDR, cells))
        md = chr(10).join(review._table_md(review.LEAP_HDR, cells))
        for c in cells[0]:
            self.assertIn(str(c), txt)
            self.assertIn(str(c), md)
        self.assertEqual(len(review.LEAP_HDR), len(cells[0]))
        self.assertEqual(len(review.ASSIGNED_HDR),
                         len(review.assigned_cells(self._done())[0]))



class TestEmailRendering(unittest.TestCase):
    """复盘 md 走 scanner.md_to_email_html 进 Gmail —— 语法子集与体积都有硬约束。"""

    def _leaps(self, n, be_ok=True):
        out = []
        for i in range(n):
            out.append({"kind": "leap", "symbol": f"S{i:02d}",
                        "date": "2026-01-01", "exp": "2027-06-18",
                        "strike": 100.0, "mid": 20.0, "spot_at_rec": 100.0,
                        "last_px": 130.0 if be_ok else 90.0,
                        "underlying_ret": 0.30 if be_ok else -0.10,
                        "itm_now": be_ok, "dte_left": 400,
                        "status": "open_unrealized", "source": "scan"})
        return out

    def test_no_markdown_italics_anywhere(self):
        """scanner.md_to_email_html 不支持 _斜体_ —— 下划线会原样漏进邮件正文。"""
        import review
        for res in ([], self._leaps(2),
                    [{"kind": "csp", "symbol": "X", "date": "2026-01-01",
                      "exp": "2026-02-01", "strike": 10.0, "mid": 1.0,
                      "status": "open", "source": "mock"}]):
            md = review.summarize_md(res)
            html = sc.md_to_email_html(md)
            bad = re.findall(r"[^\w`]_[^_\s][^_\n]{0,60}_[^\w`]", html)
            self.assertEqual(bad, [], f"斜体漏进 HTML: {bad}")

    def test_table_rows_capped_for_gmail(self):
        """Gmail 在 102,400 字节截断; md_to_email_html 每行约 2.2KB。"""
        import review
        md = review.summarize_md(self._leaps(60))
        body = [l for l in md.split(chr(10)) if l.startswith("| S")]
        self.assertEqual(len(body), review.MAX_TABLE_ROWS)
        self.assertIn("另有 **40** 笔", md)

    def test_capped_html_stays_under_gmail_limit(self):
        import review
        html = sc.md_to_email_html(review.summarize_md(self._leaps(60)))
        self.assertLess(len(html.encode("utf-8")), 102_400)

    def test_cap_keeps_the_ones_needing_attention(self):
        """截断策略 = 排序。OTM 的必须留下, 越过盈亏平衡的先被省略。"""
        import review
        res = self._leaps(30, be_ok=True) + self._leaps(3, be_ok=False)
        cells = review.leap_cells(res)
        # 按表头定位列, 不写死序号 —— 上一版写死 c[9], 插两列后整条假红
        i = [h for h, _, _ in review.LEAP_HDR].index("状态")
        self.assertIn("✗ OTM", [c[i] for c in cells[:3]])
        shown, more = review._capped(cells)
        self.assertEqual(more, 33 - review.MAX_TABLE_ROWS)
        self.assertTrue(any(c[i] == "✗ OTM" for c in shown))

    def test_email_html_renders_the_syntax_we_use(self):
        """h1/h2/h3、表格、粗体、引用块、行内代码 —— 复盘 md 用到的都要能渲染。"""
        import review
        res = [dict(r, source="mock") for r in self._leaps(2)]
        html = sc.md_to_email_html(review.summarize_md(res))
        self.assertIn("<table", html)          # 表格
        self.assertIn("wl-narrow", html)       # 窄屏卡片降级
        self.assertIn("⚠️", html)              # 引用块里的免责声明
        self.assertNotIn("| 标的 |", html)     # md 管道符不该原样漏出



class TestLeapBreakevenWording(unittest.TestCase):
    """LEAP 的盈亏平衡是**到期**口径, 不是当前浮盈浮亏。

    2026-09-22 droplet 首跑的回归: 7 张 LEAP 全是 ITM 未回本、平均还剩 486 天,
    而原文案写的是"越过盈亏平衡才是真的不亏" —— 照那句读会把 0/7 当成全线亏损。
    深度 ITM 的 LEAP 此刻带着大量时间价值, 市值 = 内在 + 时间价值。
    """

    def _leap(self):
        return [{"kind": "leap", "symbol": "NVDA", "date": "2026-08-09",
                 "exp": "2028-01-21", "strike": 170.0, "mid": 79.55,
                 "last_px": 227.38, "itm_now": True, "dte_left": 486,
                 "status": "open_unrealized", "source": "scan"}]

    def test_says_expiry_basis_not_current_pnl(self):
        import review
        for out in (review.summarize(self._leap()),
                    review.summarize_md(self._leap())):
            self.assertIn("到期", out)
            self.assertIn("不代表现在亏", out)

    def test_wording_is_one_constant_not_two_copies(self):
        import review
        t, m = review.summarize(self._leap()), review.summarize_md(self._leap())
        core = "这是到期口径，不是当前浮盈浮亏"
        self.assertIn(core, t)
        self.assertIn(core, m)

    def test_does_not_claim_below_breakeven_means_losing(self):
        import review
        for out in (review.summarize(self._leap()), review.summarize_md(self._leap())):
            self.assertNotIn("才是真的不亏。两个数差得远", out)



class TestOpenCspTable(unittest.TestCase):
    """在途 CSP: 汇总成一行"已在行权价下方 N 笔"读不出该盯哪一笔。"""

    def _open(self, sym, strike, last, cushion, **o):
        r = {"kind": "csp", "symbol": sym, "date": "2026-09-14",
             "exp": "2026-10-02", "strike": strike, "mid": 2.0,
             "breakeven": strike - 2.0, "status": "open", "last_px": last,
             "cushion_now": cushion, "itm_now": last <= strike,
             "dte_left": 10, "min_close_so_far": last * 0.97, "source": "scan"}
        r.update(o)
        return r

    def test_sorted_riskiest_first(self):
        """缓冲升序 —— 截断时留下的永远是最该盯的。"""
        import review
        rows = [self._open("FAT", 100.0, 145.0, 0.45),
                self._open("THIN", 100.0, 108.0, 0.08),
                self._open("MID", 100.0, 120.0, 0.20)]
        self.assertEqual([c[0] for c in review.open_csp_cells(rows)],
                         ["THIN", "MID", "FAT"])

    def test_status_bands(self):
        import review
        def st(r):
            return review.open_csp_cells([r])[0][-1]
        self.assertEqual(st(self._open("A", 100.0, 95.0, -0.05)), "⚠ 已破行权价")
        # ? 表示这是降级判据 (算不出 delta 才退回缓冲) —— 判据来源要可见
        self.assertEqual(st(self._open("B", 100.0, 103.0, 0.03)), "接近 (<5%)?")
        self.assertEqual(st(self._open("C", 100.0, 130.0, 0.30)), "安全")
        # 曾破位但现在安全 —— 与"当前已破"是两种处境
        self.assertEqual(st(self._open("D", 100.0, 130.0, 0.30, breached=True)),
                         "曾破位")

    def test_cushion_is_the_headline_number(self):
        """delta/年化是开仓那一刻的事, 缓冲是每天都在动的那个。"""
        import review
        row = review.open_csp_cells([self._open("X", 100.0, 116.6, 0.166)])[0]
        self.assertIn("+16.6%", row)

    def test_missing_fields_degrade_not_crash(self):
        """一行缺字段不该炸掉整份报告 (与坏 JSONL 行跳过同一条容错口径)。"""
        import review
        cells = review.open_csp_cells([{"kind": "csp", "status": "open",
                                        "strike": 10.0}])
        self.assertEqual(cells[0][0], "—")
        self.assertEqual(cells[0][-1], "无价格")

    def test_appears_in_both_renderers(self):
        import review
        res = [self._open("GOOG", 325.0, 350.87, 0.08)]
        t, m = review.summarize(res), review.summarize_md(res)
        for frag in ("GOOG", "+8.0%", "325"):
            self.assertIn(frag, t, frag)
            self.assertIn(frag, m, frag)
        self.assertIn("在途", m)

    def test_capped_like_the_others(self):
        import review
        rows = [self._open(f"S{i:02d}", 100.0, 100 + i, i / 100)
                for i in range(30)]
        shown, more = review._capped(review.open_csp_cells(rows))
        self.assertEqual(len(shown), review.MAX_TABLE_ROWS)
        self.assertEqual(more, 10)
        self.assertIn("另有 10 笔", chr(10).join(review.open_csp_table(rows)))



class TestOpenCspDelta(unittest.TestCase):
    """在途管理线用 delta 不用缓冲 —— 缓冲不含时间与波动率。"""

    def test_iv_from_delta_round_trips(self):
        """由 delta 反推 σ, 代回 scanner.bs_delta 必须还原那个 delta。"""
        import review
        for target in (0.10, 0.12, 0.15):
            iv = review.iv_from_delta(103.23, 85.0, 23 / 365, target)
            self.assertIsNotNone(iv)
            back = abs(sc.bs_delta(103.23, 85.0, 23 / 365, sc.RATE, iv, False))
            self.assertAlmostEqual(back, target, places=3)

    def test_unreachable_delta_returns_none_not_a_fake_sigma(self):
        """|delta| 对 σ **非单调**: σ→∞ 时 d1→∞、N(d1)→1, OTM put 的
        |delta| = 1−N(d1) → 0, 所以它先升后降有个峰。

        103.23/85P/23天 的峰只到 ~0.26 —— 0.30 物理上到不了。这时必须返回
        None 而不是一个凑出来的 σ。(最初的注释写的是"单调", 被这条测出来。)
        """
        import review
        peak = max(abs(sc.bs_delta(103.23, 85.0, 23 / 365, sc.RATE, x / 10, False))
                   for x in range(1, 50))
        self.assertLess(peak, 0.30)
        self.assertIsNone(review.iv_from_delta(103.23, 85.0, 23 / 365, 0.30))

    def test_bisect_finds_the_realistic_root(self):
        """先升后降 = 两个根; 要的是低的那个 (股票 σ 通常 <1.5)。"""
        import review
        iv = review.iv_from_delta(103.23, 85.0, 23 / 365, 0.15)
        self.assertLess(iv, 1.5)

    def test_cushion_alone_cannot_tell_these_apart(self):
        """同样 5% 缓冲: 剩 2 天 vs 剩 30 天的高波动票, delta 差一个量级。

        这正是不用缓冲当判据的理由。
        """
        import review
        near = {"strike": 100.0, "delta": 0.12, "dte": 5,
                "spot_at_rec": 112.0, "iv": 0.25}
        far = {"strike": 100.0, "delta": 0.12, "dte": 45,
               "spot_at_rec": 112.0, "iv": 0.80}
        d_near = review.current_put_delta(near, 105.0, 2)
        d_far = review.current_put_delta(far, 105.0, 30)
        self.assertLess(d_near, 0.10)          # 剩 2 天, 基本没事
        self.assertGreater(d_far, 0.25)        # 剩 30 天高波动, 该盯
        self.assertGreater(d_far, d_near * 3)

    def test_stored_iv_preferred_over_derived(self):
        import review
        r = {"strike": 100.0, "delta": 0.12, "dte": 30,
             "spot_at_rec": 120.0, "iv": 0.50}
        with_iv = review.current_put_delta(r, 110.0, 20)
        r2 = dict(r); r2.pop("iv")
        derived = review.current_put_delta(r2, 110.0, 20)
        self.assertIsNotNone(with_iv)
        self.assertIsNotNone(derived)
        self.assertNotAlmostEqual(with_iv, derived, places=3)

    def test_no_iv_and_no_entry_spot_returns_none(self):
        """回填行若连缓冲都没有, 就诚实地算不出 —— 不编一个。"""
        import review
        self.assertIsNone(review.current_put_delta(
            {"strike": 100.0, "delta": 0.12, "dte": 30}, 110.0, 20))

    def test_status_bands_use_delta(self):
        import review
        def st(**o):
            r = {"kind": "csp", "symbol": "X", "date": "2026-09-01",
                 "exp": "2026-10-01", "strike": 100.0, "mid": 1.0,
                 "status": "open", "last_px": 110.0, "cushion_now": 0.10,
                 "dte_left": 20, "itm_now": False}
            r.update(o)
            return review.open_csp_cells([r])[0][-1]
        self.assertEqual(st(delta_now=0.35), "⚠ Δ0.35 该管理")
        self.assertEqual(st(delta_now=0.22), "注意 Δ0.22")
        self.assertEqual(st(delta_now=0.05), "安全")
        self.assertEqual(st(last_px=95.0, itm_now=True), "⚠ 已破行权价")
        # 算不出 delta 时退回缓冲, 且标 ? 说明是降级判据
        self.assertEqual(st(cushion_now=0.02), "接近 (<5%)?")

    def test_sorted_by_delta_desc_not_cushion(self):
        """缓冲厚但 delta 高的必须排在前面 —— 实测 ISRG 就是这种。"""
        import review
        thick = {"kind": "csp", "symbol": "THICK", "date": "2026-09-01",
                 "exp": "2026-10-01", "strike": 100.0, "status": "open",
                 "last_px": 122.0, "cushion_now": 0.22, "delta_now": 0.18,
                 "dte_left": 17}
        thin = {"kind": "csp", "symbol": "THIN", "date": "2026-09-01",
                "exp": "2026-10-01", "strike": 100.0, "status": "open",
                "last_px": 108.0, "cushion_now": 0.08, "delta_now": 0.04,
                "dte_left": 10}
        self.assertEqual([c[0] for c in review.open_csp_cells([thin, thick])],
                         ["THICK", "THIN"])

    def test_entry_spot_recovered_from_cushion(self):
        """CSP 行不带 IV, 但 "缓冲 17.7%" 能还原开仓现价。"""
        import review
        rpt = ("- **CSP (常规)**: SELL HOOD 2026-10-09 85P @ ~1.02 — "
               "delta 0.10, 23DTE, 年化 ~19%, 缓冲 17.7%, BE 83.97, OI 854")
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "2026-09-16-close.md").write_text(rpt, encoding="utf-8")
            rows = review.backfill_rows(Path(td))
        self.assertAlmostEqual(rows[0]["spot_at_rec"], 85 / (1 - 0.177), places=1)
        self.assertAlmostEqual(rows[0]["cushion_pct"], 17.7, places=4)

    def test_header_says_open_date(self):
        import review
        self.assertIn("开仓日期", [h for h, _, _ in review.OPEN_CSP_HDR])
        self.assertNotIn("入手", [h for h, _, _ in review.OPEN_CSP_HDR])


class TestLeapExpiryMaturity(unittest.TestCase):
    """到期周期成熟度 + OI/BE% 软门 (2026-09-22, 09-23 改正)。

    起因是 2026-09-21 的 TSM 2029-01-19 340C: OI=1, 作为 🟢 动作项发了出去。
    第一版据此设了"OI 可成交地板"硬拦 —— **被同一天的数据证伪**: 那张的双边
    价差只有 2.0% (当天八张 LEAP 里最窄), 做市商在真报价; 而 OI=97 放行的
    COHR 价差反而 5.7%。OI 量的是已累积持仓, 不是当下能不能成交。

    真正的根因是**到期选错了**: |851-730| < |487-730|, 扫描器在 2029 周期
    上市当天就跳了过去, 而成熟的 2028 链就在旁边。所以改成按链的成熟度让位,
    OI/价差/BE% 一律留在 passes() 里做软门 + 旗标。
    """

    EXP, DTE = "2028-01-21", 486

    def _calls(self, spot, sigma, oi, dte):
        T = dte / 365.0
        traded = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=1)
        rows = []
        for i in range(24):
            k = round(spot * (0.50 + 0.02 * i), 2)      # 50 … 96
            px = sc.bs_price(spot, k, T, sc.RATE, sigma, is_call=True)
            half = max(px * 0.005, 0.005)
            rows.append({"strike": k, "lastPrice": px, "lastTradeDate": traded,
                         "openInterest": oi, "bid": px - half, "ask": px + half})
        return pd.DataFrame(rows)

    def _cc(self, spot=100.0, sigma=0.35, oi=3000, exp=None, dte=None):
        exp, dte = exp or self.EXP, dte or self.DTE
        return _FakeCC(_FakeChain(self._calls(spot, sigma, oi, dte),
                                  pd.DataFrame([])),
                       expiries=[(exp, dte)])

    def _multi_cc(self, chains, spot=100.0, sigma=0.35):
        """chains: [(exp, dte, 每档 OI)] —— 每个到期一条独立的链。"""
        by_exp = {e: _FakeChain(self._calls(spot, sigma, oi, d), pd.DataFrame([]))
                  for e, d, oi in chains}

        class _MultiCC:
            def expiries(_self):
                return [(e, d) for e, d, _ in chains]

            def chain(_self, exp):
                return by_exp[exp]

        return _MultiCC()

    def _cfg(self):
        return {"kind": "stock", "high_beta": False}

    def test_fresh_cycle_yields_to_the_mature_one(self):
        """TSM 2026-09-21 的复现: 851 天那条更接近 730, 但整条链几乎是空的。"""
        cc = self._multi_cc([("2029-01-19", 851, 1),      # 刚上市
                             ("2028-01-21", 487, 3000)])  # 成熟
        t = sc.leap_ticket(cc, 100.0, self._cfg(), None, sc.SETTINGS_DEFAULTS)
        self.assertNotIn("skip_reason", t)
        self.assertEqual(t["exp"], "2028-01-21")          # 让位给成熟的
        self.assertTrue(any("周期新上市" in n for n in t["notes"]))

    def test_two_mature_cycles_keep_the_730_preference(self):
        """两条都成熟时厚度差不到一个量级 —— 这条规则不该咬合, 730 偏好照旧。

        (少了这条断言, 把 ratio 设成 1 也是绿的, 等于按 OI 总量选到期。)"""
        cc = self._multi_cc([("2029-01-19", 851, 3000),
                             ("2028-01-21", 487, 9000)])   # 厚 3 倍, 不到 10
        t = sc.leap_ticket(cc, 100.0, self._cfg(), None, sc.SETTINGS_DEFAULTS)
        self.assertEqual(t["exp"], "2029-01-19")           # 仍按距离 730 选
        self.assertFalse(any("周期新上市" in n for n in t["notes"]))

    def test_far_mature_cycle_outside_slack_is_not_considered(self):
        """让位只在 slack 窗口内发生 —— 否则会为了链厚跑到 DTE 带的另一头。"""
        s = dict(sc.SETTINGS_DEFAULTS, leap_exp_dte_slack=50)
        cc = self._multi_cc([("2029-01-19", 851, 1),
                             ("2028-01-21", 487, 3000)])   # 距离差 122 > 50
        t = sc.leap_ticket(cc, 100.0, self._cfg(), None, s)
        self.assertEqual(t["exp"], "2029-01-19")
        self.assertEqual(t["oi"], 1)                       # 空链照出, 只带旗标

    def test_low_oi_is_a_note_about_exit_not_a_reject(self):
        """OI 低不再拒单 —— 第一版的硬拦被 2.0% 价差那组数据证伪。

        措辞也要对: 代价在**平仓端**, 不是"买不到"。"""
        cc = self._multi_cc([("2029-01-19", 851, 1)])
        t = sc.leap_ticket(cc, 100.0, self._cfg(), None, sc.SETTINGS_DEFAULTS)
        self.assertNotIn("skip_reason", t)                 # 照出票
        self.assertEqual(t["oi"], 1)
        note = next(n for n in t["notes"] if n.startswith("OI "))
        self.assertIn("平仓", note)
        self.assertIn("ask", note)                         # 成本按 ask 估
        self.assertNotIn("买不到", note)

    def test_thin_wording_only_below_the_thin_line(self):
        # OI 300 < 500 但远高于 50: 是"流动性弱", 不是"几乎无二级市场"
        cc = self._multi_cc([("2029-01-19", 851, 300)])
        t = sc.leap_ticket(cc, 100.0, self._cfg(), None, sc.SETTINGS_DEFAULTS)
        note = next(n for n in t["notes"] if n.startswith("OI "))
        self.assertIn("流动性弱", note)
        self.assertNotIn("无二级市场", note)

    def test_be_gate_shifts_the_pick_deeper(self):
        """BE% 进 passes() 的**行为**证据 (光断言旗标存在测不到这条 ——
        旗标是 pick 之后单独加的)。

        sigma 0.55 下 delta 带内 BE% 从 10.7% 爬到 17.9%, 正好跨过 12%:
        没有这条门时挑最贴近 0.80 delta 的那张 (BE 14%), 有门时 clean 只
        剩深档, 选中的那张 BE 落回 12% 以内。"""
        cc = self._cc(sigma=0.55)
        t = sc.leap_ticket(cc, 100.0, self._cfg(), None, sc.SETTINGS_DEFAULTS)
        self.assertNotIn("skip_reason", t)
        self.assertLessEqual(t["be_pct"], sc.SETTINGS_DEFAULTS["leap_max_be_pct"])
        # 门不存在时会选到的那张: 带内最贴近目标 delta 的 —— 它 BE 超标
        loose = dict(sc.SETTINGS_DEFAULTS, leap_max_be_pct=999.0)
        t2 = sc.leap_ticket(self._cc(sigma=0.55), 100.0, self._cfg(), None,
                            loose)
        self.assertGreater(t2["be_pct"], sc.SETTINGS_DEFAULTS["leap_max_be_pct"])
        self.assertNotEqual(t["strike"], t2["strike"])
        self.assertLess(t["strike"], t2["strike"])      # 更深的 ITM

    def test_be_pct_is_a_soft_gate_not_a_skip(self):
        # 高 IV -> 外在价值厚 -> BE% 破 12%。软门: 照出票, 只挂旗标。
        t = sc.leap_ticket(self._cc(sigma=1.2), 100.0, self._cfg(), None,
                           sc.SETTINGS_DEFAULTS)
        self.assertNotIn("skip_reason", t)
        self.assertGreater(t["be_pct"], sc.SETTINGS_DEFAULTS["leap_max_be_pct"])
        self.assertTrue(any("到盈亏平衡" in n for n in t["notes"]))

    def test_be_pct_equals_extrinsic_over_spot(self):
        # ITM call 的恒等式 BE = 现价 + 外在价值。BE% 与 extrinsic_pct 量的是
        # 同一件事、分母不同 —— 两条门一起调时这条断言会挡住把它们当独立
        # 维度看的误解。
        t = sc.leap_ticket(self._cc(), 100.0, self._cfg(), None,
                           sc.SETTINGS_DEFAULTS)
        self.assertNotIn("skip_reason", t)
        extrinsic = t["mid"] - max(100.0 - t["strike"], 0.0)
        self.assertAlmostEqual(t["be_pct"], extrinsic / 100.0 * 100, places=6)

    def test_be_note_carries_the_annualized_cross_check(self):
        # 12% 是绝对幅度, 对长年份 LEAP 偏严: 同样 16% 的 BE, 850 天那张
        # 折年只有 ~7%/年。旗标必须把这个数一起给出来, 否则人只能照着
        # 一个对期限盲的数字做决定。
        t = sc.leap_ticket(self._cc(sigma=1.2, exp="2029-01-19", dte=851),
                           100.0, self._cfg(), None, sc.SETTINGS_DEFAULTS)
        note = next(n for n in t["notes"] if "到盈亏平衡" in n)
        self.assertIn("%/年", note)
        self.assertAlmostEqual(t["insurance_pct_yr"],
                               t["be_pct"] / (851 / 365.0), places=6)

    def test_journal_units_match_the_backfill_parser(self):
        # be_pct_at_rec 是小数, extrinsic_pct 是百分数 —— 与 review.py 的
        # 回填一致。错了会让同一列里 scan 行和 backfill 行差 100 倍, 而
        # 旗标只在越界时显形, 这种错能安静地躺很久。
        t = sc.leap_ticket(self._cc(sigma=1.2), 100.0, self._cfg(), None,
                           sc.SETTINGS_DEFAULTS)
        rs = [{"symbol": "AAA", "tech": {"close": 100.0}, "leap": t,
               "cfg": {"value_zone": [80.0, 95.0], "kind": "stock"}}]
        row = sc.journal_rows(rs, "2026-09-22", "close", {})[0]
        self.assertAlmostEqual(row["be_pct_at_rec"], t["be_pct"] / 100)
        self.assertLess(row["be_pct_at_rec"], 1.0)          # 小数不是百分数
        self.assertEqual(row["extrinsic_pct"], t["extrinsic_pct"])
        self.assertGreater(row["extrinsic_pct"], 1.0)       # 百分数不是小数


def _gbm_closes(vols_by_year, seed=7, start=100.0):
    """合成日线: 每年一段, 年化波动按 vols_by_year 给 (252 根/年)。"""
    import random
    rnd = random.Random(seed)
    px, out = start, [start]
    for vol in vols_by_year:
        sd = vol / math.sqrt(252)
        for _ in range(252):
            px *= math.exp(rnd.gauss(0.0, sd))
            out.append(px)
    return out


class TestLeapIvBand(unittest.TestCase):
    """LEAP 的 IV 档位 (2026-09-25): 平值 IV ÷ **自身**滚动实际波动中位数,
    取代 30 天口径的自建 IVP>60, 也取代第一版的分位法 (lesson.md 2026-09-25:
    长窗口分布很窄, IV 只比中位数高 ~15% 在分位上就是 81-99)。同一天 NVDA/IBM 的 Jan'28
    平值 IV 都是 ~39%, 比值却是 0.78 / 1.67 —— 绝对值不跨标的比。

    合成日线: flat40 的实际波动中位数 0.404, 近1年 0.366 / 近2年 0.388。"""

    S = sc.SETTINGS_DEFAULTS
    DTE = 486

    def test_bands_follow_own_history(self):
        flat40 = _gbm_closes([0.40] * 10)
        band = lambda iv, c=flat40: sc.leap_iv_band(iv, c, self.DTE, self.S)["band"]
        self.assertEqual(band(0.30), "A")          # 0.74 倍
        self.assertEqual(band(0.44), "B")          # 1.09 倍: 常见水平, 不算贵
        self.assertEqual(band(0.55), "C")          # 1.36 倍
        # 同一个 30%: 放在 20% 波动的标的上就是贵 (1.48 倍)
        self.assertEqual(band(0.30, _gbm_closes([0.20] * 10)), "C")

    def test_ratio_does_not_depend_on_expiry(self):
        """分位法的毛病: 同一只 TSM、同样 42% 的 IV, 2028 到期 81 分位、2029 到期
        94 分位 —— 窗口越长分布越窄。中位数不随窗口长度变, 比值也就不变。"""
        flat40 = _gbm_closes([0.40] * 10)
        near = sc.leap_iv_band(0.45, flat40, 486, self.S)
        far = sc.leap_iv_band(0.45, flat40, 851, self.S)
        self.assertAlmostEqual(near["ratio"], far["ratio"], places=2)
        self.assertEqual(near["band"], far["band"])

    def test_absolute_gate_overrides_ratio(self):
        """IONQ 型: 77% 只有自身实际波动中位数的 0.8 倍, 照样过不了 58% 绝对门。"""
        wild = _gbm_closes([0.95] * 6)
        g = sc.leap_iv_band(0.77, wild, self.DTE, self.S)
        self.assertLess(g["ratio"], 1.0)
        self.assertEqual(g["band"], "D")

    def test_bump_when_iv_beats_recent_regime(self):
        """NVDA 型: 早年波动高、近两年低 —— 长历史中位数把 IV 显得便宜,
        连近两年实际波动都比不过的 IV 要升一档。"""
        closes = _gbm_closes([0.60] * 8 + [0.25] * 2)
        g = sc.leap_iv_band(0.35, closes, self.DTE, self.S)
        self.assertLess(g["ratio"], 1.0)
        self.assertTrue(g["bumped"])
        self.assertEqual(g["band"], "B")

    def test_regime_up_flagged_not_auto_downgraded(self):
        """IBM/GLD 型: 近两年波动上移, IV 低于近期实际波动 —— 只标记, 不自动降档。"""
        closes = _gbm_closes([0.20] * 8 + [0.50] * 2)
        g = sc.leap_iv_band(0.40, closes, self.DTE, self.S)
        self.assertEqual(g["band"], "C")
        self.assertTrue(g["regime_up"])
        self.assertFalse(g["bumped"])

    def test_no_reading_without_enough_history_or_iv(self):
        self.assertIsNone(sc.leap_iv_band(0.40, _gbm_closes([0.4])[:200],
                                          self.DTE, self.S))
        self.assertIsNone(sc.leap_iv_band(None, _gbm_closes([0.4] * 3),
                                          self.DTE, self.S))

    def test_thresholds_come_from_settings(self):
        flat40 = _gbm_closes([0.40] * 10)
        self.assertEqual(sc.leap_iv_band(0.55, flat40, self.DTE, self.S)["band"], "C")
        # C 线同时是升档线, 放宽到 1.5 两处一起松 (0.55 < 1.5 x 近两年 0.388)
        loose = {**self.S, "leap_iv_ratio_bands": [1.0, 1.5]}
        self.assertEqual(sc.leap_iv_band(0.55, flat40, self.DTE, loose)["band"], "B")


class TestAttachLeapIvBand(unittest.TestCase):
    def _cc(self, iv=0.35, closes=None, boom=False, yahoo_iv=0.90):
        traded = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=1)

        def leg(is_call):
            px = sc.bs_price(100.0, 100.0, 486 / 365.0, sc.RATE, iv, is_call)
            return pd.DataFrame([{"strike": 100.0, "bid": px - 0.05, "ask": px + 0.05,
                                  "lastPrice": px, "lastTradeDate": traded,
                                  "openInterest": 900,
                                  "impliedVolatility": yahoo_iv}])

        chain = _FakeChain(leg(True), leg(False))
        hist = pd.DataFrame({"Close": closes or _gbm_closes([0.40] * 10)})

        class _Tk:
            def history(_self, **kw):
                if boom:
                    raise ConnectionError("yahoo down")
                return hist

        class _CC:
            tk = _Tk()

            def chain(_self, exp):
                return chain

        return _CC()

    def _ticket(self):
        return {"exp": "2028-01-21", "dte": 486, "strike": 80.0, "mid": 30.0,
                "delta": 0.80, "notes": ["仓位: ..."]}

    def test_gauge_and_note_attached(self):
        t = self._ticket()
        sc.attach_leap_iv_band(t, self._cc(iv=0.30), 100.0, sc.SETTINGS_DEFAULTS)
        self.assertEqual(t["iv_gauge"]["band"], "A")
        # 平值 IV 来自 mid 反解, 不是 Yahoo 列的 0.90 (lesson.md 2026-09-24)
        self.assertAlmostEqual(t["iv_gauge"]["atm_iv"], 0.30, places=3)
        self.assertEqual(t["iv_gauge"]["atm_src"], "mid")
        self.assertTrue(t["notes"][0].startswith("IV 档位 A"))
        self.assertIn("实际波动中位数", t["notes"][0])
        self.assertIn("平值 IV 30% (Yahoo)", t["notes"][0])   # 假链没有 symbol: 不走 CBOE
        self.assertNotIn("CBOE 不可用", t["notes"][0])
        self.assertEqual(t["notes"][0], t["iv_gauge"]["note"])
        self.assertFalse(sc.leap_iv_over_gate(t))

    def test_index_uses_its_own_bump_line_and_says_so(self):
        """指数走 leap_iv_ratio_bands_index: 默认与个股同线 (9/25 回测后 1.35 → 1.25),
        设置分开时各用各的, 报告里写明用的是指数口径。"""
        # 近两年实际波动 0.194: 0.25 落在 1.25x (0.242) 与 1.35x (0.262) 之间
        closes = _gbm_closes([0.30] * 8 + [0.20] * 2)
        stock, index = self._ticket(), self._ticket()
        sc.attach_leap_iv_band(stock, self._cc(iv=0.25, closes=closes), 100.0,
                               sc.SETTINGS_DEFAULTS)
        sc.attach_leap_iv_band(index, self._cc(iv=0.25, closes=closes), 100.0,
                               sc.SETTINGS_DEFAULTS, index=True)
        self.assertTrue(stock["iv_gauge"]["bumped"])
        self.assertTrue(index["iv_gauge"]["bumped"])          # 默认同线
        self.assertIn("指数口径 C 线 1.25 倍", index["notes"][0])
        self.assertNotIn("指数口径", stock["notes"][0])
        wide = {**sc.SETTINGS_DEFAULTS, "leap_iv_ratio_bands_index": [1.0, 1.35]}
        loose = self._ticket()
        sc.attach_leap_iv_band(loose, self._cc(iv=0.25, closes=closes), 100.0,
                               wide, index=True)
        self.assertFalse(loose["iv_gauge"]["bumped"])         # 分开时各用各的
        self.assertIn("指数口径 C 线 1.35 倍", loose["notes"][0])

    def test_c_band_note_says_deep_itm_and_halves_single_stocks(self):
        flat20 = _gbm_closes([0.20] * 10)            # 0.30 → 1.48 倍, C 档
        stock, index = self._ticket(), self._ticket()
        sc.attach_leap_iv_band(stock, self._cc(iv=0.30, closes=flat20), 100.0,
                               sc.SETTINGS_DEFAULTS)
        sc.attach_leap_iv_band(index, self._cc(iv=0.30, closes=flat20), 100.0,
                               sc.SETTINGS_DEFAULTS, index=True)
        for t in (stock, index):
            self.assertEqual(t["iv_gauge"]["band"], "C")
            self.assertIn("只做本票这类深度实值", t["notes"][0])
            self.assertIn("不等回落", t["notes"][0])
            self.assertFalse(sc.leap_iv_over_gate(t))
        self.assertIn("个股未经回测, 仓位减半", stock["notes"][0])
        self.assertNotIn("仓位减半", index["notes"][0])

    def test_atm_from_last_trades_is_labelled(self):
        cc = self._cc(iv=0.30)
        for leg in (cc.chain("x").calls, cc.chain("x").puts):
            leg["bid"], leg["ask"] = 0.0, 0.0
        t = self._ticket()
        sc.attach_leap_iv_band(t, cc, 100.0, sc.SETTINGS_DEFAULTS)
        self.assertEqual(t["iv_gauge"]["atm_src"], "last")
        self.assertIn("(Yahoo·含成交价)", t["notes"][0])

    def test_failure_is_said_not_silently_fallen_back(self):
        t = self._ticket()
        sc.attach_leap_iv_band(t, self._cc(boom=True), 100.0, sc.SETTINGS_DEFAULTS)
        self.assertNotIn("iv_gauge", t)
        self.assertIn("IV 档位计算失败", t["notes"][0])
        self.assertFalse(sc.leap_iv_over_gate(t))     # 无读数不改写


class TestLeapIvBandNotes(unittest.TestCase):
    """档位 note 的两类附加标注 (lesson.md 2026-09-25)。"""

    def _attach(self, iv, closes):
        t = {"exp": "2028-01-21", "dte": 486, "notes": []}
        sc.attach_leap_iv_band(t, TestAttachLeapIvBand()._cc(iv=iv, closes=closes),
                               100.0, sc.SETTINGS_DEFAULTS)
        return t

    def test_edge_of_band_is_flagged(self):
        # flat40 中位数 0.404: 0.50 -> 1.24 倍, 贴 1.25 线; 0.44 -> 1.09 倍, 不贴
        flat40 = _gbm_closes([0.40] * 10)
        self.assertIn("贴近 1.25 分界", self._attach(0.50, flat40)["notes"][0])
        self.assertNotIn("贴近", self._attach(0.44, flat40)["notes"][0])

    def test_edge_of_absolute_gate_is_flagged(self):
        """SOFI 型: 58.5% 刚过绝对门, 本身比自身历史还便宜。"""
        wild = _gbm_closes([0.62] * 6)
        n = self._attach(0.585, wild)["notes"][0]
        self.assertTrue(n.startswith("IV 档位 D"))
        self.assertIn("贴近 58% 绝对门", n)

    def test_stale_long_median_flagged_when_iv_below_recent_high(self):
        """GLD 型: 近两年波动翻倍, IV 夹在近1年与近2年实际波动之间 —— C 档,
        但要提示长期中位数可能过时。"""
        closes = _gbm_closes([0.14] * 8 + [0.24, 0.30])
        t = self._attach(0.25, closes)
        self.assertEqual(t["iv_gauge"]["band"], "C")
        self.assertIn("长期中位数可能过时", t["notes"][0])


class TestMidFirstIv(unittest.TestCase):
    """LEAP 的合约 IV 先 mid 反解, 失败才退回 Yahoo 列 (lesson.md 2026-09-24):
    Yahoo 列对深度实值系统性偏高 ~9 pts, delta 跟着偏低。"""

    T = 486 / 365.0

    def _row(self, strike, px, yahoo_iv):
        return pd.Series({"strike": strike, "impliedVolatility": yahoo_iv,
                          "bid": px - 0.1, "ask": px + 0.1})

    def test_mid_wins_over_yahoo_column(self):
        px = sc.bs_price(222.57, 170.0, self.T, sc.RATE, 0.42, True)
        iv, src = sc.mid_first_iv(self._row(170.0, px, 0.517), px, 222.57,
                                  self.T, True)
        self.assertEqual(src, "mid")
        self.assertAlmostEqual(iv, 0.42, places=3)

    def test_falls_back_when_mid_below_no_dividend_bound(self):
        """KO 65C 型: 有股息的深度实值, mid 低于无股息 BS 下界, 反解不出。"""
        iv, src = sc.mid_first_iv(self._row(65.0, 26.82, 0.324), 26.82, 89.29,
                                  self.T, True)
        self.assertEqual((iv, src), (0.324, "yahoo"))

    def test_nothing_usable(self):
        self.assertEqual(sc.mid_first_iv(self._row(65.0, 26.82, float("nan")),
                                         None, 89.29, self.T, True), (None, None))

    def test_last_trade_price_is_labelled_as_such(self):
        """盘后没有盘口, _mark 落到最近成交价 —— 反解的不是 mid, 标注要说实话。"""
        calls = TestLeapExpiryMaturity()._calls(100.0, 0.35, 3000, 486)
        calls["bid"], calls["ask"] = 0.0, 0.0
        cc = _FakeCC(_FakeChain(calls, pd.DataFrame([])),
                     expiries=[("2028-01-21", 486)])
        t = sc.leap_ticket(cc, 100.0, {"kind": "stock", "high_beta": False},
                           None, sc.SETTINGS_DEFAULTS)
        self.assertEqual(t["src"], "last")
        self.assertEqual(t["iv_src"], "last")
        self.assertEqual(sc.iv_src_tag(t), " (成交价反解)")

    def test_leap_ticket_records_mid_source(self):
        cc = TestLeapExpiryMaturity()._cc()
        t = sc.leap_ticket(cc, 100.0, {"kind": "stock", "high_beta": False},
                           None, sc.SETTINGS_DEFAULTS)
        self.assertEqual(t["iv_src"], "mid")
        self.assertFalse(any("Yahoo 列" in n for n in t["notes"]))

    def test_display_tag_keeps_review_regex_working(self):
        import review
        for src, tag in (("mid", "(mid反解)"), ("last", "(成交价反解)"),
                         ("yahoo", "(⚠Yahoo列)")):
            line = f"合约 IV 42%{sc.iv_src_tag({'iv_src': src})}, OI 900"
            self.assertIn(tag, line)
            self.assertEqual(review.CIV_RE.search(line).group(1), "42")
        self.assertEqual(sc.iv_src_tag({}), "")        # 旧票没有来源字段


class TestActionBlockLeapIvBand(unittest.TestCase):
    LEAP = {"exp": "2028-01-21", "strike": 180.0, "mid": 70.0, "delta": 0.80,
            "iv": 0.40}

    def _r(self, band, index=False):
        leap = dict(self.LEAP, notes=[])
        if band:
            leap["iv_gauge"] = {"band": band, "atm_iv": 0.39, "ratio": 1.31,
                                "med_rv": 0.30, "index": index,
                                "note": f"IV 档位 {band}: ..."}
        return {"symbol": "NVDA", "error": None, "tech": {"close": 225.0},
                "notes": [], "state": "CONFIRMED", "leap": leap, "csp": None,
                "iv30": 0.31, "cfg": {"value_zone": None, "options": True}}

    def test_c_band_keeps_ticket_with_deep_itm_tag(self):
        """9/25 起 C 档不改写成 spread: 照出 🟢 深度实值票, 行尾写明做法;
        个股多一句仓位减半 (未经回测), 指数没有。"""
        stock = "\n".join(sc.action_block([self._r("C")]))
        self.assertIn("🟢", stock)
        self.assertNotIn("🟡", stock)
        self.assertIn("BUY 2028-01-21 180C", stock)
        self.assertIn("IV C 档: 只做深度实值, 个股仓位减半", stock)
        index = "\n".join(sc.action_block([self._r("C", index=True)]))
        self.assertIn("IV C 档: 只做深度实值", index)
        self.assertNotIn("仓位减半", index)
        etf = self._r("C")
        etf["leap"]["iv_gauge"]["kind"] = "etf"          # GLD / DRAM: 不叫"个股"
        self.assertIn("只做深度实值, ETF仓位减半", "\n".join(sc.action_block([etf])))

    def test_d_band_says_no_leap(self):
        text = "\n".join(sc.action_block([self._r("D")]))
        self.assertIn("不用 LEAP", text)

    def test_a_b_and_missing_keep_the_ticket(self):
        for band in ("A", "B", None):
            text = "\n".join(sc.action_block([self._r(band)]))
            self.assertIn("🟢", text, band)
            self.assertIn("BUY 2028-01-21 180C", text, band)

    def test_journal_carries_band_and_review_flags_it(self):
        import review
        r = self._r("C")
        r["leap"]["iv_src"] = "mid"
        rows = sc.journal_rows([r], "2026-09-24", "close", {})
        self.assertEqual(rows[0]["iv_band"], "C")
        self.assertEqual(rows[0]["iv_ratio"], 1.31)
        self.assertEqual(rows[0]["iv_src"], "mid")
        self.assertIn("IVC档", review.leap_flags(rows[0]))
        self.assertEqual(review.leap_flags({"iv_band": "B"}), "—")


class TestReviewLeapByBand(unittest.TestCase):
    """todo.md #3 的前向验证: 复盘按开仓 IV 档位分组 (2026-09-28)。"""

    def _row(self, band, ret, days, itm=True, ratio=None):
        return {"kind": "leap", "symbol": "X", "date": "2026-09-01", "strike": 80.0,
                "mid": 15.0, "last_px": 100.0 if itm else 70.0, "itm_now": itm,
                "underlying_ret": ret, "days_held": days, "iv_band": band,
                "iv_ratio": ratio, "status": "open_unrealized", "source": "scan"}

    def test_groups_in_band_order_with_legacy_last(self):
        import review
        rows = [self._row("C", 0.10, 200, ratio=1.4), self._row(None, 0.02, 400),
                self._row("A", -0.05, 30, itm=False, ratio=0.9), self._row("C", 0.20, 10, ratio=1.3)]
        out = review.leap_band_rows(rows)
        self.assertEqual([x[0] for x in out], ["A", "C", "未记录"])
        a, c, legacy = out
        self.assertEqual(c[1:5], (2, 1, 2, 2))            # 笔数 / 满6个月 / ITM / 越过BE
        self.assertAlmostEqual(c[5], 0.15)                 # 正股涨跌中位
        self.assertAlmostEqual(c[6], 1.35)                 # 平均比值
        self.assertEqual(a[3], 0)                          # A 档那张不在 ITM
        self.assertIsNone(legacy[6])

    def test_silent_until_any_band_recorded(self):
        import review
        self.assertEqual(review.leap_band_rows([self._row(None, 0.1, 100)]), [])

    def test_both_renderers_show_the_breakdown(self):
        import review
        res = [self._row("B", 0.05, 190, ratio=1.1)]
        t, m = review.summarize(res), review.summarize_md(res)
        self.assertIn("按开仓 IV 档位", t)
        self.assertIn("| B | 1 | 1 |", m)
        self.assertIn("满 6 个月", m)


class TestSpreadEarningsBuffer(unittest.TestCase):
    """回踩 spread 的财报缓冲 (2026-09-28): 与 LEAP 同口径, 被拦的回踩不烧标记。"""

    class _CC:
        def expiries(self):
            return [("2027-01-15", 113)]

        def chain(self, exp):
            raise AssertionError("财报缓冲内不该去取链")

    def _days(self, n):
        return (sc.datetime.now(sc.ET).date() + timedelta(days=n)).isoformat()

    def test_inside_buffer_skips_with_marker(self):
        t = sc.call_spread_ticket(self._CC(), 100.0, sc.SETTINGS_DEFAULTS, self._days(9))
        self.assertTrue(t["earnings_buffer"])
        self.assertIn("财报前 <=14 天不开回踩 spread", t["skip_reason"])

    def test_outside_buffer_goes_on_to_the_chain(self):
        with self.assertRaises(AssertionError):     # 走到了取链 = 没被财报拦
            sc.call_spread_ticket(self._CC(), 100.0, sc.SETTINGS_DEFAULTS, self._days(42))

    def test_deferred_retest_does_not_burn_one_shot_flag(self):
        prev = {"state": "TREND", "since": "2026-09-21"}
        r = {"state": "TREND", "retest": True, "retest_deferred": True}
        self.assertNotIn("retested", sc.next_persisted_state(prev, r, "2026-09-28"))
        r = {"state": "TREND", "retest": True}
        self.assertTrue(sc.next_persisted_state(prev, r, "2026-09-28")["retested"])


class TestCSPZoneFar(unittest.TestCase):
    """区内远档 CSP (2026-09-28): 价格在价值区上方较远时, 区内行权价 + delta <= 0.10
    + 年化达标才出票, 并标记。合成链同 TestCSPTicketZoneCap (spot 100, 21 DTE)。"""

    ZONE = [70.0, 86.0]          # 现价 100 在上沿上方 16%

    def _cc(self, sigma):
        return TestCSPTicketZoneCap()._cc(sigma=sigma)

    def test_picks_highest_in_zone_strike_under_delta_cap(self):
        # sigma 0.75: 86 档 delta ~0.17 超上限; 满足 <=0.10 的最高档是 80.5 (年化 ~19%)
        t = sc.csp_zone_far_ticket(self._cc(0.75), 100.0, "2026-11-20", self.ZONE,
                                   sc.SETTINGS_DEFAULTS)
        self.assertTrue(t["zone_far"])
        self.assertEqual(t["strike"], 80.5)
        self.assertLessEqual(t["delta"], 0.10)
        self.assertGreaterEqual(t["annualized_pct"], 10.0)
        self.assertTrue(t["notes"][0].startswith("区内远档"))

    def test_low_iv_stays_silent(self):
        self.assertIsNone(sc.csp_zone_far_ticket(self._cc(0.20), 100.0, "2026-11-20",
                                                 self.ZONE, sc.SETTINGS_DEFAULTS))

    def test_expiry_across_earnings_stays_silent(self):
        # 唯一到期 2026-10-02 跨财报 → 常规档是 ⏸ skip, 区内远档静默 None
        self.assertIsNone(sc.csp_zone_far_ticket(self._cc(0.75), 100.0, "2026-09-30",
                                                 self.ZONE, sc.SETTINGS_DEFAULTS))

    def test_regular_csp_unchanged_by_refactor(self):
        t = sc.csp_ticket(TestCSPTicketZoneCap()._cc(), 100.0, None, "2026-11-20",
                          "NORMAL", [70.0, 87.0], sc.SETTINGS_DEFAULTS)
        self.assertLessEqual(t["strike"], 87.0)
        self.assertFalse(t.get("zone_far"))

    def test_marker_in_label_action_line_and_journal(self):
        csp = {"exp": "2026-10-16", "strike": 250.0, "mid": 1.2, "delta": 0.09,
               "annualized_pct": 20.0, "zone_far": True}
        r = {"symbol": "COHR", "error": None, "tech": {"close": 291.4}, "notes": [],
             "state": "TREND", "leap": None, "csp": csp, "iv30": 0.7,
             "cfg": {"value_zone": [220.0, 260.0], "options": True}}
        self.assertEqual(sc.action_label(r), "区内CSP👇")
        self.assertIn("CSP[区内远档]: SELL 2026-10-16 250P", "\n".join(sc.action_block([r])))
        row = sc.journal_rows([r], "2026-09-28", "close", {})[0]
        self.assertTrue(row["zone_far"])


class TestContractIvPlaceholder(unittest.TestCase):
    """没有实时盘口时不认 Yahoo 的 IV 列 (2026-09-28 HOOD 105P: 占位 0.125 → delta 0.00)。"""

    T = 18 / 365.0

    def _row(self, px, yahoo_iv, live):
        half = 0.05 if live else 0.0
        return pd.Series({"strike": 105.0, "impliedVolatility": yahoo_iv,
                          "bid": px - half if live else 0.0, "ask": px + half if live else 0.0,
                          "lastPrice": px})

    def test_live_quote_keeps_yahoo_column(self):
        px = sc.bs_price(119.4, 105.0, self.T, sc.RATE, 0.64, False)
        self.assertAlmostEqual(sc.contract_iv(self._row(px, 0.61, True), px, 119.4, self.T, False), 0.61)

    def test_no_quote_ignores_placeholder_and_inverts(self):
        px = sc.bs_price(119.4, 105.0, self.T, sc.RATE, 0.64, False)
        iv = sc.contract_iv(self._row(px, 0.12501, False), px, 119.4, self.T, False)
        self.assertAlmostEqual(iv, 0.64, places=3)

    def test_zone_far_not_fooled_by_placeholder(self):
        """整条链无盘口 + 占位 IV: 修之前每档 delta 都是 0, 会挑区内最高档 86。"""
        cc = TestCSPTicketZoneCap()._cc(sigma=0.75)
        puts = cc._chain.puts
        puts["bid"], puts["ask"], puts["impliedVolatility"] = 0.0, 0.0, 0.12501
        t = sc.csp_zone_far_ticket(cc, 100.0, "2026-11-20", [70.0, 86.0], sc.SETTINGS_DEFAULTS)
        self.assertEqual(t["strike"], 80.5)
        self.assertLessEqual(t["delta"], 0.10)
        self.assertEqual(t["src"], "last")


class TestCboeAtmIv(unittest.TestCase):
    """LEAP 平值 IV 先取 CBOE, 不可用时退回 Yahoo 并写明原因 (2026-09-28)。"""

    S = sc.SETTINGS_DEFAULTS

    def _data(self, stamp="2026-09-25T16:00:00", spot=100.0, ivs=None):
        ivs = ivs or {("C", 100): 0.30, ("P", 100): 0.34, ("C", 90): 0.33}
        return {"last_trade_time": stamp, "current_price": spot, "options": [
            {"option": f"XYZ280121{r}{int(k * 1000):08d}", "iv": v} for (r, k), v in ivs.items()]}

    def test_atm_average_of_nearest_strike(self):
        iv, why = sc.cboe_atm_iv(self._data(), "XYZ", "2028-01-21", 100.4, "2026-09-25", self.S)
        self.assertAlmostEqual(iv, 0.32)
        self.assertEqual(why, "")

    def test_interpolates_between_bracketing_strikes(self):
        """SOFI 型: 低价股 LEAP 行权价间隔大, 现价 16.58 两侧是 15 / 18。"""
        data = self._data(spot=16.58, ivs={("C", 15): 0.60, ("P", 15): 0.62,
                                           ("C", 18): 0.54, ("P", 18): 0.56})
        iv, why = sc.cboe_atm_iv(data, "XYZ", "2028-01-21", 16.58, "2026-09-25", self.S)
        w = (16.58 - 15) / 3
        self.assertAlmostEqual(iv, (1 - w) * 0.61 + w * 0.55)
        self.assertEqual(why, "")
        wide = self._data(spot=16.58, ivs={("C", 10): 0.6, ("C", 25): 0.5})
        self.assertIn("间隔过宽", sc.cboe_atm_iv(wide, "XYZ", "2028-01-21", 16.58,
                                               "2026-09-25", self.S)[1])

    def test_rejects_other_day_spot_gap_missing_expiry_and_far_strike(self):
        cases = [
            (self._data(stamp="2026-09-24T16:00:00"), "2028-01-21", 100.0, "报价日"),
            (self._data(spot=104.0), "2028-01-21", 100.0, "相差过大"),
            (self._data(), "2029-01-19", 100.0, "没有 2029-01-19"),
            (self._data(ivs={("C", 80): 0.3}), "2028-01-21", 100.0, "偏离超过 5%"),
        ]
        for data, exp, spot, reason in cases:
            iv, why = sc.cboe_atm_iv(data, "XYZ", exp, spot, "2026-09-25", self.S)
            self.assertIsNone(iv, reason)
            self.assertIn(reason, why)

    def _cc_with_symbol(self):
        cc = TestAttachLeapIvBand()._cc(iv=0.30)
        cc.symbol = "XYZ"
        return cc

    def _ticket(self):
        return {"exp": "2028-01-21", "dte": 486, "notes": []}

    def test_attach_uses_cboe_when_it_passes(self):
        orig = sc.fetch_cboe_chain
        sc.fetch_cboe_chain = lambda sym, timeout: self._data()
        try:
            t = self._ticket()
            sc.attach_leap_iv_band(t, self._cc_with_symbol(), 100.0, self.S, as_of="2026-09-25")
        finally:
            sc.fetch_cboe_chain = orig
        self.assertEqual(t["iv_gauge"]["atm_src"], "cboe")
        self.assertIn("(CBOE)", t["notes"][0])

    def test_attach_falls_back_to_yahoo_and_says_why(self):
        def boom(sym, timeout):
            raise TimeoutError("slow")
        orig = sc.fetch_cboe_chain
        sc.fetch_cboe_chain = boom
        try:
            t = self._ticket()
            sc.attach_leap_iv_band(t, self._cc_with_symbol(), 100.0, self.S, as_of="2026-09-25")
        finally:
            sc.fetch_cboe_chain = orig
        self.assertEqual(t["iv_gauge"]["atm_src"], "mid")
        self.assertIn("(Yahoo)", t["notes"][0])
        self.assertIn("CBOE 不可用, 平值 IV 退回 Yahoo: CBOE 取数失败 (TimeoutError)", t["notes"][0])

    def test_yahoo_only_setting_skips_cboe(self):
        def never(sym, timeout):
            raise AssertionError("leap_iv_source=yahoo 不该取 CBOE")
        orig = sc.fetch_cboe_chain
        sc.fetch_cboe_chain = never
        try:
            t = self._ticket()
            sc.attach_leap_iv_band(t, self._cc_with_symbol(), 100.0,
                                   {**self.S, "leap_iv_source": "yahoo"}, as_of="2026-09-25")
        finally:
            sc.fetch_cboe_chain = orig
        self.assertNotIn("CBOE", t["notes"][0])


class TestIndexExtrinsicWarning(unittest.TestCase):
    """指数不拿外在价值做过滤, 只提示 (2026-09-28, todo.md #4)。
    合成链同 TestLeapExpiryMaturity (spot 100, 486 DTE); sigma 0.20 时带内
    0.75δ 附近的档外在 ~51%, 旧规则会让指数落进"无合约同时满足"。"""

    def _t(self, kind, s=sc.SETTINGS_DEFAULTS):
        cc = TestLeapExpiryMaturity()._cc(sigma=0.20)
        return sc.leap_ticket(cc, 100.0, {"kind": kind, "high_beta": False}, None, s)

    def test_index_is_warned_not_filtered(self):
        t = self._t("index")
        self.assertGreater(t["extrinsic_pct"], 40.0)
        self.assertTrue(0.70 <= t["delta"] <= 0.80)
        self.assertFalse(any("无合约同时满足" in n for n in t["notes"]))
        warn = [n for n in t["notes"] if n.startswith("⚠️ 外在价值")]
        self.assertEqual(len(warn), 1)
        self.assertIn(f"{t['extrinsic_pct']:.0f}%", warn[0])
        self.assertIn("保险费率", warn[0])
        self.assertIn("到盈亏平衡", warn[0])

    def test_stocks_keep_the_40pct_gate(self):
        t = self._t("stock")
        self.assertLessEqual(t["extrinsic_pct"], 40.0)
        self.assertFalse(any(n.startswith("⚠️ 外在价值") for n in t["notes"]))

    def test_review_does_not_flag_index_extrinsic(self):
        import review
        row = {"oi": 3000, "extrinsic_pct": 55.0, "be_pct_at_rec": 0.09}
        self.assertIn("外在55%", review.leap_flags(row))                  # 旧行 / 个股
        self.assertEqual(review.leap_flags({**row, "ticker_kind": "index"}), "—")

    def test_gate_can_be_turned_back_on_for_index(self):
        t = self._t("index", {**sc.SETTINGS_DEFAULTS, "leap_extrinsic_gate_index": True})
        self.assertTrue(any("深度不够" in n for n in t["notes"]))


class TestIv30Method(unittest.TestCase):
    """30 天平值 IV 换成 mid 优先 + iv_history 打版本号 (2026-09-28)。"""

    def _row(self, strike, px, yahoo_iv, days=1):
        traded = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=days)
        return {"strike": strike, "bid": px - 0.05, "ask": px + 0.05, "lastPrice": px,
                "lastTradeDate": traded, "openInterest": 500, "impliedVolatility": yahoo_iv}

    def test_atm_iv30_inverts_mid_not_yahoo_column(self):
        T = 30 / 365.0
        c = sc.bs_price(100.0, 100.0, T, sc.RATE, 0.30, True)
        p = sc.bs_price(100.0, 100.0, T, sc.RATE, 0.30, False)
        chain = _FakeChain(pd.DataFrame([self._row(100.0, c, 0.45)]),
                           pd.DataFrame([self._row(100.0, p, 0.25)]))
        cc = _FakeCC(chain, expiries=[("2026-10-28", 30)])
        self.assertAlmostEqual(sc.atm_iv30(cc, 100.0), 0.30, places=3)
        # 影子列: 旧算法用 Yahoo 列 (0.45 / 0.25 的均值)
        self.assertAlmostEqual(sc.atm_iv30(cc, 100.0, legacy=True), 0.35, places=3)

    def test_self_ivp_ignores_other_method_rows(self):
        old = [{"date": f"d{i}", "symbol": "X", "iv30": 0.10 + i / 1000, "rv30": 0.2}
               for i in range(80)]                                   # 旧口径, 无 iv_src
        df = pd.DataFrame(old)
        self.assertIsNone(sc.self_ivp(df, "X", 0.2))                 # 旧行不参与
        new = [{"date": f"n{i}", "symbol": "X", "iv30": 0.20 + i / 1000, "rv30": 0.2,
                "iv_src": sc.IV30_METHOD} for i in range(60)]
        df = pd.concat([df, pd.DataFrame(new)], ignore_index=True)
        self.assertAlmostEqual(sc.self_ivp(df, "X", 0.23), 50.0)     # 只在新 60 行里排位

    def test_append_tags_rows_with_method_and_keeps_old_rows(self):
        with tempfile.TemporaryDirectory() as d:
            orig_data, orig_hist = sc.DATA, sc.IV_HISTORY
            sc.DATA, sc.IV_HISTORY = Path(d), Path(d) / "iv_history.csv"
            try:
                pd.DataFrame([{"date": "2026-09-25", "symbol": "X", "iv30": 0.3, "rv30": 0.2}]
                             ).to_csv(sc.IV_HISTORY, index=False)
                r = {"symbol": "X", "iv30": 0.31, "iv30_ycol": 0.33, "tech": {"rv30": 0.21}}
                df = sc.append_iv_history([r], "2026-09-28")
            finally:
                sc.DATA, sc.IV_HISTORY = orig_data, orig_hist
        self.assertEqual(len(df), 2)
        self.assertTrue(pd.isna(df.iloc[0]["iv_src"]))               # 旧行原样保留
        self.assertEqual(df.iloc[1]["iv_src"], sc.IV30_METHOD)
        self.assertAlmostEqual(df.iloc[1]["iv30_ycol"], 0.33)             # 影子列只记录


# --------------------------------------------------------------------------
# 内部人公开市场买入 (insider.py, 2026-10-05)
# 合成 XML 的结构照抄真实申报: SOFI Noto 买入、TSM 员工购股计划、谷歌风投
# 卖 Ethos (发行人不是 Alphabet)、HOOD Malka 经基金间接买入
# --------------------------------------------------------------------------


def form4_xml(*, issuer="0001818874", owners=None, aff="0", rows=(),
              footnotes=None, orig=None, deriv=()) -> bytes:
    owners = owners or [("0001613438", "Noto Anthony",
                         {"isDirector": "1", "isOfficer": "1",
                          "officerTitle": "Chief Executive Officer"})]
    own = "".join(
        f"<reportingOwner><reportingOwnerId><rptOwnerCik>{cik}</rptOwnerCik>"
        f"<rptOwnerName>{name}</rptOwnerName></reportingOwnerId>"
        "<reportingOwnerRelationship>"
        + "".join(f"<{k}>{v}</{k}>" for k, v in rel.items())
        + "</reportingOwnerRelationship></reportingOwner>"
        for cik, name, rel in owners)

    def fn(ids):
        return "".join(f'<footnoteId id="{i}"/>' for i in ids or ())

    txns = "".join(
        "<nonDerivativeTransaction>"
        f"<securityTitle><value>{r.get('security', 'Common Stock')}</value></securityTitle>"
        f"<transactionDate><value>{r['date']}</value>{fn(r.get('date_fn'))}</transactionDate>"
        f"<transactionCoding><transactionFormType>4</transactionFormType>"
        f"<transactionCode>{r.get('code', 'P')}</transactionCode></transactionCoding>"
        f"<transactionAmounts><transactionShares><value>{r['shares']}</value></transactionShares>"
        f"<transactionPricePerShare><value>{r.get('price', '')}</value>{fn(r.get('price_fn'))}"
        "</transactionPricePerShare>"
        f"<transactionAcquiredDisposedCode><value>{r.get('ad', 'A')}</value>"
        "</transactionAcquiredDisposedCode></transactionAmounts>"
        "<postTransactionAmounts><sharesOwnedFollowingTransaction><value>1000</value>"
        f"{fn(r.get('post_fn'))}</sharesOwnedFollowingTransaction></postTransactionAmounts>"
        f"<ownershipNature><directOrIndirectOwnership><value>{r.get('direct', 'D')}</value>"
        f"</directOrIndirectOwnership><natureOfOwnership><value>{r.get('nature', '')}</value>"
        "</natureOfOwnership></ownershipNature>"
        "</nonDerivativeTransaction>"
        for r in rows)
    # 衍生品表 (Table II) 行, 结构照抄伯克希尔 Abel 2026-03-05 的申报: 行权价/
    # 行权日/到期日只挂转换脚注, 标的股数可有可无
    dtx = "".join(
        "<derivativeTransaction>"
        f"<securityTitle><value>{r.get('security', 'Class A Common Stock')}</value></securityTitle>"
        f"<conversionOrExercisePrice><value>{r.get('strike', '')}</value>{fn(r.get('conv_fn'))}"
        "</conversionOrExercisePrice>"
        f"<transactionDate><value>{r['date']}</value></transactionDate>"
        f"<transactionCoding><transactionFormType>4</transactionFormType>"
        f"<transactionCode>{r.get('code', 'P')}</transactionCode></transactionCoding>"
        f"<transactionAmounts><transactionShares><value>{r['shares']}</value></transactionShares>"
        f"<transactionPricePerShare><value>{r.get('price', '')}</value></transactionPricePerShare>"
        f"<transactionAcquiredDisposedCode><value>{r.get('ad', 'A')}</value>"
        "</transactionAcquiredDisposedCode></transactionAmounts>"
        f"<exerciseDate>{fn(r.get('conv_fn'))}</exerciseDate>"
        f"<underlyingSecurity><underlyingSecurityTitle><value>{r.get('under_title', 'See footnote')}"
        f"</value></underlyingSecurityTitle><underlyingSecurityShares><value>{r.get('under', '')}"
        "</value></underlyingSecurityShares></underlyingSecurity>"
        f"<ownershipNature><directOrIndirectOwnership><value>{r.get('direct', 'I')}</value>"
        f"</directOrIndirectOwnership><natureOfOwnership><value>{r.get('nature', 'By Trust')}</value>"
        "</natureOfOwnership></ownershipNature>"
        "</derivativeTransaction>"
        for r in deriv)
    foot = "".join(f'<footnote id="{k}">{v}</footnote>'
                   for k, v in (footnotes or {}).items())
    return (f"<ownershipDocument><schemaVersion>X0609</schemaVersion>"
            f"<issuer><issuerCik>{issuer}</issuerCik></issuer>{own}"
            + (f"<dateOfOriginalSubmission>{orig}</dateOfOriginalSubmission>" if orig else "")
            + f"<aff10b5One>{aff}</aff10b5One>"
            f"<nonDerivativeTable>{txns}</nonDerivativeTable>"
            + (f"<derivativeTable>{dtx}</derivativeTable>" if dtx else "") +
            f"<footnotes>{foot}</footnotes></ownershipDocument>").encode()


SOFI = 1818874


def filing(acc, filed, xml, form="4"):
    return {"acc": acc, "filed": filed, "form": form,
            "doc": ins.parse_form4(xml)}


def buy(shares, price, date="2026-06-16", **kw):
    return {"date": date, "shares": shares, "price": price, **kw}


def owner(cik, name="X", **rel):
    rel = {"isDirector": "1", **rel}
    return (cik, name, rel)


class TestForm4Parse(unittest.TestCase):
    def test_parses_buy_and_drops_other_codes(self):
        x = form4_xml(rows=[buy(13888, 18.0578),
                            dict(buy(500, 18.0), code="S", ad="D"),
                            dict(buy(900, 0), code="F", ad="D")])
        d = ins.parse_form4(x)
        self.assertEqual(d["issuer_cik"], SOFI)
        self.assertEqual(len(d["rows"]), 1)
        self.assertEqual((d["rows"][0]["shares"], d["rows"][0]["price"]),
                         (13888.0, 18.0578))
        o = d["owners"][0]
        self.assertEqual((o["cik"], o["director"], o["officer"]),
                         ("1613438", True, True))

    def test_booleans_accept_both_spellings(self):
        # 坑 3: GOOG 的 aff10b5One 写 "true" —— 只认 "1" 会把计划内判成计划外
        for v, want in (("1", True), ("true", True), ("True", True),
                        ("0", False), ("false", False), ("", False)):
            x = form4_xml(aff=v, owners=[("1", "A", {"isDirector": v})],
                          rows=[buy(1, 1)])
            d = ins.parse_form4(x)
            self.assertEqual(d["plan"], want, v)
            self.assertEqual(d["owners"][0]["director"], want, v)

    def test_only_transaction_footnotes_are_attached(self):
        # 交易后持股的脚注 ("其中 N 股来自 ESPP") 说的是存量, 不是这笔交易
        x = form4_xml(rows=[buy(100, 20, date_fn=["F1"], post_fn=["F2"])],
                      footnotes={"F1": "weighted average",
                                 "F2": "includes shares acquired under the ESPP"})
        notes = ins.parse_form4(x)["rows"][0]["notes"]
        self.assertEqual(notes, ["weighted average"])

    def test_txn_dates_cover_every_code_and_orig_date(self):
        x = form4_xml(orig="2026-07-29",
                      rows=[dict(buy(3363, 1.49, date="2026-07-27"), code="A"),
                            buy(100, 2.0, date="2026-07-28")])
        d = ins.parse_form4(x)
        self.assertEqual(d["txn_dates"], ["2026-07-27", "2026-07-28"])
        self.assertEqual(d["orig_date"], "2026-07-29")
        self.assertEqual(ins.parse_form4(form4_xml(rows=[buy(1, 1)]))["orig_date"], "")

    def test_missing_price_is_none_not_zero(self):
        d = ins.parse_form4(form4_xml(rows=[buy(100, "")]))
        self.assertIsNone(d["rows"][0]["price"])


BRK = 1067983
BRK_CONV = {"F2": "Each share of Class A Common Stock is convertible at any time at the "
                  "option of the holder into 1,500 shares of Class B Common Stock."}


class TestForm4DerivativeEquity(unittest.TestCase):
    """坑 7: 伯克希尔 A 股记在衍生品表, 只读 Table I 会漏掉 CEO 的买入。"""

    def brk(self, deriv, rows=(), footnotes=BRK_CONV):
        return ins.parse_form4(form4_xml(issuer="0001067983", deriv=deriv,
                                         rows=rows, footnotes=footnotes))

    def test_class_a_buy_in_table_ii_converted_to_b_shares(self):
        d = self.brk([buy(2, 888869.52, date="2026-11-12", conv_fn=["F2"])])
        self.assertEqual(len(d["rows"]), 1)
        r = d["rows"][0]
        self.assertEqual(r["shares"], 3000.0)                       # 2 股 A = 3,000 股 B
        self.assertAlmostEqual(r["price"], 592.57968)
        self.assertAlmostEqual(r["shares"] * r["price"], 2 * 888869.52)   # 金额不变
        self.assertIn("1,500", r["security"])
        self.assertIn("Class B Common Stock", r["security"])        # 从转换脚注里取
        self.assertEqual(r["notes"], [])          # 转换脚注不进交易脚注 (不碰计划/私募判定)
        self.assertEqual(r["table"], "II")
        self.assertEqual((d["txn_dates"], d["deriv_txn_dates"]), ([], ["2026-11-12"]))

    def test_ratio_from_underlying_shares_when_no_footnote(self):
        # Abel 2023-03-17: 55 股 A, 标的 82,500 股 B, 转换脚注只挂在 holding 行上
        d = self.brk([buy(55, 447259.99, date="2023-03-17", under="82500",
                          under_title="Class B Common Stock")], footnotes={})
        r = d["rows"][0]
        self.assertEqual(r["shares"], 82500.0)
        self.assertAlmostEqual(r["price"], 447259.99 / 1500)
        self.assertIn("Class B Common Stock", r["security"])

    def test_no_ratio_keeps_raw_units(self):
        # 折不出来就原样留着, 交给 units_ok 归到"单位不同"
        d = self.brk([buy(1, 725210.19, date="2026-03-04")], footnotes={})
        self.assertEqual((d["rows"][0]["shares"], d["rows"][0]["price"]), (1.0, 725210.19))

    def test_real_derivatives_still_ignored(self):
        for kw in (dict(security="Call Option (right to buy)"),
                   dict(security="Stock Option (Right to Buy) Common Stock", strike="50"),
                   dict(security="Warrants to purchase Common Stock"),
                   dict(security="Restricted Stock Units"),
                   dict(security="Series A Preferred Stock"),
                   dict(security="Convertible Senior Notes"),
                   dict(security="Class A Common Stock", strike="12.5"),   # 有行权价
                   dict(security="Class A Common Stock", code="M"),        # 不是买入
                   dict(security="Class A Common Stock", code="S", ad="D")):
            d = self.brk([{**buy(10, 100.0), **kw}])
            self.assertEqual(d["rows"], [], kw)

    def test_flows_into_open_market_buys_with_b_units(self):
        x = form4_xml(issuer="0001067983", footnotes=BRK_CONV,
                      owners=[owner("1646348", "Abel Gregory E.", isOfficer="1")],
                      deriv=[buy(1, 725210.19, date="2026-03-04", conv_fn=["F2"]),
                             buy(2, 727185.00, date="2026-03-04", conv_fn=["F2"])])
        f = {"acc": "b1", "filed": "2026-03-05", "form": "4", "doc": ins.parse_form4(x)}
        got = ins.open_market_buys([f], BRK, ref_close=lambda d: 486.0)
        self.assertEqual(len(got), 2)
        self.assertTrue(all(b["units_ok"] for b in got))    # 折成 B 股后和 B 股日线同单位
        e = ins.filing_events(got)[0]
        self.assertEqual(e["shares"], 4500.0)
        self.assertAlmostEqual(e["value"], 725210.19 + 2 * 727185.00)
        self.assertAlmostEqual(e["avg_price"], (725210.19 + 2 * 727185.00) / 4500)

    def test_see_remarks_title_taken_from_remarks(self):
        def doc(remarks, owners):
            x = form4_xml(issuer="0001067983", owners=owners, rows=[buy(1, 1)])
            x = x.replace(b"</footnotes>", b"</footnotes><remarks>" + remarks + b"</remarks>")
            return ins.parse_form4(x)
        see = {"isOfficer": "1", "officerTitle": "See Remarks"}
        d = doc(b"President and Chief Executive Officer",
                [("1646348", "Abel", {**see, "isDirector": "1"})])
        self.assertEqual(ins.role_label(d["owners"]), "董事/CEO")
        d = doc(b"Senior Vice President and Chief Financial Officer", [("2", "C", see)])
        self.assertEqual(ins.role_label(d["owners"]), "CFO")
        # 联名申报: remarks 不知道在说谁, 保持原样
        d = doc(b"Chief Financial Officer", [("2", "O", see), ("3", "P", see)])
        self.assertEqual(d["owners"][0]["title"], "See Remarks")

    def test_both_tables_in_one_filing_sorted_by_date(self):
        d = self.brk([buy(1, 900000, date="2026-11-13", conv_fn=["F2"])],
                     rows=[buy(100, 594.0, date="2026-11-12",
                               security="Class B Common Stock")])
        self.assertEqual([r["date"] for r in d["rows"]], ["2026-11-12", "2026-11-13"])
        self.assertEqual([r["table"] for r in d["rows"]], ["I", "II"])
        # 两张表的交易日分开记, 4/A 只按同一张表覆盖
        self.assertEqual((d["txn_dates"], d["deriv_txn_dates"]), (["2026-11-12"], ["2026-11-13"]))


class TestOpenMarketBuys(unittest.TestCase):
    def test_other_issuer_excluded(self):
        # 坑 1: 谷歌风投卖 Ethos 的 Form 4 出现在 Alphabet 的申报列表里
        f = filing("a1", "2026-07-29", form4_xml(issuer="0002000000",
                                                 rows=[buy(10_000, 20)]))
        self.assertEqual(ins.open_market_buys([f], SOFI), [])
        self.assertEqual(len(ins.open_market_buys([f], 2000000)), 1)

    def test_espp_footnote_and_nature_excluded(self):
        # 坑 2: TSM 的 ESPP 代买, 脚注挂在交易日期上 / 持有方式 By ESPP Trust
        by_note = filing("a1", "2026-09-09", form4_xml(
            rows=[buy(100_000, 76.2, date_fn=["F1"])],
            footnotes={"F1": "Common Shares purchased by the administrator of "
                             "the issuer's Employee Stock Purchase Plan"}))
        by_nature = filing("a2", "2026-09-09", form4_xml(
            rows=[buy(100_000, 76.2, nature="By ESPP Trust", direct="I")]))
        self.assertEqual(ins.open_market_buys([by_note], SOFI), [])
        self.assertEqual(ins.open_market_buys([by_nature], SOFI), [])

    def test_holdings_footnote_does_not_exclude_real_buy(self):
        f = filing("a1", "2026-06-16", form4_xml(
            rows=[buy(10_000, 20, post_fn=["F2"])],
            footnotes={"F2": "includes 512 shares acquired under the ESPP"}))
        self.assertEqual(len(ins.open_market_buys([f], SOFI)), 1)

    PRIVATE_NOTES = [
        "the Reporting Person also purchased 361,905 shares of common stock of the "
        "Issuer in the Private Placement for an aggregate cash purchase price of $380,000",
        "the Reporting Person purchased 115,965 shares of the Issuer's Class B common "
        "stock directly from the Issuer for aggregate cash consideration of $81,176",
        "The securities were acquired from the Issuer pursuant to a Securities Purchase "
        "Agreement dated June 23, 2026",
        "Represents shares of the Issuer's Class A Common Stock purchased directly from "
        "the Issuer by the Reporting Purchaser in connection with the PIPE transaction",
        "Reflects ordinary shares acquired through a directed share program conducted in "
        "connection with the Issuer's initial public offering",
        "Reflects the 181,750 Class A ordinary shares that are included in the 181,750 "
        "private placement units of the Issuer purchased by the Sponsor",
        "purchased in the Issuer's underwritten public offering at the public offering price",
    ]
    OPEN_NOTES = [
        # SOFI / HOOD 的真实脚注 —— 这类加权均价说明不能被误杀
        "The reported transactions were executed in multiple trades. The purchase price of "
        "$18.0578 reported in Column 4 is the weighted average purchase price for the 13,888 "
        "shares acquired by the Reporting Person within a range of $18.025 to $18.070 per "
        "share. The Reporting Person hereby undertakes to provide to the Staff of the SEC, "
        "the Issuer or any security holder of the Issuer, upon request, full information",
        "These shares were purchased in multiple transactions at prices ranging from $80.07 "
        "to $81.00, inclusive. The Reporting Person undertakes to provide to the Issuer",
        "The price per share was translated from New Taiwan dollars, NT2,460",
        # 提到发行但写明了公开市场 = 照留
        "The shares were purchased in open market transactions following the initial "
        "public offering",
        "These shares were acquired on the open market in multiple transactions",
    ]

    def _one_note(self, note):
        x = form4_xml(rows=[buy(100_000, 20.0, date_fn=["F1"])], footnotes={"F1": note})
        return ins.open_market_buys([filing("a", "2026-06-16", x)], SOFI)

    def test_private_purchases_excluded(self):
        # 坑 5: 代码 P = 公开市场**或私下**购买
        for note in self.PRIVATE_NOTES:
            self.assertEqual(self._one_note(note), [], note[:60])

    def test_open_market_wording_kept(self):
        for note in self.OPEN_NOTES:
            self.assertEqual(len(self._one_note(note)), 1, note[:60])

    def test_private_wording_in_holdings_footnote_does_not_exclude(self):
        x = form4_xml(rows=[buy(100_000, 20.0, post_fn=["F2"])],
                      footnotes={"F2": "Includes 50,000 shares purchased in the 2024 private placement"})
        self.assertEqual(len(ins.open_market_buys([filing("a", "2026-06-16", x)], SOFI)), 1)

    def _same_day_same_price(self, n):
        return [filing(f"a{i}", "2026-09-09", form4_xml(
            owners=[owner(str(100 + i), f"VP{i}", isOfficer="1")],
            rows=[buy(1_000, 76.2, date="2026-09-07")])) for i in range(n)]

    def test_espp_cluster_fallback_boundary(self):
        # 没脚注的公司代买: 同日同价 ≥5 人才剔, 4 人照留
        self.assertEqual(ins.open_market_buys(self._same_day_same_price(5), SOFI), [])
        self.assertEqual(len(ins.open_market_buys(self._same_day_same_price(4), SOFI)), 4)

    def test_floor_single_and_weekly_sum(self):
        one = lambda acc, sh, d: filing(acc, d, form4_xml(rows=[buy(sh, 1.0, date=d)]))
        floor = ins.FLOOR_USD
        self.assertEqual(ins.open_market_buys([one("a", floor - 1, "2026-06-16")], SOFI), [])
        self.assertEqual(len(ins.open_market_buys([one("a", floor, "2026-06-16")], SOFI)), 1)
        # 2026-06-15 周一 + 06-19 周五 = 同一 ISO 周, 合计过线两笔都留
        same_week = [one("a", 15_000, "2026-06-15"), one("b", 15_000, "2026-06-19")]
        self.assertEqual(len(ins.open_market_buys(same_week, SOFI)), 2)
        # 06-19 周五 + 06-22 周一 = 跨周, 各自不过线
        split = [one("a", 15_000, "2026-06-19"), one("b", 15_000, "2026-06-22")]
        self.assertEqual(ins.open_market_buys(split, SOFI), [])

    def test_weekly_sum_is_per_person(self):
        fs = [filing(f"a{i}", "2026-06-16", form4_xml(
            owners=[owner(str(i))], rows=[buy(15_000, 1.0)])) for i in range(2)]
        self.assertEqual(ins.open_market_buys(fs, SOFI), [])

    def test_unpriced_row_rides_with_priced_week(self):
        x = form4_xml(rows=[buy(30_000, 1.0), buy(500, "")])
        self.assertEqual(len(ins.open_market_buys([filing("a", "2026-06-16", x)], SOFI)), 2)
        lone = form4_xml(rows=[buy(500_000, "")])
        self.assertEqual(ins.open_market_buys([filing("a", "2026-06-16", lone)], SOFI), [])

    def test_identical_rows_in_one_filing_are_two_trades(self):
        # TSM 真实申报: 同一份里同日两笔 1,000 股 @77.09, 按内容去重会吞掉一笔
        x = form4_xml(rows=[buy(1_000, 77.09), buy(1_000, 77.09)])
        self.assertEqual(len(ins.open_market_buys([filing("a", "2026-07-02", x)], SOFI)), 2)

    def test_amendment_correcting_shares_replaces_original(self):
        # Copilot 评审: 4/A 改了股数, 按数字去重对不上 -> 原先会重复计
        orig = filing("o", "2026-06-16", form4_xml(rows=[buy(30_000, 1.0, date="2026-06-15")]))
        fix = filing("f", "2026-06-20", form4_xml(orig="2026-06-16",
                                                  rows=[buy(35_000, 1.0, date="2026-06-15")]), "4/A")
        got = ins.open_market_buys([orig, fix], SOFI)
        self.assertEqual([(b["acc"], b["shares"]) for b in got], [("f", 35_000)])

    def test_amendment_restating_and_adding_omitted_trade(self):
        # 真实样子 (AULT 9/14 的 4/A): 整份重报原申报 9/9-9/11 三行, 再补上漏报的 9/8
        days = ["2026-09-09", "2026-09-10", "2026-09-11"]
        orig = filing("o", "2026-09-11", form4_xml(rows=[buy(30_000, 1.0, date=d) for d in days]))
        fix = filing("f", "2026-09-14", form4_xml(
            orig="2026-09-11", rows=[buy(30_000, 1.0, date=d) for d in ["2026-09-08"] + days]), "4/A")
        got = ins.open_market_buys([orig, fix], SOFI)
        self.assertEqual(sorted(b["date"] for b in got), ["2026-09-08"] + days)
        self.assertEqual({b["acc"] for b in got}, {"f"})

    def test_partial_amendment_keeps_original_other_days(self):
        orig = filing("o", "2026-06-17", form4_xml(rows=[buy(30_000, 1.0, date="2026-06-15"),
                                                          buy(30_000, 1.0, date="2026-06-16")]))
        fix = filing("f", "2026-06-20", form4_xml(orig="2026-06-17",
                                                  rows=[buy(40_000, 1.0, date="2026-06-16")]), "4/A")
        got = sorted((b["date"], b["acc"]) for b in ins.open_market_buys([orig, fix], SOFI))
        self.assertEqual(got, [("2026-06-15", "o"), ("2026-06-16", "f")])

    def test_amendment_of_another_filing_does_not_touch_this_one(self):
        orig = filing("o", "2026-06-17", form4_xml(rows=[buy(30_000, 1.0, date="2026-06-15")]))
        other = filing("f", "2026-06-20", form4_xml(orig="2026-06-01",
                                                    rows=[buy(30_000, 1.0, date="2026-06-15")]), "4/A")
        self.assertEqual(len(ins.open_market_buys([orig, other], SOFI)), 2)

    def test_amendment_by_someone_else_does_not_touch_this_owner(self):
        # 同一天两位高管各自申报; B 修正自己的那份, 不能把 A 的买入一起作废
        a = filing("a", "2026-06-17", form4_xml(owners=[owner("1", "A")],
                                                rows=[buy(30_000, 1.0, date="2026-06-15")]))
        b_fix = filing("bf", "2026-06-20", form4_xml(owners=[owner("2", "B")], orig="2026-06-17",
                                                     rows=[buy(30_000, 1.0, date="2026-06-15")]), "4/A")
        got = ins.open_market_buys([a, b_fix], SOFI)
        self.assertEqual(sorted(b["acc"] for b in got), ["a", "bf"])

    def test_latest_of_two_amendments_wins(self):
        rows = [buy(30_000, 1.0, date="2026-04-14")]
        orig = filing("o", "2026-04-16", form4_xml(rows=rows))
        a1 = filing("a1", "2026-08-31", form4_xml(orig="2026-04-16", rows=rows), "4/A")
        a2 = filing("a2", "2026-08-31", form4_xml(orig="2026-04-16",
                                                  rows=[buy(31_000, 1.0, date="2026-04-14")]), "4/A")
        got = ins.open_market_buys([a2, orig, a1], SOFI)
        self.assertEqual([(b["acc"], b["shares"]) for b in got], [("a2", 31_000)])

    def test_amendment_recoding_purchase_away_removes_it(self):
        # 原申报误记成 P, 4/A 改成 A: 那天的 P 行要作废
        orig = filing("o", "2026-07-29", form4_xml(rows=[buy(30_000, 1.49, date="2026-07-27")]))
        fix = filing("f", "2026-08-07", form4_xml(
            orig="2026-07-29", rows=[dict(buy(30_000, 1.49, date="2026-07-27"), code="A")]), "4/A")
        self.assertEqual(ins.open_market_buys([orig, fix], SOFI), [])

    def test_derivative_only_amendment_keeps_same_day_common_buy(self):
        # PR #36 评审: 4/A 只更正衍生品表那一行 (期权授予), 原申报同一天 Table I 的
        # 公开市场买入不能跟着作废 (两表交易日合在一起记时这笔买入会消失)
        grant = dict(date="2026-04-29", shares=1_000, security="Stock Option (Right to Buy)",
                     strike="50", code="A")
        orig = filing("o", "2026-05-01", form4_xml(rows=[buy(5_000, 20.0, date="2026-04-29")],
                                                   deriv=[grant]))
        fix = filing("f", "2026-05-10", form4_xml(orig="2026-05-01",
                                                  deriv=[dict(grant, shares=1_200)]), "4/A")
        got = ins.open_market_buys([orig, fix], SOFI)
        self.assertEqual([(b["acc"], b["shares"]) for b in got], [("o", 5_000)])

    def test_common_only_amendment_keeps_same_day_class_a_buy(self):
        # 反方向: 同一人同一天买了 B 股 (Table I) 和 A 股 (Table II), 4/A 只改 B 股那行
        brk = dict(issuer="0001067983", footnotes=BRK_CONV)
        a_buy = buy(2, 888869.52, date="2026-11-12", conv_fn=["F2"])
        orig = filing("o", "2026-11-14", form4_xml(
            **brk, rows=[buy(421, 594.32, date="2026-11-12", security="Class B Common Stock")],
            deriv=[a_buy]))
        fix = filing("f", "2026-11-20", form4_xml(
            **brk, orig="2026-11-14",
            rows=[buy(420, 594.32, date="2026-11-12", security="Class B Common Stock")]), "4/A")
        got = sorted((b["acc"], b["shares"]) for b in ins.open_market_buys([orig, fix], BRK))
        self.assertEqual(got, [("f", 420), ("o", 3_000)])

    def test_amendment_of_class_a_buy_replaces_original_row(self):
        # 坑 6 对衍生品表照样成立: 4/A 改了 A 股股数, 只算 4/A 那一行, 不重复计
        brk = dict(issuer="0001067983", footnotes=BRK_CONV)
        orig = filing("o", "2026-11-14", form4_xml(
            **brk, deriv=[buy(2, 888869.52, date="2026-11-12", conv_fn=["F2"])]))
        fix = filing("f", "2026-11-20", form4_xml(
            **brk, orig="2026-11-14", deriv=[buy(3, 888869.52, date="2026-11-12", conv_fn=["F2"])]),
            "4/A")
        got = ins.open_market_buys([orig, fix], BRK)
        self.assertEqual([(b["acc"], b["shares"]) for b in got], [("f", 4_500)])

    def test_amendment_repeat_is_deduped_but_two_originals_are_not(self):
        x = form4_xml(rows=[buy(30_000, 1.0)])
        orig, amend = filing("a1", "2026-06-16", x), filing("a2", "2026-06-20", x, "4/A")
        self.assertEqual(len(ins.open_market_buys([amend, orig], SOFI)), 1)
        twin = filing("a3", "2026-06-17", x)
        self.assertEqual(len(ins.open_market_buys([orig, twin], SOFI)), 2)
        # 4/A 自己内部的两笔同样是两笔, 只跟别的申报比
        pair = form4_xml(rows=[buy(30_000, 1.0), buy(30_000, 1.0)])
        self.assertEqual(len(ins.open_market_buys(
            [filing("a4", "2026-06-20", pair, "4/A")], SOFI)), 2)

    def test_units_check_against_close(self):
        x = form4_xml(rows=[buy(1_000, 76.2)])
        f = [filing("a", "2026-09-09", x)]
        adr_close = lambda d: 380.0        # TSM: 台股普通股 vs ADR
        same = lambda d: 80.0
        none = lambda d: None
        self.assertIs(ins.open_market_buys(f, SOFI, ref_close=adr_close)[0]["units_ok"], False)
        self.assertIs(ins.open_market_buys(f, SOFI, ref_close=same)[0]["units_ok"], True)
        self.assertIsNone(ins.open_market_buys(f, SOFI, ref_close=none)[0]["units_ok"])
        self.assertIs(ins.open_market_buys(f, SOFI)[0]["units_ok"], True)

    def test_units_ratio_boundary(self):
        self.assertTrue(ins.units_ok(150.0, 100.0))
        self.assertFalse(ins.units_ok(150.1, 100.0))
        self.assertTrue(ins.units_ok(100.0 / 1.5, 100.0))
        self.assertFalse(ins.units_ok(66.0, 100.0))

    def test_role_labels(self):
        cases = [
            ([("1", "A", {"isDirector": "1", "isOfficer": "1",
                          "officerTitle": "Chief Executive Officer"})], "董事/CEO"),
            ([("1", "A", {"isOfficer": "true", "officerTitle": "EVP and CFO"})], "CFO"),
            ([("1", "A", {"isOfficer": "1", "officerTitle": "VP"})], "VP"),
            ([("1", "A", {"isDirector": "1"})], "董事"),
            ([("1", "Fund", {"isTenPercentOwner": "1"})], "10%股东"),
            # 联名申报: 基金在前、本人 (董事) 在后, 身份要合起来看
            ([("1", "Fund LP", {"isTenPercentOwner": "1"}),
              ("2", "Person", {"isDirector": "1"})], "董事"),
        ]
        for owners, want in cases:
            d = ins.parse_form4(form4_xml(owners=owners, rows=[buy(1, 1)]))
            self.assertEqual(ins.role_label(d["owners"]), want)


def _b(date, shares, price, *, key="1", owner="Noto Anthony", acc=None,
       filed=None, units_ok=True, direct="D", nature="", plan=False):
    return {"acc": acc or f"acc-{date}-{key}", "filed": filed or date,
            "form": "4", "owner_key": key, "owner": owner, "role": "董事/CEO",
            "date": date, "shares": shares, "price": price,
            "value": shares * price if price else None,
            "security": "Common Stock", "direct": direct, "nature": nature,
            "plan": plan, "units_ok": units_ok}


class TestInsiderSummary(unittest.TestCase):
    TODAY = date(2026, 10, 5)

    def test_window_boundary_by_trade_date(self):
        edge = (self.TODAY - timedelta(days=180)).isoformat()
        before = (self.TODAY - timedelta(days=181)).isoformat()
        s = ins.summarize([_b(edge, 1000, 20), _b(before, 1000, 20)], self.TODAY)
        self.assertEqual(s["n"], 1)
        self.assertIsNone(ins.summarize([_b(before, 1000, 20)], self.TODAY))

    def test_avg_price_excludes_other_units(self):
        rows = [_b("2026-08-01", 1000, 76.0, units_ok=False),
                _b("2026-08-02", 10, 395.0)]
        s = ins.summarize(rows, self.TODAY)
        self.assertAlmostEqual(s["avg_price"], 395.0)
        self.assertTrue(s["units_mismatch"])
        self.assertFalse(s["units_unknown"])
        self.assertAlmostEqual(s["value"], 76_000 + 3_950)
        only_other = ins.summarize(rows[:1], self.TODAY)
        self.assertIsNone(only_other["avg_price"])

    def test_other_units_listed_separately(self):
        # TSM 台股普通股: 原始成交价 + 脚注里的 NT$ 原币价 + 约美股价 1/5
        r1 = _b("2026-08-18", 1000, 74.5, units_ok=False, key="2")
        r1.update(close=372.0, local=("NT$", 2380.0),
                  security="Common Shares (2330.TW)")
        r2 = _b("2026-07-02", 1000, 77.09, units_ok=False, key="3")
        r2.update(close=386.0, local=("NT$", 2460.0),
                  security="Common Shares (2330.TW)")
        s = ins.summarize([r1, r2, _b("2026-11-05", 1000, 300.0)], self.TODAY.replace(month=11, day=16))
        alt = s["alt"]
        self.assertEqual((alt["n"], alt["lo"], alt["hi"]), (2, 74.5, 77.09))
        self.assertEqual(alt["local"], ("NT$", 2380.0, 2460.0))
        self.assertAlmostEqual(alt["ratio"], 0.2, places=2)
        self.assertAlmostEqual(s["avg_price"], 300.0)
        dig = sc.insider_digest_line("TSM", s, None)
        self.assertIn("成交价 $75.80 (74.50-77.09)", dig)
        self.assertIn("原币 NT$2,380-2,460", dig)
        self.assertIn("1 ADR = 5 股, ×5 ≈ 378.98 (成交日 ADR 溢价约 +0%)", dig)
        # 价格比 1/6 (ADR 溢价) 也按结构比例 5 折, 不按价格比凑整
        r1["close"], r2["close"] = 74.5 * 6, 77.09 * 6
        s = ins.summarize([r1, r2], self.TODAY.replace(month=11, day=16))
        self.assertIn("×5 ≈ 378.98 (成交日 ADR 溢价约 +20%)",
                      sc.insider_digest_line("TSM", s, None))
        r1["security"] = r2["security"] = "Ordinary Shares"
        s = ins.summarize([r1, r2], self.TODAY.replace(month=11, day=16))
        self.assertIn("约成交日美股收盘的 0.17 倍", sc.insider_digest_line("X", s, None))
        self.assertIn("未计入均价", dig)
        self.assertIsNone(ins.summarize([_b("2026-08-01", 10, 20.0)], self.TODAY)["alt"])

    def test_local_price_from_footnote(self):
        lp = ins.local_price
        self.assertEqual(lp(["translated from New Taiwan dollars, NT$2,380, at the rate"]),
                         ("NT$", 2380.0))
        self.assertEqual(lp(["New Taiwan dollars, NT2,460, at the rate"]), ("NT$", 2460.0))
        self.assertEqual(lp(["average purchase price of NT$2,404.3453 in"]),
                         ("NT$", 2404.3453))
        self.assertIsNone(lp(["weighted average price of $18.06"]))

    def test_cluster_needs_two_people_within_30_days(self):
        a = _b("2026-06-01", 1000, 20, key="1")
        self.assertTrue(ins.summarize([a, _b("2026-07-01", 1000, 20, key="2")],
                                      self.TODAY)["cluster"])
        self.assertFalse(ins.summarize([a, _b("2026-07-02", 1000, 20, key="2")],
                                       self.TODAY)["cluster"])
        self.assertFalse(ins.summarize([a, _b("2026-06-02", 1000, 20, key="1")],
                                       self.TODAY)["cluster"])

    def test_filing_events_group_by_accession(self):
        rows = [_b("2026-06-15", 1000, 10.0, acc="x"), _b("2026-06-16", 3000, 12.0, acc="x"),
                _b("2026-06-20", 100, 50.0, acc="y", filed="2026-06-22")]
        ev = ins.filing_events(rows)
        self.assertEqual([e["acc"] for e in ev], ["y", "x"])
        x = ev[1]
        self.assertEqual((x["date_lo"], x["date_hi"], x["shares"]),
                         ("2026-06-15", "2026-06-16", 4000))
        self.assertAlmostEqual(x["avg_price"], (10_000 + 36_000) / 4000)

    def test_filing_event_with_mixed_units_is_not_compared(self):
        # TSM 一份申报里既有台股普通股又有 ADR: 合起来的均价两头都不是
        rows = [_b("2026-05-19", 2000, 69.91, acc="x", units_ok=False),
                _b("2026-05-20", 17, 395.18, acc="x")]
        self.assertIs(ins.filing_events(rows)[0]["units_ok"], False)
        # Copilot 评审: 查不到收盘 = 未知 (None), 不能折成"单位不同" (False)
        rows[0]["units_ok"] = None
        self.assertIsNone(ins.filing_events(rows)[0]["units_ok"])
        rows.append(_b("2026-05-21", 10, 1.0, acc="x", units_ok=False))
        self.assertIs(ins.filing_events(rows)[0]["units_ok"], False)
        s = ins.summarize(rows[:2], self.TODAY)
        self.assertTrue(s["units_unknown"])
        self.assertFalse(s["units_mismatch"])

    def test_last_is_latest_trade_not_latest_filing(self):
        # TSM: 7/2 的交易 9/4 才迟报, 不能盖过 8/19 那笔
        late = _b("2026-07-02", 1000, 77.09, key="1", acc="late", filed="2026-09-04")
        recent = _b("2026-08-19", 1000, 73.77, key="2", acc="rec", filed="2026-08-20")
        s = ins.summarize([late, recent], self.TODAY)
        self.assertEqual(s["last"]["acc"], "rec")
        self.assertEqual(ins.filing_events([late, recent])[0]["acc"], "late")

    def test_new_events_skip_seen_and_old(self):
        rows = [_b("2026-09-28", 1000, 30, acc="old", filed="2026-09-27"),
                _b("2026-09-28", 1000, 30, acc="edge", filed="2026-09-28"),
                _b("2026-10-02", 1000, 30, acc="seen", filed="2026-10-02"),
                _b("2026-10-02", 1000, 30, acc="new", filed="2026-10-03")]
        got = ins.new_events(rows, {"seen": "2026-10-02"}, self.TODAY)
        self.assertEqual(sorted(e["acc"] for e in got), ["edge", "new"])


class _FakeSec:
    """假 SEC: 代码表 / submissions / XML 三类 URL, 记录请求。"""

    def __init__(self, subs: dict, docs: dict, tickers=None, fail=False):
        self.subs, self.docs, self.fail = subs, docs, fail
        self.tickers = tickers or {"0": {"ticker": "SOFI", "cik_str": SOFI}}
        self.requests, self.urls = 0, []

    def _hit(self, url):
        self.requests += 1
        self.urls.append(url)
        if self.fail:
            raise _urlerr.URLError("down")

    def get_json(self, url):
        self._hit(url)
        if url == ins.TICKERS_URL:
            return self.tickers
        return self.subs[url]

    def get(self, url):
        self._hit(url)
        return self.docs[url.rsplit("/", 1)[-1]]


def _subs(cik, entries):
    """entries: [(acc, filingDate, form, doc)] 新的在前 (同 SEC)。"""
    return {ins.SUBMISSIONS_URL.format(cik=cik): {"filings": {"recent": {
        "accessionNumber": [e[0] for e in entries],
        "filingDate": [e[1] for e in entries],
        "form": [e[2] for e in entries],
        "primaryDocument": [f"xslF345X06/{e[3]}" for e in entries]},
        "files": []}}}


class TestInsiderRun(unittest.TestCase):
    TODAY = date(2026, 10, 5)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.subs = _subs(SOFI, [
            ("0001-26-2", "2026-10-02", "4", "b.xml"),
            ("0001-26-1", "2026-06-16", "4", "a.xml"),
            ("0001-26-0", "2026-06-10", "144", "x.xml")])
        self.docs = {"a.xml": form4_xml(rows=[buy(13_888, 18.06)]),
                     "b.xml": form4_xml(rows=[buy(20_000, 16.5, date="2026-10-01")])}

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, client, **kw):
        return ins.run(["SOFI"], self.TODAY, data_dir=self.dir, client=client, **kw)

    def test_summary_new_and_cache(self):
        c = _FakeSec(self.subs, self.docs)
        info = self._run(c)["by_symbol"]["SOFI"]
        self.assertEqual(info["summary"]["n"], 2)
        self.assertEqual([e["acc"] for e in info["new"]], ["0001-26-2"])
        self.assertEqual(c.requests, 4)        # 代码表 + submissions + 2 份 XML
        c2 = _FakeSec(self.subs, {})            # 第二次: 全走缓存, 不拉 XML
        self._run(c2)
        self.assertEqual(c2.requests, 1)        # 只有 submissions

    def test_seen_only_after_mark(self):
        # run() 只读不写: 手工跑 / 写报告前崩掉, 都不会把新申报吞掉
        first = self._run(_FakeSec(self.subs, self.docs))
        self.assertFalse((self.dir / ins.SEEN_NAME).exists())
        again = self._run(_FakeSec(self.subs, self.docs))
        self.assertEqual(len(first["by_symbol"]["SOFI"]["new"]), 1)
        self.assertEqual(len(again["by_symbol"]["SOFI"]["new"]), 1)
        self.assertEqual(ins.mark_seen(again, self.TODAY, self.dir), 1)
        self.assertEqual(ins.mark_seen(again, self.TODAY, self.dir), 0)
        third = self._run(_FakeSec(self.subs, self.docs))
        self.assertEqual(third["by_symbol"]["SOFI"]["new"], [])

    def test_mark_seen_prunes_old_entries(self):
        old = (self.TODAY - timedelta(days=ins.SEEN_KEEP_DAYS + 1)).isoformat()
        (self.dir / ins.SEEN_NAME).write_text(json.dumps({"stale": old}),
                                               encoding="utf-8")
        ins.mark_seen({"by_symbol": {}}, self.TODAY, self.dir)
        self.assertEqual(json.loads((self.dir / ins.SEEN_NAME).read_text(
            encoding="utf-8")), {})

    def test_budget_marks_missing_then_completes(self):
        with mock_attr(ins, "MAX_FETCH_PER_RUN", 1):
            first = self._run(_FakeSec(self.subs, self.docs))["by_symbol"]["SOFI"]
            self.assertEqual(first["missing"], 1)
            second = self._run(_FakeSec(self.subs, self.docs))["by_symbol"]["SOFI"]
        self.assertEqual(second["missing"], 0)
        self.assertEqual(second["summary"]["n"], 2)

    def test_sec_down_stops_trying(self):
        syms = ["A", "B", "C", "D", "E"]
        tickers = {str(i): {"ticker": s, "cik_str": 100 + i} for i, s in enumerate(syms)}
        # 代码表走缓存 (今天刚刷过), 然后每个标的的 submissions 都连不上
        (self.dir / ins.TICKER_MAP_NAME).write_text(json.dumps(
            {"fetched": self.TODAY.isoformat(),
             "map": {s: 100 + i for i, s in enumerate(syms)}}), encoding="utf-8")
        c = _FakeSec({}, {}, tickers=tickers, fail=True)
        out = ins.run(syms, self.TODAY, data_dir=self.dir, client=c)
        self.assertEqual(c.requests, ins.MAX_CONSECUTIVE_FAILS)
        self.assertTrue(all(out["by_symbol"][s].get("error") for s in syms))
        self.assertIn("未尝试", out["by_symbol"]["E"]["error"])

    def test_disabled_without_email(self):
        with mock_env("SEC_EMAIL", None):
            out = ins.run(["SOFI"], self.TODAY, data_dir=self.dir)
        self.assertFalse(out["enabled"])
        self.assertIn("SEC_EMAIL", out["reason"])

    def test_unknown_ticker_refreshes_map_once_a_day(self):
        c = _FakeSec(self.subs, self.docs)
        ins.run(["SOFI", "ZZZZ"], self.TODAY, data_dir=self.dir, client=c)
        c2 = _FakeSec(self.subs, self.docs)
        out = ins.run(["SOFI", "ZZZZ"], self.TODAY, data_dir=self.dir, client=c2)
        self.assertNotIn(ins.TICKERS_URL, c2.urls)
        self.assertIn("没有这个代码", out["by_symbol"]["ZZZZ"]["error"])


class mock_attr:
    def __init__(self, obj, name, value):
        self.obj, self.name, self.value = obj, name, value

    def __enter__(self):
        self.old = getattr(self.obj, self.name)
        setattr(self.obj, self.name, self.value)

    def __exit__(self, *a):
        setattr(self.obj, self.name, self.old)


class mock_env:
    def __init__(self, name, value):
        self.name, self.value = name, value

    def __enter__(self):
        import os
        self.old = os.environ.get(self.name)
        if self.value is None:
            os.environ.pop(self.name, None)
        else:
            os.environ[self.name] = self.value

    def __exit__(self, *a):
        import os
        if self.old is None:
            os.environ.pop(self.name, None)
        else:
            os.environ[self.name] = self.old


class TestScannerInsider(unittest.TestCase):
    """scanner 侧: 渲染 / 流水账 / 收盘价查找 / 异常降级。"""

    def _event(self, **kw):
        e = {"acc": "a", "filed": "2026-10-02", "owner": "Noto Anthony",
             "owner_key": "1", "role": "董事/CEO", "date_lo": "2026-10-01",
             "date_hi": "2026-10-01", "shares": 13888, "value": 250_787.0,
             "avg_price": 18.06, "units_ok": True, "indirect": False,
             "nature": "", "plan": False, "security": "Common Stock"}
        e.update(kw)
        return e

    def _r(self, sym="SOFI", zone=(13.0, 16.0), insider_info=None, **kw):
        r = TestRenderOpenZoneAlert._r(TestRenderOpenZoneAlert(), sym, 18.0,
                                       list(zone) if zone else None)
        r["insider"] = insider_info
        r.update(kw)
        return r

    def _open(self, rs, meta):
        now = datetime(2026, 10, 5, 9, 45, tzinfo=sc.ET)
        return sc.render_open(rs, dict(TestRenderOpenZoneAlert.REGIME), now,
                              sc.SETTINGS_DEFAULTS, meta)

    META = {"enabled": True, "reason": None, "requests": 3, "by_symbol": {}}

    def test_open_report_shows_new_buy_with_zone(self):
        r = self._r(insider_info={"cik": SOFI, "new": [self._event()]})
        text = self._open([r], self.META)
        self.assertIn("🆕 **SOFI** 内部人买入: Noto Anthony (董事/CEO)", text)
        self.assertIn("13,888 股 @18.06 ≈ $25.1万", text)
        self.assertIn("价值区 13-16: 上方+13%", text)
        self.assertNotIn("无异动", text)

    def test_open_report_quiet_when_nothing_new(self):
        r = self._r(zone=None, insider_info={"cik": SOFI, "new": []})
        self.assertIn("财报/内部人买入 均未触发", self._open([r], self.META))
        # 不带 meta (--no-insider) = 原文不变
        self.assertIn("财报 均未触发", self._open([self._r(zone=None)], None))

    def test_open_report_failure_is_not_silence(self):
        r = self._r(zone=None, insider_info={"error": "连续 3 份 Form 4 取数失败"})
        text = self._open([r], self.META)
        self.assertIn("⚠️ 内部人数据获取失败: SOFI", text)
        self.assertIn("不等于没有买入", text)
        self.assertNotIn("无异动", text)

    def test_disabled_says_so(self):
        text = self._open([self._r(zone=None)], {"enabled": False,
                                                 "reason": "未配置 SEC_EMAIL"})
        self.assertIn("内部人数据未启用 (未配置 SEC_EMAIL)", text)

    def test_event_line_units_and_invalid_zone(self):
        tsm = sc.insider_event_line("TSM", self._event(units_ok=False, avg_price=76.2),
                                    [280.0, 320.0])
        self.assertIn("不对比价值区", tsm)
        self.assertNotIn("价值区 280", tsm)
        r = self._r(zone_invalid="拆股")
        self.assertIsNone(sc._live_zone(r))
        via = sc.insider_event_line("HOOD", self._event(indirect=True, nature="By Fund",
                                                        plan=True), None)
        self.assertIn("(间接: By Fund)", via)
        self.assertIn("10b5-1 计划内", via)

    def test_unknown_units_worded_as_unknown(self):
        line = sc.insider_event_line("SOFI", self._event(units_ok=None), [13.0, 16.0])
        self.assertIn("查不到成交日收盘价", line)
        self.assertNotIn("单位不同", line)
        s = ins.summarize([_b("2026-06-16", 13888, 18.06, units_ok=None)], date(2026, 10, 5))
        dig = sc.insider_digest_line("SOFI", s, [13.0, 16.0])
        self.assertIn("查不到成交日收盘价, 不算均价", dig)
        both = ins.summarize([_b("2026-06-16", 13888, 18.06, units_ok=None),
                              _b("2026-06-17", 13888, 18.06, units_ok=False, key="2")],
                             date(2026, 10, 5))
        self.assertIn("单位不同或查不到", sc.insider_digest_line("SOFI", both, None))
        part = ins.summarize([_b("2026-06-16", 13888, 18.06),
                              _b("2026-06-17", 100, 18.0, units_ok=None, key="2")],
                             date(2026, 10, 5))
        self.assertIn("部分成交查不到当天收盘价", sc.insider_digest_line("SOFI", part, None))

    def test_close_block(self):
        s1 = ins.summarize([_b("2026-06-16", 13888, 18.06),
                            _b("2026-06-01", 15878, 15.73, key="2", owner="B")],
                           date(2026, 10, 5))
        s2 = ins.summarize([_b("2026-06-05", 250_000, 80.7368)], date(2026, 10, 5))
        rs = [self._r("SOFI", insider_info={"cik": 1, "summary": s1, "new": []}),
              self._r("HOOD", zone=(85.0, 105.0),
                      insider_info={"cik": 2, "summary": s2, "new": []}),
              self._r("QQQ", zone=None, insider_info=None)]
        lines = sc.insider_block(rs, self.META)
        body = [l for l in lines if l.startswith("- ")]
        self.assertTrue(body[0].startswith("- **HOOD** 1 人 1 笔 $2,018万"))
        self.assertIn("价值区 85-105: 破下沿-5%", body[0])
        self.assertIn("2 人 2 笔", body[1])
        self.assertIn("30 天内多人买入", body[1])
        self.assertEqual(sc.insider_block(rs, None), [])
        empty = sc.insider_block([self._r(insider_info={"cik": 1, "new": []})], self.META)
        self.assertIn("- 无", empty)

    def test_usd_short(self):
        self.assertEqual(sc.usd_short(9_800), "$9,800")
        self.assertEqual(sc.usd_short(250_787), "$25.1万")
        self.assertEqual(sc.usd_short(55_306_258), "$5,531万")
        self.assertEqual(sc.usd_short(1_545_942_571), "$15.46亿")
        self.assertEqual(sc.usd_short(None), "—")

    def test_journal_snapshot_none_vs_zero(self):
        base = TestRecommendationJournal()._res
        s90 = ins.summarize([_b("2026-09-01", 20_000, 16.0)], date(2026, 9, 21), 90)
        cases = [
            ({"cik": 1, "summary90": s90, "missing": 0, "partial_history": False}, (1, 320_000)),
            ({"cik": 1, "summary90": None, "missing": 0, "partial_history": False}, (0, 0)),
            ({"cik": 1, "summary90": s90, "missing": 2, "partial_history": False}, (None, None)),
            ({"error": "x"}, (None, None)),
            (None, (None, None)),
        ]
        for info, want in cases:
            row = sc.journal_rows([base(insider=info)], "2026-09-21", "close", {})[0]
            self.assertEqual((row["insider_buyers_90d"], row["insider_buy_usd_90d"]),
                             want, info)

    def test_close_lookup_on_or_before(self):
        idx = pd.to_datetime(["2026-06-12", "2026-06-15", "2026-06-16"])
        hist = pd.DataFrame({"Close": [10.0, 11.0, 12.0]}, index=idx)
        at = sc._close_lookup(hist)
        self.assertEqual(at("2026-06-14"), 10.0)    # 周日 -> 周五收盘
        self.assertEqual(at("2026-06-16"), 12.0)
        self.assertIsNone(at("2026-06-01"))
        tz = hist.tz_localize("America/New_York")
        self.assertEqual(sc._close_lookup(tz)("2026-06-15"), 11.0)
        self.assertIsNone(sc._close_lookup(None)("2026-06-15"))

    def test_attach_degrades_on_module_bug(self):
        rs = [self._r("SOFI"), self._r("QQQ", zone=None)]
        tickers = {"SOFI": {"kind": "stock"}, "QQQ": {"kind": "index"}}

        def boom(*a, **k):
            raise KeyError("filings")
        with mock_attr(sc.insider, "run", boom):
            meta = sc.attach_insider(rs, tickers, {}, date(2026, 10, 5))
        self.assertIn("内部人模块异常", rs[0]["insider"]["error"])
        self.assertIsNone(rs[1]["insider"])
        self.assertTrue(meta["enabled"])

class TestInsiderEvening(unittest.TestCase):
    """晚间内部人检查 (--mode insider): cron 时点 / 窗口、zone 作废、发信与"已报过"。"""

    BNE = ZoneInfo("Australia/Brisbane")
    UTC = ZoneInfo("UTC")

    def _fires_in_window(self, tz, hm_list, day):
        """某个本地日期的几个 cron 时点里, 落进晚间窗口 (且美东是工作日) 的有几个。"""
        n = 0
        for h, m in hm_list:
            et = datetime(day.year, day.month, day.day, h, m, tzinfo=tz).astimezone(sc.ET)
            if et.weekday() < 5 and sc.in_window(et, sc.INSIDER_WINDOW):
                n += 1
        return n

    def test_cron_pairs_fire_exactly_once_per_us_weekday(self):
        # 布里斯班时钟 (droplet 实际): 12:15 / 13:15 周二到周六; UTC 模板: 02:15 / 03:15
        for tz, hms in ((self.BNE, [(12, 15), (13, 15)]),
                        (self.UTC, [(2, 15), (3, 15)])):
            for start in (date(2026, 7, 14), date(2026, 1, 13),     # 美国夏令时 / 冬令时
                          date(2026, 3, 10), date(2026, 11, 3)):    # 切换周前后
                for k in range(5):                                  # 本地周二..周六
                    day = start + timedelta(days=k)
                    self.assertEqual(day.weekday() in (1, 2, 3, 4, 5), True)
                    self.assertEqual(self._fires_in_window(tz, hms, day), 1,
                                     f"{tz} {day}")
                # 本地周日/周一 (= 美东周六/周日晚上) 一发都不跑
                for k in (5, 6):
                    day = start + timedelta(days=k)
                    self.assertEqual(self._fires_in_window(tz, hms, day), 0,
                                     f"{tz} {day}")

    def test_crontab_example_matches_window(self):
        text = (Path(sc.BASE) / "deploy" / "crontab.example").read_text(encoding="utf-8")
        lines = [l for l in text.splitlines() if "run_scan.sh insider" in l]
        self.assertEqual([l.split()[:5] for l in lines],
                         [["15", "2", "*", "*", "2-6"], ["15", "3", "*", "*", "2-6"]])

    def test_zone_invalid_for(self):
        cfg = {"value_zone": [13.0, 16.0], "zone_asof": "2026-09-05"}
        sig = sc.zone_sig(cfg["value_zone"], cfg["zone_asof"])
        self.assertIsNone(sc.zone_invalid_for(cfg, None, {}))
        sticky = {"zone_split": {"sig": sig, "info": "拆股 2:1 @ 2026-09-20"}}
        self.assertEqual(sc.zone_invalid_for(cfg, None, sticky), "拆股 2:1 @ 2026-09-20")
        # 重锚过 (sig 变了) = 旧的作废记录不再生效
        old = {"zone_split": {"sig": "other", "info": "x"}}
        self.assertIsNone(sc.zone_invalid_for(cfg, None, old))
        idx = pd.to_datetime(["2026-09-04", "2026-09-21"])
        hist = pd.DataFrame({"Close": [18.0, 9.0], "Stock Splits": [0.0, 2.0]}, index=idx)
        self.assertEqual(sc.zone_invalid_for(cfg, hist, {}), "拆股 2:1 @ 2026-09-21")
        self.assertIsNone(sc.zone_invalid_for({"value_zone": None}, hist, {}))

    # ---- run_insider_check ------------------------------------------------------

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.reports, self.data = root / "reports", root / "data"
        self.sent, self.runs = [], 0
        self.fail_email = False
        self.news = True
        ev = TestScannerInsider._event(TestScannerInsider())
        self.summary = ins.summarize([_b("2026-10-05", 13888, 18.06)], date(2026, 10, 5))

        def fake_run(symbols, today, **kw):
            self.runs += 1
            return {"enabled": True, "reason": None, "requests": 2, "by_symbol": {
                "SOFI": {"cik": SOFI, "summary": self.summary, "summary90": None,
                         "new": [dict(ev, acc="acc-1")] if self.news else [],
                         "missing": 0, "partial_history": False},
                # HOOD 有汇总但没有新申报 —— 晚间邮件不该提它
                "HOOD": {"cik": 1, "summary": self.summary, "summary90": None, "new": [],
                         "missing": 0, "partial_history": False}}}

        def fake_send(path, subject):
            if self.fail_email:
                raise RuntimeError("smtp down")
            self.sent.append((path.name, subject))

        # 8-K: 默认没有新申报 (上面那些只测内部人的用例照旧); 8-K 用例改 self.k8_new
        self.k8_new: dict[str, list[dict]] = {}
        self.sec = _FakeSec({}, {})     # 全文 (fulltext.py) 只经它取; 没有的文档 = 取不到

        def fake_k8(symbols, today, **kw):
            return {"enabled": True, "reason": None, "requests": 1, "by_symbol": {
                s_: {"cik": 1, "events": list(self.k8_new.get(s_, [])),
                     "new": list(self.k8_new.get(s_, [])), "missing": 0, "foreign": False}
                for s_ in symbols}}

        cfg = lambda zone: {**sc.TICKER_DEFAULTS, "value_zone": zone}
        tickers = {"SOFI": cfg([13.0, 16.0]), "HOOD": cfg([85.0, 105.0]),
                   "QQQ": {**sc.TICKER_DEFAULTS, "kind": "index"}}
        self.patches = [mock_attr(sc, "REPORTS", self.reports), mock_attr(sc, "DATA", self.data),
                        mock_attr(sc, "load_config", lambda: (dict(sc.SETTINGS_DEFAULTS), tickers)),
                        mock_attr(sc, "batch_history", lambda syms: {s_: None for s_ in syms}),
                        mock_attr(sc, "load_state", lambda: {}),
                        mock_attr(sc.insider, "run", fake_run),
                        mock_attr(sc.filings8k, "run", fake_k8),
                        mock_attr(sc, "sec_client", lambda: self.sec),
                        mock_attr(sc, "send_email_report", fake_send)]
        for p_ in self.patches:
            p_.__enter__()

    def tearDown(self):
        for p_ in reversed(self.patches):
            p_.__exit__()
        self.tmp.cleanup()

    def _args(self, **kw):
        import argparse
        return argparse.Namespace(**{"force": False, "tickers": None, "email": True, **kw})

    MON_2215 = datetime(2026, 10, 5, 22, 15, tzinfo=sc.ET)

    def _check(self, args, t):
        import contextlib
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            return sc.run_insider_check(args, t)

    def _seen(self):
        p_ = self.data / ins.SEEN_NAME
        return json.loads(p_.read_text(encoding="utf-8")) if p_.exists() else {}

    def test_outside_window_and_weekend_skip_without_fetching(self):
        for t in (datetime(2026, 10, 5, 21, 59, tzinfo=sc.ET),
                  datetime(2026, 10, 5, 23, 0, tzinfo=sc.ET),
                  datetime(2026, 10, 10, 22, 15, tzinfo=sc.ET)):     # 周六
            self.assertEqual(self._check(self._args(), t), sc.SKIP)
        self.assertEqual(self.runs, 0)

    def test_no_news_is_silent(self):
        self.news = False
        self.assertEqual(self._check(self._args(), self.MON_2215), sc.SKIP)
        self.assertEqual(self.sent, [])
        self.assertFalse(self.reports.exists() and any(self.reports.iterdir()))

    def test_news_emailed_then_marked_seen(self):
        self.assertEqual(self._check(self._args(), self.MON_2215), 0)
        self.assertEqual(self.sent, [("2026-10-05-insider.md",
                                      "[watchlist] ALERT 2026-10-05 内部人买入 — SOFI")])
        self.assertTrue((self.reports / "2026-10-05-insider.sent").exists())
        self.assertIn("acc-1", self._seen())
        text = (self.reports / "2026-10-05-insider.md").read_text(encoding="utf-8")
        self.assertIn("🆕 **SOFI** 内部人买入", text)
        self.assertIn("## 这几只近 180 天的汇总", text)
        self.assertNotIn("**HOOD**", text)         # 没有新申报的标的不进晚间邮件

    def test_email_failure_leaves_it_for_the_open_report(self):
        self.fail_email = True
        self.assertEqual(self._check(self._args(), self.MON_2215), 1)
        self.assertEqual(self._seen(), {})
        self.assertFalse((self.reports / "2026-10-05-insider.sent").exists())

    def test_manual_run_never_marks_seen(self):
        self.assertEqual(self._check(self._args(force=True), self.MON_2215), 0)
        self.assertEqual(self.sent[0][0], "2026-10-05-insider-manual.md")
        self.assertTrue(self.sent[0][1].endswith(" manual"))
        self.assertEqual(self._seen(), {})

    def test_without_email_nothing_is_marked(self):
        self.assertEqual(self._check(self._args(email=False), self.MON_2215), 0)
        self.assertEqual(self.sent, [])
        self.assertEqual(self._seen(), {})

    # ---- 晚间检查里的 8-K -----------------------------------------------------

    def _k8_seen(self):
        p_ = self.data / k8.SEEN_NAME
        return json.loads(p_.read_text(encoding="utf-8")) if p_.exists() else {}

    def test_8k_alert_alone_sends_its_own_email(self):
        self.news = False
        self.k8_new = {"HOOD": [_k8ev("k-1", "important", ["1.01"])],
                       "SOFI": [_k8ev("k-2", "headline", ["8.01"])]}
        self.assertEqual(self._check(self._args(), self.MON_2215), 0)
        self.assertEqual(self.sent, [("2026-10-05-insider.md",
                                      "[watchlist] 2026-10-05 晚间 SEC — 8-K🟠 HOOD")])
        text = (self.reports / "2026-10-05-insider.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# 重大事件 8-K / 增发 / 13D — 2026-10-05 晚间"))
        self.assertIn("- 🟠 🆕 **HOOD** 8-K: 1.01 签订重大协议", text)
        # ⚪ 不进晚间邮件, 也不记已报过 —— 明早开盘报告带 🆕 出
        self.assertNotIn("**SOFI**", text)
        self.assertEqual(set(self._k8_seen()), {"k-1"})

    def test_8k_headline_only_is_silent(self):
        self.news = False
        self.k8_new = {"SOFI": [_k8ev("k-2", "headline", ["8.01"])]}
        self.assertEqual(self._check(self._args(), self.MON_2215), sc.SKIP)
        self.assertEqual(self.sent, [])
        self.assertEqual(self._k8_seen(), {})

    def test_insider_and_8k_share_one_email(self):
        self.k8_new = {"HOOD": [_k8ev("k-1", "urgent", ["4.02"])],
                       "SOFI": [_k8ev("k-3", "important", ["5.02"])]}
        self.assertEqual(self._check(self._args(), self.MON_2215), 0)
        self.assertEqual(self.sent[0][1], "[watchlist] ALERT 2026-10-05 晚间 SEC — "
                                          "内部人买入 SOFI · 8-K🔴 HOOD · 8-K🟠 SOFI")
        text = (self.reports / "2026-10-05-insider.md").read_text(encoding="utf-8")
        self.assertIn("## 内部人买入", text)
        self.assertIn("## 重大事件 8-K", text)
        # 🔴 排在 🟠 前面
        self.assertLess(text.index("**HOOD** 8-K"), text.index("**SOFI** 8-K"))
        self.assertIn("acc-1", self._seen())
        self.assertEqual(set(self._k8_seen()), {"k-1", "k-3"})

    def test_8k_email_failure_marks_nothing(self):
        self.news = False
        self.fail_email = True
        self.k8_new = {"HOOD": [_k8ev("k-1", "urgent", ["4.02"])]}
        self.assertEqual(self._check(self._args(), self.MON_2215), 1)
        self.assertEqual(self._k8_seen(), {})

    def test_no_8k_flag_skips_8k(self):
        self.news = False
        self.k8_new = {"HOOD": [_k8ev("k-1", "urgent", ["4.02"])]}
        self.assertEqual(self._check(self._args(no_8k=True), self.MON_2215), sc.SKIP)

    # ---- 盘后/盘前快查 (--mode sec-fast) ------------------------------------------

    MON_1645 = datetime(2026, 10, 5, 16, 45, tzinfo=sc.ET)

    def _fast(self, args, t):
        import contextlib
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            return sc.run_sec_fast(args, t)

    def test_sec_fast_windows(self):
        inside = lambda h, m: any(sc.in_window(datetime(2026, 10, 5, h, m, tzinfo=sc.ET), w)
                                  for w in sc.SEC_FAST_WINDOWS)
        for hm in ((16, 10), (16, 15), (16, 45), (21, 59), (4, 0), (7, 30), (9, 29)):
            self.assertTrue(inside(*hm), hm)
        for hm in ((15, 59), (16, 5), (22, 0), (22, 15), (3, 59), (9, 30), (9, 45), (12, 0)):
            self.assertFalse(inside(*hm), hm)
        # 不和晚间检查 / 开盘报告 / 尾盘报告的窗口重叠 (它们写同一份 8k_seen.json)
        for w in sc.SEC_FAST_WINDOWS:
            for other in (sc.INSIDER_WINDOW, sc.OPEN_WINDOW, sc.CLOSE_WINDOW):
                self.assertTrue(w[1] < other[0] or other[1] < w[0], (w, other))

    def test_sec_fast_outside_window_and_weekend_skip_without_fetching(self):
        self.k8_new = {"HOOD": [_k8ev("k-1", "urgent", ["4.02"])]}
        for t in (datetime(2026, 10, 5, 22, 15, tzinfo=sc.ET),
                  datetime(2026, 10, 5, 12, 0, tzinfo=sc.ET),
                  datetime(2026, 10, 10, 16, 45, tzinfo=sc.ET)):     # 周六
            self.assertEqual(self._fast(self._args(), t), sc.SKIP)
        self.assertEqual(self.sent, [])

    def test_sec_fast_sends_red_and_orange_leaves_headline(self):
        self.k8_new = {"HOOD": [_k8ev("k-1", "urgent", ["5.02"]),
                                _k8ev("k-2", "important", ["1.01"])],
                       "SOFI": [_k8ev("k-3", "headline", ["8.01"])]}
        self.assertEqual(self._fast(self._args(), self.MON_1645), 0)
        self.assertEqual(self.sent, [("2026-10-05-sec-1645.md",
                                      "[watchlist] ALERT 2026-10-05 盘后 SEC — "
                                      "8-K🔴 HOOD · 8-K🟠 HOOD")])
        text = (self.reports / "2026-10-05-sec-1645.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# 重大事件 8-K / 增发 / 13D — 2026-10-05 盘后 (16:45 ET)"))
        self.assertIn("**HOOD** 8-K: 5.02", text)
        self.assertIn("**HOOD** 8-K: 1.01", text)
        self.assertNotIn("**SOFI**", text)              # ⚪ 留给开盘报告
        # 记了已报过 -> 22:15 晚间检查 (filings8k.new_events 按 8k_seen 过滤) 不再重报
        self.assertEqual(set(self._k8_seen()), {"k-1", "k-2"})

    def test_sec_fast_orange_8k_only_is_sent_without_alert(self):
        self.k8_new = {"HOOD": [_k8ev("k-2", "important", ["1.01"])]}
        self.assertEqual(self._fast(self._args(), self.MON_1645), 0)
        self.assertEqual(self.sent, [("2026-10-05-sec-1645.md",
                                      "[watchlist] 2026-10-05 盘后 SEC — 8-K🟠 HOOD")])
        self.assertEqual(set(self._k8_seen()), {"k-2"})

    def test_sec_fast_offering_and_premarket_subject(self):
        ev = dict(_k8ev("o-1", "important", []), src="offering", form="424B5",
                  labels=[("", "增发", "important")])
        self.k8_new = {"SOFI": [ev]}
        t = datetime(2026, 10, 6, 7, 30, tzinfo=sc.ET)
        self.assertEqual(self._fast(self._args(), t), 0)
        self.assertEqual(self.sent[0][1], "[watchlist] ALERT 2026-10-06 盘前 SEC — 增发🟠 SOFI")

    def test_sec_fast_and_evening_attach_full_text(self):
        self.sec = _FakeSec({}, {"k-1.htm": _doc8k(("1.01", "Entry into an Agreement",
                                                    "The Company signed a deal."))})
        self.news = False
        self.k8_new = {"HOOD": [_k8ev("k-1", "important", ["1.01"])],
                       "SOFI": [_k8ev("k-3", "headline", ["8.01"])]}
        import contextlib
        log = io.StringIO()
        with mock_attr(ft, "api_key", lambda: ""), contextlib.redirect_stdout(log):
            self.assertEqual(sc.run_sec_fast(self._args(), self.MON_1645), 0)
            self.assertEqual(sc.run_insider_check(self._args(force=True), self.MON_2215), 0)
        # 日志不带全文: FAILED 告警只取最后 50 行 (deploy/run_scan.sh)
        self.assertEqual(log.getvalue().count("**HOOD** 8-K"), 2)
        self.assertNotIn("signed a deal", log.getvalue().replace("— The Company signed", ""))
        for name in ("2026-10-05-sec-1645.md", "2026-10-05-insider-manual.md"):
            text = (self.reports / name).read_text(encoding="utf-8")
            self.assertIn("### 🟠 HOOD 8-K 全文", text)
            self.assertIn("> The Company signed a deal.", text)
            self.assertNotIn("SOFI", text)
            self.assertLess(text.index("- 🟠 🆕 **HOOD**"), text.index("## 8-K 全文"))

    def test_full_text_failure_never_blocks_the_alert(self):
        self.k8_new = {"HOOD": [_k8ev("k-1", "urgent", ["4.02"])]}     # 文档取不到
        self.assertEqual(self._fast(self._args(), self.MON_1645), 0)

        def boom(*a, **k):
            raise RuntimeError("bug")
        with mock_attr(ft, "block", boom):
            self.assertEqual(self._fast(self._args(), self.MON_1645), 0)
        self.assertEqual(len(self.sent), 2)
        text = (self.reports / "2026-10-05-sec-1645.md").read_text(encoding="utf-8")
        self.assertIn("8-K 全文模块异常: RuntimeError", text)

    def test_sec_fast_headline_only_is_silent(self):
        self.k8_new = {"HOOD": [_k8ev("k-3", "headline", ["8.01"])]}
        self.assertEqual(self._fast(self._args(), self.MON_1645), sc.SKIP)
        self.assertEqual(self.sent, [])
        self.assertEqual(self._k8_seen(), {})

    def test_sec_fast_email_failure_and_manual_mark_nothing(self):
        self.k8_new = {"HOOD": [_k8ev("k-1", "urgent", ["4.02"])]}
        self.fail_email = True
        self.assertEqual(self._fast(self._args(), self.MON_1645), 1)
        self.assertEqual(self._k8_seen(), {})
        self.fail_email = False
        self.assertEqual(self._fast(self._args(force=True), self.MON_1645), 0)
        self.assertEqual(self.sent[-1][0], "2026-10-05-sec-1645-manual.md")
        self.assertEqual(self._k8_seen(), {})

    def test_main_routes_sec_fast_mode(self):
        calls = []
        with mock_attr(sc, "run_sec_fast", lambda a, t: calls.append(a.mode) or 7), \
                mock_attr(sc, "resend_pending_reports", lambda d, t: calls.append("resend")), \
                mock_attr(sys, "argv", ["scanner.py", "--mode", "sec-fast", "--email"]):
            self.assertEqual(sc.main(), 7)
        self.assertEqual(calls, ["resend", "sec-fast"])

    def test_main_routes_insider_mode(self):
        calls = []
        with mock_attr(sc, "run_insider_check", lambda a, t: calls.append(a.mode) or 42), \
                mock_attr(sc, "resend_pending_reports", lambda d, t: calls.append("resend")), \
                mock_attr(sys, "argv", ["scanner.py", "--mode", "insider", "--email"]):
            self.assertEqual(sc.main(), 42)
        # 晚间这发也当 open/close 的补发班车
        self.assertEqual(calls, ["resend", "insider"])


# ---------------------------------------------------------------------------
# 分析师预期修正 (revisions.py, 2026-10-12) — 只做提示, 不进门控
# ---------------------------------------------------------------------------

_PERIODS = ["0q", "+1q", "0y", "+1y"]
# MCD 2026-10-12 实测 (Yahoo 分析页; 家数 n 除 +1y 外为示意)
MCD_REV = {"0q": (1, 1, 12, 10), "+1q": (1, 2, 9, 8),
           "0y": (1, 2, 14, 11), "+1y": (1, 2, 15, 13)}
MCD_TREND = {"0q": (3.38390, 3.38333, 3.40226, 3.39735, 3.44920),
             "+1q": (3.29402, 3.28992, 3.30335, 3.30117, 3.36620),
             "0y": (12.88746, 12.89223, 12.92878, 12.92840, 12.97671),
             "+1y": (13.76586, 13.82299, 13.97841, 13.99430, 14.21318)}
MCD_N = {"0q": 30, "+1q": 29, "0y": 34, "+1y": 32}
# 每期 EPS (最低, 最高, 去年, 增长)
MCD_EST = {"0q": (3.23, 3.5, 3.22, 0.0509), "+1q": (3.19, 3.5, 3.12, 0.0558),
           "0y": (12.63, 13.23, 12.2, 0.0563), "+1y": (12.81, 14.73, 12.89, 0.0682)}
# 每期营收 (家数, 平均, 最低, 最高, 去年, 增长)
MCD_REVENUE = {"0q": (26, 7.29e9, 7.0e9, 7.4e9, 7.08e9, 0.0292),
               "+1q": (26, 7.25e9, 6.97e9, 7.43e9, 7.01e9, 0.0346),
               "0y": (31, 28.15e9, 27.41e9, 28.5e9, 26.89e9, 0.0469),
               "+1y": (32, 28.96e9, 26.05e9, 30.61e9, 28.15e9, 0.029)}
MCD_END = {"0q": "2026-09-30", "+1q": "2026-12-31", "0y": "2026-12-31",
           "+1y": "2027-12-31"}

_RCOLS = ["upLast7days", "upLast30days", "downLast30days", "downLast7Days"]
_TCOLS = ["current", "7daysAgo", "30daysAgo", "60daysAgo", "90daysAgo"]
_ECOLS = ["low", "high", "yearAgoEps", "growth"]
_VCOLS = ["numberOfAnalysts", "avg", "low", "high", "yearAgoRevenue", "growth"]


def _rev_frames(rev=MCD_REV, trend=MCD_TREND, n=MCD_N, est=MCD_EST, revenue=MCD_REVENUE):
    """yfinance 公开接口原样的四张表 —— 列名照抄, 包括 downLast7Days 的大写 D。"""
    idx = pd.Index(_PERIODS, name="period")

    def frame(rows):
        return pd.DataFrame(rows, index=idx)
    return (frame([dict(zip(_RCOLS, rev[p]), currency="USD") for p in _PERIODS]),
            frame([dict(zip(_TCOLS, trend[p]), currency="USD") for p in _PERIODS]),
            frame([dict(zip(_ECOLS, est[p]), avg=trend[p][0], numberOfAnalysts=n[p],
                        currency="USD") for p in _PERIODS]),
            frame([dict(zip(_VCOLS, revenue[p]), currency="USD") for p in _PERIODS]))


def _trend_json(rev=MCD_REV, trend=MCD_TREND, n=MCD_N, est=MCD_EST,
                revenue=MCD_REVENUE, end=MCD_END, rev_ccy="USD"):
    """quoteSummary 原始 JSON 的 trend 列表 —— 单元格包一层 {"raw", "fmt"}, 0 的
    fmt 是 None, 缺值是 {} (downLast90days), 都照 2026-10-12 实测的样子。"""
    def cell(v):
        return {"raw": v, "fmt": None if v == 0 else str(v)}
    return [{"maxAge": 1, "period": p, "endDate": end[p], "growth": cell(est[p][3]),
             "earningsEstimate": {"avg": cell(trend[p][0]), "numberOfAnalysts": cell(n[p]),
                                  **{k: cell(v) for k, v in zip(_ECOLS, est[p])},
                                  "earningsCurrency": "USD"},
             "revenueEstimate": {**{k: cell(v) for k, v in zip(_VCOLS, revenue[p])},
                                 "revenueCurrency": rev_ccy},
             "epsTrend": {**{k: cell(v) for k, v in zip(_TCOLS, trend[p])},
                          "epsTrendCurrency": "USD"},
             "epsRevisions": {**{k: cell(v) for k, v in zip(_RCOLS, rev[p])},
                              "downLast90days": {}, "epsRevisionsCurrency": "USD"}}
            for p in _PERIODS]


def _modules(default=None, normalized=None):
    """_fetch_raw 的返回形状; 默认 = MCD 默认口径 + 没有 Normalized。"""
    return {rv.DEFAULT_MODULE: _trend_json() if default is None else default,
            rv.NORMALIZED_MODULE: [] if normalized is None else normalized}


# RKLB 2026-10-12: 下财年默认口径 -0.07 / ↑2↓6 / 14 家, Normalized +0.06 / ↑5↓0 / 9 家
RKLB_NORM = dict(rev={**MCD_REV, "+1y": (1, 5, 0, 0)},
                 trend={**MCD_TREND, "+1y": (0.05888, 0.05, 0.04, 0.04, 0.03)},
                 n={**MCD_N, "+1y": 9})


def _trend(y0, y1):
    """只关心一次性判据的趋势数据: y0/y1 = (90 天前, 现在)。"""
    return {"0y": {"eps_90d": y0[0], "eps": y0[1]},
            "+1y": {"eps_90d": y1[0], "eps": y1[1]}}


def _raw_boom(tk, sym):
    raise RuntimeError("HTTP Error 404: Not Found")


class _FakeYfTicker:
    """yfinance 公开接口的替身。没有 _data —— 真的私有接口在它身上会 AttributeError,
    正好模拟 yfinance 改了私有接口。"""

    def __init__(self, frames=None, est_raises=False, public_forbidden=False):
        self.frames = frames if frames is not None else (pd.DataFrame(),) * 4
        self.est_raises = est_raises
        self.public_forbidden = public_forbidden

    def _get(self, i):
        if self.public_forbidden:
            raise AssertionError("私有接口拿到了, 不该再走公开接口")
        return self.frames[i]

    @property
    def eps_revisions(self):
        return self._get(0)

    @property
    def eps_trend(self):
        return self._get(1)

    @property
    def earnings_estimate(self):
        if self.est_raises:
            raise KeyError("earningsEstimate")
        return self._get(2)

    @property
    def revenue_estimate(self):
        return self._get(3)


class TestRevisionsParse(unittest.TestCase):
    def test_yahoo_shape(self):
        data = rv.parse(*_rev_frames())
        p = data["+1y"]
        self.assertEqual((p["up7"], p["up30"], p["down30"], p["down7"], p["n"]),
                         (1, 2, 15, 13, 32))
        self.assertIsInstance(p["down7"], int)      # 大写 D 的列也认得
        self.assertAlmostEqual(p["eps"], 13.76586)
        self.assertAlmostEqual(p["eps_30d"], 13.97841)
        self.assertEqual((p["eps_low"], p["eps_high"], p["eps_year_ago"]), (12.81, 14.73, 12.89))
        self.assertEqual((p["rev_n"], p["rev_avg"]), (32, 28.96e9))
        self.assertIsInstance(p["rev_n"], int)
        self.assertIsNone(p["end"])                 # 公开接口没有财年结束日
        self.assertEqual(list(data), _PERIODS)

    def test_empty_and_nan(self):
        self.assertEqual(rv.parse(pd.DataFrame(), pd.DataFrame(), pd.DataFrame()), {})
        self.assertEqual(rv.parse(None, None), {})
        rdf, tdf, *_ = _rev_frames()
        tdf.loc["+1y", "30daysAgo"] = float("nan")
        p = rv.parse(rdf, tdf, None)["+1y"]
        self.assertIsNone(p["eps_30d"])
        self.assertIsNone(p["n"])                   # 没有家数表照样出
        self.assertIsNone(p["rev_avg"])

    def test_json_path_matches_dataframe_path(self):
        js, df = rv.parse_trend_json(_trend_json()), rv.parse(*_rev_frames())

        def strip(d):
            return {p: {k: v for k, v in x.items() if k != "end"} for p, x in d.items()}
        self.assertEqual(strip(js), strip(df))
        self.assertEqual({p: x["end"] for p, x in js.items()}, MCD_END)

    def test_json_empty_cells_and_junk(self):
        items = _trend_json()
        items[3]["epsRevisions"]["upLast30days"] = {}
        items[3]["endDate"] = "late 2027"
        items[2] = {"period": "0y", "epsTrend": {}, "epsRevisions": {}}
        got = rv.parse_trend_json(items + [{"period": "-1q"}, "junk"])
        self.assertIsNone(got["+1y"]["up30"])
        self.assertIsNone(got["+1y"]["end"])        # 认不出的日期不收
        self.assertNotIn("0y", got)                 # 全空的 period 不要
        self.assertEqual(list(got), ["0q", "+1q", "+1y"])
        self.assertEqual(rv.parse_trend_json(None), {})


class TestRevisionsFetch(unittest.TestCase):
    """先走私有接口 (一个请求, 两套口径全字段), 坏了默认口径退回公开接口。"""

    def _fetch(self, raw_fetch, **fake):
        return rv.fetch_one("MCD", lambda s: _FakeYfTicker(_rev_frames(), **fake),
                            raw_fetch=raw_fetch)

    def test_raw_path_has_everything(self):
        got = self._fetch(lambda tk, s: _modules(normalized=_trend_json(**RKLB_NORM)),
                          public_forbidden=True)
        self.assertEqual((got["src"], got["raw_error"], got["normalized_error"]),
                         ("raw", None, None))
        p = got["data"]["+1y"]
        self.assertEqual((p["down30"], p["end"], p["rev_avg"], p["eps_high"]),
                         (15, "2027-12-31", 28.96e9, 14.73))
        self.assertEqual(got["ccy"], {"eps": "USD", "rev": "USD"})
        self.assertEqual((got["normalized"]["+1y"]["up30"], got["normalized"]["+1y"]["n"]),
                         (5, 9))

    def test_revenue_currency_kept_apart(self):
        # TSM: EPS 是美元 (每 ADR), 营收是新台币
        got = self._fetch(lambda tk, s: _modules(default=_trend_json(rev_ccy="TWD")),
                          public_forbidden=True)
        self.assertEqual(got["ccy"], {"eps": "USD", "rev": "TWD"})

    def test_private_api_failure_falls_back_to_public(self):
        got = self._fetch(_raw_boom)
        self.assertEqual((got["src"], got["raw_error"]),
                         ("yf", "RuntimeError: HTTP Error 404: Not Found"))
        p = got["data"]["+1y"]
        self.assertEqual((p["down30"], p["rev_avg"]), (15, 28.96e9))   # 默认口径照常
        self.assertIsNone(p["end"])                                   # 只缺结束日
        self.assertEqual(got["ccy"], {"eps": "USD", "rev": "USD"})
        self.assertIsNone(got["normalized"])
        self.assertEqual(got["normalized_error"], "RuntimeError: HTTP Error 404: Not Found")

    def test_real_private_api_drift(self):
        # 真的 _fetch_raw: yfinance 哪天把 _data 改没了, 也只是退回公开接口
        got = rv.fetch_one("MCD", lambda s: _FakeYfTicker(_rev_frames()))
        self.assertEqual(got["src"], "yf")
        self.assertTrue(got["raw_error"].startswith("AttributeError"))
        self.assertEqual(got["data"]["+1y"]["down30"], 15)

    def test_raw_without_default_module(self):
        got = self._fetch(lambda tk, s: _modules(default=[], normalized=_trend_json()))
        self.assertEqual((got["src"], got["raw_error"]), ("yf", "私有接口没返回默认口径"))
        self.assertEqual(got["normalized"]["+1y"]["up30"], 2)

    def test_only_normalized_missing(self):
        got = self._fetch(lambda tk, s: _modules(), public_forbidden=True)
        self.assertEqual(got["src"], "raw")
        self.assertIsNone(got["normalized"])
        self.assertEqual(got["normalized_error"], "Yahoo 返回空表")

    def test_empty_everywhere_is_an_error_not_silence(self):
        for raw in (lambda tk, s: _modules(default=[]), _raw_boom, rv._fetch_raw):
            with self.assertRaises(rv.EmptyData):
                rv.fetch_one("SOFI", lambda s: _FakeYfTicker(), raw_fetch=raw)

    def test_public_extra_tables_optional(self):
        got = self._fetch(_raw_boom, est_raises=True)
        self.assertEqual(got["data"]["+1y"]["down30"], 15)
        self.assertIsNone(got["data"]["+1y"]["n"])
        # 家数表缺了, EPS 币种从趋势表拿 (PR #24 评审: 降级的日子别再丢币种)
        self.assertEqual(got["ccy"], {"eps": "USD", "rev": "USD"})


class TestRevisionsOneTime(unittest.TestCase):
    """判据照抄 sec-filing-downloader ref_table.one_time_warning。"""

    def test_amzn_anthropic_hit(self):
        # 2026-10-12 实测: 本财年 8.68 -> 12.89 (+48%), 下财年 9.98 -> 10.53 (+5.5%)
        f = rv.one_time_flag(_trend((8.68482, 12.89077), (9.98486, 10.53332)))
        self.assertAlmostEqual(f["j0"], 0.4843, places=3)
        self.assertAlmostEqual(f["j1"], 0.0549, places=3)
        data = rv.parse(*_rev_frames())
        data["0y"].update(eps_90d=8.68482, eps=12.89077)
        data["+1y"].update(eps_90d=9.98486, eps=10.53332)
        text = rv.line("AMZN", {"data": data, "flag": rv.one_time_flag(data)})
        self.assertIn("本财年一致预期 90 天 +48%、下财年仅 +5%", text)
        self.assertTrue(text.endswith("上调疑似一次性收益驱动，看下财年"))

    def test_real_upgrades_do_not_hit(self):
        # NVDA: 两年一起抬, 下财年抬得更多
        self.assertIsNone(rv.one_time_flag(_trend((8.93743, 9.31242), (12.71023, 15.9146))))
        # COHR: 本财年 +15.3% 过了 15% 下限, 但不到下财年 +12.2% 的 2.5 倍
        self.assertIsNone(rv.one_time_flag(_trend((8.17378, 9.42042), (12.51568, 14.04555))))
        # 本财年 +14% 而下财年不动: 没过 15% 下限
        self.assertIsNone(rv.one_time_flag(_trend((10.0, 11.4), (12.0, 12.0))))

    def test_loss_or_zero_crossing_never_hits(self):
        # SPCX: 本财年 90 天前 -0.53, 现在 +0.16 —— 百分比没有方向
        self.assertIsNone(rv.one_time_flag(_trend((-0.53361, 0.16289), (0.67591, 2.07419))))
        self.assertIsNone(rv.one_time_flag(_trend((0.0, 1.0), (1.0, 1.0))))
        self.assertIsNone(rv.one_time_flag(_trend((None, 1.0), (1.0, 1.0))))
        self.assertIsNone(rv.one_time_flag({}))

    def test_downward_one_time_worded_as_loss(self):
        data = rv.parse(*_rev_frames())
        data["0y"].update(eps_90d=10.0, eps=7.0)          # 减值进了 GAAP 口径
        data["+1y"].update(eps_90d=11.0, eps=10.8)
        text = rv.line("XYZ", {"data": data, "flag": rv.one_time_flag(data)})
        self.assertIn("-30%", text)
        self.assertIn("下调疑似一次性损失驱动，看下财年", text)
        self.assertNotIn("上调疑似", text)


class TestRevisionsReport(unittest.TestCase):
    def _info(self, **plus):
        data = rv.parse(*_rev_frames())
        data["+1y"].update(plus)
        return {"data": data, "flag": rv.one_time_flag(data)}

    def test_line_mcd(self):
        self.assertEqual(rv.line("MCD", self._info()),
                         "- **MCD** 下财年 32 家: 30天 ↑2/↓15 净 -41% (7天 ↑1/↓13)，"
                         "一致预期 30 天 -1.5%、90 天 -3.1%")

    def test_line_earnings_date(self):
        self.assertTrue(rv.line("MCD", self._info(), "2026-11-05").endswith(" · 财报 11-05"))
        for bad in ("", None, "TBD"):
            self.assertNotIn("财报", rv.line("MCD", self._info(), bad))

    def test_loss_maker_reports_absolute(self):
        # RKLB 下财年: -0.08929 -> -0.06557 是减亏, 百分比会算成 -27%
        text = rv.line("RKLB", self._info(eps=-0.06557, eps_30d=-0.08929, eps_90d=-0.03818))
        self.assertIn("一致预期 30 天 -0.09→-0.07、90 天 -0.04→-0.07", text)

    def test_breadth_not_raw_counts(self):
        # SOFI 9 家里 ↑2/↓0 = +22%, AMZN 53 家里 ↑4/↓0 = +8% —— 按家数 AMZN 在前, 按净比例 SOFI 在前
        items = [("MCD", self._info()), ("AMZN", self._info(up30=4, down30=0, n=53)),
                 ("SOFI", self._info(up30=2, down30=0, n=9))]
        body = [l for l in rv.report_block(items) if l.startswith("- ")]
        self.assertEqual([l.split("**")[1] for l in body], ["SOFI", "AMZN", "MCD"])
        self.assertIn("净 +22%", body[0])
        self.assertIsNone(rv.breadth({"up30": 2, "down30": 0, "n": None}))
        self.assertNotIn("净", rv.line("XYZ", self._info(n=None)))

    def test_block_sorted_etf_silent_failures_one_line(self):
        nvda = self._info(up30=46, down30=0, n=52)
        items = [("MCD", self._info()), ("QQQ", None), ("NVDA", nvda),
                 ("SOFI", {"error": "Yahoo 返回空表"}),
                 ("HOOD", {"error": "Yahoo 返回空表"}),
                 ("TSM", {"error": "ConnectionError: reset"})]
        lines = rv.report_block(items, {"NVDA": "2026-11-17"})
        self.assertEqual(lines[0], "## 分析师预期修正 (下财年 EPS, Yahoo)")
        body = [l for l in lines if l.startswith("- ")]
        self.assertTrue(body[0].startswith("- **NVDA**"))     # 净上调比例高的在前
        self.assertIn("净 +88%", body[0])
        self.assertTrue(body[0].endswith("· 财报 11-17"))
        self.assertTrue(body[1].startswith("- **MCD**"))
        warn = [l for l in body if "⚠️" in l]
        self.assertEqual(len(warn), 1)                       # 失败只占一行
        self.assertIn("SOFI, HOOD (Yahoo 返回空表); TSM (ConnectionError: reset)", warn[0])
        self.assertNotIn("QQQ", "\n".join(lines))            # ETF/指数静默
        self.assertIn("未经回测", lines[-2])

    def test_block_missing_next_fy_and_empty(self):
        data = rv.parse(*_rev_frames())
        del data["+1y"]
        lines = rv.report_block([("MCD", {"data": data, "flag": None})])
        self.assertIn("MCD (缺下财年修正数据)", "\n".join(lines))
        self.assertIn("- 无 (没有个股)", rv.report_block([("QQQ", None)]))

    def test_fallback_and_normalized_warnings_are_separate(self):
        ok = dict(self._info(), src="raw")
        yf = dict(ok, src="yf", raw_error="AttributeError: _data",
                  normalized_error="AttributeError: _data")
        no_norm = dict(ok, normalized_error="Yahoo 返回空表")
        lines = rv.report_block([("SOFI", yf), ("TSM", yf), ("HOOD", no_norm), ("MCD", ok)])
        body = [l for l in lines if l.startswith("- ")]
        self.assertEqual(len(body), 6)                # 四行照常 + 两行 ⚠️
        self.assertIn("- ⚠️ 私有接口取不到: SOFI, TSM (AttributeError: _data) — 上面照常",
                      body[4])
        self.assertIn("快照缺 Normalized 和财年结束日", body[4])
        self.assertTrue(body[5].startswith("- ⚠️ Normalized 口径取不到: HOOD (Yahoo 返回空表)"))
        self.assertNotIn("分析师修正取不到", "\n".join(lines))
        self.assertFalse(any(l.startswith("- ⚠️") for l in rv.report_block([("MCD", ok)])))


@mock.patch.object(sc, "REPORT_HIDDEN", frozenset())  # 测段本身: 临时取消隐藏
class TestRevisionsRunAndAttach(unittest.TestCase):
    def test_run_isolates_failures(self):
        def fetch(sym):
            if sym == "BAD":
                raise ConnectionError("Connection reset by peer\nmore")
            if sym == "EMPTY":
                raise rv.EmptyData("Yahoo 返回空表")
            return {"data": rv.parse(*_rev_frames()), "normalized": None,
                    "normalized_error": "HTTPError: 404"}
        out = rv.run(["MCD", "BAD", "EMPTY"], workers=2, fetch=fetch)["by_symbol"]
        self.assertEqual(out["BAD"], {"error": "ConnectionError: Connection reset by peer"})
        self.assertEqual(out["EMPTY"], {"error": "Yahoo 返回空表"})
        self.assertEqual(out["MCD"]["data"]["+1y"]["down30"], 15)
        self.assertEqual(out["MCD"]["normalized_error"], "HTTPError: 404")
        self.assertIsNone(out["MCD"]["flag"])

    def _results(self):
        mk = TestRenderOpenZoneAlert._r
        return [mk(TestRenderOpenZoneAlert(), s, 18.0, None) for s in ("SOFI", "QQQ", "GLD")]

    TICKERS = {"SOFI": {"kind": "stock"}, "QQQ": {"kind": "index"}, "GLD": {"kind": "etf"}}

    def _fake_run(self, asked):
        def fake_run(symbols, workers=4):
            asked.extend(symbols)
            return {"by_symbol": {s_: {"data": rv.parse(*_rev_frames()), "flag": None}
                                  for s_ in symbols}}
        return fake_run

    def test_attach_never_fetches_etf_or_index(self):
        asked = []
        rs = self._results()
        with mock_attr(sc.revisions, "run", self._fake_run(asked)):
            sc.attach_revisions(rs, self.TICKERS)
        self.assertEqual(asked, ["SOFI"])
        self.assertIsNone(rs[1]["revisions"])
        self.assertIsNone(rs[2]["revisions"])
        self.assertEqual(rs[0]["revisions"]["data"]["+1y"]["up30"], 2)

    def test_block_takes_next_earnings_from_results(self):
        rs = self._results()
        rs[0]["earnings"] = "2026-11-03"
        with mock_attr(sc.revisions, "run", self._fake_run([])):
            meta = sc.attach_revisions(rs, self.TICKERS)
        body = [l for l in sc.revisions_block(rs, meta) if l.startswith("- **SOFI**")]
        self.assertTrue(body[0].endswith("· 财报 11-03"))

    def test_module_bug_degrades_to_one_note(self):
        def boom(*a, **k):
            raise KeyError("trend")
        rs = self._results()
        with mock_attr(sc.revisions, "run", boom):
            meta = sc.attach_revisions(rs, self.TICKERS)
        self.assertIn("修正模块异常", rs[0]["revisions"]["error"])
        self.assertIsNone(rs[1]["revisions"])
        now = datetime(2026, 10, 12, 9, 45, tzinfo=sc.ET)
        text = sc.render_open(rs, dict(TestRenderOpenZoneAlert.REGIME), now,
                              sc.SETTINGS_DEFAULTS, None, meta)
        self.assertIn("## 分析师预期修正", text)
        self.assertIn("⚠️ 分析师修正取不到: SOFI (修正模块异常: KeyError: 'trend')", text)
        # 修正段不进异动列表: 其他什么都没触发时照样"无异动"
        self.assertIn("无异动", text)

    def test_no_revisions_meta_renders_nothing(self):
        rs = self._results()
        now = datetime(2026, 10, 12, 9, 45, tzinfo=sc.ET)
        text = sc.render_open(rs, dict(TestRenderOpenZoneAlert.REGIME), now,
                              sc.SETTINGS_DEFAULTS)
        self.assertNotIn("分析师", text)
        self.assertEqual(sc.revisions_block(rs, None), [])


class TestRevisionsSnapshot(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "data" / rv.SNAPSHOT_NAME

    def tearDown(self):
        self.tmp.cleanup()

    def _by(self):
        mcd = rv.fetch_one("MCD", lambda s: _FakeYfTicker(public_forbidden=True),
                           raw_fetch=lambda tk, s: _modules(normalized=_trend_json(**RKLB_NORM)))
        return {"MCD": {**mcd, "flag": None}, "BAD": {"error": "Yahoo 返回空表"}}

    def _read(self):
        import csv
        with self.path.open(newline="", encoding="utf-8") as f:
            rd = csv.DictReader(f)
            return rd.fieldnames, list(rd)

    def test_column_layout(self):
        f = rv.SNAPSHOT_FIELDS
        self.assertEqual(len(f), len(set(f)))
        self.assertEqual(len(f), 5 + 4 * (len(rv.SHARED_KEYS) + len(rv.EPS_KEYS))
                         + 4 * len(rv.EPS_KEYS))
        self.assertEqual(f[:5], ["date", "symbol", "src", "eps_ccy", "rev_ccy"])
        for c in ("+1y_end", "+1y_rev_avg", "+1y_eps_low", "norm_+1y_eps_high", "norm_0q_up30"):
            self.assertIn(c, f)
        # 营收和结束日不分口径, 只存一份
        self.assertFalse([c for c in f if c.startswith(rv.NORM_PREFIX)
                          and ("_rev_" in c or c.endswith("_end"))])

    def test_rows_and_dedup(self):
        rows = rv.snapshot_rows(self._by(), "2026-10-12")
        self.assertEqual([r["symbol"] for r in rows], ["MCD"])   # 失败的不写
        self.assertEqual(rv.append_snapshot(rows, self.path), 1)
        self.assertEqual(rv.append_snapshot(rows, self.path), 0)  # 同一天同一票不重复
        self.assertEqual(rv.append_snapshot(rv.snapshot_rows(self._by(), "2026-10-13"),
                                            self.path), 1)
        header, got = self._read()
        self.assertEqual(header, rv.SNAPSHOT_FIELDS)
        self.assertEqual([(r["date"], r["symbol"]) for r in got],
                         [("2026-10-12", "MCD"), ("2026-10-13", "MCD")])
        r = got[0]
        self.assertEqual((r["src"], r["eps_ccy"], r["rev_ccy"]), ("raw", "USD", "USD"))
        self.assertEqual((r["+1y_up30"], r["+1y_down30"], r["+1y_n"]), ("2", "15", "32"))
        self.assertEqual((r["0y_eps"], r["0y_eps_90d"]), ("12.88746", "12.97671"))
        self.assertEqual((r["+1y_end"], r["0q_end"]), ("2027-12-31", "2026-09-30"))
        self.assertEqual((r["+1y_eps_low"], r["+1y_eps_high"]), ("12.81", "14.73"))
        self.assertEqual((r["+1y_rev_n"], float(r["+1y_rev_avg"])), ("32", 28.96e9))
        self.assertEqual((r["norm_+1y_up30"], r["norm_+1y_n"]), ("5", "9"))

    def test_append_path_only_reads_keys(self):
        # PR #24 评审: 文件会长到上万行 × 145 列, 平常追加只该读 (date, symbol)
        self.assertEqual(rv.append_snapshot(rv.snapshot_rows(self._by(), "2026-10-12"),
                                            self.path), 1)

        def no_full_rows(*a, **k):
            raise AssertionError("追加路径把整行读进来了")
        with mock_attr(rv.csv, "DictReader", no_full_rows):
            self.assertEqual(rv.append_snapshot(rv.snapshot_rows(self._by(), "2026-10-12"),
                                                self.path), 0)
            self.assertEqual(rv.append_snapshot(rv.snapshot_rows(self._by(), "2026-10-13"),
                                                self.path), 1)
        self.assertEqual([r["date"] for r in self._read()[1]], ["2026-10-12", "2026-10-13"])

    def test_old_header_rewritten_as_union(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("date,symbol,+1y_up30,legacy\n2026-10-09,NVDA,46,x\n",
                             encoding="utf-8")
        self.assertEqual(rv.append_snapshot(rv.snapshot_rows(self._by(), "2026-10-12"),
                                            self.path), 1)
        header, got = self._read()
        self.assertEqual(header[:4], ["date", "symbol", "+1y_up30", "legacy"])
        self.assertEqual(set(header), set(rv.SNAPSHOT_FIELDS) | {"legacy"})
        self.assertEqual(got[0]["+1y_up30"], "46")      # 旧行原样保留
        self.assertEqual(got[0]["legacy"], "x")
        self.assertEqual(got[1]["+1y_down30"], "15")
        self.assertFalse(self.path.with_name(self.path.name + ".tmp").exists())

    def test_both_bases_and_fallback_rows(self):
        dflt = rv.parse_trend_json(_trend_json())
        dflt["+1y"].update(eps=-0.06557, up30=2, down30=6, n=14)
        by = {"RKLB": {"data": dflt, "src": "raw",
                       "normalized": rv.parse_trend_json(_trend_json(**RKLB_NORM))},
              "SOFI": {"data": rv.parse(*_rev_frames()), "src": "yf", "normalized": None,
                       "normalized_error": "x", "ccy": {"eps": "USD", "rev": "USD"}}}
        rows = {r["symbol"]: r for r in rv.snapshot_rows(by, "2026-10-12")}
        r = rows["RKLB"]
        self.assertEqual((r["+1y_eps"], r["+1y_up30"], r["+1y_down30"], r["+1y_n"]),
                         (-0.06557, 2, 6, 14))
        self.assertEqual((r["norm_+1y_eps"], r["norm_+1y_up30"], r["norm_+1y_down30"],
                          r["norm_+1y_n"]), (0.05888, 5, 0, 9))
        self.assertEqual(list(r), rv.SNAPSHOT_FIELDS)
        # 退回公开接口的行照写: 默认口径和营收都在, 结束日和 norm_ 列留空
        s = rows["SOFI"]
        self.assertEqual((s["src"], s["+1y_down30"], s["+1y_rev_avg"]), ("yf", 15, 28.96e9))
        self.assertIsNone(s["+1y_end"])
        self.assertTrue(all(s[c] is None for c in rv.SNAPSHOT_FIELDS
                            if c.startswith(rv.NORM_PREFIX)))


class TestRevisionsUniverse(unittest.TestCase):
    """扩展快照池 (标普 100) 的文件、状态文件和缺口提示。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.status = self.dir / rv.STATUS_NAME

    def tearDown(self):
        self.tmp.cleanup()

    def test_repo_universe_file(self):
        u = rv.load_universe(Path(sc.BASE) / rv.UNIVERSE_NAME)
        self.assertEqual(len(u), 100)                   # 101 行成分表去掉 GOOGL
        self.assertEqual(len(u), len(set(u)))
        self.assertIn("GOOG", u)
        self.assertNotIn("GOOGL", u)                    # 和 GOOG 预期逐字相同
        self.assertIn("BRK-B", u)                       # Yahoo 写法, 不是 BRK.B
        self.assertTrue(all(re.fullmatch(r"[A-Z]{1,5}(-[A-Z])?", s) for s in u), u)

    def test_load_universe_parsing(self):
        p = self.dir / "u.txt"
        p.write_text("# 注释 AAPL\nmsft, nvda  # 行尾注释\n\nNVDA\tBRK-B\n", encoding="utf-8")
        self.assertEqual(rv.load_universe(p), ["MSFT", "NVDA", "BRK-B"])
        self.assertEqual(rv.load_universe(self.dir / "missing.txt"), [])

    def _write(self, by, wanted=("JPM", "XOM", "KO"), crash=None, day="2026-10-14"):
        rv.write_status(self.status, day, list(wanted), by, crash=crash)

    def test_gap_is_flagged(self):
        ok = {"data": {"+1y": {}}}
        self._write({"JPM": ok, "XOM": {"error": "Yahoo 返回空表"}})
        st = json.loads(self.status.read_text(encoding="utf-8"))
        self.assertEqual((st["wanted"], st["got"]), (3, 1))
        w = rv.status_warning(self.status, date(2026, 10, 15))
        self.assertIn("扩展快照 (标普 100) 2026-10-14 只存到 1/3 只: "
                      "XOM (Yahoo 返回空表); KO (没取到)", w)
        self._write({s_: ok for s_ in ("JPM", "XOM", "KO")})
        self.assertIsNone(rv.status_warning(self.status, date(2026, 10, 15)))

    def test_stale_missing_and_corrupt(self):
        self._write({s_: {"data": {"+1y": {}}} for s_ in ("JPM", "XOM", "KO")},
                    day="2026-10-09")                    # 周五
        # 最长正常间隔是周五 → 周一假日后的周二 (4 天), 再留一天余量; 6 天没跑才报
        self.assertIsNone(rv.status_warning(self.status, date(2026, 10, 14)))
        self.assertIn("最近一次是 2026-10-09, 之后没跑",
                      rv.status_warning(self.status, date(2026, 10, 15)))
        self.assertIsNone(rv.status_warning(self.dir / "none.json", date(2026, 10, 15)))
        self.status.write_text("{oops", encoding="utf-8")
        self.assertIn("状态文件读不了", rv.status_warning(self.status, date(2026, 10, 15)))

    def test_public_fallback_counts_as_degraded(self):
        # PR #24 评审: 退回公开接口的行存了, 但缺 end 和 Normalized —— 不能算完整
        ok = {"data": {"+1y": {}}, "src": "raw"}
        yf = {"data": {"+1y": {}}, "src": "yf", "raw_error": "YFRateLimitError"}
        self._write({"JPM": yf, "XOM": ok, "KO": ok})
        st = json.loads(self.status.read_text(encoding="utf-8"))
        self.assertEqual((st["got"], st["degraded"]), (3, {"YFRateLimitError": ["JPM"]}))
        w = rv.status_warning(self.status, date(2026, 10, 15))
        self.assertIn("2026-10-14 1 只退回公开接口、缺财年结束日和 Normalized: "
                      "JPM (YFRateLimitError)", w)
        self.assertNotIn("只存到", w)
        self._write({"JPM": yf, "XOM": {"error": "Yahoo 返回空表"}, "KO": ok})
        w = rv.status_warning(self.status, date(2026, 10, 15))
        self.assertIn("只存到 2/3 只: XOM (Yahoo 返回空表)；1 只退回公开接口", w)

    def test_crash_and_long_lists(self):
        wanted = [f"S{i}" for i in range(9)]
        self._write({}, wanted=wanted, crash="RuntimeError: Too Many Requests")
        w = rv.status_warning(self.status, date(2026, 10, 14))
        self.assertIn("只存到 0/9 只: S0, S1, S2, S3, S4, S5 等 9 只 "
                      "(RuntimeError: Too Many Requests)", w)


@mock.patch.object(sc, "REPORT_HIDDEN", frozenset())  # 测段本身: 临时取消隐藏
class TestRevisionsMain(unittest.TestCase):
    """main() 的接线: 快照只在定时尾盘扫描写, --force/--tickers/开盘都不写;
    --no-revisions 整段不拉不出; 扩展快照池在报告和邮件之后取。"""

    UNIVERSE = ["SOFI", "QQQ", "JPM", "XOM"]    # SOFI 已在 watchlist, QQQ 是指数

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.reports, self.data = root / "reports", root / "data"
        self.asked = []
        self.report_first = None
        self.extra_boom = False
        self.xom_fails = False

        def fake_run(symbols, workers=4):
            self.asked.append(list(symbols))
            if "JPM" in symbols:            # 扩展快照那一轮
                self.report_first = any(self.reports.glob("*-close.md"))
                if self.extra_boom:
                    raise RuntimeError("Too Many Requests")
            return {"by_symbol": {
                s_: ({"error": "Yahoo 返回空表"} if s_ == "XOM" and self.xom_fails
                     else {"data": rv.parse(*_rev_frames()), "flag": None})
                for s_ in symbols}}

        cfg = {**sc.TICKER_DEFAULTS, "value_zone": [13.0, 16.0]}
        tickers = {"SOFI": cfg, "QQQ": {**sc.TICKER_DEFAULTS, "kind": "index"}}
        self.patches = [
            mock_attr(sc, "REPORTS", self.reports), mock_attr(sc, "DATA", self.data),
            mock_attr(sc, "IV_HISTORY", self.data / "iv_history.csv"),
            mock_attr(sc, "OPTFLOW_HISTORY", self.data / "optflow_history.csv"),
            mock_attr(sc, "load_config", lambda: (dict(sc.SETTINGS_DEFAULTS), dict(tickers))),
            mock_attr(sc, "fetch_regime", lambda s: dict(TestRenderOpenZoneAlert.REGIME)),
            mock_attr(sc, "batch_history", lambda syms: {s_: None for s_ in syms}),
            mock_attr(sc, "market_is_live", lambda: True),
            mock_attr(sc, "next_earnings", lambda tk: None),
            mock_attr(sc, "load_state", lambda: {}),
            mock_attr(sc, "save_state", lambda st: None),
            mock_attr(sc, "append_journal", lambda rows, path=None: 0),
            mock_attr(sc.revisions, "run", fake_run),
            mock_attr(sc.revisions, "load_universe", lambda path: list(self.UNIVERSE))]
        for p_ in self.patches:
            p_.__enter__()

    def tearDown(self):
        for p_ in reversed(self.patches):
            p_.__exit__()
        self.tmp.cleanup()

    def _main(self, *argv):
        import contextlib
        with mock_attr(sys, "argv", ["scanner.py", "--no-insider", "--no-8k", "--no-options",
                                     "--no-shortside", *argv]), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            return sc.main()

    def _snap(self):
        return self.data / rv.SNAPSHOT_NAME

    def _report(self, name):
        return (self.reports / name).read_text(encoding="utf-8")

    def _today(self):
        return datetime.now(sc.ET).strftime("%Y-%m-%d")

    def test_force_close_reports_but_never_snapshots(self):
        self.assertEqual(self._main("--mode", "close", "--force"), 0)
        self.assertFalse(self._snap().exists())
        self.assertEqual(self.asked, [["SOFI"]])
        text = self._report(f"{self._today()}-close-manual.md")
        self.assertIn("## 分析师预期修正", text)
        self.assertIn("- **SOFI** 下财年 32 家: 30天 ↑2/↓15", text)

    def test_tickers_subset_never_snapshots(self):
        self.assertEqual(self._main("--mode", "close", "--tickers", "SOFI"), 0)
        self.assertFalse(self._snap().exists())
        self.assertEqual(self.asked, [["SOFI"]])     # 扩展池也不取

    def _rows(self):
        import csv
        with self._snap().open(newline="", encoding="utf-8") as f:
            return [(r["date"], r["symbol"]) for r in csv.DictReader(f)]

    def _status(self):
        return json.loads((self.data / rv.STATUS_NAME).read_text(encoding="utf-8"))

    def test_scheduled_close_snapshots_watchlist_then_universe(self):
        self.assertEqual(self._main("--mode", "close"), 0)
        # watchlist 个股先取 (报告要用), 扩展池只取 watchlist 之外的个股, 指数不取
        self.assertEqual(self.asked, [["SOFI"], ["JPM", "XOM"]])
        self.assertTrue(self.report_first)          # 扩展池在报告写盘之后
        self.assertEqual(self._rows(), [(self._today(), s_) for s_ in ("SOFI", "JPM", "XOM")])
        self.assertEqual((self._status()["wanted"], self._status()["got"]), (2, 2))
        text = self._report(f"{self._today()}-close.md")
        self.assertIn("## 分析师预期修正", text)
        self.assertNotIn("JPM", text)               # 扩展池不进报告

    def test_universe_runs_even_if_email_fails(self):
        def boom(path, subject):
            raise RuntimeError("smtp down")
        with mock_attr(sc, "send_email_report", boom), \
                mock_attr(sc, "resend_pending_reports", lambda d, t: None):
            self.assertEqual(self._main("--mode", "close", "--email"), 1)
        self.assertEqual(self._rows()[1:], [(self._today(), "JPM"), (self._today(), "XOM")])

    def test_universe_gap_shows_in_next_report(self):
        self.xom_fails = True
        self.assertEqual(self._main("--mode", "close"), 0)
        self.assertEqual((self._status()["wanted"], self._status()["got"]), (2, 1))
        self.assertEqual(self._main("--mode", "open", "--force"), 0)
        self.assertIn(f"⚠️ 扩展快照 (标普 100) {self._today()} 只存到 1/2 只: "
                      "XOM (Yahoo 返回空表)", self._report(f"{self._today()}-open-manual.md"))

    def test_universe_crash_is_recorded_not_raised(self):
        self.extra_boom = True
        self.assertEqual(self._main("--mode", "close"), 0)
        self.assertEqual(self._rows(), [(self._today(), "SOFI")])
        st = self._status()
        self.assertEqual((st["wanted"], st["got"]), (2, 0))
        self.assertEqual(st["failed"], {"RuntimeError: Too Many Requests": ["JPM", "XOM"]})

    def test_scheduled_open_shows_but_never_snapshots(self):
        self.assertEqual(self._main("--mode", "open"), 0)
        self.assertFalse(self._snap().exists())
        self.assertEqual(self.asked, [["SOFI"]])
        self.assertIn("## 分析师预期修正", self._report(f"{self._today()}-open.md"))

    def test_no_revisions_flag(self):
        self.assertEqual(self._main("--mode", "close", "--no-revisions"), 0)
        self.assertEqual(self.asked, [])
        self.assertFalse(self._snap().exists())
        self.assertNotIn("分析师", self._report(f"{self._today()}-close.md"))



# ---------------------------------------------------------------------------
# BTC 财库 mNAV (mnav.py, 2026-10-17) — 只做提示, 不进门控
# ---------------------------------------------------------------------------

import mnav as mn  # noqa: E402

_MN_TODAY = date(2026, 10, 16)


def _mn_cfg(**over):
    raw = {"debt_b": 6.714, "pref_b": 13.748, "usd_b": 5.518,
           "claims_asof": "2026-10-16", **over}
    return mn.validate_config({"MSTR": raw}, _MN_TODAY)["MSTR"]


def _st_hist(n=70, start="2026-08-08", px=None, btc=None, holdings=848_250.0,
             sb=422_198_735.0, sd=451_796_592.0):
    """StrategyTracker historicalData 的样子: 日历天 (含周末), 两个 mNAV 列由输入算出。
    默认 70 个日历日止于 _MN_TODAY (2026-10-16), 股价 = 让稀释 mNAV 恒为 0.95 的常数。"""
    dates = pd.date_range(start, periods=n, freq="D")
    btc = list(btc) if btc is not None else [80_000.0] * n
    if px is None:
        px = [0.95 * holdings * b / sd for b in btc]
    px = list(px)
    return {"dates": [d.strftime("%Y-%m-%d") for d in dates],
            "stock_prices": px, "btc_prices": btc, "btc_balance": [holdings] * n,
            "total_outstanding_shares": [sb] * n, "diluted_shares_outstanding": [sd] * n,
            "nav_premium_basic": [p * sb / (holdings * b) for p, b in zip(px, btc)],
            "nav_premium_diluted": [p * sd / (holdings * b) for p, b in zip(px, btc)]}


def _mn_px(m, hist, i=-1):
    """让稀释 mNAV = m 的股价 (按 hist 第 i 行的持币/股本/BTC)。"""
    return m * hist["btc_balance"][i] * hist["btc_prices"][i] / hist["diluted_shares_outstanding"][i]


class TestMnavConfig(unittest.TestCase):
    def test_minimal_config_normalizes(self):
        c = mn.validate_config({"mstr": {"debt_b": 6.7, "pref_b": 13.7, "usd_b": 5.5,
                                         "claims_asof": date(2026, 10, 16)}}, _MN_TODAY)
        self.assertEqual(list(c), ["MSTR"])
        self.assertEqual(c["MSTR"]["st_ticker"], "MSTR")
        self.assertEqual(c["MSTR"]["claims_asof"], "2026-10-16")
        self.assertEqual(c["MSTR"]["trap"], [0.8, 0.9])
        self.assertEqual(c["MSTR"]["t1_ev"], 0.97)

    def test_empty_is_empty(self):
        self.assertEqual(mn.validate_config(None, _MN_TODAY), {})
        self.assertEqual(mn.validate_config({}, _MN_TODAY), {})

    def test_rejects_bad_entries(self):
        bad = [
            ({"MSTR": {"debt_b": 1, "pref_b": 1, "claims_asof": "2026-10-16", "dept_b": 2}}, "未知键"),
            ({"MSTR": {"debt_b": 1, "pref_b": 1}}, "claims_asof"),
            ({"MSTR": {"debt_b": 1, "pref_b": 1, "claims_asof": "2027-01-01"}}, "在未来"),
            ({"MSTR": {"debt_b": -1, "pref_b": 1, "claims_asof": "2026-10-16"}}, "非负数"),
            ({"MSTR": {"debt_b": "6.7", "pref_b": 1, "claims_asof": "2026-10-16"}}, "非负数"),
            ({"MSTR": {"debt_b": 1, "pref_b": 1, "claims_asof": "2026-10-16", "t2_dil": 0.9}}, "顺序"),
            ({"MSTR": {"debt_b": 1, "pref_b": 1, "claims_asof": "2026-10-16", "trap": [0.9, 0.8]}}, "trap"),
            ({"MSTR": {"debt_b": 1, "pref_b": 1, "claims_asof": "2026-10-16", "break_lookback": 2.5}}, "正整数"),
            ({"MSTR": 6.7}, "一张表"),
            ({"MSTR": {"debt_b": 1, "pref_b": 1, "claims_asof": "2026-10-16"},
              "mstr": {"debt_b": 1, "pref_b": 1, "claims_asof": "2026-10-16"}}, "重复"),
        ]
        for raw, why in bad:
            with self.assertRaises(ValueError, msg=why) as cm:
                mn.validate_config(raw, _MN_TODAY)
            self.assertIn(why, str(cm.exception))


class TestMnavMath(unittest.TestCase):
    H, SB, SD, BTC = 848_250.0, 422_198_735.0, 451_796_592.0, 81_500.0

    def test_bucket_edges(self):
        self.assertEqual(mn.bucket(0.69), "<0.7")
        self.assertEqual(mn.bucket(0.7), "0.7-0.8")
        self.assertEqual(mn.bucket(0.8), "0.8-0.9")
        self.assertEqual(mn.bucket(0.899), "0.8-0.9")
        self.assertEqual(mn.bucket(0.95), "0.9-1.0")
        self.assertEqual(mn.bucket(1.0), "1.0-1.2")
        self.assertEqual(mn.bucket(5.0), "≥1.2")
        self.assertEqual(set(mn.BUCKET_NOTE), {lab for _, lab in mn.BUCKET_EDGES})

    def test_round_trips(self):
        px = 136.83
        m = mn.mnav(px, self.SD, self.H, self.BTC)
        self.assertAlmostEqual(mn.price_at(m, self.H, self.SD, self.BTC), px, places=9)
        claims = 6.714 + 13.748 - 5.518
        p = mn.parity_price(self.H, self.BTC, claims, self.SB)
        self.assertAlmostEqual(mn.ev_mnav(p, self.SB, claims, self.H, self.BTC), 1.0, places=9)
        p97 = mn.parity_price(self.H, self.BTC, claims, self.SB, 0.97)
        self.assertAlmostEqual(mn.ev_mnav(p97, self.SB, claims, self.H, self.BTC), 0.97, places=9)
        # 2026-10-16 实测: 平价 $128.3, 稀释 0.894
        self.assertAlmostEqual(p, 128.3, delta=0.2)
        self.assertAlmostEqual(m, 0.894, delta=0.001)

    def test_ladder_takes_lower_of_ev_and_diluted(self):
        cfg = _mn_cfg()
        claims = cfg["debt_b"] + cfg["pref_b"] - cfg["usd_b"]
        lad = mn.ladder(self.H, self.SB, self.SD, self.BTC, claims, cfg)
        for i in range(3):
            self.assertAlmostEqual(lad["t1"][i], min(lad["t1_ev_px"][i], lad["t1_dil_px"][i]))
            self.assertEqual(lad["t1_bind"][i], "EV" if lad["t1_ev_px"][i] <= lad["t1_dil_px"][i] else "稀释")
        # 今天稀释线更低 ($122 vs EV 0.97 $123); BTC 跌 20% 后 EV 线更低 (净债权是固定美元)
        self.assertEqual(lad["t1_bind"][0], "稀释")
        self.assertEqual(lad["t1_bind"][2], "EV")
        self.assertAlmostEqual(lad["t1"][0], 122.4, delta=0.3)
        self.assertTrue(lad["t1"][0] > lad["t1"][1] > lad["t1"][2])
        self.assertTrue(lad["t1"][0] > lad["t2"][0] > lad["t3"][0])

    def test_ladder_monotonic_when_ev_line_is_deep(self):
        # 2026-12-08 实测: 净债权占 BTC 市值 35%, EV 0.97 线 $58 低过稀释 0.7 线 $61 —
        # T2 不能高于 T1 (否则先触发 T2), 压到 T1; T3 $55 本来就更低, 不动
        h, sb, sd, btc = 853_000.0, 434.6e6, 463.2e6, 47_712.0
        cfg = _mn_cfg()
        lad = mn.ladder(h, sb, sd, btc, 14.43, cfg)
        self.assertEqual(lad["t1_bind"][0], "EV")
        self.assertAlmostEqual(lad["t1"][0], 57.6, delta=0.3)
        self.assertAlmostEqual(lad["t2_dil_px"][0], 61.5, delta=0.3)
        self.assertAlmostEqual(lad["t2"][0], lad["t1"][0])
        self.assertAlmostEqual(lad["t3"][0], lad["t3_dil_px"][0])
        for i in range(3):
            self.assertTrue(lad["t1"][i] >= lad["t2"][i] >= lad["t3"][i])
        self.assertIn("已压低", mn._capped(lad, "t2"))
        self.assertEqual(mn._capped(lad, "t3"), "")

    def test_episodes_merge_small_gaps(self):
        idx = pd.bdate_range("2026-01-05", periods=30)
        vals = [False] * 30
        for i in (3, 4, 5, 9, 10, 20):       # 3-5 与 9-10 隔 3 个交易日 → 同一段; 20 单独
            vals[i] = True
        runs = mn.episodes(pd.Series(vals, index=idx))
        self.assertEqual([(n) for _, _, n in runs], [5, 1])
        self.assertEqual(runs[0][0], idx[3].date())
        self.assertEqual(runs[0][1], idx[10].date())
        self.assertEqual(mn.episodes(pd.Series([False] * 5, index=idx[:5])), [])

    def test_threshold_stats(self):
        idx = pd.bdate_range("2026-01-05", periods=10)
        s = pd.Series([1.1, 0.95, 0.85, 0.75, 0.65, 0.55, 0.85, 0.95, 1.05, 0.79], index=idx)
        st = mn.threshold_stats(s)
        self.assertEqual((st[0.8]["days"], st[0.8]["episodes"]), (4, 1))   # 3-5 与 9 隔 3 行 → 同段
        self.assertEqual((st[0.6]["days"], st[0.6]["episodes"]), (1, 1))
        self.assertEqual(st[1.0]["days"], 8)

    def test_first_break_and_recross(self):
        idx = pd.bdate_range("2026-01-05", periods=30)
        s = pd.Series([0.95] * 29 + [0.88], index=idx)
        self.assertTrue(mn.first_break_below(s, 0.9, 20))
        self.assertFalse(mn.first_break_below(s, 0.8, 20))
        s2 = s.copy(); s2.iloc[-5] = 0.89                # 5 天前已经破过 → 不是首次
        self.assertFalse(mn.first_break_below(s2, 0.9, 20))
        self.assertFalse(mn.first_break_below(s.iloc[-10:], 0.9, 20))   # 样本不足
        r = pd.Series([0.95] * 20 + [0.78] * 5 + [0.81], index=idx[:26])
        self.assertTrue(mn.recross_above(r, 0.8, 5))
        self.assertFalse(mn.recross_above(r, 0.9, 5))
        r2 = pd.Series([0.95] * 20 + [0.78] * 4 + [0.81, 0.82], index=idx[:26])
        self.assertFalse(mn.recross_above(r2, 0.8, 5))   # 前一天已经在上方

    def test_btc_trend_and_dilution(self):
        s = pd.Series(np.linspace(70_000, 80_000, 60))
        tr = mn.btc_trend(s)
        self.assertTrue(tr["above20"] and tr["above50"])
        self.assertAlmostEqual(tr["px"], 80_000)
        self.assertIsNone(mn.btc_trend(s.iloc[-10:])["sma20"])
        h = _st_hist(n=80)
        h["diluted_shares_outstanding"] = [400e6] * 70 + [440e6] * 10
        df = mn.trading_rows(mn.frame(h))
        self.assertAlmostEqual(mn.dilution_pct(df, 20), (400 / 440 - 1) * 100, places=6)
        self.assertIsNone(mn.dilution_pct(df, 500))
        self.assertEqual(mn.last_change_date(mn.frame(h).diluted_shares_outstanding),
                         pd.Timestamp(h["dates"][70]).date())


class TestMnavFrame(unittest.TestCase):
    def test_frame_drops_pre_adoption_and_bad_rows(self):
        h = _st_hist(n=10)
        h["btc_balance"][0] = 0.0
        h["total_outstanding_shares"][1] = None
        df = mn.frame(h)
        self.assertEqual(len(df), 8)
        self.assertEqual(df.index[0], pd.Timestamp(h["dates"][2]))
        h2 = _st_hist(n=10); h2["btc_prices"] = h2["btc_prices"][:-1]
        with self.assertRaises(ValueError):
            mn.frame(h2)

    def test_trading_rows_drop_weekends_and_holidays(self):
        h = _st_hist(n=14, start="2026-09-01")      # 周二起两周, 含 9/7 劳动节
        df = mn.frame(h)
        td = mn.trading_rows(df, sc.NYSE_HOLIDAYS)
        self.assertEqual(len(td), 9)
        self.assertNotIn(pd.Timestamp("2026-09-07"), td.index)
        self.assertTrue(all(d.weekday() < 5 for d in td.index))


class TestMnavPastHolidays(unittest.TestCase):
    def test_past_holidays_are_weekdays_before_scanner_table(self):
        self.assertTrue(all(d.weekday() < 5 for d in mn.PAST_HOLIDAYS))
        self.assertTrue(all(d < min(sc.NYSE_HOLIDAYS) for d in mn.PAST_HOLIDAYS))
        self.assertIn(date(2025, 1, 9), mn.PAST_HOLIDAYS)        # Carter 国丧日
        h = _st_hist(n=14, start="2025-01-06")
        td = mn.trading_rows(mn.frame(h))                        # 不传 2026 表也剔 2025 的
        self.assertNotIn(pd.Timestamp("2025-01-09"), td.index)
        self.assertEqual(len(td), 9)                             # 10 个工作日 − 1/9


class _FakeST:
    """data.strategytracker.com 的两个文件: latest.json 与全量文件。"""

    def __init__(self, hist, version="20261016T200000Z", extra_company=True):
        self.version, self.calls = version, []
        full = {"timestamp": "2026-10-16T20:00:00+00:00",
                "companies": {"MSTR": {"historicalData": {**hist, "use_ev": [False] * len(hist["dates"])},
                                       "processedMetrics": {"stockPriceDate": hist["dates"][-1],
                                                            "companyName": "Strategy", "junk": 1}}}}
        if extra_company:
            full["companies"]["3350.T"] = {"historicalData": hist}
        self.full = json.dumps(full).encode()

    def __call__(self, url):
        self.calls.append(url)
        if url.endswith("latest.json"):
            return json.dumps({"version": self.version,
                               "files": {"full": f"all.v{self.version}.json"}}).encode()
        return self.full


class TestMnavFetch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self.tmp.name) / "data" / mn.CACHE_NAME
        self.hist = _st_hist(n=30)

    def tearDown(self):
        self.tmp.cleanup()

    def test_cache_by_version_and_subset_only(self):
        st = _FakeST(self.hist)
        d1 = mn.fetch_companies(["MSTR"], self.cache, get=st)
        self.assertFalse(d1["from_cache"])
        self.assertEqual(len(st.calls), 2)
        cached = json.loads(self.cache.read_text(encoding="utf-8"))
        self.assertEqual(list(cached["companies"]), ["MSTR"])          # 别的公司不存
        self.assertEqual(set(cached["companies"]["MSTR"]["historicalData"]), set(mn.HIST_COLS))
        self.assertNotIn("junk", cached["companies"]["MSTR"])
        d2 = mn.fetch_companies(["MSTR"], self.cache, get=st)
        self.assertTrue(d2["from_cache"])
        self.assertEqual(len(st.calls), 3)                              # 只多了 latest.json
        st.version = "20261017T060000Z"
        d3 = mn.fetch_companies(["MSTR"], self.cache, get=st)
        self.assertFalse(d3["from_cache"])
        self.assertEqual(d3["version"], st.version)

    def test_failure_falls_back_to_cache_with_warning(self):
        mn.fetch_companies(["MSTR"], self.cache, get=_FakeST(self.hist))

        def boom(url):
            raise OSError("timed out")
        d = mn.fetch_companies(["MSTR"], self.cache, get=boom)
        self.assertTrue(d["from_cache"])
        self.assertEqual(len(d["warnings"]), 1)
        self.assertIn("timed out", d["warnings"][0])
        self.assertIn("缓存", d["warnings"][0])

    def test_failure_without_cache_raises(self):
        def boom(url):
            raise OSError("timed out")
        with self.assertRaises(RuntimeError):
            mn.fetch_companies(["MSTR"], self.cache, get=boom)
        # 网站没有这家公司也算取数失败 (不能静默少一家)
        with self.assertRaises(RuntimeError) as cm:
            mn.fetch_companies(["MSTR", "NOPE"], self.cache, get=_FakeST(self.hist))
        self.assertIn("NOPE", str(cm.exception))


class TestMnavAssess(unittest.TestCase):
    def _assess(self, hist, today=None, **kw):
        return mn.assess(mn.frame(hist), kw.pop("cfg", _mn_cfg()), today=today or _MN_TODAY,
                         holidays=sc.NYSE_HOLIDAYS, **kw)

    def test_first_break_of_trap_today(self):
        h = _st_hist()                                   # 0.95 一路
        a = self._assess(h, live_px=_mn_px(0.88, h))
        self.assertAlmostEqual(a["m_dil"], 0.88, places=6)
        self.assertEqual(a["px_src"], "live")
        self.assertEqual(a["bucket"], "0.8-0.9")
        self.assertTrue(a["flags"]["trap"])
        self.assertTrue(a["flags"]["break_trap"])
        self.assertFalse(a["flags"]["break_t1"])
        self.assertIsNone(a["flags"]["tier"])
        self.assertEqual(a["asof"], h["dates"][-1])
        self.assertAlmostEqual(a["claims_pct"], 14.944e9 / (848_250 * 80_000) * 100, places=3)
        self.assertEqual(a["warnings"], [])

    def test_break_is_not_first_when_already_below(self):
        h = _st_hist()
        px = list(h["stock_prices"])
        px[-6:] = [_mn_px(0.88, h)] * 6                     # 上周就破了
        a = self._assess(_st_hist(px=px))
        self.assertTrue(a["flags"]["trap"])
        self.assertFalse(a["flags"]["break_trap"])

    def test_tiers_and_take_profit_and_recross(self):
        h = _st_hist()
        a = self._assess(h, live_px=_mn_px(0.69, h))
        self.assertEqual(a["flags"]["tier"], "T2")
        self.assertTrue(a["flags"]["break_t1"])            # 直接从 0.95 跌到 0.69: 也是首次破 0.8
        a = self._assess(h, live_px=_mn_px(0.62, h))
        self.assertEqual(a["flags"]["tier"], "T3")
        # 止盈提醒要有"近期到过 T1 线"的前提: 一直 0.95 的历史里涨到 0.92 不提醒 (溢价年份天天提醒没意义)
        a = self._assess(h, live_px=_mn_px(0.92, h))
        self.assertFalse(a["flags"]["take_profit"])
        self.assertIsNone(a["flags"]["tier"])
        dip = list(h["stock_prices"])
        dip[-30:-25] = [_mn_px(0.75, h)] * 5                # 一个月前到过 0.75
        hd = _st_hist(px=dip)
        self.assertTrue(self._assess(hd, live_px=_mn_px(0.92, hd))["flags"]["take_profit"])
        self.assertTrue(self._assess(hd, live_px=_mn_px(0.97, hd))["flags"]["take_profit"])  # 跳过带也提醒
        self.assertFalse(self._assess(hd, live_px=_mn_px(0.85, hd))["flags"]["take_profit"])
        h120 = _st_hist(n=120, start="2026-06-19")          # 120 个日历日 ≈ 85 个交易日, 仍止于 10/16
        old = list(h120["stock_prices"])
        old[:5] = [_mn_px(0.75, h120)] * 5                  # 四个月前到过 (>60 个交易日) → 不提醒
        ho = _st_hist(n=120, start="2026-06-19", px=old)
        self.assertFalse(self._assess(ho, live_px=_mn_px(0.92, ho))["flags"]["take_profit"])
        px = list(h["stock_prices"])
        px[-8:] = [_mn_px(0.75, h)] * 8                     # 含周末共 8 个日历日 ≥5 个交易日在 0.8 下
        h2 = _st_hist(px=px)
        a = self._assess(h2, live_px=_mn_px(0.81, h2))
        self.assertTrue(a["flags"]["recross_t1"])
        self.assertFalse(a["flags"]["break_t1"])

    def test_weekend_dips_do_not_count(self):
        # 只有周末行 (股价沿用周五、BTC 周末涨) 低于 0.8 → 交易日统计里一天都没有
        h = _st_hist(n=26, start="2026-09-14")       # 止于周五 10/9
        btc = list(h["btc_prices"])
        for i, d in enumerate(pd.to_datetime(h["dates"])):
            if d.weekday() >= 5:
                btc[i] = 80_000 * 0.95 / 0.75              # 周末 BTC 大涨 → 网站 mNAV 0.75
        h = _st_hist(n=26, start="2026-09-14", px=h["stock_prices"], btc=btc)
        a = self._assess(h, today=date(2026, 10, 9))
        self.assertEqual(a["stats"][0.8]["days"], 0)
        self.assertAlmostEqual(mn.frame(h).nav_premium_diluted.min(), 0.75, places=9)

    def test_staleness_warnings(self):
        h = _st_hist()
        a = self._assess(h, cfg=_mn_cfg(claims_asof="2026-08-01"))
        self.assertEqual(len(a["warnings"]), 1)
        self.assertIn("76 天没更新", a["warnings"][0])
        a = self._assess(h, today=date(2026, 10, 23))      # 网站落后 7 天
        self.assertTrue(any("落后 7 天" in w for w in a["warnings"]))

    def test_run_wraps_fetch_and_per_symbol_errors(self):
        tmp = tempfile.TemporaryDirectory()
        cache = Path(tmp.name) / mn.CACHE_NAME
        cfgs = {"MSTR": _mn_cfg(), "MTPLF": _mn_cfg(st_ticker="3350.T")}
        meta = mn.run(cfgs, cache_path=cache, today=_MN_TODAY, get=_FakeST(_st_hist()))
        self.assertEqual(meta["cfgs"], cfgs)
        self.assertNotIn("error", meta["by_symbol"]["MSTR"])
        self.assertNotIn("error", meta["by_symbol"]["MTPLF"])
        self.assertEqual(meta["by_symbol"]["MSTR"]["st_version"], "20261016T200000Z")

        def boom(url):
            raise OSError("timed out")
        cache.unlink()
        meta = mn.run(cfgs, cache_path=cache, today=_MN_TODAY, get=boom)
        self.assertIn("无缓存", meta["by_symbol"]["MSTR"]["error"])
        self.assertIn("无缓存", meta["by_symbol"]["MTPLF"]["error"])
        tmp.cleanup()


class TestMnavReport(unittest.TestCase):
    def _meta(self, m=0.88, dip=False, **cfg_over):
        h = _st_hist()
        if dip:                                              # 一个月前到过 0.75 (止盈提醒的前提)
            px = list(h["stock_prices"]); px[-30:-25] = [_mn_px(0.75, h)] * 5
            h = _st_hist(px=px)
        cfg = _mn_cfg(**cfg_over)
        a = mn.assess(mn.frame(h), cfg, today=_MN_TODAY, live_px=_mn_px(m, h))
        a["st_version"] = "v1"
        return {"by_symbol": {"MSTR": a}, "cfgs": {"MSTR": cfg}, "version": "v1",
                "timestamp": "2026-10-16T20:00:00+00:00", "warnings": [], "from_cache": False}

    def test_none_renders_nothing(self):
        self.assertEqual(mn.report_block(None), [])
        self.assertEqual(mn.report_block({"by_symbol": {}, "cfgs": {}}), [])

    def test_block_contents(self):
        text = "\n".join(mn.report_block(self._meta()))
        self.assertIn("## BTC 财库 mNAV (StrategyTracker)", text)
        self.assertIn("稀释 mNAV **0.880**", text)
        self.assertIn("历史最坏的桶, 不入场", text)
        self.assertIn("⚠️ 今天首次收盘跌破 0.9", text)
        self.assertIn("T1 $", text)
        self.assertIn("止盈 0.9–0.95", text)
        self.assertIn("数据 StrategyTracker 2026-10-16T20:00Z", text)
        self.assertNotIn("(缓存)", text)
        self.assertNotIn("右侧", text)

    def test_block_flags_and_warnings(self):
        meta = self._meta(0.69, claims_asof="2026-08-01")
        meta["warnings"] = ["StrategyTracker 取数失败 (OSError: timed out), 用的是 x 的缓存"]
        meta["from_cache"] = True
        text = "\n".join(mn.report_block(meta))
        self.assertIn("🟢 现价已在 T2 档内", text)
        text97 = "\n".join(mn.report_block(self._meta(0.97, dip=True)))
        self.assertIn("🔔 已高于止盈带上沿 0.95", text97)
        self.assertIn("🔔 在止盈带 0.9–0.95 内", "\n".join(mn.report_block(self._meta(0.92, dip=True))))
        self.assertNotIn("🔔", "\n".join(mn.report_block(self._meta(0.92))))
        self.assertIn("天没更新", text)
        self.assertIn("取数失败", text)
        self.assertIn("(缓存)", text)
        meta = self._meta()
        meta["by_symbol"]["MSTR"] = {"error": "RuntimeError: x"}
        text = "\n".join(mn.report_block(meta))
        self.assertIn("⚠️ **MSTR** mNAV 取不到: RuntimeError: x", text)

    def test_history_rows_and_append(self):
        meta = self._meta()
        rows = mn.history_rows(meta, "2026-10-16")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["flags"], "trap,break_trap")
        self.assertEqual(rows[0]["px_src"], "live")
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "data" / mn.HISTORY_NAME
            self.assertEqual(mn.append_history(rows, p), 1)
            self.assertEqual(mn.append_history(rows, p), 0)         # 同一天不重复
            rows2 = mn.history_rows(meta, "2026-10-19")
            self.assertEqual(mn.append_history(rows2, p), 1)
            with p.open(newline="", encoding="utf-8") as f:
                got = list(__import__("csv").DictReader(f))
            self.assertEqual([r["date"] for r in got], ["2026-10-16", "2026-10-19"])
            self.assertEqual(list(got[0]), list(mn.HISTORY_FIELDS))
            # 表头变了 (旧文件少列) → 重写, 旧行保留
            p.write_text("date,symbol,px\n2026-10-01,MSTR,100\n", encoding="utf-8")
            self.assertEqual(mn.append_history(rows, p), 1)
            with p.open(newline="", encoding="utf-8") as f:
                got = list(__import__("csv").DictReader(f))
            self.assertEqual([r["date"] for r in got], ["2026-10-01", "2026-10-16"])
            self.assertEqual(got[0]["m_dil"], "")


class TestMnavScanner(unittest.TestCase):
    """接线: [mnav.*] 随 settings 走; attach 降级; 两份报告都有这一段; --no-mnav;
    历史只在定时尾盘扫描写。"""

    TOML = ("[tickers.QQQ]\nkind = \"index\"\n"
            "[mnav.MSTR]\ndebt_b = 6.714\npref_b = 13.748\nusd_b = 5.518\n"
            "claims_asof = \"2026-10-16\"\n")

    def _load(self, text):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "watchlist.toml"
            p.write_text(text, encoding="utf-8")
            return sc.load_config(p)

    def test_load_config_accepts_mnav_table(self):
        s, t = self._load(self.TOML)
        self.assertEqual(list(s["mnav"]), ["MSTR"])
        self.assertEqual(s["mnav"]["MSTR"]["st_ticker"], "MSTR")
        s, t = self._load("[tickers.QQQ]\nkind = \"index\"\n")
        self.assertNotIn("mnav", s)
        with self.assertRaises(ValueError) as cm:
            self._load("[mnav.MSTR]\ndebt_b = 1\npref_b = 1\n[tickers.QQQ]\n")
        self.assertIn("claims_asof", str(cm.exception))
        with self.assertRaises(ValueError) as cm:
            self._load("[mnavs.MSTR]\ndebt_b = 1\n[tickers.QQQ]\n")
        self.assertIn("[mnav.*]", str(cm.exception))

    def test_repo_config_has_mstr(self):
        s, _ = sc.load_config()
        self.assertIn("MSTR", s.get("mnav", {}))

    def _results(self, mstr_asof=_MN_TODAY.isoformat()):
        mk = TestRenderOpenZoneAlert._r
        rs = [mk(TestRenderOpenZoneAlert(), s_, 18.0, None) for s_ in ("SOFI", "QQQ")]
        rs.append(mk(TestRenderOpenZoneAlert(), "MSTR", 120.0, None))
        rs[-1]["tech"]["as_of"] = mstr_asof
        return rs

    def test_attach_passes_live_close_and_degrades(self):
        self.assertIsNone(sc.attach_mnav(dict(sc.SETTINGS_DEFAULTS), self._results(), _MN_TODAY))
        settings = {**sc.SETTINGS_DEFAULTS, "mnav": {"MSTR": _mn_cfg()}}
        seen = {}

        def fake_run(cfgs, **kw):
            seen.update(kw)
            return {"by_symbol": {"MSTR": {"error": "x"}}, "cfgs": cfgs, "warnings": []}
        with mock_attr(sc.mnav, "run", fake_run):
            meta = sc.attach_mnav(settings, self._results(), _MN_TODAY)
        self.assertEqual(seen["live_px"], {"MSTR": 120.0})
        self.assertEqual(seen["today"], _MN_TODAY)
        self.assertIs(seen["holidays"], sc.NYSE_HOLIDAYS)
        self.assertEqual(seen["cache_path"].name, mn.CACHE_NAME)
        self.assertEqual(meta["cfgs"], settings["mnav"])
        rs = self._results()
        rs[2]["stale_data"] = "x"                           # 陈旧日线不当 live 价
        with mock_attr(sc.mnav, "run", fake_run):
            sc.attach_mnav(settings, rs, _MN_TODAY)
        self.assertEqual(seen["live_px"], {})
        # 开盘 / --no-options 扫描不跑日线陈旧检查 (stale_data 不置): 日线最后一根不是今天
        # 也不能当今天的价 (PR #28 评审在 attach_btcratio 上指出的同一个问题)
        seen.clear()
        with mock_attr(sc.mnav, "run", fake_run):
            sc.attach_mnav(settings, self._results(mstr_asof="2026-10-15"), _MN_TODAY)
        self.assertEqual(seen["live_px"], {})

        def boom(*a, **k):
            raise KeyError("companies")
        with mock_attr(sc.mnav, "run", boom):
            meta = sc.attach_mnav(settings, self._results(), _MN_TODAY)
        self.assertIn("mNAV 模块异常", meta["by_symbol"]["MSTR"]["error"])
        text = "\n".join(sc.mnav_block(meta))
        self.assertIn("mNAV 取不到", text)

    def test_render_both_reports(self):
        h = _st_hist()
        cfg = _mn_cfg()
        a = mn.assess(mn.frame(h), cfg, today=_MN_TODAY, live_px=_mn_px(0.75, h))
        meta = {"by_symbol": {"MSTR": a}, "cfgs": {"MSTR": cfg}, "warnings": [],
                "timestamp": "2026-10-16T20:00:00+00:00", "from_cache": False}
        rs = self._results()[:2]
        now = datetime(2026, 10, 16, 9, 45, tzinfo=sc.ET)
        text = sc.render_open(rs, dict(TestRenderOpenZoneAlert.REGIME), now,
                              sc.SETTINGS_DEFAULTS, None, None, meta)
        self.assertIn("## BTC 财库 mNAV", text)
        self.assertIn("无异动", text)                        # 不进异动列表
        self.assertLess(text.index("## BTC 财库 mNAV"), text.index("\n---"))
        text = sc.render_open(rs, dict(TestRenderOpenZoneAlert.REGIME), now, sc.SETTINGS_DEFAULTS)
        self.assertNotIn("mNAV", text)
        for r in rs:
            r.update({"tech": None, "state": "NO_DATA", "csp": None, "leap": None,
                      "iv30": None, "spread": None, "ladder": None, "error": None})
        now = datetime(2026, 10, 16, 15, 45, tzinfo=sc.ET)
        text = sc.render_close(rs, dict(TestRenderOpenZoneAlert.REGIME), pd.DataFrame(), now,
                               None, None, meta)
        self.assertIn("## BTC 财库 mNAV", text)
        self.assertIn("🟢 现价已在 T1 档内", text)
        text = sc.render_close(rs, dict(TestRenderOpenZoneAlert.REGIME), pd.DataFrame(), now)
        self.assertNotIn("mNAV", text)


class TestMnavMain(unittest.TestCase):
    """main(): --no-mnav 不拉不出; 历史只有定时尾盘扫描写 (--force 不写, 开盘不写)。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.reports, self.data = root / "reports", root / "data"
        self.calls = []
        h = _st_hist()
        cfg = _mn_cfg()
        a = mn.assess(mn.frame(h), cfg, today=_MN_TODAY, live_px=_mn_px(0.88, h))
        a["st_version"] = "v1"
        self.meta = {"by_symbol": {"MSTR": a}, "cfgs": {"MSTR": cfg}, "warnings": [],
                     "timestamp": "2026-10-16T20:00:00+00:00", "from_cache": False, "version": "v1"}

        def fake_run(cfgs, **kw):
            self.calls.append(kw)
            return dict(self.meta)
        settings = {**sc.SETTINGS_DEFAULTS, "mnav": {"MSTR": cfg}}
        tickers = {"QQQ": {**sc.TICKER_DEFAULTS, "kind": "index"}}
        self.patches = [
            mock_attr(sc, "REPORTS", self.reports), mock_attr(sc, "DATA", self.data),
            mock_attr(sc, "IV_HISTORY", self.data / "iv_history.csv"),
            mock_attr(sc, "OPTFLOW_HISTORY", self.data / "optflow_history.csv"),
            mock_attr(sc, "load_config", lambda: (dict(settings), dict(tickers))),
            mock_attr(sc, "fetch_regime", lambda s: dict(TestRenderOpenZoneAlert.REGIME)),
            mock_attr(sc, "batch_history", lambda syms: {s_: None for s_ in syms}),
            mock_attr(sc, "market_is_live", lambda: True),
            mock_attr(sc, "next_earnings", lambda tk: None),
            mock_attr(sc, "load_state", lambda: {}),
            mock_attr(sc, "save_state", lambda st: None),
            mock_attr(sc, "append_journal", lambda rows, path=None: 0),
            mock_attr(sc.mnav, "run", fake_run)]
        for p_ in self.patches:
            p_.__enter__()

    def tearDown(self):
        for p_ in reversed(self.patches):
            p_.__exit__()
        self.tmp.cleanup()

    def _main(self, *argv):
        import contextlib
        with mock_attr(sys, "argv", ["scanner.py", "--no-insider", "--no-8k", "--no-options",
                                     "--no-revisions", "--no-shortside", *argv]), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            return sc.main()

    def _hist(self):
        return self.data / mn.HISTORY_NAME

    def test_scheduled_close_writes_history_and_block(self):
        self.assertEqual(self._main("--mode", "close"), 0)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self._hist().exists())
        self.assertEqual(self._hist().read_text(encoding="utf-8").count("\n"), 2)
        md = next(self.reports.glob("*-close.md")).read_text(encoding="utf-8")
        self.assertIn("## BTC 财库 mNAV", md)
        self.assertIn("稀释 mNAV **0.880**", md)

    def test_force_and_open_do_not_write_history(self):
        self.assertEqual(self._main("--mode", "close", "--force"), 0)
        self.assertFalse(self._hist().exists())
        self.assertIn("## BTC 财库 mNAV",
                      next(self.reports.glob("*-close-manual.md")).read_text(encoding="utf-8"))
        self.assertEqual(self._main("--mode", "open"), 0)
        self.assertFalse(self._hist().exists())
        self.assertIn("## BTC 财库 mNAV",
                      next(self.reports.glob("*-open.md")).read_text(encoding="utf-8"))

    def test_no_mnav_flag(self):
        self.assertEqual(self._main("--mode", "close", "--no-mnav"), 0)
        self.assertEqual(self.calls, [])
        self.assertFalse(self._hist().exists())
        self.assertNotIn("mNAV", next(self.reports.glob("*-close.md")).read_text(encoding="utf-8"))


class TestMnavCli(unittest.TestCase):
    """python mnav.py 也要拿 scanner 的 2026 假日表 — 漏传时 2026 的 8 个休市日被当成交易日,
    10/19 实跑 "<0.8" 数成 50 天 (扫描器 / 回测脚本是 49, 多的是 7/3 稀释 0.76 那行)。"""

    def test_cli_passes_nyse_holidays(self):
        import contextlib
        seen = {}

        def fake_run(cfgs, **kw):
            seen.update(kw)
            return {"by_symbol": {s_: {"error": "x"} for s_ in cfgs}, "cfgs": cfgs,
                    "warnings": []}
        with mock_attr(mn, "run", fake_run), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mn.main([]), 0)
        self.assertIs(seen["holidays"], sc.NYSE_HOLIDAYS)


# ---------------------------------------------------------------------------
# 空头面 (shortside.py, 2026-10-28) — FINRA 空头股数 + IBKR 借券费, 只做提示
# ---------------------------------------------------------------------------

import shortside as ss  # noqa: E402

_SS_RUN = ss.run    # main 的测试会把 ss.run 换成假的, 造 meta 要用真的

# 10/28 实测 usa.txt 的格式: 表头带结尾的 |, 可借超过 1000 万写 ">10000000",
# 难借券的 rebate 为负; BAD 行的数字坏了, 应被跳过
_IBKR_TXT = "\n".join([
    "#BOF|2026.10.28|01:18:49",
    "#SYM|CUR|NAME|CON|ISIN|REBATERATE|FEERATE|AVAILABLE|FIGI|",
    "SOFI|USD|SOFI TECHNOLOGIES INC|494162724|XXXXXXXF1021|3.5475|0.3325|>10000000|BBG00YB1ZD58|",
    "COHR|USD|COHERENT CORP|584127832|XXXXXXXG1076|3.6010|0.2790|3300000|BBG000BLW102|",
    "BYND|USD|BEYOND MEAT INC|1|XXXXXXX|-20.7563|24.6363|10000|BBG|",
    "BAD|USD|BROKEN ROW|2|XXXXXXX|n/a|0.25|100|BBG|",
    "#EOF|4",
])


def _finra_rec(sym, d, si, prev, dtc, split=None):
    return {"symbolCode": sym, "settlementDate": d, "currentShortPositionQuantity": si,
            "previousShortPositionQuantity": prev, "daysToCoverQuantity": dtc,
            "stockSplitFlag": split, "changePercent": 0.0}


_FINRA_RECS = [
    _finra_rec("SOFI", "2026-09-30", 214_904_000, 210_000_000, 4.4),
    _finra_rec("SOFI", "2026-10-15", 219_640_000, 214_904_000, 4.75),
    _finra_rec("QQQ", "2026-10-15", 82_000_000, 70_458_005, 2.41),
    _finra_rec("COHR", "2026-10-15", 9_050_000, 11_040_000, 1.17),
]

_SS_TODAY = date(2026, 10, 28)
_SS_S = dict(sc.SETTINGS_DEFAULTS)


# 分母 (股本): SOFI 用 10/28 Yahoo 的流通股; QQQ/GLD 用资产 ÷ 净值
_SS_SHARES = {"SOFI": 1_276_000_000, "QQQ": 700_700_000, "COHR": 195_000_000,
              "BYND": 300_000_000, "GLD": 384_000_000}


def _ss_meta(symbols=("SOFI", "QQQ", "COHR"), ibkr_fail=None, finra_fail=None,
             recs=None, text=_IBKR_TXT, shares_fail=None):
    def ibkr(timeout):
        if ibkr_fail:
            raise ibkr_fail
        return ss.parse_ibkr(text)

    def finra(symbols, today, timeout):
        if finra_fail:
            raise finra_fail
        return list(_FINRA_RECS if recs is None else recs)

    def shares(symbols):
        if shares_fail:
            raise shares_fail
        return {s_: {"shares": _SS_SHARES[s_], "basis": "float"}
                for s_ in symbols if s_ in _SS_SHARES}
    return _SS_RUN(list(symbols), _SS_TODAY, ibkr=ibkr, finra=finra, shares=shares)


def _ss_items(meta, kinds=None):
    kinds = kinds or {"QQQ": "index", "GLD": "etf"}
    return [(s_, kinds.get(s_, "stock"), info) for s_, info in meta["by_symbol"].items()]


class TestShortsideParse(unittest.TestCase):
    def test_ibkr_rows_and_asof(self):
        rows, asof = ss.parse_ibkr(_IBKR_TXT)
        self.assertEqual(asof, "2026-10-28 01:18")
        self.assertEqual(rows["SOFI"], {"fee": 0.3325, "rebate": 3.5475,
                                        "avail": 10_000_000, "avail_plus": True})
        self.assertEqual(rows["COHR"]["avail"], 3_300_000)
        self.assertFalse(rows["COHR"]["avail_plus"])
        self.assertLess(rows["BYND"]["rebate"], 0)
        self.assertNotIn("BAD", rows)              # 坏行跳过, 不炸整张表

    def test_ibkr_columns_by_header_name(self):
        text = "\n".join(["#SYM|AVAILABLE|FEERATE|REBATERATE|",
                          "SOFI|>10000000|0.3325|3.5475|"])
        rows, asof = ss.parse_ibkr(text)
        self.assertIsNone(asof)
        self.assertEqual(rows["SOFI"]["fee"], 0.3325)
        self.assertEqual(rows["SOFI"]["avail"], 10_000_000)

    def test_ibkr_format_change_raises(self):
        with self.assertRaisesRegex(ValueError, "没有表头"):
            ss.parse_ibkr("SOFI|USD|X|1|X|3.5|0.33|1000|B|")
        with self.assertRaisesRegex(ValueError, "FEERATE"):
            ss.parse_ibkr("#SYM|CUR|NAME|REBATERATE|AVAILABLE|\nSOFI|USD|X|3.5|1000|")
        with self.assertRaisesRegex(ValueError, "没有表头"):
            ss.parse_ibkr("")

    def test_finra_latest_period_and_change(self):
        got = ss.parse_finra(_FINRA_RECS + [_finra_rec("XYZ", "2026-10-15", 200, 100, 1.0, "Y")])
        self.assertEqual(got["SOFI"]["date"], "2026-10-15")
        self.assertAlmostEqual(got["SOFI"]["chg"], (219_640_000 / 214_904_000 - 1) * 100)
        self.assertAlmostEqual(got["COHR"]["chg"], -18.0, places=0)
        self.assertTrue(got["XYZ"]["split"])
        self.assertIsNone(got["XYZ"]["chg"])       # 拆股前后股数不可比
        prev0 = ss.parse_finra([_finra_rec("NEW", "2026-10-15", 500, 0, 0.5)])
        self.assertIsNone(prev0["NEW"]["chg"])

    def test_finra_dtc_floor_is_recomputed(self):
        # 10/28 实测: DRAM 1,636 万 ÷ 日均 3,261 万 = 0.50 天, FINRA 写 1.00
        rec = {**_finra_rec("DRAM", "2026-10-15", 16_360_000, 12_470_000, 1.0),
               "averageDailyVolumeQuantity": 32_610_000}
        self.assertAlmostEqual(ss.parse_finra([rec])["DRAM"]["dtc"], 0.5017, places=3)
        no_adv = _finra_rec("DRAM", "2026-10-15", 16_360_000, 12_470_000, 1.0)
        self.assertEqual(ss.parse_finra([no_adv])["DRAM"]["dtc"], 1.0)   # 没有日均量才退回

    def test_shares_cn(self):
        self.assertEqual(ss.shares_cn(150_000), "15万")
        self.assertEqual(ss.shares_cn(2_800_000), "280万")
        self.assertEqual(ss.shares_cn(220_000_000), "2.2亿")
        self.assertEqual(ss.shares_cn(100_000_000), "1亿")
        self.assertEqual(ss.shares_cn(10_000_000, plus=True), ">1000万")
        self.assertEqual(ss.shares_cn(9_000), "9,000")


class TestShortsideFetch(unittest.TestCase):
    def test_finra_request_has_no_sort_and_all_symbols(self):
        body = ss.finra_request(["SOFI", "AAPL"], _SS_TODAY)
        self.assertNotIn("sortFields", body)       # 按代码过滤时 FINRA 不许排序
        self.assertEqual(body["domainFilters"][0]["values"], ["AAPL", "SOFI"])
        rng = body["dateRangeFilters"][0]
        self.assertEqual((rng["startDate"], rng["endDate"]), ("2025-09-23", "2026-10-28"))  # 400 天: 最新一期 + 一年基准

    def test_empty_finra_body_means_no_records(self):
        with mock_attr(ss.urllib.request, "urlopen", lambda req, timeout: io.BytesIO(b"")):
            self.assertEqual(ss._post_json(ss.FINRA_URL, {}, 5), [])

    def test_finra_error_body_raises(self):
        post = lambda url, body, timeout: {"message": "Sorting is allowed only if ..."}
        with self.assertRaisesRegex(ValueError, "Sorting"):
            ss.fetch_finra(["SOFI"], _SS_TODAY, 5, post=post)

    def test_fetch_ibkr_decodes_ftp_bytes(self):
        opener = lambda url, timeout: io.BytesIO(_IBKR_TXT.encode("latin-1"))
        rows, asof = ss.fetch_ibkr(5, opener=opener)
        self.assertIn("SOFI", rows)
        self.assertEqual(asof, "2026-10-28 01:18")

    def test_sources_fail_independently(self):
        meta = _ss_meta(ibkr_fail=TimeoutError("timed out"))
        self.assertEqual(meta["errors"], {"borrow": "TimeoutError: timed out"})
        self.assertEqual(meta["by_symbol"]["SOFI"]["si"]["dtc"], 4.75)
        self.assertIsNone(meta["by_symbol"]["SOFI"]["borrow"])
        meta = _ss_meta(finra_fail=ConnectionError("reset\nmore"))
        self.assertEqual(meta["errors"], {"si": "ConnectionError: reset"})
        self.assertEqual(meta["by_symbol"]["COHR"]["borrow"]["avail"], 3_300_000)
        self.assertIsNone(meta["si_date"])

    def test_class_share_codes_per_source(self):
        # 2026-11-29 两边实查: Yahoo BRK-B = IBKR "BRK B" = FINRA "BRKB" (BF-B 同理)
        self.assertEqual(ss.source_code("BRK-B", "ibkr"), "BRK B")
        self.assertEqual(ss.source_code("BRK-B", "finra"), "BRKB")
        self.assertEqual(ss.source_code("BF-B", "finra"), "BFB")
        for sym in ("SOFI", "QQQ", "BAC-PL", "-B"):     # 不是单字母类别后缀的照原样
            self.assertEqual((ss.source_code(sym, "ibkr"), ss.source_code(sym, "finra")),
                             (sym, sym))

    def test_class_share_found_under_watchlist_symbol(self):
        # 修前 BRK-B 两边都查不到, 报告天天写 "IBKR 借券文件里没有: BRK-B (多半借不到)"
        text = _IBKR_TXT.replace(
            "#EOF|4", "BRK B|USD|BERKSHIRE HATHAWAY INC-CL B|72063|XXXXXXX|3.6|0.25|>10000000|BBG|"
                      "\n#EOF|5")
        asked = []

        def finra(symbols, today, timeout):
            asked.extend(symbols)
            return [_finra_rec("BRKB", "2026-10-15", 25_000_000, 24_000_000, 5.0)]
        meta = _SS_RUN(["BRK-B", "SOFI"], _SS_TODAY, ibkr=lambda t: ss.parse_ibkr(text),
                       finra=finra, shares=lambda s: {})
        self.assertEqual(asked, ["BRKB", "SOFI"])
        b = meta["by_symbol"]["BRK-B"]
        self.assertEqual((b["borrow"]["avail"], b["borrow"]["avail_plus"]), (10_000_000, True))
        self.assertEqual(b["si"]["si"], 25_000_000)
        self.assertEqual(meta["by_symbol"]["SOFI"]["borrow"]["fee"], 0.3325)
        self.assertEqual(meta["si_date"], "2026-10-15")

    def test_missing_symbols_are_none(self):
        meta = _ss_meta(symbols=("SOFI", "ZZZZ"))
        self.assertIsNone(meta["by_symbol"]["ZZZZ"]["borrow"])
        self.assertIsNone(meta["by_symbol"]["ZZZZ"]["si"])
        self.assertEqual(meta["si_date"], "2026-10-15")
        self.assertEqual(meta["borrow_asof"], "2026-10-28 01:18")


class TestShortsideFlags(unittest.TestCase):
    def setUp(self):
        self.rows, _ = ss.parse_ibkr(_IBKR_TXT)

    def test_borrow_flag(self):
        self.assertIsNone(ss.borrow_flag(self.rows["SOFI"], _SS_S))
        self.assertIsNone(ss.borrow_flag(self.rows["COHR"], _SS_S))
        self.assertIsNone(ss.borrow_flag(None, _SS_S))
        self.assertEqual(ss.borrow_flag(self.rows["BYND"], _SS_S),
                         "借券费 24.6%、可借只剩 1万股")
        # ">10000000" 不算"可借很少", 哪怕阈值调得很高
        self.assertIsNone(ss.borrow_flag(self.rows["SOFI"],
                                         {**_SS_S, "short_avail_warn": 10**9}))

    def test_si_flag_needs_data(self):
        # 档位和进档见 TestShortsideTiers; 缺数据就不报
        self.assertIsNone(ss.si_flag(None, _SS_S))
        self.assertIsNone(ss.si_flag({"si": None, "shares": None}, _SS_S))
        self.assertIsNone(ss.active_tier(None, _SS_S))

    def test_carry_line_checks_direction_and_tenor(self):
        # 费率过了难借券阈值不能归因: 借券只会压低 forward, 还要按期限折算 (PR #27 评审)
        sofi, bynd = self.rows["SOFI"], self.rows["BYND"]
        self.assertEqual(ss.carry_line(sofi), "↳ IBKR 借券费 0.33%, 可借 >1000万股")   # 没有价差就不归因
        self.assertIn("按 35 天折算借券成本只有约 -0.03%, 不到背离 -5.0% 的一半",
                      ss.carry_line(sofi, -5.0, 35))
        # 5% 年化 (刚过阈值) 在 35 天只有 -0.48%, 解释不了触发提示的 1.5%
        self.assertIn("只有约 -0.48%, 不到背离 -1.5% 的一半: 主要原因不是借券",
                      ss.carry_line({**sofi, "fee": 5.0}, -1.5, 35))
        # BYND 24.6% 年化 35 天约 -2.36%, 占背离 -3.0% 的一大半
        self.assertIn("约 -2.36%, 占了背离 -3.0% 的一半以上: 背离主要来自借券成本",
                      ss.carry_line(bynd, -3.0, 35))
        # 反解现货高于收盘: 跟借券无关, 哪怕是难借券
        up = ss.carry_line(bynd, 2.0, 35)
        self.assertIn("反解现货高于收盘, 借券成本只会压低 forward", up)
        self.assertNotIn("主要来自借券成本", up)
        self.assertIn("背离可能就是做空受限", ss.carry_line(None, -2.0, 35))
        self.assertIn("做空受限只会压低 forward", ss.carry_line(None, 2.0, 35))
        self.assertIn("没有这个代码", ss.carry_line(None))


class TestShortsideShares(unittest.TestCase):
    def test_basis_picks_float_out_or_aum(self):
        self.assertEqual(ss.shares_basis({"quoteType": "EQUITY", "sharesOutstanding": 1_292e6,
                                          "floatShares": 1_276e6}), (1_276e6, "float"))
        # GOOG: 流通股 108.8 亿含 A 类, 总股本 55.3 亿只算 C 类 -> 用总股本
        self.assertEqual(ss.shares_basis({"quoteType": "EQUITY", "sharesOutstanding": 5_527e6,
                                          "floatShares": 10_880e6}), (5_527e6, "out"))
        self.assertEqual(ss.shares_basis({"quoteType": "EQUITY", "sharesOutstanding": 404e6}),
                         (404e6, "out"))
        # BRK-B (11-29 Yahoo 实数): floatShares 是 A 股的 123 万, B 股股本 14 亿 -> 用总股本
        self.assertEqual(ss.shares_basis({"quoteType": "EQUITY", "sharesOutstanding": 1_403_805_594,
                                          "floatShares": 1_230_285}), (1_403_805_594, "out"))
        # SPCX: 新股锁定期流通股只有一半, 是真的流通股, 照用
        self.assertEqual(ss.shares_basis({"quoteType": "EQUITY", "sharesOutstanding": 8_247e6,
                                          "floatShares": 4_345e6}), (4_345e6, "float"))
        # ETF: sharesOutstanding 是旧数, 用资产 ÷ 净值
        n, basis = ss.shares_basis({"quoteType": "ETF", "sharesOutstanding": 393e6,
                                    "totalAssets": 498_946e6, "navPrice": 712.04})
        self.assertEqual(basis, "aum")
        self.assertAlmostEqual(n / 1e6, 700.7, places=1)
        self.assertEqual(ss.shares_basis({"quoteType": "ETF", "sharesOutstanding": 393e6}),
                         (None, None))
        self.assertEqual(ss.shares_basis({}), (None, None))

    def test_fetch_isolates_failures(self):
        class Tk:
            def __init__(self, sym):
                if sym == "BAD":
                    raise ConnectionError("Too Many Requests")
                self.info = {"quoteType": "EQUITY", "sharesOutstanding": 100e6} \
                    if sym == "OK" else {}
        got = ss.fetch_shares(["OK", "BAD", "EMPTY"], workers=2, ticker_factory=Tk)
        self.assertEqual(got, {"OK": {"shares": 100e6, "basis": "out", "since": None,
                                      "split": None},
                               "BAD": None, "EMPTY": None})

    def test_pct_and_failure_isolated_in_run(self):
        meta = _ss_meta()
        self.assertAlmostEqual(ss.si_pct(meta["by_symbol"]["SOFI"]), 219.64 / 1276 * 100, places=3)
        meta = _ss_meta(shares_fail=RuntimeError("yfinance down"))
        self.assertEqual(meta["errors"], {"shares": "RuntimeError: yfinance down"})
        self.assertIsNone(ss.si_pct(meta["by_symbol"]["SOFI"]))
        self.assertEqual(meta["by_symbol"]["SOFI"]["si"]["dtc"], 4.75)   # 另外两个源照常


def _semimonthly(n, end=date(2026, 10, 15)):
    """往前 n 个半月结算日 (15 号 / 月底), 由早到晚, 最后一个 = end。"""
    out, d = [], end
    while len(out) < n:
        out.append(d)
        if d.day == 15:
            d = d.replace(day=1) - timedelta(days=1)       # 上月月底
        else:
            d = d.replace(day=15)
    return [x.isoformat() for x in reversed(out)]


class TestShortsideBaseline(unittest.TestCase):
    """自身基准: 同样的占比对不同的票意义不同, 跟它自己过去一年比。"""

    def _info(self, sis, since=None, splits=(), shares=1000.0, end=date(2026, 10, 15)):
        dates = _semimonthly(len(sis), end)
        recs = [_finra_rec("XX", d, si, sis[i - 1] if i else si, 1.0,
                           "Y" if i in splits else None) for i, (d, si) in enumerate(zip(dates, sis))]
        v = ss.parse_finra(recs)["XX"]
        return {"si": v, "shares": {"shares": shares, "basis": "float", "since": since}}

    def test_median_and_rank_over_one_year(self):
        info = self._info(list(range(100, 124)))          # 24 期一路涨, 现在 = 一年最高
        b = ss.si_baseline(info)
        self.assertEqual(b["n"], 24)
        self.assertAlmostEqual(b["median"], 11.15)        # 中位 111.5 股 ÷ 1000 股
        self.assertEqual(b["rank"], 100)
        self.assertTrue(b["new_high"])
        # 10.0% -> 12.3% 一直在偏高档: 进档记在窗口第一期, 不再每期报 (新高只当进档那行的附注)
        self.assertIsNone(ss.si_flag(info, _SS_S))

    def test_new_high_must_beat_every_prior_period(self):
        # 分位 100 也包括持平: 连续不变、全是 0、跟此前最高持平都不算新高 (PR #27 评审)
        for sis in ([100] * 24, [0] * 24, [120] + [100] * 22 + [120]):
            info = self._info(sis)
            b = ss.si_baseline(info)
            self.assertEqual(b["rank"], 100)                # 显示照旧
            self.assertFalse(b["new_high"], sis[-3:])
            self.assertIsNone(ss.si_flag(info, _SS_S), sis[-3:])
        self.assertTrue(ss.si_baseline(self._info([120] + [100] * 22 + [121]))["new_high"])
        meta = {"si_date": "2026-10-15", "borrow_asof": None, "errors": {}}
        text = "\n".join(ss.report_block([("XX", "stock", self._info([0] * 24))],
                                         meta, _SS_S, _SS_TODAY))
        self.assertIn("| XX | 0.0% | 0.0% | 100 |", text)
        self.assertNotIn("**XX**", text)                   # 全是 0 不报空头拥挤

    def test_window_is_one_year(self):
        # 36 期, 只算最近 24 期; 早年的极端值不进中位数
        b = ss.si_baseline(self._info([10_000] * 12 + list(range(100, 124))))
        self.assertEqual(b["n"], 24)
        self.assertAlmostEqual(b["median"], 11.15)

    def test_reused_ticker_history_is_cut_at_listing(self):
        # SPCX: 2026-03 以前是一只 SPAC ETF, 6/12 SpaceX 上市才是现在这只
        sis = [5] * 15 + [150, 160, 170, 155, 165, 160, 158, 162, 167]
        dates = _semimonthly(len(sis))
        self.assertEqual(dates[-9], "2026-06-15")          # 同 FINRA 实况: SpaceX 第一期 6/15
        self.assertIsNone(ss.si_baseline(self._info(sis, since="2026-06-12")))   # 9 期 < 12
        b = ss.si_baseline(self._info(sis))                                      # 不截会混进 ETF
        self.assertLess(b["median"], 1.0)

    def test_split_cuts_earlier_periods(self):
        sis = [10] * 10 + [100] * 14                       # 第 10 期拆股 1:10
        b = ss.si_baseline(self._info(sis, splits=(10,)))
        self.assertEqual(b["n"], 14)
        self.assertAlmostEqual(b["median"], 10.0)

    def test_short_history_has_no_baseline(self):
        self.assertIsNone(ss.si_baseline(self._info(list(range(11)))))
        self.assertIsNone(ss.si_baseline({"si": None, "shares": None}))
        self.assertIsNone(ss.si_baseline(None))

    def test_table_row_shows_baseline_and_tier_for_stocks_only(self):
        info = self._info(list(range(100, 124)), shares=1000.0)
        meta = {"si_date": "2026-10-15", "borrow_asof": None, "errors": {}}
        text = "\n".join(ss.report_block([("XX", "stock", info), ("YY", "etf", info)],
                                         meta, _SS_S, _SS_TODAY))
        self.assertIn("| XX | 12.3% 偏高 | 11.2% | 100 | 1.0 |", text)
        self.assertIn("| YY (ETF) | 12.3% | 11.2% | 100 | 1.0 |", text)   # ETF 不分档
        self.assertNotIn("- ⚠️ **XX**", text)              # 早就在档: 创一年新高也不报
        self.assertNotIn("**YY**", text)                   # ETF 只列数


class TestShortsideSplitAfterSettlement(unittest.TestCase):
    """FINRA 结算日之后才拆股/合股: 空头股数还是旧口径, Yahoo 股本已是新的, 占比空到
    下一期 (PR #27 评审)。"""
    REV = {"date": "2026-10-20", "ratio": 0.1}        # 结算日 10-15 之后 1:10 合股

    def _info(self, split, shares=100.0):
        # 合股前 1000 股、空头 100 股 = 10%; 合股后 Yahoo 只剩 100 股
        dates, sis = _semimonthly(24), [90] * 23 + [100]
        recs = [_finra_rec("XX", d, si, sis[i - 1] if i else si, 1.0)
                for i, (d, si) in enumerate(zip(dates, sis))]
        return {"si": ss.parse_finra(recs)["XX"],
                "shares": {"shares": shares, "basis": "float", "since": None, "split": split}}

    def test_last_split_from_yahoo_info(self):
        nvda = {"lastSplitDate": 1717977600, "lastSplitFactor": "10:1"}     # 11/02 实测
        self.assertEqual(ss.last_split(nvda), {"date": "2024-06-10", "ratio": 10.0})
        self.assertEqual(ss.last_split({**nvda, "lastSplitFactor": "1:10"})["ratio"], 0.1)
        # GE 2024-04 分拆 GE Vernova, Yahoo 也记成拆股
        self.assertAlmostEqual(ss.last_split({"lastSplitDate": 1712016000,
                                              "lastSplitFactor": "1253:1000"})["ratio"], 1.253)
        for bad in ({"lastSplitDate": None, "lastSplitFactor": None},     # SOFI / QQQ 实测
                    {}, {"lastSplitFactor": "10:1"}, {**nvda, "lastSplitFactor": "abc"},
                    {**nvda, "lastSplitFactor": "0:1"}, {**nvda, "lastSplitFactor": "10"}):
            self.assertIsNone(ss.last_split(bad), bad)
        self.assertEqual((ss.split_cn(10.0), ss.split_cn(0.1), ss.split_cn(1.5)),
                         ("拆股 10:1", "合股 1:10", "拆股 1.5:1"))

        class Tk:
            def __init__(self, sym):
                self.info = {"quoteType": "EQUITY", "sharesOutstanding": 24_147e6, **nvda}
        self.assertEqual(ss.fetch_shares(["NVDA"], ticker_factory=Tk)["NVDA"]["split"],
                         {"date": "2024-06-10", "ratio": 10.0})

    def test_ratio_and_median_wait_for_next_period(self):
        self.assertEqual(ss.si_pct(self._info(None)), 100.0)    # 不查拆股: 10% 算成 100%
        info = self._info(self.REV)
        self.assertEqual(ss.split_pending(info), self.REV)
        self.assertIsNone(ss.si_pct(info))
        b = ss.si_baseline(info)
        self.assertIsNone(b["median"])                          # 中位也差同一个比例
        # 分位、新高是 FINRA 自己的数相比, 口径一致
        self.assertEqual((b["rank"], b["n"], b["new_high"]), (100, 24, True))
        # 占比算不出就不分档、不报 (新高只当进档那行的附注); 单期大跳也不算
        self.assertIsNone(ss.si_flag(info, _SS_S))
        self.assertIsNone(ss.tier_entry(info, _SS_S))
        self.assertIsNone(ss.si_jump(info, _SS_S))

    def test_split_on_or_before_settlement_is_already_in_finra(self):
        for d in ("2026-10-15", "2026-10-01", "2024-06-10"):
            info = self._info({"date": d, "ratio": 0.1}, shares=1000.0)
            self.assertIsNone(ss.split_pending(info), d)
            self.assertEqual(ss.si_pct(info), 10.0, d)
            self.assertAlmostEqual(ss.si_baseline(info)["median"], 9.0)
        self.assertIsNone(ss.split_pending({"si": None, "shares": {"split": self.REV}}))
        self.assertIsNone(ss.split_pending(None))

    def test_report_marks_row_and_warns(self):
        meta = {"si_date": "2026-10-15", "borrow_asof": None, "errors": {}}
        text = "\n".join(ss.report_block([("XX", "stock", self._info(self.REV)),
                                          ("YY", "etf", self._info(self.REV))],
                                         meta, _SS_S, _SS_TODAY))
        self.assertIn("| XX (10-20 合股 1:10) | — | — | 100 | 1.0 | +11% | — | — |", text)
        self.assertIn("| YY (ETF, 10-20 合股 1:10) | — | — | 100 |", text)
        self.assertIn("- ⚠️ **XX** 2026-10-20 合股 1:10, 在 FINRA 结算日 2026-10-15 之后 —— "
                      "空头股数还是拆股前的口径, 占比和一年中位空到下一期", text)
        self.assertIn("- ⚠️ **YY** 2026-10-20 合股 1:10", text)       # ETF 的占比一样不对
        self.assertNotIn("空头占流通股 100", text)
        self.assertNotIn("- ⚠️ **XX** 空头", text)        # 占比空着就不分档、不报


class TestShortsideTiers(unittest.TestCase):
    """档位 (2026-11-14 按回测改, research/shortside_backtest.py): 只按占比分档, ⚠️ 只在
    进档那一期出; 一年新高、较上期、回补天数只当附注; 单期大跳出 ℹ️。旧规则 (四条任一)
    过去一年在 watchlist 亮 55 次, 41 次只因为一年新高。股本 100 股 = 空头股数直接读成占比 (%)。"""

    HTB = {"fee": 24.6, "rebate": -20.0, "avail": 10_000, "avail_plus": False}
    GC = {"fee": 0.33, "rebate": 3.5, "avail": 10**8, "avail_plus": True}

    def _info(self, sis, shares=100.0, dtc=1.0, borrow=None, split=None):
        """sis = 由早到晚每期的空头股数 (半月结算日, 最后一期 10-15); dtc 只给最后一期。"""
        dates = _semimonthly(len(sis))
        recs = [_finra_rec("XX", d, si, sis[i - 1] if i else si,
                           dtc if i == len(sis) - 1 else 1.0)
                for i, (d, si) in enumerate(zip(dates, sis))]
        return {"si": ss.parse_finra(recs)["XX"], "borrow": borrow,
                "shares": {"shares": shares, "basis": "float", "since": None, "split": split}}

    def test_active_tier_thresholds(self):
        # 只有一期时就是当期占比按阈值分 (阈值在 [settings] 的 short_pct_*)
        got = [ss.active_tier(self._info([x]), _SS_S) for x in (0.0, 9.99, 10.0, 19.99, 20.0, 45.0)]
        self.assertEqual(got, [None, None, "偏高", "偏高", "拥挤", "拥挤"])
        self.assertIsNone(ss.active_tier(self._info([12.0]), {**_SS_S, "short_pct_warn": 15.0}))

    def test_active_tier_keeps_hysteresis_for_table_and_squeeze(self):
        # PR #33 评审: 表格、si_flag、逼空判断都用带滞回的档 —— 10.5% 掉到 9.5% 还是偏高,
        # 跌破 9% 才出档; 拥挤掉到 19.5% 还是拥挤
        self.assertEqual(ss.active_tier(self._info([8] * 22 + [10.5, 9.5]), _SS_S), "偏高")
        self.assertIsNone(ss.active_tier(self._info([8] * 22 + [10.5, 8.5]), _SS_S))
        self.assertIsNone(ss.active_tier(self._info([8] * 23 + [9.5]), _SS_S))   # 没进过档
        self.assertEqual(ss.active_tier(self._info([12] * 22 + [21, 19.5]), _SS_S), "拥挤")
        self.assertEqual(ss.active_tier(self._info([12] * 22 + [21, 18.5]), _SS_S), "偏高")
        meta = {"si_date": "2026-10-15", "borrow_asof": None, "errors": {}}
        text = "\n".join(ss.report_block([("AA", "stock", self._info([8] * 22 + [10.5, 9.5]))],
                                         meta, _SS_S, _SS_TODAY))
        self.assertIn("| AA | 9.5% 偏高 |", text)
        self.assertNotIn("- ⚠️ **AA**", text)
        # 滞回区里的拥挤档照样判逼空; 这期不是进档, 占比后面不写阈值
        sq = self._info([12] * 22 + [21, 19.5], dtc=6.1, borrow=self.HTB)
        self.assertTrue(ss.squeeze_ready(sq, _SS_S))
        self.assertTrue(ss.si_flag(sq, _SS_S).startswith("空头拥挤档: 占流通股 19.5%、"))

    def test_entry_only_on_the_period_it_happens(self):
        self.assertEqual(ss.tier_entry(self._info([8] * 23 + [12]), _SS_S), "偏高")
        self.assertIsNone(ss.tier_entry(self._info([12] * 24), _SS_S))           # 早就在档
        self.assertIsNone(ss.tier_entry(self._info([8] * 23 + [9.5]), _SS_S))    # 没到 10%
        self.assertEqual(ss.tier_entry(self._info([15]), _SS_S), "偏高")          # 新上市只有一期

    def test_hysteresis(self):
        # 进档后在 9-10% 之间晃不算出档, 回到 10% 以上不再报; 跌破 9% 才算出档, 再上来重新报
        self.assertIsNone(ss.tier_entry(self._info([8] * 20 + [10.5, 9.5, 10.2, 10.6]), _SS_S))
        self.assertEqual(ss.tier_entry(self._info([8] * 20 + [10.5, 8.5, 9.5, 10.2]), _SS_S), "偏高")
        # 滞回宽度在 [settings] 里改: 0.4 个百分点时 9.5 已经算出档
        seq = [8] * 21 + [10.5, 9.5, 10.2]
        self.assertIsNone(ss.tier_entry(self._info(seq), _SS_S))
        self.assertEqual(ss.tier_entry(self._info(seq), {**_SS_S, "short_pct_hyst": 0.4}), "偏高")

    def test_upgrade_counts_downgrade_does_not(self):
        self.assertEqual(ss.tier_entry(self._info([12] * 23 + [21]), _SS_S), "拥挤")   # 偏高升拥挤
        self.assertEqual(ss.tier_entry(self._info([5] * 23 + [25]), _SS_S), "拥挤")    # 一步到拥挤
        self.assertIsNone(ss.tier_entry(self._info([25] * 23 + [15]), _SS_S))         # 掉回偏高
        self.assertIsNone(ss.tier_entry(self._info([25] * 23 + [19.5]), _SS_S))       # 拥挤滞回内

    def test_no_tier_when_pct_unknown(self):
        info = self._info([8] * 23 + [12], split={"date": "2026-10-20", "ratio": 0.1})
        self.assertIsNone(ss.tier_entry(info, _SS_S))      # 结算日之后拆过股, 占比空着
        self.assertIsNone(ss.si_flag(info, _SS_S))
        self.assertIsNone(ss.tier_entry({"si": self._info([12])["si"], "shares": None}, _SS_S))

    def test_flag_on_entry_with_the_rest_as_notes(self):
        # SOFI 2026-02-27 那种: 一年在 9% 上下, 这期升到 10% 以上 -> 进档报一次
        flag = ss.si_flag(self._info([9] * 23 + [17.5]), _SS_S)
        self.assertTrue(flag.startswith(
            "空头进入偏高档: 占流通股 17.5% (≥10%)、一年中位 9.0%、创一年新高、较上期 +94%、"
            "回补 1.0 天 (FINRA 10-15) —— 回测同档: 之后半年波动约 45%"), flag)
        self.assertTrue(flag.endswith("是波动提示, 不是见底信号"), flag)
        self.assertNotIn("逼空", flag)
        # 下一期还在档 (SOFI 10/30 那种): 不再报, 表格里标"偏高"
        self.assertIsNone(ss.si_flag(self._info([9] * 22 + [17.5, 17.6]), _SS_S))
        # 借券费是附注; 普通券不写"可借只剩"
        flag = ss.si_flag(self._info([9] * 23 + [17.5], borrow=self.GC), _SS_S)
        self.assertIn("、借券费 0.33% (FINRA 10-15)", flag)

    def test_new_high_is_a_strict_note(self):
        # 进档这期刚好跟窗口里的高点持平 -> 不写"创一年新高"; 高一点才写
        tie = ss.si_flag(self._info([12] + [8] * 22 + [12]), _SS_S)
        self.assertTrue(tie.startswith("空头进入偏高档"), tie)
        self.assertNotIn("创一年新高", tie)
        self.assertIn("创一年新高", ss.si_flag(self._info([12] + [8] * 22 + [12.5]), _SS_S))

    def test_low_short_interest_never_flags(self):
        # META 10/30 实况: 2,842 万 -> 7,548 万股, 占比 1.3% -> 3.4%, 创一年新高、较上期 +166%
        # —— 不分档、不打 ⚠️, 只出 ℹ️ (10/26 远期出售 + 强制可转换优先股的对冲盘)
        meta_ = self._info([28_417_942] * 23 + [75_483_549], shares=2_211_148_684.0)
        self.assertTrue(ss.si_baseline(meta_)["new_high"])
        self.assertIsNone(ss.active_tier(meta_, _SS_S))
        self.assertIsNone(ss.si_flag(meta_, _SS_S))
        jump = ss.si_jump(meta_, _SS_S)
        self.assertTrue(jump.startswith("空头单期 +166% (多出 4707万股, 约占流通股 2.1%) "
                                        "(FINRA 10-15) —— 单期大跳常见于增发、可转债、远期出售"), jump)
        self.assertIn("不一定是有人看空", jump)
        # GOOG 10/30 实况: 1.1%, 创一年新高、较上期 +24% —— 什么都不出
        goog = self._info([48_412_278] * 23 + [59_796_131], shares=5_579_000_000.0)
        self.assertIsNone(ss.si_flag(goog, _SS_S))
        self.assertIsNone(ss.si_jump(goog, _SS_S))

    def test_jump_needs_size_and_a_comparable_prior(self):
        self.assertIsNone(ss.si_jump(self._info([0.5] * 23 + [1.0]), _SS_S))    # 翻倍但只多 0.5%
        self.assertIsNone(ss.si_jump(self._info([10] * 23 + [14]), _SS_S))      # +40% < +50%
        self.assertIsNotNone(ss.si_jump(self._info([10] * 23 + [15]), _SS_S))   # 正好 +50%
        dates = _semimonthly(2)                                                 # 拆股那期不算
        recs = [_finra_rec("XX", dates[0], 10, 10, 1.0), _finra_rec("XX", dates[1], 100, 10, 1.0, "Y")]
        info = {"si": ss.parse_finra(recs)["XX"], "shares": {"shares": 1000.0, "basis": "float"}}
        self.assertIsNone(ss.si_jump(info, _SS_S))

    def test_squeeze_reports_every_period(self):
        info = self._info([25] * 24, dtc=6.1, borrow=self.HTB)      # 早就在拥挤档, 但三条齐了
        self.assertTrue(ss.squeeze_ready(info, _SS_S))
        flag = ss.si_flag(info, _SS_S)
        self.assertTrue(flag.startswith("空头拥挤档: 占流通股 25.0%、一年中位 25.0%"), flag)
        self.assertIn("借券费 24.60%、可借只剩 1万股", flag)
        self.assertIn("回测同档: 之后半年波动约 52%", flag)
        self.assertTrue(flag.endswith("涨起来会很急"), flag)
        # 三条缺一条就不每期报
        self.assertIsNone(ss.si_flag(self._info([25] * 24, dtc=6.1, borrow=self.GC), _SS_S))
        self.assertIsNone(ss.si_flag(self._info([25] * 24, dtc=4.0, borrow=self.HTB), _SS_S))
        self.assertIsNone(ss.si_flag(self._info([15] * 24, dtc=6.1, borrow=self.HTB), _SS_S))

    def test_report_block_tier_cell_lines_and_note(self):
        meta = {"si_date": "2026-10-15", "borrow_asof": None, "errors": {}}
        items = [("AA", "stock", self._info([9] * 23 + [17.5])),        # 这期进偏高档
                 ("BB", "stock", self._info([17.5] * 24)),               # 早在偏高档
                 ("CC", "stock", self._info([28_417_942] * 23 + [75_483_549],
                                            shares=2_211_148_684.0)),    # META 型
                 ("DD", "etf", self._info([9] * 23 + [17.5]))]           # ETF 不分档
        text = "\n".join(ss.report_block(items, meta, _SS_S, _SS_TODAY,
                                         {"CC": "10/26 远期出售 4000 万股, 对冲盘", "BB": ""}))
        self.assertIn("| AA | 17.5% 偏高 |", text)
        self.assertIn("| BB | 17.5% 偏高 |", text)
        self.assertIn("| CC | 3.4% |", text)
        self.assertIn("| DD (ETF) | 17.5% |", text)
        self.assertIn("- ⚠️ **AA** 空头进入偏高档", text)
        self.assertNotIn("- ⚠️ **BB**", text)
        self.assertNotIn("- ⚠️ **CC**", text)
        self.assertIn("- ℹ️ **CC** 空头单期 +166%", text)
        self.assertIn("- **CC** 空头备注: 10/26 远期出售 4000 万股, 对冲盘", text)
        self.assertNotIn("**BB** 空头备注", text)                      # 空备注不出
        self.assertNotIn("**DD**", text)
        self.assertIn("占比 ≥10% 偏高、≥20% 拥挤", text)                # 说明跟着阈值走
        self.assertIn("占比 ≥15% 偏高", ss.note({**_SS_S, "short_pct_warn": 15.0}))

    def test_tier_settings_relationships_validated(self):
        # PR #33 评审: 类型对了、关系错了也要在装载时炸 —— 拥挤 <= 偏高、滞回为负、滞回 >=
        # 偏高阈值 (出档线 <= 0, 永远出不了档)、滞回 >= 两档间距 (掉到偏高线以下还算拥挤)
        bad = ["short_pct_crowded = 10.0", "short_pct_crowded = 8.0", "short_pct_hyst = -1.0",
               "short_pct_warn = 1.0\nshort_pct_hyst = 1.0", "short_pct_hyst = 10.0",
               "short_pct_warn = 0.0", "short_jump_pct = -5.0"]
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "watchlist.toml"
            for body in bad:
                p.write_text(f"[settings]\n{body}\n[tickers.QQQ]\n", encoding="utf-8")
                with self.assertRaises(ValueError, msg=body):
                    sc.load_config(p)
            p.write_text("[settings]\nshort_pct_warn = 8.0\nshort_pct_crowded = 25.0\n"
                         "short_pct_hyst = 2.0\n[tickers.QQQ]\n", encoding="utf-8")
            self.assertEqual(sc.load_config(p)[0]["short_pct_crowded"], 25.0)

    def test_short_note_must_be_text_in_config(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "watchlist.toml"
            p.write_text('[tickers.SOFI]\nshort_note = "2029 可转债对冲盘"\n', encoding="utf-8")
            self.assertEqual(sc.load_config(p)[1]["SOFI"]["short_note"], "2029 可转债对冲盘")
            p.write_text("[tickers.SOFI]\nshort_note = 1\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "short_note 类型错误"):
                sc.load_config(p)


class TestShortsideBlock(unittest.TestCase):
    def _block(self, meta, kinds=None, today=_SS_TODAY):
        return ss.report_block(_ss_items(meta, kinds), meta, _SS_S, today)

    HEAD = ss.TABLE_HEAD

    def test_table_rows_stocks_by_pct_then_funds(self):
        lines = self._block(_ss_meta())
        self.assertEqual(lines[0], "## 空头面 (FINRA 空头股数 / IBKR 借券费)")
        self.assertIn("- FINRA 10-15 结算 (每月两期) · IBKR 借券 10-28 01:18 ET", lines)
        i = lines.index(self.HEAD)
        self.assertEqual(lines[i + 2:i + 5], [
            "| SOFI | 17.2% 偏高 | — | — | 4.8 | +2% | 0.33% | >1000万 |",
            "| COHR | 4.6% | — | — | 1.2 | -18% | 0.28% | 330万 |",
            "| QQQ (指数) | 11.7% | — | — | 2.4 | +16% | — | — |"])     # ETF/指数排在个股后面、不分档; 历史不满 12 期不算基准
        text = "\n".join(lines)
        self.assertNotIn("- ⚠️ **SOFI** 空头", text)       # 9/30 (16.8%) 就在偏高档, 10/15 不再报
        self.assertNotIn("**QQQ**", text)                  # 指数不出旗标
        self.assertIn("IBKR 借券文件里没有: QQQ (多半借不到)", text)

    def test_flags_htb_and_crowded_stock_but_not_etf(self):
        recs = _FINRA_RECS + [_finra_rec("BYND", "2026-10-15", 90_000_000, 60_000_000, 6.1),
                              _finra_rec("GLD", "2026-10-15", 15_390_000, 8_960_000, 2.08)]
        meta = _ss_meta(symbols=("SOFI", "BYND", "GLD"), recs=recs)
        text = "\n".join(self._block(meta))
        self.assertIn("- ⚠️ **BYND** 难借券: 借券费 24.6%、可借只剩 1万股", text)
        # 只有一期 (新上市那种) 且在拥挤档 = 进档; 回补 6.1 天 + 难借券 = 逼空条件齐了
        self.assertIn("- ⚠️ **BYND** 空头进入拥挤档: 占流通股 30.0% (≥20%)、较上期 +50%、"
                      "回补 6.1 天、借券费 24.64%、可借只剩 1万股 (FINRA 10-15) —— 回测同档: "
                      "之后半年波动约 52%", text)
        self.assertIn("逼空条件齐了 (拥挤 + 回补长 + 券难借)", text)
        self.assertIn("- ℹ️ **BYND** 空头单期 +50% (多出 3000万股, 约占流通股 10.0%)", text)
        self.assertIn("| GLD (ETF) | 4.0% | — | — | 2.1 | +72% | — | — |", text)   # ETF 照列数
        self.assertNotIn("**GLD**", text)                                   # 但不出旗标

    def test_errors_and_missing_records(self):
        meta = _ss_meta(ibkr_fail=TimeoutError("timed out"), recs=_FINRA_RECS[:2],
                        shares_fail=RuntimeError("yfinance down"))
        text = "\n".join(self._block(meta))
        self.assertIn("- ⚠️ IBKR 借券费取不到 (TimeoutError: timed out) —— 只缺这一项", text)
        self.assertIn("- ⚠️ Yahoo 股本 (空头占流通股那一列)取不到 (RuntimeError: yfinance down)", text)
        self.assertIn("- FINRA 没有记录: QQQ, COHR", text)
        self.assertIn("| SOFI | — | — | — | 4.8 | +2% | — | — |", text)
        self.assertNotIn("借券文件里没有", text)     # 文件没取到 ≠ 文件里没有

    def test_nothing_fetched_has_no_table(self):
        meta = _ss_meta(ibkr_fail=TimeoutError("t"), finra_fail=TimeoutError("t"))
        lines = self._block(meta)
        self.assertNotIn(self.HEAD, lines)
        self.assertEqual(lines[-2:], [ss.note(_SS_S), ""])

    def test_older_settlement_is_dated_and_checked_per_symbol(self):
        # 表头是所有标的里最新的结算日; 单只停在旧一期要注明自己的日期、单独查断更 (PR #27 评审)
        recs = _FINRA_RECS + [_finra_rec("XYZ", "2026-08-29", 5_000_000, 5_000_000, 2.0),
                              _finra_rec("GLD", "2026-09-30", 15_390_000, 8_960_000, 2.08)]
        lines = self._block(_ss_meta(symbols=("SOFI", "XYZ", "GLD"), recs=recs))
        self.assertIn("- FINRA 10-15 结算 (每月两期) · IBKR 借券 10-28 01:18 ET", lines)
        self.assertIn("| SOFI | 17.2% 偏高 | — | — | 4.8 | +2% | 0.33% | >1000万 |", lines)  # 同一期不注
        self.assertIn("| XYZ (08-29 结算) | — | — | — | 2.0 | +0% | — | — |", lines)
        self.assertIn("| GLD (ETF, 09-30 结算) | 4.0% | — | — | 2.1 | +72% | — | — |", lines)
        text = "\n".join(lines)
        self.assertIn("- ⚠️ **XYZ** 的 FINRA 最新一期是 2026-08-29, 超过 35 天", text)
        self.assertNotIn("**GLD** 的 FINRA", text)          # 28 天, 没过 35 天
        self.assertNotIn("FINRA 最新一期是 2026-10-15", text)   # 整体没断更
        # 跨年时写全日期, 免得跟表头的 MM-DD 撞上
        recs = _FINRA_RECS + [_finra_rec("XYZ", "2025-10-15", 5_000_000, 5_000_000, 2.0)]
        lines = self._block(_ss_meta(symbols=("SOFI", "XYZ"), recs=recs))
        self.assertIn("| XYZ (2025-10-15 结算) | — | — | — | 2.0 | +0% | — | — |", lines)

    def test_stale_sources_warn(self):
        old = [_finra_rec("SOFI", "2026-08-29", 1, 1, 1.0)]
        text = "\n".join(self._block(_ss_meta(symbols=("SOFI",), recs=old,
                                              text=_IBKR_TXT.replace("2026.10.28", "2026.10.20"))))
        self.assertIn("FINRA 最新一期是 2026-08-29, 超过 35 天", text)
        self.assertIn("IBKR 借券文件停在 2026-10-20 01:18", text)


@mock.patch.object(sc, "REPORT_HIDDEN", frozenset())  # 测段本身: 临时取消隐藏
class TestShortsideAttach(unittest.TestCase):
    CARRY = (f"{sc.CARRY_NOTE_PREFIX} ~47.50 vs 日线收盘 50.00 (-5.0%), 而日线并不陈旧"
             " — 持有成本异常, ..., 下单前核对券商的借券费率")

    def _r(self, sym, notes=(), kind="stock"):
        return {"symbol": sym, "error": None, "earnings": "", "prev_state": "UPTREND",
                "notes": list(notes), "tech": None, "cfg": {"value_zone": None, "kind": kind}}

    def _attach(self, results, **kw):
        meta = _ss_meta(symbols=[r["symbol"] for r in results], **kw)
        with mock_attr(sc.shortside, "run", lambda syms, today, timeout: meta):
            return sc.attach_shortside(results, _SS_S, _SS_TODAY)

    def test_carry_note_gets_actual_fee_right_after_it(self):
        r = self._r("SOFI", ["先来的一条", self.CARRY, "后面的一条"])
        r["rr25"] = {"spot_gap_pct": -5.0, "dte": 35}
        self._attach([r])
        self.assertEqual(r["notes"][1], self.CARRY)
        self.assertTrue(r["notes"][2].startswith("↳ IBKR 借券费 0.33%"))
        self.assertIn("不到背离 -5.0% 的一半", r["notes"][2])     # 方向和期限取自 rr25
        self.assertEqual(r["notes"][3], "后面的一条")
        self.assertEqual(r["shortside"]["si"]["dtc"], 4.75)

    def test_carry_note_untouched_when_ibkr_failed(self):
        r = self._r("SOFI", [self.CARRY])
        self._attach([r], ibkr_fail=TimeoutError("timed out"))
        self.assertEqual(r["notes"], [self.CARRY])   # 原句"下单前核对"保留

    def test_htb_gets_detail_note(self):
        r = self._r("BYND")
        self._attach([r])
        self.assertEqual(len(r["notes"]), 1)
        self.assertTrue(r["notes"][0].startswith("⚠️ 难借券 (IBKR 借券费 24.6%"))

    def test_module_bug_degrades_to_warning_lines(self):
        def boom(*a, **k):
            raise KeyError("FEERATE")
        rs = [TestRenderOpenZoneAlert()._r("SOFI", 18.0, None)]
        with mock_attr(sc.shortside, "run", boom):
            meta = sc.attach_shortside(rs, _SS_S, _SS_TODAY)
        self.assertEqual(rs[0]["notes"], [])
        now = datetime(2026, 10, 28, 9, 45, tzinfo=sc.ET)
        text = sc.render_open(rs, dict(TestRenderOpenZoneAlert.REGIME), now,
                              sc.SETTINGS_DEFAULTS, None, None, None, meta)
        self.assertIn("## 空头面", text)
        self.assertIn("⚠️ IBKR 借券费取不到 (空头面模块异常: KeyError: 'FEERATE')", text)
        self.assertIn("无异动", text)               # 不进异动列表

    def test_no_meta_renders_nothing(self):
        rs = [TestRenderOpenZoneAlert()._r("SOFI", 18.0, None)]
        now = datetime(2026, 10, 28, 9, 45, tzinfo=sc.ET)
        text = sc.render_open(rs, dict(TestRenderOpenZoneAlert.REGIME), now,
                              sc.SETTINGS_DEFAULTS)
        self.assertNotIn("空头面", text)
        self.assertEqual(sc.shortside_block(rs, None), [])


class TestShortsideSnapshot(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "data" / ss.SNAPSHOT_NAME

    def tearDown(self):
        self.tmp.cleanup()

    def test_rows_skip_missing_and_dedupe_by_day(self):
        meta = _ss_meta(symbols=("SOFI", "QQQ", "BYND"))
        rows = ss.snapshot_rows(meta["by_symbol"], "2026-10-27", meta["borrow_asof"])
        self.assertEqual([r["symbol"] for r in rows], ["SOFI", "BYND"])   # QQQ 不在文件里
        self.assertEqual(ss.append_snapshot(rows, self.path), 2)
        self.assertEqual(ss.append_snapshot(rows, self.path), 0)          # 同一天重跑
        nxt = ss.snapshot_rows(meta["by_symbol"], "2026-10-28", meta["borrow_asof"])
        self.assertEqual(ss.append_snapshot(nxt, self.path), 2)
        lines = self.path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], ",".join(ss.SNAPSHOT_FIELDS))
        self.assertEqual(len(lines), 5)
        self.assertIn("2026-10-27,BYND,24.6363,-20.7563,10000,0,2026-10-28 01:18", lines)


class TestReportHidden(unittest.TestCase):
    """12/11 用户: 空头面 / 成交量分布 / 分析师修正暂时不进报告 (数据照常抓、照常存快照)。"""

    def test_default_hides_three_sections(self):
        self.assertEqual(sc.REPORT_HIDDEN,
                         frozenset({"shortside", "volprofile", "revisions"}))
        self.assertEqual(sc._report_section("shortside", ["## 空头面", ""]), [])
        self.assertEqual(sc._report_section("mnav", ["## mNAV", ""]), ["## mNAV", ""])


@mock.patch.object(sc, "REPORT_HIDDEN", frozenset())  # 测段本身: 临时取消隐藏
class TestShortsideMain(unittest.TestCase):
    """main(): 两个模式都出空头面段; 借券快照只有定时尾盘扫描写; --no-shortside 不拉不出。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.reports, self.data = root / "reports", root / "data"
        self.asked = []

        def fake_run(symbols, today, timeout):
            self.asked.append(list(symbols))
            return _ss_meta(symbols=symbols)
        cfg = {**sc.TICKER_DEFAULTS, "value_zone": [13.0, 16.0],
               "short_note": "2029 可转债深度价内, 一部分空头是对冲盘"}
        tickers = {"SOFI": cfg, "QQQ": {**sc.TICKER_DEFAULTS, "kind": "index"}}
        self.patches = [
            mock_attr(sc, "REPORTS", self.reports), mock_attr(sc, "DATA", self.data),
            mock_attr(sc, "IV_HISTORY", self.data / "iv_history.csv"),
            mock_attr(sc, "OPTFLOW_HISTORY", self.data / "optflow_history.csv"),
            mock_attr(sc, "load_config", lambda: (dict(sc.SETTINGS_DEFAULTS), dict(tickers))),
            mock_attr(sc, "fetch_regime", lambda s: dict(TestRenderOpenZoneAlert.REGIME)),
            mock_attr(sc, "batch_history", lambda syms: {s_: None for s_ in syms}),
            mock_attr(sc, "market_is_live", lambda: True),
            mock_attr(sc, "next_earnings", lambda tk: None),
            mock_attr(sc, "load_state", lambda: {}),
            mock_attr(sc, "save_state", lambda st: None),
            mock_attr(sc, "append_journal", lambda rows, path=None: 0),
            mock_attr(sc.shortside, "run", fake_run)]
        for p_ in self.patches:
            p_.__enter__()

    def tearDown(self):
        for p_ in reversed(self.patches):
            p_.__exit__()
        self.tmp.cleanup()

    def _main(self, *argv):
        import contextlib
        with mock_attr(sys, "argv", ["scanner.py", "--no-insider", "--no-8k", "--no-options",
                                     "--no-revisions", *argv]), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            return sc.main()

    def _today(self):
        return datetime.now(sc.ET).strftime("%Y-%m-%d")

    def _report(self, name):
        return (self.reports / name).read_text(encoding="utf-8")

    def _snap(self):
        return self.data / ss.SNAPSHOT_NAME

    def test_scheduled_close_reports_and_snapshots(self):
        self.assertEqual(self._main("--mode", "close"), 0)
        self.assertEqual(self.asked, [["SOFI", "QQQ"]])     # ETF/指数也查 (只是不出旗标)
        text = self._report(f"{self._today()}-close.md")
        self.assertIn("## 空头面", text)
        self.assertIn("| SOFI | 17.2% 偏高 | — | — | 4.8 | +2% | 0.33% | >1000万 |", text)
        # watchlist.toml 的 short_note 经 shortside_block 跟在那只后面
        self.assertIn("- **SOFI** 空头备注: 2029 可转债深度价内, 一部分空头是对冲盘", text)
        self.assertIn("| QQQ (指数) | 11.7% | — | — | 2.4 | +16% | — | — |", text)
        # 空头面紧跟市场状态, 在概览表前面 (10/28 用户要的位置)
        self.assertLess(text.index("## 市场状态"), text.index("## 空头面"))
        self.assertLess(text.index("## 空头面"), text.index("## 概览"))
        rows = self._snap().read_text(encoding="utf-8").splitlines()[1:]
        self.assertEqual([r_.split(",")[:2] for r_ in rows], [[self._today(), "SOFI"]])

    def test_force_close_reports_but_never_snapshots(self):
        self.assertEqual(self._main("--mode", "close", "--force"), 0)
        self.assertIn("## 空头面", self._report(f"{self._today()}-close-manual.md"))
        self.assertFalse(self._snap().exists())

    def test_open_shows_but_never_snapshots(self):
        self.assertEqual(self._main("--mode", "open"), 0)
        text = self._report(f"{self._today()}-open.md")
        self.assertIn("## 空头面", text)
        # 开盘报告里市场状态下面紧跟着异动列表 —— 空头面排在它后面, 异动不能落进空头面标题下
        self.assertLess(text.index("无异动"), text.index("## 空头面"))
        self.assertFalse(self._snap().exists())

    def test_no_shortside_flag(self):
        self.assertEqual(self._main("--mode", "close", "--no-shortside"), 0)
        self.assertEqual(self.asked, [])
        self.assertFalse(self._snap().exists())
        self.assertNotIn("空头面", self._report(f"{self._today()}-close.md"))


# ---------------------------------------------------------------------------
# BTC 平台股 / BTC 比值 (btcratio.py, 2026-11-01) — 只做提示, 不进门控; 只考虑正股与 2x
# ---------------------------------------------------------------------------

import btcratio as br  # noqa: E402

_BR_TODAY = date(2026, 10, 30)


def _br_cfg(**over):
    raw = {"shares_m": 264.8, "shares_asof": "2026-09-30", "two_x": "CONL", **over}
    return br.validate_config({"COIN": raw}, _BR_TODAY)["COIN"]


def _br_df(n=300, end="2026-10-29", ratio=2.5, btc=80_000.0, ratios=None, btcs=None):
    """缓存的样子: 标的交易日 (工作日), 收盘 = 比值 × BTC / 1000。ratios / btcs 覆盖逐日。"""
    idx = pd.bdate_range(end=end, periods=n)
    bs = list(btcs) if btcs is not None else [btc] * n
    rs = list(ratios) if ratios is not None else [ratio] * n
    df = pd.DataFrame({"close": [r * b / 1000 for r, b in zip(rs, bs)], "btc": bs}, index=idx)
    df.index.name = "date"
    return df


def _br_px(r, btc=80_000.0):
    return r * btc / 1000


class TestBtcratioConfig(unittest.TestCase):
    def test_minimal_config_normalizes(self):
        c = br.validate_config({"coin": {"two_x": "conl"}}, _BR_TODAY)
        self.assertEqual(list(c), ["COIN"])
        self.assertEqual(c["COIN"]["yf_ticker"], "COIN")
        self.assertEqual(c["COIN"]["two_x"], "CONL")
        self.assertIsNone(c["COIN"]["shares_m"])
        self.assertEqual(c["COIN"]["take_profit"], [2.4, 2.6])
        self.assertEqual(c["COIN"]["t1"], 2.0)
        c = _br_cfg()
        self.assertEqual(c["shares_asof"], "2026-09-30")

    def test_empty_is_empty(self):
        self.assertEqual(br.validate_config(None, _BR_TODAY), {})
        self.assertEqual(br.validate_config({}, _BR_TODAY), {})

    def test_rejects_bad_entries(self):
        ok = {"shares_m": 264.8, "shares_asof": "2026-09-30"}
        bad = [
            ({"COIN": {**ok, "share_m": 1}}, "未知键"),
            ({"COIN": {"shares_m": 264.8}}, "shares_asof"),
            ({"COIN": {"shares_asof": "2026-09-30"}}, "没填 shares_m"),
            ({"COIN": {**ok, "shares_asof": "2027-01-01"}}, "在未来"),
            ({"COIN": {"shares_m": -1, "shares_asof": "2026-09-30"}}, "正数"),
            ({"COIN": {"shares_m": "264", "shares_asof": "2026-09-30"}}, "正数"),
            ({"COIN": {**ok, "t2": 2.1}}, "顺序"),
            ({"COIN": {**ok, "watch": 1.9}}, "顺序"),
            ({"COIN": {**ok, "take_profit": [2.6, 2.4]}}, "take_profit"),
            ({"COIN": {**ok, "take_profit": [1.9, 2.6]}}, "高于 t1"),
            ({"COIN": {**ok, "break_lookback": 2.5}}, "正整数"),
            ({"COIN": {**ok, "two_x": 2}}, "字符串"),
            ({"COIN": 6.7}, "一张表"),
            ({"COIN": dict(ok), "coin": dict(ok)}, "重复"),
        ]
        for raw, why in bad:
            with self.assertRaises(ValueError, msg=why) as cm:
                br.validate_config(raw, _BR_TODAY)
            self.assertIn(why, str(cm.exception))


class TestBtcratioMath(unittest.TestCase):
    def test_bucket_edges(self):
        self.assertEqual(br.bucket(1.81), "<1.9")
        self.assertEqual(br.bucket(1.9), "1.9-2.0")
        self.assertEqual(br.bucket(1.999), "1.9-2.0")
        self.assertEqual(br.bucket(2.0), "2.0-2.2")
        self.assertEqual(br.bucket(2.5), "2.4-2.6")
        self.assertEqual(br.bucket(4.5), "≥4.5")
        self.assertEqual(set(br.BUCKET_NOTE), {lab for _, lab in br.BUCKET_EDGES})

    def test_round_trips(self):
        self.assertAlmostEqual(br.ratio(138.99, 76_600), 1.81449, places=4)
        self.assertAlmostEqual(br.price_at(br.ratio(138.99, 76_600), 76_600), 138.99, places=9)
        m = br.mcap_pct(138.99, 264.8, 76_600, 20.0)
        self.assertAlmostEqual(m, 2.4024, places=3)
        self.assertAlmostEqual(br.price_at_mcap(m, 264.8, 76_600, 20.0), 138.99, places=9)

    def test_ladder_grid(self):
        lad = br.ladder(80_000, _br_cfg(), 264.8)
        self.assertEqual(lad["btc_grid"], [1.0, 0.9, 0.8])
        self.assertEqual([round(x) for x in lad["t1"]], [160, 144, 128])
        self.assertEqual([round(x, 1) for x in lad["t2"]], [133.6, 120.2, 106.9])
        self.assertEqual([round(x) for x in lad["t3"]], [120, 108, 96])
        self.assertEqual([round(x) for x in lad["watch"]], [176, 158, 141])
        self.assertAlmostEqual(lad["mcap_floor"][0], 0.0204 * 80_000 * 20.0 / 264.8, places=6)
        self.assertIsNone(br.ladder(80_000, _br_cfg(shares_m=None, shares_asof=None))["mcap_floor"])

    def test_episodes_and_threshold_stats(self):
        idx = pd.bdate_range("2026-01-01", periods=40)
        r = pd.Series([2.5] * 40, index=idx)
        r.iloc[5:8] = 1.9; r.iloc[10:12] = 1.95       # 断开 2 天 → 同一段
        r.iloc[30] = 1.4                              # 单独一段
        st = br.threshold_stats(r, thresholds=(2.0, 1.5, 1.2))
        self.assertEqual((st[2.0]["days"], st[2.0]["episodes"]), (6, 2))
        self.assertEqual((st[1.5]["days"], st[1.5]["episodes"]), (1, 1))
        self.assertEqual((st[1.2]["days"], st[1.2]["episodes"]), (0, 0))
        self.assertEqual(st[2.0]["runs"][0][2], 5)

    def test_episode_gap_counts_rows_in_between(self):
        # PR #28 评审: "断开 ≤5 个交易日算同一段" 数的是中间为假的行数 —— 恰好 5 行还是
        # 一段, 6 行才拆 (以前比的是下标差, 恰好 5 行就拆成两段)
        idx = pd.bdate_range("2026-01-01", periods=20)
        for gap_rows, n_eps in ((5, 1), (6, 2)):
            m = pd.Series(False, index=idx)
            m.iloc[2] = m.iloc[2 + gap_rows + 1] = True
            eps = br.episodes(m)
            self.assertEqual(len(eps), n_eps, gap_rows)
            self.assertEqual(sum(e[2] for e in eps), 2)

    def test_breaks_streak_percentile(self):
        idx = pd.bdate_range("2026-01-01", periods=30)
        r = pd.Series([2.5] * 30, index=idx)
        r.iloc[-1] = 1.95
        self.assertTrue(br.first_break_below(r, 2.0, 20))
        r.iloc[-5] = 1.9
        self.assertFalse(br.first_break_below(r, 2.0, 20))
        self.assertEqual(br.streak_at_or_below(r, 2.0), 1)
        r.iloc[-3:] = 1.9
        self.assertEqual(br.streak_at_or_below(r, 2.0), 3)
        self.assertEqual(br.streak_at_or_below(pd.Series([2.5, 2.6]), 2.0), 0)
        self.assertAlmostEqual(br.percentile(pd.Series([1.0, 2.0, 3.0, 4.0]), 2.5), 50.0)
        self.assertTrue(math.isnan(br.percentile(pd.Series(dtype=float), 2.5)))

    def test_two_x_drag_and_rv(self):
        self.assertAlmostEqual(br.two_x_drag_pct(0.75), 56.25)
        self.assertIsNone(br.two_x_drag_pct(None))
        close = pd.Series([100.0] * 70)
        self.assertAlmostEqual(br.realized_vol(close, 60), 0.0)
        self.assertIsNone(br.realized_vol(close.iloc[:30], 60))

    def test_divergence(self):
        idx = pd.bdate_range("2025-01-01", periods=300)
        r = pd.Series(np.linspace(3.0, 2.0, 300), index=idx)          # 一路新低
        btc_up = pd.Series(np.linspace(60_000, 90_000, 300), index=idx)
        btc_dn = pd.Series(np.linspace(90_000, 60_000, 300), index=idx)
        self.assertTrue(br.divergence(r, btc_up, 250, 120)["flag"])
        d = br.divergence(r, btc_dn, 250, 120)
        self.assertFalse(d["flag"]); self.assertTrue(d["ratio_low"]); self.assertFalse(d["btc_up"])
        self.assertFalse(br.divergence(r.iloc[:100], btc_up.iloc[:100], 250, 120)["flag"])

    def test_mcap_series_uses_anchors(self):
        df = _br_df(n=5, end="2023-05-03", ratio=1.672, btc=29_000.0)
        m = br.mcap_ratio_series(df, br.SHARES_ANCHORS["COIN"])
        self.assertAlmostEqual(float(m.iloc[-1]), 1.672 * 29 * 236.0 / (29_000 * 19.36) * 100, delta=0.05)


class TestBtcratioFetch(unittest.TestCase):
    def _close(self, end="2026-10-30", n=300, with_sym=True):
        idx = pd.bdate_range(end=end, periods=n)
        cols = {"BTC-USD": [80_000.0] * n}
        if with_sym:
            cols["COIN"] = [200.0] * n
        df = pd.DataFrame(cols, index=idx)
        return df

    @staticmethod
    def _written_at(p, hh, mm, day=_BR_TODAY):
        """缓存文件的写入时间改成 day 的 hh:mm ET (fetch_pair 按它判断今天那行是不是盘中快照)。"""
        ts = datetime(day.year, day.month, day.day, hh, mm, tzinfo=br.ET).timestamp()
        os.utime(p, (ts, ts))

    def test_fetch_writes_cache_then_uses_it(self):
        calls = []

        def dl(tickers):
            calls.append(list(tickers))
            return self._close()
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "data" / br.CACHE_NAME.format("COIN")
            got = br.fetch_pair("COIN", p, _BR_TODAY, dl)
            self.assertFalse(got["from_cache"]); self.assertTrue(p.exists())
            self.assertEqual(calls, [["COIN", "BTC-USD"]])
            self.assertEqual(list(got["df"].columns), ["close", "btc"])
            # 今天那行是收盘后写的 → 直接用
            self._written_at(p, 16, 30)
            got2 = br.fetch_pair("COIN", p, _BR_TODAY, dl)
            self.assertTrue(got2["from_cache"]); self.assertEqual(len(calls), 1)
            # 收盘前写的 (开盘扫描那份) 是盘中快照 → 重下
            self._written_at(p, 9, 45)
            got3 = br.fetch_pair("COIN", p, _BR_TODAY, dl)
            self.assertFalse(got3["from_cache"]); self.assertEqual(len(calls), 2)
            # 缓存落后一天 → 重下
            got4 = br.fetch_pair("COIN", p, date(2026, 11, 2), dl)
            self.assertFalse(got4["from_cache"]); self.assertEqual(len(calls), 3)
            # 缓存比 today 还新 (research 的 --asof) → 直接用
            got5 = br.fetch_pair("COIN", p, date(2026, 10, 29), dl)
            self.assertTrue(got5["from_cache"]); self.assertEqual(len(calls), 3)

    def test_close_scan_refetches_cache_written_at_open(self):
        # 2026-11-02 修: 开盘扫描写进缓存的今天那行 (BTC 80,000), 尾盘扫描 (BTC 已到 76,000)
        # 以前直接命中缓存, 比值按 6 小时前的 BTC 算成 1.900 (进 T1), 实际 2.000
        cfgs = br.validate_config({"COIN": {"two_x": "CONL"}}, _BR_TODAY)
        idx = pd.bdate_range(end=_BR_TODAY.isoformat(), periods=300)

        def feed(btc_now, coin_now):
            return lambda t: pd.DataFrame({"COIN": [160.0] * 299 + [coin_now],
                                           "BTC-USD": [80_000.0] * 299 + [btc_now]}, index=idx)
        with tempfile.TemporaryDirectory() as d:
            br.run(cfgs, cache_dir=Path(d), today=_BR_TODAY, download=feed(80_000.0, 160.0))
            self._written_at(Path(d) / br.CACHE_NAME.format("COIN"), 9, 45)
            meta = br.run(cfgs, cache_dir=Path(d), today=_BR_TODAY, live_px={"COIN": 152.0},
                          download=feed(76_000.0, 152.0))
        a = meta["by_symbol"]["COIN"]
        self.assertFalse(a["from_cache"])
        self.assertEqual(a["btc"], 76_000.0)
        self.assertAlmostEqual(a["ratio"], 2.0)

    def test_fetch_failure_falls_back_to_cache_or_raises(self):
        def boom(tickers):
            raise OSError("timed out")
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "data" / br.CACHE_NAME.format("COIN")
            with self.assertRaises(RuntimeError) as cm:
                br.fetch_pair("COIN", p, _BR_TODAY, boom)
            self.assertIn("无缓存", str(cm.exception))
            br.fetch_pair("COIN", p, _BR_TODAY, lambda t: self._close(end="2026-10-29"))
            got = br.fetch_pair("COIN", p, _BR_TODAY, boom)
            self.assertTrue(got["from_cache"])
            self.assertIn("取数失败 (OSError: timed out), 用的是到 2026-10-29 的缓存", got["warnings"][0])
            # 返回里缺标的列 → 也算失败, 退回缓存
            got = br.fetch_pair("COIN", p, _BR_TODAY, lambda t: self._close(with_sym=False))
            self.assertTrue(got["from_cache"])
            # 退回的是今天收盘前写的盘中快照 → 说清 BTC 是几点的
            br.fetch_pair("COIN", p, _BR_TODAY, lambda t: self._close())
            self._written_at(p, 9, 45)
            got = br.fetch_pair("COIN", p, _BR_TODAY, boom)
            self.assertTrue(got["from_cache"])
            self.assertIn("用的是今天 09:45 ET 写的缓存 (BTC 是那时的)", got["warnings"][0])

    def test_btc_behind_stock_is_a_failure(self):
        # PR #28 评审: 下到的 COIN 有今天、BTC 今天那格空 → 以前前填成前一天的 BTC, 当今天的
        # 写进缓存; 现在算取数失败, 走退回缓存 + ⚠️ (没缓存就抛), 缓存不动
        close = self._close()
        close.loc[close.index[-1], "BTC-USD"] = np.nan
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "data" / br.CACHE_NAME.format("COIN")
            with self.assertRaises(RuntimeError) as cm:
                br.fetch_pair("COIN", p, _BR_TODAY, lambda t: close)
            self.assertIn("无缓存", str(cm.exception))
            self.assertFalse(p.exists())
            br.fetch_pair("COIN", p, _BR_TODAY, lambda t: self._close(end="2026-10-29"))
            before = p.read_bytes()
            got = br.fetch_pair("COIN", p, _BR_TODAY, lambda t: close)
            self.assertTrue(got["from_cache"])
            self.assertIn("BTC-USD 最后一行 2026-10-29 落后于 COIN 的 2026-10-30", got["warnings"][0])
            self.assertIn("用的是到 2026-10-29 的缓存", got["warnings"][0])
            self.assertEqual(p.read_bytes(), before)

    def test_btc_aligned_to_stock_days(self):
        idx = pd.date_range("2026-10-20", periods=10, freq="D")          # 含周末
        close = pd.DataFrame({"BTC-USD": np.arange(10, dtype=float) + 1}, index=idx)
        close["COIN"] = np.where(idx.weekday < 5, 100.0, np.nan)
        with tempfile.TemporaryDirectory() as d:
            got = br.fetch_pair("COIN", Path(d) / "c.csv", date(2026, 10, 29), lambda t: close)
        df = got["df"]
        self.assertTrue((df.index.weekday < 5).all())
        self.assertEqual(float(df.loc["2026-10-26", "btc"]), 7.0)        # 周一取周一的 BTC


class TestBtcratioAssess(unittest.TestCase):
    def _assess(self, df, cfg=None, **kw):
        return br.assess(df, cfg or _br_cfg(), today=kw.pop("today", _BR_TODAY), **kw)

    def test_t1_first_break_new_low(self):
        a = self._assess(_br_df(), live_px=_br_px(1.9))
        self.assertAlmostEqual(a["ratio"], 1.9, places=9)
        self.assertEqual(a["px_src"], "live"); self.assertEqual(a["btc_src"], "yf")
        self.assertEqual(a["bucket"], "1.9-2.0")
        f = a["flags"]
        self.assertEqual(f["tier"], "T1"); self.assertTrue(f["watch"]); self.assertTrue(f["break_t1"])
        self.assertTrue(f["all_time_low"]); self.assertFalse(f["take_profit"]); self.assertFalse(f["divergence"])
        self.assertEqual(a["streak_t1"], 1)
        self.assertEqual(a["pct"], 0.0)
        self.assertEqual(a["n_days"], 301)
        self.assertEqual(a["asof"], "2026-10-29")
        self.assertAlmostEqual(a["ladder"]["t1"][0], 160.0)
        self.assertAlmostEqual(a["mcap_pct"], br.mcap_pct(_br_px(1.9), 264.8, 80_000, 20.0))
        self.assertEqual(a["stats"][2.0]["days"], 1)
        self.assertEqual(a["warnings"], [])
        self.assertAlmostEqual(a["rel_120"]["btc"], 0.0)
        self.assertLess(a["rel_120"]["stock"], -20)

    def test_tiers_watch_and_streak(self):
        rs = [2.5] * 296 + [1.95, 1.9, 1.6, 1.4]
        a = self._assess(_br_df(ratios=rs), live_px=_br_px(1.45))
        self.assertEqual(a["flags"]["tier"], "T3")
        self.assertEqual(a["streak_t1"], 5)
        self.assertFalse(a["flags"]["break_t1"])                  # 不是首次
        a = self._assess(_br_df(), live_px=_br_px(1.66))
        self.assertEqual(a["flags"]["tier"], "T2")
        a = self._assess(_br_df(), live_px=_br_px(2.1))
        self.assertIsNone(a["flags"]["tier"]); self.assertTrue(a["flags"]["watch"])
        a = self._assess(_br_df(), live_px=_br_px(2.3))
        self.assertFalse(a["flags"]["watch"]); self.assertEqual(a["stats"][2.2]["days"], 0)

    def test_take_profit_needs_recent_t1(self):
        rs = [2.5] * 300
        rs[-40:-35] = [1.9] * 5                                   # 一个多月前到过 T1
        a = self._assess(_br_df(ratios=rs), live_px=_br_px(2.45))
        self.assertTrue(a["flags"]["take_profit"])
        a = self._assess(_br_df(), live_px=_br_px(2.45))
        self.assertFalse(a["flags"]["take_profit"])
        rs = [2.5] * 300; rs[-130] = 1.9                          # 超出 120 天记忆
        self.assertFalse(self._assess(_br_df(ratios=rs), live_px=_br_px(2.7))["flags"]["take_profit"])

    def test_divergence_flag_and_btc_trend(self):
        btcs = list(np.linspace(60_000, 90_000, 300))
        rs = list(np.linspace(3.0, 2.0, 300))
        a = self._assess(_br_df(ratios=rs, btcs=btcs), live_px=_br_px(1.95, 90_500), live_btc=90_500)
        self.assertTrue(a["flags"]["divergence"]); self.assertEqual(a["btc_src"], "live")
        self.assertGreater(a["divergence"]["btc_chg"], 0)
        self.assertTrue(a["btc_trend"]["above20"]); self.assertTrue(a["btc_trend"]["above50"])

    def test_warnings_stale_data_and_shares(self):
        a = self._assess(_br_df(end="2026-10-20"), live_px=_br_px(2.5))
        self.assertTrue(any("落后" in w for w in a["warnings"]))
        a = self._assess(_br_df(), cfg=_br_cfg(shares_asof="2026-05-01"), live_px=_br_px(2.5))
        self.assertTrue(any("shares_m" in w for w in a["warnings"]))
        a = self._assess(_br_df(), cfg=_br_cfg(shares_m=None, shares_asof=None), live_px=_br_px(2.5))
        self.assertIsNone(a["mcap_pct"]); self.assertIsNone(a["ladder"]["mcap_floor"])

    def test_without_live_uses_last_row(self):
        df = _br_df(end="2026-10-30", ratio=1.8)                  # 缓存已含今天
        a = self._assess(df)
        self.assertEqual(a["px_src"], "yf"); self.assertAlmostEqual(a["ratio"], 1.8)
        self.assertEqual(a["n_days"], 300)                        # 今天那行不重复算
        with self.assertRaises(ValueError):
            self._assess(_br_df(n=0))

    def test_no_live_price_uses_last_trading_day_as_the_point(self):
        # PR #28 评审: 周日手工跑 (没有扫描器今天的价), 以前把周五那份收盘复制成"周日"再算
        # 一天: 交易日数、阈值天数、连续 T1 都 +1。现在统计点就是周五, 跟周五当天跑的一样
        rs = [2.5] * 298 + [1.95, 1.9]
        df = _br_df(end="2026-10-30", ratios=rs)                  # 最后一行 = 周五
        fri = self._assess(df, today=date(2026, 10, 30))
        sun = self._assess(df, today=date(2026, 11, 1))
        for a in (fri, sun):
            self.assertEqual(a["n_days"], 300)
            self.assertEqual(a["streak_t1"], 2)
            self.assertEqual(a["stats"][2.0]["days"], 2)
            self.assertAlmostEqual(a["ratio"], 1.9)
            self.assertEqual(a["asof"], "2026-10-30")
        self.assertEqual(sun["pct"], fri["pct"])
        self.assertEqual(sun["rel_120"], fri["rel_120"])
        self.assertEqual(sun["rv60"], fri["rv60"])
        # 有扫描器今天的价才多一个点 (周一)
        mon = self._assess(df, today=date(2026, 11, 2), live_px=_br_px(1.85))
        self.assertEqual(mon["n_days"], 301)
        self.assertEqual(mon["streak_t1"], 3)

    def test_mcap_history_needs_this_symbols_anchors(self):
        # PR #28 评审: 历史市值比值以前固定用 COIN 的股本锚点, 给 HOOD 配 shares_m 就拿 COIN
        # 的股本算 HOOD 的历史 —— 没有自己的锚点只出今天的市值比值
        df = _br_df()
        a = self._assess(df, live_px=_br_px(1.9), anchors=br.SHARES_ANCHORS["COIN"])
        self.assertIsNotNone(a["mcap_min"]); self.assertIsNotNone(a["mcap_pctile"])
        b = self._assess(df, live_px=_br_px(1.9))
        self.assertAlmostEqual(b["mcap_pct"], a["mcap_pct"])
        self.assertIsNone(b["mcap_min"]); self.assertIsNone(b["mcap_pctile"])
        cfgs = br.validate_config({"COIN": {"shares_m": 264.8, "shares_asof": "2026-09-30"},
                                   "HOOD": {"shares_m": 880.0, "shares_asof": "2026-09-30"}},
                                  _BR_TODAY)
        idx = pd.bdate_range(end="2026-10-29", periods=300)

        def dl(tickers):
            return pd.DataFrame({tickers[0]: [160.0] * 300, "BTC-USD": [80_000.0] * 300}, index=idx)
        with tempfile.TemporaryDirectory() as d:
            meta = br.run(cfgs, cache_dir=Path(d), today=_BR_TODAY, download=dl)
        self.assertIsNotNone(meta["by_symbol"]["COIN"]["mcap_min"])
        self.assertIsNone(meta["by_symbol"]["HOOD"]["mcap_min"])
        self.assertIsNotNone(meta["by_symbol"]["HOOD"]["mcap_pct"])
        text = "\n".join(br.report_block(meta))
        self.assertEqual(text.count("没有股本历史锚点, 不跟历史比"), 1)   # 只有 HOOD 那行
        self.assertIn("历史最低 ", text)                                   # COIN 照常比

    def test_run_isolates_failures(self):
        cfgs = br.validate_config({"COIN": {"two_x": "CONL"}, "HOOD": {}}, _BR_TODAY)

        def dl(tickers):
            if "HOOD" in tickers:
                raise OSError("nope")
            idx = pd.bdate_range(end="2026-10-29", periods=300)
            return pd.DataFrame({"COIN": [200.0] * 300, "BTC-USD": [80_000.0] * 300}, index=idx)
        with tempfile.TemporaryDirectory() as d:
            meta = br.run(cfgs, cache_dir=Path(d), today=_BR_TODAY, live_px={"COIN": 152.0}, download=dl)
        self.assertAlmostEqual(meta["by_symbol"]["COIN"]["ratio"], 1.9)
        self.assertIn("error", meta["by_symbol"]["HOOD"])
        self.assertFalse(meta["from_cache"])
        self.assertEqual(meta["cfgs"], cfgs)


class TestBtcratioReport(unittest.TestCase):
    def _meta(self, r=1.9, dip=False, **cfg_over):
        rs = [2.5] * 300
        if dip:
            rs[-40:-35] = [1.9] * 5
        cfg = _br_cfg(**cfg_over)
        a = br.assess(_br_df(ratios=rs), cfg, today=_BR_TODAY, live_px=_br_px(r))
        a["from_cache"] = False
        return {"by_symbol": {"COIN": a}, "cfgs": {"COIN": cfg}, "warnings": [],
                "from_cache": False, "fetched": "2026-10-30T20:00:00+00:00"}

    def test_none_renders_nothing(self):
        self.assertEqual(br.report_block(None), [])
        self.assertEqual(br.report_block({"by_symbol": {}, "cfgs": {}}), [])

    def test_block_contents(self):
        text = "\n".join(br.report_block(self._meta()))
        self.assertIn("## BTC 平台股 / BTC 比值 (yfinance)", text)
        self.assertIn("比值 **1.900‰**", text)
        self.assertIn("(扫描器收盘)", text)
        self.assertIn("全史 0.0 分位", text)
        self.assertIn("市值比值", text)
        self.assertIn("桶 1.9-2.0", text)
        self.assertIn("🟢 现价已在 T1 档内 (连续 1 个交易日", text)
        self.assertIn("首次收盘跌破 2", text)
        self.assertIn("⚠️ 比值历史新低", text)
        self.assertIn("T1 ≤2 $160 / $144 / $128", text)
        self.assertIn("T2 ≤1.67", text)
        self.assertIn("市值比值地板 2.04%", text)
        self.assertIn("止盈 2.4–2.6 = $192–208", text)
        self.assertIn("2x ETF CONL", text)
        self.assertIn("不出期权票", text)
        self.assertIn("历史 (比值, 交易日): <2.2 1 天/1 段", text)
        self.assertNotIn("(缓存)", text)
        self.assertNotIn("🔔", text)
        self.assertNotIn("👀", text)

    def test_block_flags_and_warnings(self):
        text = "\n".join(br.report_block(self._meta(2.1)))
        self.assertIn("👀 关注区", text); self.assertNotIn("🟢", text)
        text = "\n".join(br.report_block(self._meta(2.45, dip=True)))
        self.assertIn("🔔 在止盈带 2.4–2.6 内", text)
        self.assertIn("🔔 已高于止盈带上沿 2.6", "\n".join(br.report_block(self._meta(2.7, dip=True))))
        self.assertNotIn("🔔", "\n".join(br.report_block(self._meta(2.45))))
        meta = self._meta(two_x=None)
        text = "\n".join(br.report_block(meta))
        self.assertNotIn("2x ETF CONL", text); self.assertIn("不出期权票", text)
        meta = self._meta()
        meta["warnings"] = ["yfinance 取数失败 (OSError: x), 用的是到 2026-10-29 的缓存"]
        meta["from_cache"] = True
        text = "\n".join(br.report_block(meta))
        self.assertIn("取数失败", text); self.assertIn("(缓存)", text)
        meta["by_symbol"]["COIN"] = {"error": "RuntimeError: x"}
        self.assertIn("⚠️ **COIN** 比值取不到: RuntimeError: x", "\n".join(br.report_block(meta)))

    def test_history_rows_and_append(self):
        meta = self._meta()
        rows = br.history_rows(meta, "2026-10-30")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["flags"], "watch,break_t1,all_time_low,T1")
        self.assertEqual(rows[0]["px_src"], "live"); self.assertEqual(rows[0]["streak_t1"], 1)
        self.assertEqual(rows[0]["shares_m"], 264.8)
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "data" / br.HISTORY_NAME
            self.assertEqual(br.append_history(rows, p), 1)
            self.assertEqual(br.append_history(rows, p), 0)
            self.assertEqual(br.append_history(br.history_rows(meta, "2026-11-02"), p), 1)
            with p.open(newline="", encoding="utf-8") as f:
                got = list(__import__("csv").DictReader(f))
            self.assertEqual([r["date"] for r in got], ["2026-10-30", "2026-11-02"])
            self.assertEqual(list(got[0]), list(br.HISTORY_FIELDS))
            p.write_text("date,symbol,px\n2026-10-01,COIN,100\n", encoding="utf-8")
            self.assertEqual(br.append_history(rows, p), 1)
            with p.open(newline="", encoding="utf-8") as f:
                got = list(__import__("csv").DictReader(f))
            self.assertEqual([r["date"] for r in got], ["2026-10-01", "2026-10-30"])
            self.assertEqual(got[0]["ratio"], "")


class TestBtcratioLadderEvidence(unittest.TestCase):
    """2027-01-01: 阶梯那行写明哪几档历史上从没到过, 不再把历史最差值写成"接受 −25% 回撤"。"""

    def _ladder(self, rs, r):
        cfg = _br_cfg()
        a = br.assess(_br_df(ratios=rs), cfg, today=_BR_TODAY, live_px=_br_px(r))
        return next(x for x in br.symbol_lines("COIN", a, cfg) if x.startswith("  - 阶梯"))

    def test_untouched_tiers_say_no_evidence(self):
        line = self._ladder([2.5] * 300, 1.9)
        self.assertEqual(line.count("收盘从没到过, 没有回测依据"), 2)
        self.assertNotIn("接受", line)

    def test_touched_tier_in_history_or_today(self):
        past = self._ladder([2.5] * 298 + [1.6, 1.9], 1.9)
        self.assertIn("(历史上到过) · T3", past)
        # 现价 (可能是盘前报价) 碰到 T2, 收盘没到过: 不能写成"历史上到过" (PR #79 评审)
        live = self._ladder([2.5] * 300, 1.6)
        self.assertNotIn("历史上到过", live)
        self.assertIn("(现价刚到, 此前收盘从没到过, 没有回测依据) · T3", live)


class TestBtcratioScanner(unittest.TestCase):
    """接线: [btcratio.*] 随 settings 走; attach 降级; 两份报告都有这一段; --no-btcratio;
    历史只在定时尾盘扫描写。"""

    TOML = ("[tickers.QQQ]\nkind = \"index\"\n"
            "[btcratio.COIN]\nshares_m = 264.8\nshares_asof = \"2026-09-30\"\ntwo_x = \"CONL\"\n")

    def _load(self, text):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "watchlist.toml"
            p.write_text(text, encoding="utf-8")
            return sc.load_config(p)

    def test_load_config_accepts_btcratio_table(self):
        s, t = self._load(self.TOML)
        self.assertEqual(list(s["btcratio"]), ["COIN"])
        self.assertEqual(s["btcratio"]["COIN"]["yf_ticker"], "COIN")
        s, t = self._load("[tickers.QQQ]\nkind = \"index\"\n")
        self.assertNotIn("btcratio", s)
        with self.assertRaises(ValueError) as cm:
            self._load("[btcratio.COIN]\nshares_m = 264.8\n[tickers.QQQ]\n")
        self.assertIn("shares_asof", str(cm.exception))
        with self.assertRaises(ValueError) as cm:
            self._load("[btcratios.COIN]\nshares_m = 1\n[tickers.QQQ]\n")
        self.assertIn("[btcratio.*]", str(cm.exception))

    def test_repo_config_has_coin(self):
        s, t = sc.load_config()
        self.assertIn("COIN", s.get("btcratio", {}))
        self.assertIn("COIN", t)
        self.assertFalse(t["COIN"]["options"])                    # 只考虑正股与 2x
        self.assertEqual(t["COIN"]["two_x"], "CONL")
        self.assertIsNone(t["COIN"]["value_zone"])

    def test_options_false_hints_name_no_option_strategy(self):
        # PR #28 评审: COIN options = false (只考虑正股与 2x), 趋势中段提示以前照样写 "PMCC
        # 金字塔加仓", 首次回踩写 "3-6个月 call spread"
        s, t = sc.load_config()
        self.assertEqual(sc.trend_tools(t["COIN"]), "2x ETF CONL / 正股")
        self.assertEqual(sc.retest_tool(t["COIN"]), "不出期权票 — 按股价操作")
        base = dict(sc.TICKER_DEFAULTS)
        self.assertEqual(sc.trend_tools({**base, "two_x": "QLD"}), "2x ETF QLD / PMCC")
        self.assertEqual(sc.trend_tools(base), "PMCC")
        self.assertEqual(sc.trend_tools({**base, "options": False}), "正股")
        self.assertEqual(sc.retest_tool(base), "3-6个月 call spread, 票见下")

    def _results(self, coin_asof=_BR_TODAY.isoformat()):
        mk = TestRenderOpenZoneAlert._r
        rs = [mk(TestRenderOpenZoneAlert(), s_, 18.0, None) for s_ in ("SOFI", "QQQ")]
        rs.append(mk(TestRenderOpenZoneAlert(), "COIN", 139.0, None))
        rs[-1]["tech"]["as_of"] = coin_asof
        return rs

    def test_attach_passes_live_close_and_degrades(self):
        self.assertIsNone(sc.attach_btcratio(dict(sc.SETTINGS_DEFAULTS), self._results(), _BR_TODAY))
        settings = {**sc.SETTINGS_DEFAULTS, "btcratio": {"COIN": _br_cfg()}}
        seen = {}

        def fake_run(cfgs, **kw):
            seen.update(kw)
            return {"by_symbol": {"COIN": {"error": "x"}}, "cfgs": cfgs, "warnings": []}
        with mock_attr(sc.btcratio, "run", fake_run):
            meta = sc.attach_btcratio(settings, self._results(), _BR_TODAY)
        self.assertEqual(seen["live_px"], {"COIN": 139.0})
        self.assertEqual(seen["today"], _BR_TODAY)
        self.assertEqual(seen["cache_dir"], sc.DATA)
        self.assertEqual(meta["cfgs"], settings["btcratio"])
        rs = self._results()
        rs[2]["stale_data"] = "x"
        with mock_attr(sc.btcratio, "run", fake_run):
            sc.attach_btcratio(settings, rs, _BR_TODAY)
        self.assertEqual(seen["live_px"], {})
        # options = false 的 COIN 和开盘 / --no-options 扫描不跑日线陈旧检查 (stale_data 永远
        # 不置): 日线最后一根不是今天也不能当今天的价 (PR #28 评审)
        seen.clear()
        with mock_attr(sc.btcratio, "run", fake_run):
            sc.attach_btcratio(settings, self._results(coin_asof="2026-10-29"), _BR_TODAY)
        self.assertEqual(seen["live_px"], {})

        def boom(*a, **k):
            raise KeyError("close")
        with mock_attr(sc.btcratio, "run", boom):
            meta = sc.attach_btcratio(settings, self._results(), _BR_TODAY)
        self.assertIn("比值模块异常", meta["by_symbol"]["COIN"]["error"])
        self.assertIn("比值取不到", "\n".join(sc.btcratio_block(meta)))

    def test_render_both_reports(self):
        cfg = _br_cfg()
        a = br.assess(_br_df(), cfg, today=_BR_TODAY, live_px=_br_px(1.9))
        meta = {"by_symbol": {"COIN": a}, "cfgs": {"COIN": cfg}, "warnings": [], "from_cache": False}
        rs = self._results()[:2]
        now = datetime(2026, 10, 30, 9, 45, tzinfo=sc.ET)
        text = sc.render_open(rs, dict(TestRenderOpenZoneAlert.REGIME), now,
                              sc.SETTINGS_DEFAULTS, btcratio_meta=meta)
        self.assertIn("## BTC 平台股 / BTC 比值", text)
        self.assertIn("无异动", text)
        self.assertLess(text.index("## BTC 平台股"), text.index("\n---"))
        text = sc.render_open(rs, dict(TestRenderOpenZoneAlert.REGIME), now, sc.SETTINGS_DEFAULTS)
        self.assertNotIn("比值", text)
        for r in rs:
            r.update({"tech": None, "state": "NO_DATA", "csp": None, "leap": None,
                      "iv30": None, "spread": None, "ladder": None, "error": None})
        now = datetime(2026, 10, 30, 15, 45, tzinfo=sc.ET)
        text = sc.render_close(rs, dict(TestRenderOpenZoneAlert.REGIME), pd.DataFrame(), now,
                               btcratio_meta=meta)
        self.assertIn("## BTC 平台股 / BTC 比值", text)
        self.assertIn("🟢 现价已在 T1 档内", text)
        text = sc.render_close(rs, dict(TestRenderOpenZoneAlert.REGIME), pd.DataFrame(), now)
        self.assertNotIn("BTC 比值", text)


class TestBtcratioMain(unittest.TestCase):
    """main(): --no-btcratio 不拉不出; 历史只有定时尾盘扫描写 (--force 不写, 开盘不写)。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.reports, self.data = root / "reports", root / "data"
        self.calls = []
        cfg = _br_cfg()
        a = br.assess(_br_df(), cfg, today=_BR_TODAY, live_px=_br_px(1.9))
        a["from_cache"] = False
        self.meta = {"by_symbol": {"COIN": a}, "cfgs": {"COIN": cfg}, "warnings": [],
                     "from_cache": False, "fetched": None}

        def fake_run(cfgs, **kw):
            self.calls.append(kw)
            return dict(self.meta)
        settings = {**sc.SETTINGS_DEFAULTS, "btcratio": {"COIN": cfg}}
        tickers = {"QQQ": {**sc.TICKER_DEFAULTS, "kind": "index"}}
        self.patches = [
            mock_attr(sc, "REPORTS", self.reports), mock_attr(sc, "DATA", self.data),
            mock_attr(sc, "IV_HISTORY", self.data / "iv_history.csv"),
            mock_attr(sc, "OPTFLOW_HISTORY", self.data / "optflow_history.csv"),
            mock_attr(sc, "load_config", lambda: (dict(settings), dict(tickers))),
            mock_attr(sc, "fetch_regime", lambda s: dict(TestRenderOpenZoneAlert.REGIME)),
            mock_attr(sc, "batch_history", lambda syms: {s_: None for s_ in syms}),
            mock_attr(sc, "market_is_live", lambda: True),
            mock_attr(sc, "next_earnings", lambda tk: None),
            mock_attr(sc, "load_state", lambda: {}),
            mock_attr(sc, "save_state", lambda st: None),
            mock_attr(sc, "append_journal", lambda rows, path=None: 0),
            mock_attr(sc.btcratio, "run", fake_run)]
        for p_ in self.patches:
            p_.__enter__()

    def tearDown(self):
        for p_ in reversed(self.patches):
            p_.__exit__()
        self.tmp.cleanup()

    def _main(self, *argv):
        import contextlib
        with mock_attr(sys, "argv", ["scanner.py", "--no-insider", "--no-8k", "--no-options",
                                     "--no-revisions", "--no-mnav", "--no-shortside", *argv]), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            return sc.main()

    def _hist(self):
        return self.data / br.HISTORY_NAME

    def test_scheduled_close_writes_history_and_block(self):
        self.assertEqual(self._main("--mode", "close"), 0)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self._hist().exists())
        self.assertEqual(self._hist().read_text(encoding="utf-8").count("\n"), 2)
        md = next(self.reports.glob("*-close.md")).read_text(encoding="utf-8")
        self.assertIn("## BTC 平台股 / BTC 比值", md)
        self.assertIn("比值 **1.900‰**", md)

    def test_force_and_open_do_not_write_history(self):
        self.assertEqual(self._main("--mode", "close", "--force"), 0)
        self.assertFalse(self._hist().exists())
        self.assertIn("## BTC 平台股 / BTC 比值",
                      next(self.reports.glob("*-close-manual.md")).read_text(encoding="utf-8"))
        self.assertEqual(self._main("--mode", "open"), 0)
        self.assertFalse(self._hist().exists())
        self.assertIn("## BTC 平台股 / BTC 比值",
                      next(self.reports.glob("*-open.md")).read_text(encoding="utf-8"))

    def test_no_btcratio_flag(self):
        self.assertEqual(self._main("--mode", "close", "--no-btcratio"), 0)
        self.assertEqual(self.calls, [])
        self.assertFalse(self._hist().exists())
        self.assertNotIn("BTC 比值", next(self.reports.glob("*-close.md")).read_text(encoding="utf-8"))


class TestBtcratioCli(unittest.TestCase):
    def test_cli_reads_repo_config(self):
        import contextlib
        seen = {}

        def fake_run(cfgs, **kw):
            seen.update(kw); seen["cfgs"] = cfgs
            return {"by_symbol": {s_: {"error": "x"} for s_ in cfgs}, "cfgs": cfgs, "warnings": []}
        with mock_attr(br, "run", fake_run), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(br.main([]), 0)
            self.assertEqual(br.main(["ZZZZ"]), 1)
        self.assertIn("COIN", seen["cfgs"])
        self.assertEqual(seen["cache_dir"].name, "data")


class TestPremarket(unittest.TestCase):
    """premarket.py: BTC 同时点对齐、无盘前价不出读数、22:00 布里斯班落窗口。"""

    def setUp(self):
        import premarket
        self.pm = premarket
        idx = pd.date_range("2026-11-13 07:50", periods=11, freq="1min", tz=sc.ET)
        self.btc = pd.Series([70000.0 + i for i in range(11)], index=idx)

    def test_btc_at_same_minute(self):
        ts = datetime(2026, 11, 13, 7, 55, tzinfo=sc.ET)
        px, t = self.pm.btc_at(self.btc, ts)
        self.assertEqual((px, t.minute), (70005.0, 55))

    def test_btc_at_rejects_stale(self):
        ts = datetime(2026, 11, 13, 8, 30, tzinfo=sc.ET)   # 最后一根 08:00, 差 30 分钟
        self.assertIsNone(self.pm.btc_at(self.btc, ts))
        self.assertIsNone(self.pm.btc_at(pd.Series(dtype=float), ts))

    def test_no_premarket_quote_is_error_not_stale_close(self):
        settings = {"mnav": {"MSTR": {"st_ticker": "MSTR"}}, "btcratio": {}}
        m, b = self.pm.btc_metas(settings, [{"symbol": "MSTR", "pm": None}],
                                 date(2026, 11, 13), self.btc)
        self.assertIn("无盘前成交", m["by_symbol"]["MSTR"]["error"])
        self.assertIsNone(b)

    def test_brisbane_2200_in_window_both_dst(self):
        bne = ZoneInfo("Australia/Brisbane")
        for d in (date(2026, 7, 13), date(2026, 11, 16)):   # EDT 周一 / EST 周一
            et = datetime(d.year, d.month, d.day, 22, 0, tzinfo=bne).astimezone(sc.ET)
            self.assertEqual(et.date(), d)
            self.assertTrue(sc.in_window(et, self.pm.PREMARKET_WINDOW), et)

    def test_crontab_example_premarket(self):
        text = (Path(sc.BASE) / "deploy" / "crontab.example").read_text(encoding="utf-8")
        lines = [l for l in text.splitlines()
                 if "run_scan.sh premarket" in l and not l.startswith("#")]
        self.assertEqual([l.split()[:5] for l in lines], [["0", "22", "*", "*", "1-5"]])


# ---------------------------------------------------------------------------
# 非业绩 8-K 重大事件 (filings8k.py, 2026-11-16) — 只做提示, 不进门控
# ---------------------------------------------------------------------------

import filings8k as k8  # noqa: E402
import fulltext as ft  # noqa: E402

K8_CIK = 1234567


def _k8ev(acc, tier, items, filed="2026-10-05", snippet="On October 5, 2026, X.",
          form="8-K"):
    """scanner 侧用的 8-K 事件 (filings8k.events_for 的输出形状)。"""
    names = {**k8.URGENT_ITEMS, **k8.IMPORTANT_ITEMS, **k8.HEADLINE_ITEMS}
    return {"acc": acc, "form": form, "filed": filed, "accepted": f"{filed[5:]} 16:05 ET",
            "timing": "盘后", "items": items, "url": f"https://sec/{acc}.htm",
            "amend": form.endswith("/A"), "tier": tier,
            "labels": [(i, names.get(i, i), tier) for i in items], "cxo": False,
            "snippet": snippet, "body_missing": False}


def _doc8k(*sections):
    """[(item, title, body)] -> 一份像样的 8-K HTML (封面 + 条目 + 签名)。"""
    parts = ["<html><body><p>UNITED STATES SECURITIES AND EXCHANGE COMMISSION</p>",
             "<p>FORM 8-K</p><p>&#9744; Written communications pursuant to Rule 425</p>"]
    for item, title, body in sections:
        parts.append(f"<p><b>Item&#160;{item}</b> <b>{title}.</b></p><p>{body}</p>")
    parts.append("<p>SIGNATURES</p><p>Pursuant to the requirements ...</p></body></html>")
    return "".join(parts).encode()


def _subs8k(cik, entries):
    """entries: [(acc, filingDate, form, items, acceptanceDateTime, doc)] 新的在前。"""
    return {k8.SUBMISSIONS_URL.format(cik=cik): {"filings": {"recent": {
        "accessionNumber": [e[0] for e in entries],
        "filingDate": [e[1] for e in entries],
        "form": [e[2] for e in entries],
        "items": [e[3] for e in entries],
        "acceptanceDateTime": [e[4] for e in entries],
        "primaryDocument": [e[5] for e in entries]}, "files": []}}}


NVDA_502 = ("On November 11, 2026, the Board of Directors of NVIDIA Corporation accepted "
            "the resignation of Jen-Hsun Huang, as NVIDIA’s President, Chief Executive "
            "Officer and member of the Board, effective immediately. Following Mr. Huang’s "
            "resignation, the Board appointed Colette M. Kress to serve as interim CEO.")
# 2026-11-16 实测的误报样本: 会计官退休, 另一句才提到 CFO (MSTR 7/6)
MSTR_502 = ("Designation of Principal Accounting Officer As previously disclosed, on June 30, "
            "2026, Jeanine Montgomery, Strategy’s Vice President & Chief Accounting Officer, "
            "retired from Strategy. On June 29, 2026, the Board designated Andrew Kang, "
            "Strategy’s Executive Vice President & Chief Financial Officer, as principal "
            "accounting officer.")
# 2026-12-09 16:39 ET 实测的误报: 只有 5.02(e) 薪酬, 第二句回顾一个月前的辞职 (原文节选)
NVDA_502_COMP = (
    "(e) On December 7, 2026, the Compensation Committee, or the Committee, of the Board of "
    "Directors of NVIDIA Corporation, or the Company, approved certain compensation changes "
    "for the Company’s executive officers, as described below. Chief Executive Officer "
    "Compensation Jen-Hsun Huang, the Company’s President and Chief Executive Officer, "
    "resigned on November 11, 2026 due to his violations of the Company’s Code of Conduct "
    "and Conflict of Interest Policy. Upon his resignation, Mr. Huang forfeited all equity "
    "awards that were unvested. After Mr. Huang’s reinstatement as the Company’s President "
    "and Chief Executive Officer, the Committee determined, and Mr. Huang agreed, to reduce "
    "his annual base salary to $1. Other Executive Officer Retention Awards The Committee "
    "approved the grant, effective December 8, 2026, of retention awards of restricted "
    "stock units.")
RKLB_701 = ("On October 14, 2026, Rocket Lab Corporation (the “Company”) issued a press release "
            "providing an update relating to the development of its Neutron rocket. A copy of "
            "the press release is furnished as Exhibit 99.1. The information set forth under "
            "this Item 7.01 and in Exhibit 99.1 is not being filed for purposes of Section 18 "
            "of the Securities Exchange Act of 1934.")


class TestFulltext(unittest.TestCase):
    """8-K 全文 + 翻译 (fulltext.py, 2026-12-15)。"""

    # 照 KO 2026-12-14 那份的结构写: 标题在表格里、段内有源码换行、分页把句子切开
    DOC = """<html><head><style>p {x:1}</style></head><body><ix:header><p>hidden 123</p></ix:header>
<p>FORM 8-K</p><table><tr><td>Delaware</td><td>001-1</td></tr></table>
<table><tr><td><b>Item
   5.02.</b></td><td><p><b>Departure of
Directors.</b></p></td></tr></table><p>&nbsp;</p>
<p>On December 9, 2026, the <b>B</b>oard increased the size of
the Board to 13 members &amp; approved $2.0 billion under the</p><p>14</p>
<p>&#8220;Plan&#8221;.</p><p>The terms are:</p><div>&#8226;</div><div>first; and</div>
<p>(ii)second.</p>
<table><tr><td>For</td><td>Against</td></tr><tr><td>1,234</td><td>5</td></tr></table>
<p>Item 9.01 Exhibits</p><p>99.1 Press release</p>
<p>SIGNATURE</p><p>Pursuant to the requirements</p></body></html>""".encode()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.ev = _k8ev("a-1", "important", ["5.02"], filed="2026-12-14")
        self.calls: list[str] = []

    @staticmethod
    def _reply(rows):
        return {"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"translations": rows}, ensure_ascii=False)}}]}

    def _echo(self, payload, key, timeout):
        self.calls.append(payload["model"])
        rows = json.loads(payload["messages"][1]["content"])
        return self._reply([{"i": x["i"], "zh": "译: " + x["en"]} for x in rows])

    def _block(self, docs=None, post=None, key="k", evs=None):
        self.client = _FakeSec({}, docs if docs is not None else {"a-1.htm": self.DOC})
        with mock_attr(ft, "api_key", lambda: key), \
                mock_attr(ft, "models", lambda: ["big", "small"]):
            return "\n".join(ft.block([("KO", e) for e in evs or [self.ev]], self.client,
                                      self.dir, date(2026, 12, 14), post or self._echo))

    def test_body_paragraphs(self):
        self.assertEqual(ft.body_paragraphs(ft.paragraphs(self.DOC)), [
            "Item 5.02. Departure of Directors.",
            "On December 9, 2026, the Board increased the size of the Board to 13 members & "
            "approved $2.0 billion under the “Plan”.",
            "The terms are:", "• first; and", "(ii) second.", "For | Against", "1,234 | 5"])

    def test_introductory_note_is_kept(self):
        raw = (b"<p>FORM 8-K</p><p>Introductory Note</p><p>The real news.</p><p>Item 1.01 Entry</p>"
               b"<p>See the Introductory Note.</p><p>SIGNATURES</p>")
        self.assertEqual(ft.body_paragraphs(ft.paragraphs(raw))[:2],
                         ["Introductory Note", "The real news."])
        self.assertEqual(ft.body_paragraphs(["Explanatory Note", "no items at all"]), [])
        run_in = ["Explanatory Note. On May 23, the merger closed.", "Item 1.01 Entry"]
        self.assertEqual(ft.body_paragraphs(run_in), run_in)

    def test_layout_table_around_the_whole_page_still_splits(self):
        long = "Word " * 400
        raw = f"<table><tr><td><p>Item 8.01 Other</p><p>{long}</p><p>Second.</p></td></tr></table>"
        self.assertEqual(len(ft.body_paragraphs(ft.paragraphs(raw.encode()))), 3)

    def test_block_interleaves_and_caches(self):
        text = self._block()
        self.assertIn("### 🟠 KO 8-K 全文", text)
        self.assertIn("> **Item 5.02. Departure of Directors.**", text)
        self.assertIn("> The terms are:\n\n译: The terms are:", text)
        self.assertNotIn("⚠️", text)
        self.assertEqual(self.calls, ["big"])
        self.assertEqual(self._block(), text)           # 重发: 不再取原文、不再付翻译钱
        self.assertEqual((self.calls, self.client.requests), (["big"], 0))

    def test_no_key_keeps_english(self):
        text = self._block(key="")
        self.assertIn("> The terms are:", text)
        self.assertIn("没配翻译", text)
        self.assertEqual(self.calls, [])

    def test_fallback_model_then_english_only(self):
        def first_fails(payload, key, timeout):
            if payload["model"] == "big":
                raise _urlerr.URLError("down")
            return self._echo(payload, key, timeout)
        self.assertIn("译: The terms are:", self._block(post=first_fails))
        self.assertEqual(self.calls, ["small"])
        (self.dir / ft.CACHE_NAME).unlink()

        def all_fail(payload, key, timeout):
            raise TimeoutError
        text = self._block(post=all_fail)
        self.assertIn("翻译没全部完成 (big: TimeoutError; small: TimeoutError)", text)
        self.assertIn("> The terms are:", text)
        self.assertEqual(json.loads((self.dir / ft.CACHE_NAME).read_text(encoding="utf-8")), {})

    def test_dropped_connection_or_odd_reply_keeps_english(self):
        import http.client

        def cut(payload, key, timeout):
            raise http.client.IncompleteRead(b"")
        for post in (cut, lambda *a: {"choices": ["?"]}, lambda *a: {"choices": []}):
            self.assertIn("> The terms are:", self._block(post=post))

    def test_batches_keep_order_and_fail_separately(self):
        paras = [f"para {i} " + "x" * ft.BATCH_CHARS for i in range(4)]

        def one_bad(payload, key, timeout):
            if "para 2" in payload["messages"][1]["content"]:
                raise _urlerr.URLError("down")
            return self._echo(payload, key, timeout)
        with mock_attr(ft, "models", lambda: ["big"]):
            zh, why = ft.translate(paras, "k", ft.time.monotonic() + 60, one_bad)
        self.assertEqual(zh, [f"译: {p}" if i != 2 else None for i, p in enumerate(paras)])
        self.assertIn("URLError", why)

    def test_deadline_stops_translating(self):
        with self.assertRaises(ft.TranslateError):
            ft.translate_batch(["a"], "k", deadline=0.0, post=self._echo)
        self.assertEqual(self.calls, [])

    def test_misaligned_reply_is_rejected(self):
        for rows in ([{"i": 1, "zh": "甲"}], [{"i": 1, "zh": "甲"}, {"i": 1, "zh": "乙"}],
                     [{"i": 1, "zh": "甲"}, {"i": 2, "zh": " "}],
                     [{"i": 1, "zh": "甲"}, {"i": 2, "zh": "乙"}, {"i": 2, "zh": "丙"}]):
            with self.assertRaises(ft.TranslateError):
                ft.parse_reply(self._reply(rows), 2)
        self.assertEqual(ft.parse_reply(self._reply([{"i": 2, "zh": "乙"}, {"i": 1, "zh": "甲"}]), 2),
                         ["甲", "乙"])

    def test_wrong_number_is_flagged(self):
        self.assertEqual(ft.missing_numbers("$2.0 billion, 1,234 shares, 13 members",
                                            "20 亿美元 ($2.0 billion)、1234 股、12 名"), ["13"])
        text = "\n".join(ft.render("KO", self.ev, ["13 members."], ["12 名成员。"]))
        self.assertIn("译文里没找到原文的数字 13", text)

    def test_limits_and_scope(self):
        self.assertEqual(ft.clip(["aaa", "bbb", "c"], 6), (["aaa", "bbb"], 1))
        self.assertIn("还有 2 段没放下", "\n".join(ft.render("KO", self.ev, [], [], 2)))
        off = dict(self.ev, src="offering", form="424B5")
        self.assertEqual(self._block(evs=[off, _k8ev("a-2", "headline", ["8.01"])]), "")
        self.assertIn("全文没取到 (KeyError)", self._block(docs={}))
        self.assertIn("没认出正文", self._block(docs={"a-1.htm": b"<p>nothing</p>"}))

    def test_foreign_text_cannot_inject_markdown(self):
        out = sc.md_to_email_html("\n".join(ft.render(
            "KO", self.ev, ["see [x](https://evil.example) **now** <img src=x>"], ["# 标题 | 表"])))
        self.assertNotIn('href="https://evil', out)
        self.assertNotIn("<img", out)
        self.assertNotIn("<h1", out)


class TestFilings8kParse(unittest.TestCase):

    def test_classify_tiers(self):
        self.assertIsNone(k8.classify(["2.02", "9.01"], {}))      # 业绩 = 不显示
        self.assertIsNone(k8.classify(["5.07"], {}))
        self.assertEqual(k8.classify(["7.01", "8.01", "9.01"], {})["tier"], "headline")
        self.assertEqual(k8.classify(["1.01", "7.01"], {})["tier"], "important")
        self.assertEqual(k8.classify(["8.01", "4.02"], {})["tier"], "urgent")
        c = k8.classify(["1.01", "2.03", "9.01"], {})
        self.assertEqual([i for i, _n, _l in c["labels"]], ["1.01", "2.03"])

    def test_502_ceo_cfo_departure_same_sentence_only(self):
        c = k8.classify(["5.02"], {"5.02": NVDA_502})
        self.assertEqual((c["tier"], c["cxo"]), ("urgent", True))
        self.assertEqual(c["labels"][0][1], "CEO/CFO 离任")
        # 离任的是会计官, CFO 在另一句 —— 不升级
        self.assertEqual(k8.classify(["5.02"], {"5.02": MSTR_502})["tier"], "important")
        # 新董事履历里"曾任某公司 CEO" (AMZN 9/9 实测)
        amzn = ("On September 8, 2026, the Board elected Kevin R. Mandia as a director. "
                "Mr. Mandia has served as Chief Executive Officer of Armadin, Inc. since 2025.")
        self.assertEqual(k8.classify(["5.02"], {"5.02": amzn})["tier"], "important")
        # 正文没取到: 没法判断, 按 🟠
        self.assertEqual(k8.classify(["5.02"], None)["tier"], "important")

    def test_502_recap_of_old_departure_is_not_urgent(self):
        # 12-09 交的那份: 回顾 11-11 辞职 (早于申报日 10 天以上) —— 不升 🔴
        c = k8.classify(["5.02"], {"5.02": NVDA_502_COMP}, "2026-12-09")
        self.assertEqual((c["tier"], c["cxo"]), ("important", False))
        self.assertEqual(c["labels"][0][1], "高管薪酬")
        # 摘要用复任那句, 不用"批准了某些薪酬变动"的第一句
        s = k8.pick_snippet(c["labels"], {"5.02": NVDA_502_COMP}, c["hit"])
        self.assertTrue(s.startswith("After Mr. Huang’s reinstatement"), s)
        # 11-11 当时那份 (11-13 交): 照样 🔴, 摘要是触发的那句
        c = k8.classify(["5.02"], {"5.02": NVDA_502}, "2026-11-13")
        self.assertEqual(c["tier"], "urgent")
        s = k8.pick_snippet(c["labels"], {"5.02": NVDA_502}, c["hit"])
        self.assertIn("accepted the resignation of Jen-Hsun Huang", s)
        # 没给申报日 (旧调用) = 只认 previously, 行为同以前
        self.assertEqual(k8.classify(["5.02"], {"5.02": NVDA_502_COMP})["tier"], "urgent")

    def test_502_recap_rules(self):
        self.assertTrue(k8.is_recap("As previously disclosed, the CFO resigned.", None))
        self.assertTrue(k8.is_recap("He resigned as CEO on November 11, 2026.", "2026-12-09"))
        # 申报日前 10 天以内 = 本次事件 (4 个工作日 + 假日余量)
        self.assertFalse(k8.is_recap("He resigned as CEO on November 30, 2026.", "2026-12-09"))
        # 有一个日期是新的 (将来生效) 就不算回顾
        self.assertFalse(k8.is_recap("On November 2, 2026 the CFO notified us that she will "
                                     "resign effective December 31, 2026.", "2026-12-09"))
        self.assertFalse(k8.is_recap("The CEO resigned.", "2026-12-09"))   # 没写日期
        self.assertFalse(k8.is_recap("He resigned on Foo 1, 2026.", "bad-date"))

    def test_502_comp_only_detection(self):
        self.assertTrue(k8.comp_only_502(NVDA_502_COMP))
        self.assertFalse(k8.comp_only_502("(b) On May 1, the CFO resigned. (e) Bonus."))
        self.assertFalse(k8.comp_only_502(NVDA_502))           # 没有段落标号
        self.assertEqual(k8.classify(["5.02"], {"5.02": MSTR_502}, "2026-07-06")["labels"][0][1],
                         "高管/董事变动")

    def test_parse_items_mute(self):
        self.assertEqual(k8.parse_items("7.01,8.01,9.01", ("7.01", "8.01")), ["9.01"])
        self.assertEqual(k8.parse_items("", ()), [])
        self.assertIsNone(k8.classify(k8.parse_items("7.01,8.01", ("7.01", "8.01")), {}))

    def test_item_sections_skip_inline_refs_and_cut_signature(self):
        text = k8.html_text(_doc8k(("7.01", "Regulation FD Disclosure", RKLB_701),
                                   ("8.01", "Other Events", "On October 14, 2026, foo.")))
        secs = k8.item_sections(text)
        self.assertEqual(set(secs), {"7.01", "8.01"})
        # "under this Item 7.01" 是句中引用, 不能把 7.01 切成后半截套话
        self.assertIn("Neutron rocket", secs["7.01"])
        self.assertNotIn("SIGNATURES", secs["8.01"])
        self.assertNotIn("Item 8.01", secs["7.01"])

    def test_heading_after_lowercase_sentence_end_is_a_heading(self):
        text = "Item 7.01 Regulation FD. On X, a thing in any such filing. Item 8.01 Other Events. On Y, b."
        secs = k8.item_sections(text)
        self.assertEqual(set(secs), {"7.01", "8.01"})
        self.assertTrue(secs["8.01"].startswith("Other Events"))

    def test_snippet_strips_title_boilerplate(self):
        body = k8.item_sections(k8.html_text(
            _doc8k(("7.01", "Regulation FD Disclosure", RKLB_701))))["7.01"]
        s = k8.snippet(body, "7.01")
        self.assertTrue(s.startswith("On October 14, 2026, Rocket Lab"), s)
        self.assertNotIn("Section 18", s)
        self.assertNotIn("Exhibit 99.1", s)
        # 公司写法与官方标题有出入 (少 Definitive) 也去得掉
        self.assertTrue(k8.snippet("Entry into a Material Agreement. On June 25, 2026, X closed.",
                                   "1.01").startswith("On June 25"))
        # 标题后紧跟的正文首词不能被吃掉
        self.assertTrue(k8.snippet("Other Events. Other matters were approved.", "8.01")
                        .startswith("Other matters"))

    def test_snippet_initials_headings_and_exhibit_only(self):
        s = k8.snippet("(b) On November 4, 2026, Emma N. Walmsley, a director, informed the "
                       "Company of her decision not to stand for re-election.", "5.02")
        self.assertIn("Emma N. Walmsley, a director", s)
        # 短小标题并入下一句, 不单独成摘要
        s = k8.snippet("Chief Financial Officer Transition; On October 26, 2026, Andrew Kang "
                       "informed the Company of his intention to resign.", "5.02")
        self.assertIn("Andrew Kang", s)
        # 只有"幻灯片作为附件随附"一句: 不去掉 (COHR 7.01 实测), 别留空
        s = k8.snippet("A slide presentation regarding the results is furnished as Exhibit 99.2. "
                       "The information shall not be deemed filed for purposes of Section 18.",
                       "7.01")
        self.assertTrue(s.startswith("A slide presentation"))
        long = "On X, " + "word " * 100
        self.assertTrue(k8.snippet(long, "8.01").endswith("…"))
        self.assertLessEqual(len(k8.snippet(long, "8.01")), k8.SNIPPET_CHARS + 1)

    def test_accepted_time_is_utc(self):
        # SOFI 业绩 8-K 2026-10-27T11:02:59.000Z = 07:02 EDT 盘前 (实测)
        self.assertEqual(k8.accepted_et("2026-10-27T11:02:59.000Z"), "10-27 07:02 ET")
        self.assertEqual(k8.timing_label("2026-10-27T11:02:59.000Z"), "盘前")
        self.assertEqual(k8.timing_label("2026-11-12T21:27:00.000Z"), "盘后")   # 16:27 EST
        self.assertEqual(k8.timing_label("2026-11-12T15:00:00.000Z"), "盘中")
        self.assertEqual(k8.accepted_et(""), "")

    def test_event_line(self):
        e = _k8ev("a", "urgent", ["4.02"], form="8-K/A")
        line = k8.event_line("SOFI", e, new=True)
        self.assertTrue(line.startswith("- 🔴 🆕 **SOFI** 8-K/A (修正): 4.02 以前的财报不可依赖"))
        self.assertIn("[原文](https://sec/a.htm)", line)
        miss = dict(_k8ev("b", "important", ["5.02"]), snippet="", body_missing=True)
        self.assertIn("正文未取到(没法判断是否 CEO/CFO 离任)", k8.event_line("SOFI", miss))


class TestFilings8kRun(unittest.TestCase):
    TODAY = date(2026, 11, 16)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.subs = _subs8k(K8_CIK, [
            ("a-5", "2026-11-14", "8-K", "5.02", "2026-11-14T13:52:00.000Z", "e.htm"),
            ("a-4", "2026-11-13", "8-K", "2.02,9.01", "2026-11-13T21:05:00.000Z", "d.htm"),
            ("a-3", "2026-11-12", "4", "", "2026-11-12T22:00:00.000Z", "f4.xml"),
            ("a-2", "2026-11-11", "8-K", "7.01,8.01,9.01", "2026-11-11T21:30:00.000Z", "b.htm"),
            ("a-1", "2026-11-02", "8-K", "1.01", "2026-11-02T21:00:00.000Z", "a.htm")])
        self.docs = {"e.htm": _doc8k(("5.02", "Departure of Directors or Certain Officers",
                                      NVDA_502)),
                     "b.htm": _doc8k(("7.01", "Regulation FD Disclosure", RKLB_701))}

    def tearDown(self):
        self.tmp.cleanup()

    def _client(self, subs=None, docs=None, **kw):
        return _FakeSec(subs or self.subs, self.docs if docs is None else docs,
                        tickers={"0": {"ticker": "NVDA", "cik_str": K8_CIK}}, **kw)

    def _run(self, client, **kw):
        return k8.run(["NVDA"], self.TODAY, data_dir=self.dir, client=client, **kw)

    def test_events_window_and_fetch_only_what_is_shown(self):
        c = self._client()
        info = self._run(c)["by_symbol"]["NVDA"]
        # 2.02 不显示、Form 4 不是 8-K、a-1 在 7 天窗口外
        self.assertEqual([e["acc"] for e in info["events"]], ["a-5", "a-2"])
        self.assertEqual([e["tier"] for e in info["events"]], ["urgent", "headline"])
        self.assertEqual(info["events"][0]["timing"], "盘前")
        self.assertTrue(info["events"][1]["snippet"].startswith("On October 14, 2026"))
        # 代码表 + submissions + 2 份正文 (2.02 那份不拉)
        self.assertEqual(c.requests, 4)
        self.assertEqual({e["acc"] for e in info["new"]}, {"a-5", "a-2"})
        self.assertFalse(info["foreign"])
        c2 = self._client(docs={})                  # 第二次: 正文走缓存
        self._run(c2)
        self.assertEqual(c2.requests, 1)

    def test_seen_only_after_mark(self):
        out = self._run(self._client())
        self.assertFalse((self.dir / k8.SEEN_NAME).exists())
        self.assertEqual(k8.mark_seen(out, self.TODAY, self.dir), 2)
        again = self._run(self._client())["by_symbol"]["NVDA"]
        self.assertEqual(again["new"], [])
        self.assertEqual(len(again["events"]), 2)   # 报告照常列, 只是不带 🆕

    def test_mute(self):
        info = self._run(self._client(), mutes={"NVDA": ["7.01", "8.01"]})["by_symbol"]["NVDA"]
        self.assertEqual([e["acc"] for e in info["events"]], ["a-5"])

    def test_body_failure_is_reported_not_swallowed(self):
        info = self._run(self._client(docs={"b.htm": self.docs["b.htm"]}))
        # e.htm 拉不到 (KeyError 不是网络错 —— 用网络错模拟)
        self.assertIn("error", info["by_symbol"]["NVDA"])

        class Flaky(_FakeSec):
            def get(self, url):
                if url.endswith("e.htm"):
                    self._hit(url)
                    raise _urlerr.URLError("timeout")
                return super().get(url)
        c = Flaky(self.subs, self.docs, tickers={"0": {"ticker": "NVDA", "cik_str": K8_CIK}})
        info = self._run(c)["by_symbol"]["NVDA"]
        e = info["events"][0]
        self.assertEqual((e["tier"], e["body_missing"]), ("important", True))
        self.assertEqual(info["missing"], 1)
        # 没拉到的不进缓存, 下次重拉
        cache = json.loads((self.dir / k8.CACHE_NAME).read_text(encoding="utf-8"))
        self.assertNotIn("a-5", cache)

    def test_sec_down_degrades_every_symbol(self):
        out = self._run(self._client(fail=True))
        self.assertIn("SEC 代码表取数失败", out["by_symbol"]["NVDA"]["error"])

    def test_foreign_issuer(self):
        subs = _subs8k(K8_CIK, [("t-1", "2026-11-10", "6-K", "", "2026-11-10T10:00:00.000Z",
                                 "t.htm")])
        info = self._run(self._client(subs=subs))["by_symbol"]["NVDA"]
        self.assertTrue(info["foreign"])
        self.assertEqual(info["events"], [])

    def test_disabled_without_email(self):
        with mock_env("SEC_EMAIL", None):
            out = k8.run(["NVDA"], self.TODAY, data_dir=self.dir)
        self.assertEqual((out["enabled"], out["reason"]), (False, "未配置 SEC_EMAIL"))

    def test_sec_client_memoizes_submissions_only(self):
        c = ins.SecClient("a@b.c", gap=0)
        hits = []
        c.get = lambda url: hits.append(url) or b"{}"
        sub = k8.SUBMISSIONS_URL.format(cik=1)
        c.get_json(sub), c.get_json(sub)
        c.get_json(ins.TICKERS_URL), c.get_json(ins.TICKERS_URL)
        self.assertEqual(hits, [sub, ins.TICKERS_URL, ins.TICKERS_URL])


class TestScanner8k(unittest.TestCase):
    """scanner 侧: 配置校验、报告段、🔴 的票据提示、模块异常降级。"""

    def _results(self, infos: dict):
        return [{"symbol": s_, "notes": [], "8k": info} for s_, info in infos.items()]

    def test_mute_8k_config_validation(self):
        with tempfile.TemporaryDirectory() as d:
            p_ = Path(d) / "w.toml"
            p_.write_text('[tickers.MSTR]\nmute_8k = ["7.01", "8.01"]\n', encoding="utf-8")
            _s, t = sc.load_config(p_)
            self.assertEqual(t["MSTR"]["mute_8k"], ["7.01", "8.01"])
            p_.write_text('[tickers.MSTR]\nmute_8k = ["7.1"]\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "mute_8k"):
                sc.load_config(p_)
            p_.write_text('[tickers.MSTR]\nmute_8k = "7.01"\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "mute_8k"):
                sc.load_config(p_)

    def test_block_order_new_marks_and_status(self):
        u, i, h = (_k8ev("u", "urgent", ["4.02"], filed="2026-11-10"),
                   _k8ev("i", "important", ["1.01"], filed="2026-11-14"),
                   _k8ev("h", "headline", ["8.01"], filed="2026-11-15"))
        res = self._results({
            "AAA": {"events": [h, i], "new": [i], "missing": 0, "foreign": False},
            "BBB": {"events": [u], "new": [], "missing": 1, "foreign": False},
            "TSM": {"events": [], "new": [], "missing": 0, "foreign": True},
            "CCC": {"error": "取数失败: URLError: x"}})
        lines = sc.k8_block(res, {"enabled": True})
        body = "\n".join(lines)
        self.assertEqual(lines[0], "## 重大事件 8-K / 增发 / 13D (近 7 天)")
        order = [l for l in lines if l.startswith("- 🔴") or l.startswith("- 🟠")
                 or l.startswith("- ⚪")]
        self.assertEqual([l.split("**")[1] for l in order], ["BBB", "AAA", "AAA"])
        self.assertTrue(order[1].startswith("- 🟠 🆕 **AAA**"))
        self.assertFalse(order[0].startswith("- 🔴 🆕"))
        self.assertIn("8-K 数据获取失败: CCC", body)
        self.assertIn("8-K 正文 / 招股书封面没拉全: BBB", body)
        self.assertIn("TSM: 外国发行人交 6-K", body)

    def test_block_empty_disabled_and_off(self):
        self.assertIn("- 无", sc.k8_block(self._results({"A": {"events": [], "new": []}}),
                                          {"enabled": True}))
        self.assertIn("8-K 数据未启用", "\n".join(
            sc.k8_block([], {"enabled": False, "reason": "未配置 SEC_EMAIL"})))
        self.assertEqual(sc.k8_block([], None), [])

    def test_attach_adds_urgent_note_and_degrades(self):
        tickers = {"SOFI": dict(sc.TICKER_DEFAULTS, mute_8k=["8.01"]),
                   "QQQ": {**sc.TICKER_DEFAULTS, "kind": "index"}}
        seen_kw = {}

        def fake(symbols, today, **kw):
            seen_kw.update(kw, symbols=symbols)
            return {"enabled": True, "requests": 0, "by_symbol": {"SOFI": {
                "events": [_k8ev("u", "urgent", ["2.06"], filed="2026-11-12")],
                "new": [], "missing": 0, "foreign": False}}}
        res = [{"symbol": "SOFI", "notes": []}, {"symbol": "QQQ", "notes": []}]
        with mock_attr(sc.filings8k, "run", fake):
            sc.attach_8k(res, tickers, date(2026, 11, 16))
        self.assertEqual(seen_kw["symbols"], ["SOFI"])            # ETF/指数不查
        self.assertEqual(seen_kw["mutes"], {"SOFI": ["8.01"]})
        self.assertEqual(res[0]["notes"], ["🔴 近 7 天有重大 8-K: 资产减值 (申报 11-12) "
                                           "— 新开 CSP/LEAP 前先读原文"])
        self.assertIsNone(res[1]["8k"])
        self.assertEqual(seen_kw["prices"], {})

        # 增发折股的现价: 扫描用 tech 快照, 晚间检查用日线 (last_closes), tech 优先
        hist = {"SOFI": pd.DataFrame({"Close": [10.0, 12.5, float("nan")]}),
                "BAD": None}
        self.assertEqual(sc.last_closes(hist), {"SOFI": 12.5})
        res = [{"symbol": "SOFI", "notes": [], "tech": {"close": 13.0}}]
        with mock_attr(sc.filings8k, "run", fake):
            sc.attach_8k(res, tickers, date(2026, 11, 16), prices={"SOFI": 12.5, "X": 1.0})
        self.assertEqual(seen_kw["prices"], {"SOFI": 13.0, "X": 1.0})

        def boom(*a, **kw):
            raise RuntimeError("bug")
        res = [{"symbol": "SOFI", "notes": []}]
        with mock_attr(sc.filings8k, "run", boom):
            meta = sc.attach_8k(res, {"SOFI": dict(sc.TICKER_DEFAULTS)}, date(2026, 11, 16))
        self.assertIn("8-K 模块异常", res[0]["8k"]["error"])
        self.assertIn("8-K 数据获取失败", "\n".join(sc.k8_block(res, meta)))

    def test_email_card_colors(self):
        self.assertEqual(sc._mark_style("🟠 🆕 **AAA** 8-K"), sc._MARK_COLORS["🟠"])

    def test_email_links_clickable_http_only(self):
        out = sc._md_inline("**AAA** 8-K — x [原文](https://www.sec.gov/a/b.htm)")
        self.assertIn('<a href="https://www.sec.gov/a/b.htm"', out)
        self.assertIn(">原文</a>", out)
        self.assertNotIn("](", out)
        self.assertNotIn("<a ", sc._md_inline("[x](javascript:alert(1))"))


class TestFilings8kMain(unittest.TestCase):
    """main(): 两个模式都出 8-K 段; "已报过"只在定时扫描写报告后记; --no-8k 不拉。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.reports, self.data = root / "reports", root / "data"
        self.calls = []

        def fake_run(symbols, today, **kw):
            self.calls.append(kw)
            ev = _k8ev("k-9", "important", ["1.01"], filed="2026-11-14")
            return {"enabled": True, "reason": None, "requests": 1, "by_symbol": {
                "SOFI": {"cik": 1, "events": [ev], "new": [ev], "missing": 0,
                         "foreign": False}}}
        tickers = {"SOFI": dict(sc.TICKER_DEFAULTS)}
        self.patches = [
            mock_attr(sc, "REPORTS", self.reports), mock_attr(sc, "DATA", self.data),
            mock_attr(sc, "IV_HISTORY", self.data / "iv_history.csv"),
            mock_attr(sc, "OPTFLOW_HISTORY", self.data / "optflow_history.csv"),
            mock_attr(sc, "load_config", lambda: (dict(sc.SETTINGS_DEFAULTS), dict(tickers))),
            mock_attr(sc, "fetch_regime", lambda s: dict(TestRenderOpenZoneAlert.REGIME)),
            mock_attr(sc, "batch_history", lambda syms: {s_: None for s_ in syms}),
            mock_attr(sc, "market_is_live", lambda: True),
            mock_attr(sc, "next_earnings", lambda tk: None),
            mock_attr(sc, "load_state", lambda: {}),
            mock_attr(sc, "save_state", lambda st: None),
            mock_attr(sc, "append_journal", lambda rows, path=None: 0),
            mock_attr(sc.filings8k, "run", fake_run)]
        for p_ in self.patches:
            p_.__enter__()

    def tearDown(self):
        for p_ in reversed(self.patches):
            p_.__exit__()
        self.tmp.cleanup()

    def _main(self, *argv):
        import contextlib
        with mock_attr(sys, "argv", ["scanner.py", "--no-insider", "--no-options",
                                     "--no-revisions", "--no-mnav", "--no-shortside",
                                     "--no-btcratio", *argv]), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            return sc.main()

    def _seen(self):
        p_ = self.data / k8.SEEN_NAME
        return json.loads(p_.read_text(encoding="utf-8")) if p_.exists() else {}

    def _scheduled(self, mode, hm):
        t = datetime(2026, 11, 16, *hm, tzinfo=sc.ET)

        class FakeDT(datetime):
            @classmethod
            def now(cls, tz=None):
                return t
        return mock_attr(sc, "datetime", FakeDT)

    def test_close_and_open_have_block_and_mark_seen(self):
        for mode, hm in (("close", (15, 45)), ("open", (9, 45))):
            with self._scheduled(mode, hm):
                self.assertEqual(self._main("--mode", mode), 0)
            md = next(self.reports.glob(f"*-{mode}.md")).read_text(encoding="utf-8")
            self.assertIn("## 重大事件 8-K / 增发 / 13D (近 7 天)", md)
            self.assertIn("**SOFI** 8-K: 1.01 签订重大协议", md)
        self.assertIn("k-9", self._seen())

    def test_manual_does_not_mark_and_flag_skips(self):
        self.assertEqual(self._main("--mode", "close", "--force"), 0)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self._seen(), {})
        self.assertEqual(self._main("--mode", "close", "--force", "--no-8k"), 0)
        self.assertEqual(len(self.calls), 1)

    def test_alert_reasons_persisted_with_report(self):
        # 8-K🟠 (1.01) 不响 -> 不写 .alert
        with self._scheduled("close", (15, 45)):
            self.assertEqual(self._main("--mode", "close"), 0)
        self.assertFalse(any(self.reports.glob("*.alert")))
        off = dict(_k8ev("o-1", "important", [], filed="2026-11-14"), src="offering",
                   labels=[("", "ATM 新额度", "important")])
        with mock_attr(sc.filings8k, "run", lambda symbols, today, **kw: {
                "enabled": True, "reason": None, "requests": 1, "by_symbol": {
                    "SOFI": {"cik": 1, "events": [off], "new": [off], "missing": 0,
                             "foreign": False}}}), self._scheduled("open", (9, 45)):
            self.assertEqual(self._main("--mode", "open"), 0)
        alert = next(self.reports.glob("*-open.alert")).read_text(encoding="utf-8")
        self.assertEqual(alert, "增发🟠 SOFI")



# ---------------------------------------------------------------------------
# 增发 / 融资申报 (offerings.py + filings8k 融资公告, 2026-11-28) — 只做提示
# 样本按 2026-11-28 实测的真实封面 / 8-K 写法缩写
# ---------------------------------------------------------------------------

import offerings as of  # noqa: E402

_REG = "Filed Pursuant to Rule 424(b)(5) Registration No. 333-296395 "
COVER_PRICED = ("Filed pursuant to Rule 424(b)(3) Registration Statement No. 333-289046 "
                "Prospectus Supplement (To prospectus dated July 29, 2025) 54,545,454 Shares "
                "SOFI TECHNOLOGIES, INC. Common Stock We are offering 54,545,454 shares of our "
                "common stock. The public offering price is $27.50 per share. On December 4, "
                "2025, the last reported sale price of our common stock on Nasdaq was $29.60 "
                "per share.")
COVER_PRELIM_EQ = (_REG + "The information contained in this preliminary prospectus supplement "
                   "is not complete and may be changed. SUBJECT TO COMPLETION, DATED JUNE 1, 2026 "
                   "PRELIMINARY PROSPECTUS SUPPLEMENT (To Prospectus dated June 1, 2026) "
                   "$15,000,000,000 Alphabet Inc. Class A Common Stock Class C Capital Stock")
COVER_PRELIM_DEBT = (_REG + "The information contained in this preliminary prospectus supplement "
                     "is not complete and may be changed. SUBJECT TO COMPLETION, DATED NOVEMBER 19, "
                     "2026 PRELIMINARY PROSPECTUS SUPPLEMENT (To Prospectus dated June 1, 2026) "
                     "C$ Alphabet Inc. C$ Floating Rate Notes due 20 C$ % Notes due 20")
COVER_ATM = ("Filed Pursuant to Rule 424(b)(5) Registration Statement No. 333-285707 Prospectus "
             "Supplement (To Prospectus dated March 11, 2025) Rocket Lab Corporation Up to "
             "$3,000,000,000 Common Stock We have entered into an equity distribution agreement "
             "with BofA Securities, Inc. as sales agents relating to shares of our common stock.")
COVER_ATM_AMEND = ("Filed Pursuant to Rule 424(b)(5) Registration No. 333-296395 PROSPECTUS "
                   "SUPPLEMENT (To Prospectus dated June 1, 2026) Up to $40,000,000,000 Alphabet "
                   "Inc. Class A Common Stock We have entered into an equity distribution agreement "
                   "with managers, as amended from time to time. This Supplement is being filed to "
                   "reflect the addition of BofA Securities, Inc. as a manager.")
# MSTR 3/23 新开的 $21B 普通股 ATM: 正文提到销售协议以前的修订, 不是这份在修订
COVER_ATM_MSTR = ("Filed Pursuant to Rule 424(b)(5) Registration No. 333-284510 PROSPECTUS "
                  "SUPPLEMENT (To Prospectus Supplement Dated November 4, 2025, as supplemented by "
                  "Supplement No. 1 thereto dated March 23, 2026, and Prospectus Dated January 27, "
                  "2025) CLASS A COMMON STOCK ANNEX Up to $21,000,000,000 Class A Common Stock We "
                  "have entered into an Omnibus Sales Agreement with TD Securities (USA) LLC "
                  "relating to shares of our class A common stock and shares of several series of "
                  "our preferred stock, as amended by Amendment No. 1 to Omnibus Sales Agreement, "
                  "dated February 19, 2026.")
COVER_MANDATORY = (_REG + "PROSPECTUS SUPPLEMENT (To Prospectus dated June 1, 2026) 167,500,000 "
                   "Series A Depositary Shares Each Representing a 1/20th Interest in a Share of "
                   "6.25% Series A Mandatory Convertible Preferred Stock Alphabet Inc.")
COVER_DEBT = (_REG + "PROSPECTUS SUPPLEMENT (To Prospectus dated June 1, 2026) $25,000,000,000 "
              "Alphabet Inc. $750,000,000 Floating Rate Notes due 2028 $1,250,000,000 4.500% "
              "Notes due 2028")
COVER_RESALE = ("Filed Pursuant to Rule 424(b)(7) Registration No. 333-285707 PROSPECTUS "
                "SUPPLEMENT (To Prospectus dated March 11, 2025) 2,277,002 Shares Common Stock "
                "This prospectus supplement relates to the resale by the selling stockholders "
                "referenced in this prospectus supplement of up to 2,277,002 shares of our "
                "common stock.")
COVER_MERGER = ("Filed pursuant to Rule 424(b)(3) Registration No. 333-298287 TRANSACTION "
                "PROPOSED—YOUR VOTE IS VERY IMPORTANT Dear Stockholders of Iridium Communications "
                "Inc.: On June 28, 2026, Iridium entered into an agreement with Rocket Lab. Shares "
                "of Rocket Lab common stock will be issued in the merger.")
COVER_TWO_CLASS = (_REG + "PROSPECTUS SUPPLEMENT (To Prospectus dated June 1, 2026) Alphabet Inc. "
                   "Class A Common Stock Class C Capital Stock We are offering 25,459,689 shares of "
                   "our Class A Common Stock and 25,459,689 shares of our Class C Capital Stock.")


def _offer(text, form="424B5", filed="2026-06-04"):
    return of.classify(form, of.summarize(text), filed)


class TestOfferingsClassify(unittest.TestCase):

    def test_priced_offering(self):
        tier, label, detail = _offer(COVER_PRICED, "424B3", "2025-12-05")
        self.assertEqual((tier, label), ("important", "定价增发"))
        self.assertIn("5,455 万股 @ $27.50", detail)
        self.assertIn("较前收 $29.60 -7.1%", detail)
        self.assertIn("≈ $1.5B", detail)

    def test_preliminary_equity_vs_debt(self):
        # 初步版声明里有 "not complete" —— 发股发债都拒收成 preliminary, 按标题再分
        tier, label, detail = _offer(COVER_PRELIM_EQ)
        self.assertEqual((tier, label), ("important", "增发启动 (初步招股书, 未定价)"))
        self.assertTrue(detail.startswith("$15B"), detail)
        self.assertEqual(_offer(COVER_PRELIM_DEBT)[:2], ("headline", "发债启动 (初步版, 不稀释)"))

    def test_atm_new_amend_and_agreement_reference(self):
        self.assertEqual(_offer(COVER_ATM), ("important", "ATM 新额度 (按市价陆续卖)", "上限 $3B"))
        self.assertEqual(_offer(COVER_ATM_AMEND)[:2], ("headline", "ATM 修订 (不是新额度)"))
        # "as amended by Amendment No. 1 to Omnibus Sales Agreement" 不是这份在修订
        tier, label, detail = _offer(COVER_ATM_MSTR)
        self.assertEqual((tier, label), ("important", "ATM 新额度 (按市价陆续卖)"))
        self.assertIn("$21B", detail)

    def test_amendment_title_and_boilerplate(self):
        self.assertTrue(of.is_amendment(
            "Filed Pursuant to Rule 424(b)(5) Registration No. 333-284510 SUPPLEMENT NO. 2 DATED "
            "NOVEMBER 2, 2026 (To the Series A Perpetual Stretch Preferred Stock Annex)"))
        # 每份补充都有的套话 (SOFI 12/5 那份是新增发)
        self.assertFalse(of.is_amendment(
            "Filed pursuant to Rule 424(b)(3) Registration No. 333-289046 Prospectus Supplement "
            "We are offering shares. This prospectus supplement updates, amends and supplements "
            "the prospectus dated July 29, 2025."))

    def test_mandatory_convertible_debt_resale_merger(self):
        self.assertEqual(_offer(COVER_MANDATORY), ("important", "强制可转换优先股发行", "1.68 亿份"))
        self.assertEqual(_offer(COVER_DEBT), ("headline", "发债 (不稀释)", "$25B"))
        self.assertEqual(_offer(COVER_RESALE, "424B7")[:2],
                         ("headline", "转售登记 / 计划 (公司不收钱)"))
        self.assertEqual(_offer(COVER_MERGER, "424B3")[:2], ("headline", "并购发股说明书"))

    def test_unpriced_equity_is_not_dropped(self):
        # GOOG 6/4: parse_cover 没解析出价格 (no_price), 但发的是股票 —— 照样 🟠, A + C 两类加总
        tier, label, detail = _offer(COVER_TWO_CLASS)
        self.assertEqual((tier, label), ("important", "股票发行"))
        self.assertIn("5,092 万股", detail)

    def test_shelf_and_missing_cover(self):
        self.assertIn("424B8", of.FORMS)        # 补交的招股书也要看 (PR #37 评审)
        self.assertEqual(_offer(COVER_ATM, "424B8")[0], "important")
        self.assertEqual(of.classify("S-3ASR", None, "2026-06-01")[:2], ("headline", "储架注册"))
        tier, _l, detail = of.classify("424B5", None, "2026-06-01")
        self.assertEqual(tier, "headline")
        self.assertIn("封面没取到", detail)

    def test_formatters(self):
        self.assertEqual(of.money(1_944_369_826), "$1.94B")
        self.assertEqual(of.money(749_400_000), "$749.4M")
        self.assertEqual(of.money(6e9, "C$"), "C$6B")
        self.assertEqual(of.units(167_500_000, "份"), "1.68 亿份")
        self.assertEqual(of.units(2_277_002), "228 万股")


HOOD_801 = ("On June 22, 2026, Robinhood Markets, Inc. (the “Company”) issued press releases "
            "announcing the commencement and pricing of a private offering of $2.0 billion "
            "aggregate principal amount of 0.00% convertible senior notes due 2029 (the “Notes”).")
SOFI_801 = ("On December 4, 2025, SoFi Technologies, Inc. (the “Company”) announced that it "
            "intends to offer for sale in an underwritten public offering (the “Offering”) $1.5 "
            "billion of shares of the Company’s common stock, par value $0.0001 per share.")


class TestFinancingAnnouncement(unittest.TestCase):

    def test_equity_linked_offerings_promoted(self):
        for body in (HOOD_801, SOFI_801,
                     "On March 17, 2026, the Company entered into an equity distribution "
                     "agreement with BofA Securities, Inc."):
            c = k8.classify(["8.01", "9.01"], {"8.01": body})
            self.assertEqual(c["tier"], "important", body)
            self.assertEqual(c["labels"][0][1], "融资公告")
            self.assertIn("8.01", c["fin"])

    def test_not_promoted(self):
        for body in (
                # 纯发债 (交割那份 2.03 照样 🟠)
                "On June 22, 2026, the Company announced the pricing of $3.0 billion aggregate "
                "principal amount of 4.500% senior notes due 2031.",
                # 交割通知 / 回购 / 要约收购 / 分红
                "On December 8, 2025, the Offering of 54,545,454 shares of Common Stock to the "
                "Underwriters was completed.",
                "The Company used $290 million of the net proceeds from the offering of the Notes "
                "to repurchase 2,743,000 shares of its Class A common stock.",
                "On May 1, 2026, the Company announced the commencement of a tender offer to "
                "purchase shares of its common stock.",
                "The Board declared a dividend of $0.21 per share of common stock."):
            self.assertEqual(k8.classify(["8.01"], {"8.01": body})["tier"], "headline", body)
        # 正文没取到: 没法判断, 照 ⚪
        self.assertEqual(k8.classify(["8.01"], None)["tier"], "headline")

    def test_snippet_uses_financing_sentence(self):
        body = "As previously disclosed, the Company signed a merger agreement. " + HOOD_801
        c = k8.classify(["8.01"], {"8.01": body})
        s = k8.pick_snippet(c["labels"], {"8.01": body}, c["fin"])
        self.assertTrue(s.startswith("On June 22, 2026, Robinhood"), s)


SHARES_COVER = {"shares": 632_020_915, "end": "2026-11-04", "src": "cover"}


def _concept(rows):
    """companyconcept JSON: rows = [(val, end, form, filed, start|None)]。"""
    return {"units": {"shares": [
        dict({"val": v, "end": e, "form": f, "filed": fd}, **({"start": s} if s else {}))
        for v, e, f, fd, s in rows]}}


def _concept_url(con, cik=K8_CIK):
    tax = "dei" if con.startswith("Entity") else "us-gaap"
    return k8.CONCEPT_URL.format(cik=cik, tax=tax, con=con)


class TestOfferingsDilution(unittest.TestCase):

    def _dil(self, text, filed="2026-06-04", shares=SHARES_COVER, price=None):
        return of.dilution(of.summarize(text), filed, shares, price)

    def test_priced_uses_cover_shares(self):
        # 5,455 万股 / 6.32 亿股 —— 定价增发不用现价
        d = self._dil(COVER_PRICED, "2025-12-05", price=999.0)
        self.assertTrue(d.startswith("≈ 总股本 8.6% ("), d)
        self.assertNotIn("折股", d)
        self.assertIn("分母 6.32 亿股, 封面股本 2026-11-04", d)

    def test_atm_dollar_cap_converted_at_price(self):
        # $3B / $50 = 6,000 万股 ≈ 9.5%
        d = self._dil(COVER_ATM, price=50.0)
        self.assertTrue(d.startswith("≈ 总股本 9.5% (按 $50.00 折股; "), d)
        self.assertEqual(self._dil(COVER_ATM), "")          # 没价格就不算

    def test_preliminary_equity_and_weighted_denominator(self):
        d = self._dil(COVER_PRELIM_EQ, price=300.0, shares={
            "shares": 12_169_000_000, "end": "2026-09-30", "src": "weighted"})
        # $15B / $300 = 5,000 万股 / 121.69 亿
        self.assertTrue(d.startswith("≈ 总股本 0.4% (按 $300.00 折股; "), d)
        self.assertIn("当季加权 2026-09-30", d)

    def test_preferred_units_not_counted_as_common(self):
        # 存托股份数不是普通股数, 也没有面值总额 -> 不算
        self.assertEqual(self._dil(COVER_MANDATORY, price=300.0), "")
        self.assertEqual(self._dil(COVER_DEBT, price=300.0), "")
        self.assertEqual(self._dil(COVER_ATM, price=50.0, shares=None), "")

    def test_atm_uses_cover_prior_close_before_current_price(self):
        # ATM 封面的前收存在 atm_last_*; 近期的前收优先于现价
        text = COVER_ATM + (" The last reported sale price of our common stock on the Nasdaq "
                            "on June 2, 2026 was $60.00 per share.")
        d = self._dil(text, price=50.0)
        self.assertTrue(d.startswith("≈ 总股本 7.9% (按 $60.00 折股; "), d)   # $3B / $60
        # 前收太旧 -> 退回现价
        self.assertTrue(self._dil(text, filed="2026-08-01", price=50.0)
                        .startswith("≈ 总股本 9.5% (按 $50.00 折股; "))

    def test_secondary_not_dilution_mixed_is_upper_bound(self):
        cover = {"kind": "priced_equity", "price": 40.0, "shares": 63_200_000}
        info = lambda who: {"cover": dict(cover, who=who)}
        self.assertEqual(of.dilution(info("secondary"), "2026-06-04", SHARES_COVER), "")
        d = of.dilution(info("mixed"), "2026-06-04", SHARES_COVER)
        self.assertTrue(d.startswith("≈ 总股本 10.0% (含老股东卖的部分, 是上限; "), d)
        self.assertTrue(of.dilution(info("primary"), "2026-06-04", SHARES_COVER)
                        .startswith("≈ 总股本 10.0% (分母"))

    def test_pick_shares_latest_shortest_period_and_stale(self):
        today = date(2026, 11, 30)
        j = _concept([(900, "2026-06-30", "10-Q", "2026-07-30", "2026-04-01"),
                      (1010, "2026-09-30", "10-Q", "2026-10-30", "2026-01-01"),   # 年初至今
                      (1000, "2026-09-30", "10-Q", "2026-10-30", "2026-07-01"),   # 当季
                      (5, "2026-10-01", "8-K", "2026-10-02", None)])
        self.assertEqual(k8.pick_shares(j, today), {"shares": 1000, "end": "2026-09-30"})
        # BRK-B: 停在 2011
        self.assertIsNone(k8.pick_shares(
            _concept([(1, "2011-04-29", "10-Q", "2011-05-06", None)]), today))
        self.assertIsNone(k8.pick_shares({}, today))


class TestOfferingsRun(unittest.TestCase):
    TODAY = date(2026, 11, 16)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.subs = _subs8k(K8_CIK, [
            ("o-3", "2026-11-14", "424B5", "", "2026-11-14T21:23:00.000Z", "atm.htm"),
            ("o-2", "2026-11-13", "S-3ASR", "", "2026-11-13T20:32:00.000Z", "s3.htm"),
            ("o-1", "2026-11-12", "424B2", "", "2026-11-12T21:00:00.000Z", "debt.htm")])
        self.subs[_concept_url("EntityCommonStockSharesOutstanding")] = _concept(
            [(600_000_000, "2026-11-04", "10-Q", "2026-11-09", None)])
        self.docs = {"atm.htm": f"<html><p>{COVER_ATM}</p></html>".encode(),
                     "debt.htm": f"<html><p>{COVER_DEBT}</p></html>".encode()}

    def tearDown(self):
        self.tmp.cleanup()

    def _client(self, cls=_FakeSec, docs=None):
        return cls(self.subs, self.docs if docs is None else docs,
                   tickers={"0": {"ticker": "RKLB", "cik_str": K8_CIK}})

    def _run(self, client, **kw):
        return k8.run(["RKLB"], self.TODAY, data_dir=self.dir, client=client, **kw)

    def test_events_tiers_and_cache(self):
        c = self._client()
        info = self._run(c)["by_symbol"]["RKLB"]
        ev = {e["acc"]: e for e in info["events"]}
        self.assertEqual(ev["o-3"]["tier"], "important")
        self.assertEqual(ev["o-3"]["src"], "offering")
        self.assertEqual((ev["o-2"]["tier"], ev["o-1"]["tier"]), ("headline", "headline"))
        self.assertTrue(k8.has_alert(info))
        # 代码表 + submissions + 2 份封面 (S-3ASR 不拉正文) + 1 份股本 (只为 🟠 拉)
        self.assertEqual(c.requests, 5)
        line = k8.event_line("RKLB", ev["o-3"], new=True)
        self.assertTrue(line.startswith("- 🟠 🆕 **RKLB** 424B5: ATM 新额度"), line)
        self.assertNotIn("总股本", ev["o-3"]["snippet"])     # 没传现价, $3B 折不了股
        c2 = self._client(docs={})
        info2 = self._run(c2, prices={"RKLB": 50.0})["by_symbol"]["RKLB"]
        self.assertEqual(c2.requests, 1)        # 封面、股本都走缓存
        snip = next(e for e in info2["events"] if e["acc"] == "o-3")["snippet"]
        # $3B / $50 / 6 亿股 = 10%
        self.assertIn("上限 $3B, ≈ 总股本 10.0% (按 $50.00 折股; 分母 6 亿股, 封面股本 2026-11-04)",
                      snip)
        # 债券 ⚪ 不加占比
        self.assertNotIn("总股本", next(e for e in info2["events"] if e["acc"] == "o-1")["snippet"])

    def test_shares_falls_back_to_weighted_on_404(self):
        dei = _concept_url("EntityCommonStockSharesOutstanding")
        del self.subs[dei]
        self.subs[_concept_url("WeightedAverageNumberOfSharesOutstandingBasic")] = _concept(
            [(12_169_000_000, "2026-09-30", "10-Q", "2026-10-29", "2026-07-01")])

        class MultiClass(_FakeSec):
            def get_json(self, url):
                if url == dei:
                    self._hit(url)
                    raise _urlerr.HTTPError(url, 404, "Not Found", None, None)
                return super().get_json(url)
        info = self._run(self._client(cls=MultiClass), prices={"RKLB": 50.0})["by_symbol"]["RKLB"]
        snip = next(e for e in info["events"] if e["acc"] == "o-3")["snippet"]
        self.assertIn("当季加权 2026-09-30", snip)
        cache = json.loads((self.dir / k8.SHARES_NAME).read_text(encoding="utf-8"))
        self.assertEqual(cache[str(K8_CIK)]["value"]["src"], "weighted")

    def test_shares_fetch_does_not_eat_cover_budget(self):
        # 预算刚好够两份封面: 股本请求走自己的预算, 不能把后面那份封面挤成 pending
        # (回测 2026-11-30: 共用预算时 GOOG 6/2 两份 🟠 封面被挤掉)
        with mock_attr(k8, "MAX_FETCH_PER_RUN", 2):
            info = self._run(self._client(), prices={"RKLB": 50.0})["by_symbol"]["RKLB"]
        ev = {e["acc"]: e for e in info["events"]}
        self.assertFalse(ev["o-1"]["pending"])
        self.assertEqual(info["missing"], 0)
        self.assertIn("总股本", ev["o-3"]["snippet"])

    def test_stale_cover_shares_take_newer_weighted(self):
        # IREN: 封面股数停在 4/30, 加权股数到 9/30 —— 取期末新的
        self.subs[_concept_url("EntityCommonStockSharesOutstanding")] = _concept(
            [(357_000_000, "2026-04-30", "10-Q", "2026-05-10", None)])
        self.subs[_concept_url("WeightedAverageNumberOfSharesOutstandingBasic")] = _concept(
            [(398_000_000, "2026-09-30", "10-Q", "2026-11-05", "2026-07-01")])
        c = self._client()
        so = k8.shares_outstanding(c, K8_CIK, self.TODAY, {}, [10])
        self.assertEqual(so, {"shares": 398_000_000, "end": "2026-09-30", "src": "weighted"})
        self.assertEqual(c.requests, 2)
        # 封面股数够新就不再拉加权 (setUp 里那份是 11/04)
        self.subs[_concept_url("EntityCommonStockSharesOutstanding")] = _concept(
            [(600_000_000, "2026-11-04", "10-Q", "2026-11-09", None)])
        c = self._client()
        self.assertEqual(k8.shares_outstanding(c, K8_CIK, self.TODAY, {}, [10])["src"], "cover")
        self.assertEqual(c.requests, 1)

    def test_shares_network_error_not_cached(self):
        class Down(_FakeSec):
            def get_json(self, url):
                if "companyconcept" in url:
                    self._hit(url)
                    raise _urlerr.URLError("timeout")
                return super().get_json(url)
        info = self._run(self._client(cls=Down), prices={"RKLB": 50.0})["by_symbol"]["RKLB"]
        e = next(e for e in info["events"] if e["acc"] == "o-3")
        self.assertEqual(e["tier"], "important")             # 提醒照常, 只是没有占比
        self.assertNotIn("总股本", e["snippet"])
        self.assertFalse((self.dir / k8.SHARES_NAME).exists())

    def test_with_offerings_off(self):
        info = self._run(self._client(), with_offerings=False)["by_symbol"]["RKLB"]
        self.assertEqual(info["events"], [])

    def test_missing_cover_is_pending_not_marked_seen(self):
        class Flaky(_FakeSec):
            def get(self, url):
                if url.endswith("atm.htm"):
                    self._hit(url)
                    raise _urlerr.URLError("timeout")
                return super().get(url)
        out = self._run(self._client(cls=Flaky))
        info = out["by_symbol"]["RKLB"]
        e = next(e for e in info["events"] if e["acc"] == "o-3")
        self.assertTrue(e["pending"])
        self.assertEqual(e["tier"], "headline")
        self.assertEqual(info["missing"], 1)
        k8.mark_seen(out, self.TODAY, self.dir)
        seen = json.loads((self.dir / k8.SEEN_NAME).read_text(encoding="utf-8"))
        self.assertNotIn("o-3", seen)           # 下次拉到封面再按新申报报
        self.assertIn("o-2", seen)
        again = self._run(self._client())["by_symbol"]["RKLB"]
        self.assertEqual([x["acc"] for x in again["new"]], ["o-3"])
        self.assertEqual(again["new"][0]["tier"], "important")


class TestScannerOfferingSubject(unittest.TestCase):

    def test_alert_hits_split_8k_and_offerings(self):
        off = dict(_k8ev("o", "important", []), src="offering",
                   labels=[("", "ATM 新额度", "important")])
        fin = dict(_k8ev("f", "important", ["8.01"]), fin=True)
        urgent_fin = dict(_k8ev("u", "urgent", ["4.02", "8.01"]), fin=True)
        res = [{"symbol": "RKLB", "8k": {"new": [off]}},
               {"symbol": "HOOD", "8k": {"new": [fin]}},
               {"symbol": "SOFI", "8k": {"new": [urgent_fin, _k8ev("i", "important", ["1.01"])]}},
               {"symbol": "AAA", "8k": {"new": [_k8ev("h", "headline", ["7.01"])]}}]
        self.assertEqual(sc.k8_alert_hits(res), {("8-K", "urgent"): ["SOFI"],
                                                 ("8-K", "important"): ["SOFI"],
                                                 ("增发", "important"): ["RKLB", "HOOD"]})


# ---------------------------------------------------------------------------
# 未来 10 个交易日事件表 (calendar_events.py, 2026-11-29) — 只做提示
# ---------------------------------------------------------------------------

import calendar_events as ce  # noqa: E402


def _ibkr_file(folder, name, options=(), stocks=()):
    Path(folder, name).write_text(json.dumps({
        "options": [{"symbol": f"{u} {e} {k} {r}", "underlying": u, "expiry": e,
                     "strike": k, "right": r, "multiplier": 100.0, "quantity": q}
                    for u, e, k, r, q in options],
        "stocks": [{"symbol": s_, "quantity": q, "close_price": px} for s_, q, px in stocks]}),
        encoding="utf-8")


class TestCalendarEvents(unittest.TestCase):
    H, HALF = sc.NYSE_HOLIDAYS, sc.NYSE_HALF_DAYS

    def test_trading_days_skip_weekend_and_holiday(self):
        days = ce.trading_days(date(2026, 11, 25), 3, self.H)   # 感恩节 11/26 休市
        self.assertEqual(days, [date(2026, 11, 27), date(2026, 11, 30), date(2026, 12, 1)])

    def test_opex_third_friday_and_holiday_shift(self):
        self.assertEqual(ce.opex_date(2026, 12, self.H), date(2026, 12, 18))
        # 2027-03-19 是第三个周五 (耶稣受难日是 3/26, 不影响)
        self.assertEqual(ce.opex_date(2027, 3, self.H), date(2027, 3, 19))
        # 第三个周五撞休市 (2026-06-19 六月节) -> 提前到周四
        self.assertEqual(ce.opex_date(2026, 6, self.H), date(2026, 6, 18))

    def test_market_events_window(self):
        days = ce.trading_days(date(2026, 11, 28), 15, self.H)
        ev = dict((d, t) for d, t in ce.market_events(days, self.H, self.HALF))
        self.assertIn("非农", ev[date(2026, 12, 4)])
        self.assertIn("FOMC", ev[date(2026, 12, 9)])
        self.assertIn("SEP", ev[date(2026, 12, 9)])
        self.assertIn("CPI", ev[date(2026, 12, 10)])
        self.assertIn("四巫日", ev[date(2026, 12, 18)])
        days = ce.trading_days(date(2026, 12, 20), 5, self.H)
        texts = [t for _d, t in ce.market_events(days, self.H, self.HALF)]
        self.assertTrue(any("半日市" in t for t in texts))     # 12/24
        self.assertTrue(any("休市" in t for t in texts))       # 12/25

    def test_coverage_warning_when_window_passes_hand_copied_schedule(self):
        self.assertEqual(ce.coverage_warnings(ce.trading_days(date(2026, 11, 28), 10, self.H)), [])
        w = ce.coverage_warnings(ce.trading_days(date(2027, 12, 20), 10, self.H))
        self.assertTrue(any("CPI" in x for x in w) and any("FOMC" in x for x in w))

    def test_holdings_expiries_and_early_assignment(self):
        with tempfile.TemporaryDirectory() as d:
            _ibkr_file(d, "U1.json", options=[("XYZ", "18DEC26", 40.0, "P", -3.0),
                                              ("KO", "18DEC26", 60.0, "C", -1.0)],
                       stocks=[("KO", 100.0, 71.5)])
            _ibkr_file(d, "U2.json", options=[("XYZ", "18DEC26", 40.0, "P", -2.0)])
            h = ce.load_holdings(d)
        self.assertEqual(ce.held_symbols(h), {"XYZ", "KO"})
        days = ce.trading_days(date(2026, 11, 28), 15, self.H)
        (d18, text), = ce.expiry_events(h, days)
        self.assertEqual(d18, date(2026, 12, 18))
        self.assertIn("XYZ 40P 卖 put ×5", text)            # 两户合计
        self.assertIn("KO 60C 卖 call ×1", text)
        (dx, warn), = ce.early_assignment_warnings(h, {"KO": "2026-12-01"}, h["prices"])
        self.assertEqual(dx, date(2026, 12, 1))
        self.assertIn("**实值**", warn)
        # 除息在 call 到期之后 = 不提醒
        self.assertEqual(ce.early_assignment_warnings(h, {"KO": "2027-01-04"}, {}), [])

    def test_holdings_missing_or_broken(self):
        self.assertIsNone(ce.load_holdings(None))
        with tempfile.TemporaryDirectory() as d:
            self.assertIn("error", ce.load_holdings(d))
            Path(d, "U1.json").write_text("{not json", encoding="utf-8")
            self.assertIn("error", ce.load_holdings(d))

    def test_block(self):
        info = {"KO": {"earnings": "2027-02-09", "exdiv": "2026-12-01"},
                "ABC": {"earnings": "2026-12-10", "exdiv": None}}
        lines = ce.block(date(2026, 11, 28), self.H, self.HALF, info,
                         {"options": [], "stocks": {"ABC": 10.0}, "prices": {},
                          "asof": "2026-11-29 09:27"}, failed=["NVDA"])
        body = "\n".join(lines)
        self.assertEqual(lines[0], "## 未来 10 个交易日 (11-30 → 12-11)")
        self.assertIn("**12-01 周二** · KO 除息", body)
        self.assertIn("ABC 财报 (持仓)", body)
        self.assertNotIn("KO 财报", body)                    # 2/9 在窗口外
        self.assertIn("财报/除息日没取到: NVDA", body)
        self.assertIn("ibkr-portfolio 快照", body)
        no_h = "\n".join(ce.block(date(2026, 11, 28), self.H, self.HALF, {}, None))
        self.assertIn("没配 SCAN_IBKR_DIR", no_h)

    def test_next_exdiv_only_future(self):
        class Tk:
            calendar = {"Ex-Dividend Date": date(2026, 12, 1)}
        self.assertEqual(ce.next_exdiv(Tk(), date(2026, 11, 28)), "2026-12-01")
        self.assertIsNone(ce.next_exdiv(Tk(), date(2026, 12, 2)))

        class Bad:
            @property
            def calendar(self):
                raise RuntimeError("404")
        self.assertIsNone(ce.next_exdiv(Bad(), date(2026, 11, 28)))

    def test_events_block_degrades_and_flag(self):
        res = [{"symbol": "KO", "earnings": "", "exdiv": "2026-12-01", "tech": {"close": 70.0}}]
        tickers = {"KO": dict(sc.TICKER_DEFAULTS)}
        with mock_env("SCAN_IBKR_DIR", None):
            body = "\n".join(sc.events_block(res, tickers, date(2026, 11, 28)))
        self.assertIn("KO 除息", body)
        with mock_attr(sc.calendar_events, "block", lambda *a, **k: 1 / 0):
            body = "\n".join(sc.events_block(res, tickers, date(2026, 11, 28)))
        self.assertIn("事件表异常", body)


# ---------------------------------------------------------------------------
# 邮件主题紧急标记 (2026-11-29): 推送就用邮件, 手机只对 "watchlist ALERT" 响
# ---------------------------------------------------------------------------

class TestAlertSubject(unittest.TestCase):

    def test_alert_subject_is_a_separate_word(self):
        self.assertEqual(sc.alert_subject("[watchlist] 2026-12-01 close 16:00 ET — NORMAL"),
                         "[watchlist] ALERT 2026-12-01 close 16:00 ET — NORMAL")

    def test_report_reasons(self):
        stop = {"symbol": "SOFI", "notes": ["右侧止损触发: 收盘跌破20日线 (剧本: …)"]}
        calm = {"symbol": "NVDA", "notes": []}
        self.assertEqual(sc.report_alert_reasons([calm], {"crossed_up": False}), [])
        self.assertEqual(sc.report_alert_reasons([stop, calm], {}), ["⚠️止损 SOFI"])
        # 开盘报告不看止损 (以收盘为准)
        self.assertEqual(sc.report_alert_reasons([stop], {}, stops=False), [])
        self.assertEqual(sc.report_alert_reasons([calm], {"crossed_up": True}), ["VIX 倒挂开始"])
        self.assertEqual(sc.report_alert_reasons([calm], {"crossed_down": True}), ["VIX 倒挂解除"])

    def test_report_reasons_sec_events(self):
        off = dict(_k8ev("o", "important", []), src="offering")
        res = [{"symbol": "RKLB", "notes": [], "8k": {"new": [off]}},
               {"symbol": "NVDA", "notes": [], "8k": {"new": [_k8ev("u", "urgent", ["4.02"])]}},
               {"symbol": "KO", "notes": [], "8k": {"new": [_k8ev("i", "important", ["5.02"])]}}]
        self.assertEqual(sc.report_alert_reasons(res, {}, {"enabled": True}),
                         ["8-K🔴 NVDA", "增发🟠 RKLB"])          # 8-K🟠 (董事变动) 不响
        self.assertEqual(sc.report_alert_reasons(res, {}, None), [])   # --no-8k


# ---------------------------------------------------------------------------
# 邮件主题摘要 (2026-11-28) — 主题带"今日动作"摘要, 并与上一份尾盘报告比新旧
# ---------------------------------------------------------------------------

class TestEmailSubject(unittest.TestCase):
    CSP = {"exp": "2026-12-18", "strike": 90.0, "mid": 1.20, "delta": -0.12,
           "annualized_pct": 14.0}
    LEAP = {"exp": "2028-01-21", "strike": 80.0, "mid": 30.0, "delta": 0.80}
    SPREAD = {"exp": "2027-03-19", "long_strike": 100.0, "short_strike": 120.0,
              "debit": 6.0}
    STOP = "止损触发: 收盘跌破20日线"

    def _r(self, sym, **kw):
        base = {"symbol": sym, "error": None, "tech": {"close": 100.0},
                "notes": [], "state": "LEFT_ZONE", "leap": None, "csp": None,
                "iv30": None, "cfg": {"value_zone": [80, 95], "options": True}}
        base.update(kw)
        return base

    def _prev(self, results, stage="NORMAL"):
        # 与 main() 写 latest-close.json 同一条路: 去掉 cfg, 过一遍 JSON
        return json.loads(json.dumps(
            {"regime": {"stage": stage},
             "results": [{k: v for k, v in r.items() if k != "cfg"} for r in results]},
            default=str))

    # ---- action_keys ---------------------------------------------------------

    def test_keys_cover_every_actionable_line_of_action_block(self):
        rs = [self._r("AAA", notes=[self.STOP], state="PULLBACK"),
              self._r("BBB", csp=dict(self.CSP)),
              self._r("CCC", leap=dict(self.LEAP), state="CONFIRMED"),
              self._r("DDD", leap=dict(self.LEAP, iv_gauge={"band": "D", "atm_iv": 0.62})),
              self._r("EEE", spread=dict(self.SPREAD), state="TREND"),
              self._r("FFF", retest=True, state="TREND"),
              self._r("GGG", state="UPTREND")]
        keys = sc.action_keys(rs)
        self.assertEqual(keys, [("stop", "AAA"), ("csp", "BBB"), ("leap", "CCC"),
                                ("leap_iv", "DDD"), ("spread", "EEE"), ("retest", "FFF")])
        # 主题里点到的每个代码, 正文"今日动作"都有它的一行; 没点到的进"其余无动作"
        block = "\n".join(sc.action_block(rs))
        for _kind, sym in keys:
            self.assertIn(f"**{sym}**", block)
        self.assertIn("其余今日无动作: GGG", block)

    def test_blocked_tickets_are_not_actions(self):
        halt = {"skip_reason": "VX 期货全曲线倒挂 — 停开新票", "regime_halt": True}
        rs = [self._r("AAA", csp={"skip_reason": "年化仅 6.0%"},
                      leap={"skip_reason": "财报 2026-12-09 就在 6 天后"}),
              self._r("BBB", csp=dict(halt), spread=dict(halt), retest=True)]
        self.assertEqual(sc.action_keys(rs), [])
        self.assertEqual(sc.close_subject_summary(rs, {"stage": "NORMAL"}), ("无动作", True))

    def test_floor_insider_stale_and_error(self):
        rs = [self._r("AAA", below_floor=True, csp=dict(self.CSP)),
              self._r("BBB", insider={"new": [{"acc": "x"}], "summary": None}),
              self._r("CCC", insider={"new": [], "summary": {"value": 1}}),
              self._r("DDD", stale_data=True),
              self._r("EEE", error="no price history", tech=None, csp=dict(self.CSP))]
        self.assertEqual(sc.action_keys(rs),
                         [("floor", "AAA"), ("csp", "AAA"), ("insider", "BBB"),
                          ("stale", "DDD"), ("error", "EEE")])
        # 问题排在机会前面
        self.assertEqual(sc.close_subject_summary(rs, {"stage": "NORMAL"})[0],
                         "取数失败 EEE · 日线陈旧 DDD · 破下沿 AAA · CSP AAA · 内部人买入 BBB")

    def test_keys_survive_sparse_prev_rows(self):
        # 上一份 json 可能是旧版本写的: 缺键、多键都不能抛
        self.assertEqual(sc.action_keys([{}, {"symbol": "AAA", "tech": {}},
                                         {"symbol": "BBB", "tech": {"close": 1},
                                          "notes": None, "csp": dict(self.CSP)}]),
                         [("csp", "BBB")])

    # ---- close_subject_summary ----------------------------------------------

    def test_no_baseline_lists_everything_without_new_label(self):
        rs = [self._r("AAA", notes=[self.STOP]), self._r("BBB", csp=dict(self.CSP))]
        self.assertEqual(sc.close_subject_summary(rs, {"stage": "NORMAL"}, None),
                         ("止损 AAA · CSP BBB", False))

    def test_continuing_tickets_are_quiet(self):
        # 区内 CSP 每天重出 (行权价/到期会变) — 同一代码同一类不算新
        rs = [self._r("BBB", csp=dict(self.CSP)), self._r("CCC", csp=dict(self.CSP))]
        prev = self._prev([self._r("BBB", csp=dict(self.CSP, strike=85.0)),
                           self._r("CCC", csp=dict(self.CSP, exp="2026-12-11"))])
        self.assertEqual(sc.close_subject_summary(rs, {"stage": "NORMAL"}, prev),
                         ("无新动作 | 延续 CSP×2", True))

    def test_new_ticket_next_to_continuing_ones(self):
        rs = [self._r("BBB", csp=dict(self.CSP)), self._r("CCC", csp=dict(self.CSP)),
              self._r("DDD", csp=dict(self.CSP), below_floor=True)]
        prev = self._prev([self._r("BBB", csp=dict(self.CSP)),
                           self._r("CCC", csp=dict(self.CSP)), self._r("DDD")])
        self.assertEqual(sc.close_subject_summary(rs, {"stage": "NORMAL"}, prev),
                         ("新: 破下沿 DDD · CSP DDD | 延续 CSP×2", False))

    def test_same_symbol_different_kind_is_new(self):
        rs = [self._r("BBB", leap=dict(self.LEAP))]
        prev = self._prev([self._r("BBB", csp=dict(self.CSP))])
        self.assertEqual(sc.close_subject_summary(rs, {"stage": "NORMAL"}, prev),
                         ("新: LEAP BBB", False))

    def test_stop_insider_and_data_problems_are_always_new(self):
        rs = [self._r("AAA", notes=[self.STOP]),
              self._r("BBB", insider={"new": [{"acc": "y"}]}),
              self._r("CCC", stale_data=True),
              self._r("DDD", error="boom", tech=None)]
        prev = self._prev([self._r("AAA", notes=[self.STOP]),
                           self._r("BBB", insider={"new": [{"acc": "x"}]}),
                           self._r("CCC", stale_data=True),
                           self._r("DDD", error="boom", tech=None)])
        summary, quiet = sc.close_subject_summary(rs, {"stage": "NORMAL"}, prev)
        self.assertEqual(summary, "新: 取数失败 DDD · 日线陈旧 CCC · 止损 AAA · 内部人买入 BBB")
        self.assertFalse(quiet)

    def test_stage_change_is_news_even_with_no_tickets(self):
        prev = self._prev([self._r("AAA")], stage="NORMAL")
        self.assertEqual(sc.close_subject_summary([self._r("AAA")], {"stage": "INVERTED"}, prev),
                         ("新: 阶段 NORMAL→INVERTED", False))
        self.assertEqual(sc.close_subject_summary([self._r("AAA")], {"stage": "NORMAL"}, prev),
                         ("无动作", True))
        # 上一份没有阶段 (读坏了/旧文件) 不算"变了"
        self.assertEqual(sc.close_subject_summary([self._r("AAA")], {"stage": "NORMAL"},
                                                  {"results": []}), ("无动作", True))

    def test_long_symbol_lists_are_capped(self):
        rs = [self._r(s_, csp=dict(self.CSP)) for s_ in "ABCDEF"]
        self.assertEqual(sc.close_subject_summary(rs, {"stage": "NORMAL"})[0],
                         "CSP A,B,C,D+2")

    # ---- email_subject -------------------------------------------------------

    NOW = datetime(2026, 11, 27, 15, 45, tzinfo=sc.ET)

    def test_subject_without_summary_is_the_old_format(self):
        self.assertEqual(sc.email_subject("2026-11-27", "close", self.NOW, "NORMAL"),
                         "[watchlist] 2026-11-27 close 15:45 ET — NORMAL")
        self.assertEqual(sc.email_subject("2026-11-27", "close", self.NOW, "NORMAL", manual=True),
                         "[watchlist] 2026-11-27 close 15:45 ET manual — NORMAL")
        self.assertEqual(sc.email_subject("2026-11-27", "close", self.NOW, "", resend=True),
                         "[watchlist] 2026-11-27 close 15:45 ET resend")
        self.assertEqual(sc.email_subject("2026-11-27", "close", self.NOW, "STAGE1", "",
                                          resend=True),
                         "[watchlist] 2026-11-27 close 15:45 ET resend — STAGE1")

    def test_subject_leads_with_summary_and_stays_unique_per_run(self):
        s1 = sc.email_subject("2026-11-27", "close", self.NOW, "NORMAL", "新: CSP GOOG")
        self.assertEqual(s1, "[watchlist] 新: CSP GOOG — 2026-11-27 close 15:45 ET · NORMAL")
        # 同一摘要连续两天: 日期在主题里, Gmail 不会归进同一会话
        s2 = sc.email_subject("2026-11-30", "close", self.NOW, "NORMAL", "新: CSP GOOG")
        self.assertNotEqual(s1, s2)

    def test_quiet_subject_ends_with_an_ascii_tag_for_mail_filters(self):
        self.assertEqual(
            sc.email_subject("2026-11-27", "close", self.NOW, "NORMAL",
                             "无新动作 | 延续 CSP×3", quiet=True),
            "[watchlist] 无新动作 | 延续 CSP×3 — 2026-11-27 close 15:45 ET · NORMAL · quiet")
        # 有事的那封不带; 退回原格式的那封也不带 (没有摘要就谈不上 quiet)
        self.assertNotIn("quiet", sc.email_subject("2026-11-27", "close", self.NOW,
                                                   "NORMAL", "新: CSP GOOG"))
        self.assertNotIn("quiet", sc.email_subject("2026-11-27", "close", self.NOW,
                                                   "NORMAL", None, quiet=True))

    # ---- 开盘 ---------------------------------------------------------------

    def _o(self, sym, close=100.0, zone=None, **tech):
        r = TestRenderOpenZoneAlert._r(TestRenderOpenZoneAlert(), sym, close, zone)
        r["tech"].update(tech)
        return r

    OPEN_NOW = datetime(2026, 11, 27, 9, 45, tzinfo=sc.ET)

    def _open(self, rs):
        return sc.open_alerts(rs, self.OPEN_NOW, sc.SETTINGS_DEFAULTS)

    def test_open_alert_kinds_and_body_use_the_same_lines(self):
        rs = [self._o("AAA", gap_pct=2.1, change_pct=2.4),
              self._o("BBB", change_pct=-2.5),
              self._o("CCC", 40.0, [45.0, 57.5]),
              self._o("DDD", 50.0, [45.0, 57.5]),
              dict(self._o("EEE", sma20=110.0), prev_state="TREND"),
              dict(self._o("FFF"), earnings="2026-11-28"),
              dict(self._o("GGG", 9.0, [13.0, 16.0]), zone_invalid="拆股 2:1 @ 2026-11-20"),
              dict(self._o("HHH"), tech=None, error="no data")]
        alerts = self._open(rs)
        self.assertEqual([(k, s_) for k, s_, _ in alerts],
                         [("gap", "AAA"), ("move", "BBB"), ("floor", "CCC"), ("zone", "DDD"),
                          ("sma20", "EEE"), ("earnings", "FFF"), ("zone_invalid", "GGG")])
        text = sc.render_open(rs, dict(TestRenderOpenZoneAlert.REGIME), self.OPEN_NOW,
                              sc.SETTINGS_DEFAULTS)
        for _kind, _sym, line in alerts:
            self.assertIn(line, text)
        self.assertEqual(
            sc.open_subject_summary(alerts, rs),
            ("取数失败 HHH · gap AAA · 波动 BBB · 20日线下 EEE · 财报 FFF"
             " | 区间作废×1 · 破下沿×1 · 区内×1", False))

    def test_open_with_only_standing_conditions_is_quiet(self):
        rs = [self._o("DDD", 50.0, [45.0, 57.5]), self._o("ZZZ")]
        self.assertEqual(sc.open_subject_summary(self._open(rs), rs), ("无异动 | 区内×1", True))
        self.assertEqual(sc.open_subject_summary(self._open(rs[1:]), rs[1:]), ("无异动", True))

    def test_open_insider_buy_is_an_event(self):
        rs = [dict(self._o("SOFI"), insider={"new": [{"acc": "a"}]})]
        self.assertEqual(sc.open_subject_summary(self._open(rs), rs),
                         ("内部人买入 SOFI", False))


class TestEmailSubjectMain(unittest.TestCase):
    """main() 的接线: 摘要进主题和 latest json; 尾盘和上一份定时报告比, 手工跑不比;
    摘要算崩了退回原主题、照常发信; 补发沿用当天那份的摘要。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.reports, self.data = root / "reports", root / "data"
        self.reports.mkdir()
        self.sent = []
        cfg = {**sc.TICKER_DEFAULTS, "value_zone": [13.0, 16.0]}
        tickers = {"SOFI": cfg, "QQQ": {**sc.TICKER_DEFAULTS, "kind": "index"}}
        self.patches = [
            mock_attr(sc, "REPORTS", self.reports), mock_attr(sc, "DATA", self.data),
            mock_attr(sc, "IV_HISTORY", self.data / "iv_history.csv"),
            mock_attr(sc, "OPTFLOW_HISTORY", self.data / "optflow_history.csv"),
            mock_attr(sc, "load_config", lambda: (dict(sc.SETTINGS_DEFAULTS), dict(tickers))),
            mock_attr(sc, "fetch_regime", lambda s: dict(TestRenderOpenZoneAlert.REGIME)),
            mock_attr(sc, "batch_history", lambda syms: {s_: None for s_ in syms}),
            mock_attr(sc, "market_is_live", lambda: True),
            mock_attr(sc, "next_earnings", lambda tk: None),
            mock_attr(sc, "load_state", lambda: {}),
            mock_attr(sc, "save_state", lambda st: None),
            mock_attr(sc, "append_journal", lambda rows, path=None: 0),
            mock_attr(sc, "resend_pending_reports", lambda d, t: None),
            mock_attr(sc, "ping_heartbeat", lambda: None),
            mock_attr(sc, "send_email_report",
                      lambda path, subject: self.sent.append((path.name, subject)))]
        for p_ in self.patches:
            p_.__enter__()

    def tearDown(self):
        for p_ in reversed(self.patches):
            p_.__exit__()
        self.tmp.cleanup()

    def _main(self, *argv):
        import contextlib
        self.err = io.StringIO()
        with mock_attr(sys, "argv", ["scanner.py", "--no-insider", "--no-8k", "--no-events", "--no-options",
                                     "--no-shortside", "--no-revisions", "--no-mnav",
                                     "--no-btcratio", "--email", *argv]), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(self.err):
            return sc.main()

    def _today(self):
        return datetime.now(sc.ET).strftime("%Y-%m-%d")

    def _latest(self, name="latest-close.json"):
        return json.loads((self.reports / name).read_text(encoding="utf-8"))

    def test_scheduled_close_subject_and_latest_json(self):
        # batch_history 全空 -> 两只都取数失败, 这本身就是该进主题的事
        self.assertEqual(self._main("--mode", "close"), 0)
        (name, subject), = self.sent
        self.assertEqual(name, f"{self._today()}-close.md")
        self.assertTrue(subject.startswith(
            f"[watchlist] 取数失败 SOFI,QQQ — {self._today()} close "), subject)
        self.assertTrue(subject.endswith(" ET · NORMAL"), subject)
        latest = self._latest()
        self.assertEqual((latest["subject_summary"], latest["quiet"]),
                         ("取数失败 SOFI,QQQ", False))
        self.assertTrue((self.reports / f"{self._today()}-close.sent").exists())

    def test_scheduled_close_compares_against_previous_latest_json(self):
        prev = {"generated_et": "2026-11-25T15:45:00-05:00", "regime": {"stage": "STAGE1"},
                "results": []}
        (self.reports / "latest-close.json").write_text(json.dumps(prev), encoding="utf-8")
        seen = []

        def spy(results, regime, prev=None):
            seen.append(prev)
            return "无新动作", True

        with mock_attr(sc, "close_subject_summary", spy):
            self.assertEqual(self._main("--mode", "close"), 0)
        self.assertEqual(seen, [prev])          # 读的是覆盖之前的那份
        self.assertIn("[watchlist] 无新动作 — ", self.sent[0][1])
        self.assertTrue(self.sent[0][1].endswith(" ET · NORMAL · quiet"), self.sent[0][1])
        self.assertTrue(self._latest()["quiet"])
        self.assertEqual(self._latest()["generated_et"][:10], self._today())

    def test_alert_report_is_never_quiet(self):
        # 8-K/增发不在"今日动作"里, 摘要会判 quiet — 但带 ALERT 的那封不能再挂 quiet,
        # 否则 quiet 过滤器把它挪出收件箱 (SCAN_EMAIL_SKIP_QUIET 时干脆不发)
        with mock_attr(sc, "close_subject_summary",
                       lambda results, regime, prev=None: ("无新动作 | 延续 CSP×2", True)), \
                mock_attr(sc, "report_alert_reasons",
                          lambda results, regime, k8_meta=None, stops=True: ["8-K🔴 XYZ"]):
            self.assertEqual(self._main("--mode", "close"), 0)
        subject = self.sent[0][1]
        self.assertTrue(subject.startswith("[watchlist] ALERT 无新动作 | 延续 CSP×2 — "),
                        subject)
        self.assertTrue(subject.endswith(" ET · NORMAL · 8-K🔴 XYZ"), subject)
        self.assertNotIn("quiet", subject)
        self.assertFalse(self._latest()["quiet"])

    def test_manual_run_has_no_baseline(self):
        (self.reports / "latest-close.json").write_text(
            json.dumps({"regime": {"stage": "NORMAL"}, "results": []}), encoding="utf-8")
        seen = []
        with mock_attr(sc, "close_subject_summary",
                       lambda results, regime, prev=None: seen.append(prev) or ("x", False)):
            self.assertEqual(self._main("--mode", "close", "--force"), 0)
        self.assertEqual(seen, [None])
        self.assertIn(" manual · NORMAL", self.sent[0][1])

    def test_open_subject(self):
        self.assertEqual(self._main("--mode", "open"), 0)
        self.assertTrue(self.sent[0][1].startswith(
            f"[watchlist] 取数失败 SOFI,QQQ — {self._today()} open "), self.sent[0][1])
        self.assertEqual(self._latest("latest-open.json")["subject_summary"],
                         "取数失败 SOFI,QQQ")

    def test_summary_crash_falls_back_to_old_subject_and_still_sends(self):
        def boom(results, regime, prev=None):
            raise KeyError("iv_gauge")
        with mock_attr(sc, "close_subject_summary", boom):
            self.assertEqual(self._main("--mode", "close"), 0)
        subject = self.sent[0][1]
        self.assertTrue(subject.startswith(f"[watchlist] {self._today()} close "), subject)
        self.assertTrue(subject.endswith(" ET — NORMAL"), subject)
        self.assertIsNone(self._latest()["subject_summary"])
        self.assertIn("subject summary failed", self.err.getvalue())

    def test_load_prev_close_tolerates_missing_and_broken_files(self):
        self.assertIsNone(sc.load_prev_close())
        (self.reports / "latest-close.json").write_text("{not json", encoding="utf-8")
        self.assertIsNone(sc.load_prev_close())
        (self.reports / "latest-close.json").write_text("[1, 2]", encoding="utf-8")
        self.assertIsNone(sc.load_prev_close())


class TestEmailSubjectResend(unittest.TestCase):
    D = "2026-11-27"

    def _resend(self, latest):
        tmp = Path(tempfile.mkdtemp())
        import shutil
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / f"{self.D}-close.md").write_text("# 报告", encoding="utf-8")
        (tmp / "latest-close.json").write_text(json.dumps(latest), encoding="utf-8")
        sent = []
        import contextlib
        with mock_attr(sc, "REPORTS", tmp), mock_attr(sc, "ping_heartbeat", lambda: None), \
                mock_attr(sc, "send_email_report", lambda p, subj: sent.append(subj)), \
                contextlib.redirect_stdout(io.StringIO()):
            sc.resend_pending_reports(
                self.D, datetime.fromisoformat(f"{self.D}T16:45:00").replace(tzinfo=sc.ET))
        return sent[0]

    def test_resend_reuses_that_days_summary(self):
        subj = self._resend({"generated_et": f"{self.D}T15:45:00-05:00",
                             "regime": {"stage": "NORMAL"},
                             "subject_summary": "新: CSP GOOG"})
        self.assertEqual(subj, f"[watchlist] 新: CSP GOOG — {self.D} close 16:45 ET resend · NORMAL")
        subj = self._resend({"generated_et": f"{self.D}T15:45:00-05:00",
                             "regime": {"stage": "NORMAL"},
                             "subject_summary": "无动作", "quiet": True})
        self.assertEqual(subj, f"[watchlist] 无动作 — {self.D} close 16:45 ET resend · NORMAL · quiet")

    def test_resend_ignores_summary_from_another_day_or_old_json(self):
        old = f"[watchlist] {self.D} close 16:45 ET resend — NORMAL"
        self.assertEqual(self._resend({"generated_et": "2026-11-25T15:45:00-05:00",
                                       "regime": {"stage": "NORMAL"},
                                       "subject_summary": "新: CSP GOOG"}), old)
        self.assertEqual(self._resend({"regime": {"stage": "NORMAL"}}), old)

    def _resend_skip(self, alert=""):
        """开了 SCAN_EMAIL_SKIP_QUIET, 待补发的是当天 quiet 的那份 -> (sent, .sent 内容)。"""
        tmp = Path(tempfile.mkdtemp())
        import shutil
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / f"{self.D}-close.md").write_text("# 报告", encoding="utf-8")
        if alert:
            (tmp / f"{self.D}-close.alert").write_text(alert, encoding="utf-8")
        (tmp / "latest-close.json").write_text(json.dumps(
            {"generated_et": f"{self.D}T15:45:00-05:00", "regime": {"stage": "NORMAL"},
             "subject_summary": "无新动作 | 延续 CSP×2", "quiet": True}), encoding="utf-8")
        sent = []
        import contextlib
        with mock_attr(sc, "REPORTS", tmp), mock_attr(sc, "ping_heartbeat", lambda: None), \
                mock_attr(sc, "send_email_report", lambda p, subj: sent.append(subj)), \
                mock_env("SCAN_EMAIL_SKIP_QUIET", "1"), \
                contextlib.redirect_stdout(io.StringIO()):
            sc.resend_pending_reports(
                self.D, datetime.fromisoformat(f"{self.D}T16:45:00").replace(tzinfo=sc.ET))
        return sent, (tmp / f"{self.D}-close.sent").read_text(encoding="utf-8")

    def test_resend_honours_skip_quiet(self):
        # 首发进程死在写 .sent 之前: 补发也不能把 quiet 的那份寄出去
        sent, marker = self._resend_skip()
        self.assertEqual(sent, [])
        self.assertIn("quiet — not sent", marker)

    def test_resend_still_sends_alert_report_with_skip_quiet(self):
        sent, _marker = self._resend_skip(alert="8-K🔴 XYZ")
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].startswith("[watchlist] ALERT "), sent[0])


class TestLoadPrevClose(unittest.TestCase):
    """读坏的基准和"没有基准"同样处理 (不分新旧), 但要在 stderr 留痕。"""

    def _load(self, content):
        tmp = Path(tempfile.mkdtemp())
        import shutil, contextlib
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        if content is not None:
            (tmp / "latest-close.json").write_text(content, encoding="utf-8")
        err = io.StringIO()
        with mock_attr(sc, "REPORTS", tmp), contextlib.redirect_stderr(err):
            return sc.load_prev_close(), err.getvalue()

    def test_missing_is_silent(self):
        self.assertEqual(self._load(None), (None, ""))

    def test_malformed_or_not_a_dict_warns(self):
        for bad in ("{not json", "[1, 2]"):
            prev, err = self._load(bad)
            self.assertIsNone(prev)
            self.assertIn("不分新旧", err)

    def test_valid(self):
        self.assertEqual(self._load('{"results": []}'), ({"results": []}, ""))


class TestEmailSkipQuiet(unittest.TestCase):
    """SCAN_EMAIL_SKIP_QUIET=1 (默认关): quiet 的定时报告不发, 但投递闭环不能断 —
    .sent 照写 (否则补发会把它补寄出去、看门狗报"已写盘未送达"), 心跳照 ping。"""

    # 借 TestEmailSubjectMain 的搭建 (不继承: 继承会把它的用例也再跑一遍)
    tearDown = TestEmailSubjectMain.tearDown
    _main = TestEmailSubjectMain._main
    _today = TestEmailSubjectMain._today
    _latest = TestEmailSubjectMain._latest

    def setUp(self):
        TestEmailSubjectMain.setUp(self)
        self.pings = []
        self.quiet = True
        extra = [mock_attr(sc, "ping_heartbeat", lambda: self.pings.append(1)),
                 mock_attr(sc, "close_subject_summary",
                           lambda results, regime, prev=None: ("无新动作 | 延续 CSP×2", self.quiet)),
                 mock_attr(sc, "open_subject_summary",
                           lambda alerts, results: ("无异动 | 区内×1", self.quiet))]
        for p_ in extra:
            p_.__enter__()
        self.patches += extra

    def _marker(self, mode="close", suffix=""):
        return self.reports / f"{self._today()}-{mode}{suffix}.sent"

    def test_off_by_default_quiet_report_is_still_sent(self):
        with mock_env("SCAN_EMAIL_SKIP_QUIET", None):
            self.assertFalse(sc.email_skip_quiet())
            self.assertEqual(self._main("--mode", "close"), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.sent[0][1].endswith(" · quiet"))

    def test_quiet_close_is_not_sent_but_delivery_loop_stays_closed(self):
        with mock_env("SCAN_EMAIL_SKIP_QUIET", "1"):
            self.assertEqual(self._main("--mode", "close"), 0)
        self.assertEqual(self.sent, [])
        self.assertTrue((self.reports / f"{self._today()}-close.md").exists())
        self.assertIn("quiet — not sent", self._marker().read_text(encoding="utf-8"))
        self.assertEqual(self.pings, [1])
        self.assertTrue(self._latest()["quiet"])
        # 下一次 fire 的补发不会把它补寄出去
        for p_ in self.patches:
            if p_.name == "resend_pending_reports":
                p_.__exit__()
                self.patches.remove(p_)
                break
        import contextlib
        with contextlib.redirect_stdout(io.StringIO()):
            sc.resend_pending_reports(self._today(), datetime.now(sc.ET))
        self.assertEqual(self.sent, [])

    def test_quiet_open_is_not_sent_either(self):
        with mock_env("SCAN_EMAIL_SKIP_QUIET", "1"):
            self.assertEqual(self._main("--mode", "open"), 0)
        self.assertEqual(self.sent, [])
        self.assertTrue(self._marker("open").exists())

    def test_eventful_report_is_sent_even_with_the_switch_on(self):
        self.quiet = False
        with mock_env("SCAN_EMAIL_SKIP_QUIET", "1"):
            self.assertEqual(self._main("--mode", "close"), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("quiet", self._marker().read_text(encoding="utf-8"))

    def test_alert_report_is_sent_even_if_summary_says_quiet(self):
        with mock_env("SCAN_EMAIL_SKIP_QUIET", "1"), \
                mock_attr(sc, "report_alert_reasons",
                          lambda results, regime, k8_meta=None, stops=True: ["增发🟠 XYZ"]):
            self.assertEqual(self._main("--mode", "close"), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.sent[0][1].startswith("[watchlist] ALERT "), self.sent[0][1])

    def test_manual_run_always_sends(self):
        with mock_env("SCAN_EMAIL_SKIP_QUIET", "1"):
            self.assertEqual(self._main("--mode", "close", "--force"), 0)
        self.assertEqual(len(self.sent), 1)

    def test_only_the_literal_1_turns_it_on(self):
        for v in ("0", "", "true", "yes"):
            with mock_env("SCAN_EMAIL_SKIP_QUIET", v):
                self.assertFalse(sc.email_skip_quiet(), v)
        with mock_env("SCAN_EMAIL_SKIP_QUIET", " 1 "):
            self.assertTrue(sc.email_skip_quiet())


# --------------------------------------------------------------------------
# 期权异动 (optflow.py)
# --------------------------------------------------------------------------

import optflow as of_


def _of_settings(**kw):
    return {**sc.SETTINGS_DEFAULTS, **kw}


def _chain_df(rows):
    """rows: (strike, lastPrice, volume, openInterest, iv)"""
    return pd.DataFrame(rows, columns=["strike", "lastPrice", "volume",
                                       "openInterest", "impliedVolatility"])


OF_NOW = datetime(2026, 12, 1, 15, 45, tzinfo=ZoneInfo("America/New_York"))


class TestOptflowSummary(unittest.TestCase):
    def test_bs_abs_delta_put_call_parity(self):
        c = of_.bs_abs_delta(100, 100, 30 / 365, 0.3, True)
        p = of_.bs_abs_delta(100, 100, 30 / 365, 0.3, False)
        self.assertAlmostEqual(c + p, 1.0, places=9)
        self.assertGreater(c, 0.5)                  # ATM call 略高于 0.5 (利率)
        self.assertIsNone(of_.bs_abs_delta(100, 100, 0, 0.3, True))
        self.assertIsNone(of_.bs_abs_delta(100, 100, 0.1, 0.0, True))

    def test_years_to_expiry_zero_dte_floor(self):
        late = OF_NOW.replace(hour=15, minute=59)
        self.assertAlmostEqual(of_.years_to_expiry("2026-12-01", late),
                               15 * 60 / (365 * 86400))
        self.assertAlmostEqual(of_.years_to_expiry("2026-12-02", OF_NOW),
                               (24 * 3600 + 15 * 60) / (365 * 86400))

    def test_three_measures_and_splits(self):
        calls = _chain_df([(100, 2.00, 1000, 5000, 0.30),     # ATM
                           (130, 0.05, 20000, 9000, 0.40),    # 几美分虚值
                           (120, 0.50, 0, 3000, 0.35)])       # 无成交: 只进 OI
        puts = _chain_df([(90, 1.00, 500, 2000, 0.35)])
        sm = of_.summarize_chain([("2026-12-18", calls, puts)], 100.0, OF_NOW)
        self.assertEqual(sm["contracts"], 21500)
        self.assertEqual(sm["call_contracts"], 21000)
        self.assertEqual(sm["put_contracts"], 500)
        self.assertAlmostEqual(sm["premium"], (1000 * 2 + 20000 * 0.05 + 500 * 1) * 100)
        self.assertEqual(sm["cheap_contracts"], 20000)
        self.assertEqual(sm["delta_covered"], 21500)
        # 2 万张几美分虚值的 Δ 敞口远小于 1000 张平值
        T = of_.years_to_expiry("2026-12-18", OF_NOW)
        atm = 1000 * of_.bs_abs_delta(100, 100, T, 0.30, True) * 100
        self.assertAlmostEqual(sm["call_delta_sh"] - atm,
                               20000 * of_.bs_abs_delta(100, 130, T, 0.40, True) * 100)
        self.assertLess(sm["call_delta_sh"] - atm, atm)
        self.assertEqual(sm["top"]["strike"], 100)            # 金额最大, 不是张数最大
        self.assertEqual(sm["top"]["side"], "call")

    def test_placeholder_iv_falls_back_to_iv30(self):
        calls = _chain_df([(60, 40.0, 1000, 10, 1e-05)])      # 深度实值, IV 占位
        no_fb = of_.summarize_chain([("2027-01-15", calls, None)], 100.0, OF_NOW)
        self.assertEqual(no_fb["delta_covered"], 0)
        self.assertEqual(no_fb["delta_sh"], 0)
        fb = of_.summarize_chain([("2027-01-15", calls, None)], 100.0, OF_NOW,
                                 fallback_iv=0.25)
        self.assertEqual(fb["delta_covered"], 1000)
        self.assertAlmostEqual(fb["delta_sh"], 1000 * 100, delta=500)   # delta ≈ 1

    def test_oi_is_occ_listed_contracts_of_the_same_expiries(self):
        calls = _chain_df([(100, 2.0, 1000, 99999, 0.3)])      # Yahoo 的 OI 不看
        calls["contractSymbol"] = ["XYZ270115C00100000"]
        frames = [("2027-01-15", calls, None)]
        occ = {"XYZ270115C00100000": 800,
               "XYZ270115P00090000": 50,        # Yahoo 链里没有的行权价: 算
               "XYZ270219C00100000": 7000,      # 没拉的到期日: 不算
               "2XYZ270115C00100000": 400000,   # FLEX
               "XYZ1270115C00100000": 9000}     # 调整合约
        sm = of_.summarize_chain(frames, 100.0, OF_NOW, occ=occ)
        self.assertEqual((sm["oi"], sm["top"]["oi"], sm["oi_src"]), (850, 800, "occ"))
        # OCC 没取到: 不退回 Yahoo, 成交照算
        sm = of_.summarize_chain(frames, 100.0, OF_NOW)
        self.assertEqual((sm["oi"], sm["contracts"]), (None, 1000))

    def test_deep_itm_call_premium(self):
        calls = _chain_df([(80, 21.0, 100, 50, 0.3), (95, 6.0, 100, 50, 0.3)])
        puts = _chain_df([(120, 20.0, 100, 50, 0.3)])          # 实值 put 不算
        sm = of_.summarize_chain([("2027-01-15", calls, puts)], 100.0, OF_NOW)
        self.assertAlmostEqual(sm["deep_itm_call_premium"], 100 * 21.0 * 100)

    def test_nan_fields_ignored(self):
        calls = _chain_df([(100, float("nan"), float("nan"), float("nan"), float("nan")),
                           (105, 1.0, 10, float("nan"), 0.3)])
        sm = of_.summarize_chain([("2026-12-18", calls, None)], 100.0, OF_NOW)
        self.assertEqual(sm["contracts"], 10)


class TestOptflowClassify(unittest.TestCase):
    S = _of_settings()

    def tag(self, rc, rp, rd):
        return of_.classify(rc, rp, rd, self.S)[0]

    def test_quick_judgements(self):
        self.assertEqual(self.tag(2.5, 2.2, 2.1), "🔥全面放量")
        self.assertEqual(self.tag(2.5, 1.0, 2.0), "①张高额平")
        self.assertEqual(self.tag(2.5, 1.8, 1.0), "③张高Δ低")
        self.assertEqual(self.tag(1.0, 2.5, 1.8), "②张平额高")
        self.assertEqual(self.tag(1.6, 1.6, 2.4), "Δ放量")
        self.assertEqual(self.tag(2.5, 1.7, 1.7), "放量")
        self.assertIsNone(self.tag(1.2, 1.3, 1.9))

    def test_one_and_three_together_mentions_both(self):
        tag, label = of_.classify(3.0, 1.0, 1.0, self.S)
        self.assertEqual(tag, "①张高额平")
        self.assertIn("低 Delta", label)

    def test_delta_unknown_does_not_block_full_surge(self):
        self.assertEqual(self.tag(2.5, 2.5, None), "🔥全面放量")


def _of_hist(n, contracts=1000, premium=1e5, delta_sh=5e4, oi=1e4,
             symbol="XYZ", start="2026-10-01", method=None):
    days = pd.bdate_range(start, periods=n).strftime("%Y-%m-%d")
    return pd.DataFrame({"date": days, "symbol": symbol,
                         "method": method or of_.METHOD,
                         "contracts": contracts, "premium": premium,
                         "delta_sh": delta_sh, "oi": oi, "oi_src": of_.OI_SRC,
                         "zdte_contracts": 0.0})


def _of_summary(contracts=1000, premium=1e5, delta_sh=5e4, oi=1e4, cov=1.0):
    return {"contracts": contracts, "premium": premium, "delta_sh": delta_sh,
            "oi": oi, "delta_covered": contracts * cov,
            "call_contracts": contracts, "put_contracts": 0,
            "call_premium": premium, "put_premium": 0,
            "call_delta_sh": delta_sh, "put_delta_sh": 0,
            "cheap_contracts": 0, "deep_itm_call_premium": 0,
            "oi_src": of_.OI_SRC, "zdte_contracts": 0.0, "expiries": 3, "spot": 50.0, "top": None}


class TestOptflowCompare(unittest.TestCase):
    S = _of_settings()

    def test_bootstrap_gives_count_only(self):
        c = of_.compare(_of_summary(), _of_hist(4), self.S)
        self.assertIsNone(c["ratios"])
        self.assertEqual((c["n"], c["need"]), (4, 10))
        self.assertEqual(of_.overview_cell({"cmp": c}), "积累 4/10")

    def test_ratios_and_cheap_churn(self):
        c = of_.compare(_of_summary(contracts=3000, premium=1.1e5, delta_sh=5.5e4),
                        _of_hist(20), self.S)
        self.assertAlmostEqual(c["ratios"]["contracts"], 3.0)
        self.assertAlmostEqual(c["ratios"]["premium"], 1.1)
        self.assertEqual(c["tag"], "①张高额平")

    def test_baseline_window_is_last_n(self):
        h = pd.concat([_of_hist(10, contracts=100_000, start="2026-06-01"),
                       _of_hist(10, contracts=1000, start="2026-10-01")])
        c = of_.compare(_of_summary(contracts=2000), h,
                        _of_settings(optflow_baseline_days=10))
        self.assertAlmostEqual(c["ratios"]["contracts"], 2.0)

    def test_low_delta_coverage_drops_delta_ratio(self):
        c = of_.compare(_of_summary(contracts=3000, premium=1e5, delta_sh=1e4, cov=0.3),
                        _of_hist(20), self.S)
        self.assertIsNone(c["ratios"]["delta_sh"])
        self.assertEqual(c["tag"], "①张高额平")

    def test_oi_change_vs_previous_row(self):
        c = of_.compare(_of_summary(oi=12_000), _of_hist(3, oi=10_000), self.S)
        self.assertAlmostEqual(c["oi_chg_pct"], 20.0)
        c = of_.compare(_of_summary(oi=None), _of_hist(3), self.S)
        self.assertIsNone(c["oi_chg_pct"])
        h = _of_hist(3)
        h.loc[h.index[-1], "oi"] = float("nan")      # 上次 OI 不可用
        self.assertIsNone(of_.compare(_of_summary(), h, self.S)["oi_chg_pct"])

    def test_same_day_expiry_is_out_of_delta_only(self):
        today = _chain_df([(95, 5.0, 7000, 10, 0.3)])
        later = _chain_df([(100, 2.0, 1000, 10, 0.3)])
        both = of_.summarize_chain([("2026-12-01", today, None), ("2026-12-18", later, later)],
                                   100.0, OF_NOW)
        only = of_.summarize_chain([("2026-12-18", later, later)], 100.0, OF_NOW)
        self.assertEqual((both["contracts"], both["zdte_contracts"]), (9000, 7000))
        self.assertGreater(both["premium"], only["premium"])
        for k in ("delta_sh", "call_delta_sh", "put_delta_sh", "delta_covered"):
            self.assertEqual(both[k], only[k])
        self.assertAlmostEqual(both["top"]["delta"], 1.0, places=3)       # 单个合约照印
        # 覆盖率的分母也不含当天到期: 2000/2000, 不是 2000/9000
        c = of_.compare(both, _of_hist(12), self.S)
        self.assertIsNotNone(c["ratios"]["delta_sh"])

    def test_old_delta_rows_are_not_mixed_with_new_ones(self):
        old = _of_hist(20, delta_sh=5e6).drop(columns="zdte_contracts")
        c = of_.compare(_of_summary(contracts=3000), old, self.S)
        self.assertEqual((c["ratios"]["delta_sh"], c["delta_n"]), (None, 0))
        self.assertAlmostEqual(c["ratios"]["contracts"], 3.0)             # 张数基线照用
        text = "\n".join(of_.block([{"symbol": "XYZ", "optflow": {
            "summary": _of_summary(), "cmp": c}}], self.S))
        self.assertIn("重新积累中 (0/10)", text)
        h = pd.concat([old, _of_hist(10, delta_sh=5e4, start="2026-11-02")], ignore_index=True)
        c = of_.compare(_of_summary(delta_sh=1e5), h, self.S)
        self.assertAlmostEqual(c["ratios"]["delta_sh"], 2.0)              # 只和新口径的比
        self.assertEqual(c["delta_n"], 10)
        rep = of_.replay(old, self.S)                                     # 复盘: 老行照旧和老行比
        self.assertAlmostEqual(rep.iloc[-1]["rd"], 1.0)

    def test_source_switch_keeps_baseline_but_not_oi_change(self):
        old = _of_hist(21, oi=10_000)
        for h in (old.drop(columns="oi_src"), old.assign(oi_src=float("nan"))):
            c = of_.compare(_of_summary(contracts=3000, oi=12_000), h, self.S)
            self.assertIsNone(c["oi_chg_pct"])                  # Yahoo 的 OI 不和 OCC 的比
            self.assertAlmostEqual(c["ratios"]["contracts"], 3.0)
        # 真实的旧 CSV (没有 oi_src 列) 接着写, 第二天起恢复比较
        r = [{"symbol": "XYZ", "optflow": {"summary": _of_summary(oi=12_000)}}]
        df = of_.append_history(old.drop(columns="oi_src"), r, "2026-12-01")
        back = pd.read_csv(io.StringIO(df.to_csv(index=False)))
        self.assertEqual(back["oi_src"].notna().sum(), 1)
        c = of_.compare(_of_summary(oi=12_600), of_.history_rows(back, "XYZ", "2026-12-02"), self.S)
        self.assertAlmostEqual(c["oi_chg_pct"], 5.0)
        self.assertEqual(c["n"], 22)
        nxt = of_.replay(back, self.S)["oi_next"]
        self.assertTrue(nxt.isna().all())                       # 复盘也不跨来源比

    def test_history_rows_filters_symbol_method_and_today(self):
        h = pd.concat([_of_hist(5), _of_hist(5, symbol="ABC"),
                       _of_hist(5, method="v0", start="2026-11-01"),
                       _of_hist(1, start="2026-12-01")])
        rows = of_.history_rows(h, "XYZ", "2026-12-01")
        self.assertEqual(len(rows), 5)
        self.assertTrue((rows["method"] == of_.METHOD).all())
        self.assertEqual(len(of_.history_rows(None, "XYZ", "2026-12-01")), 0)


class TestOptflowHistory(unittest.TestCase):
    def test_append_dedups_and_skips_stale(self):
        rs = [{"symbol": "XYZ", "optflow": {"summary": _of_summary(oi=None)}},
              {"symbol": "ABC", "optflow": {"summary": _of_summary()},
               "stale_data": True},
              {"symbol": "DEF"}]
        df = of_.append_history(None, rs, "2026-12-01")
        self.assertEqual(list(df["symbol"]), ["XYZ"])
        self.assertTrue(pd.isna(df.iloc[0]["oi"]))
        again = of_.append_history(df, rs, "2026-12-01")
        self.assertEqual(len(again), 1)
        nxt = of_.append_history(df, rs, "2026-12-02")
        self.assertEqual(len(nxt), 2)
        self.assertEqual(list(nxt.columns), of_.HISTORY_COLS)

    def test_csv_roundtrip_feeds_compare(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "h.csv"
            df = None
            for i in range(10):
                day = (date(2026, 11, 1) + timedelta(days=i)).isoformat()
                df = of_.append_history(df, [{"symbol": "XYZ", "optflow": {
                    "summary": _of_summary()}}], day)
            df.to_csv(path, index=False)
            back = pd.read_csv(path)
            c = of_.compare(_of_summary(contracts=2500, premium=2.5e5, delta_sh=1.25e5),
                            of_.history_rows(back, "XYZ", "2026-12-01"), _of_settings())
            self.assertEqual(c["tag"], "🔥全面放量")


class TestOptflowRender(unittest.TestCase):
    S = _of_settings()

    def _of(self, sm=None, hist_n=20, exdiv_days=None, **kw):
        sm = sm or _of_summary(**kw)
        return {"summary": sm, "cmp": of_.compare(sm, _of_hist(hist_n), self.S),
                "exdiv_days": exdiv_days}

    def test_block_rows_and_notes(self):
        hot = _of_summary(contracts=3000, premium=1e5, delta_sh=5e4)
        hot["top"] = {"exp": "2026-12-18", "strike": 130.0, "side": "call",
                      "volume": 2000, "oi": 500, "price": 0.05, "premium": 1e4,
                      "delta": 0.04}
        rs = [{"symbol": "XYZ", "optflow": self._of(hot)},
              {"symbol": "ABC", "optflow": self._of(hist_n=2)},
              {"symbol": "DEF"}]
        text = "\n".join(of_.block(rs, self.S))
        self.assertIn("## 期权异动", text)
        self.assertIn("| XYZ | 3.0K (3.0x) |", text)
        self.assertNotIn("OI 较上次", text)
        table = [x for x in text.splitlines() if x.startswith("|")]
        self.assertEqual({x.count("|") for x in table}, {8})        # 表头和每行列数一致
        self.assertIn("①张高额平", text)
        self.assertIn("基线积累中 2/10", text)
        self.assertNotIn("| DEF |", text)
        self.assertIn("XYZ 2026-12-18 130C: 2,000 张 @ ~0.05", text)
        self.assertIn("成交/OI 4.0", text)

    def test_block_empty_without_optflow(self):
        self.assertEqual(of_.block([{"symbol": "XYZ"}], self.S), [])

    def test_dividend_play_note_even_without_baseline(self):
        sm = _of_summary(premium=1e6)
        sm["deep_itm_call_premium"] = 9e5
        rs = [{"symbol": "XYZ", "optflow": self._of(sm, hist_n=0, exdiv_days=1)}]
        text = "\n".join(of_.block(rs, self.S))
        self.assertIn("除息还有 1 天", text)
        self.assertIn("股息套利", text)
        rs[0]["optflow"]["exdiv_days"] = 9                      # 太远: 不点名
        self.assertNotIn("股息套利", "\n".join(of_.block(rs, self.S)))
        rs[0]["optflow"]["exdiv_days"] = 0                      # 除息当天已拿不到这期股息
        self.assertNotIn("股息套利", "\n".join(of_.block(rs, self.S)))

    def test_oi_unavailable_renders_dashes(self):
        sm = _of_summary(oi=None)
        sm["top"] = {"exp": "2026-12-18", "strike": 60.0, "side": "call",
                     "volume": 100, "oi": 0, "price": 40.0, "premium": 4e5,
                     "delta": 1.0}
        text = "\n".join(of_.block([{"symbol": "XYZ", "optflow": self._of(sm)}],
                                   self.S))
        self.assertNotIn("全是新开", text)

    def test_manual_and_truncated_notes(self):
        sm = _of_summary()
        sm["truncated"] = 3
        rs = [{"symbol": "XYZ", "optflow": self._of(sm)}]
        text = "\n".join(of_.block(rs, self.S, manual_note="手工跑: xx"))
        self.assertIn("远月 3 个到期日未计", text)
        self.assertIn("> 手工跑: xx", text)

    def test_overview_cell(self):
        self.assertEqual(of_.overview_cell(None), "—")
        self.assertEqual(of_.overview_cell(self._of()), "·")
        self.assertEqual(of_.overview_cell(self._of(contracts=3000)), "①张高额平")


class TestOptflowScannerWiring(unittest.TestCase):
    def test_attach_optflow_exdiv_days(self):
        rs = [{"symbol": "XYZ", "optflow_summary": _of_summary(),
               "exdiv": "2026-12-03"},
              {"symbol": "ABC"}]
        sc.attach_optflow(rs, _of_hist(12), _of_settings(), "2026-12-01")
        self.assertEqual(rs[0]["optflow"]["exdiv_days"], 2)
        self.assertEqual(rs[0]["optflow"]["cmp"]["n"], 12)
        self.assertNotIn("optflow", rs[1])

    def test_optflow_summary_includes_zero_dte_and_caps(self):
        class FakeCC:
            def all_expiries(self_):
                return ["2026-12-01", "2026-12-02", "2026-12-03"]

            def chain(self_, exp):
                df = _chain_df([(100, 1.0, 10, 100, 0.3)])
                return type("Ch", (), {"calls": df, "puts": df})()

            def occ_oi(self_):
                raise OSError("x")
        sm = sc.optflow_summary(FakeCC(), 100.0,
                                _of_settings(optflow_max_expiries=2), 0.3)
        self.assertEqual(sm["expiries"], 2)
        self.assertEqual(sm["truncated"], 1)
        self.assertEqual(sm["contracts"], 40)
        self.assertIsNone(sm["oi"])                     # OCC 取不到: 只少 OI, 成交照算
        self.assertEqual(sm["oi_error"], "OSError: x")

    def test_occ_table_fetched_once_per_symbol_even_on_failure(self):
        for reply in ({"A": 1}, OSError("x")):
            with mock.patch.object(sc.yf, "Ticker"), \
                    mock.patch.object(sc, "fetch_occ_oi", side_effect=[reply]) as f:
                cc = sc.ChainCache("XYZ")
                for _ in range(2):
                    if isinstance(reply, dict):
                        self.assertEqual(cc.occ_oi(), reply)
                    else:
                        self.assertRaises(OSError, cc.occ_oi)
            f.assert_called_once_with("XYZ")

    def test_render_close_has_column_and_block(self):
        text = sc.render_close([], dict(TestRenderOpenZoneAlert.REGIME), pd.DataFrame(),
                               datetime(2026, 12, 1, 15, 45, tzinfo=ZoneInfo("America/New_York")),
                               optflow_lines=["## 期权异动 (测试)", ""])
        self.assertIn("| 期权异动 |", text)
        self.assertIn("## 期权异动 (测试)", text)

    def test_settings_defaults_validate(self):
        for k in ("optflow_enabled", "optflow_hot", "optflow_normal",
                  "optflow_min_days", "optflow_exdiv_days"):
            self.assertIn(k, sc.SETTINGS_DEFAULTS)
        self.assertLess(sc.SETTINGS_DEFAULTS["optflow_normal"],
                        sc.SETTINGS_DEFAULTS["optflow_hot"])


class TestOptflowReview(unittest.TestCase):
    """月度复盘的期权异动段: 重放判断、放量后 OI/波动、OPEX、渲染、review.py 接线。"""
    S = _of_settings()

    def _hist(self, n=30, spike_at=(), sym="XYZ", start="2026-09-01"):
        """n 个工作日样本; spike_at 里的下标张数/金额/Δ 都翻 3 倍, 下一行 OI +50%。"""
        days = list(pd.bdate_range(start, periods=n).strftime("%Y-%m-%d"))
        rows, oi = [], 10_000.0
        for i, d in enumerate(days):
            k = 3.0 if i in spike_at else 1.0
            if i - 1 in spike_at:
                oi *= 1.5
            rows.append({"date": d, "symbol": sym, "method": of_.METHOD,
                         "contracts": 1000 * k, "premium": 1e5 * k,
                         "delta_sh": 5e4 * k, "oi": oi, "delta_covered": 1000 * k,
                         "oi_src": of_.OI_SRC})
        return pd.DataFrame(rows), days

    def test_replay_is_causal_and_tags_spikes(self):
        df, days = self._hist(20, spike_at=(15,))
        rep = of_.replay(df, self.S)
        self.assertEqual(len(rep), 20)
        self.assertTrue(rep.iloc[:10]["rc"].isna().all())      # 前 10 行基线没满
        self.assertAlmostEqual(rep.iloc[12]["rc"], 1.0)
        self.assertEqual(rep.iloc[15]["tag"], "🔥全面放量")
        self.assertAlmostEqual(rep.iloc[15]["oi_next"], 50.0)   # 第二天 OI 跟上
        self.assertTrue(pd.isna(rep.iloc[16]["tag"]))
        self.assertTrue(pd.isna(rep.iloc[-1]["oi_next"]))       # 最后一行没有"下一次"

    def test_replay_uses_current_thresholds(self):
        df, _ = self._hist(20, spike_at=(15,))
        rep = of_.replay(df, _of_settings(optflow_hot=4.0))
        self.assertTrue(rep["tag"].isna().all())

    def test_replay_old_rows_without_delta_covered(self):
        df, _ = self._hist(15, spike_at=(12,))
        df = df.drop(columns=["delta_covered"])
        rep = of_.replay(df, self.S)
        self.assertEqual(rep.iloc[12]["tag"], "🔥全面放量")
        self.assertTrue(of_.replay(None, self.S).empty)

    def test_low_delta_coverage_replayed(self):
        df, _ = self._hist(15, spike_at=(12,))
        df.loc[12, "delta_covered"] = 100                       # 覆盖率 3%
        rep = of_.replay(df, self.S)
        self.assertTrue(pd.isna(rep.iloc[12]["rd"]))

    def test_forward_moves_normalized(self):
        rep = pd.DataFrame({"date": ["2026-11-02"], "symbol": ["XYZ"]})
        idx = [date(2026, 10, 26) + timedelta(days=i) for i in range(14)]
        px = [100.0] * len(idx)
        for i in range(len(idx)):                      # 平常每天 ±1%
            px[i] = 100.0 * (1.01 if i % 2 else 1.0)
        k = idx.index(date(2026, 11, 2))
        px[k + 1] = px[k] * 1.05                      # 第二天 5%
        out = of_.forward_moves(rep, {"XYZ": pd.Series(px, index=idx)})
        self.assertAlmostEqual(out.at[0, "fwd1"], 0.05, places=6)
        self.assertGreater(out.at[0, "fwd1_norm"], 3)
        self.assertIsNotNone(out.at[0, "fwd5"])
        late = pd.DataFrame({"date": [idx[-1].isoformat()], "symbol": ["XYZ"]})
        out = of_.forward_moves(late, {"XYZ": pd.Series(px, index=idx)})
        self.assertIsNone(out.at[0, "fwd1"])          # 后面没有交易日

    def test_opex(self):
        self.assertEqual(of_.third_friday(2026, 12), date(2026, 12, 18))
        self.assertTrue(of_.is_opex("2026-12-18"))
        self.assertFalse(of_.is_opex("2026-12-11"))
        # 第三个周五休市 → 周四
        self.assertTrue(of_.is_opex("2027-03-18", holidays=frozenset({date(2027, 3, 19)})))

    def test_stats_and_md(self):
        df, days = self._hist(40, spike_at=(15, 25))
        idx = [date.fromisoformat(d) for d in days] + [date(2026, 12, 30)]
        px = [100.0 + (i % 2) for i in range(len(idx))]
        st = of_.review_stats(df, {"XYZ": pd.Series(px, index=idx)}, self.S)
        self.assertEqual((st["rows"], st["ready"], st["days"]), (40, 30, 40))
        self.assertEqual(dict(st["tags"]), {"🔥全面放量": 2})
        self.assertAlmostEqual(st["per_day"], 2 / 30)
        groups = {g["name"]: g for g in st["groups"]}
        self.assertEqual(groups["任一标签"]["n"], 2)
        self.assertAlmostEqual(groups["任一标签"]["oi_next"], 50.0)
        self.assertAlmostEqual(groups["无标签 (对照)"]["oi_next"], 0.0)
        self.assertIsNotNone(st["opex"])
        md = "\n".join(of_.review_md(st, self.S))
        self.assertIn("## 期权异动复盘", md)
        self.assertIn("| 🔥全面放量 | 2 |", md)
        self.assertIn("基线已满", md)
        self.assertIn("OPEX", md)

    def test_md_empty_and_bootstrap(self):
        md = "\n".join(of_.review_md(of_.review_stats(None, {}, self.S), self.S))
        self.assertIn("还没有样本", md)
        df, _ = self._hist(5)
        md = "\n".join(of_.review_md(of_.review_stats(df, {}, self.S), self.S))
        self.assertIn("基线还没攒满", md)

    def test_review_section_and_md_wiring(self):
        import review
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "optflow_history.csv"
            with mock_attr(sc, "OPTFLOW_HISTORY", path), \
                    mock_attr(sc, "load_config",
                              lambda: (dict(sc.SETTINGS_DEFAULTS), {})), \
                    mock_attr(review, "_closes", lambda *a, **k: {}):
                self.assertIn("还没有样本", "\n".join(review.optflow_section()))
                self._hist(12)[0].to_csv(path, index=False)
                lines = review.optflow_section(today=date(2026, 12, 1))
        self.assertIn("基线已满", "\n".join(lines))
        md = review.summarize_md([], extra=["## 期权异动复盘", "x"])
        self.assertIn("## 期权异动复盘", md)
        self.assertLess(md.index("## 期权异动复盘"), md.index("不构成投资建议"))

    def test_review_section_survives_price_failure(self):
        import contextlib
        import review

        def boom(*a, **k):
            raise RuntimeError("Too Many Requests")
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "optflow_history.csv"
            self._hist(15, spike_at=(12,))[0].to_csv(path, index=False)
            with mock_attr(sc, "OPTFLOW_HISTORY", path), \
                    mock_attr(sc, "load_config",
                              lambda: (dict(sc.SETTINGS_DEFAULTS), {})), \
                    mock_attr(review, "_closes", boom), \
                    contextlib.redirect_stdout(io.StringIO()):
                md = "\n".join(review.optflow_section(today=date(2026, 12, 1)))
        self.assertIn("🔥全面放量", md)
        self.assertIn("— (0)", md)                     # 波动列留空

    def test_history_keeps_delta_covered(self):
        df = of_.append_history(None, [{"symbol": "XYZ",
                                        "optflow": {"summary": _of_summary(cov=0.5)}}],
                                "2026-12-01")
        self.assertEqual(df.iloc[0]["delta_covered"], 500)


# --- CTA 状态 (cta_state.py) ---------------------------------------------------

import cta_state as cta


def _cta_m(pct=50.0, flips=None, off_peak=0.10, vol=0.18, peak=0.20, pos=0.5):
    """手搭一个 index_model 输出。flips: {名字: distance_pct}, 正 = 翻转位在现价下方。"""
    d = {"1m": 5.0, "3m": 6.0, "6m": 8.0, "12m": 10.0}
    d.update(flips or {})
    return {"as_of": "2026-11-30", "close": 100.0, "position": pos,
            "percentile": pct, "vol": vol, "vol_peak": peak,
            "vol_peak_date": "2026-10-15", "vol_off_peak": off_peak,
            "flips": {n: {"level": round(100 / (1 + v / 100), 2),
                          "distance_pct": v, "signal": cta._sign(v)}
                      for n, v in d.items()}}


def _vix(ratio, v=16.0):
    return {"as_of": "2026-11-30", "vix": v, "vix3m": round(v / ratio, 2),
            "ratio": ratio}


class TestCtaGolden(unittest.TestCase):
    """testdata/cta_golden.json = cta-replicator (pandas, 以它为准) 算出的标准答案,
    三个仓库同一份。这里不一致 = 本仓库的 cta_state.py 和另外两份分叉了。
    有意改模型: 先在 cta-replicator 跑 tools/make_cta_golden.py, 再把文件原样复制过来。"""

    def test_matches_cta_replicator(self):
        g = json.loads((Path(__file__).parent / "testdata" / "cta_golden.json")
                       .read_text(encoding="utf-8"))
        rows = list(zip(g["dates"], g["closes"]))
        for want in g["checks"]:
            with self.subTest(date=want["date"]):
                m = cta.index_model(rows[:want["n"]])
                self.assertEqual(cta.classify(m, want["vix"])["state"], want["state"])
                # index_model 按 4 位 / 1 位小数取整, 容差按取整给
                for k, tol in (("position", 6e-5), ("exposure", 6e-5),
                               ("percentile", 0.06), ("vol_off_peak", 6e-5)):
                    self.assertAlmostEqual(m[k], want[k], delta=tol, msg=k)
                for n, f in want["flips"].items():
                    self.assertAlmostEqual(m["flips"][n]["level"], f["level"], delta=0.006)
                    self.assertAlmostEqual(m["flips"][n]["distance_pct"], f["distance_pct"],
                                           delta=0.006)
                    self.assertEqual(m["flips"][n]["signal"], f["signal"])


class TestCtaFallback(unittest.TestCase):
    """Yahoo 不通: 缓存 + Nasdaq /info。缓存读写和 Nasdaq 都在模块级被桩掉了, 这里用真函数。"""
    NOW = datetime(2026, 12, 2, 15, 45, tzinfo=sc.ET)          # 周三尾盘
    ROWS = [("2026-11-27", 100.0), ("2026-11-30", 101.0), ("2026-12-01", 102.0)]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "cta_closes.json"
        self.patches = [mock_attr(cta_state, "read_cache", _CTA_CACHE_REAL)]
        for p_ in self.patches:
            p_.__enter__()

    def tearDown(self):
        for p_ in reversed(self.patches):
            p_.__exit__()
        self.tmp.cleanup()

    def _load(self, fetch, quote):
        return cta_state.load_closes(["QQQ", "SPY"], self.NOW, self.path, sc.NYSE_HOLIDAYS,
                                     fetch=fetch, quote=quote)

    def test_yahoo_ok_writes_settled_cache(self):
        live = self.ROWS + [("2026-12-02", 99.0)]                  # 今天未收盘的那根
        data, note = self._load(lambda s: {"QQQ": live, "SPY": live},
                                lambda s: self.fail("Yahoo 好的时候不该问 Nasdaq"))
        self.assertIsNone(note)
        self.assertEqual(data["QQQ"][-1][0], "2026-12-02")       # 返回的照旧带今天
        cached = json.loads(self.path.read_text(encoding="utf-8"))["closes"]["QQQ"]
        self.assertEqual(cached[-1], ["2026-12-01", 102.0])        # 缓存只存结算的

    def test_yahoo_down_uses_cache_plus_nasdaq_live(self):
        self._load(lambda s: {"QQQ": self.ROWS, "SPY": self.ROWS}, None)

        def boom(_):
            raise RuntimeError("429")
        data, note = self._load(boom, lambda s: {"close": ("2026-12-01", 102.5),
                                                 "live": ("2026-12-02", 98.0)})
        # 12-01 的收盘缓存里已有, 不重复接; 今天的盘中价接上 -> 尾盘照样能推算
        self.assertEqual(data["QQQ"][-2:], [("2026-12-01", 102.0), ("2026-12-02", 98.0)])
        self.assertIn("Yahoo 取不到（RuntimeError: 429）", note)
        self.assertIn("QQQ 用 2026-12-01 的缓存 + Nasdaq 盘中价", note)

    def test_gap_is_not_bridged(self):
        self._load(lambda s: {"QQQ": self.ROWS[:2], "SPY": self.ROWS[:2]}, None)   # 缓存到 11-30
        data, note = self._load(lambda s: {}, lambda s: {"close": None,
                                                         "live": ("2026-12-02", 98.0)})
        self.assertEqual(data["QQQ"][-1], ("2026-11-30", 101.0))  # 缺 12-01, 今天的不接
        self.assertIn("Nasdaq 没补上", note)

    def test_holiday_is_not_a_gap(self):
        rows = [("2026-11-24", 100.0), ("2026-11-25", 101.0)]       # 11-26 感恩节
        self._load(lambda s: {"QQQ": rows, "SPY": rows}, None)
        now = datetime(2026, 11, 27, 12, 0, tzinfo=sc.ET)
        data, _ = cta_state.load_closes(["QQQ"], now, self.path, sc.NYSE_HOLIDAYS,
                                        fetch=lambda s: {},
                                        quote=lambda s: {"close": None,
                                                         "live": ("2026-11-27", 102.0)})
        self.assertEqual(data["QQQ"][-1], ("2026-11-27", 102.0))

    def test_no_cache_falls_through_to_the_old_error(self):
        data, note = self._load(lambda s: {}, lambda s: self.fail("没缓存不用问"))
        self.assertEqual((data, note), ({}, None))

    def test_yahoo_history_without_todays_bar_gets_nasdaq_live(self):
        # Yahoo 有历史但盘中没给今天那根 (SPY 齐全): 只给 QQQ 补 Nasdaq 盘中价, 尾盘照样能推算
        live = self.ROWS + [("2026-12-02", 99.0)]
        data, note = self._load(lambda s: {"QQQ": list(self.ROWS), "SPY": live},
                                lambda s: {"close": None, "live": ("2026-12-02", 98.0)}
                                if s == "QQQ" else self.fail("SPY 不用问"))
        self.assertEqual(data["QQQ"][-1], ("2026-12-02", 98.0))
        self.assertEqual(data["SPY"], live)
        self.assertEqual(note, "QQQ Yahoo 缺今天的盘中价，用 Nasdaq 盘中价")

    def test_yahoo_history_lagging_is_left_alone_outside_the_session(self):
        # 盘后 (或 Yahoo 历史缺不止一天): 不接 Nasdaq 盘中价
        after = datetime(2026, 12, 2, 16, 30, tzinfo=sc.ET)
        data, note = cta_state.load_closes(
            ["QQQ"], after, self.path, sc.NYSE_HOLIDAYS, fetch=lambda s: {"QQQ": list(self.ROWS)},
            quote=lambda s: self.fail("盘后不该问"))
        self.assertEqual((data["QQQ"][-1], note), (("2026-12-01", 102.0), None))
        data, note = self._load(lambda s: {"QQQ": self.ROWS[:2], "SPY": self.ROWS[:2]},
                                lambda s: {"close": None, "live": ("2026-12-02", 98.0)})
        self.assertEqual(data["QQQ"][-1], ("2026-11-30", 101.0))   # 缺 12-01, 不跨天接
        self.assertIn("Nasdaq 也没补上", note)

    def test_nasdaq_info_parsing(self):
        after_hours = {"data": {
            "primaryData": {"lastSalePrice": "$662.45", "isRealTime": True,
                            "lastTradeTimestamp": "Dec 2, 2026 7:05 PM ET"},
            "secondaryData": {"lastSalePrice": "$666.26", "isRealTime": False,
                              "lastTradeTimestamp": "Closed at Dec 2, 2026 4:00 PM ET"}}}
        intraday = {"data": {
            "primaryData": {"lastSalePrice": "$1,001.50", "isRealTime": True,
                            "lastTradeTimestamp": "Dec 3, 2026 3:44 PM ET"},
            "secondaryData": None}}
        pre = {"data": {
            "primaryData": {"lastSalePrice": "$660.00", "isRealTime": True,
                            "lastTradeTimestamp": "Dec 3, 2026 8:10 AM ET"},
            "secondaryData": {"lastSalePrice": "$666.26",
                              "lastTradeTimestamp": "Closed at Dec 2, 2026 4:00 PM ET"}}}
        for payload, want in (
                (after_hours, {"close": ("2026-12-02", 666.26), "live": None}),  # 盘后价不算收盘
                (intraday, {"close": None, "live": ("2026-12-03", 1001.5)}),
                (pre, {"close": ("2026-12-02", 666.26), "live": None})):         # 盘前价不算盘中
            body = io.BytesIO(json.dumps(payload).encode())
            with mock_attr(urllib.request, "urlopen", lambda req, timeout=None: body):
                self.assertEqual(_CTA_QUOTE_REAL("QQQ"), want)

    def test_block_shows_the_fallback(self):
        rows = TestCtaFetchAndBlock._rows()
        out = cta.compute(_vix(0.97), self.NOW, fetch=lambda s: {"QQQ": rows})
        out["source_note"] = "Yahoo 取不到（429）：QQQ 用 2026-11-30 的缓存 + Nasdaq 盘中价"
        self.assertIn("- ⚠️ Yahoo 取不到（429）", "\n".join(cta.block(out)))


class TestCtaClassify(unittest.TestCase):
    def test_inversion_exactly_one_is_inverted(self):
        m = _cta_m(flips={"1m": -1.0})
        self.assertEqual(cta.classify(m, _vix(1.0))["state"], "selling")
        self.assertIn("1 个月信号已翻空", cta.classify(m, _vix(1.0))["reason"])
        self.assertNotEqual(cta.classify(m, _vix(0.999))["state"], "selling")

    def test_inverted_without_a_short_signal_is_not_selling(self):
        # 倒挂但 1/3/6 个月都还是多 (只有 12 个月翻空) -> 不是 selling
        m = _cta_m(flips={"12m": -2.0})
        self.assertEqual(cta.classify(m, _vix(1.05))["state"], "neutral")

    def test_loaded_percentile_boundary(self):
        m = _cta_m(pct=90.0, flips={"1m": 2.9})
        r = cta.classify(m, _vix(0.9))
        self.assertEqual(r["state"], "loaded")
        self.assertIn("1 个月翻转位", r["reason"])
        self.assertEqual(cta.classify(_cta_m(pct=89.9, flips={"1m": 2.9}),
                                      _vix(0.9))["state"], "neutral")

    def test_loaded_flip_distance_boundary(self):
        # 不到 3% 才算; 恰好 3.0 不算
        self.assertEqual(cta.classify(_cta_m(pct=95.0, flips={"3m": 3.0}),
                                      _vix(0.9))["state"], "neutral")

    def test_twelve_month_flip_does_not_count_for_loaded(self):
        m = _cta_m(pct=97.0, flips={"12m": 0.5})
        self.assertEqual(cta.classify(m, _vix(0.9))["state"], "neutral")

    def test_loaded_cheap_hedge_note(self):
        m = _cta_m(pct=95.0, flips={"6m": 1.0})
        self.assertIn("对冲便宜", cta.classify(m, _vix(0.85, v=14.0))["reason"])
        self.assertNotIn("对冲便宜", cta.classify(m, _vix(0.85, v=15.0))["reason"])

    def test_exhausted_position_boundary(self):
        r = cta.classify(_cta_m(pct=20.0, pos=-0.2), _vix(0.97))
        self.assertEqual(r["state"], "exhausted")
        self.assertIn("仓位 -0.20（已转空）", r["reason"])
        self.assertEqual(cta.classify(_cta_m(pct=5.0, pos=-0.1999), _vix(0.97))["state"],
                         "neutral")

    def test_flat_position_at_low_percentile_is_not_exhausted(self):
        # SPY 2026-03-11: 仓位 0.00 排在低分位 (模型长期偏多), 3/25 又卖到 -0.57
        self.assertEqual(cta.classify(_cta_m(pct=5.0, pos=0.0), _vix(0.97))["state"],
                         "neutral")

    def test_exhausted_needs_vol_off_peak_and_no_inversion(self):
        self.assertEqual(cta.classify(_cta_m(pct=10.0, off_peak=0.05, pos=-0.6),
                                      _vix(0.97))["state"], "exhausted")
        self.assertEqual(cta.classify(_cta_m(pct=10.0, off_peak=0.049, pos=-0.6),
                                      _vix(0.97))["state"], "neutral")
        # 倒挂恰好 1.0 (且没有翻空信号, 不是 selling) -> 也不是 exhausted
        self.assertEqual(cta.classify(_cta_m(pct=10.0, pos=-0.6), _vix(1.0))["state"],
                         "neutral")

    def test_missing_vix_is_unknown_not_quiet(self):
        self.assertEqual(cta.classify(_cta_m(flips={"3m": -1.0}), None)["state"],
                         "unknown")
        self.assertEqual(cta.classify(_cta_m(pct=10.0, pos=-0.6), None)["state"], "unknown")
        # 不需要 VIX 的判断照常: 中位分位、无翻空 -> neutral; loaded 照判
        self.assertEqual(cta.classify(_cta_m(), None)["state"], "neutral")
        self.assertEqual(cta.classify(_cta_m(pct=95.0, flips={"1m": 1.0}),
                                      None)["state"], "loaded")


class TestCtaModel(unittest.TestCase):
    def test_ewma_seeded_with_first_squared_return(self):
        v = cta.ewma_vols([100.0, 101.0, 100.0])
        self.assertIsNone(v[0])
        r1, r2 = 0.01, 100.0 / 101.0 - 1
        self.assertAlmostEqual(v[1], math.sqrt(r1 ** 2 * 252))
        self.assertAlmostEqual(v[2], math.sqrt((0.94 * r1 ** 2 + 0.06 * r2 ** 2) * 252))

    def test_percentile_is_mid_rank(self):
        pos = [None] + [0.1] * 200 + [0.5] * 100 + [0.3]
        # 301 个有效值: 200 个低于 0.3, 1 个等于 (自己)
        self.assertAlmostEqual(cta.percentile(pos), (200 + 0.5) / 301 * 100)
        self.assertIsNone(cta.percentile([0.1] * 251))

    def test_percentile_uses_last_2520(self):
        pos = [-1.0] * 1000 + [0.5] * 2519 + [0.0]
        self.assertAlmostEqual(cta.percentile(pos), 0.5 / 2520 * 100)

    def test_flip_levels_and_position_clip(self):
        closes = [100.0 + 0.1 * i for i in range(300)]
        f = cta.flip_levels(closes)
        self.assertEqual(f["1m"]["level"], round(closes[-22], 2))
        self.assertGreater(f["1m"]["distance_pct"], 0)
        pos, _ = cta.positions(closes)
        self.assertIsNone(pos[0])
        self.assertEqual(pos[-1], 1.0)          # 低波动全多 -> 杠杆封顶后被 clip

    def test_exposure_is_unclipped_and_ranked(self):
        closes = [100 * 1.001 ** i for i in range(300)]
        exp, _ = cta.exposures(closes)
        self.assertAlmostEqual(exp[-1], cta.MAX_LEV)     # 4/4 多 x 杠杆上限 2
        # 一半窗口顶在 +1 (同 SPY): 截断后的 mid-rank 到不了 90, 敞口的能
        self.assertLess(cta.percentile([0.0] * 1260 + [1.0] * 1260), cta.LOADED_PCTL)
        self.assertGreater(cta.percentile([0.0] * 1260 + [1.0 + i / 1260 for i in range(1260)]), 99)

    def test_short_history_raises(self):
        with self.assertRaises(cta.CtaError):
            cta.index_model([(f"d{i}", 100.0 + i) for i in range(300)])


class TestCtaFetchAndBlock(unittest.TestCase):
    ROWS = [("2026-11-27", 100.0), ("2026-11-30", 101.0), ("2026-12-01", 99.0)]

    def test_unsettled_bar_dropped(self):
        open_ = datetime(2026, 12, 1, 15, 50, tzinfo=sc.ET)
        self.assertEqual(cta.drop_unsettled(self.ROWS, open_)[-1][0], "2026-11-30")
        just = datetime(2026, 12, 1, 16, 10, tzinfo=sc.ET)
        self.assertEqual(cta.drop_unsettled(self.ROWS, just)[-1][0], "2026-11-30")
        settled = datetime(2026, 12, 1, 16, 20, tzinfo=sc.ET)
        self.assertEqual(cta.drop_unsettled(self.ROWS, settled)[-1][0], "2026-12-01")
        nxt = datetime(2026, 12, 2, 9, 40, tzinfo=sc.ET)
        self.assertEqual(cta.drop_unsettled(self.ROWS, nxt)[-1][0], "2026-12-01")

    @staticmethod
    def _rows(n=600, seed=3):
        rng = np.random.default_rng(seed)
        px = 100 * np.cumprod(1 + rng.normal(0.0003, 0.012, n))
        days = pd.bdate_range(end="2026-11-30", periods=n)
        return [(d.date().isoformat(), float(p)) for d, p in zip(days, px)]

    def test_compute_reports_missing_index_and_neutral_reason(self):
        now = datetime(2026, 12, 1, 9, 40, tzinfo=sc.ET)
        out = cta.compute(_vix(0.97), now,
                          fetch=lambda syms: {"XYZ": [], "QQQ": self._rows()})
        self.assertIn("QQQ", out["indexes"])
        self.assertTrue(any(e.startswith("SPY") for e in out["errors"]))
        self.assertTrue(out["indexes"]["QQQ"]["reason"])   # neutral 也有一句
        text = "\n".join(cta.block(out))
        self.assertIn("## 市场状态（CTA）", text)
        self.assertIn("取数失败 SPY", text)
        self.assertIn("截至 2026-11-30 收盘", text)

    def test_compute_all_missing_raises(self):
        now = datetime(2026, 12, 1, 9, 40, tzinfo=sc.ET)
        with self.assertRaises(cta.CtaError):
            cta.compute(None, now, fetch=lambda syms: {})

    def test_block_unknown_and_failure(self):
        now = datetime(2026, 12, 1, 9, 40, tzinfo=sc.ET)
        rows = self._rows()
        out = cta.compute(None, now, fetch=lambda syms: {"QQQ": rows, "SPY": rows})
        text = "\n".join(cta.block(out))
        self.assertIn("VIX 收盘没取到", text)
        self.assertIn("⚠️ CTA 状态取不到 (boom)", "\n".join(cta.block(None, "boom")))

    @staticmethod
    def _live_rows(last_move: float, n=600, seed=3):
        """_rows() 结尾一段稳步上涨, 再接一根今天 (12-01) 的盘中 bar: 收盘价 × (1 + last_move)。"""
        rows = TestCtaFetchAndBlock._rows(n, seed)
        rows = rows[:-80] + [(d, rows[-81][1] * 1.004 ** (i + 1))
                             for i, (d, _) in enumerate(rows[-80:])]
        return rows + [("2026-12-01", rows[-1][1] * (1 + last_move))]

    def test_projection_flags_a_flip_at_close(self):
        now = datetime(2026, 12, 1, 15, 45, tzinfo=sc.ET)
        rows = self._live_rows(-0.12)                   # 尾盘大跌 12%: 1 个月信号必翻空
        out = cta.compute(_vix(0.97), now, fetch=lambda s: {"QQQ": rows},
                          with_projection=True)
        q = out["indexes"]["QQQ"]
        self.assertEqual(q["as_of"], "2026-11-30")      # 状态仍按上一个收盘
        pj = q["projection"]
        self.assertEqual(pj["date"], "2026-12-01")
        self.assertEqual(pj["turned"].get("1m"), "short")
        self.assertLessEqual(pj["delta"], -cta.PROJ_ALERT_DELTA)
        self.assertFalse(pj["alert"])                   # 默认只进报告 (回测: 没有额外信息)
        text = "\n".join(cta.block(out))
        self.assertIn("按现价", text)
        self.assertNotIn("⚠️ 按现价", text)
        self.assertIn("1 个月信号翻空", text)
        self.assertIn("「按现价收盘」用当天盘中价", text)
        self.assertEqual(cta.alert_reasons(out), [])
        # 机制还在: 把 QQQ 加回 PROJ_ALERT_SYMBOLS 就带 ALERT
        with mock_attr(cta, "PROJ_ALERT_SYMBOLS", ("QQQ",)):
            out = cta.compute(_vix(0.97), now, fetch=lambda s: {"QQQ": rows},
                              with_projection=True)
        text = "\n".join(cta.block(out))
        self.assertIn("⚠️ 按现价", text)
        self.assertIn("按模型 CTA 收盘后要减仓", text)
        self.assertRegex(cta.alert_reasons(out)[0], r"^CTA QQQ (\S+/)?1m(/\S+)?翻空 Δ-0\.\d\d$")

    def test_alert_only_for_listed_symbols(self):
        # 同样尾盘大跌 12%: 默认两个都不带 ALERT; 只列 QQQ 时只有 QQQ 带
        now = datetime(2026, 12, 1, 15, 45, tzinfo=sc.ET)
        rows = self._live_rows(-0.12)
        fetch = lambda s: {"QQQ": rows, "SPY": rows}         # noqa: E731
        out = cta.compute(_vix(0.97), now, fetch=fetch, with_projection=True)
        self.assertEqual(cta.alert_reasons(out), [])
        with mock_attr(cta, "PROJ_ALERT_SYMBOLS", ("QQQ",)):
            out = cta.compute(_vix(0.97), now, fetch=fetch, with_projection=True)
        q, s_ = out["indexes"]["QQQ"]["projection"], out["indexes"]["SPY"]["projection"]
        self.assertEqual(q["delta"], s_["delta"])
        self.assertLessEqual(s_["delta"], -cta.PROJ_ALERT_DELTA)
        self.assertTrue(q["alert"])
        self.assertFalse(s_["alert"])
        self.assertEqual([r.split()[1] for r in cta.alert_reasons(out)], ["QQQ"])
        self.assertNotIn("⚠️", cta.projection_line(out["indexes"]["SPY"]))
        self.assertIn("1 个月信号翻空", cta.projection_line(out["indexes"]["SPY"]))

    def test_flip_alone_is_reported_but_not_an_alert(self):
        # 只翻空、仓位降得不多: 报告里写, 不推 ALERT (回测里是噪音)
        m = {"position": 0.5, "projection": {
            "date": "2026-12-01", "price": 100.0, "position": 0.2, "delta": -0.30,
            "flips": {"1m": {"level": 101.0, "distance_pct": -0.99, "signal": -1.0}},
            "turned": {"1m": "short"}, "near": [], "alert": False}}
        line = cta.projection_line(m)
        self.assertIn("1 个月信号翻空", line)
        self.assertNotIn("⚠️", line)
        self.assertEqual(cta.alert_reasons({"indexes": {"QQQ": m}}), [])

    def test_projection_quiet_day_and_near_line(self):
        now = datetime(2026, 12, 1, 15, 45, tzinfo=sc.ET)
        rows = self._live_rows(0.001)
        out = cta.compute(_vix(0.97), now, fetch=lambda s: {"QQQ": rows},
                          with_projection=True)
        pj = out["indexes"]["QQQ"]["projection"]
        self.assertEqual(pj["turned"], {})
        self.assertFalse(pj["alert"])
        self.assertEqual(cta.alert_reasons(out), [])
        self.assertIn("没有信号翻转", cta.projection_line(out["indexes"]["QQQ"]))
        # 1 个月翻转位离现价 0.1%: 贴线, 但还没翻 -> 不 ALERT
        m = dict(out["indexes"]["QQQ"])
        m["projection"] = dict(pj, near=["1m"])
        line = cta.projection_line(m)
        self.assertIn("1 个月贴线", line)
        self.assertNotIn("⚠️", line)

    def test_projection_big_deleverage_without_flip_alerts(self):
        m = {"position": 0.8, "projection": {
            "date": "2026-12-01", "price": 100.0, "position": 0.25, "delta": -0.55,
            "flips": {}, "turned": {}, "near": [], "alert": True}}
        self.assertIn("没有信号翻转；按模型 CTA 收盘后要减仓", cta.projection_line(m))
        self.assertEqual(cta.alert_reasons({"indexes": {"SPY": m}}), ["CTA SPY 减仓 Δ-0.55"])

    def test_projection_missing_today_bar_and_open_mode(self):
        rows = self._rows()                              # 最后一根是 11-30, 今天没有 bar
        now = datetime(2026, 12, 1, 15, 45, tzinfo=sc.ET)
        out = cta.compute(_vix(0.97), now, fetch=lambda s: {"QQQ": rows},
                          with_projection=True)
        self.assertIsNone(out["indexes"]["QQQ"]["projection"])
        self.assertIn("盘中价没取到", "\n".join(cta.block(out)))
        self.assertEqual(cta.alert_reasons(out), [])
        # 开盘报告不推算, 也不出这一行
        out = cta.compute(_vix(0.97), now, fetch=lambda s: {"QQQ": self._live_rows(-0.12)})
        self.assertNotIn("projection", out["indexes"]["QQQ"])
        self.assertNotIn("按现价", "\n".join(cta.block(out)))

    def test_report_alert_reasons_include_cta_projection(self):
        regime = dict(TestRenderOpenZoneAlert.REGIME)
        now = datetime(2026, 12, 1, 15, 45, tzinfo=sc.ET)
        fetch = lambda s: {"QQQ": self._live_rows(-0.12)}    # noqa: E731
        regime["cta"] = cta.compute(_vix(0.97), now, fetch=fetch, with_projection=True)
        self.assertFalse(any(r.startswith("CTA") for r in
                             sc.report_alert_reasons([], regime, stops=False)))
        with mock_attr(cta, "PROJ_ALERT_SYMBOLS", ("QQQ",)):
            regime["cta"] = cta.compute(_vix(0.97), now, fetch=fetch, with_projection=True)
        reasons = sc.report_alert_reasons([], regime, stops=False)
        self.assertTrue(any(r.startswith("CTA QQQ") for r in reasons))

    def test_scanner_wiring_never_raises_and_renders_first(self):
        now = datetime(2026, 12, 1, 9, 40, tzinfo=sc.ET)
        regime = dict(TestRenderOpenZoneAlert.REGIME)

        def boom(_):
            raise RuntimeError("yahoo down")
        sc.attach_cta(regime, now, fetch=boom)
        self.assertIsNone(regime["cta"])
        self.assertIn("yahoo down", regime["cta_error"])
        text = sc.render_open([], regime, now, sc.SETTINGS_DEFAULTS)
        self.assertIn("CTA 状态取不到", text)
        rows = self._rows()
        regime = dict(TestRenderOpenZoneAlert.REGIME)
        sc.attach_cta(regime, now, fetch=lambda syms: {"QQQ": rows, "SPY": rows})
        text = sc.render_open([], regime, now, sc.SETTINGS_DEFAULTS)
        self.assertLess(text.index("市场状态（CTA）"), text.index("市场状态 (VIX/VIX3M)"))
        ivdf = pd.DataFrame(columns=["date", "symbol", "iv30", "rv30"])
        close = sc.render_close([], regime, ivdf, now.replace(hour=15, minute=45))
        self.assertIn("**QQQ** 纳指 100", close)
        self.assertLess(close.index("市场状态（CTA）"), close.index("市场状态 (VIX/VIX3M)"))
        # 没跑 attach_cta 的 regime (旧 latest json / 测试夹具) 不出这段
        self.assertNotIn("CTA", sc.render_open([], dict(TestRenderOpenZoneAlert.REGIME),
                                               now, sc.SETTINGS_DEFAULTS))

    def test_regime_records_settled_vix_close_not_intraday(self):
        from unittest.mock import patch
        idx = pd.bdate_range(end=pd.Timestamp(datetime.now(sc.ET).date())
                             - pd.offsets.BDay(1), periods=60)
        series = {"VIX": pd.Series([16.0] * 60, index=idx),
                  "VIX3M": pd.Series([16.5] * 60, index=idx)}
        now = datetime.now(sc.ET).replace(tzinfo=None)

        def cboe(n):
            if n in series:
                return series[n]
            raise RuntimeError("no vxn")
        with patch.object(sc, "_cboe_series", side_effect=cboe), \
             patch.object(sc, "_intraday_level",
                          side_effect=lambda n: ({"VIX": 25.0, "VIX3M": 20.0}[n],
                                                 now, "Yahoo")), \
             patch.object(sc, "fetch_vx_curve", return_value={}), \
             patch.object(sc, "fetch_vvix", return_value={}), \
             patch.object(sc, "fetch_move", return_value={}):
            r = sc.fetch_regime(sc.SETTINGS_DEFAULTS)
        self.assertTrue(r["intraday"])
        self.assertAlmostEqual(r["ratio"], 1.25)             # 盘中点照旧驱动 regime
        self.assertEqual(r["vix_close"]["ratio"], round(16.0 / 16.5, 3))
        self.assertEqual(r["vix_close"]["as_of"], str(idx[-1].date()))

class TestOptflowSameDayVolume(unittest.TestCase):
    """Yahoo 对当天没成交的合约照样带着上次成交那天的 volume (2026-12-02 实测 KO)。"""

    @staticmethod
    def _df(rows):
        """rows: (strike, lastPrice, volume, oi, iv, lastTradeDate UTC 字符串)"""
        df = pd.DataFrame(rows, columns=["strike", "lastPrice", "volume",
                                         "openInterest", "impliedVolatility",
                                         "lastTradeDate"])
        df["lastTradeDate"] = pd.to_datetime(df["lastTradeDate"], utc=True)
        return df

    def test_prior_day_volume_excluded(self):
        calls = self._df([(100, 2.0, 1000, 500, 0.3, "2026-12-01 20:30"),   # 当天 15:30 ET
                          (65, 31.45, 13017, 0, 0.3, "2026-11-30 20:39"),  # 昨天的套利盘
                          (1.5, 224.0, 10, 0, 0.3, "2026-08-17 14:07")])   # 几个月前
        sm = of_.summarize_chain([("2026-12-18", calls, None)], 100.0, OF_NOW)
        self.assertEqual(sm["trade_day"], "2026-12-01")
        self.assertEqual(sm["contracts"], 1000)
        self.assertEqual(sm["stale_contracts"], 13027)
        self.assertEqual(sm["deep_itm_call_premium"], 0)
        self.assertEqual(sm["top"]["strike"], 100)

    def test_trade_day_is_latest_in_chain_for_off_hours_runs(self):
        # 美东次日凌晨手工跑: 今天还没开盘, 最近成交日是前一天
        late = OF_NOW.replace(day=2, hour=2)
        calls = self._df([(100, 2.0, 800, 500, 0.3, "2026-12-01 20:59"),
                          (90, 9.0, 50, 500, 0.3, "2026-11-30 18:00")])
        sm = of_.summarize_chain([("2026-12-18", calls, None)], 100.0, late)
        self.assertEqual(sm["trade_day"], "2026-12-01")
        self.assertEqual(sm["contracts"], 800)

    def test_et_date_boundary(self):
        # 21:30 UTC = 16:30 ET 同一天; 04:30 UTC 次日 = 23:30 ET 前一天
        self.assertEqual(of_._trade_day(pd.Timestamp("2026-12-01 21:30", tz="UTC"),
                                        OF_NOW.tzinfo), "2026-12-01")
        self.assertEqual(of_._trade_day(pd.Timestamp("2026-12-02 04:30", tz="UTC"),
                                        OF_NOW.tzinfo), "2026-12-01")
        self.assertIsNone(of_._trade_day(None, OF_NOW.tzinfo))
        self.assertIsNone(of_._trade_day(pd.NaT, OF_NOW.tzinfo))

    def test_v1_rows_not_in_baseline(self):
        h = _of_hist(12, method="v1")
        self.assertEqual(len(of_.history_rows(h, "XYZ", "2026-12-31")), 0)
        self.assertEqual(of_.METHOD, "v2")


# --------------------------------------------------------------------------
# Schedule 13D (sched13d.py) —— 样本是 SEC 上的真实申报 (testdata/13d/), 日期 / 股数 /
# 价格逐条对过原文
# --------------------------------------------------------------------------
import sched13d as sd  # noqa: E402

D13_DIR = Path(__file__).resolve().parent / "testdata" / "13d"
COHR_CIK, RKLB_CIK, BRK_CIK, KO_CIK = 820318, 1819994, 1067983, 21344


def _d13(name, cik=None):
    info = sd.parse_xml((D13_DIR / name).read_bytes())
    return info, sd.summarize(info, cik if cik is not None else info["issuer_cik"])


class TestSched13D(unittest.TestCase):

    def test_parse_cover_fields(self):
        info, _ = _d13("COHR_2026-02-11.xml")
        self.assertEqual((info["form"], info["amendment"], info["event_date"], info["issuer_cik"]),
                         ("SCHEDULE 13D/A", 6, "2026-02-09", COHR_CIK))
        self.assertEqual(info["persons"], [{"name": "BCPE Watson (DE) BML, LP",
                                            "shares": 0.0, "pct": 0.0}])

    def test_block_sale_exit(self):
        # Bain 2/9 以 $235.58 大宗卖出 9,437,238 股, 合计 $2,223,224,528.04, 持股降到 0
        _, s = _d13("COHR_2026-02-11.xml")
        self.assertEqual((s["tier"], s["label"]), ("important", "大股东清仓 / 降到 5% 以下"))
        self.assertIn("持 0 股 (0%), 事件日 2026-02-09", s["detail"])
        self.assertIn("02-09 大宗卖出 9,437,238 股 @ $235.58 (≈$22.23 亿)", s["detail"])
        self.assertIn("拟分给合伙人用于慈善捐赠 338,608 股", s["detail"])

    def test_conversion_lists_every_source_class(self):
        # 11/24: 20,977 股 B-1 + 33,135 股 B-2 优先股 -> 7,592,307 股普通股, 当天大宗卖出
        # 7,500,000 @ $143.37, 剩下 92,307 股拟分给合伙人 (7,592,307 - 7,500,000)
        _, s = _d13("COHR_2025-11-24.xml")
        self.assertEqual(s["label"], "大股东减持")
        self.assertIn("11-24 转换 20,977 股 Series B-1 可转换优先股 + 33,135 股 Series B-2 "
                      "可转换优先股 → 7,592,307 股 普通股", s["detail"])
        self.assertIn("11-24 大宗卖出 7,500,000 股 @ $143.37 (≈$10.75 亿)", s["detail"])
        self.assertIn("92,307 股", s["detail"])
        self.assertNotIn("in accordance", s["detail"])

    def test_sell_to_cover_aggregate_with_checked_vwap(self):
        # 合计 18,857 股 = 5 笔 (1,349 + 951 + 3,465 + 11,010 + 2,082), 加权均价 $69.59;
        # 合计句和第一笔只隔冒号 —— 不能把第一笔的 $66.8288 当成均价
        _, s = _d13("RKLB_2026-03-30.xml")
        self.assertEqual(s["label"], "大股东签 10b5-1 卖出计划")
        self.assertIn("03-27 签 10b5-1 卖出计划, 最多 5,000,000 股, 2026-07-08 到期", s["detail"])
        self.assertIn("03-02 卖出 18,857 股 @ 均价 $69.59", s["detail"])
        self.assertIn("RSU 归属代扣税 (sell-to-cover), 5 笔", s["detail"])
        self.assertNotIn("66.83", s["detail"])
        acts = sd.actions(sd.parse_xml((D13_DIR / "RKLB_2026-03-30.xml").read_bytes())["tx"])
        sale = next(a for a in acts if a["kind"] == "sell")
        self.assertAlmostEqual(sale["price"], (1349 * 66.8288 + 951 * 67.9207 + 3465 * 69.1034
                                               + 11010 * 70.0313 + 2082 * 70.6170) / 18857)

    def test_repurchase_agreement_is_holders_sale(self):
        # #49 评审: KO 样本 —— Coke Consolidated 向 KO 子公司 (Seller) 回购全部 18,835,460 股,
        # 总价 $2,392,103,420。按被持有方 (317540) 看, 申报人这边是协议卖出、清仓
        info, s = _d13("KO_2025-11-10.xml", 317540)
        self.assertEqual((s["tier"], s["label"]), ("important", "大股东清仓 / 降到 5% 以下"))
        self.assertIn("11-07 协议卖出 18,835,460 股, 总价 $23.92 亿 (折合 $127.00/股)", s["detail"])
        a = sd.actions("On May 1, 2026, the Reporting Person agreed to purchase from the Issuer "
                       "1,000 shares for an aggregate purchase price of $50,000.")[0]
        self.assertEqual((a["kind"], a["shares"], a["total"], a["price"]), ("buy", 1000, 50000.0, 50.0))

    def test_total_without_per_share_price_is_shown(self):
        # #49 评审: 只有合计金额也照写
        a = sd.actions("On March 2, 2026, X sold 100 shares for an aggregate amount of $1,000.")[0]
        self.assertEqual((a["price"], a["total"]), (None, 1000.0))
        self.assertEqual(sd.action_text(a), "03-02 卖出 100 股, 合计 $1,000")

    def test_direct_per_share_price(self):
        # #49 评审: "at $10.00 per share" 和 "price of $10.00" 一样明确
        a = sd.actions("On March 2, 2026, the Reporting Person sold 100 shares of Common Stock "
                       "at $10.00 per share.")[0]
        self.assertEqual((a["date"], a["shares"], a["price"], a["vwap"]), ("2026-03-02", 100, 10.0, False))
        a = sd.actions("On March 2, 2026, X sold 1,000 shares at a weighted average of "
                       "$12.50 per share.")[0]
        self.assertEqual((a["price"], a["vwap"]), (12.5, True))
        self.assertIn("@ $10.00", sd.action_text(sd.actions(
            "On March 2, 2026, X sold 100 shares at $10.00 per share.")[0]))

    def test_aggregate_without_matching_legs_has_no_price(self):
        text = ("During the past sixty days, X sold an aggregate of 1,000 shares of Common Stock "
                "as follows: On March 2, 2026, X sold 600 shares at a weighted average price of "
                "$10.00. On March 3, 2026, X sold 300 shares at a weighted average price of $11.00.")
        sale = next(a for a in sd.actions(text) if a["kind"] == "sell")
        self.assertEqual((sale["shares"], sale["price"]), (1000, None))     # 600+300 ≠ 1000

    def test_plan_dates_from_following_sentence(self):
        _, s = _d13("RKLB_2025-06-17.xml")
        self.assertIn("06-13 签 10b5-1 卖出计划, 最多 5,000,000 股, 09-15 起可卖, 2025-12-17 到期",
                      s["detail"])

    def test_gift_total_counts_each_recipient(self):
        # 900 万股给 Susan Thompson Buffett 基金会 + 100 万股给另外三家各一份 = 1,200 万股,
        # 正好是当天 8,000 股 A 转出的 B 股数
        _, s = _d13("BRK-B_2026-07-15.xml")
        self.assertEqual((s["tier"], s["label"]), ("headline", "大股东捐赠"))
        # 13D 报的是 A 股 —— 写明, 不然 188,290 看着像 B 股
        self.assertIn("Warren E. Buffett 持 188,290 股 Class A 普通股 (38.2%)", s["detail"])
        self.assertIn("07-14 转换 8,000 股 Class A 普通股 → 12,000,000 股 Class B 普通股", s["detail"])
        self.assertIn("07-14 捐赠 12,000,000 股 (无对价)", s["detail"])
        self.assertEqual(sd._recipients("to each of the Sherwood Foundation, the Howard G. "
                                        "Buffett Foundation and the NoVo Foundation."), 3)

    def test_fund_distribution_range_and_boilerplate(self):
        # Khosla: 1/10~2/4 共 7 次分给 LP, 合计 1,150 万股; Item 4 是套话, 不算表态
        info, s = _d13("RKLB_2025-02-18.xml")
        self.assertEqual((s["tier"], s["label"]), ("headline", "基金实物分配给出资人"))
        self.assertIn("01-10~02-04 实物分配给出资人 11,500,000 股", s["detail"])
        self.assertIsNone(sd.activist(info["purpose"]))

    def test_company_as_filer_is_not_listed(self):
        # KO 申报的是它持有的 Coca-Cola Consolidated —— 不是 KO 的大股东
        info, s = _d13("KO_2025-11-10.xml", KO_CIK)
        self.assertEqual(info["issuer"], "Coca-Cola Consolidated, Inc.")
        self.assertIsNone(s)

    def test_activist_needs_affirmative_sentence(self):
        self.assertEqual(sd.activist("On May 1, 2026, the Reporting Persons delivered a letter "
                                     "to the Board urging a review of strategic alternatives."),
                         "letter to the Board")
        self.assertIsNotNone(sd.activist("The Reporting Persons intend to nominate two "
                                         "director candidates at the 2027 annual meeting."))
        self.assertIsNone(sd.activist("The Reporting Persons do not currently have any plans or "
                                      "proposals relating to a proxy contest or board representation."))

    def test_xml_url(self):
        self.assertEqual(sd.xml_url("https://www.sec.gov/Archives/edgar/data/1/0001/"
                                    "xslSCHEDULE_13D_X02/primary_doc.xml"),
                         "https://www.sec.gov/Archives/edgar/data/1/0001/primary_doc.xml")


class TestSched13DEvents(unittest.TestCase):
    TODAY = date(2026, 2, 12)

    def _client(self, doc, cik=COHR_CIK, form="SCHEDULE 13D/A"):
        subs = _subs8k(cik, [("0001-26-000001", "2026-02-11", form, "",
                              "2026-02-11T16:30:00.000Z", "xslSCHEDULE_13D_X02/primary_doc.xml")])
        docs = {"primary_doc.xml": doc} if doc is not None else {}
        return _FakeSec(subs, docs, tickers={"0": {"ticker": "COHR", "cik_str": cik}})

    def test_event_shape_and_cache(self):
        c = self._client((D13_DIR / "COHR_2026-02-11.xml").read_bytes())
        cache = {}
        evs, st = k8.events_for(c, COHR_CIK, self.TODAY, {}, [40], d13_cache=cache)
        self.assertEqual(len(evs), 1)
        e = evs[0]
        self.assertEqual((e["src"], e["form"], e["tier"], e["amend"], e["pending"]),
                         ("13d", "13D/A", "important", False, False))
        self.assertTrue(c.urls[-1].endswith("/000126000001/primary_doc.xml"))   # 原始 XML
        self.assertIn("xslSCHEDULE_13D_X02", e["url"])                           # 链接给渲染页
        line = k8.event_line("COHR", e, new=True)
        self.assertTrue(line.startswith("- 🟠 🆕 **COHR** 13D/A: 大股东清仓 / 降到 5% 以下"), line)
        self.assertIn("@ $235.58", line)
        n = c.requests
        k8.events_for(c, COHR_CIK, self.TODAY, {}, [40], d13_cache=cache)
        self.assertEqual(c.requests, n + 1)          # 只多 submissions, XML 走缓存
        self.assertEqual(sc._sec_kind(e), "13D")

    def test_filer_side_13d_skipped_and_cached(self):
        c = self._client((D13_DIR / "KO_2025-11-10.xml").read_bytes(), cik=KO_CIK)
        cache = {}
        evs, _ = k8.events_for(c, KO_CIK, self.TODAY, {}, [40], d13_cache=cache)
        self.assertEqual(evs, [])
        self.assertEqual(next(iter(cache.values()))["doc"]["issuer_cik"], 317540)

    def test_cache_is_subject_independent(self):
        # #49 评审: 同一份申报先在申报人 (KO) 那里看到、再在被持有方那里看到 ——
        # 缓存不能把"对 KO 跳过"的结论带给被持有方
        raw = (D13_DIR / "KO_2025-11-10.xml").read_bytes()
        cache = {}
        k8.events_for(self._client(raw, cik=KO_CIK), KO_CIK, self.TODAY, {}, [40], d13_cache=cache)
        c2 = self._client(raw, cik=317540)
        evs, _ = k8.events_for(c2, 317540, self.TODAY, {}, [40], d13_cache=cache)
        self.assertEqual(len(evs), 1)
        self.assertEqual(c2.requests, 1)                 # 只有 submissions, XML 走缓存
        self.assertIn("THE COCA-COLA COMPANY", evs[0]["snippet"])

    def test_13d_has_its_own_fetch_budget(self):
        # #49 评审: 13D 不能用掉 8-K 正文 / 增发封面的预算
        c = self._client((D13_DIR / "COHR_2026-02-11.xml").read_bytes())
        budget, d13b = [0], [1]
        evs, st = k8.events_for(c, COHR_CIK, self.TODAY, {}, budget, d13_cache={}, d13_budget=d13b)
        self.assertEqual((budget, d13b, evs[0]["tier"]), ([0], [0], "important"))
        evs, st = k8.events_for(c, COHR_CIK, self.TODAY, {}, [40], d13_cache={}, d13_budget=[0])
        self.assertEqual((evs[0]["pending"], st["missing"], st["missing_13d"]), (True, 0, 1))

    def test_missing_xml_is_pending_headline(self):
        c = self._client(None)
        c.get = lambda url: (_ for _ in ()).throw(_urlerr.URLError("timeout"))
        evs, st = k8.events_for(c, COHR_CIK, self.TODAY, {}, [40], d13_cache={})
        # #49 评审: 13D 没拉到单独计数, 不算进 8-K 正文 / 封面
        self.assertEqual((evs[0]["tier"], evs[0]["pending"], st["missing"], st["missing_13d"]),
                         ("headline", True, 0, 1))
        lines = sc.k8_status_lines([{"symbol": "COHR", "8k": {"events": evs, **st}}],
                                   {"enabled": True})
        self.assertEqual(lines, ["- ⚠️ 13D 原文没拉全: COHR — 先按 ⚪ 列, 下次扫描补齐"])

    def test_13d_failures_do_not_trip_8k_breaker(self):
        # #49 评审: 连续 3 份 13D 取数失败不能让这只票被判 "SEC 挂了"、丢掉 8-K
        subs = _subs8k(COHR_CIK, [(f"0001-26-00000{i}", "2026-02-11", "SCHEDULE 13D/A", "",
                                   "2026-02-11T16:30:00.000Z", f"xsl/primary_{i}.xml")
                                  for i in range(4)]
                       + [("0001-26-000009", "2026-02-10", "8-K", "5.02",
                           "2026-02-10T16:30:00.000Z", "k.htm")])
        docs = {"k.htm": _doc8k(("5.02", "Departure of Directors", "On February 9, 2026, a "
                                 "director resigned from the Board."))}
        c = _FakeSec(subs, docs, tickers={"0": {"ticker": "COHR", "cik_str": COHR_CIK}})
        real_get = c.get

        def get(url):
            if "primary_" in url:
                c.requests += 1
                raise _urlerr.URLError("timeout")
            return real_get(url)
        c.get = get
        evs, st = k8.events_for(c, COHR_CIK, self.TODAY, {}, [40], d13_cache={})
        self.assertEqual(st["missing_13d"], 4)
        k8_ev = [e for e in evs if e.get("src") != "13d"]
        self.assertEqual(len(k8_ev), 1)
        self.assertFalse(k8_ev[0]["body_missing"])

    def test_bad_xml_does_not_break_symbol(self):
        c = self._client(b"<not xml")
        cache = {}
        evs, st = k8.events_for(c, COHR_CIK, self.TODAY, {}, [40], d13_cache=cache)
        self.assertIn("原文解析失败", evs[0]["snippet"])
        # Copilot 第四轮: 解析失败 (SEC 回错误页) 不缓存、标 pending, 下次重拉
        self.assertEqual((cache, evs[0]["pending"], st["missing_13d"]), ({}, True, 1))
        c.docs["primary_doc.xml"] = (D13_DIR / "COHR_2026-02-11.xml").read_bytes()
        evs, _ = k8.events_for(c, COHR_CIK, self.TODAY, {}, [40], d13_cache=cache)
        self.assertEqual((evs[0]["tier"], evs[0]["pending"]), ("important", False))

    def test_disabled_without_cache(self):
        c = self._client((D13_DIR / "COHR_2026-02-11.xml").read_bytes())
        evs, _ = k8.events_for(c, COHR_CIK, self.TODAY, {}, [40])
        self.assertEqual(evs, [])

    def test_alert_reason_and_hits(self):
        e = k8.d13_event("SCHEDULE 13D/A", "a1", "2026-02-11", "", "u",
                         {"tier": "important", "label": "大股东减持", "detail": "x"})
        res = [{"symbol": "COHR", "8k": {"events": [e], "new": [e]}}]
        self.assertEqual(sc.k8_alert_hits(res), {("13D", "important"): ["COHR"]})


# 为什么在动 (whymove.py)
# --------------------------------------------------------------------------
import whymove as wm  # noqa: E402

WM_TODAY = date(2026, 11, 30)
WM_RSS = b"""<?xml version="1.0"?><rss><channel><title>Yahoo! Finance: NVDA News</title>
<item><title>Nvidia slides as rival chip wins hyperscaler deal</title>
<link>https://finance.yahoo.com/news/a.html</link><pubDate>Mon, 30 Nov 2026 15:10:00 +0000</pubDate></item>
<item><title>Older story</title><link>https://finance.yahoo.com/news/b.html</link>
<pubDate>Fri, 27 Nov 2026 10:00:00 +0000</pubDate></item>
<item><title>Analysts weigh in</title><link>https://finance.yahoo.com/news/c.html</link>
<pubDate>Mon, 30 Nov 2026 18:00:00 +0000</pubDate></item>
</channel></rss>"""


def _wm_series(beta=1.5, today_bench=-0.02, today_idio=-0.05, n=200, seed=7,
               end=WM_TODAY):
    """基准 + 个股收盘: 过去 n-1 天个股 = β×基准 + 小噪声, 今天加一笔自身冲击。"""
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range(end=pd.Timestamp(end), periods=n)
    rb = rng.normal(0, 0.01, n)
    rs = beta * rb + rng.normal(0, 0.005, n)
    rb[-1], rs[-1] = today_bench, beta * today_bench + today_idio
    bench = pd.Series(100 * np.cumprod(1 + rb), index=idx)
    stock = pd.Series(50 * np.cumprod(1 + rs), index=idx)
    return stock, bench


class TestWhyMove(unittest.TestCase):
    S = {**sc.SETTINGS_DEFAULTS}

    def test_beta_resid_splits_market_and_own(self):
        stock, bench = _wm_series()
        d = wm.beta_resid(stock, bench)
        self.assertAlmostEqual(d["beta"], 1.5, delta=0.15)
        self.assertAlmostEqual(d["rb"], -2.0, places=6)
        self.assertAlmostEqual(d["resid"], -5.0, delta=0.4)
        self.assertLess(d["z"], -5)                       # 残差σ ≈ 0.5%
        # 最后一根日期对不上 (基准今天还没数) -> 不硬算
        self.assertIsNone(wm.beta_resid(stock, bench.iloc[:-1]))
        self.assertIsNone(wm.beta_resid(stock.iloc[-30:], bench.iloc[-30:]))

    def test_trigger_rules(self):
        s = self.S
        self.assertTrue(wm.triggered(-3.0, None, s))             # 大于 why_pct 必出
        self.assertTrue(wm.triggered(2.2, 2.6, s))               # 不大但很"自身"
        self.assertFalse(wm.triggered(2.2, 1.0, s))              # 跟大盘走的 2%
        self.assertFalse(wm.triggered(1.5, 4.0, s))              # 不到 move_alert_pct
        self.assertEqual(wm.verdict(0.4, "SMH"), "主要跟着 SMH 走")
        self.assertEqual(wm.verdict(-3.1, "SPY"), "主要是自身")

    def test_rating_lines_keep_informative_rows(self):
        df = pd.DataFrame(
            {"Firm": ["StoneX", "Rosenblatt", "Baird", "Old Co"],
             "ToGrade": ["Buy", "Buy", "Neutral", "Sell"],
             "FromGrade": ["Hold", "Buy", "Neutral", "Hold"],
             "Action": ["up", "main", "main", "down"],
             "currentPriceTarget": [270.0, 300.0, 180.0, 90.0],
             "priorPriceTarget": [0.0, 300.0, 200.0, 120.0]},
            index=pd.DatetimeIndex(["2026-11-30 13:43", "2026-11-30 12:24",
                                    "2026-11-27 16:33", "2026-11-20 10:00"]))
        lines = wm.rating_lines(df, WM_TODAY)
        self.assertEqual(lines, ["11-30 StoneX 上调 Hold→Buy, 目标 $270",
                                 "11-27 Baird 维持 Neutral, 目标 $200→$180"])
        self.assertEqual(wm.rating_lines(None, WM_TODAY), [])

    def test_parse_rss_recent_first(self):
        now = datetime(2026, 11, 30, 21, 0, tzinfo=sc.timezone.utc)
        items = wm.parse_rss(WM_RSS, now)
        self.assertEqual([i["title"] for i in items],
                         ["Analysts weigh in", "Nvidia slides as rival chip wins hyperscaler deal"])

    def _results(self, chg):
        stock, _ = _wm_series(today_idio=chg / 100 - 1.5 * -0.02)
        r = {"symbol": "NVDA", "tech": {"change_pct": chg},
             "8k": {"events": [
                 {"filed": "2026-11-30", "tier": "important", "form": "8-K",
                  "labels": [("5.02", "高管/董事变动", "important")]},
                 {"filed": "2026-11-20", "tier": "important", "form": "8-K",
                  "labels": [("1.01", "重大协议", "important")]}]}}
        return [r], {"NVDA": pd.DataFrame({"Close": stock})}

    def test_run_attaches_clues_and_renders(self):
        results, hist = self._results(-9.2)
        _, bench = _wm_series()
        calls = []
        meta = wm.run(results, {"NVDA": {"kind": "stock", "peer": "SMH",
                                         "news_kw": ("Nvidia",)}}, hist,
                      WM_TODAY, self.S, bench={"SPY": bench, "SMH": bench},
                      now=datetime(2026, 11, 30, 21, 0, tzinfo=sc.timezone.utc),
                      ratings_fn=lambda s: calls.append(s) or None,
                      news_fn=lambda s: WM_RSS)
        self.assertEqual((meta["n"], calls), (1, ["NVDA"]))
        w = results[0]["why"]
        self.assertEqual(w["ref_sym"], "SMH")
        self.assertEqual(w["filings"], ["🟠 8-K 5.02 高管/董事变动 (11-30)"])   # 11-20 太早
        text = "\n".join(wm.report_block(results, meta))
        self.assertIn("## 为什么在动", text)
        self.assertIn("- **NVDA** -9.2% (SPY -2.0%; SMH -2.0%; 对 SMH β 1.5", text)
        self.assertIn("主要是自身", text)
        # 标题不提 Nvidia/NVDA 的 ("Analysts weigh in") 不列
        self.assertIn("  - 新闻 11-30 15:10Z: [Nvidia slides", text)
        self.assertNotIn("Analysts weigh in", text)

    def test_quiet_day_makes_no_requests(self):
        results, hist = self._results(0.8)
        meta = wm.run(results, {"NVDA": {"kind": "stock"}}, hist, WM_TODAY, self.S,
                      bench_fn=lambda syms: self.fail("不该拉基准"),
                      ratings_fn=lambda s: self.fail("不该拉评级"),
                      news_fn=lambda s: self.fail("不该拉新闻"))
        self.assertEqual(meta, {"n": 0, "errors": {}})
        self.assertEqual(wm.report_block(results, meta), [])

    def test_fetch_failures_degrade_to_a_note(self):
        results, hist = self._results(-6.0)

        def boom(_s):
            raise RuntimeError("down")
        meta = wm.run(results, {"NVDA": {"kind": "stock"}}, hist, WM_TODAY, self.S,
                      bench_fn=boom, ratings_fn=boom, news_fn=boom)
        self.assertEqual(meta["n"], 1)                # 没有基准也照样按 |涨跌| 触发
        text = "\n".join(wm.report_block(results, meta))
        self.assertIn("- **NVDA** -6.0%", text)
        self.assertIn("(评级、新闻取数失败)", text)
        self.assertIn("⚠️ 大盘/板块行情取不到", text)

    def test_open_report_places_block_after_alerts(self):
        r = {"symbol": "NVDA", "error": None, "earnings": "", "prev_state": "UPTREND",
             "notes": [], "tech": {"close": 150.0, "sma20": 140.0, "gap_pct": -6.0,
                                   "change_pct": -6.0},
             "cfg": {"value_zone": None, "options": True}}
        why = ["## 为什么在动", "", "- **NVDA** -6.0%", ""]
        text = sc.render_open([r], dict(TestRenderOpenZoneAlert.REGIME),
                              datetime(2026, 11, 30, 9, 45, tzinfo=sc.ET),
                              sc.SETTINGS_DEFAULTS, why_lines=why)
        self.assertLess(text.index("开盘 gap -6.0%"), text.index("## 为什么在动"))

    def test_relevance_filter(self):
        self.assertTrue(wm.relevant("Alphabet (GOOGL) jumps", "GOOG", ("Alphabet",)))
        self.assertTrue(wm.relevant("Why GOOG is up", "GOOG", ()))
        self.assertFalse(wm.relevant("Amazon Trainium3 beats GB300", "GOOG", ("Alphabet", "Google")))
        self.assertTrue(wm.relevant("Berkshire buys more", "BRK-B", ("Berkshire",)))
        self.assertFalse(wm.relevant("Metal prices surge", "META", ("Meta",)))   # 词边界
        now = datetime(2026, 11, 30, 16, 0, tzinfo=sc.timezone.utc)
        # 发布晚于 now 的 (回放/时钟偏差) 不列
        self.assertEqual([i["title"] for i in wm.parse_rss(WM_RSS, now)],
                         ["Nvidia slides as rival chip wins hyperscaler deal"])

    def test_beta_move_skips_ratings_and_news(self):
        # 跟板块一起跌 4%: 残差小, 只给拆解行, 不发评级/新闻请求
        stock, bench = _wm_series(today_bench=-0.027, today_idio=0.0)
        r = {"symbol": "TSM", "tech": {"change_pct": -4.0}, "8k": None}
        meta = wm.run([r], {"TSM": {"kind": "stock", "peer": "SMH"}},
                      {"TSM": pd.DataFrame({"Close": stock})}, WM_TODAY, self.S,
                      bench={"SPY": bench, "SMH": bench},
                      ratings_fn=lambda s: self.fail("不该拉评级"),
                      news_fn=lambda s: self.fail("不该拉新闻"))
        self.assertEqual(meta["n"], 1)
        text = "\n".join(wm.report_block([r], meta))
        self.assertIn("主要跟着 SMH 走", text)
        self.assertNotIn("没有线索", text)

    def test_news_kw_validated(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "w.toml"
            for bad in ('"Nvidia"', '[]', '[""]'):          # 字符串 / 空列表 / 空串
                f.write_text(f'[tickers.NVDA]\nnews_kw = {bad}\n', encoding="utf-8")
                with self.assertRaises(ValueError, msg=bad):
                    sc.load_config(f)
            f.write_text('[tickers.NVDA]\nnews_kw = ["Nvidia"]\npeer = "SMH"\n',
                         encoding="utf-8")
            _s, t = sc.load_config(f)
            self.assertEqual((t["NVDA"]["news_kw"], t["NVDA"]["peer"]), (["Nvidia"], "SMH"))

    def test_lookback_skips_nyse_holidays(self):
        # #47 评审: 11/27 (感恩节次日) 往回 2 个交易日应到 11/25, 不是休市的 11/26
        fri = date(2026, 11, 27)
        self.assertEqual(wm.since(fri, holidays=sc.NYSE_HOLIDAYS), date(2026, 11, 25))
        self.assertEqual(wm.since(fri), date(2026, 11, 26))          # 不给日历 = 只跳周末
        r = {"8k": {"events": [{"filed": "2026-11-25", "tier": "important", "form": "8-K",
                                "labels": [("1.01", "重大协议", "important")]}]}}
        self.assertEqual(len(wm.filing_lines(r, fri, sc.NYSE_HOLIDAYS)), 1)
        df = pd.DataFrame({"Firm": ["X"], "ToGrade": ["Buy"], "FromGrade": ["Hold"],
                           "Action": ["up"], "currentPriceTarget": [10.0],
                           "priorPriceTarget": [0.0]},
                          index=pd.DatetimeIndex(["2026-11-25 10:00"]))
        self.assertEqual(len(wm.rating_lines(df, fri, sc.NYSE_HOLIDAYS)), 1)
        self.assertEqual(wm.rating_lines(df, fri), [])

    def test_empty_benchmark_response_warns(self):
        # #47 评审: 请求成功但 Yahoo 没给 SPY -> 照样出"取不到"提示, 按 |涨跌| 触发
        results, hist = self._results(-6.0)
        meta = wm.run(results, {"NVDA": {"kind": "stock", "peer": "SMH"}}, hist, WM_TODAY,
                      self.S, bench_fn=lambda syms: {}, ratings_fn=lambda s: None,
                      news_fn=lambda s: WM_RSS)
        self.assertIn("SPY", meta["errors"]["bench"])
        self.assertIn("SMH", meta["errors"]["bench"])
        text = "\n".join(wm.report_block(results, meta))
        self.assertIn("⚠️ 大盘/板块行情取不到", text)
        self.assertIn("- **NVDA** -6.0%", text)

    def test_missing_peer_does_not_fall_back_to_spy(self):
        # #47 评审: 配了 SMH 但没取到 -> 不拆 (不能拿 SPY 冒充板块), 仍按 |涨跌| 触发
        stock, bench = _wm_series()
        w = wm.explain("NVDA", stock, -9.2, "SMH", {"SPY": bench}, self.S)
        self.assertIsNone(w["ref"])
        self.assertIsNotNone(w["market"])                 # SPY 当天涨跌照写
        line = wm._move_line("NVDA", w)
        self.assertNotIn("β", line)
        # 没配 peer 的照样对 SPY
        self.assertEqual(wm.explain("GOOG", stock, -9.2, "", {"SPY": bench}, self.S)["ref_sym"], "SPY")

    def test_news_link_sanitized(self):
        # #47 评审: 标题里的 ](  不能改写链接目标; 非 http(s) 链接不出链接
        evil = "Nvidia up](https://evil.example/x) [click"
        md = wm._md_link(evil, "https://finance.yahoo.com/a.html")
        self.assertEqual(md, "[Nvidia up］（https://evil.example/x） ［click]"
                             "(https://finance.yahoo.com/a.html)")
        self.assertEqual(len(re.findall(r"\]\(", md)), 1)
        self.assertEqual(wm._md_link("Nvidia", "javascript:alert(1)"), "Nvidia")
        self.assertEqual(wm._md_link("A", "https://x.com/a(b)"), "[A](https://x.com/a%28b%29)")

    def test_peer_must_be_string(self):
        self.assertEqual(sc.TICKER_DEFAULTS["peer"], "")


import volprofile as vpm


def _vp_hist(rows):
    """rows = [(low, high, close, volume[, dividend])] -> 日线 DataFrame。"""
    idx = pd.bdate_range("2026-01-02", periods=len(rows))
    df = pd.DataFrame({
        "Open": [r[2] for r in rows], "High": [r[1] for r in rows],
        "Low": [r[0] for r in rows], "Close": [r[2] for r in rows],
        "Volume": [r[3] for r in rows],
        "Dividends": [r[4] if len(r) > 4 else 0.0 for r in rows]}, index=idx)
    return df


class VolumeProfileTests(unittest.TestCase):
    def test_spread_conserves_volume_and_finds_poc(self):
        # 20 根窄幅在 10–11 (每根 1000 股), 5 根宽幅 10–20 (每根 100 股)
        rows = [(10, 11, 10.5, 1000)] * 20 + [(10, 20, 15, 100)] * 5
        p = vpm.profile(_vp_hist(rows), 63, rows=10)
        self.assertAlmostEqual(sum(p["shares"]), 1.0, places=4)
        self.assertEqual((p["low"], p["high"]), (10.0, 20.0))
        self.assertAlmostEqual(p["poc"], 10.5)
        self.assertTrue(p["partial"])          # 25 根 < 63
        # 价值区从 POC 档起: 第一档已占 (20000+50)/20500 > 70%
        self.assertEqual((p["val"], p["vah"]), (10.0, 11.0))
        self.assertEqual(p["position"], "above")   # 收盘 15

    def test_value_area_expands_to_larger_neighbour(self):
        # 三档: 10–11 占 30, 11–12 占 40 (POC), 12–13 占 30 → 并入一侧后 70%
        rows = ([(10, 11, 10.5, 300)] + [(11, 12, 11.5, 400)] + [(12, 13, 12.5, 300)]) * 7
        p = vpm.profile(_vp_hist(rows), 63, rows=3)
        self.assertAlmostEqual(p["poc"], 11.5)
        self.assertAlmostEqual(p["va_share"], 0.7)
        self.assertEqual(p["vah"] - p["val"], 2.0)

    def test_zones_and_nearest_dense(self):
        # 密集在 10–11, 稀疏在 11–19, 收盘 19.5 → 下方最近密集区 10–11, 上方没有
        rows = [(10, 11, 10.5, 1000)] * 20 + [(10, 20, 19.5, 100)] * 5
        p = vpm.profile(_vp_hist(rows), 63, rows=10)
        kinds = [z["kind"] for z in p["zones"]]
        self.assertEqual(kinds[0], "dense")
        self.assertIn("sparse", kinds)
        self.assertEqual(p["dense_below"], {"lo": 10.0, "hi": 11.0})
        self.assertIsNone(p["dense_above"])

    def test_flat_bar_goes_to_its_row(self):
        rows = [(10, 20, 15, 100)] * 20 + [(12.5, 12.5, 12.5, 10_000)]
        p = vpm.profile(_vp_hist(rows), 63, rows=10)
        self.assertAlmostEqual(p["poc"], 12.5)

    def test_unadjust_dividends_restores_raw_prices(self):
        # 原始价恒为 100, 第 11 根除息 2 → Yahoo 前复权: 前 10 根 × 0.98
        raw = [(100, 100, 100, 1)] * 20
        adj = [(98, 98, 98, 1)] * 10 + [(100, 100, 100, 1, 2.0)] + [(100, 100, 100, 1)] * 9
        out = vpm.unadjust_dividends(_vp_hist(adj))
        np.testing.assert_allclose(out["Close"].to_numpy(), [r[2] for r in raw])
        # 没分红就原样返回
        same = _vp_hist(raw)
        self.assertIs(vpm.unadjust_dividends(same), same)

    def test_profiles_windows_and_failsafe(self):
        rows = [(10 + i % 7, 12 + i % 7, 11 + i % 7, 1000 + i) for i in range(260)]
        out = vpm.profiles(_vp_hist(rows))
        self.assertEqual([out[k]["bars"] for k in ("3M", "6M", "12M")], [63, 126, 252])
        self.assertFalse(out["12M"]["partial"])
        # period="1y" 只给 250 根时 12M 也不算不满
        out250 = vpm.profiles(_vp_hist(rows[:250]))
        self.assertFalse(out250["12M"]["partial"])
        self.assertTrue(vpm.profiles(_vp_hist(rows[:240]))["12M"]["partial"])
        self.assertIsNone(vpm.profiles(pd.DataFrame({"Close": [1.0]})))   # 缺列不抛

    def test_block_renders_one_row_per_ticker(self):
        rows = [(10, 11, 10.5, 1000)] * 20 + [(10, 20, 15, 100)] * 5
        vp = vpm.profiles(_vp_hist(rows))
        res = [{"symbol": "XYZ", "tech": {"close": 15.0, "vp": vp}},
               {"symbol": "ABC", "tech": {"close": 1.0, "vp": None}}]
        text = "\n".join(vpm.block(res))
        self.assertIn("| XYZ | 15.00 |", text)
        self.assertNotIn("ABC", text)
        self.assertIn("上方*", text)
        self.assertEqual(vpm.block([{"symbol": "ABC", "tech": None}]), [])

    def test_technical_snapshot_carries_vp(self):
        rows = [(10 + i % 7, 12 + i % 7, 11 + i % 7, 1000 + i) for i in range(80)]
        h = _vp_hist(rows).drop(columns=["Dividends"])
        t = sc.technical_snapshot(h, {"volume_surge": 1.5})
        self.assertEqual(t["vp"]["3M"]["bars"], 63)
        self.assertTrue(t["vp"]["6M"]["partial"])


# ---------------------------------------------------------------------------
# 手机用户自己加的票 (extras.py, 2026-12-05)
# ---------------------------------------------------------------------------

import extras as ex


class _Resp:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self.body


class TestExtrasFetch(unittest.TestCase):
    def setUp(self):
        self.env = mock_attr(os, "environ", {ex.URL_ENV: "https://x.test/api/m/scan-tickers",
                                             ex.KEY_ENV: "k"})
        self.env.__enter__()

    def tearDown(self):
        self.env.__exit__()

    def test_not_configured_is_silent(self):
        with mock_attr(os, "environ", {}):
            self.assertFalse(ex.configured())
            self.assertEqual(ex.fetch_list(), ([], None))

    def test_filters_dedups_excludes_and_sends_key(self):
        seen = {}

        def opener(req, timeout):
            seen["auth"] = req.get_header("Authorization")
            return _Resp(json.dumps({"tickers": ["pfe", "BRK.B", "PFE", "AAPL", "bad ticker",
                                                 7, "", "TOOLONGXX"]}).encode())
        self.assertEqual(ex.fetch_list(exclude={"AAPL"}, opener=opener),
                         (["PFE", "BRK.B"], None))
        self.assertEqual(seen["auth"], "Bearer k")

    def test_dot_and_dash_are_the_same_ticker(self):
        body = json.dumps({"tickers": ["BRK.B", "BRK-B", "BF.B", "PFE"]}).encode()
        out, _ = ex.fetch_list(exclude={"BF-B"}, opener=lambda r, timeout: _Resp(body))
        self.assertEqual(out, ["BRK.B", "PFE"])

    def test_cap(self):
        many = [f"A{i}" for i in range(ex.MAX_TICKERS + 50)]
        out, err = ex.fetch_list(opener=lambda r, timeout: _Resp(
            json.dumps({"tickers": many}).encode()))
        self.assertIsNone(err)
        self.assertEqual(len(out), ex.MAX_TICKERS)

    def test_errors_degrade(self):
        def boom(req, timeout):
            raise _urlerr.URLError("down")
        out, err = ex.fetch_list(opener=boom)
        self.assertEqual(out, [])
        self.assertIn("down", err)
        out, err = ex.fetch_list(opener=lambda r, timeout: _Resp(b'{"x": 1}'))
        self.assertEqual(out, [])
        self.assertIn("格式", err)


class TestAttachExtras(unittest.TestCase):
    """attach_extras 离线跑: 和主名单同形状, 有成交量分布、财报日; 状态只在定时尾盘落盘。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.asked_hist = []

        def hist(syms):
            self.asked_hist.append(list(syms))
            return {s_: _ohlcv_downtrend(40.0, n=300) for s_ in syms}

        def ins(results, tickers, hist, today, client=None):
            for r in results:
                r["insider"] = {"summary": {"n": 0}}

        def k8(results, tickers, today, client=None, prices=None):
            for r in results:
                r["8k"] = {"events": []}
        self.patches = [
            mock_attr(os, "environ", {ex.URL_ENV: "u", ex.KEY_ENV: "k"}),
            mock_attr(sc, "DATA", self.data),
            mock_attr(ex, "fetch_list", lambda exclude=(): (["PFE", "BRK.B"], None)),
            mock_attr(sc, "batch_history", hist),
            mock_attr(sc, "_calendar_info", lambda tk: {"earnings": "2027-01-27", "exdiv": None}),
            mock_attr(sc, "attach_insider", ins),
            mock_attr(sc, "attach_8k", k8)]
        for p_ in self.patches:
            p_.__enter__()

    def tearDown(self):
        for p_ in reversed(self.patches):
            p_.__exit__()
        self.tmp.cleanup()

    def _run(self, mode="close", manual=False):
        return sc.attach_extras({"AAPL": dict(sc.TICKER_DEFAULTS)}, {"stage": "NORMAL"},
                                dict(sc.SETTINGS_DEFAULTS), mode, manual, "2026-12-07",
                                date(2026, 12, 7), None)

    def test_shape_matches_main_results(self):
        out, meta = self._run()
        self.assertEqual(meta, {"n": 2, "error": None})
        self.assertEqual([r["symbol"] for r in out], ["PFE", "BRK.B"])
        # Yahoo 用 BRK-B 取价, 结果里还是用户加的 BRK.B
        self.assertEqual(self.asked_hist, [["BRK-B", "PFE"]])
        for r in out:
            self.assertTrue(r["extra"])
            self.assertIsNone(r["error"])
            self.assertNotIn("cfg", r)
            self.assertEqual(set(r["tech"]["vp"]), {"3M", "6M", "12M"})
            self.assertEqual(r["earnings"], "2027-01-27")
            self.assertNotEqual(r["state"], "NO_DATA")
            self.assertEqual(r["8k"], {"events": []})
            self.assertEqual(r["state_since"], "2026-12-07")

    def test_state_persisted_only_on_scheduled_close(self):
        self._run(manual=True)
        self.assertFalse((self.data / ex.STATE_NAME).exists())
        self._run(mode="open")
        self.assertFalse((self.data / ex.STATE_NAME).exists())
        self._run()
        st = json.loads((self.data / ex.STATE_NAME).read_text(encoding="utf-8"))
        self.assertEqual(set(st), {"PFE", "BRK.B"})

    def test_removed_ticker_dropped_from_state(self):
        ex.save_state(self.data, {"OLD": {"state": "UPTREND", "since": "2026-11-01"}}, ["OLD"])
        self._run()
        st = json.loads((self.data / ex.STATE_NAME).read_text(encoding="utf-8"))
        self.assertNotIn("OLD", st)

    def test_empty_list_clears_state_on_scheduled_close_only(self):
        ex.save_state(self.data, {"OLD": {"state": "UPTREND", "since": "2026-11-01"}}, ["OLD"])
        with mock_attr(ex, "fetch_list", lambda exclude=(): ([], None)):
            self.assertEqual(self._run(manual=True), ([], {"n": 0, "error": None}))
            self.assertIn("OLD", ex.load_state(self.data))
            self._run(mode="open")
            self.assertIn("OLD", ex.load_state(self.data))
            self._run()
        self.assertEqual(ex.load_state(self.data), {})

    def test_list_error_does_not_clear_state(self):
        ex.save_state(self.data, {"OLD": {"state": "UPTREND", "since": "2026-11-01"}}, ["OLD"])
        with mock_attr(ex, "fetch_list", lambda exclude=(): ([], "HTTPError: 500")):
            self._run()
        self.assertIn("OLD", ex.load_state(self.data))

    def test_no_insider_no_8k_skip_sec(self):
        def boom(*a, **k):
            raise AssertionError("不该发 SEC 请求")
        with mock_attr(sc, "attach_insider", boom), mock_attr(sc, "attach_8k", boom):
            out, meta = sc.attach_extras(
                {}, {"stage": "NORMAL"}, dict(sc.SETTINGS_DEFAULTS), "close", True,
                "2026-12-07", date(2026, 12, 7), None, no_insider=True, no_8k=True)
        self.assertIsNone(meta["error"])
        self.assertIsNone(out[0]["insider"])
        self.assertIsNone(out[0]["8k"])

    def test_events_only_for_top(self):
        with mock_attr(ex, "EVENTS_TOP", 1):
            out, _ = self._run()
        self.assertEqual(out[0]["8k"], {"events": []})
        self.assertIsNone(out[1]["8k"])
        self.assertIsNone(out[1]["insider"])

    def test_calendar_failure_is_none_not_empty(self):
        def boom(tk):
            raise RuntimeError("429")
        with mock_attr(sc, "_calendar_info", boom):
            out, meta = self._run()
        self.assertIsNone(meta["error"])
        self.assertIsNone(out[0]["earnings"])

    def test_list_error_keeps_previous(self):
        with mock_attr(ex, "fetch_list", lambda exclude=(): ([], "HTTPError: 401")):
            out, meta = self._run()
        self.assertIsNone(out)
        self.assertIn("401", meta["error"])

    def test_not_configured(self):
        with mock_attr(os, "environ", {}):
            self.assertEqual(self._run(), (None, None))

    def test_module_crash_degrades(self):
        def boom(syms):
            raise RuntimeError("yahoo down")
        with mock_attr(sc, "batch_history", boom):
            out, meta = self._run()
        self.assertIsNone(out)
        self.assertIn("yahoo down", meta["error"])


class TestExtrasMain(unittest.TestCase):
    """main() 接线: 先沿用上一份的 extra_results 写盘, 邮件之后再换成这一轮的。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.reports, self.data = root / "reports", root / "data"
        self.reports.mkdir()
        self.calls = []
        cfg = {**sc.TICKER_DEFAULTS, "value_zone": [13.0, 16.0]}
        self.extra = ([{"symbol": "PFE", "extra": True}], {"n": 1, "error": None})

        def fake_extras(tickers, *a, **kw):
            # 邮件之前已经写过一次, 带的是上一份的
            prev = json.loads(self.path.read_text(encoding="utf-8"))["extra_results"]
            self.calls.append(("extras", sorted(tickers), prev))
            self.kw = kw
            return self.extra
        self.path = self.reports / "latest-close-manual.json"
        self.patches = [
            mock_attr(sc, "REPORTS", self.reports), mock_attr(sc, "DATA", self.data),
            mock_attr(sc, "IV_HISTORY", self.data / "iv_history.csv"),
            mock_attr(sc, "OPTFLOW_HISTORY", self.data / "optflow_history.csv"),
            mock_attr(sc, "load_config", lambda: (dict(sc.SETTINGS_DEFAULTS), {"SOFI": cfg})),
            mock_attr(sc, "fetch_regime", lambda s: dict(TestRenderOpenZoneAlert.REGIME)),
            mock_attr(sc, "batch_history", lambda syms: {s_: None for s_ in syms}),
            mock_attr(sc, "market_is_live", lambda: True),
            mock_attr(sc, "next_earnings", lambda tk: None),
            mock_attr(sc, "load_state", lambda: {}),
            mock_attr(sc, "save_state", lambda st: None),
            mock_attr(sc, "append_journal", lambda rows, path=None: 0),
            mock_attr(sc, "attach_extras", fake_extras)]
        for p_ in self.patches:
            p_.__enter__()

    def tearDown(self):
        for p_ in reversed(self.patches):
            p_.__exit__()
        self.tmp.cleanup()

    def _main(self, *argv):
        import contextlib
        with mock_attr(sys, "argv", ["scanner.py", "--mode", "close", "--force", "--no-insider",
                                     "--no-8k", "--no-options", "--no-shortside",
                                     "--no-revisions", "--no-why", "--no-events", *argv]), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            return sc.main()

    def test_writes_extra_results_after_carrying_previous(self):
        self.path.write_text(json.dumps({"extra_results": [{"symbol": "OLD"}]}), encoding="utf-8")
        self.assertEqual(self._main(), 0)
        self.assertEqual(self.calls, [("extras", ["SOFI"], [{"symbol": "OLD"}])])
        # 命令行的 --no-insider / --no-8k 传进来了
        self.assertEqual(self.kw, {"no_insider": True, "no_8k": True})
        latest = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(latest["extra_results"], [{"symbol": "PFE", "extra": True}])
        self.assertEqual(latest["extra_meta"], {"n": 1, "error": None})
        self.assertEqual(latest["results"][0]["symbol"], "SOFI")

    def test_list_failure_keeps_previous(self):
        self.path.write_text(json.dumps({"extra_results": [{"symbol": "OLD"}]}), encoding="utf-8")
        self.extra = (None, {"n": 0, "error": "名单取不到: 401"})
        self._main()
        latest = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(latest["extra_results"], [{"symbol": "OLD"}])
        self.assertIn("401", latest["extra_meta"]["error"])

    def test_not_configured_leaves_no_meta(self):
        self.extra = (None, None)
        self._main()
        latest = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(latest["extra_results"], [])
        self.assertNotIn("extra_meta", latest)

    def test_subset_and_flag_skip(self):
        self._main("--no-extra")
        self._main("--tickers", "SOFI")
        self.assertEqual(self.calls, [])



class TestRiskLights(unittest.TestCase):
    """风险灯: 回撤 (距52周高 ≤-15%) / 趋势 (收盘<200日线) / 大盘 (VIX>25 或倒挂)。"""

    def _tech(self, dd=-5.0, v200=3.0):
        return {"from_52w_high_pct": dd, "vs_sma200_pct": v200}

    def test_all_off_is_normal(self):
        r = sc.risk_lights(self._tech(), {"vix": 18.0, "ratio": 0.9})
        self.assertEqual((r["dd52"], r["below200"], r["market"]), (False, False, False))
        self.assertEqual((r["count"], r["level"], r["label"]), (0, "normal", "正常"))

    def test_edges_are_inclusive_where_documented(self):
        # -15% 本身算亮; 200 日线上刚好 0% 不算跌破; VIX 恰好 25 不亮, ratio 恰好 1 亮
        r = sc.risk_lights(self._tech(dd=-15.0, v200=0.0), {"vix": 25.0, "ratio": 1.0})
        self.assertEqual((r["dd52"], r["below200"], r["market"]), (True, False, True))
        self.assertEqual(r["level"], "reduce")
        r = sc.risk_lights(self._tech(dd=-14.99, v200=-0.01), {"vix": 25.0, "ratio": 0.99})
        self.assertEqual((r["dd52"], r["below200"], r["market"]), (False, True, False))
        self.assertEqual((r["count"], r["level"]), (1, "watch"))

    def test_vix_alone_lights_market(self):
        self.assertTrue(sc.market_risk_light({"vix": 25.01, "ratio": 0.8}))

    def test_missing_data_is_none_and_not_counted(self):
        # 新上市不满 200 日: vs_sma200_pct = None; regime 取不到: 大盘灯 None
        r = sc.risk_lights(self._tech(dd=-20.0, v200=None), None)
        self.assertEqual((r["dd52"], r["below200"], r["market"]), (True, None, None))
        self.assertEqual(r["count"], 1)
        self.assertIsNone(sc.market_risk_light({"vix": float("nan"), "ratio": 1.2}))
        self.assertIsNone(sc.risk_lights(None, {"vix": 30, "ratio": 1.1}))

    def test_three_lights_still_reduce(self):
        r = sc.risk_lights(self._tech(dd=-30.0, v200=-10.0), {"vix": 40.0, "ratio": 1.2})
        self.assertEqual((r["count"], r["level"]), (3, "reduce"))

    def test_cell(self):
        r = sc.risk_lights(self._tech(dd=-20.0, v200=None), {"vix": 30.0, "ratio": 0.9})
        self.assertEqual(sc.risk_cell(r), "**降敞口** 回撤+大盘 (缺趋势)")
        self.assertEqual(sc.risk_cell(sc.risk_lights(self._tech(), {"vix": 15, "ratio": 0.8})),
                         "正常")
        one = sc.risk_lights(self._tech(dd=-5.0, v200=-1.0), None)
        self.assertEqual(sc.risk_cell(one), "留意 趋势 (缺大盘)")
        self.assertNotIn("●", sc.risk_cell(r) + sc.risk_cell(one))
        self.assertEqual(sc.risk_cell(None), "—")

    def test_regime_block_line(self):
        base = {"vix": 20.0, "vix3m": 19.0, "ratio": 1.05, "vxn": None,
                "as_of": "2026-09-25", "source": "CBOE", "stage": "STAGE1",
                "vx": {}, "vvix": {}, "move": {}, "stale_days": 0,
                "last_episode": None, "crossed_up": False, "crossed_down": False}
        self.assertIn("大盘风险灯: **亮**", "\n".join(sc.regime_block(base)))
        base.update(ratio=0.9, stage="NORMAL")
        self.assertIn("大盘风险灯: 灭", "\n".join(sc.regime_block(base)))
        base.update(ratio=float("nan"))     # 取不到 ≠ 灭
        text = "\n".join(sc.regime_block(base))
        self.assertIn("大盘风险灯: 数据不够", text)
        self.assertNotIn("大盘风险灯: 灭", text)

    def test_analyze_ticker_attaches_risk(self):
        # 主名单和手机加的票 (attach_extras) 都走 analyze_ticker, 所以 latest json 两边都带 risk
        idx = pd.bdate_range("2025-01-01", periods=300)
        close = pd.Series(np.linspace(100, 70, 300), index=idx)
        hist = pd.DataFrame({"Open": close, "High": close * 1.01, "Low": close * 0.99,
                             "Close": close, "Volume": 1_000_000.0})
        cfg = {**sc.TICKER_DEFAULTS, "options": False}
        regime = {"vix": 30.0, "ratio": 1.1, "stage": "STAGE1"}
        r = sc.analyze_ticker("ZZZ", cfg, hist, {}, regime, sc.load_config()[0], "close", False)
        self.assertEqual((r["risk"]["dd52"], r["risk"]["below200"], r["risk"]["market"]),
                         (True, True, True))
        r = sc.analyze_ticker("ZZZ", cfg, None, {}, regime, sc.load_config()[0], "close", False)
        self.assertIsNone(r["risk"])


# --------------------------------------------------------------------------
# 期权大单 (bigtrades.py)
# --------------------------------------------------------------------------

import bigtrades as bt_
import tradeflow as tf_

BT_EXP = "2027-01-22"
BT_D0, BT_D1 = "2026-12-22", "2026-12-23"


def _bt_snap(rows, day=BT_D0, sym="XYZ", spot=100.0, exp=BT_EXP):
    """rows: (strike, side, volume, price, oi)"""
    return pd.DataFrame([(day, sym, f"{sym}|{exp}|{sd}|{k:g}", exp, k, sd, v, p, oi, spot)
                         for k, sd, v, p, oi in rows], columns=bt_.SNAP_COLS)


# 垫底的普通合约: 有成交、OI 每天小幅变, 让"OI 有没有更新"的判断有样本
def _bt_noise(day):
    bump = 7 if day == BT_D1 else 0
    return [(90 + i, "C", 100, 1.0, 5000 + bump) for i in range(5)]


class TestBigTrades(unittest.TestCase):
    S = sc.SETTINGS_DEFAULTS

    def test_snapshot_ignores_other_day_volume_and_empty_rows(self):
        ts = pd.to_datetime(["2026-12-22 20:00Z", "2026-12-21 20:00Z", "2026-12-22 20:00Z"])
        df = pd.DataFrame({"contractSymbol": ["A", "B", "C"], "strike": [100, 101, 102],
                           "lastPrice": [1, 1, 1], "volume": [10, 20, np.nan],
                           "openInterest": [5, 6, 0], "lastTradeDate": ts})
        sn = bt_.snapshot("XYZ", [(BT_EXP, df, None)], 100.0, BT_D0, sc.ET)
        self.assertEqual(sn.set_index("contract")["volume"].to_dict(), {"A": 10.0, "B": 0.0})

    OCC = ("Series Search Results for BRKB\r\n\r\n\t\tSeries/contract\t\tStrike\t\t\tOpen Interest\r\n"
           "ProductSymbol\tyear\tMonth\tDay\tInteger\tDec\tC/P\tCall\tPut\tPosition Limit\t\r\n"
           "BRKB  \t\t2027\t02\t05\t79\t500\tC P \t1\t26338\t50000000\t\r\n"
           "BRKB  \t\t2027\t02\t05\t1200\t000\tC P \t7\t0\t50000000\t\r\n")

    def test_parse_occ(self):
        self.assertEqual(bt_.parse_occ(self.OCC), {
            "BRKB270205C00079500": 1, "BRKB270205P00079500": 26338,
            "BRKB270205C01200000": 7, "BRKB270205P01200000": 0})
        self.assertEqual([bt_.occ_symbol(x) for x in ("^SPX", "BRK-B", "TLT")],
                         ["SPX", "BRKB", "TLT"])
        with self.assertRaises(ValueError):          # 代码不存在也回 200, 不能当成 OI 全 0
            bt_.parse_occ("No data exists for FB symbol\r\n")

    def test_snapshot_uses_occ_oi_not_yahoo(self):
        # 2026-12-30 实测: Yahoo 过了两个交易日还停在 42 张
        df = pd.DataFrame({"contractSymbol": ["A", "GHOST"], "strike": [78, 60],
                           "lastPrice": [1, 1], "volume": [10, 0], "openInterest": [42, 900]})
        sn = bt_.snapshot("XYZ", [(BT_EXP, None, df)], 80.0, BT_D0, sc.ET, {"A": 25661})
        self.assertEqual(dict(zip(sn["contract"], sn["oi"])), {"A": 25661.0})

    def test_failed_symbols_are_named(self):
        res = bt_.run(None, {}, BT_D0, self.S, failed=["TLT", "^SPX"])
        text = "\n".join(bt_.block(res, self.S))
        self.assertIn("没取到, 没算: TLT、SPX", text)
        self.assertIn("今天没算成", text)
        self.assertNotIn("没有。", text)

    def test_payoff_matches_the_treasury_butterfly(self):
        # 起因那笔: 111 / 113x2 / 114, 每组净成本 0.01562 点
        p = bt_.payoff([(111, "C", 1, 0.03562), (113, "C", -2, 0.0125), (114, "C", 1, 0.005)])
        self.assertAlmostEqual(p["cost"], 0.01562)
        self.assertAlmostEqual(p["max_gain"], 2 - 0.01562)
        self.assertAlmostEqual(p["max_loss"], 0.01562)
        self.assertEqual([round(x, 5) for x in p["breakeven"]], [111.01562])   # 右侧一直赚

    def test_payoff_put_spread_and_bad_prices(self):
        p = bt_.payoff([(79.5, "P", 1, 1.02), (78, "P", -1, 0.45)])
        self.assertAlmostEqual(p["breakeven"][0], 78.93)
        self.assertAlmostEqual(p["max_gain"], 0.93)
        self.assertIsNone(bt_.payoff([(79.5, "P", 1, 0.4), (78, "P", -1, 0.45)]))
        self.assertIsNone(bt_.payoff([(79.5, "P", 1, 3.0), (78, "P", -1, 0.45)]))

    def test_pending_then_confirmed_butterfly(self):
        fly = [(111, "C", 30000, 0.40, 100), (113, "C", 60500, 0.15, 200),
               (114, "C", 30200, 0.10, 50)]
        day0 = _bt_snap(fly + _bt_noise(BT_D0))
        res = bt_.run(None, {"XYZ": day0}, BT_D0, self.S)
        self.assertEqual(len(res["pending"]), 3)
        self.assertEqual([c["name"] for c in res["pending_combos"]], ["蝶式 1:2:1"])
        self.assertIn("还没有上一个交易日的快照", res["why_no_confirm"])

        day1 = _bt_snap([(k, sd, 0, p, oi + v) for k, sd, v, p, oi in fly]
                        + _bt_noise(BT_D1), BT_D1)
        res = bt_.run(day0, {"XYZ": day1}, BT_D1, self.S)
        self.assertEqual(sorted(res["confirmed"]["size"]), [30000, 30200, 60500])
        self.assertEqual(res["confirmed_combos"][0]["name"], "蝶式 1:2:1")
        text = "\n".join(bt_.block(res, self.S))
        self.assertIn("111/113/114C: 疑似蝶式 1:2:1, 约 30,000 组", text)
        self.assertIn("盈亏平衡", text)
        log = bt_.log_rows(res)
        self.assertEqual(set(zip(log["date"], log["kind"])), {(BT_D0, "confirmed")})

    def test_intraday_churn_is_not_confirmed(self):
        day0 = _bt_snap([(110, "C", 40000, 1.0, 100)] + _bt_noise(BT_D0))
        self.assertEqual(len(bt_.run(None, {"XYZ": day0}, BT_D0, self.S)["pending"]), 1)
        day1 = _bt_snap([(110, "C", 0, 1.0, 900)] + _bt_noise(BT_D1), BT_D1)
        res = bt_.run(day0, {"XYZ": day1}, BT_D1, self.S)
        self.assertTrue(res["confirmed"].empty)
        self.assertIn("没有。", bt_.block(res, self.S))

    def test_oi_jump_without_volume_is_rejected(self):
        # OI 多出来却没有成交撑着 (合约调整 / 补录): 不是新开仓
        day0 = _bt_snap([(110, "C", 10, 2.0, 0)] + _bt_noise(BT_D0))
        day1 = _bt_snap([(110, "C", 0, 2.0, 50000)] + _bt_noise(BT_D1), BT_D1)
        res = bt_.run(day0, {"XYZ": day1}, BT_D1, self.S)
        self.assertTrue(res["confirmed"].empty)
        self.assertEqual(list(res["late"]["strike"]), [110])
        for text in ("\n".join(bt_.block(res, self.S)), "\n".join(bt_.open_block(res, self.S))):
            self.assertIn("110C +50,000 张 (快照里成交 10)", text)

    def test_late_line_only_for_big_and_not_deep(self):
        rows = [(110, "C", 10, 2.0, 0), (111, "C", 10, 1.0, 0), (50, "C", 10, 60.0, 0)]
        day0 = _bt_snap(rows + _bt_noise(BT_D0))
        now = [(110, "C", 0, 2.0, 50000),       # 列
               (111, "C", 0, 1.0, 6000),        # 金额张数都不够
               (50, "C", 0, 60.0, 9000)]        # 深度实值
        res = bt_.run(day0, {"XYZ": _bt_snap(now + _bt_noise(BT_D1), BT_D1)}, BT_D1, self.S)
        line, = [x for x in bt_.block(res, self.S) if "没看到足够成交" in x]
        self.assertIn("110C", line)
        self.assertNotIn("111C", line)
        self.assertNotIn(" 50C", line)
        res["late"] = res["late"][res["late"]["deep"]]      # 只剩深度实值: 整行不出
        self.assertNotIn("没看到足够成交", "\n".join(bt_.block(res, self.S)))
        self.assertTrue(bt_.log_rows(res).empty)            # 不进流水

    def test_no_confirm_when_oi_stale_or_day_missing(self):
        day0 = _bt_snap(_bt_noise(BT_D0))
        same = _bt_snap(_bt_noise(BT_D0), BT_D1)
        res = bt_.run(day0, {"XYZ": same}, BT_D1, self.S)
        self.assertEqual(res["stale"], ["XYZ"])
        self.assertIn("OI 还没更新", res["why_no_confirm"])
        late = _bt_snap(_bt_noise(BT_D1), "2026-12-28")
        res = bt_.run(day0, {"XYZ": late}, "2026-12-28", self.S, sc.NYSE_HOLIDAYS)
        self.assertIn("漏扫", res["why_no_confirm"])

    def test_prev_trading_day_skips_weekend_and_holiday(self):
        self.assertEqual(bt_.prev_trading_day(date(2026, 12, 28), sc.NYSE_HOLIDAYS),
                         date(2026, 12, 24))

    def test_thresholds(self):
        near = _bt_snap([(110, "C", 90000, 5.0, 0)] + _bt_noise(BT_D0), exp="2026-12-24")
        self.assertTrue(bt_.run(None, {"XYZ": near}, BT_D0, self.S)["pending"].empty)
        rows = [(110, "C", 6000, 1.0, 100),       # $0.6M: 金额张数都不够
                (111, "C", 6000, 6.0, 5900),      # 金额够, 但不到 2x OI
                (112, "P", 6000, 6.0, 100)]       # 入选
        df = bt_.run(None, {"XYZ": _bt_snap(rows + _bt_noise(BT_D0))}, BT_D0, self.S)["pending"]
        self.assertEqual(list(df["strike"]), [112])

    def test_pending_at_the_dte_limit_can_still_be_confirmed(self):
        exp = "2026-12-27"                                        # 成交日剩 5 天, 确认日剩 4 天
        day0 = _bt_snap([(110, "C", 40000, 1.0, 100)] + _bt_noise(BT_D0), exp=exp)
        self.assertEqual(len(bt_.run(None, {"XYZ": day0}, BT_D0, self.S)["pending"]), 1)
        day1 = _bt_snap([(110, "C", 0, 1.0, 39000)] + _bt_noise(BT_D1), BT_D1, exp=exp)
        self.assertEqual(len(bt_.run(day0, {"XYZ": day1}, BT_D1, self.S)["confirmed"]), 1)

    def test_deep_itm_folded_and_never_a_combo_leg(self):
        rows = [(60, "C", 20000, 40.0, 100), (110, "C", 20000, 2.0, 100)]
        res = bt_.run(None, {"^XYZ": _bt_snap(rows + _bt_noise(BT_D0), sym="^XYZ")},
                      BT_D0, self.S)
        self.assertEqual(res["pending_combos"], [])
        text = "\n".join(bt_.block(res, self.S))
        self.assertIn("XYZ 1 个", text)
        self.assertNotIn("60C", text)
        self.assertNotIn("^XYZ", text)

    def test_zeroed_oi_symbol_is_skipped(self):
        rows = [(100 + i, "C", 9000, 5.0, 0) for i in range(6)]
        res = bt_.run(None, {"XYZ": _bt_snap(rows + _bt_noise(BT_D0))}, BT_D0, self.S)
        self.assertEqual(res["bad_oi"], ["XYZ"])
        self.assertIsNone(res["pending"])

    def test_huge_trade_on_a_new_strike_keeps_the_symbol(self):
        # 原 OI=0 的一笔占掉几乎全天张数, 不能当成"OI 被清零"把标的跳过
        res = bt_.run(None, {"XYZ": _bt_snap([(110, "C", 90000, 5.0, 0)] + _bt_noise(BT_D0))},
                      BT_D0, self.S)
        self.assertEqual(list(res["pending"]["strike"]), [110])



def _ev(option, side, size, price, bid, ask, t="10:47:20", day="2026-12-30", spot=733.6, dte=169,
        oi=None):
    ts = datetime.fromisoformat(f"{day}T{t}").replace(tzinfo=sc.ET).timestamp()
    return {"option": option, "ticker_type": side, "volume": str(size), "price": str(price),
            "bid_price": str(bid), "ask_price": str(ask), "underlying_price": str(spot),
            "dte": dte, "fill_timestamp": int(ts * 1e6),
            **({} if oi is None else {"total_open_interest": str(oi)})}


class TestTradeFlow(unittest.TestCase):
    """tradeflow.py: 大单的方向、配对、开平仓和 AI 解读 (不联网)"""
    S = sc.SETTINGS_DEFAULTS
    DAY = "2026-12-30"
    ROLL = [("US.SPY270617P670000", "BUY", 119520, 12.72, 12.66, 12.73),
            ("US.SPY270319P700000", "SELL", 119520, 9.36, 9.36, 9.42)]

    def rows(self, evs, symbol="SPY"):
        return tf_.parse([_ev(*e) for e in evs], symbol, self.DAY, sc.ET)

    def one(self, evs, before=None, after=None):
        p = tf_.packages(self.rows(evs))
        if before is not None:
            tf_.mark_effect(p, lambda x: before.get(x["contract"]),
                            lambda x: after.get(x["contract"]))
        self.assertEqual(len(p), 1)
        return p[0]

    def test_codes(self):
        self.assertEqual(tf_.contract_code("US.SPY270617P670000"), "SPY270617P00670000")
        self.assertEqual(tf_.contract_code("US.HYG270115P75500"), "HYG270115P00075500")
        self.assertIsNone(tf_.contract_code("HK.00700"))
        self.assertEqual(tf_.moomoo_code("^SPX"), ("US_INDEX", "US..SPX"))
        self.assertEqual(tf_.moomoo_code("BRK-B"), ("US_SECURITY", "US.BRK.B"))

    def test_aggressor_follows_moomoo_and_judges_by_price(self):
        for args, want in (
                (("BUY", 12.72, 12.66, 12.73), (1, "")),
                (("SELL", 9.36, 9.36, 9.42), (-1, "")),
                (("SELL", 7.96, 7.88, 8.05), (-1, "mid")),
                (("BUY", 9.36, 9.36, 9.42), (1, "against")),
                (("BUY", 1.0, 0, 1.0), (1, "no_quote")),
                (("NEUTRAL", 9.42, 9.36, 9.42), (0, ""))):      # 它说中性, 我们不替它选
            self.assertEqual(tf_.aggressor(*args), want, args)

    def test_low_confidence_legs_are_shown_as_labelled(self):
        # 2026-12-31 16:01 SPY 20,002 组: 685P、758C 成交在中间价, moomoo 标了买 / 卖
        evs = [("US.SPY270331P578000", "SELL", 20002, 2.25, 2.23, 2.29),
               ("US.SPY270331P685000", "BUY", 20002, 10.61, 10.52, 10.68),
               ("US.SPY270331C758000", "SELL", 20002, 7.96, 7.88, 8.05)]
        p = self.one(evs)
        text = "\n".join(tf_.lines([p], self.DAY))
        self.assertIn("""
- **SPY: 可能是 put 价差 + 卖 call (领口)** · 净付约 **$0.8M** · 20,002 组 · 2027-03-31 到期 · 10:47
  - **卖** **578P** @2.25
  - **买** **685P** @10.61 · 把握低
  - **卖** **758C** @7.96 · 把握低
""", text)
        self.assertIn("把握低 = ", text)
        self.assertNotIn("存疑 = ", text)               # 没出现的词不解释
        page = sc.md_to_email_html(text)
        self.assertNotIn("**", page)
        self.assertEqual(page.count(">· "), 3)          # 每条腿各占一行
        self.assertEqual(tf_.facts([p])[0]["legs"][1]["side"], "主动买 (把握低)")
        i = tf_.LOG_COLS.index("doubt")
        self.assertEqual([x[i] for x in tf_.log_rows([p], self.DAY, "pending")],
                         [None, "mid", "mid"])
        # 价格和标签相反
        bad = self.one([("US.SPY270331P685000", "BUY", 20002, 10.52, 10.52, 10.68)])
        self.assertIn("@10.52 · 存疑", "\n".join(tf_.lines([bad], self.DAY)))
        # 同样的组做两次, 有一次没把握 = 合起来没把握
        sure = ("US.SPY270331P685000", "BUY", 20002, 10.68, 10.52, 10.68)
        both = self.one([(*sure, "10:00:00"), (*evs[1], "11:00:00")])
        self.assertEqual((both["times"], both["legs"][0]["doubt"]), (2, "mid"))
        # 一次中间价、一次和标签相反 = 存疑, 和先后无关
        bad_leg = ("US.SPY270331P685000", "BUY", 20002, 10.52, 10.52, 10.68)
        for a, b in ((evs[1], bad_leg), (bad_leg, evs[1])):
            both = self.one([(*a, "10:00:00"), (*b, "11:00:00")])
            self.assertEqual(both["legs"][0]["doubt"], "against")
        # 张数不成比例的, 方向没把握就不硬配
        odd = self.rows([evs[1], ("US.SPY270331P578000", "SELL", 12000, 2.23, 2.23, 2.29)])
        self.assertEqual(len(tf_.packages(odd)), 2)

    def test_parse_keeps_only_that_day(self):
        ev = [_ev(*self.ROLL[0]), _ev(*self.ROLL[0], day="2026-12-29"), {"option": "x"}]
        r, = tf_.parse(ev, "SPY", self.DAY, sc.ET)
        self.assertEqual((r["exp"], r["cp"], r["strike"]), ("2027-06-17", "P", 670.0))

    def test_roll(self):
        a, b = "SPY270617P00670000", "SPY270319P00700000"
        p = self.one(self.ROLL, {a: 10764, b: 155736}, {a: 130320, b: 37473})
        self.assertEqual(tf_.structure(p), "移仓")
        self.assertEqual({x["contract"]: x["effect"] for x in p["legs"]}, {a: "开仓", b: "平仓"})
        self.assertAlmostEqual(p["net"] / 1e6, 40.16, places=1)
        text = "\n".join(tf_.lines([p], self.DAY))
        self.assertIn("**SPY: 移仓** · 净付 **$40.2M** · 119,520 组 · 10:47", text)
        self.assertIn("**卖** 2027-03-19 **700P** @9.36 · 平仓", text)   # 到期不同, 各写各的
        # 两条腿都是买: 平空头 + 新买, 不是移仓
        both = [self.ROLL[0], ("US.SPY270319P700000", "BUY", 119520, 9.42, 9.36, 9.42)]
        p = self.one(both, {a: 10764, b: 155736}, {a: 130320, b: 37473})
        self.assertEqual(tf_.structure(p), "一条腿平仓、一条腿开仓")

    def test_effect_unknown_without_both_sides(self):
        p = self.one(self.ROLL, {}, {"SPY270617P00670000": 130320})
        self.assertEqual([x["effect"] for x in p["legs"]], ["", ""])
        self.assertIn("要等下一个交易日的 OI", "\n".join(tf_.lines([p], self.DAY)))

    def test_structures(self):
        def name(*legs):
            evs = [(f"US.SPY270129{k}000", s, q, 5.0 if s == "SELL" else 5.1, 5.0, 5.1)
                   for k, s, q in legs]
            return tf_.structure(self.one(evs))
        n = 10000
        self.assertEqual(name(("P655", "BUY", n), ("C695", "SELL", n)), "领口 / 偏空风险反转")
        self.assertEqual(name(("P655", "SELL", n), ("C695", "BUY", n)), "偏多风险反转")
        self.assertEqual(name(("P655", "BUY", n), ("C695", "BUY", n)), "买宽跨式")
        self.assertEqual(name(("P800", "BUY", n), ("C700", "BUY", n)),
                         "两腿都实值的宽跨 (多半是融资或套利)")
        self.assertEqual(name(("C700", "BUY", n), ("C720", "SELL", n)), "看涨 call 价差")
        self.assertEqual(name(("P700", "SELL", n), ("P720", "BUY", n)), "看跌 put 价差")
        self.assertEqual(name(("C700", "BUY", n), ("C710", "SELL", 2 * n), ("C720", "BUY", n)),
                         "买蝶式")
        self.assertEqual(name(("P578", "SELL", n), ("P685", "BUY", n), ("C758", "SELL", n)),
                         "put 价差 + 卖 call (领口)")
        self.assertEqual(name(("P700", "SELL", n), ("P720", "BUY", 2 * n)), "1:2 比例组合")

    def test_uneven_roll_in_the_same_second(self):
        # 2026-12-31 12:45:17 QQQ: 卖 3 月 670P、买 6 月 620P (分两笔), 张数 1 : 1.37
        evs = [("US.QQQ270319P670000", "SELL", 155300, 30.56, 30.55, 30.80),
               ("US.QQQ270617P620000", "BUY", 99200, 25.07, 24.88, 25.09),
               ("US.QQQ270617P620000", "BUY", 112800, 25.08, 24.88, 25.09)]
        p = self.one(evs)
        self.assertEqual(tf_.structure(p), "日历 / 对角价差, 也可能是移仓 (张数不等)")
        text = "\n".join(tf_.lines([p], self.DAY))
        self.assertIn("**卖** 2027-03-19 **670P** 155,300 张 @30.56", text)
        self.assertNotIn(" 组 · ", text)
        a, b = "QQQ270319P00670000", "QQQ270617P00620000"
        p = self.one(evs, {a: 173251, b: 16541}, {a: 20000, b: 228000})
        self.assertEqual(tf_.structure(p), "移仓 (张数不等)")
        # 同方向、相差太多、太小的不硬配
        for size, side in ((155300, "BUY"), (40000, "SELL"), (4000, "SELL")):
            px = (30.79 if side == "BUY" else 30.56)
            r = self.rows([("US.QQQ270319P670000", side, size, px, 30.55, 30.80), *evs[1:]])
            self.assertEqual(len(tf_.packages(r)), 2, (size, side))

    def test_index_am_pm_series_are_told_apart(self):
        p, = tf_.packages(self.rows([
            ("US.SPXW270521P7050000", "SELL", 3700, 199.38, 199.3, 200.7),
            ("US.SPX270521P7050000", "BUY", 3700, 199.83, 199, 200.1)], "^SPX"))
        self.assertEqual(tf_.structure(p), "SPX / SPXW 互换 (只差上午还是下午结算)")
        self.assertIn("**卖** SPXW **7050P**", "\n".join(tf_.lines([p], self.DAY)))

    def test_other_trades_in_the_same_second_are_shown(self):
        p = max(tf_.packages(self.rows([
            ("US.SPX270219C7380000", "SELL", 5675, 105, 105, 109.7),
            ("US.SPX270219C7465000", "SELL", 5675, 67.5, 67.5, 71.1),
            ("US.SPX270115C7500000", "BUY", 3405, 6.9, 6.6, 7),
            ("US.SPX270115C7600000", "BUY", 500, 1.6, 1.4, 1.65)], "^SPX")),
            key=lambda x: x["gross"])
        text = "\n".join(tf_.lines([p], self.DAY))
        self.assertIn("同一秒还有: **买** SPX 2027-01-15 **7500C** 3,405 张 @6.90", text)
        self.assertNotIn("7600C", text)                  # 太小的不列
        self.assertEqual(len(tf_.facts([p])[0]["same_second_other_trades"]), 1)

    def test_closing_is_named_by_the_old_position(self):
        a, b = "SPY270108C00750000", "SPY270108C00765000"
        p = self.one([("US.SPY270108C750000", "SELL", 27890, 2.40, 2.40, 2.45),
                      ("US.SPY270108C765000", "BUY", 27890, 0.30, 0.29, 0.30)],
                     {a: 50000, b: 50000}, {a: 20000, b: 21000})
        self.assertEqual(tf_.structure(p), "平掉原来的看涨 call 价差")

    def test_unrelated_sizes_and_split_prints(self):
        evs = [("US.SPY270129P655000", "BUY", 6000, 5.1, 5.0, 5.1),
               ("US.SPY270129P655000", "BUY", 4000, 5.1, 5.0, 5.1),     # 同一条腿分两笔
               ("US.SPY270129C695000", "SELL", 10000, 5.0, 5.0, 5.1),
               ("US.SPY270129C720000", "BUY", 3100, 1.1, 1.0, 1.1)]     # 张数不搭: 单独一组
        p = tf_.packages(self.rows(evs))
        self.assertEqual(sorted((len(x["legs"]), x["units"]) for x in p), [(1, 3100), (2, 10000)])

    def test_repeated_package_is_merged(self):
        evs = [(*e, t) for t in ("10:00:00", "11:00:00") for e in self.ROLL]
        p = self.one(evs)
        self.assertEqual((p["units"], p["times"]), (239040, 2))
        self.assertIn("10:00 起共 2 次", "\n".join(tf_.lines([p], self.DAY)))

    def test_select(self):
        small = ("US.SPY270129P655000", "BUY", 3000, 5.1, 5.0, 5.1)
        deep = ("US.SPY270129P900000", "BUY", 9000, 170, 160, 170)
        blind = ("US.SPY270129P655000", "NEUTRAL", 30000, 5.05, 5.0, 5.1)
        mid = ("US.SPY270129P655000", "SELL", 30000, 5.05, 5.0, 5.1)
        self.assertEqual(len(tf_.select(tf_.packages(self.rows([mid])), self.S)), 1)  # 把握低也列
        self.assertEqual(tf_.select(tf_.packages(self.rows([blind])), self.S), [])
        self.assertEqual(tf_.select(tf_.packages(self.rows([small])), self.S), [])
        self.assertEqual(tf_.select(tf_.packages(self.rows([deep])), self.S), [])
        self.assertEqual(len(tf_.select(tf_.packages(self.rows(self.ROLL)), self.S)), 1)

    def test_flow_label(self):
        r = self.rows(self.ROLL)
        c = "SPY270617P00670000"
        self.assertEqual(tf_.flow_label(r, c, 120739), "偏主动买")
        self.assertEqual(tf_.flow_label(r, c, 400000), "")          # 大单只占一小半, 不代表全天
        self.assertEqual(tf_.flow_label(r, "SPY270319P00700000", 119520), "偏主动卖")
        mid = self.rows([("US.SPY270617P670000", "BUY", 9000, 12.69, 12.66, 12.73)])
        self.assertEqual(tf_.flow_label(mid, c, 9000), "偏主动买 (把握低)")

    def test_notes_are_checked(self):
        pk = [self.one(self.ROLL)] * 5

        def reply(*rows):
            return json.dumps({"notes": [dict(zip(("id", "use", "alt", "confidence"), r))
                                         for r in rows]})
        got = tf_.parse_notes(reply(
            ("g1", "把保护换到更远的到期日", "单纯调整仓位", "中"),
            ("g2", "花了 40 万", "别的", "中"),                # 有数字
            ("g3", "可考虑加仓", "别的", "高"),                # 买卖建议
            ("g4", "对冲", "", "低"),                          # 缺一半
            ("g9", "对冲", "别的", "低")), pk)                 # 没有这一组
        self.assertEqual(list(got), [0])
        for bad in ("买入该合约", "买了十张", "涨两倍", "三个月后到期", "百分之几"):
            self.assertEqual(tf_.parse_notes(reply(("g1", bad, "别的", "中")), pk), {}, bad)
        for good in ("买入下方 put、卖出上方 call, 像是保护持仓", "这是策略的一环, 另一种说法也成立"):
            self.assertEqual(len(tf_.parse_notes(reply(("g1", good, "别的", "中")), pk)), 1, good)
        with self.assertRaises(ValueError):
            tf_.parse_notes("不是 JSON", pk)
        text = "\n".join(tf_.lines(pk[:1], self.DAY, {0: {
            "use": "<b>换保护</b>", "alt": "a|b", "confidence": "中"}}))
        self.assertIn("AI 推测 (把握中): b换保护/b。另一种可能: ab。", text)
        self.assertIn("只供参考", text)

    def test_facts_have_no_holdings_and_mark_unknown(self):
        p = self.one([("US.SPY270617P670000", "NEUTRAL", 10000, 12.70, 12.66, 12.73)])
        f, = tf_.facts([p])
        self.assertEqual(f["legs"][0]["side"], "不明")
        self.assertIsNone(f["net_premium_usd"])

    def run_flow(self, env, get=None, post=None):
        prev = _bt_snap([(670, "P", 120739, 12.7, 10764)], self.DAY, spot=733.6,
                        exp="2027-06-17")
        prev = prev.assign(symbol="SPY", contract="SPY270617P00670000")
        row = bt_._shape(prev.assign(size=119556.0, before=prev["oi"]),
                         "2026-12-31").assign(combo="")
        res = {"prev_day": self.DAY, "confirmed": row, "late": None, "pending": None}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, env), \
                mock.patch.object(sc, "moomoo_get", get or mock.Mock(side_effect=AssertionError)), \
                mock.patch.object(sc.fulltext, "_post", post or mock.Mock(side_effect=AssertionError)), \
                mock.patch.object(sc, "BIGTRADE_NOTES", Path(tmp) / "n.json"):
            for _ in range(2):
                sc.add_trade_flow(res, prev, lambda x: 130320.0, "2026-12-31", self.S, False)
        return res

    KEYS = {"SCAN_MOOMOO_APP_KEY": "k", "SCAN_MOOMOO_KEY_FILE": "f",
            "SCAN_BIGTRADE_LLM_API_KEY": ""}

    def test_scanner_without_key_changes_nothing(self):
        res = self.run_flow({"SCAN_MOOMOO_APP_KEY": "", "SCAN_MOOMOO_KEY_FILE": ""})
        self.assertNotIn("flow_prev", res)

    def test_scanner_adds_flow_and_asks_model_once(self):
        get = mock.Mock(return_value={"data": {"events": [
            _ev(*e, oi=o) for e, o in zip(self.ROLL, (10764, None))]},
                                      "pagination": {"completed": True}})
        post = mock.Mock(return_value={"choices": [{"message": {"content": json.dumps({"notes": [
            {"id": "g1", "use": "把保护往后移", "alt": "调整仓位", "confidence": "中"}]})}}]})
        res = self.run_flow({**self.KEYS, "SCAN_BIGTRADE_LLM_API_KEY": "x"}, get, post)
        self.assertEqual(list(res["confirmed"]["flow"]), ["偏主动买"])
        text = "\n".join(res["flow_prev"])
        self.assertIn("**670P** @12.72 · 开仓", text)
        self.assertIn("**700P** @9.36\n", text)             # 没给成交前的 OI: 不判断开平
        self.assertIn("把保护往后移", text)
        self.assertIn("也可能是移仓", text)
        full = {"why_no_confirm": None, "stale": [], "failed": [], "confirmed_combos": [], **res}
        self.assertIn("没标买卖方向的就是不知道", "\n".join(bt_.open_block(full, self.S)))
        self.assertIn("| 偏主动买 |", "\n".join(bt_.open_block(full, self.S)))
        self.assertEqual(post.call_count, 1)            # 第二次用缓存

    def test_rejected_note_is_not_asked_again(self):
        get = mock.Mock(return_value={"data": {"events": [_ev(*e) for e in self.ROLL]},
                                      "pagination": {"completed": True}})
        post = mock.Mock(return_value={"choices": [{"message": {"content": json.dumps({"notes": [
            {"id": "g1", "use": "建议买入", "alt": "别的", "confidence": "高"}]})}}]})
        res = self.run_flow({**self.KEYS, "SCAN_BIGTRADE_LLM_API_KEY": "x"}, get, post)
        self.assertEqual(post.call_count, 1)
        self.assertNotIn("AI 推测", "\n".join(res["flow_prev"]))

    def test_legs_keep_their_own_size(self):
        p = self.one([("US.SPY270129P655000", "BUY", 10000, 5.1, 5.0, 5.1),
                      ("US.SPY270129C695000", "SELL", 10400, 5.0, 5.0, 5.1)])
        self.assertEqual(p["units"], 10000)
        self.assertEqual([(x["size"], round(x["price"], 2)) for x in p["legs"]],
                         [(10000, 5.1), (10400, 5.0)])

    def test_scanner_flow_errors_do_not_break_report(self):
        res = self.run_flow(self.KEYS, mock.Mock(side_effect=OSError("x")))
        self.assertEqual(res["flow_prev"], [])
        get = mock.Mock(return_value={"data": {"events": [_ev(*e) for e in self.ROLL]},
                                      "pagination": {"completed": True}})
        res = self.run_flow({**self.KEYS, "SCAN_BIGTRADE_LLM_API_KEY": "x"}, get,
                            mock.Mock(side_effect=OSError("x")))
        self.assertNotIn("AI 推测", "\n".join(res["flow_prev"]))
        self.assertIn("SPY", "\n".join(res["flow_prev"]))

    def test_paging_stops_at_day_start_and_refuses_half_a_day(self):
        new, old = _ev(*self.ROLL[0]), _ev(*self.ROLL[0], day="2026-12-29")
        page = {"pagination": {"completed": False, "page_flag": "p"}}
        get = mock.Mock(side_effect=[{"data": {"events": [new]}, **page},
                                     {"data": {"events": [new, old]}, **page}])
        with mock.patch.object(sc, "moomoo_get", get):
            self.assertEqual(len(sc.fetch_option_events("SPY", self.DAY)), 2)
        self.assertEqual(get.call_args[0][1]["page_flag"], "p")
        with mock.patch.object(sc, "moomoo_get",
                               return_value={"data": {"events": [new]}, **page}):
            with self.assertRaises(ValueError):
                sc.fetch_option_events("SPY", self.DAY, max_pages=3)

    @unittest.skipUnless(shutil.which("openssl"), "没有 openssl")
    def test_signature_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            k, pub, m, sig = (str(Path(tmp) / n) for n in ("k", "pub", "m", "sig"))
            subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", k], check=True,
                           capture_output=True)
            subprocess.run(["openssl", "pkey", "-in", k, "-pubout", "-out", pub], check=True,
                           capture_output=True)
            text = "1782357937000\nGET\n/api/v1.0/quote/trading-days\nmarket=HK\n"
            Path(m).write_bytes(text.encode())
            Path(sig).write_bytes(base64.b64decode(sc.moomoo_sign(text, k)))
            r = subprocess.run(["openssl", "pkeyutl", "-verify", "-rawin", "-pubin", "-inkey", pub,
                                "-sigfile", sig, "-in", m], capture_output=True)
            self.assertEqual(r.returncode, 0)
            with self.assertRaises(OSError):
                sc.moomoo_sign(text, str(Path(tmp) / "没有"))


class TestBigTradesWiring(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        data = Path(self.tmp.name)
        self.patches = [
            mock_attr(sc, "BIGTRADE_SNAPS", data / "optchain"),
            mock_attr(sc, "BIGTRADE_LOG", data / "bigtrades.csv"),
            mock_attr(sc, "BIGTRADE_KEPT", data / "oi_kept.csv"),
            mock_attr(sc, "BIGTRADE_FLOW_LOG", data / "bigtrade_flow.csv"),
            mock_attr(sc, "fetch_bigtrade_extras", lambda syms, s, workers=4: ({}, {}))]
        for p in self.patches:
            p.__enter__()

    def tearDown(self):
        for p in reversed(self.patches):
            p.__exit__()
        self.tmp.cleanup()

    def _run(self, day, manual=False, snap=None):
        import contextlib
        snap = _bt_snap([(110, "C", 40000, 1.0, 100)] + _bt_noise(day), day) \
            if snap is None else snap
        rs = [{"symbol": "XYZ", "bigtrade_snap": snap}]
        with contextlib.redirect_stdout(io.StringIO()):
            lines = sc.bigtrade_section(rs, sc.SETTINGS_DEFAULTS, day, manual)
        self.assertNotIn("bigtrade_snap", rs[0])      # 几千行的表不能留在 results 里
        return "\n".join(lines)

    def test_stale_daily_bar_keeps_big_trades(self):
        # 2026-12-31 晚上: Yahoo 日线停在前一天, QQQ 21 万张 put 整个没出现在报告里
        for stale, spot in (("日线陈旧: 停在 2026-12-30", None), (None, 50.0)):
            with mock.patch.object(sc, "daily_bar_stale", return_value=stale), \
                    mock.patch.object(sc, "ChainCache"), \
                    mock.patch.object(sc, "next_earnings", return_value=""), \
                    mock.patch.object(sc.calendar_events, "next_exdiv", return_value=None), \
                    mock.patch.object(sc, "bigtrade_snapshot", return_value="快照") as snap:
                r = sc.analyze_ticker("XX", dict(sc.TICKER_DEFAULTS), _ohlcv_downtrend(50.0),
                                      {}, {"stage": "NORMAL", "vix": 15.0}, sc.SETTINGS_DEFAULTS, "close",
                                      fetch_options=True)
            self.assertIsNone(r["error"])
            self.assertEqual(r["bigtrade_snap"], "快照")
            self.assertEqual(snap.call_args.args[1], spot)

    def test_manual_run_writes_nothing(self):
        self.assertIn("手工跑", self._run(BT_D0, manual=True))
        self.assertFalse(sc.BIGTRADE_SNAPS.exists())
        self.assertFalse(sc.BIGTRADE_LOG.exists())

    def test_two_scheduled_days_confirm_and_rerun_is_idempotent(self):
        self._run(BT_D0)
        day1 = _bt_snap([(110, "C", 0, 1.0, 35100)] + _bt_noise(BT_D1), BT_D1)
        for _ in range(2):
            self.assertIn(f"已确认 — {BT_D0} 成交", self._run(BT_D1, snap=day1))
        log = pd.read_csv(sc.BIGTRADE_LOG)
        self.assertEqual(list(log["kind"]), ["pending", "confirmed"])
        self.assertEqual(log["contracts"].tolist(), [40000, 35000])

    def test_occ_lookup_fetches_once_and_failure_means_unknown(self):
        def fetch(y):
            if y == "Y":
                raise OSError("x")
            return {"A": 7}
        with mock.patch.object(sc, "fetch_occ_oi", side_effect=fetch) as f:
            look = sc._occ_oi_lookup(["X", "Y"])
            self.assertEqual([look({"symbol": "X", "contract": c}) for c in "AB"], [7.0, 0.0])
            self.assertEqual([look({"symbol": "Y", "contract": c}) for c in "AB"], [None, None])
        self.assertEqual(f.call_count, 2)
        ev = _ev("US.SPY270617P670000", "BUY", 9000, 12.7, 12.6, 12.7)
        self.assertIsNone(tf_.parse([ev], "SPY", "2026-12-30", sc.ET)[0]["oi"])    # 没给 ≠ 0

    def test_flow_history_is_kept_and_upgraded_next_day(self):
        evs = [("US.XYZ270115C110000", "BUY", 30000, 1.05, 1.0, 1.05),
               ("US.XYZ270115C120000", "SELL", 30000, 0.50, 0.50, 0.55)]
        # 120C 在 Yahoo 的链里没有 (快照里也就没有), 原来有 5 万张
        get = mock.Mock(return_value={"data": {"events": [
            _ev(*e, day=BT_D0, spot=100.0, oi=o) for e, o in zip(evs, (100, 50000))]},
                                      "pagination": {"completed": True}})

        def snap(rows, day):
            d = _bt_snap(rows + _bt_noise(day), day, exp="2027-01-15")
            return d.replace({"contract": {"XYZ|2027-01-15|C|110": "XYZ270115C00110000"}})
        day0 = snap([(110, "C", 40000, 1.0, 100)], BT_D0)
        day1 = snap([(110, "C", 0, 1.0, 35100)], BT_D1)
        occ = mock.Mock(return_value={"XYZ270115C00110000": 35100, "XYZ270115C00120000": 20000})
        with mock.patch.dict(os.environ, {"SCAN_MOOMOO_APP_KEY": "k", "SCAN_MOOMOO_KEY_FILE": "f",
                                          "SCAN_BIGTRADE_LLM_API_KEY": ""}), \
                mock.patch.object(sc, "fetch_occ_oi", occ):
            with mock.patch.object(sc, "moomoo_get", get):
                self._run(BT_D0, manual=True, snap=day0)
                self.assertFalse(sc.BIGTRADE_FLOW_LOG.exists())      # 手工跑不记
                self._run(BT_D0, snap=day0)
            log = pd.read_csv(sc.BIGTRADE_FLOW_LOG)
            self.assertEqual(list(log["stage"]), ["pending"] * 2)
            self.assertEqual(log["side"].tolist(), [1, -1])
            self.assertEqual(set(log["structure"]), {"看涨 call 价差"})
            with mock.patch.object(sc, "moomoo_get", side_effect=OSError("x")):
                self._run(BT_D1, snap=day1)                  # 取不到: 旧的留着
            self.assertEqual(list(pd.read_csv(sc.BIGTRADE_FLOW_LOG)["stage"]), ["pending"] * 2)
            self.assertTrue(pd.read_csv(sc.BIGTRADE_LOG).query("kind == 'confirmed'")["flow"]
                            .isna().all())
            with mock.patch.object(sc, "moomoo_get", get):
                for _ in range(2):
                    self._run(BT_D1, snap=day1)
        log = pd.read_csv(sc.BIGTRADE_FLOW_LOG)
        self.assertEqual(list(log["stage"]), ["confirmed"] * 2)      # 换掉, 不是重复记
        self.assertEqual(log["effect"].tolist(), ["开仓", "平仓"])     # 120C 不能当成从 0 开仓
        self.assertEqual(log["oi_change"].tolist(), [35000, -30000])
        main = pd.read_csv(sc.BIGTRADE_LOG)
        self.assertEqual(len(main), 2)
        self.assertEqual(main.query("kind == 'confirmed'")["flow"].tolist(), ["偏主动买"])

    def test_kept_ignores_expired_and_nets_open_and_close(self):
        alive = _bt_snap([(110, "C", 1000, 1.0, 100), (90, "P", 1000, 1.0, 900)])
        dead = _bt_snap([(100, "C", 50000, 1.0, 80000)], exp=BT_D0)          # 昨天到期
        idle = _bt_snap([(120, "C", 0, 1.0, 10)])                            # 快照时没成交
        now = _bt_snap([(110, "C", 0, 1.0, 700), (90, "P", 0, 1.0, 800), (120, "C", 0, 1.0, 9000)], BT_D1)
        k = bt_.kept(pd.concat([alive, dead, idle]), now)
        self.assertEqual(k, {"volume": 2000.0, "net": 500.0, "call": 600.0, "put": -100.0})
        self.assertIsNone(bt_.kept(dead, now))                               # 没有活着的成交
        text = "\n".join(bt_._kept_lines({"prev_day": BT_D0, "kept": {"^XYZ": k}}))
        self.assertIn("| XYZ | 25% | 2.0K | +500 | +600 | -100 |", text)
        self.assertNotIn("其余", text)
        many = {f"S{i}": {**k, "net": 100.0 * i} for i in range(7)}
        text = "\n".join(bt_._kept_lines({"prev_day": BT_D0, "kept": many}))
        self.assertIn("其余: S1 5% · S0 0%", text)

    def test_kept_is_logged_once_per_symbol_and_day(self):
        self._run(BT_D0)
        text, _ = self._open(35100, manual=True)
        self.assertIn(f"留仓率 — {BT_D0}", text)
        self.assertFalse(sc.BIGTRADE_KEPT.exists())                          # 手工跑不记
        self._open(35100)
        self._run(BT_D1, snap=_bt_snap([(110, "C", 0, 1.0, 20000)] + _bt_noise(BT_D1), BT_D1))
        log = pd.read_csv(sc.BIGTRADE_KEPT)
        self.assertEqual(log[["date", "symbol"]].values.tolist(), [[BT_D0, "XYZ"]])
        self.assertGreater(log["net"][0], 34000)                             # 留的是开盘那次
        self.assertEqual(list(log.columns), bt_.KEPT_COLS)

    def test_open_checks_big_trade_symbols_first_then_the_rest(self):
        self._run(BT_D0, snap=pd.concat([
            _bt_snap(_bt_noise(BT_D0), sym="ABC"),
            _bt_snap([(110, "C", 40000, 1.0, 100)] + _bt_noise(BT_D0))]))
        self.assertEqual(self._open(35100)[1], ["XYZ", "ABC"])

    def test_old_snapshots_are_pruned(self):
        for i in range(1, 8):
            self._run(f"2026-12-{i:02d}")
        names = sorted(p.name for p in sc.BIGTRADE_SNAPS.iterdir())
        self.assertEqual(len(names), 5)
        self.assertEqual(names[-1], "2026-12-07.csv.gz")

    def _open(self, oi_after, only=None, manual=False, day=BT_D1, fail=None):
        import contextlib
        asked = []

        def fake(targets, workers=4):
            asked.extend(targets)
            now = _bt_snap([(110, "C", 0, 1.0, oi_after)] + _bt_noise(BT_D1), day)
            return ({k: dict(zip(now["contract"], now["oi"])) for k in targets if k != fail},
                    {k: "URLError: x" for k in targets if k == fail})
        with mock_attr(sc, "fetch_bigtrade_oi", fake), \
                contextlib.redirect_stdout(io.StringIO()):
            lines = sc.bigtrade_open_section(sc.SETTINGS_DEFAULTS, day, manual, only)
        return "\n".join(lines), asked

    def test_open_confirms_yesterday_and_close_repeats_without_double_log(self):
        self.assertEqual(self._open(35100), ("", []))             # 还没有快照: 整段不出, 不联网
        self._run(BT_D0)
        text, asked = self._open(35100)
        self.assertEqual(asked, ["XYZ"])
        self.assertIn(f"已确认 — {BT_D0} 成交", text)
        self.assertIn("110C", text)
        self.assertNotIn("待下一个交易日", text)
        self.assertEqual(len(list(sc.BIGTRADE_SNAPS.iterdir())), 1)   # 开盘不写快照
        self._run(BT_D1, snap=_bt_snap([(110, "C", 0, 1.0, 35100)] + _bt_noise(BT_D1), BT_D1))
        self.assertEqual(list(pd.read_csv(sc.BIGTRADE_LOG)["kind"]), ["pending", "confirmed"])

    def test_open_names_symbols_whose_oi_failed(self):
        two = pd.concat([_bt_snap([(110, "C", 40000, 1.0, 100)] + _bt_noise(BT_D0), sym=x)
                         for x in ("XYZ", "ABC")])
        self._run(BT_D0, snap=two)
        text, asked = self._open(35100, fail="ABC")
        self.assertEqual(asked, ["XYZ", "ABC"])
        self.assertIn("110C", text)
        self.assertIn("OI 没取到, 等尾盘再确认: ABC", text)
        self.assertEqual(self._open(35100, fail="XYZ", only={"XYZ"})[0], "")   # 全失败: 整段不出

    def test_fetch_occ_oi_retries_network_errors_only(self):
        calls = []

        def fake(replies):
            def urlopen(req, timeout=0):
                calls.append(req.full_url)
                r = replies.pop(0)
                if isinstance(r, Exception):
                    raise r
                return io.BytesIO(r.encode())
            return urlopen
        ok = TestBigTrades.OCC
        with mock_attr(sc.time, "sleep", lambda _s: None), mock_attr(sc, "_OCC_FAILS", [0]):
            with mock_attr(sc.urllib.request, "urlopen", fake([OSError("x"), ok])):
                self.assertEqual(sc.fetch_occ_oi("BRK-B")["BRKB270205P00079500"], 26338)
            self.assertTrue(calls[0].endswith("symbolType=U&symbol=BRKB"))
            self.assertEqual(len(calls), 2)
            with mock_attr(sc.urllib.request, "urlopen", fake([OSError("x"), OSError("y")])), \
                    self.assertRaises(OSError):
                sc.fetch_occ_oi("TLT")
            self.assertEqual(sc._OCC_FAILS, [1])
            with mock_attr(sc.urllib.request, "urlopen", fake(["No data exists", ok])), \
                    self.assertRaises(ValueError):
                sc.fetch_occ_oi("TLT")
            self.assertEqual(sc._OCC_FAILS, [0])            # 网站有回应就不算连不上
            calls.clear()
            with mock_attr(sc.urllib.request, "urlopen", fake([OSError("x")] * 6)):
                for _ in range(sc.OCC_GIVE_UP + 2):
                    self.assertRaises(OSError, sc.fetch_occ_oi, "TLT")
            self.assertEqual(len(calls), 6)                 # 网站挂了: 第 4 个起不再请求

    def test_open_zeroed_or_filtered_or_gap(self):
        self._run(BT_D0)
        self.assertEqual(self._open(35100, only={"ABC"}), ("", []))
        text, asked = self._open(35100, day="2026-12-28")
        self.assertIn("漏扫", text)
        self.assertEqual(asked, [])
        self._open(35100, manual=True)
        self.assertEqual(list(pd.read_csv(sc.BIGTRADE_LOG)["kind"]), ["pending"])
        # 今天的 OI 被清零: 说没法确认, 不能说"没有"
        day0 = _bt_snap([(110, "C", 40000, 1.0, 100)] + _bt_noise(BT_D0))
        zero = _bt_snap([(110, "C", 5, 1.0, 0)], BT_D1)
        res = bt_.run(day0, {"XYZ": zero}, BT_D1, sc.SETTINGS_DEFAULTS, confirm_only=True)
        self.assertIsNone(res["confirmed"])
        self.assertIn("没法确认", "\n".join(bt_.open_block(res, sc.SETTINGS_DEFAULTS)))

    def test_render_open_places_section(self):
        now = datetime(2026, 12, 23, 9, 45, tzinfo=sc.ET)
        text = sc.render_open([], dict(TestRenderOpenZoneAlert.REGIME), now,
                              dict(sc.SETTINGS_DEFAULTS), bigtrade_lines=["## 期权大单 X", ""])
        self.assertLess(text.index("无异动"), text.index("## 期权大单 X"))

    def test_damaged_files_do_not_blank_the_section(self):
        self._run(BT_D0)
        (sc.BIGTRADE_SNAPS / f"{BT_D0}.csv.gz").write_bytes(b"broken")
        sc.BIGTRADE_LOG.write_bytes(b"")
        text = self._run(BT_D1)
        self.assertIn("110C", text)                               # 当天的表照出
        self.assertTrue((sc.BIGTRADE_SNAPS / f"{BT_D1}.csv.gz").exists())

    def test_extra_list_can_be_overridden_in_toml(self):
        path = Path(self.tmp.name) / "w.toml"
        for raw, want in (('["TLT"]', ["TLT"]), ("[]", []), ("[1]", None), ('"TLT"', None)):
            path.write_text(f'[settings]\nbigtrade_extra = {raw}\n[tickers.QQQ]\nkind = "index"\n',
                            encoding="utf-8")
            if want is None:
                with self.assertRaises(ValueError):
                    sc.load_config(path)
            else:
                self.assertEqual(sc.load_config(path)[0]["bigtrade_extra"], want)

    def test_failure_does_not_break_report(self):
        self.assertEqual(self._run(BT_D0, snap=pd.DataFrame({"x": [1]})), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
