import contextlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from astock.rating import backfill, engine


@contextlib.contextmanager
def connection(path):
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


class RatingBackfillTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "fixture.db"
        with sqlite3.connect(self.db) as conn:
            conn.executescript((ROOT / "schema.sql").read_text(encoding="utf-8"))
            for code in ("000001", "000002"):
                conn.execute("INSERT INTO stock_basic (code, name) VALUES (?, ?)", (code, code))
            conn.executemany(
                "INSERT INTO stock_rating (code, rate_date, rating) VALUES (?, ?, 'A')",
                [("000001", "2026-01-01"), ("000002", "2026-01-01"),
                 ("000001", "2026-01-02"), ("000002", "2026-01-02"),
                 ("000001", "2026-01-03")],
            )
            conn.executemany(
                "INSERT INTO daily_quote (code, trade_date, close) VALUES (?, ?, 10)",
                [("000001", "2026-01-01"), ("000002", "2026-01-01"),
                 ("000001", "2026-01-02")],
            )
            conn.execute(
                "INSERT INTO rating_run (as_of_date, model_version, data_quality, rated_count) "
                "VALUES ('2026-01-03', 'rule3f-v1', 'verified', 1)"
            )

    def tearDown(self):
        self.temp.cleanup()

    def test_plan_classifies_stale_clean_and_verified_dates(self):
        with connection(self.db) as conn:
            plans = {plan.as_of_date: plan for plan in backfill.plan_backfill(conn)}
        self.assertEqual(plans["2026-01-01"].data_quality, "legacy_unverified")
        self.assertEqual(plans["2026-01-02"].data_quality, "invalid_stale_price")
        self.assertEqual(plans["2026-01-03"].action, "skip")
        self.assertEqual(plans["2026-01-03"].reason, "verified run exists")

    def test_apply_is_idempotent_and_preserves_rating_tables(self):
        with connection(self.db) as conn:
            before_ratings = conn.execute("SELECT * FROM stock_rating ORDER BY id").fetchall()
            before_performance = conn.execute("SELECT * FROM rating_performance ORDER BY id").fetchall()
            first = backfill.apply_backfill(conn)
        with connection(self.db) as conn:
            after_first = conn.execute(
                "SELECT as_of_date, model_version, data_quality, rated_count, quote_count, coverage_ratio "
                "FROM rating_run ORDER BY as_of_date, model_version"
            ).fetchall()
            second = backfill.apply_backfill(conn)
            after_second = conn.execute(
                "SELECT as_of_date, model_version, data_quality, rated_count, quote_count, coverage_ratio "
                "FROM rating_run ORDER BY as_of_date, model_version"
            ).fetchall()
            self.assertEqual(conn.execute("SELECT * FROM stock_rating ORDER BY id").fetchall(), before_ratings)
            self.assertEqual(conn.execute("SELECT * FROM rating_performance ORDER BY id").fetchall(), before_performance)
        self.assertEqual([p.action for p in first], ["insert", "insert", "skip"])
        self.assertEqual([p.action for p in second], ["skip", "skip", "skip"])
        self.assertEqual(after_first, after_second)

    def test_cli_dry_run_is_read_only_and_rejects_unsafe_paths(self):
        before = self.db.read_bytes()
        dry_run = subprocess.run(
            [sys.executable, "legacy/backfill_rating_registry.py", "--db", str(self.db)],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertEqual(dry_run.returncode, 0, dry_run.stderr)
        self.assertIn("dry-run before", dry_run.stdout)
        self.assertEqual(self.db.read_bytes(), before)
        relative = subprocess.run(
            [sys.executable, "legacy/backfill_rating_registry.py", "--db", "fixture.db"],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        missing = subprocess.run(
            [sys.executable, "legacy/backfill_rating_registry.py", "--db", "/tmp/no-such-rating-db.sqlite"],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertNotEqual(relative.returncode, 0)
        self.assertNotEqual(missing.returncode, 0)
