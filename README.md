# A 股与跨资产 ETF 权威事实底座 · 多账户模拟盘与复盘闭环系统（stock_data）

面向严肃个人投研与多方对照实验的 **确定性金融数据底座 + 顶级强模型推理 + 客观模拟盘撮合与 T+5 事后复盘闭环系统**。

系统坚持 **「事实计算确定性、决策推理强模型化、绩效验证客观化」** 的严格分层原则：
- **本地确定性底座（100% Python，零本地 LLM、零主观评分）**：以 **同花顺扶摇官方 API** 为 A 股与跨资产 ETF 唯一权威主源，叠加 **富途 OpenAPI** 物理隔离增量补充（总/流通股本、换手率、分档资金流、筹码分布、一致预期、A+H 联合估值、南向资金及海外同行映射），分库落地 37 张物理隔离表，通过 Fail-Closed 质量门禁（含单股停牌隔离）后原子发布底稿。
- **零服务器跨端协作（macOS `launchd` + Google Drive + 邮件）**：每个交易日 19:00 自动完成「拉取在线自选 → 个股同步 → ETF 同步 → 模拟盘撮合与除权除息结算 → 账本热备份 → 周五客观复盘 → 云盘冷热分离投递与邮件分发 → 密钥巡检」，异常自动发送 `[告警]` 邮件。
- **三线对照实验 + 客观成绩单**：用同一套权威事实与撮合账本，并行检验 **A 线（个股日频短波段）**、**B 线（个股周频趋势）**、**C 线（跨资产 ETF 中长线轮动）** 与 3 条静态基准（等权持有、沪深300、50股/25金/25债全天候 ETF），以真实超额收益、最大回撤、卡玛比率与 T+5 归因决定优化或止损。

> **工程底线**：宁缺毋滥，绝不喂脏数据。上游 `null` 与富途 `0`-as-missing 统一保留为 `—`，严禁补零；富途 A 股股息字段已禁用，绝不覆盖扶摇；下单执行 `09:25` 盘前截单审计，严防未来函数与看收盘价补单；系统不承诺任何收益，一切以不可篡改的客观账本为准。

---

## 一、核心端到端闭环架构

```mermaid
flowchart LR
    subgraph Sources["1. 权威双源数据"]
        FY["同花顺扶摇 API (A股 + ETF 唯一主源)"]
        FT["富途 OpenAPI (物理隔离增量/降级不阻断)"]
    end

    subgraph Sync["2. 本地确定性管线与质量门禁 (Python)"]
        PROF["watchlist.py / sync-profiles (读取云盘Excel动态自选)"]
        STK["fuyao_prod_sync.py (个股双源 + 单股停牌隔离)"]
        ETF["etf_prod_sync.py (8只跨资产ETF + QDII折溢价)"]
        DB1[("var/fuyao_prod.db (19表)")]
        DB2[("var/fuyao_etf.db (8表)")]
    end

    subgraph Paper["3. 多账户模拟盘与复盘归因"]
        ENG["paper_trade.py (OHLC撮合 / 09:25截单 / 除权除息 / 热备)"]
        DB3[("var/paper_ledger.db (10表)")]
        REV["paper_review.py (三线超额 / T+5归因 / 提示词切片)"]
    end

    subgraph Delivery["4. 零服务器分发与强模型闭环"]
        DRV["Google Drive 冷热分离目录 + 邮件 + 异常告警"]
        XLS["各账户 5-Sheet 实时公式 Excel + leaderboard.xlsx"]
        LLM["Gemini / ChatGPT 定时任务 (21:00 日/周单 & 周六 08:00 复盘)"]
        GAS["Google Apps Script 免费云端桥接器 (21:15 / 22:00 / 08:50)"]
        INBOX["orders_inbox/order_YYYYMMDD.json + cloud_receipts.json"]
        REV_ARCH["reviews/redteam_YYYYMMDD.md + lessons_ledger.md"]
    end

    FY --> STK --> DB1
    FT -. "可选增强" .-> STK
    FY --> ETF --> DB2
    PROF --> STK
    DB1 --> ENG
    DB2 --> ENG
    INBOX --> ENG --> DB3
    DB3 --> REV
    DB3 --> XLS --> DRV
    STK --> DRV
    ETF --> DRV
    REV --> DRV
    DRV -->|"直读最新底稿/release_manifest与 prompts/SKILL*.md"| LLM
    LLM -->|"JSON / MD / Google Doc / Gmail"| GAS
    GAS -->|"通道A/B/C: 授权+互斥+写收据"| INBOX
    GAS -->|"通道D: 复盘归档 + 月度提案邮件"| REV_ARCH
```

- 完整端到端业务流程、状态机不变量、客观局限、故障矩阵、三库 ER 图见：**[系统核心架构与设计图](docs/architecture/system-design.md)**
- 零 API Token 全自动交易与红队复盘配置见：**[零 API 全自动部署指南](docs/operations/zero-api-auto-trading-setup.md)**
- 从本项目边实战边学金融见：**[实战金融与量化投研学院（docs/academy/）](docs/academy/00-roadmap-and-glossary.md)**

---

## 二、全仓核心入口脚本对照表

| 入口脚本 | 目标数据库 | 是否联网 | 是否写库 | 输出产物 | 职责与边界 |
| :--- | :--- | :---: | :---: | :--- | :--- |
| `fuyao_prod_sync.py` | `var/fuyao_prod.db` | 是（`--validate-only` 离线） | 是（`--validate-only` 只写审计） | `reports/prod/`（`--codes` 隔离至 `reports/adhoc/`） | **【个股生产主入口】** 扶摇+富途双源同步、单股停牌隔离、强门禁校验与 v3 底稿原子发布 |
| `etf_prod_sync.py` | `var/fuyao_etf.db` | 是（`--validate-only` 离线） | 是（`--validate-only` 只写审计） | `reports/etf/` + 云盘 `etf_allocation_report_latest.md` | **【C 线 ETF 主入口】** 8 只跨资产 ETF 行情/净值/折溢价/指标/重仓/分红同步与配置底稿发布 |
| `paper_trade.py` | `var/paper_ledger.db`（只读行情库） | 否（`--verify-online` 验新股时联网） | 是 | `reports/paper/` + 云盘 `paper_trading/`（含 `release_manifest.json`）+ `var/backups/paper/` | **【多账户撮合账本】** 同步 Excel 自选、云端收据验签（缺失暂停单户 `waiting_for_sync`）、防串户/防跨赛道与 `09:25` 截单审计、次日 OHLC 撮合、周频续挂与止损守护、除权除息、导出 5-Sheet 公式 Excel 与 SQLite 热备 |
| `paper_review.py` | 只读三库 | 否 | **否（严格只读）** | `reports/paper/reviews/` + 云盘 `paper_trading/reviews/` | **【客观复盘引擎】** 无前视偏差截断、输出周度三线收益/超额/卡玛/换手、T+5 事后检验（含未满 T+5 保护与持有/观望区分）及 `(model, prompt_version)` 归因切片 |
| `deploy/gas/bridge_orders_to_inbox.gs` | Google Drive / Gmail | 是（Google 云端） | 仅写订单/收据/复盘归档 | `orders_inbox/order_YYYYMMDD.json` + `cloud_receipts.json` + `reviews/redteam_*.md` + 台账 | **【免费云端桥接器】** `LockService` 互斥 + `ALLOWED_SENDERS` 授权 + 消息 ID 去重，零 API Token 将 Google Doc / Gmail 订单转纯 JSON 并锁定云端收据；通道 D 扫描原生 `.md`/Doc/Gmail 复盘归档与单调更新 `redteam_latest.md`；工作日 `08:30–09:20` 缺单与底稿超期告警 |
| `deliver_prod_report.py` | 无 | 发信时联网 | 否 | Google Drive 冷热分离目录 / 邮件 | **【投递与运维守护】** 云盘同步（根目录只留最新底稿，历史入 `archive/YYYY-MM/`）、邮件订阅、故障告警与密钥过期巡检 |
| `watchlist.py` | 只读 `var/paper_ledger.db` | `--verify` 时联网 | 否 | 终端 / `var/active_watch_pool.json` | 合并核心监控池与各账户 Excel 个人自选股，生成当日有效全量监控池 |
| `fetch_futu.py` / `fetch_fuyao.py` | 无 / 独立测试库 | 是 | 否（调试用） | 终端标准输出 | 扶摇与富途 API 鉴权检查（`--check`）及接口只读探测（`--probe`） |
| `mcp_server.py` | 严格只读 | 否 | **否（严格只读）** | 无 | 可选本地只读 MCP 服务（校验 `latest.json` SHA-256 后返回生产底稿） |
| `legacy/*` | `a_stock.db` | 视脚本 | 视脚本 | 无 | 2026-12 前早期免费爬虫与旧评级脚本归档，与生产主线物理隔离 |

---

## 三、三线实验账户与静态基准

配置定义于 [config/paper_accounts.json](config/paper_accounts.json)（个股池见 [config/watch_pool.json](config/watch_pool.json)，ETF 池见 [config/etf_pool.json](config/etf_pool.json)；初始本金 **100 万元**，合并监控池上限 **20 只**）：

| 类别 | 账户 / 基准 ID | 赛道与节奏 | 标的与交易规则 |
| :--- | :--- | :--- | :--- |
| **A 线（个股日频）** | `deyong_daily` / `liuhongjing_daily` / `xukai_daily` | 每日 `21:00` 决策，次日盘前 `09:25` 截单 | A 股 T+1、10%/20% 涨跌停、单股上限 40%、佣金万2.5（最低¥5）+ 卖出印花税万5 + 过户费万0.1 |
| **B 线（个股周频）** | `deyong_weekly` | 每周五 `21:00` 复盘，未来 1–4 周配置，5 日窗口续挂与持有止损守护 | 同 A 股税费与 T+1 规则，考察低换手趋势持仓 vs 日频波段（非空新周批次替代旧批次） |
| **C 线（ETF 周频）** | `deyong_etf_weekly` | 每周五 `21:00` 复盘，大类资产轮动，5 日窗口续挂与持有止损守护 | 8 只跨资产 ETF（沪深300/红利低波/科创50/半导体/恒生科技/纳指/黄金/30年国债），免印花税与过户费、按品种区分 T+0/T+1、单标上限 50%、强拦高溢价 QDII |
| **静态对照组** | `benchmark_equal` / `benchmark_hs300` / `benchmark_etf_balanced` | 零操作静态持有 | 个股池等权持有 / 沪深 300 / 全天候静态 ETF（50% 沪深300 + 25% 黄金 + 25% 30年国债） |

---

## 四、目录结构

```text
stock_data/
├── README.md                                # 项目总览、入口表与快速开始
├── .env.example                             # 扶摇 / 富途 / 邮件 / 云盘 / 告警密钥模板
├── fuyao_prod_sync.py                       # 【个股主入口】双源同步 + 停牌隔离门禁 + v3 底稿发布
├── etf_prod_sync.py                         # 【ETF 主入口】跨资产 ETF 同步 + QDII 溢价预警 + 底稿发布
├── paper_trade.py                           # 【模拟盘主入口】在线配置同步 + 撮合结算 + Excel 导出 + 热备
├── paper_review.py                          # 【复盘主入口】三线绩效拆解 + T+5 事后归因
├── deliver_prod_report.py                   # 【投递与告警】云盘冷热归档 + 邮件投递 + 告警 + 密钥巡检
├── watchlist.py                             # 动态监控池合并与校验 CLI
├── schema_fuyao.sql                         # var/fuyao_prod.db（14 张扶摇表 + 5 张富途隔离表）
├── schema_etf.sql                           # var/fuyao_etf.db（8 张跨资产 ETF 权威表）
├── schema_paper.sql                         # var/paper_ledger.db（10 张多账户模拟盘与公司行为账本表）
├── config/
│   ├── watch_pool.json                      # 个股核心池、宽基基准、A+H 对照与海外映射
│   ├── etf_pool.json                        # C 线 8 只跨资产 ETF 与全天候基准权重
│   └── paper_accounts.json                  # 多账户参数（100 万 / 上限 20 只）、税费规则、09:25 截单与风控红线
├── prompts/
│   ├── SKILL.md                             # A/B 线个股 Skill（prompt_version: v1.1，含 account_id 与自动投递）
│   ├── SKILL_ETF.md                         # C 线跨资产 ETF Skill（prompt_version: v1.1）
│   ├── PROMPT_模拟盘通用提示词.md             # ChatGPT / Gemini 通用多账户执行提示词（v1.1）
│   ├── weekly_review_prompt.md              # 七节红队复盘、经验台账与月度升级评估提示词
│   ├── PARTNER_GUIDE.md                     # 合作伙伴 Google Drive 在线 Excel 使用指南
│   ├── SCHEDULED_TASKS.md                   # 全员 Gemini / ChatGPT 定时任务调度口令清单
│   └── stock_analysis_{daily,weekly}_prompt.md # A/B 双轨深度研报提示词
├── deploy/
│   ├── launchd/
│   │   ├── com.stockdata.fuyao-daily.plist  # macOS launchd 工作日 19:00 定时调度
│   │   └── run_fuyao_daily.zsh              # 防重入锁 + 全链路串联 + 失败自动告警邮件
│   └── gas/
│       └── bridge_orders_to_inbox.gs        # Google Apps Script 免费云端四通道桥接器（订单 + 复盘归档 + 缺单巡检）
├── src/astock/
│   ├── sources/                             # fuyao.py / fuyao_prod.py / fuyao_etf.py / futu*.py
│   ├── paper/                               # engine.py / excel_book.py / exporter.py / profiles.py / reviewer.py / backup.py
│   └── delivery/                            # prod_delivery.py（云盘冷热归档 / 邮件 / 告警 / 密钥巡检）
├── tests/                                   # 自动化离线测试（tests/unit/ 共 282 项用例，含 GAS 纯函数测试）
├── docs/
│   ├── academy/                             # 【金融实战学院】跟着本项目学金融与量化投研（00–05）
│   ├── architecture/                        # 系统架构设计图、核心业务流程、不变量与目录规范
│   ├── operations/                          # 生产管线、模拟盘与零 API 全自动交易/复盘部署手册
│   ├── decisions/                           # 架构决策记录（ADR-0001 ~ ADR-0006）
│   ├── plans/                               # 战略规划与里程碑路线图
│   └── reviews/                             # 强模型横评与审计记录
└── legacy/                                  # 2026-12 前历史爬虫归档（与生产隔离）
```

> 本地密钥（`.env`）、数据库（`var/`、`*.db`）、日志（`logs/`）与运行产物（`reports/`）均由 `.gitignore` 严格隔离，严禁提交至 Git。

---

## 五、核心文档与金融学习入口

### 金融实战学习专栏（跟着本项目学金融）
- **[00 · 4 周学习路线图与高频金融术语词典](docs/academy/00-roadmap-and-glossary.md)**
- **[第 1 讲：A 股交易微观结构、税费与除权除息复式记账](docs/academy/01-ashare-trading-and-accounting.md)**
- **[第 2 讲：三大财报排雷与多维估值方法（含实盘个股拆解）](docs/academy/02-financials-and-valuation.md)**
- **[第 3 讲：ETF、QDII 折溢价陷阱与跨资产大类配置](docs/academy/03-etf-and-asset-allocation.md)**
- **[第 4 讲：主力资金流、筹码分布、A+H 溢价与市场情绪](docs/academy/04-capital-chips-and-sentiment.md)**
- **[第 5 讲：组合风控、绩效归因与量化/AI 交易四大防骗铁律](docs/academy/05-risk-attribution-and-quant-traps.md)**

### 工程架构、合作伙伴接入与运维手册
- **系统架构与全链路审查入口**：[系统核心架构与设计图（三层闭环业务流程 + 不变量 + 故障矩阵）](docs/architecture/system-design.md)
- **零 API 全自动闭环部署手册**：[零 API Token 全自动交易与红队复盘部署指南](docs/operations/zero-api-auto-trading-setup.md)
- **合作伙伴零基础接入教程**：[合作伙伴 10 分钟接入与 AI 提示词使用全教程（保姆级）](prompts/PARTNER_GUIDE.md)
- **模拟盘与复盘手册**：[多账户模拟盘、Excel 配置与周度复盘运维指南](docs/operations/paper-trading-and-review-guide.md)
- **数据管线手册**：[生产级双源数据管线运行与验收手册](docs/operations/fuyao-production-pipeline.md)
- **架构决策记录**：[ADR-0006：权威主源、物理隔离与自包含底稿](docs/decisions/ADR-0006-fuyao-single-source-and-llm-dossier.md)
- **强模型横评与规划**：[2026-12 强模型横评](docs/reviews/2026-12-model-benchmark/README.md) ｜ [完整文档中心索引](docs/README.md)

---

## 六、快速开始

```bash
# 1. 安装依赖并配置本地密钥（.env 绝不提交 Git）
pip install -r requirements.txt
cp .env.example .env

# 2. 检查双源 API、云盘挂载与邮件通道
python3 fuyao_prod_sync.py --check
python3 fetch_futu.py --check
python3 deliver_prod_report.py --check-config

# 3. 同步个股 v3 底稿 & C 线跨资产 ETF 底稿
python3 fuyao_prod_sync.py --pool config/watch_pool.json --out-dir reports/prod
python3 etf_prod_sync.py --pool config/etf_pool.json --db var/fuyao_etf.db --out-dir reports/etf --sync-drive

# 4. 结算多账户模拟盘、导出 5-Sheet 实时公式 Excel、本地热备与生成周度客观复盘
python3 paper_trade.py --settle
python3 paper_trade.py --backup --no-sync
python3 paper_review.py

# 5. 投递至 Google Drive（冷热分离归档）与订阅邮件 + 密钥过期巡检
python3 deliver_prod_report.py --prod-dir reports/prod
python3 deliver_prod_report.py --check-key-expiry

# 6. 运行核心模拟盘、ETF、运维与 GAS 桥接器离线回归测试
python3 -m unittest tests.unit.test_paper_trade tests.unit.test_paper_excel tests.unit.test_paper_profiles tests.unit.test_m5_ops_and_review tests.unit.test_m5_corp_action_and_suspension tests.unit.test_fuyao_etf tests.unit.test_gas_order_bridge -v
```
