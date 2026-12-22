import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

from migrations import runner


class MigrationRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.db = self.root / "test.db"
        self.migrations = self.root / "migrations"
        self.migrations.mkdir()
        sqlite3.connect(self.db).close()

    def tearDown(self):
        self.tempdir.cleanup()

    def write(self, filename, sql):
        (self.migrations / filename).write_text(sql, encoding="utf-8")

    def test_two_migrations_run_in_numeric_order_and_are_idempotent(self):
        self.write("0010_second.sql", "INSERT INTO ordered_values(value) VALUES ('second');\n")
        self.write("0002_first.sql", "CREATE TABLE ordered_values (value TEXT NOT NULL);\nINSERT INTO ordered_values(value) VALUES ('first');\n")

        runner.apply(self.db, self.migrations)
        runner.apply(self.db, self.migrations)

        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT value FROM ordered_values").fetchall(), [("first",), ("second",)])
            self.assertEqual(conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall(), [(2,), (10,)])

    def test_changed_applied_migration_is_rejected(self):
        path = self.migrations / "0001_create_table.sql"
        self.write(path.name, "CREATE TABLE sample (id INTEGER);\n")
        runner.apply(self.db, self.migrations)
        self.write(path.name, "CREATE TABLE sample (id INTEGER, value TEXT);\n")

        with self.assertRaisesRegex(runner.MigrationError, "applied migration changed"):
            runner.apply(self.db, self.migrations)

    def test_failed_migration_rolls_back_without_success_record(self):
        self.write("0001_broken.sql", "CREATE TABLE transient_table (id INTEGER);\nINSERT INTO missing_table VALUES (1);\n")

        with self.assertRaises(sqlite3.Error):
            runner.apply(self.db, self.migrations)

        with sqlite3.connect(self.db) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'transient_table'").fetchone())
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0], 0)

    def test_status_is_read_only(self):
        self.write("0001_pending.sql", "CREATE TABLE should_not_exist (id INTEGER);\n")
        before = hashlib.sha256(self.db.read_bytes()).hexdigest()

        result = runner.status(self.db, self.migrations)

        self.assertEqual([(migration.version, state) for migration, state in result], [(1, "pending")])
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(), before)
        with sqlite3.connect(self.db) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'schema_migrations'").fetchone())

    def test_project_0001_contains_only_create_table_statements(self):
        sql = (Path(__file__).resolve().parents[2] / "migrations" / "0001_add_rating_date_quality_tables.sql").read_text(encoding="utf-8")
        self.assertEqual(sql.upper().count("CREATE TABLE IF NOT EXISTS"), 3)
        self.assertNotIn("INSERT", sql.upper())
        self.assertNotIn("UPDATE", sql.upper())

    def test_project_0002_contains_only_lineage_ddl(self):
        sql = (Path(__file__).resolve().parents[2] / "migrations" / "0002_add_daily_quote_lineage.sql").read_text(encoding="utf-8")
        self.assertEqual(sql.upper().count("CREATE TABLE IF NOT EXISTS"), 1)
        self.assertIn("DAILY_QUOTE_LINEAGE", sql.upper())
        self.assertNotIn("INSERT", sql.upper())

    def test_project_0003_contains_only_financial_point_in_time_ddl(self):
        sql = (Path(__file__).resolve().parents[2] / "migrations" / "0003_add_financial_point_in_time.sql").read_text(encoding="utf-8")
        upper = sql.upper()
        self.assertEqual(upper.count("CREATE TABLE IF NOT EXISTS"), 3)
        self.assertIn("FINANCIAL_DISCLOSURE", upper)
        self.assertIn("FINANCIAL_OBSERVATION", upper)
        self.assertIn("RATING_FINANCIAL_INPUT", upper)
        self.assertNotIn("INSERT INTO", upper)
        self.assertNotIn("UPDATE ", upper)
