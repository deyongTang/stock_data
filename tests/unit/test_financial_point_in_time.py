import contextlib
import hashlib
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "legacy"))

import backfill_financial_observations as backfill
import fetch_financial
import fetch_financial_disclosure
from astock.financial.disclosures import apply_disclosure_frame
from astock.financial.observations import (
    estimate_disclosure_date,
    observe_financial_values,
    upsert_disclosure,
    value_hash,
)
from astock.rating import engine, persistence


@contextlib.contextmanager
def db_context(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


class FinancialPointInTimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "financial.db"
        with db_context(self.db) as conn:
            conn.executescript((ROOT / "schema.sql").read_text(encoding="utf-8"))
            conn.execute("INSERT INTO stock_basic(code,name) VALUES ('000001','测试银行')")

    def tearDown(self):
        self.temp.cleanup()

    def test_deadlines_and_value_hash_are_deterministic(self):
        self.assertEqual(estimate_disclosure_date("2026-03-31"), "2026-04-30")
        self.assertEqual(estimate_disclosure_date("2026-06-30"), "2026-08-31")
        self.assertEqual(estimate_disclosure_date("2026-09-30"), "2026-10-31")
        self.assertEqual(estimate_disclosure_date("2026-12-31"), "2027-04-30")
        self.assertIsNone(estimate_disclosure_date("2026-05-31"))
        hashes = {
            value_hash({"eps": value, "roe": pd.NA})
            for value in (1, 1.0, "1")
        }
        self.assertEqual(len(hashes), 1)

    def test_actual_disclosure_is_not_downgraded(self):
        with db_context(self.db) as conn:
            upsert_disclosure(
                conn, code="000001", report_date="2025-12-31",
                disclosure_date="2026-03-20", date_quality="actual",
                date_source="cninfo", observed_at="2026-03-21 12:00:00",
            )
            upsert_disclosure(
                conn, code="000001", report_date="2025-12-31",
                disclosure_date="2026-04-30", date_quality="estimated_deadline",
                date_source="deadline", observed_at="2026-03-22 12:00:00",
            )
            row = conn.execute("SELECT * FROM financial_disclosure").fetchone()
        self.assertEqual((row["disclosure_date"], row["date_quality"], row["date_source"]),
                         ("2026-03-20", "actual", "cninfo"))

    def test_observations_are_idempotent_and_append_restatements(self):
        with db_context(self.db) as conn:
            first = observe_financial_values(
                conn, code="000001", report_date="2025-12-31",
                values={"eps": 1, "roe": 10}, data_source="sina",
                observed_at="2026-05-01 12:00:00",
            )
            same = observe_financial_values(
                conn, code="000001", report_date="2025-12-31",
                values={"eps": "1.0", "roe": 10.0}, data_source="sina",
                observed_at="2026-05-02 12:00:00",
            )
            changed = observe_financial_values(
                conn, code="000001", report_date="2025-12-31",
                values={"eps": 1.1, "roe": 10}, data_source="sina",
                observed_at="2026-05-03 12:00:00",
            )
            rows = conn.execute(
                "SELECT observation_id,first_observed_at,last_observed_at FROM financial_observation ORDER BY observation_id"
            ).fetchall()
        self.assertEqual(first, same)
        self.assertNotEqual(first, changed)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["first_observed_at"], "2026-05-01 12:00:00")
        self.assertEqual(rows[0]["last_observed_at"], "2026-05-02 12:00:00")

    def test_disclosure_can_arrive_before_indicator(self):
        frame = pd.DataFrame([{
            "股票代码": "000001", "首次预约": "2026-04-01", "初次变更": None,
            "二次变更": None, "三次变更": None, "实际披露": "2026-04-20",
        }])
        with db_context(self.db) as conn:
            stats = apply_disclosure_frame(
                conn, period="2026一季", frame=frame, observed_at="2026-04-21 12:00:00"
            )
            self.assertEqual(stats.observations, 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM financial_disclosure").fetchone()[0], 1)
            conn.execute(
                "INSERT INTO financial_indicator(code,report_date,eps,roe,debt_ratio) VALUES ('000001','2026-03-31',1,10,20)"
            )
            stats = apply_disclosure_frame(
                conn, period="2026一季", frame=frame, observed_at="2026-04-22 12:00:00"
            )
            row = conn.execute(
                "SELECT date_quality,disclosure_date,first_observed_at FROM financial_observation"
            ).fetchone()
        self.assertEqual(stats.observations, 1)
        self.assertEqual(tuple(row), ("actual", "2026-04-20", "2026-04-22 12:00:00"))

    def test_backfill_is_idempotent_and_uses_real_observation_time(self):
        with db_context(self.db) as conn:
            conn.execute(
                "INSERT INTO financial_indicator(code,report_date,eps,roe,debt_ratio) VALUES ('000001','2025-12-31',1,10,20)"
            )
            self.assertEqual(backfill.plan(conn), {"rows": 1, "actual": 0, "estimated": 1, "unresolved": 0})
            backfill.apply(conn, observed_at="2026-08-01 12:00:00")
            sequence_after_first = conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE name='financial_observation'"
            ).fetchone()[0]
            backfill.apply(conn, observed_at="2026-08-02 12:00:00")
            sequence_after_second = conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE name='financial_observation'"
            ).fetchone()[0]
            rows = conn.execute(
                "SELECT first_observed_at,last_observed_at FROM financial_observation"
            ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(tuple(rows[0]), ("2026-08-01 12:00:00", "2026-08-01 12:00:00"))
        self.assertEqual(sequence_after_second, sequence_after_first)

    def test_backfill_cli_defaults_to_read_only_dry_run(self):
        with db_context(self.db) as conn:
            conn.execute(
                "INSERT INTO financial_indicator(code,report_date,eps) VALUES ('000001','2025-12-31',1)"
            )
        before = hashlib.sha256(self.db.read_bytes()).hexdigest()
        self.assertEqual(backfill.main(["--db", str(self.db.resolve())]), 0)
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(), before)

    def test_disclosure_cli_makes_one_full_market_request_for_codes_filter(self):
        frame = pd.DataFrame([{"股票代码": "000001", "实际披露": "2026-04-20"}])
        with mock.patch.object(fetch_financial_disclosure.ak, "stock_report_disclosure", return_value=frame) as request:
            self.assertEqual(fetch_financial_disclosure.main([
                "--db", str(self.db.resolve()), "--periods", "2026一季", "--codes", "000001"
            ]), 0)
        request.assert_called_once_with(market="沪深京", period="2026一季")

    def test_financial_indicator_and_observation_rollback_together(self):
        frame = pd.DataFrame([{
            "日期": "2025-12-31", "摊薄每股收益(元)": 1.0,
            "净资产收益率(%)": 10.0, "资产负债率(%)": 20.0,
        }])
        with db_context(self.db) as conn:
            conn.execute("""CREATE TRIGGER reject_finobs BEFORE INSERT ON financial_observation
                BEGIN SELECT RAISE(ABORT, 'observation failure'); END""")
        with mock.patch.object(fetch_financial.ak, "stock_financial_analysis_indicator", return_value=frame), \
             mock.patch.object(fetch_financial, "_financial_summary_values", return_value={}), \
             mock.patch.object(fetch_financial, "get_conn", lambda: db_context(self.db)):
            with self.assertRaises(sqlite3.IntegrityError):
                fetch_financial.fetch_financial_for_code("000001", start_year="2020")
        with db_context(self.db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM financial_indicator").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM financial_disclosure").fetchone()[0], 0)

    def test_actual_disclosure_upgrade_appends_evidence_version(self):
        with db_context(self.db) as conn:
            conn.execute(
                "INSERT INTO financial_indicator(code,report_date,eps) VALUES ('000001','2026-03-31',1)"
            )
            estimate_id = observe_financial_values(
                conn, code="000001", report_date="2026-03-31", values={"eps": 1},
                data_source="sina", observed_at="2026-04-15 12:00:00",
            )
            frame = pd.DataFrame([{"股票代码": "000001", "实际披露": "2026-04-20"}])
            stats = apply_disclosure_frame(
                conn, period="2026一季", frame=frame, observed_at="2026-04-21 12:00:00"
            )
            rows = conn.execute(
                "SELECT observation_id,date_quality,disclosure_date FROM financial_observation ORDER BY observation_id"
            ).fetchall()
        self.assertEqual(stats.observations, 1)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["observation_id"], estimate_id)
        self.assertEqual((rows[0]["date_quality"], rows[1]["date_quality"]),
                         ("estimated_deadline", "actual"))

    def test_nonstandard_period_is_explicitly_unresolved(self):
        with db_context(self.db) as conn:
            observation_id = observe_financial_values(
                conn, code="000001", report_date="2026-05-31", values={"eps": 1},
                data_source="sina", observed_at="2026-06-01 12:00:00",
            )
            disclosure = conn.execute(
                "SELECT disclosure_date,date_quality FROM financial_disclosure"
            ).fetchone()
        self.assertIsNone(observation_id)
        self.assertEqual(tuple(disclosure), (None, "unresolved"))

    def test_time_selection_blocks_same_day_and_restatement_leakage(self):
        with db_context(self.db) as conn:
            conn.execute(
                "INSERT INTO financial_indicator(code,report_date,eps,roe,debt_ratio) VALUES ('000001','2025-09-30',1,10,20)"
            )
            upsert_disclosure(
                conn, code="000001", report_date="2025-09-30",
                disclosure_date="2025-10-31", date_quality="actual", date_source="cninfo",
                observed_at="2025-11-01 12:00:00",
            )
            old_id = observe_financial_values(
                conn, code="000001", report_date="2025-09-30",
                values={"eps": 1, "roe": 10, "debt_ratio": 20}, data_source="sina",
                observed_at="2025-11-01 12:00:00",
            )
            new_id = observe_financial_values(
                conn, code="000001", report_date="2025-09-30",
                values={"eps": 2, "roe": 20, "debt_ratio": 20}, data_source="sina",
                observed_at="2025-11-10 12:00:00",
            )
            for day in ("2025-10-01", "2025-11-01", "2025-11-02", "2025-11-09", "2025-11-11"):
                conn.execute("INSERT INTO daily_quote(code,trade_date,close) VALUES ('000001',?,10)", (day,))
            same_day, _, same_inputs = engine._load_factor_raw_data(conn, "2025-11-01", "2025-10-01")
            old, _, old_inputs = engine._load_factor_raw_data(conn, "2025-11-09", "2025-10-01")
            new, _, new_inputs = engine._load_factor_raw_data(conn, "2025-11-11", "2025-10-01")
        self.assertTrue(pd.isna(same_day.iloc[0]["observation_id"]))
        self.assertEqual(same_inputs, [("000001", None, "no_eligible_observation")])
        self.assertEqual(old_inputs, [("000001", old_id, "selected_actual")])
        self.assertEqual(new_inputs, [("000001", new_id, "selected_actual")])
        self.assertEqual(old.iloc[0]["eps"], 1)
        self.assertEqual(new.iloc[0]["eps"], 2)

    def test_selection_uses_latest_report_available_at_cutoff(self):
        with db_context(self.db) as conn:
            for report_date, disclosure_date, observed_at, eps in (
                ("2025-09-30", "2025-10-31", "2025-11-01 12:00:00", 1),
                ("2025-12-31", "2026-03-20", "2026-03-21 12:00:00", 2),
            ):
                conn.execute(
                    "INSERT INTO financial_indicator(code,report_date,eps) VALUES ('000001',?,?)",
                    (report_date, eps),
                )
                upsert_disclosure(
                    conn, code="000001", report_date=report_date,
                    disclosure_date=disclosure_date, date_quality="actual", date_source="cninfo",
                    observed_at=observed_at,
                )
                observe_financial_values(
                    conn, code="000001", report_date=report_date, values={"eps": eps},
                    data_source="sina", observed_at=observed_at,
                )
            for day in ("2025-10-01", "2026-03-01", "2026-03-22"):
                conn.execute("INSERT INTO daily_quote(code,trade_date,close) VALUES ('000001',?,10)", (day,))
            before, _, _ = engine._load_factor_raw_data(conn, "2026-03-01", "2025-10-01")
            after, _, _ = engine._load_factor_raw_data(conn, "2026-03-22", "2025-10-01")
        self.assertEqual(before.iloc[0]["report_date"], "2025-09-30")
        self.assertEqual(after.iloc[0]["report_date"], "2025-12-31")

    def test_rating_financial_input_is_replaced_on_rerun(self):
        original_engine_conn = engine.get_conn
        original_persistence_conn = persistence.get_conn
        original_log = engine.log_fetch
        engine.get_conn = lambda: db_context(self.db)
        persistence.get_conn = lambda: db_context(self.db)
        engine.log_fetch = lambda *args: None
        try:
            with db_context(self.db) as conn:
                conn.execute(
                    "INSERT INTO financial_indicator(code,report_date,eps,roe,debt_ratio) VALUES ('000001','2025-09-30',1,10,20)"
                )
                upsert_disclosure(
                    conn, code="000001", report_date="2025-09-30",
                    disclosure_date="2025-10-31", date_quality="actual", date_source="cninfo",
                    observed_at="2025-11-01 12:00:00",
                )
                observe_financial_values(
                    conn, code="000001", report_date="2025-09-30",
                    values={"eps": 1, "roe": 10, "debt_ratio": 20}, data_source="sina",
                    observed_at="2025-11-01 12:00:00",
                )
                for offset in range(20):
                    day = pd.Timestamp("2026-01-01") + pd.Timedelta(days=offset)
                    conn.execute(
                        "INSERT INTO daily_quote(code,trade_date,close) VALUES ('000001',?,?)",
                        (day.date().isoformat(), 10 + offset),
                    )
            result = engine.compute_ratings(as_of_date="2026-01-20", gate_threshold=0.5)
            persistence.save_ratings(result)
            persistence.save_ratings(result)
            with db_context(self.db) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM rating_financial_input").fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT selection_status FROM rating_financial_input").fetchone()[0], "selected_actual")
        finally:
            engine.get_conn = original_engine_conn
            persistence.get_conn = original_persistence_conn
            engine.log_fetch = original_log

    def test_schema_checks_reject_inconsistent_financial_input(self):
        with db_context(self.db) as conn:
            conn.execute(
                "INSERT INTO rating_run(as_of_date,model_version,data_quality,rated_count) VALUES ('2026-01-01','test','verified',0)"
            )
            run_id = conn.execute("SELECT run_id FROM rating_run").fetchone()[0]
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO rating_financial_input(run_id,code,observation_id,selection_status) VALUES (?, '000001', NULL, 'selected_actual')",
                    (run_id,),
                )
