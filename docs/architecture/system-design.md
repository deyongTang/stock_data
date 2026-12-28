# 系统核心架构与设计图

- **状态**：已对齐当前生产基线（M0–M5 + 零 API 全自动交易与红队进化闭环，2026-12-28）
- **负责人**：总工程师（Antigravity）
- **最后更新**：2026-12-28
- **关联文档**：
  - [ADR-0006：同花顺扶摇权威主源、物理隔离生产库与自包含投研底稿](../decisions/ADR-0006-fuyao-single-source-and-llm-dossier.md)
  - [多账户模拟盘、Excel 配置与周度复盘运维指南](../operations/paper-trading-and-review-guide.md)
  - [零 API Token 全自动模拟盘与红队复盘部署指南](../operations/zero-api-auto-trading-setup.md)
  - [生产级双源数据管线运行与验收手册](../operations/fuyao-production-pipeline.md)
  - [实战金融与量化投研学院](../academy/00-roadmap-and-glossary.md)

---

## 一、系统总体架构与端到端业务数据闭环

本系统采用 **「确定性数据底座 + 概率性强模型推理 + 零成本云端桥接 + 不可篡改客观账本」四层解耦架构**：
1. **本地 Python 数据与门禁层**：100% 确定性计算（零本地模型、零主观打分），确保三套物理隔离 SQLite 数据库（37 张表）事实洁净；
2. **强模型决策与红队复盘层**：Gemini「已安排」/ ChatGPT Tasks 直接读取 Google Drive 最新底稿与 `prompts/SKILL*.md` / `weekly_review_prompt.md`，输出结构化 JSON 交易指令与红队复盘报告；
3. **免费云端桥接层（Google Apps Script）**：[`deploy/gas/bridge_orders_to_inbox.gs`](../../deploy/gas/bridge_orders_to_inbox.gs) 仅做云端搬运与格式转换（不调付费 API、不撮合、不算账），打通纯文本 / Google Doc / Gmail 三路投递并锁定盘前时间戳，同时将周度复盘归档至 `paper_trading/reviews/` 并沉淀跨周经验台账；
4. **客观撮合与复盘进化层**：本地模拟盘引擎在次一交易日盘后以真实 OHLC 行情客观撮合、审计 `09:25` 截单时间、精确结算分红送转，并在每周五产出确定性 T+5 复盘底稿，驱动「周自动沉淀 → 月自动提案 → 人工拍板升级」的防过拟合进化闭环。

```mermaid
flowchart TD
    subgraph Upstream["1. 权威数据源与用户配置"]
        FUYAO["同花顺扶摇 API (A股 + ETF 唯一权威主源)"]
        FUTU["富途 OpenAPI (物理隔离增量: 股本/资金/筹码/预期/A+H/海外)"]
        XLS_IN["Google Drive 在线 Excel (各账户配置与自选股)"]
    end

    subgraph DataLayer["2. 确定性采集、质量门禁与物理隔离三库 (Python)"]
        PROF["paper_trade.py --sync-profiles (动态合并有效监控池)"]
        STK_SYNC["fuyao_prod_sync.py (个股双源 + 单股停牌隔离门禁)"]
        ETF_SYNC["etf_prod_sync.py (8只跨资产ETF + QDII折溢价门禁)"]
        DB_STK[("var/fuyao_prod.db (14扶摇表 + 5富途表)")]
        DB_ETF[("var/fuyao_etf.db (8张ETF表含分红)")]

        XLS_IN --> PROF --> STK_SYNC
        FUYAO --> STK_SYNC --> DB_STK
        FUTU -. "可选增强/异常降级不阻断" .-> STK_SYNC
        FUYAO --> ETF_SYNC --> DB_ETF
    end

    subgraph PaperLayer["3. 客观撮合账本、热备与复盘归因"]
        ENGINE["paper_trade.py (09:25截单 / 防串户 / T+0与T+1 / 周频续挂与止损 / 除权除息)"]
        DB_PAPER[("var/paper_ledger.db (10张账本表)")]
        BACKUP["backup.py (每日SQLite在线gzip热备, 留14天, 禁入云盘)"]
        REVIEW["paper_review.py (三线超额 / 卡玛 / T+5事后检验 / 提示词切片)"]

        DB_STK -->|"只读"| ENGINE
        DB_ETF -->|"只读"| ENGINE
        ENGINE --> DB_PAPER
        DB_PAPER --> BACKUP
        DB_PAPER -->|"只读"| REVIEW
        DB_STK -->|"只读"| REVIEW
        DB_ETF -->|"只读"| REVIEW
    end

    subgraph CloudLoop["4. 零服务器分发、GAS 桥接与强模型闭环"]
        DELIVER["deliver_prod_report.py (云盘归档 / 邮件 / 故障告警 / 密钥巡检)"]
        GDRIVE["Google Drive (最新底稿 + archive/ + paper_trading/ + prompts/)"]
        LLM["Gemini / ChatGPT 定时任务 (21:00 日/周单 & 周六 08:00 复盘)"]
        GAS["Google Apps Script 免费云端桥接器 (21:15 / 22:00 / 08:50)"]
        INBOX["accounts/账户/orders_inbox/order_YYYYMMDD.json + cloud_receipts.json"]
        REV_ARCH["reviews/redteam_YYYYMMDD.md + redteam_lessons_ledger.md"]
        HUMAN["人工拍板升级 SKILL.md (仅月度提案触发时)"]

        STK_SYNC --> DELIVER
        ETF_SYNC --> DELIVER
        ENGINE --> GDRIVE
        REVIEW --> GDRIVE
        DELIVER --> GDRIVE
        GDRIVE -->|"直读最新底稿/release_manifest与 prompts/SKILL*.md"| LLM
        LLM -->|"纯JSON(.json)/报告(.md)/Doc/Gmail"| GAS
        GAS -->|"通道A/B/C: 授权+互斥+转纯JSON+写收据"| INBOX
        GAS -->|"通道D: 原生md/Doc/Gmail复盘归档+单调latest"| REV_ARCH
        INBOX --> ENGINE
        REV_ARCH -->|"月末提案邮件(月内去重)"| HUMAN
        HUMAN -->|"v1.1 -> v1.2 推GitHub+覆盖Drive"| GDRIVE
    end
```

---

## 二、端到端核心业务流程（日频 / 周频 / 月度进化三层闭环）

本节描述从数据产生、AI 决策、云端投递、撮合结算到复盘进化的完整业务流程，便于外部强模型（如 GPT-6.3 Astra）逐环节审查「是否走得通、有无断档、有无作弊或状态竞争漏洞」。

### 2.1 端到端业务时序总表（Asia/Shanghai）

| 周期 | 时间 | 执行主体 | 输入 | 核心动作 | 产物 / 状态转移 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **交易日** | **19:00** | Mac `launchd` (`run_fuyao_daily.zsh`) | 扶摇/富途 API、云盘 Excel、昨日 `orders_inbox/` + `cloud_receipts.json` | ① 合并自选池 ② 同步个股 v3 与 8 只 ETF 底稿 ③ 撮合昨日指令（校验 `09:25` 截单、云端收据、`account_id`/`track`、周频续挂与持有止损；若缺已收据文件则仅暂停该户 `waiting_for_sync`）④ 除权除息结算 ⑤ 导出 5-Sheet Excel、排行榜与原子 `release_manifest.json` ⑥ SQLite 在线热备 ⑦ 周五额外生成无前视偏差的 T+5 客观复盘底稿 ⑧ 冷热分离投递云盘 + 邮件 + 密钥巡检 | `stock_analysis_report_latest.md`、`etf_allocation_report_latest.md`、`release_manifest.json`、`portfolio_latest.md`、`<aid>.xlsx`、`leaderboard.xlsx`、`weekly_review_latest.md` |
| **交易日** | **21:00** | Gemini「已安排」/ ChatGPT Tasks（`deyong_daily`） | `prompts/SKILL.md`、`stock_analysis_report_latest.md`、`accounts/deyong_daily/portfolio_latest.md` | 直读 Drive 最新规则与底稿（严禁读 `archive/`，`21:00` 避开提前 1h 预热），输出操作单、核心矛盾分析及含 `account_id` 的唯一 ```` ```json ```` 块，投递至 Drive（纯 JSON 用 `.json`、完整报告用 `.md`、Google Doc `ORDER_*`）或 Gmail（`[ORDER][deyong_daily][YYYY-MM-DD]`） | 待桥接的原始订单（纯 JSON / MD / Doc / Gmail） |
| **每周五** | **21:00** | Gemini「已安排」（`deyong_weekly` / `deyong_etf_weekly`） | 对应 `SKILL.md` / `SKILL_ETF.md` + 最新底稿 + 账户持仓 | 产出未来 1–4 周配置指令（`B_weekly` / `C_etf_weekly`，含 QDII 溢价 `≥5%` 禁买核查与 5 日限价窗口），同上自动投递 | 周频原始订单 |
| **每日** | **21:15 / 22:00 / 次日 08:50** | GAS 云端桥接器（`bridge_orders_to_inbox.gs`） | 各账户 `orders_inbox/`、根目录 `ORDER_*` / `REVIEW_*`、Gmail 未处理邮件 | `LockService` 互斥 + `ALLOWED_SENDERS` / `ALLOWED_REVIEW_SENDERS` 授权 + `PropertiesService` 消息 ID 去重：通道 A 保留纯文本并补录缺失收据；通道 B1/B2 将 Google Doc 转纯 `order_YYYYMMDD.json` 写收据并移入 `processed_gdocs/`（失败入 `failed_gdocs/`）；通道 C 逐封解析全线程邮件入箱；通道 D 扫描原生 `redteam_*.md`/Doc/Gmail 归档复盘与经验台账（单调更新 `redteam_latest.md`）；**工作日 08:30–09:20** 巡检 `dailyRequired` 账户缺单与底稿超期并每日去重告警 | `orders_inbox/order_YYYYMMDD.json` + `cloud_receipts.json`（Drive 云端时间与 SHA-256 锁定在盘前） |
| **次交易日** | **09:25** | 撮合引擎截单红线（审计门禁） | `cloud_receipts.json` `received_at` 或文件 `mtime` (`submitted_at`) | 缺失 `submitted_at` 或晚于盘前 `09:25`：A 线直接 `rejected_after_cutoff`；B/C 线自动顺延至再下一交易日 | 杜绝盘中/盘后偷看行情补单 |
| **次交易日** | **19:00** | Mac `launchd` (`paper_trade.py`) | `order_YYYYMMDD.json` + `cloud_receipts.json` + 当日真实 OHLC | 校验收据 SHA-256、`account_id`/`track`、账户自选白名单与单股上限 → 先卖/止损释放资金（周频跌停/停牌前 4 日续挂、次日开板仍按 `as_of` `ref_close` 触发止损），再按目标权重/限价买入 → 精确计提佣金/印花税/过户费 → 写入不可篡改 `paper_trade` 与 `paper_daily_nav`（停牌/缺价按最近有效收盘价并记 `stale_marks`） | 成交交割与更新后的持仓/净值/Excel/`release_manifest.json` |
| **每周六** | **08:00** | Gemini「已安排」（`weekly_review`） | `prompts/weekly_review_prompt.md`、`weekly_review_latest.md`、`leaderboard.md`、`redteam_lessons_ledger.md` | 输出七节红队诊断报告与 1–3 条标准格式经验沉淀条目；**月末最后一个周六**额外输出第六节月度版本升级评估（严禁自行修改 `SKILL.md`） | `REVIEW_YYYYMMDD` Doc 或 `[REVIEW][YYYY-MM-DD]` 邮件（升级提案追加 `[UPGRADE_PROPOSAL]`） |
| **月末（人工门槛）** | **收到提案邮件后** | 投资者（你） | `[模拟盘月度升级提案]` 邮件（仅当过去 4 周同类问题 ≥3 次时发送，按 `YYYY-MM` 去重） | 审阅证据后决定维持原版本或批准升版（如 `v1.1 → v1.2`）；批准后更新仓库 `prompts/SKILL*.md` 并同步 GitHub + Google Drive，**Gemini 定时任务因直读 Drive 无需改配置即刻无感生效** | 新版提示词基线 + 新 `(model, prompt_version)` 对照切片 |

### 2.2 三速闭环流程图（日执行 · 周复盘 · 月进化）

```mermaid
flowchart LR
    subgraph Daily["日频执行闭环 (0 人工干预)"]
        D1["19:00 Mac同步双源底稿<br/>& 结算昨日成交 & 发manifest"]
        D2["21:00 AI直读Drive<br/>决策并投递"]
        D3["21:15/22:00/08:50 GAS<br/>授权+转纯JSON+写云端收据"]
        D4["次日09:25 截单红线<br/>防未来函数"]
        D5["次日19:00 真实OHLC<br/>客观撮合记账"]
        D1 --> D2 --> D3 --> D4 --> D5 --> D1
    end

    subgraph Weekly["周频复盘与沉淀闭环 (0 人工干预)"]
        W1["周五19:00 生成无前视<br/>T+5归因底稿"]
        W2["周六08:00 红队AI<br/>诊断并提炼经验"]
        W3["GAS通道D 归档redteam_*.md<br/>单调latest+幂等追加ledger"]
        W1 --> W2 --> W3
    end

    subgraph Monthly["月度进化治理 (人工唯一决策点)"]
        M1{"4周内同类缺陷<br/>重复 >= 3 次?"}
        M2["维持 v1.1 继续观察<br/>(零打扰)"]
        M3["发[模拟盘月度升级提案]<br/>邮件附历史证据"]
        M4["你拍板 -> 升版 v1.2<br/>同步GitHub + Drive"]
        M1 -- "否" --> M2
        M1 -- "是" --> M3 --> M4
    end

    D5 --> W1
    W3 --> M1
    M4 -. "Gemini直读Drive<br/>无感升级" .-> D2
```

---

## 三、工作日 19:00 `launchd` 自动化全链路时序

[run_fuyao_daily.zsh](../../deploy/launchd/run_fuyao_daily.zsh) 由 macOS `launchd` 在每个工作日 `19:00 Asia/Shanghai` 触发，内置文件防重入锁、非交易日自动跳过、动态池失败自动回退核心池，以及任意环节异常自动触发 `[告警]` 邮件。

```mermaid
sequenceDiagram
    autonumber
    participant Cron as macOS launchd (19:00)
    participant Sh as run_fuyao_daily.zsh
    participant Prof as sync-profiles
    participant Stk as fuyao_prod_sync
    participant Etf as etf_prod_sync
    participant Paper as paper_trade + backup
    participant Rev as paper_review
    participant Del as deliver_prod_report

    Cron->>Sh: 触发执行并获取排他文件锁
    Sh->>Prof: 1. 读取云盘各账户 Excel 自选并校验新股
    Prof-->>Sh: 生成 var/active_watch_pool.json (失败则回退 core pool)
    Sh->>Stk: 2. 同步个股双源 + 停牌隔离门禁 + 原子发布 v3 底稿
    alt 动态池异常
        Sh->>Stk: 自动回退 config/watch_pool.json 重试
    end
    Sh->>Etf: 3. 同步 8 只 ETF + 分红 + 发布底稿并同步云盘
    Sh->>Paper: 4. 审核 09:25 截单 + 防串户 + OHLC 撮合 + 除权除息 + 导出公式 Excel
    Sh->>Paper: 5. 执行 SQLite 在线热备至 var/backups/paper/ (留14天)
    Sh->>Rev: 6. 若为周五则生成周度复盘与 T+5 归因底稿并同步云盘
    Sh->>Del: 7. 同步个股冷热归档到云盘 + 发送订阅邮件 + 巡检密钥有效期
    alt 任意步骤非零退出
        Sh->>Del: 自动发送 [告警] 盘后量化任务异常邮件 (脱敏)
    end
```

---

## 四、三套物理隔离 SQLite 数据库模型（共 37 张表）

### 4.1 个股双源权威库 `var/fuyao_prod.db`（19 张表，见 `schema_fuyao.sql`）

扶摇主表（14 张）与富途隔离表（5 张）严格物理分表；富途表不设外键以兼容港股、美股与外汇，且禁用富途 A 股股息字段。

```mermaid
erDiagram
    fuyao_stock_basic ||--o{ fuyao_stock_board : "板块行业"
    fuyao_stock_basic ||--o{ fuyao_daily_quote : "前复权日线(手)"
    fuyao_stock_basic ||--o{ fuyao_valuation_snapshot : "5维估值快照"
    fuyao_stock_basic ||--o{ fuyao_corporate_action : "除权除息送转"
    fuyao_stock_basic ||--o{ fuyao_financial_statement : "三大财报+指标"
    fuyao_stock_basic ||--o{ fuyao_notice : "官方公告解读"
    fuyao_stock_basic ||--o{ fuyao_stock_anomaly : "盘中异动"
    fuyao_stock_basic ||--o{ fuyao_hot_rank : "热股排名"
    fuyao_stock_basic ||--o{ fuyao_dragon_tiger : "龙虎榜机构"
    fuyao_stock_basic ||--o{ fuyao_stock_news : "高相关资讯"

    fuyao_stock_basic {
        string code PK
        string thscode
        string name
        string industry_code
    }
    fuyao_daily_quote {
        string code PK
        string trade_date PK
        float close
        float volume_lots
        string adjust
    }
    fuyao_corporate_action {
        string code PK
        string ex_date PK
        float dividend_per_share
        float per_share_bonus
    }
    fuyao_index_quote {
        string thscode PK
        string trade_date PK
        float close
        float pct_chg
    }
    fuyao_market_sentiment {
        string trade_date PK
        float seal_rate
        int limit_up_count
        int max_consecutive_board
    }
    fuyao_sync_run {
        int run_id PK
        string status
        int gate_passed
        string brief_sha256
    }
    futu_quote_snapshot {
        string symbol PK
        string trade_date PK
        float turnover_rate
        float circular_market_val
    }
    futu_capital_flow {
        string symbol PK
        string trade_date PK
        float main_in_flow
        float super_in_flow
    }
    futu_chip_distribution {
        string symbol PK
        string trade_date PK
        float avg_cost
        float profit_ratio
    }
    futu_analyst_consensus {
        string symbol PK
        string as_of_date PK
        float average_target
        int total
    }
    futu_stock_connect {
        string symbol PK
        string trade_date PK
        float day_amount
        float week_amount
    }
```

### 4.2 跨资产 ETF 权威库 `var/fuyao_etf.db`（8 张表，见 `schema_etf.sql`）

```mermaid
erDiagram
    etf_basic ||--o{ etf_daily_quote : "二级市场OHLC"
    etf_basic ||--o{ etf_nav_snapshot : "单位与复权净值"
    etf_basic ||--o{ etf_indicator : "RSI/唐奇安/PE分位"
    etf_basic ||--o{ etf_performance : "多周期收益与回撤"
    etf_basic ||--o{ etf_holding : "前十大重仓股"
    etf_basic ||--o{ etf_dividend : "ETF现金除息"

    etf_basic {
        string code PK
        string asset_class
        int t_plus
        float limit_pct
        int is_qdii
    }
    etf_daily_quote {
        string code PK
        string trade_date PK
        float close
        float amount_yuan
    }
    etf_nav_snapshot {
        string code PK
        string nav_date PK
        float unit_nav
        float adj_nav
    }
    etf_indicator {
        string code PK
        string trade_date PK
        float rsi_pct
        float donchian_channel
        float track_pe_5y_pct
    }
    etf_dividend {
        string code PK
        string ex_date PK
        float dividend_per_share
    }
    etf_sync_run {
        int run_id PK
        string status
        int gate_passed
    }
```

### 4.3 多账户客观模拟盘账本 `var/paper_ledger.db`（10 张表，见 `schema_paper.sql`）

账本对行情库严格只读，按交易日顺序不可篡改推进，支持多账户并行、三基准对照、除权除息防重记账与提示词版本归因。

```mermaid
erDiagram
    paper_account ||--o{ paper_position : "当前持仓"
    paper_account ||--o{ paper_order_batch : "每日指令批次"
    paper_order_batch ||--o{ paper_order_event : "单标执行事件"
    paper_account ||--o{ paper_trade : "不可篡改成交与分红流水"
    paper_account ||--o{ paper_daily_nav : "每日净值与回撤"
    paper_account ||--o{ paper_corp_action_event : "除权除息防重账"
    paper_account ||--o{ paper_inbox_error : "坏单拒收审计"

    paper_account {
        string account_id PK
        string track
        float initial_cash
        float cash
        float max_single_weight_pct
    }
    paper_order_batch {
        int batch_id PK
        string account_id
        string as_of
        string model
        string prompt_version
        string submitted_at
        string status
    }
    paper_trade {
        int trade_id PK
        string account_id
        string trade_date
        string side
        int shares
        float price
        float net_cash_delta
        float realized_pnl
    }
    paper_corp_action_event {
        int ca_event_id PK
        string account_id
        string code
        string ex_date
        float cash_dividend_yuan
        int bonus_shares
    }
    paper_benchmark_nav {
        string benchmark_id PK
        string trade_date PK
        float nav
        float max_drawdown_pct
    }
    paper_settle_run {
        int run_id PK
        string run_at
        string status
    }
```

---

## 五、关键设计决策、状态机不变量与客观局限（供外部模型红队审查）

### 5.1 为什么选择「09:25 锁单 + 19:00 OHLC 撮合 + 零 API 云端 GAS 桥接」？

| 方案对比维度 | 付费 LLM API + VPS | 券商 QMT / Ptrade | **当前方案（Gemini/ChatGPT 定时 + 免费 GAS + 本地 Python）** |
| :--- | :--- | :--- | :--- |
| **API / 算力成本** | 按 Token 持续付费 | 需开户资产门槛（10–50 万） | **0 额外 API 费用**（复用已有订阅额度） |
| **运维与部署复杂度** | 需维护服务器、密钥与重试 | 强依赖 Windows 挂机客户端 | **0 服务器、纯 Google 云端触发器** |
| **断网 / 夜间休眠容错** | 云端运行 | 关机即断线 | **不受 Mac 夜间休眠影响**：GAS 在云端按时落盘锁定 `09:25` 前时间戳，次日 19:00 本地照常结算 |
| **实盘可迁移性** | 需自行封装交易层 | 绑定券商私有 API | **天然解耦**：标准化 `order_YYYYMMDD.json` 契约，验证出超额后再用 ~50 行适配器转发 QMT |

### 5.2 Google Apps Script 四通道桥接与幂等契约（[`deploy/gas/bridge_orders_to_inbox.gs`](../../deploy/gas/bridge_orders_to_inbox.gs)）

1. **通道 A（纯文本直通）**：`orders_inbox/` 下已有的 `.json`/`.md`/`.txt` 原样保留，**严禁重写以保护原始 `mtime`**。
2. **通道 B1/B2（Google Doc 自动转纯 JSON）**：扫描各账户 `orders_inbox/` 内全部 Google Doc，以及 `stock_data_reports/` 根目录 / 我的云端硬盘根目录中严格匹配 `ORDER_<account_id>_YYYYMMDD*` 的 Google Doc；自动清洗 NBSP/BOM/零宽字符、按末尾优先提取校验 ```` ```json ```` 块、写出纯文本 `order_YYYYMMDD.json`，原 Doc 移至 `processed_gdocs/`（失败移至 `failed_gdocs/` 并告警），彻底消灭本地 `unsupported_gdoc` 阻塞。
3. **通道 C（Gmail 订单邮件路由）**：检索未处理订单邮件（排除 `stock_orders_processed` 标签），按 **`JSON account_id → 标题 [ORDER][<account_id>] → SENDER_TO_ACCOUNT[email]`** 优先级定位账户，校验后幂等落盘并打标防重。
4. **通道 D（复盘归档与经验台账沉淀）**：扫描 `REVIEW_YYYYMMDD*` Google Doc 与 `[REVIEW][YYYY-MM-DD]` Gmail 邮件，归档至 `paper_trading/reviews/redteam_YYYYMMDD.md` 并刷新 `redteam_latest.md`；从第四节提取经验条目**按日期章节幂等追加**至 `redteam_lessons_ledger.md`；若检测到 `【月度提案：建议升级】` 或 `[UPGRADE_PROPOSAL]`，单独发送 `[模拟盘月度升级提案]` 决策邮件，绝不自动改写交易提示词。
5. **非覆盖幂等红线**：`hasExistingOrderForDate` 同时检查文件名日期标签与文件内容 `as_of`，一旦目标 `orders_inbox/` 已存在当日有效纯文本指令，绝不覆盖也不生成第二份文件（避免触发 `conflicting_orders` 或篡改 `mtime`）。

### 5.3 模拟盘撮合状态机硬不变量（[`src/astock/paper/engine.py`](../../src/astock/paper/engine.py)）

| 不变量编号 | 约束内容 | 代码位置 / 校验机制 |
| :--- | :--- | :--- |
| **INV-1（防未来函数）** | 订单 `submitted_at` 必须 `<= 执行日 09:25`；`A_daily` 晚交直接 `rejected_after_cutoff`，`B_weekly`/`C_etf_weekly` 顺延至再下一交易日 | `_settle_account_day` 截单门禁 |
| **INV-2（周频双轨一致）** | `B_weekly` 与 `C_etf_weekly` 统一走 `_is_weekly_track`，均享有 **5 个交易日续挂窗口** | `engine.py` 批次结案与买/卖限价续挂 |
| **INV-3（周频持有止损持久化）** | 周频带 `stop_loss_price` 的 `持有不动` 在第 1–4 日未触发时保持 `pending` 持续守护止损，第 5 日自然转 `no_action` 结案 | `_settle_account_day` `hold_events` & `batch_age_map` |
| **INV-4（短周新旧批次替代）** | 节假日短周导致同日存在多个有效周批次时，仅最新 `as_of` 批次生效；旧批次立即通过 `_finalize_weekly_batch` 落态（未触发持有转 `no_action`，其余挂单转 `expired`，已成交批次标 `settled`） | `_finalize_weekly_batch` & `eligible_weekly` |
| **INV-5（半程防篡改）** | 任何已进入撮合（存在非 `pending` / 已写 `exec_date` 事件）或已有 `paper_trade` 记录的批次，即使主状态仍为 `pending`，也拒绝被新文件覆写（记 `ignored_in_progress_batch`） | `_ingest_account_inbox` |
| **INV-6（防串户拒收）** | JSON 声明的 `account_id` 必须与所在 `orders_inbox/` 目录账户及 `submit_order_file` 目标一致（旧版缺省 `account_id` 仍向后兼容），不一致记 `account_id_mismatch` 拒收；导出模板 `TEMPLATE_ORDER.json` 首键预填 `account_id` | `parse_order_document`、`_ingest_account_inbox`、`submit_order_file`、`exporter.py` |
| **INV-7（微观摩擦与会计守恒）** | A 股严格 T+1、ETF 按品种区分 T+0/T+1、科创板 200 股/其余 100 股整手、一字涨跌停不成交、停牌隔离、精确佣金/印花税/过户费（ETF 免印花税与过户费）、现金分红与送转股严格守恒 | `_price_limits`、`_lot_rules`、`_calc_buy_fees`、除权除息结算 |

### 5.4 诚实披露的 3 处客观局限与实盘演进路径

供审查者重点评估其对当前实验结论的影响程度：
1. **触价即成交（无盘口排队模拟）**：日线最低价刚好触及限价买单时，引擎判定全部成交，略微乐观。*缓解与演进*：池内均为高流动性大中盘股与主流 ETF（单笔 10–40 万冲击极小），后续可引入可配置保守滑点参数（如默认万 5）做敏感性复测。
2. **同日先卖后买资金顺序**：默认当日全部卖出与止损成交后再释放资金执行买入。极端行情下可能出现「买点先发生、卖点午后才触发」的顺序乐观偏差。
3. **单根日线内涨跌停与止损先后不可知**：日线 OHLC 无法分辨盘中先冲高还是先探底，若同一交易日高低点同时触发极端条件，按保守止损/开盘价优先级确定性处理。

> **结论边界**：上述执行误差通常在**千分之几（bps 级）**量级；而现阶段实验的核心命题是检验强模型相对沪深 300 / 等权基准 / 全天候 ETF 是否存在 **5%–20% 量级的显著超额收益**。待纸面模拟跑满样本并通过风控门禁后，再基于同一份 `order_YYYYMMDD.json` 接入 QMT / Ptrade 实盘/准实盘端验证冲击与排队误差。

### 5.5 防过拟合与人机协同进化治理

- **禁止运动员兼裁判**：`paper_review.py` 100% 确定性输出 T+5 事后归因；周六红队复盘严格读取 `weekly_review_latest.md`、`leaderboard.md` 与 `redteam_lessons_ledger.md`，且**硬性禁止直接修改 `SKILL.md` / `SKILL_ETF.md`**。
- **升级门槛**：必须满足「**经验台账跨 4 周以上 + 同一类问题重复 ≥ 3 次 + 客观 T+5 证据**」，才触发 `[模拟盘月度升级提案]` 邮件；人工拍板后递增 `prompt_version`（如 `v1.1 → v1.2`）并同步 GitHub 与 Drive，确保 `(model, prompt_version)` 切片可比。
- **零摩擦生效**：Gemini 定时任务直读 Google Drive `prompts/SKILL*.md`，人工批准升版覆盖 Drive 后，次日自动无感生效，无需手工重配定时任务。

### 5.6 故障与异常退化矩阵（Failure Mode & Recovery Matrix）

| 故障场景 | 检测机制 | 自动降级 / 隔离行为 | 恢复路径 |
| :--- | :--- | :--- | :--- |
| **Mac 19:00 离线 / 休眠** | `launchd` 未执行，次日 Drive 底稿停留在旧交易日 | GAS 在 08:50 巡检发现底稿 `ageDays > 4` 时抑制误报；已有订单仍由 Drive 时间戳锁定在盘前 | Mac 唤醒后自动或手动补跑 `run_fuyao_daily.zsh`，支持多日连续补结算 |
| **Gemini 定时任务延迟 / 漏跑** | GAS `08:50` 盘前巡检核对 `dailyRequired` 账户 | 向管理员发送 `[模拟盘订单桥接告警]` 邮件点名缺单账户；未交单则当日自然空操作不乱成交 | `09:25` 前人工/补跑投递即可纳入当日撮合 |
| **Google Doc 缺 JSON / 语法错误** | `extractOrderJsonFromText` / `validateOrderPayload` | 原 Doc 移入 `failed_gdocs/`，不污染 `orders_inbox/`，发告警邮件 | 修正后重投；不影响其余健康账户 |
| **动态自选股某只异常 / 停牌** | `sync-profiles` 校验与 `fuyao_prod_sync` 停牌隔离 | 单股停牌隔离标注不阻断其余健康标；整池异常自动回退 `config/watch_pool.json` 重试 | 异常标恢复后次日自动重新纳入 |
| **富途 OpenAPI 断连 / 限流** | `futu_enrich` 异常捕获 | 物理隔离降级，扶摇主源底稿照常发布，缺失字段显式显示 `—` | 服务恢复后次日自动补齐 |
| **跨户误投（串户）** | GAS `resolveTargetAccountId` 与 Python `account_id_mismatch` | 双端均硬拒收，记录 `paper_inbox_error` 或移入 `failed_gdocs/` | 检查任务口令中的固定 `account_id` |
| **本地账本 `paper_ledger.db` 损坏** | SQLite 读写异常 + `[告警]` 邮件 | 停跑后不覆盖云盘历史 | 从 `var/backups/paper/` 解压最近 14 天内热备，重跑 `paper_trade.py --settle` 补齐 |

---

## 六、核心质量门禁与交易防作弊边界

```mermaid
flowchart LR
    subgraph DataGate["数据发布门禁 (Fail-Closed)"]
        G1["交易日对齐与基准完整"]
        G2["单股停牌隔离: 多股池允许个别停牌标注, 单股池/全池陈旧/估值超前仍强熔断"]
        G3["严禁空值补零: null 统一为 —; 富途 A 股股息字段物理禁用"]
    end

    subgraph TradeGate["模拟盘撮合红线 (严防未来函数)"]
        T1["09:25 截单审计: 盘中/盘后晚交单 A 线直接拒收, 周线顺延次日"]
        T2["防串户与防篡改: account_id 校验 + 半程已执行批次拒覆写"]
        T3["真实摩擦与守恒: 整手 / T+1与T+0 / 一字板不成交 / 分红送转守恒"]
    end

    subgraph ReviewLoop["科学迭代闭环"]
        R1["T+5 事后客观检验: 区分救命止损 vs 洗盘踏空"]
        R2["月度提案门槛: 4周内同类缺陷>=3次 + 人工拍板升级"]
    end

    DataGate --> TradeGate --> ReviewLoop
```

---

## 七、Google Drive 零服务器冷热分离目录规范

```text
GoogleDrive/.../stock_data_reports/
├── stock_analysis_report_latest.md          # 根目录唯一最新个股底稿（AI 只读此文件）
├── etf_allocation_report_latest.md          # 根目录唯一最新 ETF 底稿（C 线 AI 只读此文件）
├── watchlist.md                             # 全系统动态监控池汇总（只读）
├── archive/                                 # 历史冷归档（AI 严禁读取，防止穿越和上下文污染）
│   ├── YYYY-MM/stock_analysis_report_YYYYMMDD.md
│   └── etf/YYYY-MM/etf_allocation_report_YYYYMMDD.md
├── prompts/                                 # 全套 Skill 与通用提示词（v1.1，Gemini 直读）
│   ├── SKILL.md                             # A/B 线个股 Skill（v1.1）
│   ├── SKILL_ETF.md                         # C 线 ETF Skill（v1.1）
│   ├── weekly_review_prompt.md              # 七节红队复盘与月度评估提示词
│   ├── PROMPT_模拟盘通用提示词.md             # 跨平台通用提示词（v1.1）
│   └── PARTNER_GUIDE.md                     # 伙伴教程（100 万 / 20 只最新口径）
└── paper_trading/
    ├── leaderboard.xlsx / .md / .csv        # 5 账户（100万初始）+ 3 基准实时排行榜（只读）
    ├── reviews/                             # 客观复盘底稿 + 红队归档 + 跨周经验台账
    │   ├── weekly_review_latest.md          # 每周五 19:00 Mac 自动更新
    │   ├── redteam_YYYYMMDD.md              # 每周六 GAS 自动归档红队周报
    │   ├── redteam_latest.md                # 最新红队周报
    │   ├── redteam_lessons_ledger.md        # 跨周幂等沉淀台账（月度升级唯一依据）
    │   ├── processed_gdocs/                 # GAS 已转存的 REVIEW_* Google Doc 归档
    │   └── failed_gdocs/                    # 解析失败隔离区
    └── accounts/<account_id>/
        ├── <account_id>.xlsx                # 唯一向伙伴开放编辑权的文件（5-Sheet 实时公式）
        ├── portfolio_latest.md              # 供 AI 读取的极简持仓与自选快照
        ├── processed_gdocs/                 # GAS 已转存的 ORDER_* Google Doc 归档
        ├── failed_gdocs/                    # 格式异常/串户 Doc 隔离区
        └── orders_inbox/                    # GAS 产出的 order_YYYYMMDD.json 与 TEMPLATE_ORDER.json
```

---

## 八、新旧代码物理隔离边界

2026-12 前的免费多源爬虫与旧规则评级代码已全部收拢归档至 `legacy/`，历史库 `a_stock.db` 保持只读隔离，严禁任何生产主线代码回连或混用。
