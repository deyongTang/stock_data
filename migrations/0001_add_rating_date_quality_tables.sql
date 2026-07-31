-- P0-02: local quote-completeness records and rating-run audit records.
-- market_calendar is derived from local daily_quote data; it is not an
-- authoritative exchange trading calendar.
CREATE TABLE IF NOT EXISTS market_calendar (
    trade_date     TEXT PRIMARY KEY,
    quote_count    INTEGER NOT NULL,
    universe_size  INTEGER NOT NULL,
    coverage_ratio REAL    NOT NULL,
    is_complete    INTEGER NOT NULL,
    source         TEXT    NOT NULL DEFAULT 'derived_from_daily_quote',
    computed_at    TEXT    DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS rating_run (
    run_id              INTEGER PRIMARY KEY AUTOINCREMENT,
    as_of_date          TEXT NOT NULL,
    model_version       TEXT NOT NULL DEFAULT 'rule3f-v1',
    data_quality        TEXT NOT NULL,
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

CREATE TABLE IF NOT EXISTS rating_exclusion (
    run_id  INTEGER NOT NULL,
    code    TEXT    NOT NULL,
    reason  TEXT    NOT NULL,
    PRIMARY KEY (run_id, code)
);
