CREATE TABLE IF NOT EXISTS daily_quote_lineage (
    code TEXT NOT NULL, trade_date TEXT NOT NULL,
    ohlcv_source TEXT, price_adjustment TEXT, ohlcv_fetched_at TEXT,
    derived_source TEXT, previous_trade_date TEXT, derived_status TEXT, derived_fetched_at TEXT,
    amount_turnover_source TEXT, amount_turnover_fetched_at TEXT,
    PRIMARY KEY (code, trade_date),
    FOREIGN KEY (code, trade_date) REFERENCES daily_quote(code, trade_date)
);
