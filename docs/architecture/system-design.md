# 系统核心架构与设计图

- **状态**：已对齐当前生产基线（2026-12-22）
- **负责人**：总工程师（Antigravity）
- **最后更新**：2026-12-22
- **关联文档**：
  - [ADR-0006：同花顺扶摇单一权威源、物理隔离生产库与自包含投研底稿](../decisions/ADR-0006-fuyao-single-source-and-llm-dossier.md)
  - [2026-12-22 战略讨论纪要与双线对照实验规划](../plans/llm-advisor-roadmap-2026-12.md)
  - [同花顺扶摇生产级管线运行与验收手册](../operations/fuyao-production-pipeline.md)

---

## 一、系统总体架构与端到端数据闭环

本系统采用 **「确定性数据底座 + 概率性强模型推理」严格解耦** 的分层架构：本地管线 100% 由确定性 Python 实现（零模型调用、零主观评分），保证事实准确与零脏数据；强模型专注于综合推理、红队排雷与联网补充宏观/产业变量。

```mermaid
flowchart TD
    subgraph Upstream["1. 单一权威数据源"]
        FUYAO["同花顺扶摇官方金融 API (fuyao.aicubes.cn)"]
        ENV["本地密钥 .env (HITHINK_FINANCE_API_KEY)"]
        ENV -->|"X-api-key 鉴权"| FUYAO
    end

    subgraph Pipeline["2. 本地确定性同步与门禁层 (Python)"]
        SCHED["macOS launchd 定时调度 (工作日 19:00)"]
        CFG["监控池配置 config/watch_pool.json"]
        SYNC["fuyao_prod_sync.py + fuyao_prod.py"]
        DB[("物理隔离生产库 var/fuyao_prod.db (14张表)")]
        GATE{"Fail-Closed 质量门禁 validate_prod_snapshot"}
        ABORT["熔断拦截 (非零退出, 绝不覆盖既有报告)"]

        SCHED --> SYNC
        CFG --> SYNC
        FUYAO -->|"统一前复权 / 三大财报 / 公告解读 / 情绪 / 高相关资讯"| SYNC
        SYNC --> DB
        DB --> GATE
        GATE -->|"校验失败"| ABORT
    end

    subgraph Delivery["3. 标准化交付物与跨端同步"]
        MD["reports/prod/stock_analysis_report_YYYYMMDD.md"]
        JSON["reports/prod/stock_analysis_report_YYYYMMDD.json"]
        CLOUD["本地云盘同步目录 (Google Drive / OneDrive)"]
        GATE -->|"校验通过 (原子发布 + SHA-256)"| MD
        GATE -->|"校验通过 (原子发布 + SHA-256)"| JSON
        MD --> CLOUD
    end

    subgraph Reasoning["4. 强模型交易顾问层 (跨平台)"]
        PROMPT["精简硬边界提示词 prompts/stock_analysis_prompt.md"]
        WEB["联网补充 (宏观政策 / 行业现货价 / 海外映射)"]
        LLM["顶级强模型 (Gemini / ChatGPT / Claude)"]
        HUMAN["投资者决策与客观成绩单复盘"]

        CLOUD --> LLM
        PROMPT --> LLM
        WEB --> LLM
        LLM -->|"核心矛盾 / 反方风险 / 清晰倾向与证伪红线"| HUMAN
    end
```

---

## 二、每日盘后同步与 Fail-Closed 质量门禁时序

每次运行严格执行「拉数落库 → 强校验门禁 → 原子发布」三段式事务，确保任何上游限流、交易日错位或关键字段缺失都不会污染最终输出文件。

```mermaid
sequenceDiagram
    autonumber
    participant Launchd as macOS launchd (19:00)
    participant CLI as fuyao_prod_sync.py
    participant API as 同花顺扶摇 API
    participant DB as var/fuyao_prod.db
    participant Gate as validate_prod_snapshot
    participant FS as reports/prod/

    Launchd->>CLI: 触发执行 (含文件防重入锁)
    CLI->>API: 1. 拉取基础档案与同花顺行业映射
    CLI->>API: 2. 拉取 400日统一 forward 前复权日线 (个股 + 宽基 + 行业指数)
    CLI->>API: 3. 拉取 5维估值快照 + 除息分红 + 近8期三大财报与指标
    CLI->>API: 4. 拉取官方公告与结构化解读 + 情绪/异动/热榜/龙虎榜 + 资讯
    Note over CLI,API: rate_limited 自动退避重试; daily_limited 立即停止; null 严禁补零
    CLI->>DB: 写入 14 张纯扶摇生产表 (成交量统一换算为手)

    CLI->>Gate: 执行强校验门禁
    Note over Gate: 校验最新交易日对齐 / 前复权连续性 / 估值与财报非空 / 基准完整

    alt 门禁通过 (gate=PASS)
        Gate->>FS: 写入临时文件并原子替换 stock_analysis_report_YYYYMMDD.md & .json
        Gate->>DB: 记录 fuyao_sync_run 审计日志 (含 SHA-256 与实际文件名)
    else 门禁失败 (gate=FAIL)
        Gate->>DB: 记录失败原因至 fuyao_sync_run
        Gate-->>CLI: 返回非零退出码 (字节级保留既有报告, 绝不输出脏数据)
    end
```

---

## 三、物理隔离生产库核心数据模型（14 张表 ER 图）

`var/fuyao_prod.db` 定义于 [schema_fuyao.sql](../../schema_fuyao.sql)，以 `fuyao_stock_basic` 为核心主实体，与历史混杂爬虫库 `a_stock.db` 完全物理隔离。

```mermaid
erDiagram
    fuyao_stock_basic ||--o{ fuyao_stock_board : "板块与行业映射"
    fuyao_stock_basic ||--o{ fuyao_daily_quote : "前复权日线(手)"
    fuyao_stock_basic ||--o{ fuyao_valuation_snapshot : "5维估值快照"
    fuyao_stock_basic ||--o{ fuyao_corporate_action : "除息分红事件"
    fuyao_stock_basic ||--o{ fuyao_financial_statement : "三大财报与指标"
    fuyao_stock_basic ||--o{ fuyao_notice : "官方公告与解读"
    fuyao_stock_basic ||--o{ fuyao_stock_anomaly : "当日异动"
    fuyao_stock_basic ||--o{ fuyao_hot_rank : "热股排名走势"
    fuyao_stock_basic ||--o{ fuyao_dragon_tiger : "龙虎榜机构"
    fuyao_stock_basic ||--o{ fuyao_stock_news : "高相关个股资讯"

    fuyao_stock_basic {
        string code PK
        string thscode
        string name
        string list_date
        string industry_index_code
    }

    fuyao_daily_quote {
        string code PK
        string trade_date PK
        string adjust_type
        float close
        float pct_chg
        float volume_lots
        float amount
    }

    fuyao_valuation_snapshot {
        string code PK
        string trade_date PK
        float pe_ttm
        float pe_mrq
        float pb_mrq
        float ps_ttm
        float pcf_ttm
    }

    fuyao_financial_statement {
        string code PK
        string report_date PK
        string disclose_date
        float revenue
        float revenue_yoy
        float net_profit
        float net_profit_yoy
        float gross_margin
        float roe
        float operating_cashflow
        float capex
        float debt_ratio
    }

    fuyao_notice {
        string code PK
        string seq PK
        string pub_date
        string classify
        string title
        text interpretation
    }

    fuyao_index_quote {
        string thscode PK
        string trade_date PK
        string index_name
        float close
        float pct_chg
    }

    fuyao_market_sentiment {
        string trade_date PK
        int limit_up_count
        int broken_count
        float seal_rate
        int max_continuous_boards
    }

    fuyao_sync_run {
        int id PK
        string started_at
        string status
        string latest_trade_date
        string brief_sha256
        text message
    }
```

---

## 四、双线科学对照实验与四步排错闭环设计

为客观验证「强模型辅助交易」是否具备真实正收益，系统规划以同一权威数据源与强模型开展 **实验组 A（个股）vs 实验组 B（ETF 中长线）vs 静态基准** 的 3 个月对照实验，并用客观成绩单驱动排错或止损决策。

```mermaid
flowchart LR
    SOURCE["同花顺扶摇 API (统一数据源)"]

    subgraph ExpA["实验组 A: 个股线 (已落地)"]
        A1["config/watch_pool.json"]
        A2["交易日日更底稿 stock_analysis_report_YYYYMMDD.md"]
        A1 --> A2
    end

    subgraph ExpB["实验组 B: ETF 中长线配置线 (规划中)"]
        B1["config/etf_pool.json (7-8只攻守ETF)"]
        B2["每周五盘后配置报告 etf_allocation_report_YYYYMMDD.md"]
        B1 --> B2
    end

    subgraph Bench["共同静态基准"]
        C1["沪深300 静态持有"]
        C2["股债与黄金 静态平衡组合"]
    end

    SOURCE --> A1
    SOURCE -->|"/api/fund/* 原生接口"| B1

    LEDGER["不可篡改客观成绩单 (1-3个月真实收益 / 最大回撤 / 相对基准超额)"]
    A2 -->|"强模型建议"| LEDGER
    B2 -->|"强模型配置建议"| LEDGER
    C1 --> LEDGER
    C2 --> LEDGER

    DECIDE{"是否跑赢基准且回撤可控?"}
    LEDGER --> DECIDE
    DECIDE -->|"是"| SCALE["保留胜出路线, 评估放大或商业化门槛"]
    DECIDE -->|"否"| DEBUG["四步归因排查: 1.数据盲区 -> 2.换强模型 -> 3.资产匹配度 -> 4.进出节奏"]
    DEBUG -->|"仍不达标"| STOP["理性止损: 定位为纯排雷与投研效率工具"]
```

---

## 五、新旧架构与目录物理隔离边界

仓库已将 2026-12 前的免费多源爬虫与旧 Codex 评级代码收拢归档至 `legacy/`，确保外部审查者与后续维护者一眼识别唯一生产主线。

```mermaid
flowchart TB
    subgraph Active["当前生产主线 (Active Production)"]
        E1["fuyao_prod_sync.py (核心 CLI 入口)"]
        E2["fetch_fuyao.py (连通性检查)"]
        E3["schema_fuyao.sql (14张纯扶摇表)"]
        E4["src/astock/sources/fuyao*.py"]
        E5["config/watch_pool.json + prompts/stock_analysis_prompt.md"]
        E6["deploy/launchd/com.stockdata.fuyao-daily.plist"]
    end

    subgraph Runtime["本地运行态 (.gitignore 严格隔离, 绝不入库)"]
        R1[".env (扶摇 API Key)"]
        R2["var/fuyao_prod.db"]
        R3["reports/prod/stock_analysis_report_YYYYMMDD.{md,json}"]
        R4["logs/"]
    end

    subgraph Archived["历史归档层 (Read-Only Archive)"]
        L1["legacy/ (早期免费多源爬虫与旧评级脚本)"]
        L2["a_stock.db (历史混杂只读归档库, 已隔离)"]
    end

    Active --> Runtime
    Active -. "完全物理隔离, 严禁混用" .- Archived
```
