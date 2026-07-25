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

-- Initial, idempotent local-completeness backfill. The engine refreshes these
-- derived values before every new run so later quote updates are reflected.
INSERT INTO market_calendar (
    trade_date, quote_count, universe_size, coverage_ratio, is_complete, source
)
SELECT
    dates.trade_date,
    dates.quote_count,
    dates.universe_size,
    CAST(dates.quote_count AS REAL) / dates.universe_size,
    CASE WHEN CAST(dates.quote_count AS REAL) / dates.universe_size >= 0.95 THEN 1 ELSE 0 END,
    'derived_from_daily_quote'
FROM (
    SELECT
        d.trade_date,
        COUNT(*) AS quote_count,
        (
            SELECT COUNT(DISTINCT w.code)
            FROM daily_quote w
            WHERE w.trade_date BETWEEN date(d.trade_date, '-30 days') AND d.trade_date
        ) AS universe_size
    FROM daily_quote d
    GROUP BY d.trade_date
) AS dates
WHERE 1
ON CONFLICT(trade_date) DO UPDATE SET
    quote_count = excluded.quote_count,
    universe_size = excluded.universe_size,
    coverage_ratio = excluded.coverage_ratio,
    is_complete = excluded.is_complete,
    source = excluded.source,
    computed_at = datetime('now', 'localtime');

-- Pre-P0-02 ratings used stale prices whenever a same-day quote was absent.
-- A single stale row perturbs every cross-sectional percentile rank, so every
-- affected historical date is invalid; stock_rating itself remains unchanged.
INSERT INTO rating_run (
    as_of_date, model_version, data_quality, quote_count, coverage_ratio, rated_count
)
SELECT
    r.rate_date,
    'legacy-unknown',
    CASE WHEN SUM(CASE WHEN q.code IS NULL THEN 1 ELSE 0 END) > 0
         THEN 'invalid_stale_price' ELSE 'legacy_unverified' END,
    SUM(CASE WHEN q.code IS NOT NULL THEN 1 ELSE 0 END),
    CAST(SUM(CASE WHEN q.code IS NOT NULL THEN 1 ELSE 0 END) AS REAL) / COUNT(*),
    COUNT(*)
FROM stock_rating r
LEFT JOIN daily_quote q ON q.code = r.code AND q.trade_date = r.rate_date
GROUP BY r.rate_date
HAVING 1
ON CONFLICT(as_of_date, model_version) DO UPDATE SET
    data_quality = excluded.data_quality,
    quote_count = excluded.quote_count,
    coverage_ratio = excluded.coverage_ratio,
    rated_count = excluded.rated_count;
