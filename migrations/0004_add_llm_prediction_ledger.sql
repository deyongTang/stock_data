-- P0-05A: LLM 评级不可变账本（纯 DDL，不回填）。
-- 五张表在数据库层禁止 UPDATE / DELETE（见文末触发器）；更正只能新增 packet/run。
-- 触发器用 RAISE(ABORT)：单条语句被拒绝，事务仍可被应用层显式回滚，不留残行。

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

-- ── 不可变触发器：禁止 UPDATE / DELETE ──────────────────────────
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
