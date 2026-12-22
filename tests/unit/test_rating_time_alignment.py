import contextlib
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from astock.rating import engine, persistence
from astock.financial.observations import observe_financial_values, upsert_disclosure


@contextlib.contextmanager
def db_context(path: Path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


class RatingTimeAlignmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "fixture.db"
        with sqlite3.connect(self.db_path) as conn:
            conn.executescript((ROOT / "schema.sql").read_text(encoding="utf-8"))
            for code in ("000001", "000002", "000003"):
                conn.execute("INSERT INTO stock_basic (code, name) VALUES (?, ?)", (code, code))
                conn.execute(
                    "INSERT INTO financial_indicator (code, report_date, eps, roe, debt_ratio) VALUES (?, '2025-09-30', 1, 10, 20)",
                    (code,),
                )
                upsert_disclosure(
                    conn,
                    code=code,
                    report_date="2025-09-30",
                    disclosure_date="2025-10-31",
                    date_quality="estimated_deadline",
                    date_source="test_fixture",
                    observed_at="2025-11-01 12:00:00",
                )
                observe_financial_values(
                    conn,
                    code=code,
                    report_date="2025-09-30",
                    values={"eps": 1, "roe": 10, "debt_ratio": 20},
                    data_source="test_fixture",
                    observed_at="2025-11-01 12:00:00",
                )
            first = date(2026, 1, 1)
            for offset in range(21):
                day = (first + timedelta(days=offset)).isoformat()
                for code in ("000001", "000002", "000003"):
                    if (offset == 1 and code == "000003") or (offset == 20 and code == "000002"):
                        continue
                    conn.execute(
                        "INSERT INTO daily_quote (code, trade_date, close) VALUES (?, ?, ?)",
                        (code, day, 10 + offset),
                    )
        self.original_engine_conn = engine.get_conn
        self.original_persistence_conn = persistence.get_conn
        self.original_log_fetch = engine.log_fetch
        engine.get_conn = lambda: db_context(self.db_path)
        persistence.get_conn = lambda: db_context(self.db_path)
        engine.log_fetch = lambda *args: None

    def tearDown(self):
        engine.get_conn = self.original_engine_conn
        persistence.get_conn = self.original_persistence_conn
        engine.log_fetch = self.original_log_fetch
        self.temp.cleanup()

    def test_strict_dates_exclusions_calendar_and_run_metadata(self):
        as_of = "2026-01-21"
        result = engine.compute_ratings(as_of_date=as_of, gate_threshold=0.5)
        self.assertEqual(result.attrs["rating_run"]["momentum_base_date"], "2026-01-02")
        self.assertEqual(dict(result.attrs["rating_exclusions"]), {
            "000002": "no_quote_on_as_of", "000003": "no_momentum_base_quote",
        })
        self.assertEqual(list(result["code"]), ["000001"])
        persistence.save_ratings(result)
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            run = conn.execute("SELECT * FROM rating_run WHERE as_of_date = ?", (as_of,)).fetchone()
            self.assertIsNotNone(run)
            self.assertEqual(run["rated_count"], 1)
            self.assertEqual(run["excluded_count"], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM rating_exclusion").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM rating_financial_input").fetchone()[0], 1)
            before = tuple(conn.execute("SELECT quote_count, universe_size, coverage_ratio FROM market_calendar WHERE trade_date = ?", (as_of,)).fetchone())
        with db_context(self.db_path) as conn:
            engine.refresh_market_calendar(conn, 0.5)
        with sqlite3.connect(self.db_path) as conn:
            after = conn.execute("SELECT quote_count, universe_size, coverage_ratio FROM market_calendar WHERE trade_date = ?", (as_of,)).fetchone()
        self.assertEqual(before, after)

    def test_missing_or_incomplete_explicit_date_is_rejected(self):
        with self.assertRaises(engine.RatingGateError):
            engine.compute_ratings(as_of_date="2026-01-21")
        with self.assertRaises(engine.RatingGateError):
            engine.compute_ratings(as_of_date="2026-02-01", gate_threshold=0.5)

    def test_cli_gate_returns_two_without_writing_ratings(self):
        env = os.environ.copy()
        env.update({
            "ASTOCK_DB_PATH": str(self.db_path),
            "ASTOCK_SCHEMA_PATH": str(ROOT / "schema.sql"),
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        before = sqlite3.connect(self.db_path).execute("SELECT COUNT(*) FROM stock_rating").fetchone()[0]
        result = subprocess.run(
            [sys.executable, "legacy/rate_stocks.py", "--as-of", "2026-01-21"],
            cwd=ROOT, env=env, text=True, capture_output=True, check=False,
        )
        after_conn = sqlite3.connect(self.db_path)
        try:
            after = after_conn.execute("SELECT COUNT(*) FROM stock_rating").fetchone()[0]
            log = after_conn.execute(
                "SELECT task_name, status FROM fetch_log ORDER BY id DESC LIMIT 1"
            ).fetchone()
        finally:
            after_conn.close()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(before, after)
        self.assertEqual(log, ("rating_gate", "failed"))

    def test_migration_has_no_historical_backfill_side_effect(self):
        from migrations.runner import apply

        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO stock_rating (code, rate_date, rating) VALUES ('000001', '2026-01-21', 'A')"
            )
        apply(self.db_path, ROOT / "migrations")
        apply(self.db_path, ROOT / "migrations")
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute(
                "SELECT model_version, data_quality, rated_count FROM rating_run WHERE as_of_date='2026-01-21'"
            ).fetchall()
            ledger = conn.execute("SELECT version FROM schema_migrations").fetchall()
        self.assertEqual(rows, [])
        self.assertEqual(ledger, [(1,), (2,), (3,), (4,)])
