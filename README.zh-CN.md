# watchlist-scanner：美股自选股扫描器

[English](README.md) | **简体中文**

[![tests](https://github.com/chrisudf/watchlist-scanner/actions/workflows/tests.yml/badge.svg)](https://github.com/chrisudf/watchlist-scanner/actions/workflows/tests.yml)

按固定规则扫描自选美股。每个交易日跑两次，逐只检查，写成一份报告：哪些有变化、哪些符合入场条件，适合用期权的
给出具体合约。报告可以发到邮箱。

它只给建议，从不下单。

## 每天产出什么

| 扫描 | 美东时间 | 内容 |
|---|---|---|
| 开盘 | 约 09:45 | 跳空、进入价值区、临近财报 |
| 尾盘 | 约 15:45 | 完整信号、期权合约、市场状态、风险灯 |
| 晚间 | 22:15 | 新的内部人买入和重要 SEC 申报，有才发邮件 |
| 盘前（可选） | 07:00～08:00 | 隔夜涨跌 |
| SEC 快查（可选） | 04:00～09:29、16:10～21:59，每 15 分钟 | 新的 8-K、增发、大股东申报 |

每份报告存成 Markdown，开盘、尾盘和盘前另存一份 JSON。邮件主题先写新变化，要紧的以 `[watchlist] ALERT`
开头，配一条邮箱过滤规则，就能让手机只为这些邮件响。

## 怎么判断

入场分两种：

- **左侧，买弱势。** 你先定好 `value_zone`（价值区），也就是愿意接货的价格范围。股价进入或接近这个范围时，扫描器去找
  可卖的现金担保看跌期权（CSP），行权价不高于价值区上沿。
- **右侧，买确认后的强势。** 先要有真实回调，再满足三项里的至少两项：不再创新低、放量收复 20 日线、突破 20 日高点。
  满足后去找深度实值的长期看涨期权（LEAP）。

每只票有一个状态，每天按收盘更新一次：

```mermaid
stateDiagram-v2
    UPTREND --> PULLBACK: 收盘跌破 20 日线
    PULLBACK --> LEFT_ZONE: 进入价值区
    PULLBACK --> CONFIRMED: 三选二确认
    CONFIRMED --> TREND: 守住 20 日线
    TREND --> PULLBACK: 收盘跌破（止损）
```

市场环境可以压过单只票的信号。VIX 高于三个月 VIX（倒挂）说明市场紧张，这时不建议新开 LEAP。另外还检查 VIX 期货曲线、
隐含波动率、财报日、流动性和买卖价差。某项市场检查取不到数据时，那一项停用，报告里会写明。

## 报告里的参考信息

这些段落都不触发买卖：

- **公司事件**：内部人买入、8-K、增发、13D，以及未来 10 个交易日的财报、除息、美联储会议和经济数据
- **资金和持仓**：空头占比和借券费、期权异动、期权大单（用次日持仓量确认）
- **市场**：趋势跟踪基金（CTA）的仓位估算，以及回撤、趋势、大盘三盏风险灯
- **为什么在动**：大涨大跌里有多少来自大盘或板块，附相关申报、评级和新闻
- **预期和成交**：分析师预期修正、各价位的成交量分布
- **比特币相关股票**：MSTR 相对所持比特币的估值、COIN/BTC 比值

## 快速开始

需要 Python 3.11 以上，CI 用的是 3.12。

**macOS / Linux**

```bash
git clone https://github.com/chrisudf/watchlist-scanner.git
cd watchlist-scanner
python3 -m venv .venv
.venv/bin/pip install yfinance pandas numpy
.venv/bin/python scanner.py --mode close --force
```

**Windows（PowerShell）**

```powershell
git clone https://github.com/chrisudf/watchlist-scanner.git
cd watchlist-scanner
py -3 -m venv .venv
.venv\Scripts\pip install yfinance pandas numpy tzdata
$env:PYTHONUTF8 = "1"
.venv\Scripts\python scanner.py --mode close --force
```

报告在 `reports/` 里。`--force` 可以在盘外运行，按手动测试处理：不更新状态，也不写历史。

常用参数：

| 参数 | 作用 |
|---|---|
| `--tickers NVDA,MSFT` | 只扫这几只 |
| `--no-options` | 只看技术面，快很多 |
| `--mode open` | 跑开盘扫描 |
| `--email` | 把报告发到邮箱 |

## 设置自选股

编辑 `watchlist.toml`。文件里现有的价值区是作者自己的判断，请换成你的。

```toml
[tickers.XYZ]
kind = "stock"               # stock、etf 或 index
value_zone = [80.0, 95.0]    # 愿意接货的价格范围
zone_asof = "2026-12-31"     # 定这个范围的日期，过时了会提醒
```

不填 `value_zone` 就不出卖 put 的建议。加上 `options = false`，就完全不出期权合约。

要启用 SEC 数据，把环境变量 `SEC_EMAIL` 设成你自己的邮箱，SEC 要求自动化程序留联系方式。

## 定时运行

- **Linux 服务器**：把 `deploy/.env.example` 复制成 `.env`，填好邮件设置，再把 `deploy/crontab.example` 里的几行加进
  crontab。先确认服务器时区。云主机常常封锁 SMTP，这种情况用 Resend。
- **macOS**：用仓库里的 launchd `.plist` 文件，先把里面的文件夹路径改成你的。

休市日和夏令时切换由扫描器自己处理，缺了报告看门狗会提醒。完整步骤见[手册](docs/manual.zh-CN.md#droplet-部署--邮件推送)。

## 测试和历史表现

```bash
.venv/bin/python -m unittest test_signals test_regression
.venv/bin/python research/regression_backtest.py
```

第二条命令用固定的日线数据（21 只个股，2016～2026 年）重放右侧信号。结果和存档的基线不同，CI 就会变红，所以改规则时
不会悄悄改掉过去的信号。

2026-12-04 的基线是典型的趋势跟踪结果：多数小亏，少数大赚。

| 已平仓 | 胜率 | 平均每笔 | 中位数 | 平均持有 |
|--:|--:|--:|--:|--:|
| 1,282 笔 | 41.1% | +2.42% | −1.17% | 16 天 |

看这组数要留意：算的是买正股，不是期权合约；股票取自现在的自选股名单，偏向过去的赢家。历次建议后来怎么样，由
`review.py` 另外统计。

## 数据来源

Yahoo Finance（股价、期权、分析师预期）、SEC EDGAR、CBOE、FINRA、OCC（期权清算公司）、盈透证券的公开借券文件、
StrategyTracker，都不需要付费 key。Yahoo 报价可能延迟约 15 分钟，下单前请看实时价。OCC 的数据仅限非商业用途。
moomoo 的成交方向和大模型解读是可选功能，要用自己的 key。

## 更多文档

- [完整手册](docs/manual.zh-CN.md)：全部规则、阈值、报告段落和回测
- [事故与教训](lesson.md)、[待办](todo.md)

相关项目：[sec-filing-downloader](https://github.com/chrisudf/sec-filing-downloader)（财报下载和估值）、
[TickerWing](https://github.com/chrisudf/tickerwing)（手机 app）。

## 免责声明

仅供研究和学习，不构成投资建议。期权可能亏掉全部本金。
