# 系统核心架构与设计图

- **状态**：已对齐当前生产基线（M0–M5 全量落地，2026-12-26）
- **负责人**：总工程师（Antigravity）
- **最后更新**：2026-12-26
- **关联文档**：
  - [ADR-0006：同花顺扶摇权威主源、物理隔离生产库与自包含投研底稿](../decisions/ADR-0006-fuyao-single-source-and-llm-dossier.md)
  - [多账户模拟盘、Excel 配置与周度复盘运维指南](../operations/paper-trading-and-review-guide.md)
  - [生产级双源数据管线运行与验收手册](../operations/fuyao-production-pipeline.md)
  - [实战金融与量化投研学院](../academy/00-roadmap-and-glossary.md)

---

## 一、系统总体架构与端到端业务数据闭环

本系统采用 **「确定性数据底座 + 概率性强模型推理 + 不可篡改客观账本」三层解耦架构**：
1. 本地 Python 管线 100% 确定性计算（零本地模型、零主观打分），确保三套数据库事实洁净；
2. 顶级强模型（Gemini / ChatGPT / Claude）通过标准化 Skill 读取最新底稿与账户状态，输出结构化 JSON 交易指令；
3. 本地模拟盘引擎在次一交易日盘后以真实 OHLC 行情客观撮合、审计 `09:25` 截单时间、精确结算分红送转，并在每周五产出确定性 T+5 复盘底稿，驱动系统与提示词科学迭代。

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
        ENGINE["paper_trade.py (09:25截单 / T+0与T+1 / 涨跌停 / 除权除息)"]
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

    subgraph CloudLoop["4. 零服务器冷热分离分发与强模型闭环"]
        DELIVER["deliver_prod_report.py (云盘归档 / 邮件 / 故障告警 / 密钥巡检)"]
        GDRIVE["Google Drive (根目录最新底稿 + archive/ + paper_trading/ + prompts/)"]
        LLM["Gemini Skill / ChatGPT 定时任务 (19:30 日频 / 周五 19:40 周频)"]
        INBOX["accounts/账户/orders_inbox/order_YYYYMMDD.json"]

        STK_SYNC --> DELIVER
        ETF_SYNC --> DELIVER
        ENGINE --> GDRIVE
        REVIEW --> GDRIVE
        DELIVER --> GDRIVE
        GDRIVE --> LLM --> INBOX --> ENGINE
    end
```

---

## 二、工作日 19:00 `launchd` 自动化全链路时序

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
    Sh->>Paper: 4. 审核 09:25 截单 + OHLC 撮合 + 除权除息 + 导出公式 Excel
    Sh->>Paper: 5. 执行 SQLite 在线热备至 var/backups/paper/ (留14天)
    Sh->>Rev: 6. 若为周五则生成周度复盘与 T+5 归因底稿并同步云盘
    Sh->>Del: 7. 同步个股冷热归档到云盘 + 发送订阅邮件 + 巡检密钥有效期
    alt 任意步骤非零退出
        Sh->>Del: 自动发送 [告警] 盘后量化任务异常邮件 (脱敏)
    end
```

---

## 三、三套物理隔离 SQLite 数据库模型（共 37 张表）

### 3.1 个股双源权威库 `var/fuyao_prod.db`（19 张表，见 `schema_fuyao.sql`）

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

### 3.2 跨资产 ETF 权威库 `var/fuyao_etf.db`（8 张表，见 `schema_etf.sql`）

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

### 3.3 多账户客观模拟盘账本 `var/paper_ledger.db`（10 张表，见 `schema_paper.sql`）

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

## 四、核心质量门禁与交易防作弊边界

```mermaid
flowchart LR
    subgraph DataGate["数据发布门禁 (Fail-Closed)"]
        G1["交易日对齐与基准完整"]
        G2["单股停牌隔离: 多股池允许个别停牌标注, 单股池/全池陈旧/估值超前仍强熔断"]
        G3["严禁空值补零: null 统一为 —; 富途 A 股股息字段物理禁用"]
    end

    subgraph TradeGate["模拟盘撮合红线 (严防未来函数)"]
        T1["09:25 截单审计: 盘中/盘后晚交单 A 线直接拒收, 周线顺延次日"]
        T2["真实市场摩擦: 100股整手 / T+1与T+0 / 涨跌停一字板不成交 / 税费精准计提"]
        T3["复式会计守恒: 现金分红计入现金与已实现盈亏, 送转股增股稀释均价"]
    end

    subgraph ReviewLoop["科学迭代闭环"]
        R1["T+5 事后客观检验: 区分救命止损 vs 洗盘踏空"]
        R2["(model, prompt_version) 版本切片: 用样本数据而不是感觉迭代提示词"]
    end

    DataGate --> TradeGate --> ReviewLoop
```

---

## 五、Google Drive 零服务器冷热分离目录规范

```text
GoogleDrive/.../stock_data_reports/
├── stock_analysis_report_latest.md          # 根目录唯一最新个股底稿（AI 只读此文件）
├── etf_allocation_report_latest.md          # 根目录唯一最新 ETF 底稿（C 线 AI 只读此文件）
├── watchlist.md                             # 全系统动态监控池汇总（只读）
├── archive/                                 # 历史冷归档（AI 严禁读取，防止穿越和上下文污染）
│   ├── YYYY-MM/stock_analysis_report_YYYYMMDD.md
│   └── etf/YYYY-MM/etf_allocation_report_YYYYMMDD.md
├── prompts/                                 # 全套 Skill 与通用提示词（9 份，自动同步）
└── paper_trading/
    ├── leaderboard.xlsx / .md / .csv        # 5 账户 + 3 基准实时排行榜（只读）
    ├── reviews/                             # 周度客观复盘与 T+5 归因底稿
    │   └── weekly_review_latest.md
    └── accounts/<account_id>/
        ├── <account_id>.xlsx                # 唯一向伙伴开放编辑权的文件（5-Sheet 实时公式）
        ├── portfolio_latest.md              # 供 AI 读取的极简持仓与自选快照
        └── orders_inbox/                    # AI 每日投放的结构化 JSON 订单与 TEMPLATE_ORDER.json
```

---

## 六、新旧代码物理隔离边界

2026-12 前的免费多源爬虫与旧规则评级代码已全部收拢归档至 `legacy/`，历史库 `a_stock.db` 保持只读隔离，严禁任何生产主线代码回连或混用。
