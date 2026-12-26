-- C 线中长线跨资产 ETF 独立权威库表结构（var/fuyao_etf.db）
-- 原则：与个股权威库 var/fuyao_prod.db 100% 物理隔离；所有上游空值严格保留为 NULL，严禁静默补 0。

CREATE TABLE IF NOT EXISTS etf_basic (
    code         TEXT PRIMARY KEY,
    thscode      TEXT UNIQUE NOT NULL,
    name         TEXT NOT NULL,
    asset_class  TEXT,
    t_plus       INTEGER NOT NULL DEFAULT 1,
    limit_pct    REAL NOT NULL DEFAULT 10.0,
    is_qdii      INTEGER NOT NULL DEFAULT 0,
    mgmt_name    TEXT,
    manager_name TEXT,
    estab_date   TEXT,
    fund_scale   REAL,
    unit_nav     REAL,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS etf_daily_quote (
    code          TEXT NOT NULL,
    trade_date    TEXT NOT NULL,
    open          REAL,
    close         REAL,
    high          REAL,
    low           REAL,
    volume_shares REAL,
    amount_yuan   REAL,
    change        REAL,
    pct_change    REAL,
    amplitude     REAL,
    fetched_at    TEXT NOT NULL,
    PRIMARY KEY (code, trade_date),
    FOREIGN KEY (code) REFERENCES etf_basic(code)
);
CREATE INDEX IF NOT EXISTS idx_etf_daily_quote_date ON etf_daily_quote(trade_date);

CREATE TABLE IF NOT EXISTS etf_nav_snapshot (
    code       TEXT NOT NULL,
    nav_date   TEXT NOT NULL,
    unit_nav   REAL,
    adj_nav    REAL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (code, nav_date),
    FOREIGN KEY (code) REFERENCES etf_basic(code)
);

CREATE TABLE IF NOT EXISTS etf_indicator (
    code             TEXT NOT NULL,
    trade_date       TEXT NOT NULL,
    rsi_pct          REAL,
    donchian_channel REAL,
    track_pe_5y_pct  REAL,
    fetched_at       TEXT NOT NULL,
    PRIMARY KEY (code, trade_date),
    FOREIGN KEY (code) REFERENCES etf_basic(code)
);

CREATE TABLE IF NOT EXISTS etf_performance (
    code       TEXT NOT NULL,
    as_of_date TEXT NOT NULL,
    ret_1w     REAL,
    ret_1m     REAL,
    ret_3m     REAL,
    ret_6m     REAL,
    ret_1y     REAL,
    ret_ytd    REAL,
    dd_1m      REAL,
    dd_3m      REAL,
    dd_1y      REAL,
    dd_ytd     REAL,
    dd_all     REAL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (code, as_of_date),
    FOREIGN KEY (code) REFERENCES etf_basic(code)
);

CREATE TABLE IF NOT EXISTS etf_holding (
    code            TEXT NOT NULL,
    rank            INTEGER NOT NULL,
    stock_code      TEXT,
    stock_name      TEXT,
    hold_ratio_pct  REAL,
    main_industry   TEXT,
    stock_ratio_pct REAL,
    fetched_at      TEXT NOT NULL,
    PRIMARY KEY (code, rank),
    FOREIGN KEY (code) REFERENCES etf_basic(code)
);

CREATE TABLE IF NOT EXISTS etf_dividend (
    code               TEXT NOT NULL,
    ex_date            TEXT NOT NULL,
    dividend_per_share REAL,
    fetched_at         TEXT NOT NULL,
    PRIMARY KEY (code, ex_date),
    FOREIGN KEY (code) REFERENCES etf_basic(code)
);

CREATE TABLE IF NOT EXISTS etf_sync_run (
    run_id              INTEGER PRIMARY KEY AUTOINCREMENT,
    run_at              TEXT NOT NULL,
    expected_trade_date TEXT,
    status              TEXT NOT NULL,
    scope_codes_json    TEXT NOT NULL,
    gate_passed         INTEGER NOT NULL,
    gate_report_json    TEXT NOT NULL,
    brief_sha256        TEXT,
    message             TEXT
);
