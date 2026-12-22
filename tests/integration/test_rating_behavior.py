import contextlib
import csv
import hashlib
import io
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
BACKUP = ROOT / "var/backups/a_stock_pre_refactor_20260724.db"
BACKUP_SHA256 = "a56719b3a4f5b8c4c48beddd474b3f87b2b38602df10e5758956803766686ace"
RATING_HASH = "2bde950b5d356e52ed164e89a306dc96c6bee9254013c1ae0a480f6d4e5ae004"
RATING_COLUMNS = [
    "code", "name", "rate_date", "value_score", "momentum_score", "quality_score", "total_score", "rating",
]
PERFORMANCE_COLUMNS = [
    "code", "rate_date", "rating", "total_score", "value_score", "momentum_score", "quality_score",
    "close_on_rate", "return_5d", "return_10d", "return_20d", "return_60d",
]
PERFORMANCE_ROWS = 23712
PERFORMANCE_HASH = "ea2ec29705ac080ba6ec780874433c24e3c20aff39d3ecb33615bdfff2fef7ad"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def copy_backup(target: Path) -> None:
    source = sqlite3.connect(f"{BACKUP.resolve().as_uri()}?mode=ro", uri=True)
    destination = sqlite3.connect(target)
    try:
        source.backup(destination)
    finally:
        source.close()
        destination.close()


def business_csv(rows) -> bytes:
    """UTF-8 CSV: fixed columns/order, code/date sort, <NULL>, .17g floats and LF."""
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    for row in rows:
        writer.writerow(["<NULL>" if value is None else format(value, ".17g") if isinstance(value, float) else str(value) for value in row])
    return stream.getvalue().encode("utf-8")


@contextlib.contextmanager
def sqlite_context(path: Path):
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


class FrozenDateTime:
    @classmethod
    def now(cls):
        return datetime(2026, 7, 25, 12, 0, 0)


class RatingBehaviorTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(BACKUP.is_file(), f"fixed REF-001 backup is required: {BACKUP}")
        self.assertEqual(sha256_file(BACKUP), BACKUP_SHA256)
        sys.path.insert(0, str(SRC))

    def test_packaged_rating_uses_verified_strict_cross_section(self):
        import astock.rating.engine as engine
        from migrations.runner import apply
        from tests.helpers.legacy_rating_formula import score_factor_input

        with tempfile.TemporaryDirectory() as tempdir:
            db_path = Path(tempdir) / "strict.db"
            copy_backup(db_path)
            apply(db_path, ROOT / "migrations")

            from astock.financial.observations import (
                estimate_disclosure_date,
                observe_financial_values,
                upsert_disclosure,
            )
            with sqlite_context(db_path) as conn:
                latest = conn.execute(
                    """SELECT f.* FROM financial_indicator f JOIN (
                           SELECT code,MAX(report_date) report_date FROM financial_indicator GROUP BY code
                       ) x USING(code,report_date) ORDER BY f.code"""
                ).fetchall()
                for row in latest:
                    disclosure_date = estimate_disclosure_date(row["report_date"])
                    self.assertIsNotNone(disclosure_date)
                    upsert_disclosure(
                        conn,
                        code=row["code"],
                        report_date=row["report_date"],
                        disclosure_date=disclosure_date,
                        date_quality="estimated_deadline",
                        date_source="deterministic_test_fixture",
                        observed_at="2026-06-01 12:00:00",
                    )
                    observe_financial_values(
                        conn,
                        code=row["code"],
                        report_date=row["report_date"],
                        values={
                            field: row[field]
                            for field in ("revenue", "net_profit", "eps", "roe", "debt_ratio", "gross_margin")
                        },
                        data_source="deterministic_test_fixture",
                        observed_at="2026-06-01 12:00:00",
                    )

            original_get_conn = engine.get_conn
            engine.get_conn = lambda: sqlite_context(db_path)
            try:
                result = engine.compute_ratings(as_of_date="2026-07-20").sort_values("code").reset_index(drop=True)
            finally:
                engine.get_conn = original_get_conn

            payload = result.to_csv(index=False, lineterminator="\n", na_rep="<NA>").encode("utf-8")
            self.assertEqual(list(result.columns), RATING_COLUMNS)
            self.assertEqual(len(result), 5177)
            self.assertEqual(hashlib.sha256(payload).hexdigest(), RATING_HASH)
            self.assertEqual(result.attrs["rating_run"]["momentum_base_date"], "2026-06-18")
            reasons = dict((reason, sum(1 for _, item in result.attrs["rating_exclusions"] if item == reason)) for reason in ("no_quote_on_as_of", "no_momentum_base_quote"))
            self.assertEqual(reasons, {"no_quote_on_as_of": 339, "no_momentum_base_quote": 20})
            self.assertEqual(len(result) + sum(reasons.values()), 5536)

            frozen = score_factor_input(result.attrs["factor_input"]).set_index("code")
            new = result.set_index("code")
            for column in ["value_score", "momentum_score", "quality_score", "total_score", "rating"]:
                self.assertTrue(new[column].equals(frozen[column]), column)

            conn = sqlite3.connect(db_path)
            prices = {(code, trade_date): close for code, trade_date, close in conn.execute(
                "SELECT code, trade_date, close FROM daily_quote WHERE trade_date IN (?, ?)",
                ("2026-07-20", result.attrs["rating_run"]["momentum_base_date"]),
            )}
            for row in result.attrs["factor_input"].itertuples(index=False):
                self.assertEqual(row.latest_close, prices[(row.code, "2026-07-20")])
                self.assertEqual(row.close_20d_ago, prices[(row.code, "2026-06-18")])
                self.assertEqual(row.mom_20d, (row.latest_close / row.close_20d_ago - 1) * 100)
                self.assertEqual(row.pe_approx, row.latest_close / row.eps if row.eps is not None and row.eps > 0 else 9999)

    def test_performance_matches_legacy_implementation_exactly(self):
        legacy_source = subprocess.check_output(["git", "show", "1779166:rating_backtest.py"], cwd=ROOT, text=True)
        with tempfile.TemporaryDirectory() as tempdir:
            temp = Path(tempdir)
            legacy_db = temp / "legacy.db"
            packaged_db = temp / "packaged.db"
            copy_backup(legacy_db)
            copy_backup(packaged_db)

            fake_db = types.ModuleType("db")
            fake_db.get_conn = lambda: sqlite_context(legacy_db)
            fake_db.init_db = lambda: None
            fake_db.log_fetch = lambda *args, **kwargs: None
            previous_db = sys.modules.get("db")
            sys.modules["db"] = fake_db
            legacy = types.ModuleType("legacy_rating_backtest")
            try:
                exec(compile(legacy_source, "1779166:rating_backtest.py", "exec"), legacy.__dict__)
            finally:
                if previous_db is None:
                    del sys.modules["db"]
                else:
                    sys.modules["db"] = previous_db
            legacy.datetime = FrozenDateTime
            legacy_count = legacy.compute_performance(lookback_days=90)

            from astock.evaluation import performance
            original_get_conn, original_log_fetch, original_datetime = performance.get_conn, performance.log_fetch, performance.datetime
            performance.get_conn = lambda: sqlite_context(packaged_db)
            performance.log_fetch = lambda *args, **kwargs: None
            performance.datetime = FrozenDateTime
            try:
                packaged_count = performance.compute_performance(lookback_days=90)
            finally:
                performance.get_conn, performance.log_fetch, performance.datetime = original_get_conn, original_log_fetch, original_datetime

            query = f"SELECT {', '.join(PERFORMANCE_COLUMNS)} FROM rating_performance ORDER BY code, rate_date"
            conn = sqlite3.connect(legacy_db)
            try:
                legacy_rows = conn.execute(query).fetchall()
            finally:
                conn.close()
            conn = sqlite3.connect(packaged_db)
            try:
                packaged_rows = conn.execute(query).fetchall()
            finally:
                conn.close()

        self.assertEqual(legacy_count, packaged_count)
        self.assertEqual(legacy_rows, packaged_rows)
        self.assertEqual(business_csv(legacy_rows), business_csv(packaged_rows))
        self.assertEqual(len(legacy_rows), legacy_count)
        self.assertEqual(legacy_count, PERFORMANCE_ROWS)
        self.assertEqual(hashlib.sha256(business_csv(legacy_rows)).hexdigest(), PERFORMANCE_HASH)
