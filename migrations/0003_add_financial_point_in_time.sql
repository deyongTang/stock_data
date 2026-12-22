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
