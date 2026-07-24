import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"


class PackageLayoutTests(unittest.TestCase):
    def test_package_paths_work_from_another_working_directory(self):
        with tempfile.TemporaryDirectory() as tempdir:
            db_path = Path(tempdir) / "isolated.db"
            env = os.environ | {
                "PYTHONPATH": str(SRC),
                "ASTOCK_DB_PATH": str(db_path),
                "ASTOCK_SCHEMA_PATH": str(ROOT / "schema.sql"),
            }
            code = """
from astock.config import database_path, schema_path
from astock.db.connection import init_db, get_conn
init_db()
assert database_path().name == 'isolated.db'
assert schema_path().name == 'schema.sql'
with get_conn() as conn:
    assert conn.execute("SELECT 1").fetchone()[0] == 1
"""
            result = subprocess.run(
                [sys.executable, "-c", code], cwd=tempdir, env=env, text=True, capture_output=True, check=False
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(db_path.exists())

    def test_legacy_modules_export_package_public_functions(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import db, rating, rating_backtest, strategy_review; "
                "from astock.db.connection import get_conn; "
                "from astock.rating.engine import compute_ratings; "
                "assert db.get_conn is get_conn; assert rating.compute_ratings is compute_ratings; "
                "assert callable(rating_backtest.compute_performance); assert callable(strategy_review.main)",
            ],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
