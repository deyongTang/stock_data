# 同花顺扶摇生产级数据管线运行与验收手册

- **状态**：生产可用（Verified）
- **负责人**：总工程师（Antigravity）
- **最后更新**：2026-12-22

---

## 一、管线总览

本管线遵循 [ADR-0006](../decisions/ADR-0006-fuyao-single-source-and-llm-dossier.md)，以**同花顺扶摇官方金融 API** 作为唯一权威数据源，完全物理隔离历史免费爬虫库 `a_stock.db`，输出零脏数据、过质量门禁的盘后事实底稿。

```text
同花顺扶摇 API (https://fuyao.aicubes.cn)
   │  X-api-key (来自本地 .env，严禁入库 Git)
   ▼
fuyao_prod_sync.py -> src/astock/sources/fuyao_prod.py
   │  14 张洁净生产表 (schema_fuyao.sql)
   ▼
var/fuyao_prod.db (物理隔离生产库)
   │  validate_prod_snapshot() 强校验 fail-closed 门禁
   ▼
reports/prod/stock_analysis_report_YYYYMMDD.{md,json} (原子发布)
```

---

## 二、核心文件清单

| 路径 | 职责 |
| :--- | :--- |
| `.env.example` | 环境变量模板（本地复制为 `.env` 并填写 `HITHINK_FINANCE_API_KEY`，已被 `.gitignore` 忽略） |
| `config/watch_pool.json` | 生产监控标的池与宽基基准清单（沪深300、科创50、上证指数） |
| `schema_fuyao.sql` | 14 张生产库表结构定义 |
| `src/astock/sources/fuyao.py` | 扶摇 API 基础客户端（鉴权、信封校验、限流区分 `rate_limited` vs `daily_limited`、单位换算） |
| `src/astock/sources/fuyao_prod.py` | 生产库同步、质量门禁校验、确定性指标计算与原子报告发布 |
| `fuyao_prod_sync.py` | 生产级 CLI 入口（支持全量同步与 `--validate-only` 纯复验） |
| `prompts/stock_analysis_prompt.md` | 跨模型通用精简提示词（Gemini / ChatGPT / Claude） |
| `deploy/launchd/com.stockdata.fuyao-daily.plist` | macOS `launchd` 定时调度模板 |
| `deploy/launchd/run_fuyao_daily.zsh` | 带文件防重入锁的定时执行包装脚本 |
| `tests/unit/test_fuyao_source.py` | 扶摇基础适配器离线单元测试 |
| `tests/unit/test_fuyao_prod.py` | 生产管线、门禁阻断与日期化原子发布离线单元测试 |

---

## 三、生产库 14 张表与数据维度

`var/fuyao_prod.db` 当前完整覆盖以下确定性事实维度：
1. **基础与行业映射**：`fuyao_stock_basic`、`fuyao_stock_board`（含同花顺行业指数自动关联）
2. **行情与基准**：`fuyao_daily_quote`（400 日统一 `forward` 前复权，手数口径）、`fuyao_index_quote`（宽基 + 对应同花顺行业指数）
3. **估值与分红**：`fuyao_valuation_snapshot`（PE-TTM/PE-MRQ/PB-MRQ/PS-TTM/PCF-TTM）、`fuyao_corporate_action`（近 12 个月现金分红与隐含股息率）
4. **三大财报与质量指标**：`fuyao_financial_statement`（利润表、资产负债表、现金流量表 + 同比增速、毛利率、ROE、研发、净现比、资本开支、分红支付、货币资金、应收账款、负债率）
5. **官方公告与高相关资讯**：`fuyao_notice`（含业绩公告、重大事项与官方结构化解读）、`fuyao_stock_news`（标题直指本公司的高相关过滤）
6. **市场情绪与博弈**：`fuyao_market_sentiment`（涨停数、炸板数、封板率、连板梯队）、`fuyao_stock_anomaly`（当日异动）、`fuyao_hot_rank`（热股排名及 5 日变化）、`fuyao_dragon_tiger`（龙虎榜机构明细）
7. **审计追踪**：`fuyao_sync_run`（记录每次同步耗时、门禁结论、报告文件名与 SHA-256 摘要）

---

## 四、常用命令

### 1. 配置本地密钥（仅首次）
```bash
cp .env.example .env
# 编辑 .env 填入 HITHINK_FINANCE_API_KEY=<你的同花顺扶摇API Key>
```

### 2. 连通性检查
```bash
python3 fetch_fuyao.py --check
```

### 3. 运行生产级全量同步并发布当日报告
```bash
python3 fuyao_prod_sync.py --pool config/watch_pool.json --out-dir reports/prod
```

### 4. 仅离线重跑门禁与重新导出报告（不请求外部 API）
```bash
python3 fuyao_prod_sync.py --validate-only
```

### 5. 运行全量自动化单元测试
```bash
python3 -m unittest discover -s tests -t . -q
```

---

## 五、质量门禁与安全约定

- **Fail-Closed 门禁**：任一核心校验失败时，退出码非零且**不写入、不覆盖** `reports/prod/` 下既有报告。
- **凭据安全**：`.env`、`var/`、`reports/`、`logs/`、`*.db` 均已加入 `.gitignore`，严禁将 API Key 或本地数据库提交至 Git。
- **定时调度待办**：当前 `deploy/launchd/com.stockdata.fuyao-daily.plist` 为仓库模板，尚未安装至 `~/Library/LaunchAgents/`。待外部审查与时间点确认后，将补充「非交易日自动跳过」与「日常增量窗口」，并同步卸载历史失效的旧定时任务（`com.stockdata.hot-pool-daily`、`com.stockdata.focus-pool`）。
