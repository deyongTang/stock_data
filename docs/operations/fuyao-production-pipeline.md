# 生产级双源数据管线运行与验收手册（v3）

- **状态**：生产可用（Verified，已上线 macOS `launchd` 每日定时调度）
- **负责人**：总工程师（Antigravity）
- **最后更新**：2026-12-24

---

## 一、管线总览

本管线遵循 [ADR-0006](../decisions/ADR-0006-fuyao-single-source-and-llm-dossier.md)，以 **同花顺扶摇官方金融 API** 作为 A 股唯一权威主源，叠加 **富途 OpenAPI** 物理隔离增量补充，彻底隔离历史免费爬虫库 `a_stock.db`，输出零脏数据、过强校验门禁的盘后事实底稿（v3）。

```text
同花顺扶摇 API (A股权威主源)        富途 OpenAPI (可选/增量补充，故障优雅降级)
   │  X-api-key (.env)                 │  Ed25519 / RSA-SHA256 AppKey (.env)
   ▼                                   ▼
fuyao_prod_sync.py  ──→  src/astock/sources/fuyao_prod.py + futu_enrich.py
   │  分阶段短事务落库（14 张 fuyao_* 主表 + 5 张 futu_* 隔离表）
   ▼
var/fuyao_prod.db (物理隔离生产库)
   │  validate_prod_snapshot() 强校验 fail-closed 门禁
   │  （目标交易日对齐 / as_of 无前视泄漏 / 估值跨日隔离 / 基准 OHLC & 核心财报 / 日历对齐窗口 / 富途新鲜度）
   ▼
reports/prod/stock_analysis_report_YYYYMMDD.{md,json}
   └─► 全部落盘并审计成功后原子切换 reports/prod/latest.json（含双文件 LF 字节 SHA-256）
```

---

## 二、核心文件清单

| 路径 | 职责 |
| :--- | :--- |
| `.env.example` | 扶摇 `HITHINK_FINANCE_API_KEY` 与富途 `FUTU_API_KEY`/`FUTU_PRIVATE_KEY` 模板 |
| `config/watch_pool.json` | 生产监控股池、宽基基准、`ah_pairs`（A+H 映射）与 `overseas_peers`（海外同行映射） |
| `schema_fuyao.sql` | 19 张生产隔离表结构（14 张 `fuyao_*` 主表 + 5 张 `futu_*` 补充表） |
| `src/astock/sources/fuyao.py` | 扶摇 API 基础客户端（鉴权、严格信封结构校验、限流区分 `rate_limited` vs `daily_limited`） |
| `src/astock/sources/fuyao_prod.py` | 生产同步、强校验门禁、日历对齐收益/波动率、v2/v3 渲染与 `latest.json` 原子发布 |
| `src/astock/sources/futu.py` | 富途 OpenAPI AppKey 只读签名客户端（Ed25519/RSA-SHA256、时钟自校准、延迟加载 `cryptography`） |
| `src/astock/sources/futu_enrich.py` | 富途 5 表增量同步、`0`-as-missing 规范化、数据新鲜度检查与 A+H 联合市值/PE 计算 |
| `fuyao_prod_sync.py` | 生产主 CLI（支持 `--check`、`--validate-only`、`--as-of`、`--skip-non-trading-day`、`--skip-futu`、`--no-futu`、单股 `--codes` 自动隔离至 `reports/adhoc/`） |
| `fetch_futu.py` | 富途只读鉴权校验（`--check`）与接口探测（`--probe`） |
| `prompts/stock_analysis_daily_prompt.md` | A 线通用 A 股提示词（每日盘后看盘 → 明日操作单 + `A_daily` JSON 决策块） |
| `prompts/stock_analysis_weekly_prompt.md` | B 线通用 A 股提示词（每周趋势复盘 → 未来 1–4 周配置单 + `B_weekly` JSON 决策块） |
| `deploy/launchd/com.stockdata.fuyao-daily.plist` | macOS `launchd` 定时调度配置（工作日 `19:00 Asia/Shanghai`，已安装至 `~/Library/LaunchAgents/`） |
| `deploy/launchd/run_fuyao_daily.zsh` | 带防重入文件锁与 `--skip-non-trading-day` 的执行包装脚本 |
| `tests/unit/test_fuyao_source.py` / `test_fuyao_prod.py` / `test_futu_source.py` / `test_futu_enrich.py` / `test_audit_remediation_p0.py` / `test_audit_remediation_p1.py` | 全量离线单元测试与 P0/P1 故障注入回归测试 |

---

## 三、生产库 19 张表与数据维度

### 同花顺扶摇主源（14 张 `fuyao_*` 表）
1. **基础与行业映射**：`fuyao_stock_basic`、`fuyao_stock_board`（完整快照整批安全刷新，自动失效退出板块，空响应不误删）
2. **行情与基准**：`fuyao_daily_quote`（400 日统一 `forward` 前复权）、`fuyao_index_quote`（宽基 + 同花顺行业指数）
3. **估值与分红**：`fuyao_valuation_snapshot`（逐批按估值接口 `timestamp` 定日，含 `float_market_cap`）、`fuyao_corporate_action`（近 12 个月除息 + 近 3 年分红 + 上一财年分红率）
4. **三大财报与质量指标**：`fuyao_financial_statement`（含单季拆分、归母占比预警、Q1/Q3 假扣非 ROE 双层拦截）
5. **官方公告与高相关资讯**：`fuyao_notice`（三路公告 + 结构化解读）、`fuyao_stock_news`（`PRIMARY KEY (code, url)`，支持多股共用同一资讯链接）
6. **市场情绪与博弈**：`fuyao_market_sentiment`、`fuyao_stock_anomaly`、`fuyao_hot_rank`、`fuyao_dragon_tiger`
7. **全周期运行审计**：`fuyao_sync_run`（记录 `started_at`、`finished_at`、`duration_ms`、`expected_trade_date`、门禁/异常状态、报告摘要与错误信息）

### 富途 OpenAPI 增量补充（5 张物理隔离 `futu_*` 表）
1. `futu_quote_snapshot`：A/H/US/FX 原生快照（总股本/流通股本/流通占比/日换手率、海外映射同行、汇率；禁用 A 股股息字段）
2. `futu_capital_flow`：日频主力及分档资金流（仅在满 5/20 有效天数且新鲜时进入当日速览）
3. `futu_chip_distribution`：筹码均价、获利比例、70%/90% 成本区间与日环比 `profit_ratio_delta_pct`
4. `futu_analyst_consensus`：卖方综合评级、目标价区间与相对现价隐含空间
5. `futu_stock_connect`：港股南向资金通道统计（显式标注非当日十大活跃榜、可能滞后 1 交易日）

---

## 四、常用命令

```bash
# 1. 双源连通性检查
python3 fuyao_prod_sync.py --check
python3 fetch_futu.py --check

# 2. 生产全量双源同步并原子发布（在线自动解析目标交易日，遇非交易日可用 --skip-non-trading-day 跳过）
python3 fuyao_prod_sync.py --pool config/watch_pool.json --out-dir reports/prod --skip-non-trading-day

# 3. 离线复验指定历史日期（严格按 as_of 过滤，无前视泄漏）
python3 fuyao_prod_sync.py --validate-only --as-of 2026-12-23 --out-dir reports/prod

# 4. 彻底禁用富途同步与缓存（强制生成纯扶摇 v2 底稿）
python3 fuyao_prod_sync.py --validate-only --no-futu

# 5. 单股临时试跑（自动隔离至 reports/adhoc/，不污染正式目录与 latest.json）
python3 fuyao_prod_sync.py --codes 688825 --validate-only

# 6. 运行全量单元测试
python3 -m unittest discover -s tests -t . -q
```

---

## 五、质量门禁、发布一致性与安全约定

- **Fail-Closed 门禁**：目标交易日不达标、空基准、非法基准 OHLC、最新期核心财报三项全空（或任意期四项全空）、估值 `NaN/Inf`、跨日快照混写均直接阻断发布（退出码非零），并完整保留 `reports/prod/` 既有报告与 `latest.json`。
- **双文件一致发布**：`.md` 与 `.json` 均以固定 LF UTF-8 字节原子写入，全部落盘且审计提交后再原子切换 `latest.json` 清单；下游（如只读 `mcp_server.py`）先按清单验磁盘 SHA-256 再读取。
- **富途新鲜度与降级**：富途凭证缺失、限流或局部接口失败仅输出 `[futu-warn]`，绝不阻断扶摇发布；A 股当日资金流/筹码过期自动退出顶部「〇、今日边际变化速览」并在卡片注明滞后。
- **定时调度**：macOS `launchd` 任务 `com.stockdata.fuyao-daily` 已安装启用，每个工作日 `19:00 (Asia/Shanghai)` 自动运行并带非交易日跳过；Windows 环境如需定时运行，请另行配置任务计划程序并独立设置工作目录与互斥锁。
- **凭据到期提醒**：请留意富途 OpenAPI AppKey 有效期（如测试期 `dev` Key），到期前及时轮换本地 `.env`（严禁入库 Git）。
