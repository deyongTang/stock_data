-- 多账户 A 股客观模拟盘账本表结构（独立于行情权威库 var/fuyao_prod.db）
-- 原则：行情库严格只读；本库按交易日顺序不可篡改结算，严防未来函数与跨账户污染。

CREATE TABLE IF NOT EXISTS paper_account (
    account_id             TEXT PRIMARY KEY,
    display_name           TEXT NOT NULL,
    owner                  TEXT NOT NULL,
    track                  TEXT NOT NULL,
    initial_cash           REAL NOT NULL,
    start_date             TEXT NOT NULL,
    enabled                INTEGER NOT NULL DEFAULT 1,
    cash                   REAL NOT NULL,
    max_single_weight_pct  REAL,
    watchlist_json         TEXT,
    watchlist_meta_json    TEXT,
    profile_warnings_json  TEXT,
    initial_positions_cost REAL DEFAULT 0.0,
    created_at             TEXT NOT NULL,
    updated_at             TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_position (
    account_id      TEXT NOT NULL,
    code            TEXT NOT NULL,
    name            TEXT NOT NULL,
    shares          INTEGER NOT NULL,
    sellable_shares INTEGER NOT NULL,
    avg_cost        REAL NOT NULL,
    last_buy_date   TEXT,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (account_id, code),
    FOREIGN KEY (account_id) REFERENCES paper_account(account_id)
);

CREATE TABLE IF NOT EXISTS paper_order_batch (
    batch_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id     TEXT NOT NULL,
    as_of          TEXT NOT NULL,
    track          TEXT,
    model          TEXT,
    prompt_version TEXT,
    source_file    TEXT NOT NULL,
    file_sha256    TEXT NOT NULL,
    submitted_at   TEXT,
    status         TEXT NOT NULL,
    message        TEXT,
    ingested_at    TEXT NOT NULL,
    settled_date   TEXT,
    UNIQUE (account_id, as_of),
    FOREIGN KEY (account_id) REFERENCES paper_account(account_id)
);
CREATE INDEX IF NOT EXISTS idx_paper_batch_status ON paper_order_batch(account_id, status, as_of);

CREATE TABLE IF NOT EXISTS paper_order_event (
    event_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id           INTEGER NOT NULL,
    account_id         TEXT NOT NULL,
    as_of              TEXT NOT NULL,
    exec_date          TEXT,
    code               TEXT NOT NULL,
    name               TEXT,
    action             TEXT NOT NULL,
    order_type         TEXT,
    trigger_price_low  REAL,
    trigger_price_high REAL,
    take_profit_price  REAL,
    stop_loss_price    REAL,
    target_weight_pct  REAL,
    requested_shares   INTEGER,
    status             TEXT NOT NULL,
    reason             TEXT,
    fill_price         REAL,
    fill_shares        INTEGER DEFAULT 0,
    gross_amount       REAL DEFAULT 0.0,
    commission         REAL DEFAULT 0.0,
    stamp_duty         REAL DEFAULT 0.0,
    transfer_fee       REAL DEFAULT 0.0,
    total_fee          REAL DEFAULT 0.0,
    net_cash_delta     REAL DEFAULT 0.0,
    realized_pnl       REAL DEFAULT 0.0,
    thesis             TEXT,
    created_at         TEXT NOT NULL,
    FOREIGN KEY (batch_id) REFERENCES paper_order_batch(batch_id)
);
CREATE INDEX IF NOT EXISTS idx_paper_order_event_batch ON paper_order_event(batch_id);
CREATE INDEX IF NOT EXISTS idx_paper_order_event_acct_date ON paper_order_event(account_id, as_of, exec_date);

CREATE TABLE IF NOT EXISTS paper_trade (
    trade_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id        INTEGER,
    account_id      TEXT NOT NULL,
    trade_date      TEXT NOT NULL,
    as_of           TEXT NOT NULL,
    code            TEXT NOT NULL,
    name            TEXT NOT NULL,
    side            TEXT NOT NULL,
    action          TEXT NOT NULL,
    shares          INTEGER NOT NULL,
    price           REAL NOT NULL,
    gross_amount    REAL NOT NULL,
    commission      REAL NOT NULL,
    stamp_duty      REAL NOT NULL,
    transfer_fee    REAL NOT NULL,
    total_fee       REAL NOT NULL,
    net_cash_delta  REAL NOT NULL,
    avg_cost_before REAL NOT NULL,
    avg_cost_after  REAL NOT NULL,
    realized_pnl    REAL NOT NULL,
    thesis          TEXT,
    created_at      TEXT NOT NULL,
    FOREIGN KEY (account_id) REFERENCES paper_account(account_id)
);
CREATE INDEX IF NOT EXISTS idx_paper_trade_acct_date ON paper_trade(account_id, trade_date);

CREATE TABLE IF NOT EXISTS paper_daily_nav (
    account_id         TEXT NOT NULL,
    trade_date         TEXT NOT NULL,
    cash               REAL NOT NULL,
    market_value       REAL NOT NULL,
    total_equity       REAL NOT NULL,
    nav                REAL NOT NULL,
    daily_return_pct   REAL NOT NULL,
    cum_return_pct     REAL NOT NULL,
    max_drawdown_pct   REAL NOT NULL,
    position_ratio_pct REAL NOT NULL,
    realized_pnl_cum   REAL NOT NULL,
    unrealized_pnl     REAL NOT NULL,
    total_fees_cum     REAL NOT NULL,
    trade_count_cum    INTEGER NOT NULL,
    PRIMARY KEY (account_id, trade_date),
    FOREIGN KEY (account_id) REFERENCES paper_account(account_id)
);
CREATE INDEX IF NOT EXISTS idx_paper_daily_nav_date ON paper_daily_nav(trade_date);

CREATE TABLE IF NOT EXISTS paper_benchmark_nav (
    benchmark_id     TEXT NOT NULL,
    trade_date       TEXT NOT NULL,
    display_name     TEXT NOT NULL,
    bench_type       TEXT NOT NULL,
    close_value      REAL,
    nav              REAL NOT NULL,
    daily_return_pct REAL NOT NULL,
    cum_return_pct   REAL NOT NULL,
    max_drawdown_pct REAL NOT NULL,
    PRIMARY KEY (benchmark_id, trade_date)
);
CREATE INDEX IF NOT EXISTS idx_paper_benchmark_nav_date ON paper_benchmark_nav(trade_date);

CREATE TABLE IF NOT EXISTS paper_inbox_error (
    error_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id    TEXT NOT NULL,
    source_file   TEXT NOT NULL,
    file_sha256   TEXT NOT NULL,
    error_code    TEXT NOT NULL,
    error_message TEXT NOT NULL,
    recorded_at   TEXT NOT NULL,
    UNIQUE (account_id, source_file, file_sha256)
);

CREATE TABLE IF NOT EXISTS paper_settle_run (
    run_id             INTEGER PRIMARY KEY AUTOINCREMENT,
    run_at             TEXT NOT NULL,
    target_date        TEXT,
    settled_dates_json TEXT NOT NULL,
    status             TEXT NOT NULL,
    summary_json       TEXT NOT NULL,
    message            TEXT
);

CREATE TABLE IF NOT EXISTS paper_corp_action_event (
    ca_event_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id         TEXT NOT NULL,
    ex_date            TEXT NOT NULL,
    code               TEXT NOT NULL,
    name               TEXT NOT NULL,
    shares_before      INTEGER NOT NULL,
    dividend_per_share REAL NOT NULL DEFAULT 0.0,
    per_share_bonus    REAL NOT NULL DEFAULT 0.0,
    cash_dividend_yuan REAL NOT NULL DEFAULT 0.0,
    bonus_shares       INTEGER NOT NULL DEFAULT 0,
    avg_cost_before    REAL NOT NULL,
    avg_cost_after     REAL NOT NULL,
    created_at         TEXT NOT NULL,
    UNIQUE (account_id, code, ex_date),
    FOREIGN KEY (account_id) REFERENCES paper_account(account_id)
);
