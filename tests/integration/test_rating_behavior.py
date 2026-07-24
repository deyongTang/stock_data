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
RATING_HASH = "e9ccb37f5a69e29347d00d5d50b0d358ddc822f024d6405518dc890951c51f4d"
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

    def test_packaged_rating_matches_fixed_pre_refactor_baseline(self):
        import astock.rating.engine as engine

        @contextlib.contextmanager
        def readonly_conn():
            conn = sqlite3.connect(f"{BACKUP.resolve().as_uri()}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            try:
                yield conn
            finally:
                conn.close()

        original_get_conn = engine.get_conn
        engine.get_conn = readonly_conn
        try:
            result = engine.compute_ratings().sort_values("code").reset_index(drop=True)
        finally:
            engine.get_conn = original_get_conn

        payload = result.to_csv(index=False, lineterminator="\n", na_rep="<NA>").encode("utf-8")
        self.assertEqual(list(result.columns), RATING_COLUMNS)
        self.assertEqual(len(result), 5205)
        self.assertEqual(hashlib.sha256(payload).hexdigest(), RATING_HASH)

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
