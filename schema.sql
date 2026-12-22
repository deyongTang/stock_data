-- A股数据库表结构
-- 类比Java：这就是你用Flyway/Liquibase管理的DDL脚本

-- 1. 股票基本信息表（类似一张"字典表"，数据量小，几千行）
CREATE TABLE IF NOT EXISTS stock_basic (
    code        TEXT PRIMARY KEY,   -- 股票代码，如 600519
    name        TEXT NOT NULL,      -- 股票名称，如 贵州茅台
    market      TEXT,               -- 上交所/深交所/北交所
    industry    TEXT,               -- 所属行业
    list_date   TEXT,               -- 上市日期 YYYY-MM-DD
    total_share REAL,               -- 总股本（股）
    float_share REAL,               -- 流通股本（股）
    update_time TEXT                -- 本条记录最后更新时间
);

-- 2. 日线行情表（数据量最大，一只股票一天一条记录）
CREATE TABLE IF NOT EXISTS daily_quote (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT NOT NULL,
    trade_date  TEXT NOT NULL,      -- 交易日 YYYY-MM-DD
    open        REAL,
    close       REAL,
    high        REAL,
    low         REAL,
    volume      REAL,               -- 成交量（手）
    amount      REAL,               -- 成交额（元）
    amplitude   REAL,               -- 振幅（%）
    pct_change  REAL,               -- 涨跌幅（%）
    change      REAL,               -- 涨跌额
    turnover    REAL,               -- 换手率（%）
    UNIQUE(code, trade_date),       -- 联合唯一约束，防止重复插入，类似JPA里@Table(uniqueConstraints=...)
    FOREIGN KEY (code) REFERENCES stock_basic(code)
);
CREATE INDEX IF NOT EXISTS idx_daily_code_date ON daily_quote(code, trade_date);
CREATE INDEX IF NOT EXISTS idx_daily_date ON daily_quote(trade_date);

-- 3. 财务指标表（按报告期，一只股票一年几条记录）
CREATE TABLE IF NOT EXISTS financial_indicator (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    code         TEXT NOT NULL,
    report_date  TEXT NOT NULL,     -- 报告期，如 2024-12-31
    revenue      REAL,              -- 营业总收入（元）
    net_profit   REAL,              -- 净利润（元）
    eps          REAL,              -- 每股收益
    roe          REAL,              -- 净资产收益率（%）
    debt_ratio   REAL,              -- 资产负债率（%）
    gross_margin REAL,              -- 毛利率（%）
    UNIQUE(code, report_date),
    FOREIGN KEY (code) REFERENCES stock_basic(code)
);
CREATE INDEX IF NOT EXISTS idx_fin_code ON financial_indicator(code);

-- 4. 数据抓取日志表（记录每次抓取的进度，方便断点续跑，类似批处理里的job_execution表）
CREATE TABLE IF NOT EXISTS fetch_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_name   TEXT NOT NULL,      -- 如 daily_quote / financial_indicator
    code        TEXT,
    status      TEXT,               -- success / failed
    message     TEXT,
    created_at  TEXT DEFAULT (datetime('now', 'localtime'))
);

-- 5. 股票评级表：规则打分的结果 + 大模型生成的点评理由
-- 一只股票每次评级跑批产生一条记录，可以按日期回看历史评级变化
CREATE TABLE IF NOT EXISTS stock_rating (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT NOT NULL,
    rate_date       TEXT NOT NULL,       -- 评级日期 YYYY-MM-DD
    value_score     REAL,                -- 价值因子得分 0-100（全市场分位数排名）
    momentum_score  REAL,                -- 动量因子得分 0-100
    quality_score   REAL,                -- 质量因子得分 0-100
    total_score     REAL,                -- 综合得分 0-100（三因子加权）
    rating          TEXT,                -- 评级档位：A强烈推荐/B推荐/C中性/D减持/F卖出
    llm_comment     TEXT,                -- 大模型生成的评级理由/风险提示（可为空，后续异步补）
    created_at      TEXT DEFAULT (datetime('now', 'localtime')),
    UNIQUE(code, rate_date)
);
CREATE INDEX IF NOT EXISTS idx_rating_date ON stock_rating(rate_date);
CREATE INDEX IF NOT EXISTS idx_rating_score ON stock_rating(rate_date, total_score);

-- 6. 个股新闻表：给大模型做"为什么"分析用的文本上下文（财务数字之外唯一的定性信息来源）
CREATE TABLE IF NOT EXISTS stock_news (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    code          TEXT NOT NULL,
    title         TEXT,
    content       TEXT,        -- 新闻正文/摘要
    publish_time  TEXT,        -- 发布时间
    source        TEXT,        -- 文章来源，如"证券时报网"
    url           TEXT UNIQUE, -- 用链接去重，同一篇新闻不会重复入库
    fetched_at    TEXT DEFAULT (datetime('now', 'localtime')),
    FOREIGN KEY (code) REFERENCES stock_basic(code)
);
CREATE INDEX IF NOT EXISTS idx_news_code ON stock_news(code, publish_time);

-- 7. 概念板块表：给大模型做同类对比/题材归因用的标签（比行业分类更细，还带官方解释理由）
CREATE TABLE IF NOT EXISTS stock_concept (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    code          TEXT NOT NULL,
    concept_code  TEXT,        -- 板块代码，如 BK0896
    concept_name  TEXT,        -- 板块名称，如"白酒"
    source        TEXT,        -- 数据来源，如"东方财富"
    reason        TEXT,        -- 官方给出的入选理由文本
    fetched_at    TEXT DEFAULT (datetime('now', 'localtime')),
    UNIQUE(code, concept_code),
    FOREIGN KEY (code) REFERENCES stock_basic(code)
);
CREATE INDEX IF NOT EXISTS idx_concept_code ON stock_concept(code);

-- 8. 资金流向表：主力/大单/中单/小单每日净流入，量价之外的第四类信号
CREATE TABLE IF NOT EXISTS capital_flow (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    code             TEXT NOT NULL,
    trade_date       TEXT NOT NULL,
    main_net_inflow  REAL,     -- 主力净流入（元）
    sm_net_inflow    REAL,     -- 小单净流入（元）
    mid_net_inflow   REAL,     -- 中单净流入（元）
    lg_net_inflow    REAL,     -- 大单净流入（元）
    max_net_inflow   REAL,     -- 超大单净流入（元）
    UNIQUE(code, trade_date),
    FOREIGN KEY (code) REFERENCES stock_basic(code)
);
CREATE INDEX IF NOT EXISTS idx_capflow_code_date ON capital_flow(code, trade_date);

-- 9. 资金流摘要备用表：当东财主力/大中小单明细不可用时，保存新浪的日级净流入，
-- 与 capital_flow 分开，避免把“总净流入”错误标为“主力净流入”。
CREATE TABLE IF NOT EXISTS capital_flow_summary (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    code                 TEXT NOT NULL,
    trade_date           TEXT NOT NULL,
    close                REAL,
    net_inflow           REAL,  -- 新浪 netamount：日级总净流入（元）
    large_order_inflow   REAL,  -- 新浪 r0_net：大单/主力口径净流入（元，源方定义）
    turnover             REAL,  -- 新浪 turnover 原始字段（单位以源方返回为准）
    source               TEXT NOT NULL,
    fetched_at           TEXT DEFAULT (datetime('now', 'localtime')),
    UNIQUE(code, trade_date, source),
    FOREIGN KEY (code) REFERENCES stock_basic(code)
);
CREATE INDEX IF NOT EXISTS idx_capflow_summary_code_date ON capital_flow_summary(code, trade_date);

-- 10. 市场估值快照：重点池用腾讯批量行情保存的日级估值与市值，
-- 避免把短时行情字段丢掉，也避免把 PE/PB 塞进静态 stock_basic 表。
CREATE TABLE IF NOT EXISTS market_snapshot (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    code              TEXT NOT NULL,
    trade_date        TEXT NOT NULL,
    quote_time        TEXT,
    close             REAL,
    pe_ttm            REAL,
    pb                REAL,
    total_market_cap  REAL,  -- 元
    float_market_cap  REAL,  -- 元
    turnover          REAL,  -- %
    source            TEXT NOT NULL,
    fetched_at        TEXT DEFAULT (datetime('now', 'localtime')),
    UNIQUE(code, trade_date, source),
    FOREIGN KEY (code) REFERENCES stock_basic(code)
);
CREATE INDEX IF NOT EXISTS idx_market_snapshot_code_date ON market_snapshot(code, trade_date);

-- 11. 评级事后收益表：记录每条历史评级在 N 个交易日后的实际收益，
-- 用于评估评级策略的有效性并驱动因子权重优化（反馈闭环）。
-- return_Nd 为 NULL 说明该评级日期距今不足 N 个交易日，尚未到期。
CREATE TABLE IF NOT EXISTS rating_performance (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    code             TEXT NOT NULL,
    rate_date        TEXT NOT NULL,       -- 评级日期，对应 stock_rating.rate_date
    rating           TEXT,               -- A/B/C/D/F
    total_score      REAL,
    value_score      REAL,
    momentum_score   REAL,
    quality_score    REAL,
    close_on_rate    REAL,               -- 评级当日收盘价（基准价）
    return_5d        REAL,               -- 5 个交易日后收益率 (%)
    return_10d       REAL,               -- 10 个交易日后收益率 (%)
    return_20d       REAL,               -- 20 个交易日后收益率 (%)
    return_60d       REAL,               -- 60 个交易日后收益率 (%)
    computed_at      TEXT DEFAULT (datetime('now', 'localtime')),
    UNIQUE(code, rate_date),
    FOREIGN KEY (code) REFERENCES stock_basic(code)
);
CREATE INDEX IF NOT EXISTS idx_rperf_date   ON rating_performance(rate_date);
CREATE INDEX IF NOT EXISTS idx_rperf_rating ON rating_performance(rate_date, rating);

-- 12. 本地行情完整度日历：由 daily_quote 派生，不是权威交易日历。
CREATE TABLE IF NOT EXISTS market_calendar (
    trade_date     TEXT PRIMARY KEY,   -- YYYY-MM-DD
    quote_count    INTEGER NOT NULL,   -- 该日 daily_quote 实际条数
    universe_size  INTEGER NOT NULL,   -- 过去 30 个自然日内出现过行情的不同股票数
    coverage_ratio REAL    NOT NULL,   -- quote_count / universe_size
    is_complete    INTEGER NOT NULL,   -- 本地行情覆盖率达到门槛则为 1
    source         TEXT    NOT NULL DEFAULT 'derived_from_daily_quote',
    computed_at    TEXT    DEFAULT (datetime('now', 'localtime'))
);

-- 13. 评级跑批的时间截面与数据质量登记。
CREATE TABLE IF NOT EXISTS rating_run (
    run_id              INTEGER PRIMARY KEY AUTOINCREMENT,
    as_of_date          TEXT NOT NULL,
    model_version       TEXT NOT NULL DEFAULT 'rule3f-v1',
    data_quality        TEXT NOT NULL,   -- verified / legacy_unverified / invalid_stale_price
    momentum_base_date  TEXT,
    universe_size       INTEGER,
    quote_count         INTEGER,
    coverage_ratio      REAL,
    gate_threshold      REAL,
    rated_count         INTEGER NOT NULL,
    excluded_count      INTEGER,
    code_version        TEXT,
    config_json         TEXT,
    created_at          TEXT DEFAULT (datetime('now', 'localtime')),
    UNIQUE(as_of_date, model_version)
);

-- 14. 本次跑批因价格缺失而未参与评级的股票。
CREATE TABLE IF NOT EXISTS rating_exclusion (
    run_id  INTEGER NOT NULL,
    code    TEXT    NOT NULL,
    reason  TEXT    NOT NULL,   -- no_quote_on_as_of / no_momentum_base_quote
    PRIMARY KEY (run_id, code)
);

-- 15. 日线字段组血缘；缺行表示历史来源未知，绝不反推。
CREATE TABLE IF NOT EXISTS daily_quote_lineage (
    code TEXT NOT NULL, trade_date TEXT NOT NULL,
    ohlcv_source TEXT, price_adjustment TEXT, ohlcv_fetched_at TEXT,
    derived_source TEXT, previous_trade_date TEXT, derived_status TEXT, derived_fetched_at TEXT,
    amount_turnover_source TEXT, amount_turnover_fetched_at TEXT,
    PRIMARY KEY (code, trade_date),
    FOREIGN KEY (code, trade_date) REFERENCES daily_quote(code, trade_date)
);

-- 16. 财务报告披露日期；披露事实可先于本地指标到达。
CREATE TABLE IF NOT EXISTS financial_disclosure (
    code TEXT NOT NULL,
    report_date TEXT NOT NULL,
    disclosure_date TEXT,
    date_quality TEXT NOT NULL CHECK (date_quality IN ('actual', 'estimated_deadline', 'unresolved')),
    date_source TEXT NOT NULL,
    source_detail TEXT,
    observed_at TEXT NOT NULL,
    PRIMARY KEY (code, report_date),
    FOREIGN KEY (code) REFERENCES stock_basic(code),
    CHECK (
        (date_quality = 'unresolved' AND disclosure_date IS NULL)
        OR (date_quality IN ('actual', 'estimated_deadline') AND disclosure_date IS NOT NULL)
    )
);

-- 17. 不可变财务观察；相同报告期的重述值追加版本而不是覆盖。
CREATE TABLE IF NOT EXISTS financial_observation (
    observation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL,
    report_date TEXT NOT NULL,
    revenue REAL,
    net_profit REAL,
    eps REAL,
    roe REAL,
    debt_ratio REAL,
    gross_margin REAL,
    disclosure_date TEXT NOT NULL,
    date_quality TEXT NOT NULL CHECK (date_quality IN ('actual', 'estimated_deadline')),
    date_source TEXT NOT NULL,
    data_source TEXT NOT NULL,
    value_hash TEXT NOT NULL,
    first_observed_at TEXT NOT NULL,
    last_observed_at TEXT NOT NULL,
    UNIQUE (code, report_date, disclosure_date, date_quality, data_source, value_hash),
    FOREIGN KEY (code) REFERENCES stock_basic(code)
);
CREATE INDEX IF NOT EXISTS idx_finobs_selection
    ON financial_observation(code, report_date, first_observed_at);

-- 18. 每条新评级实际使用的财务观察；无可用观察也必须显式登记。
CREATE TABLE IF NOT EXISTS rating_financial_input (
    run_id INTEGER NOT NULL,
    code TEXT NOT NULL,
    observation_id INTEGER,
    selection_status TEXT NOT NULL CHECK (
        selection_status IN ('selected_actual', 'selected_estimated', 'no_eligible_observation')
    ),
    PRIMARY KEY (run_id, code),
    FOREIGN KEY (run_id) REFERENCES rating_run(run_id),
    FOREIGN KEY (observation_id) REFERENCES financial_observation(observation_id),
    CHECK (
        (selection_status = 'no_eligible_observation' AND observation_id IS NULL)
        OR (selection_status IN ('selected_actual', 'selected_estimated') AND observation_id IS NOT NULL)
    )
);

-- 19. LLM 评级不可变账本（P0-05A）。五张表数据库层禁止 UPDATE/DELETE（见触发器），
-- 更正只能新增 packet/run；同库/截面/schema 的 canonical JSON 哈希可复现。
CREATE TABLE IF NOT EXISTS llm_evidence_packet (
    packet_id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL,
    evidence_as_of TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    canonical_json TEXT NOT NULL,
    canonical_hash TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    UNIQUE (code, evidence_as_of, schema_version, canonical_hash),
    FOREIGN KEY (code) REFERENCES stock_basic(code)
);
CREATE INDEX IF NOT EXISTS idx_llm_packet_code_date ON llm_evidence_packet(code, evidence_as_of);

CREATE TABLE IF NOT EXISTS llm_analysis_run (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_key TEXT NOT NULL,
    agent_name TEXT NOT NULL CHECK (agent_name IN ('claude_code', 'codex')),
    provider TEXT NOT NULL,
    model_name TEXT NOT NULL,
    model_version TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    evidence_as_of TEXT NOT NULL,
    generated_at TEXT NOT NULL,
    imported_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    scope_codes_json TEXT NOT NULL,
    raw_payload_json TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    UNIQUE (run_key)
);
CREATE INDEX IF NOT EXISTS idx_llm_run_agent ON llm_analysis_run(agent_name, evidence_as_of);

CREATE TABLE IF NOT EXISTS llm_stock_analysis (
    analysis_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    packet_id INTEGER NOT NULL,
    code TEXT NOT NULL,
    overall_direction TEXT NOT NULL CHECK (overall_direction IN ('long', 'watch', 'avoid')),
    thesis TEXT NOT NULL,
    bear_case TEXT NOT NULL,
    catalysts_json TEXT,
    risks_json TEXT,
    entry_condition TEXT,
    invalidation_condition TEXT,
    exit_condition TEXT,
    max_position_pct REAL NOT NULL CHECK (max_position_pct >= 0 AND max_position_pct <= 100),
    raw_analysis_json TEXT NOT NULL,
    analysis_hash TEXT NOT NULL,
    UNIQUE (run_id, code),
    FOREIGN KEY (run_id) REFERENCES llm_analysis_run(run_id),
    FOREIGN KEY (packet_id) REFERENCES llm_evidence_packet(packet_id),
    FOREIGN KEY (code) REFERENCES stock_basic(code)
);
CREATE INDEX IF NOT EXISTS idx_llm_analysis_code ON llm_stock_analysis(code);
CREATE INDEX IF NOT EXISTS idx_llm_analysis_packet ON llm_stock_analysis(packet_id);

CREATE TABLE IF NOT EXISTS llm_horizon_forecast (
    analysis_id INTEGER NOT NULL,
    horizon_days INTEGER NOT NULL CHECK (horizon_days IN (5, 20, 60)),
    direction TEXT NOT NULL CHECK (direction IN ('up', 'flat', 'down')),
    expected_return_low_pct REAL NOT NULL,
    expected_return_high_pct REAL NOT NULL,
    confidence REAL NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
    CHECK (expected_return_low_pct <= expected_return_high_pct),
    PRIMARY KEY (analysis_id, horizon_days),
    FOREIGN KEY (analysis_id) REFERENCES llm_stock_analysis(analysis_id)
);

CREATE TABLE IF NOT EXISTS llm_evidence_reference (
    reference_id INTEGER PRIMARY KEY AUTOINCREMENT,
    analysis_id INTEGER NOT NULL,
    reference_order INTEGER NOT NULL,
    evidence_id TEXT NOT NULL,
    claim TEXT,
    UNIQUE (analysis_id, reference_order),
    FOREIGN KEY (analysis_id) REFERENCES llm_stock_analysis(analysis_id)
);
CREATE INDEX IF NOT EXISTS idx_llm_ref_evidence ON llm_evidence_reference(evidence_id);

CREATE TRIGGER IF NOT EXISTS trg_llm_evidence_packet_no_update
BEFORE UPDATE ON llm_evidence_packet
BEGIN SELECT RAISE(ABORT, 'llm_evidence_packet 不可变：禁止 UPDATE'); END;
CREATE TRIGGER IF NOT EXISTS trg_llm_evidence_packet_no_delete
BEFORE DELETE ON llm_evidence_packet
BEGIN SELECT RAISE(ABORT, 'llm_evidence_packet 不可变：禁止 DELETE'); END;

CREATE TRIGGER IF NOT EXISTS trg_llm_analysis_run_no_update
BEFORE UPDATE ON llm_analysis_run
BEGIN SELECT RAISE(ABORT, 'llm_analysis_run 不可变：禁止 UPDATE'); END;
CREATE TRIGGER IF NOT EXISTS trg_llm_analysis_run_no_delete
BEFORE DELETE ON llm_analysis_run
BEGIN SELECT RAISE(ABORT, 'llm_analysis_run 不可变：禁止 DELETE'); END;

CREATE TRIGGER IF NOT EXISTS trg_llm_stock_analysis_no_update
BEFORE UPDATE ON llm_stock_analysis
BEGIN SELECT RAISE(ABORT, 'llm_stock_analysis 不可变：禁止 UPDATE'); END;
CREATE TRIGGER IF NOT EXISTS trg_llm_stock_analysis_no_delete
BEFORE DELETE ON llm_stock_analysis
BEGIN SELECT RAISE(ABORT, 'llm_stock_analysis 不可变：禁止 DELETE'); END;

CREATE TRIGGER IF NOT EXISTS trg_llm_horizon_forecast_no_update
BEFORE UPDATE ON llm_horizon_forecast
BEGIN SELECT RAISE(ABORT, 'llm_horizon_forecast 不可变：禁止 UPDATE'); END;
CREATE TRIGGER IF NOT EXISTS trg_llm_horizon_forecast_no_delete
BEFORE DELETE ON llm_horizon_forecast
BEGIN SELECT RAISE(ABORT, 'llm_horizon_forecast 不可变：禁止 DELETE'); END;

CREATE TRIGGER IF NOT EXISTS trg_llm_evidence_reference_no_update
BEFORE UPDATE ON llm_evidence_reference
BEGIN SELECT RAISE(ABORT, 'llm_evidence_reference 不可变：禁止 UPDATE'); END;
CREATE TRIGGER IF NOT EXISTS trg_llm_evidence_reference_no_delete
BEFORE DELETE ON llm_evidence_reference
BEGIN SELECT RAISE(ABORT, 'llm_evidence_reference 不可变：禁止 DELETE'); END;
