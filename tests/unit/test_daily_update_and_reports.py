import contextlib
import io
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "legacy"))

import daily_update
from astock.evaluation import reports


@contextlib.contextmanager
def db_context(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


class DailyUpdateAndReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "test.db"
        with sqlite3.connect(self.db) as conn:
            conn.executescript((ROOT / "schema.sql").read_text(encoding="utf-8"))

    def tearDown(self):
        self.temp.cleanup()

    def test_daily_update_refreshes_calendar_without_rating(self):
        calendar_refresh = mock.Mock()
        with mock.patch.object(daily_update, "init_db"), \
             mock.patch.object(daily_update, "get_all_codes", return_value=["000001"]), \
             mock.patch.object(daily_update, "run_daily") as run_daily, \
             mock.patch.object(daily_update.engine, "refresh_market_calendar", calendar_refresh), \
             mock.patch.object(daily_update, "get_conn", lambda: db_context(self.db)), \
             mock.patch.object(sys, "argv", ["daily_update.py", "--date", "20260101"]):
            daily_update.main()
        run_daily.assert_called_once_with(["000001"], "20260101", "20260101")
        calendar_refresh.assert_called_once()

    def test_report_counts_invalid_unregistered_quality_and_analysis_dates_separately(self):
        with sqlite3.connect(self.db) as conn:
            conn.executemany(
                "INSERT INTO stock_rating (code, rate_date, rating) VALUES (?, ?, 'A')",
                [("000001", "2026-01-01"), ("000002", "2026-01-02"), ("000003", "2026-01-03")],
            )
            conn.executemany(
                "INSERT INTO rating_performance (code, rate_date, rating, total_score, return_20d) VALUES (?, ?, 'A', 90, 1)",
                [("000001", "2026-01-01"), ("000002", "2026-01-02"), ("000003", "2026-01-03")],
            )
            conn.executemany(
                "INSERT INTO rating_run (as_of_date, model_version, data_quality, rated_count) VALUES (?, ?, ?, 1)",
                [("2026-01-01", "legacy-unknown", "invalid_stale_price"),
                 ("2026-01-03", "rule3f-v1", "verified")],
            )
        with mock.patch.object(reports, "get_conn", lambda: db_context(self.db)):
            df = reports.load_performance(20, 1)
        self.assertEqual(df.attrs["invalid_dates"], 1)
        self.assertEqual(df.attrs["unregistered_dates"], 1)
        self.assertEqual(df.attrs["quality_usable_dates"], 1)
        self.assertEqual(df.attrs["analysis_dates"], 1)
        self.assertEqual(list(df["rate_date"]), ["2026-01-03"])
        report = reports.build_report(df, reports.compute_grade_stats(df, 1), {}, 20)
        self.assertIn("因过期价格无效而排除的评级日**：1", report)
        self.assertIn("因缺少质量登记而排除的评级日**：1", report)

    def test_main_prints_quality_summary_before_empty_sample_message(self):
        dates = [f"2026-01-{day:02d}" for day in range(1, 9)]
        with sqlite3.connect(self.db) as conn:
            conn.executemany(
                "INSERT INTO stock_rating (code, rate_date, rating) VALUES ('000001', ?, 'A')",
                [(day,) for day in dates],
            )
            conn.executemany(
                "INSERT INTO rating_run (as_of_date, model_version, data_quality, rated_count) VALUES (?, ?, ?, 1)",
                [(day, "legacy-unknown", "invalid_stale_price") for day in dates[:6]]
                + [(day, "rule3f-v1", "verified") for day in dates[6:]],
            )
        output = io.StringIO()
        with mock.patch.object(reports, "get_conn", lambda: db_context(self.db)), \
             mock.patch.object(sys, "argv", ["strategy_review.py"]), \
             mock.patch("sys.stdout", output):
            reports.main()
        text = output.getvalue()
        self.assertIn("过期价格无效评级日 6 个", text)
        self.assertIn("缺少质量登记评级日 0 个", text)
        self.assertIn("质量登记可用评级日 2 个", text)
        self.assertIn("实际具有成熟收益并进入分析的评级日 0 个", text)

    def test_report_discloses_financial_evidence_counts(self):
        with sqlite3.connect(self.db) as conn:
            conn.executemany(
                "INSERT INTO stock_basic(code,name) VALUES (?,?)",
                [("000001", "甲"), ("000002", "乙"), ("000003", "丙")],
            )
            conn.executemany(
                """INSERT INTO financial_observation
                   (code, report_date, eps, roe, debt_ratio, gross_margin, disclosure_date,
                    date_quality, date_source, data_source, value_hash, first_observed_at, last_observed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                [
                    ("000001", "2025-09-30", 1.0, 10.0, 20.0, 30.0, "2025-10-31",
                     "actual", "src", "ds", "h1", "2025-11-01 00:00:00", "2025-11-01 00:00:00"),
                    ("000002", "2025-09-30", None, None, None, None, "2025-10-31",
                     "estimated_deadline", "src", "ds", "h2", "2025-11-01 00:00:00", "2025-11-01 00:00:00"),
                ],
            )
            conn.executemany(
                """INSERT INTO rating_run (as_of_date, model_version, data_quality, rated_count)
                   VALUES (?,?,?,?)""",
                [("2026-01-20", "rule3f-v1", "verified", 3), ("2026-01-21", "rule3f-v1", "verified", 1)],
            )
            conn.executemany(
                """INSERT INTO rating_financial_input (run_id, code, observation_id, selection_status)
                   VALUES (?,?,?,?)""",
                [
                    (1, "000001", 1, "selected_actual"),
                    (1, "000002", 2, "selected_estimated"),
                    (1, "000003", None, "no_eligible_observation"),
                ],
            )
            conn.executemany(
                "INSERT INTO stock_rating (code, rate_date, rating, total_score, value_score, momentum_score, quality_score) "
                "VALUES (?,?,?,?,?,?,?)",
                [("000001", "2026-01-20", "A", 80, 80, 80, 80),
                 ("000002", "2026-01-20", "B", 60, 60, 60, 60),
                 ("000003", "2026-01-20", "C", 40, 40, 40, 40)],
            )
            conn.executemany(
                "INSERT INTO rating_performance (code, rate_date, rating, total_score, return_20d) VALUES (?,?,?,?,?)",
                [("000001", "2026-01-20", "A", 80, 1),
                 ("000002", "2026-01-20", "B", 60, 2),
                 ("000003", "2026-01-20", "C", 40, 3)],
            )
        with mock.patch.object(reports, "get_conn", lambda: db_context(self.db)):
            df = reports.load_performance(20, 1)
        self.assertEqual(df.attrs["financial_actual_inputs"], 1)
        self.assertEqual(df.attrs["financial_estimated_inputs"], 1)
        self.assertEqual(df.attrs["financial_missing_inputs"], 1)
        self.assertEqual(df.attrs["financial_unregistered_runs"], 1)
        self.assertEqual(df.attrs["financial_null_factor_inputs"], 1)
        report = reports.build_report(df, reports.compute_grade_stats(df, 1), {}, 20)
        self.assertIn("**实际披露财务观察**：1 条", report)
        self.assertIn("**估算披露财务观察**：1 条", report)
        self.assertIn("**无合格财务观察**：1 条", report)
        self.assertIn("**未登记财务输入的旧跑批**：1 个", report)
        self.assertIn("**所选观察存在空因子**：1 条", report)
        self.assertIn("**所选非标准报告期**：0 条", report)
