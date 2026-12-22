# A 股权威事实底座与大模型投研辅助系统（stock_data）

面向严肃个人投研的 **A 股确定性数据管线与大模型分析底稿系统**。  
当前生产主线以 **同花顺扶摇官方金融 API** 作为单一权威数据源，经物理隔离生产库（`var/fuyao_prod.db`）与 fail-closed 质量门禁，每日盘后生成零脏数据、纯事实的日期化分析底稿（`stock_analysis_report_YYYYMMDD.{md,json}`），交由顶级强模型（Gemini / ChatGPT / Claude）充当交易顾问辅助决策。

> **核心原则**：宁缺毋滥，绝不喂脏数据。本地管线 **100% 确定性 Python 实现（零本地大模型调用、零主观打分）**，只负责把事实与纯数学指标准备干净；综合推理、联网宏观补充与风险提示交由强模型完成。系统不承诺收益，先通过客观记录验证效果。

---

## 一、2026-12-22 架构现状与双线对照规划

- **生产主线（实验组 A · 个股线 · 已落地验收）**：
  - 单一权威源：同花顺扶摇官方 API，物理隔离 `var/fuyao_prod.db`（14 张表），彻底剥离历史免费爬虫库 `a_stock.db`；
  - 覆盖维度：400 日统一前复权日线、宽基与同花顺行业基准、5 维估值快照、近 12 个月除息分红与隐含股息率、近 6 期三大财报质量指标（含净现比、资本开支、货币资金、应收账款、负债率）、官方公告与结构化解读、涨停市场情绪、热股排名、龙虎榜、当日异动及高相关个股资讯；
  - 交付物：`reports/prod/stock_analysis_report_YYYYMMDD.md` / `.json`（`199/199` 单元测试全绿）；
  - 强模型通用提示词：[prompts/stock_analysis_prompt.md](prompts/stock_analysis_prompt.md)（遵循「锁死底线，放开大脑」原则）。
- **规划中的实验组 B（ETF 中长线配置线）**：
  - 基于扶摇原生 `/api/fund/*` 接口，面向 7–8 只攻守兼备核心 ETF（宽基、红利、成长、跨境、黄金、国债）按周频产出中长线配置底稿，与个股线及静态基准构成双线科学对照实验。

完整决策记录与 2026-12-22 讨论结论请见：
- [2026-12-22 战略讨论纪要、核心共识与双线对照实验规划](docs/plans/llm-advisor-roadmap-2026-12.md)
- [ADR-0006：同花顺扶摇单一权威源、物理隔离生产库与自包含投研底稿](docs/decisions/ADR-0006-fuyao-single-source-and-llm-dossier.md)
- [同花顺扶摇生产级数据管线运行与验收手册](docs/operations/fuyao-production-pipeline.md)

---

## 二、快速开始（生产主线）

```bash
# 1. 安装依赖
pip install -r requirements.txt

# 2. 配置本地同花顺扶摇 API Key（.env 已被 .gitignore 忽略，严禁提交）
cp .env.example .env

# 3. 检查接口连通性
python3 fetch_fuyao.py --check

# 4. 同步生产库并原子发布当日投研底稿
python3 fuyao_prod_sync.py --pool config/watch_pool.json --out-dir reports/prod

# 5. 仅离线复验门禁并重新导出报告（不消耗外部 API）
python3 fuyao_prod_sync.py --validate-only

# 6. 运行全量单元测试
python3 -m unittest discover -s tests -t . -q
```

---

## 三、核心目录与归档边界

- `config/watch_pool.json`：生产级个股监控池与宽基基准配置。
- `schema_fuyao.sql`、`src/astock/sources/fuyao*.py`、`fuyao_prod_sync.py`：当前生产主线代码。
- `prompts/stock_analysis_prompt.md`：面向 Gemini / ChatGPT / Claude 的精简强模型分析提示词。
- `deploy/launchd/com.stockdata.fuyao-daily.plist`：macOS `launchd` 每日定时同步模板（待外部审查后启用）。
- `docs/`：全部架构、决策（ADR）、计划、运维与复盘文档中心，索引见 [docs/README.md](docs/README.md)。
- **历史模块说明**：仓库中保留的 `daily_update.py`、`focus_pool.py`、`hot_pool_daily.py`、`rate_stocks.py`、`schema.sql` 等文件属于早期免费多源爬虫与 Codex 评级阶段（对应只读归档库 `a_stock.db`），不再作为当前生产投喂源。

本地数据库（`*.db`）、密钥（`.env`）、日志（`logs/`）与生成的每日报告（`reports/`）均已纳入 `.gitignore`，不会提交至 Git。
