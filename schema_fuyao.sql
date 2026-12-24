-- 同花顺扶摇（https://fuyao.aicubes.cn）生产级洁净数据库表结构
-- 设计原则：物理隔离历史爬虫库，100% 单一权威数据源，宁缺毋滥，严禁静默补零或混源。

-- 1. 标的基础档案
CREATE TABLE IF NOT EXISTS fuyao_stock_basic (
    code          TEXT PRIMARY KEY,
    thscode       TEXT UNIQUE NOT NULL,
    name          TEXT NOT NULL,
    market        TEXT,
    industry_code TEXT,
    industry_name TEXT,
    list_date     TEXT,
    updated_at    TEXT NOT NULL
);

-- 2. 同花顺行业与概念板块归属（保留官方 board_type 分类）
CREATE TABLE IF NOT EXISTS fuyao_stock_board (
    code        TEXT NOT NULL,
    board_code  TEXT NOT NULL,
    board_name  TEXT NOT NULL,
    board_type  TEXT,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (code, board_code),
    FOREIGN KEY (code) REFERENCES fuyao_stock_basic(code)
);
CREATE INDEX IF NOT EXISTS idx_fuyao_board_code ON fuyao_stock_board(code, board_type);

-- 3. 个股日线行情（固定单一前复权口径 forward，同时保存原始股数与折算手数）
CREATE TABLE IF NOT EXISTS fuyao_daily_quote (
    code          TEXT NOT NULL,
    trade_date    TEXT NOT NULL,
    open          REAL,
    close         REAL,
    high          REAL,
    low           REAL,
    volume_shares REAL,
    volume_lots   REAL,
    amount_yuan   REAL,
    change        REAL,
    pct_change    REAL,
    amplitude     REAL,
    adjust        TEXT NOT NULL DEFAULT 'forward',
    fetched_at    TEXT NOT NULL,
    PRIMARY KEY (code, trade_date),
    FOREIGN KEY (code) REFERENCES fuyao_stock_basic(code)
);
CREATE INDEX IF NOT EXISTS idx_fuyao_quote_date ON fuyao_daily_quote(trade_date);

-- 4. 市场基准与同花顺行业指数日线行情
CREATE TABLE IF NOT EXISTS fuyao_index_quote (
    thscode     TEXT NOT NULL,
    index_name  TEXT NOT NULL,
    trade_date  TEXT NOT NULL,
    open        REAL,
    close       REAL,
    high        REAL,
    low         REAL,
    volume      REAL,
    amount_yuan REAL,
    pct_change  REAL,
    fetched_at  TEXT NOT NULL,
    PRIMARY KEY (thscode, trade_date)
);
CREATE INDEX IF NOT EXISTS idx_fuyao_index_date ON fuyao_index_quote(trade_date);

-- 5. 权威估值快照（保留全部 5 个原生估值字段，空值保持 NULL）
CREATE TABLE IF NOT EXISTS fuyao_valuation_snapshot (
    code       TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    quote_time TEXT,
    close      REAL,
    pe_ttm     REAL,
    pe_mrq     REAL,
    pb_mrq     REAL,
    ps_ttm           REAL,
    pcf_ttm          REAL,
    float_market_cap REAL,
    fetched_at       TEXT NOT NULL,
    PRIMARY KEY (code, trade_date),
    FOREIGN KEY (code) REFERENCES fuyao_stock_basic(code)
);

-- 6. 三大官方财务报表 + 官方财务指标合并视图（按报告期主键，保留真实披露日）
CREATE TABLE IF NOT EXISTS fuyao_financial_statement (
    code                 TEXT NOT NULL,
    report_date          TEXT NOT NULL,
    disclosure_date      TEXT,
    fiscal_year          INTEGER,
    fiscal_period        TEXT,
    operating_income     REAL,
    operating_costs      REAL,
    rd_expenses          REAL,
    operating_profit     REAL,
    net_profit           REAL,
    parent_net_profit    REAL,
    basic_eps            REAL,
    assets_total         REAL,
    total_current_assets REAL,
    cash                 REAL,
    accounts_receivable  REAL,
    total_debt           REAL,
    holder_equity_total  REAL,
    act_cash_flow_net    REAL,
    invest_cash_flow_net REAL,
    financing_cash_flow_net REAL,
    capex_cash           REAL,
    dividends_paid_cash  REAL,
    roe_weighted         REAL,
    roe_deduct_weighted  REAL,
    gross_margin         REAL,
    net_margin           REAL,
    debt_ratio           REAL,
    revenue_yoy          REAL,
    net_profit_yoy       REAL,
    current_ratio        REAL,
    fetched_at           TEXT NOT NULL,
    PRIMARY KEY (code, report_date),
    FOREIGN KEY (code) REFERENCES fuyao_stock_basic(code)
);

-- 7. 官方公司公告与扶摇结构化解读
CREATE TABLE IF NOT EXISTS fuyao_notice (
    seq                 TEXT PRIMARY KEY,
    code                TEXT NOT NULL,
    title               TEXT NOT NULL,
    notice_date         TEXT,
    notice_type         TEXT,
    report_period       TEXT,
    interpretation_text TEXT,
    pc_url              TEXT,
    fetched_at          TEXT NOT NULL,
    FOREIGN KEY (code) REFERENCES fuyao_stock_basic(code)
);
CREATE INDEX IF NOT EXISTS idx_fuyao_notice_code_date ON fuyao_notice(code, notice_date DESC);

-- 8. 生产同步与数据质量门禁审计日志
CREATE TABLE IF NOT EXISTS fuyao_sync_run (
    run_id              INTEGER PRIMARY KEY AUTOINCREMENT,
    run_at              TEXT NOT NULL,
    started_at          TEXT,
    finished_at         TEXT,
    duration_ms         INTEGER,
    expected_trade_date TEXT,
    status              TEXT NOT NULL,
    scope_codes_json    TEXT NOT NULL,
    gate_passed         INTEGER NOT NULL,
    gate_report_json    TEXT NOT NULL,
    brief_sha256        TEXT,
    message             TEXT
);

-- 9. 除权除息与现金分红记录（官方复权因子接口）
CREATE TABLE IF NOT EXISTS fuyao_corporate_action (
    code               TEXT NOT NULL,
    ex_date            TEXT NOT NULL,
    dividend_per_share REAL,
    per_share_bonus    REAL,
    fetched_at         TEXT NOT NULL,
    PRIMARY KEY (code, ex_date),
    FOREIGN KEY (code) REFERENCES fuyao_stock_basic(code)
);

-- 10. 市场情绪温度计（涨停统计与封板率）
CREATE TABLE IF NOT EXISTS fuyao_market_sentiment (
    trade_date            TEXT PRIMARY KEY,
    seal_rate             REAL,
    limit_up_count        INTEGER,
    open_count            INTEGER,
    touched_count         INTEGER,
    max_consecutive_board INTEGER,
    raw_json              TEXT,
    fetched_at            TEXT NOT NULL
);

-- 11. 个股盘中/盘后异动归因分析
CREATE TABLE IF NOT EXISTS fuyao_stock_anomaly (
    code             TEXT NOT NULL,
    trade_date       TEXT NOT NULL,
    tag_name         TEXT,
    analysis_content TEXT,
    keywords_json    TEXT,
    fetched_at       TEXT NOT NULL,
    PRIMARY KEY (code, trade_date),
    FOREIGN KEY (code) REFERENCES fuyao_stock_basic(code)
);

-- 12. 同花顺热股排名历史趋势
CREATE TABLE IF NOT EXISTS fuyao_hot_rank (
    code       TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    rank       INTEGER NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (code, trade_date),
    FOREIGN KEY (code) REFERENCES fuyao_stock_basic(code)
);

-- 13. 龙虎榜机构买卖明细
CREATE TABLE IF NOT EXISTS fuyao_dragon_tiger (
    code           TEXT NOT NULL,
    trade_date     TEXT NOT NULL,
    range_days     INTEGER NOT NULL,
    org_buy_value  REAL,
    org_sell_value REAL,
    org_net_value  REAL,
    org_buy_num    INTEGER,
    org_sell_num   INTEGER,
    org_net_rate   REAL,
    raw_json       TEXT,
    fetched_at     TEXT NOT NULL,
    PRIMARY KEY (code, trade_date, range_days),
    FOREIGN KEY (code) REFERENCES fuyao_stock_basic(code)
);

-- 14. 严格高相关个股资讯（标题直指本公司名称或代码，杜绝泛市场噪音）
CREATE TABLE IF NOT EXISTS fuyao_stock_news (
    url          TEXT NOT NULL,
    code         TEXT NOT NULL,
    title        TEXT NOT NULL,
    summary      TEXT,
    publish_time TEXT,
    source       TEXT,
    fetched_at   TEXT NOT NULL,
    PRIMARY KEY (code, url),
    FOREIGN KEY (code) REFERENCES fuyao_stock_basic(code)
);
CREATE INDEX IF NOT EXISTS idx_fuyao_stock_news_code_time ON fuyao_stock_news(code, publish_time DESC);

-- ============================================================================
-- 富途牛牛 OpenAPI 物理隔离增量补充表（兼容 A 股 / 港股 / 美股 / 外汇，不设外键）
-- 注意：严禁使用富途 A 股 dividend_lfy / dividend_lfy_ratio 覆盖扶摇分红数据。
-- ============================================================================

-- 15. 富途原生行情快照（含总股本/流通股本/总市值/流通市值/换手率/跨市场及汇率）
CREATE TABLE IF NOT EXISTS futu_quote_snapshot (
    symbol               TEXT NOT NULL,
    trade_date           TEXT NOT NULL,
    market               TEXT,
    name                 TEXT,
    last_price           REAL,
    prev_close_price     REAL,
    open_price           REAL,
    high_price           REAL,
    low_price            REAL,
    volume               REAL,
    turnover             REAL,
    turnover_rate        REAL,
    amplitude            REAL,
    issued_shares        REAL,
    outstanding_shares   REAL,
    total_market_val     REAL,
    circular_market_val  REAL,
    pe_ratio             REAL,
    pe_ttm_ratio         REAL,
    pb_ratio             REAL,
    close_price_5day     REAL,
    close_price_20day    REAL,
    close_price_60day    REAL,
    highest52weeks_price REAL,
    lowest52weeks_price  REAL,
    sec_status           TEXT,
    suspension           INTEGER,
    data_time_ms         INTEGER,
    raw_json             TEXT,
    fetched_at           TEXT NOT NULL,
    PRIMARY KEY (symbol, trade_date)
);

-- 16. 富途主力/分档资金流历史
CREATE TABLE IF NOT EXISTS futu_capital_flow (
    symbol           TEXT NOT NULL,
    trade_date       TEXT NOT NULL,
    in_flow          REAL,
    main_in_flow     REAL,
    super_in_flow    REAL,
    big_in_flow      REAL,
    mid_in_flow      REAL,
    sml_in_flow      REAL,
    main_deal_ratio  REAL,
    acc_main_in_flow REAL,
    fetched_at       TEXT NOT NULL,
    PRIMARY KEY (symbol, trade_date)
);

-- 17. 富途筹码分布
CREATE TABLE IF NOT EXISTS futu_chip_distribution (
    symbol           TEXT NOT NULL,
    trade_date       TEXT NOT NULL,
    current_price    REAL,
    avg_cost         REAL,
    high_avg_cost    REAL,
    low_avg_cost     REAL,
    profit_ratio     REAL,
    seventy_begin    REAL,
    seventy_end      REAL,
    ninety_begin     REAL,
    ninety_end       REAL,
    interval_overlap REAL,
    interpretation   TEXT,
    fetched_at       TEXT NOT NULL,
    PRIMARY KEY (symbol, trade_date)
);

-- 18. 富途卖方分析师一致预期
CREATE TABLE IF NOT EXISTS futu_analyst_consensus (
    symbol                 TEXT NOT NULL,
    as_of_date             TEXT NOT NULL,
    update_time_str        TEXT,
    rating                 INTEGER,
    total                  INTEGER,
    strong_buy             REAL,
    buy                    REAL,
    hold                   REAL,
    underperform           REAL,
    sell                   REAL,
    average_target         REAL,
    highest_target         REAL,
    lowest_target          REAL,
    num_of_target_analysts INTEGER,
    fetched_at             TEXT NOT NULL,
    PRIMARY KEY (symbol, as_of_date)
);

-- 19. 富途港股通南向资金与排名
CREATE TABLE IF NOT EXISTS futu_stock_connect (
    symbol            TEXT NOT NULL,
    trade_date        TEXT NOT NULL,
    latest_daily_data INTEGER,
    day_shares        REAL,
    day_amount        REAL,
    day_rank          INTEGER,
    week_shares       REAL,
    week_amount       REAL,
    week_rank         INTEGER,
    month_shares      REAL,
    month_amount      REAL,
    month_rank        INTEGER,
    quarter_shares    REAL,
    quarter_amount    REAL,
    quarter_rank      INTEGER,
    fetched_at        TEXT NOT NULL,
    PRIMARY KEY (symbol, trade_date)
);
