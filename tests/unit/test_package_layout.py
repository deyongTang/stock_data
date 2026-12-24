import io
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
ASTOCK_ENV = ("ASTOCK_PROJECT_ROOT", "ASTOCK_DB_PATH", "ASTOCK_SCHEMA_PATH")


def clean_env(**updates):
    env = os.environ.copy()
    for name in ASTOCK_ENV:
        env.pop(name, None)
    env.update(updates)
    return env


class PackageLayoutTests(unittest.TestCase):
    def test_source_tree_paths_do_not_depend_on_current_directory(self):
        code = (
            "from astock.config import database_path, schema_path; "
            f"assert str(database_path()) == {str(ROOT / 'a_stock.db')!r}; "
            f"assert str(schema_path()) == {str(ROOT / 'schema.sql')!r}"
        )
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=tempfile.gettempdir(),
            env=clean_env(PYTHONPATH=str(SRC), PYTHONDONTWRITEBYTECODE="1"),
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_explicit_paths_can_initialize_a_temporary_database(self):
        with tempfile.TemporaryDirectory() as tempdir:
            db_path = Path(tempdir) / "isolated.db"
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
                [sys.executable, "-c", code], cwd=tempfile.gettempdir(),
                env=clean_env(
                    PYTHONPATH=str(SRC), ASTOCK_DB_PATH=str(db_path),
                    ASTOCK_SCHEMA_PATH=str(ROOT / "schema.sql"), PYTHONDONTWRITEBYTECODE="1",
                ),
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(db_path.exists())

    def test_missing_database_is_an_explicit_error(self):
        with tempfile.TemporaryDirectory() as tempdir:
            missing = Path(tempdir) / "missing.db"
            result = subprocess.run(
                [sys.executable, "-c", "from astock.db.connection import get_conn; get_conn().__enter__()"],
                cwd=tempfile.gettempdir(),
                env=clean_env(
                    PYTHONPATH=str(SRC), ASTOCK_DB_PATH=str(missing),
                    ASTOCK_SCHEMA_PATH=str(ROOT / "schema.sql"), PYTHONDONTWRITEBYTECODE="1",
                ),
                text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("数据库不存在", result.stderr)
            self.assertFalse(missing.exists())

    def test_wheel_requires_explicit_runtime_paths_outside_source_tree(self):
        with tempfile.TemporaryDirectory() as tempdir:
            temp = Path(tempdir)
            archive = subprocess.check_output(["git", "archive", "--format=tar", "HEAD"], cwd=ROOT)
            source = temp / "source"
            source.mkdir()
            with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
                tar.extractall(source, filter="data")

            wheel_dir = temp / "wheel"
            build = subprocess.run(
                [sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-index", "--no-build-isolation", "--wheel-dir", str(wheel_dir), "."],
                cwd=source, text=True, capture_output=True, check=False,
            )
            self.assertEqual(build.returncode, 0, build.stderr)
            wheel = next(wheel_dir.glob("astock-*.whl"))
            target = temp / "installed"
            install = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--no-deps", "--no-index", "--target", str(target), str(wheel)],
                cwd=tempfile.gettempdir(), text=True, capture_output=True, check=False,
            )
            self.assertEqual(install.returncode, 0, install.stderr)

            missing_config = subprocess.run(
                [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); from astock.config import database_path; database_path()", str(target)],
                cwd=tempfile.gettempdir(), env=clean_env(PYTHONDONTWRITEBYTECODE="1"), text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(missing_config.returncode, 0)
            self.assertIn("ASTOCK_PROJECT_ROOT", missing_config.stderr)

            db_path = temp / "wheel.db"
            configured = subprocess.run(
                [sys.executable, "-c", """
import sys
sys.path.insert(0, sys.argv[1])
from astock.db.connection import init_db, get_conn
init_db()
with get_conn() as conn:
    assert conn.execute('SELECT 1').fetchone()[0] == 1
""", str(target)],
                cwd=tempfile.gettempdir(),
                env=clean_env(ASTOCK_DB_PATH=str(db_path), ASTOCK_SCHEMA_PATH=str(source / "schema.sql"), PYTHONDONTWRITEBYTECODE="1"),
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(configured.returncode, 0, configured.stderr)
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
            cwd=ROOT / "legacy", env=clean_env(PYTHONDONTWRITEBYTECODE="1"),
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
