import contextlib
import hashlib
import sqlite3
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
BACKUP = ROOT / "var/backups/a_stock_pre_refactor_20260724.db"
EXPECTED_HASH = "e9ccb37f5a69e29347d00d5d50b0d358ddc822f024d6405518dc890951c51f4d"


class RatingBehaviorTests(unittest.TestCase):
    @unittest.skipUnless(BACKUP.exists(), "fixed REF-001 backup is unavailable")
    def test_packaged_rating_matches_fixed_pre_refactor_baseline(self):
        sys.path.insert(0, str(ROOT))
        sys.path.insert(0, str(SRC))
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

        payload = result.to_csv(index=False, lineterminator="\n", na_rep="<NA>").encode()
        self.assertEqual(list(result.columns), [
            "code", "name", "rate_date", "value_score", "momentum_score", "quality_score", "total_score", "rating",
        ])
        self.assertEqual(len(result), 5205)
        self.assertEqual(hashlib.sha256(payload).hexdigest(), EXPECTED_HASH)
