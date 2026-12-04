"""回测回归的护栏 (research/regression_backtest.py)。

最重要的一条是"防偷看未来": 把某天之后的行情改成乱数, 那天及以前的状态、信号、市场阶段
必须一个都不变。现在 scanner 每天只拿截至当天的切片, 这条天然成立; 以后有人把信号改成
整段向量化 (rolling(center=True)、shift(-1)、拿全序列算分位……), 这里会第一时间变红。

运行: python -m unittest test_regression     (约 10 秒, 只读 testdata/backtest/, 不联网)
"""
import json
import math
import sys
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "research"))
import regression_backtest as rb                    # noqa: E402
import regression_report as rr                      # noqa: E402
import scanner as sc                                # noqa: E402

CUT = pd.Timestamp("2022-10-14")        # 2022 熊市底附近: 前后状态切换密集
SPAN = ("2021-06-01", "2023-06-30")


def _poison_after(df: pd.DataFrame, cut: pd.Timestamp) -> pd.DataFrame:
    """cut 之后: 价格乘 3 再加噪声、成交量乘 10 —— 任何偷看都会改变 cut 以前的输出。"""
    out = df.copy()
    m = out.index > cut
    rng = np.random.default_rng(0)
    for c in ("Open", "High", "Low", "Close"):
        out.loc[m, c] = out.loc[m, c] * 3 * (1 + rng.normal(0, 0.05, m.sum()))
    out.loc[m, "Volume"] = out.loc[m, "Volume"] * 10
    return out


class NoLookAhead(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = rb.load_data()
        cls.s, _ = sc.load_config()

    def _slice(self, sym):
        d = self.data[sym]
        return d[(d.index >= SPAN[0]) & (d.index <= SPAN[1])]

    def test_symbol_states_ignore_future_bars(self):
        for sym in ("QQQ", "NVDA", "MSTR"):
            with self.subTest(sym=sym):
                hist = self._slice(sym)
                clean = rb.replay_symbol(hist, self.s)
                dirty = rb.replay_symbol(_poison_after(hist, CUT), self.s)
                upto = lambda rows: [r for r in rows if r["date"] <= CUT.strftime("%Y-%m-%d")]
                self.assertGreater(len(upto(clean)), 300)
                self.assertEqual(upto(clean), upto(dirty))
                # 对照: cut 之后确实被改乱了, 否则上面的比较什么都没证明
                self.assertNotEqual(clean[-1]["close"], dirty[-1]["close"])

    def test_truncated_equals_full_prefix(self):
        hist = self._slice("TSLA")
        full = rb.replay_symbol(hist, self.s)
        cut = rb.replay_symbol(hist, self.s, end=CUT)
        self.assertEqual(cut, full[:len(cut)])

    def test_regime_ignores_future(self):
        ratio = rb.vix_ratio(self.data)
        ratio = ratio[(ratio.index >= "2019-06-01") & (ratio.index <= "2020-12-31")]
        cut = pd.Timestamp("2020-03-02")            # 2020-03 倒挂刚开始
        dirty = ratio.copy()
        dirty[dirty.index > cut] = 0.5              # 之后全改成"不倒挂"
        a = [r for r in rb.replay_regime(ratio, self.s) if r["date"] <= "2020-03-02"]
        b = [r for r in rb.replay_regime(dirty, self.s) if r["date"] <= "2020-03-02"]
        self.assertEqual(a, b)
        # 对照: cut 前确实有倒挂日, 改乱后的部分确实不同
        self.assertTrue({r["stage"] for r in a} & set(rb.HALTED))
        self.assertNotEqual(rb.replay_regime(ratio, self.s), rb.replay_regime(dirty, self.s))


def _row(date, close, entered=False, stop=False, state="UPTREND"):
    return {"date": date, "close": close, "entered": entered, "stop": stop,
            "state": state, "confirmed": entered}


class Trades(unittest.TestCase):
    def test_entry_to_stop_pairing_and_open_trade(self):
        rows = [_row("d1", 100), _row("d2", 110, entered=True, state="CONFIRMED"),
                _row("d3", 120, state="TREND"), _row("d4", 99, stop=True, state="PULLBACK"),
                _row("d5", 100, entered=True, state="CONFIRMED"), _row("d6", 105, state="TREND")]
        tr = rb.trades_from(rows)
        self.assertEqual(len(tr), 2)
        self.assertAlmostEqual(tr[0]["ret"], 99 / 110 - 1)
        self.assertEqual((tr[0]["bars"], tr[0]["open"]), (2, False))
        self.assertTrue(tr[1]["open"])
        st = rb.trade_stats(tr)
        self.assertEqual((st["n"], st["open"]), (1, 1))      # 未平仓不进胜率/均值
        self.assertEqual(st["win_rate"], 0.0)

    def test_no_trades(self):
        st = rb.trade_stats([])
        self.assertEqual(st["n"], 0)
        self.assertIsNone(st["mean"])


class Baseline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = json.loads(rb.BASELINE.read_text(encoding="utf-8"))

    def test_baseline_matches_frozen_data(self):
        self.assertEqual(self.base["data"]["sha256_16"], rb.data_fingerprint(),
                         "换了 ohlcv.csv.gz 却没重跑 --update")

    def test_baseline_passes_hard_rules(self):
        self.assertEqual(rb.hard_violations(self.base), [])

    def test_hard_rules_catch_nan_and_floods(self):
        bad = json.loads(json.dumps(self.base))
        bad["total"]["trades"]["mean"] = math.nan
        sym = next(iter(bad["per_symbol"]))
        bad["per_symbol"][sym]["confirms_per_year"] = 40.0
        msgs = " ".join(rb.hard_violations(bad))
        self.assertIn("NaN", msgs)
        self.assertIn("信号泛滥", msgs)
        dead = json.loads(json.dumps(self.base))
        dead["total"]["confirms"] = 0
        self.assertIn("不出了", " ".join(rb.hard_violations(dead)))

    def test_custom_data_does_not_claim_frozen_fingerprint(self):
        data = rb.load_data()
        lo, hi = "2023-01-01", "2023-12-31"
        small = {k: data[k][(data[k].index >= lo) & (data[k].index <= hi)]
                 for k in ("QQQ",) + rb.REGIME_SYMS}
        res = rb.run(small, workers=1)
        self.assertEqual(res["data"]["sha256_16"], "custom")
        self.assertEqual(rb.run(small, workers=1, fingerprint="abc")["data"]["sha256_16"], "abc")

    def test_update_refuses_to_write_bad_baseline(self):
        import tempfile
        from unittest import mock
        bad = json.loads(json.dumps(self.base))
        bad["total"]["confirms"] = 0
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "baseline.json"
            with mock.patch.object(rb, "run", return_value=bad), \
                    mock.patch.object(rb, "BASELINE", target), \
                    mock.patch.object(sys, "argv", ["regression_backtest.py", "--update"]), \
                    mock.patch("sys.stdout"), mock.patch("sys.stderr"):
                self.assertEqual(rb.main(), 2)
            self.assertFalse(target.exists())

    def test_diff_markdown(self):
        same = rb.diff_markdown(self.base, self.base)
        self.assertIn("完全一致", same)
        new = json.loads(json.dumps(self.base))
        new["total"]["confirms"] += 7
        new["events"] = new["events"][1:] + ["2099-01-01 QQQ CONFIRMED"]
        md = rb.diff_markdown(self.base, new)
        self.assertIn("**←**", md)
        self.assertIn("+ 2099-01-01 QQQ CONFIRMED", md)
        self.assertIn("- " + self.base["events"][0], md)
        self.assertTrue(md.startswith("<!-- regression-backtest -->"))
        self.assertIn("对应提交 `abcdef1`", rb.diff_markdown(self.base, new, sha="abcdef1234"))
        self.assertNotIn("对应提交", rb.diff_markdown(self.base, new, sha="@evil"))


class Validation(unittest.TestCase):
    """main 上的 workflow_run 只信校验过的 new.json —— PR 能控制它的每个字节。"""

    @classmethod
    def setUpClass(cls):
        cls.base = json.loads(rb.BASELINE.read_text(encoding="utf-8"))

    def _mut(self, f):
        x = json.loads(json.dumps(self.base))
        f(x)
        return rr.validate_result(x)

    def test_baseline_is_valid(self):
        self.assertEqual(rr.validate_result(self.base), [])

    def test_rejects_untrusted_text(self):
        sym = next(iter(self.base["per_symbol"]))
        cases = {
            "mention": lambda x: x["data"]["symbols"].append("@someone"),
            "link": lambda x: x["per_symbol"].__setitem__("[x](http://e.vil)", {}),
            "html": lambda x: x["settings"].__setitem__("k", "<img src=x>"),
            "event": lambda x: x["events"].append("2024-01-01 QQQ CONFIRMED @everyone"),
            "nan": lambda x: x["total"].__setitem__("confirms", math.nan),
            "extra_top": lambda x: x.__setitem__("note", "hi"),
            "type": lambda x: x["per_symbol"][sym].__setitem__("days", {"a": [[[[[[1]]]]]]}),
            "data_list": lambda x: x.__setitem__("data", []),
            "no_sha": lambda x: x["data"].pop("sha256_16"),
            "trades_list": lambda x: x["total"].__setitem__("trades", []),
            "stage_days_missing": lambda x: x["regime"].pop("stage_days"),
            "sym_not_obj": lambda x: x["per_symbol"].__setitem__(sym, 3),
        }
        for name, f in cases.items():
            with self.subTest(name):
                self.assertTrue(self._mut(f), name)

    def test_render_cli_refuses_invalid(self):
        import tempfile
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            bad = json.loads(json.dumps(self.base))
            bad["events"].append("evil @x")
            nb = Path(d) / "new.json"
            nb.write_text(json.dumps(bad), encoding="utf-8")
            out = Path(d) / "c.md"
            argv = ["regression_report.py", "--render", str(rb.BASELINE), str(nb), "--out", str(out)]
            with mock.patch.object(sys, "argv", argv), mock.patch("sys.stdout"), mock.patch("sys.stderr"):
                self.assertEqual(rr.main(), 1)
            self.assertFalse(out.exists())


class SharedState(unittest.TestCase):
    def test_replay_restores_volume_profile(self):
        orig = sc.volprofile.profiles
        data = rb.load_data()
        hist = data["QQQ"][(data["QQQ"].index >= "2024-01-01") & (data["QQQ"].index <= "2024-03-31")]
        rb.replay_symbol(hist, sc.load_config()[0])
        self.assertIs(sc.volprofile.profiles, orig)


if __name__ == "__main__":
    unittest.main()
