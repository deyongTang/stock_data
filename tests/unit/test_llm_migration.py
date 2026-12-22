"""0004 迁移与不可变账本测试（任务单必测第 1/10 类）。

0004 纯 DDL、新库/在线副本迁移不改旧表行数与逻辑哈希；五张表 UPDATE/DELETE 被拒、
失败事务可回滚、不留残行。全部临时库 + 离线 fixture。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from tests.helpers.llm_fixture import (
    build_and_register_all,
    connect,
    create_seeded_db,
    make_payload,
)

from migrations.runner import apply, status

from astock.llm import import_payload

LEDGER_TABLES = (
    "llm_evidence_packet", "llm_analysis_run", "llm_stock_analysis",
    "llm_horizon_forecast", "llm_evidence_reference",
)


def _logical_hash_of_tables(conn, tables):
    digest = hashlib.sha256()
    for table in sorted(tables):
        rows = conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
        digest.update(table.encode("utf-8"))
        digest.update(repr(len(rows)).encode("utf-8"))
        for row in rows:
            digest.update(repr(tuple(row)).encode("utf-8"))
    return digest.hexdigest()


def _user_tables(conn):
    return [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' AND name != 'schema_migrations'"
        )
    ]


class LlmMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    # ── 第 1 类：0004 纯 DDL，新库/在线副本迁移不改旧表 ──────────
    def test_0004_is_pure_ddl_with_five_tables_and_triggers(self):
        sql = (ROOT / "migrations" / "0004_add_llm_prediction_ledger.sql").read_text(encoding="utf-8")
        upper = sql.upper()
        self.assertEqual(upper.count("CREATE TABLE IF NOT EXISTS"), 5)
        for table in LEDGER_TABLES:
            self.assertIn(table.upper(), upper)
        self.assertIn("CREATE TRIGGER IF NOT EXISTS", upper)
        self.assertEqual(upper.count("CREATE TRIGGER IF NOT EXISTS"), 10)
        # 纯 DDL：只允许 CREATE（TABLE/INDEX/TRIGGER），不允许任何数据修改语句
        self.assertNotIn("INSERT INTO", upper)
        import re
        self.assertIsNone(re.search(r"UPDATE\s+\w+\s+SET", upper))
        self.assertIsNone(re.search(r"DELETE\s+FROM", upper))

    def test_new_db_migration_applies_and_records_four_versions(self):
        db = self.root / "new.db"
        sqlite3.connect(db).close()
        apply(db, ROOT / "migrations")
        conn = sqlite3.connect(db)
        try:
            self.assertEqual([v for v, *_ in conn.execute("SELECT version FROM schema_migrations")], [1, 2, 3, 4])
            self.assertEqual(sorted(set(_user_tables(conn)) & set(LEDGER_TABLES)), sorted(LEDGER_TABLES))
        finally:
            conn.close()
        self.assertEqual([m.version for m, s in status(db, ROOT / "migrations") if s == "applied"], [1, 2, 3, 4])

    def test_online_copy_migration_does_not_change_legacy_table_logical_hash(self):
        db = self.root / "online.db"
        create_seeded_db(db)
        conn = connect(db)
        try:
            legacy_tables = [
                name for name in _user_tables(conn)
                if not name.startswith("llm_") and name != "schema_migrations"
            ]
            before = _logical_hash_of_tables(conn, legacy_tables)
            # 迁移前快照每张旧表的行数（返修前该断言把迁移后的查询与自身比较，是无效率断言）
            before_counts = {
                table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in legacy_tables
            }
        finally:
            conn.close()
        apply(db, ROOT / "migrations")
        conn = connect(db)
        try:
            after = _logical_hash_of_tables(conn, legacy_tables)
            # 旧业务表逻辑哈希完全不变（0004 只加表，不回填、不动旧数据）
            self.assertEqual(before, after)
            # 旧表行数与迁移前快照逐一一致
            for table in legacy_tables:
                self.assertEqual(
                    conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0],
                    before_counts[table],
                )
        finally:
            conn.close()

    def test_schema_sql_matches_0004_for_five_tables_and_triggers(self):
        schema = (ROOT / "schema.sql").read_text(encoding="utf-8")
        for table in LEDGER_TABLES:
            self.assertIn(f"CREATE TABLE IF NOT EXISTS {table} (", schema)
        self.assertEqual(schema.count("CREATE TRIGGER IF NOT EXISTS trg_llm_"), 10)

    # ── 第 10 类：五张表 UPDATE/DELETE 被拒，事务可回滚不留残行 ──
    def _seed_all_ledger_tables(self, db, codes):
        conn = connect(db)
        packets = build_and_register_all(conn, codes)
        payload = make_payload(codes, packets, agent="claude_code", run_key="run-immutable")
        import_payload(conn, payload, hot_pool_codes=codes)
        return conn

    def test_update_and_delete_blocked_on_all_five_tables(self):
        db = self.root / "immutable.db"
        codes = create_seeded_db(db)
        conn = self._seed_all_ledger_tables(db, codes)
        try:
            for table in LEDGER_TABLES:
                for statement in (f"UPDATE {table} SET {self._writable_column(table)}='x'",
                                  f"DELETE FROM {table}"):
                    before = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    with self.assertRaises(sqlite3.DatabaseError) as ctx:
                        conn.execute(statement)
                    self.assertIn("不可变", str(ctx.exception))
                    conn.rollback()
                    self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], before)
        finally:
            conn.close()

    def test_failed_transaction_rolls_back_without_residual_rows(self):
        db = self.root / "rollback.db"
        codes = create_seeded_db(db)
        conn = self._seed_all_ledger_tables(db, codes)
        try:
            before = conn.execute("SELECT COUNT(*) FROM llm_analysis_run").fetchone()[0]
            conn.execute("BEGIN")
            conn.execute(
                "INSERT INTO llm_analysis_run(run_key,agent_name,provider,model_name,model_version,prompt_version,"
                "evidence_as_of,generated_at,scope_codes_json,raw_payload_json,payload_hash)"
                " VALUES('tmp','claude_code','p','m','v','pv','2026-08-03','2026-08-03','[]','{}','abc')"
            )
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("DELETE FROM llm_evidence_packet")
            conn.rollback()
            # 事务整体回滚：临时插入与任何修改都不留残行
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM llm_analysis_run").fetchone()[0], before)
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM llm_analysis_run WHERE run_key='tmp'").fetchone())
        finally:
            conn.close()

    def test_idempotent_packet_registration_does_not_trip_update_trigger(self):
        db = self.root / "idem.db"
        codes = create_seeded_db(db)
        conn = connect(db)
        try:
            packets = build_and_register_all(conn, codes)
            count = conn.execute("SELECT COUNT(*) FROM llm_evidence_packet").fetchone()[0]
            self.assertEqual(count, 25)
            build_and_register_all(conn, codes)  # 第二次：ON CONFLICT DO NOTHING，不触发 UPDATE 触发器
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM llm_evidence_packet").fetchone()[0], 25)
        finally:
            conn.close()

    @staticmethod
    def _writable_column(table):
        return {
            "llm_evidence_packet": "canonical_json",
            "llm_analysis_run": "model_name",
            "llm_stock_analysis": "thesis",
            "llm_horizon_forecast": "confidence",
            "llm_evidence_reference": "claim",
        }[table]


if __name__ == "__main__":
    unittest.main()
