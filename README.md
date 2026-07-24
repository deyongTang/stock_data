# A股量化研究系统

内部自用的 A 股量化研究系统：采集和保存本地数据，运行规则评级、研究查询与有限的事后收益评估。它是研究基础设施，不是自动交易、收益承诺或买卖建议产品。

## 当前可信度边界

当前优先保证数据可追溯和结果可复现。评级日期、财务披露时间截面、模型版本和完整策略评估仍在后续计划中；在这些能力通过验收前，不应将现有评级或报告解释为已验证的投资策略。

## 安装与常用命令

```bash
pip install -r requirements.txt

python daily_update.py --date 20260724
python focus_pool.py --skip-flow --skip-boards
python rate_stocks.py
python rating_backtest.py --lookback 90
python query_examples.py
```

抓取端点会受到东方财富等来源的频率限制；重点池任务默认控制范围和节流。出现连接重置时不要突发重试，按 `AGENTS.md` 的来源备用策略处理。

重点池配置位于 `config/focus_pool.json`。macOS 定时任务文件位于 `deploy/launchd/com.stockdata.focus-pool.plist`，其运行入口仍为根目录 `focus_pool.py`。

完整设计、操作手册、研究口径和决策记录见 [docs/README.md](docs/README.md)。本地数据库、备份、日志和生成报告均为运行数据，已被 Git 忽略，不应提交。
