"""llm-rating-v1 严格导入器测试（任务单必测第 7/8/9 类）。

packet 哈希或证据引用错误时整批零写入、导入幂等、同 run 不同 payload 拒绝、
Claude Code / Codex 对同批 packet 独立导入且不覆盖。
全部临时库 + 离线 fixture。
"""

from __future__ import annotations

import copy
import json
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

from astock.llm import ProtocolError, import_payload, import_payload_file
from astock.llm.importer import assert_scope_matches

AS_OF = "2026-08-03"
LEDGER_TABLES = (
    "llm_analysis_run", "llm_stock_analysis", "llm_horizon_forecast", "llm_evidence_reference",
)


def _zero_counts(conn):
    return {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in LEDGER_TABLES
    }


class LlmImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / "import.db"
        self.codes = create_seeded_db(self.db, as_of=AS_OF)
        self.conn = connect(self.db)
        self.packets = build_and_register_all(self.conn, self.codes, as_of=AS_OF)

    def tearDown(self):
        self.conn.close()
        self.temp.cleanup()

    # ── 成功导入 + 五张表落库 ─────────────────────────────────
    def test_import_records_all_five_ledger_tables(self):
        payload = make_payload(self.codes, self.packets, agent="claude_code", run_key="run-claude-1")
        result = import_payload(self.conn, payload, hot_pool_codes=self.codes)
        self.assertEqual(result["status"], "imported")
        self.assertEqual(result["count"], 25)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM llm_analysis_run").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM llm_stock_analysis").fetchone()[0], 25)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM llm_horizon_forecast").fetchone()[0], 75)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM llm_evidence_reference").fetchone()[0], 50)
        # 三周期 + 证据引用查询
        row = self.conn.execute(
            """SELECT f.horizon_days, f.direction FROM llm_horizon_forecast f
               JOIN llm_stock_analysis a USING(analysis_id) JOIN llm_analysis_run r USING(run_id)
               WHERE r.run_key='run-claude-1' AND a.code='600519' ORDER BY f.horizon_days"""
        ).fetchall()
        self.assertEqual([r["horizon_days"] for r in row], [5, 20, 60])
        refs = self.conn.execute(
            """SELECT reference_order, evidence_id FROM llm_evidence_reference
               JOIN llm_stock_analysis USING(analysis_id) JOIN llm_analysis_run USING(run_id)
               WHERE run_key='run-claude-1' AND code='600519' ORDER BY reference_order"""
        ).fetchall()
        self.assertEqual(len(refs), 2)

    # ── 第 8 类：导入幂等；同 run 不同 payload 拒绝 ─────────────
    def test_reimport_same_payload_is_idempotent(self):
        payload = make_payload(self.codes, self.packets, agent="claude_code", run_key="run-claude-1")
        first = import_payload(self.conn, payload, hot_pool_codes=self.codes)
        before = _zero_counts(self.conn)
        second = import_payload(self.conn, payload, hot_pool_codes=self.codes)
        self.assertEqual(second["status"], "already_imported")
        self.assertEqual(second["run_id"], first["run_id"])
        self.assertEqual(_zero_counts(self.conn), before)

    def test_same_run_key_different_payload_rejected_zero_write(self):
        payload = make_payload(self.codes, self.packets, agent="claude_code", run_key="run-claude-1")
        import_payload(self.conn, payload, hot_pool_codes=self.codes)
        changed = json.loads(json.dumps(payload))
        changed["analyses"][0]["thesis"] = "改过的多头逻辑"
        with self.assertRaisesRegex(ProtocolError, "已存在且 payload 不同"):
            import_payload(self.conn, changed, hot_pool_codes=self.codes)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM llm_analysis_run").fetchone()[0], 1)

    # ── 第 7 类：packet 哈希或证据引用错误 → 整批零写入 ─────────
    def test_unknown_packet_hash_zero_write(self):
        payload = make_payload(self.codes, self.packets, agent="claude_code", run_key="run-claude-1")
        payload["analyses"][0]["evidence_packet_sha256"] = "0" * 64
        before = _zero_counts(self.conn)
        with self.assertRaisesRegex(ProtocolError, "哈希不匹配"):
            import_payload(self.conn, payload, hot_pool_codes=self.codes)
        self.assertEqual(_zero_counts(self.conn), before)

    def test_evidence_reference_not_in_packet_zero_write(self):
        payload = make_payload(self.codes, self.packets, agent="claude_code", run_key="run-claude-1")
        payload["analyses"][0]["evidence_references"] = [
            {"evidence_id": "quote:600519:1990-01-01", "claim": "不存在的证据"},
        ]
        before = _zero_counts(self.conn)
        with self.assertRaisesRegex(ProtocolError, "不存在的 evidence_id"):
            import_payload(self.conn, payload, hot_pool_codes=self.codes)
        self.assertEqual(_zero_counts(self.conn), before)

    def test_import_does_not_trust_stored_hash_column(self):
        # 用 SQL 直接插入"哈希列与内容不符"的伪造 packet 行（绕过 register_packet 反向校验），
        # 证明导入器不盲信数据库哈希列，会对已存 JSON 重算校验。
        forged_hash = "0" * 64
        with self.conn:
            self.conn.execute(
                "INSERT INTO llm_evidence_packet(code,evidence_as_of,schema_version,canonical_json,canonical_hash)"
                " VALUES(?,?,?,?,?)",
                ("600519", AS_OF, "llm-evidence-packet-v1", self.packets["600519"].canonical_json, forged_hash),
            )
        payload = make_payload(self.codes, self.packets, agent="claude_code", run_key="run-forged")
        for analysis in payload["analyses"]:
            if analysis["code"] == "600519":
                analysis["evidence_packet_sha256"] = forged_hash
        before = _zero_counts(self.conn)
        with self.assertRaisesRegex(ProtocolError, "已存证据包校验失败"):
            import_payload(self.conn, payload, hot_pool_codes=self.codes)
        self.assertEqual(_zero_counts(self.conn), before)

    def test_scope_mismatch_zero_write(self):
        payload = make_payload(self.codes, self.packets, agent="claude_code", run_key="run-claude-1")
        payload["scope_codes"] = payload["scope_codes"][:-1]
        before = _zero_counts(self.conn)
        with self.assertRaisesRegex(ProtocolError, "完全一致"):
            import_payload(self.conn, payload, hot_pool_codes=self.codes)
        self.assertEqual(_zero_counts(self.conn), before)

    def test_protocol_failure_leaves_no_partial_rows(self):
        payload = make_payload(self.codes, self.packets, agent="claude_code", run_key="run-claude-1")
        payload["analyses"][5]["max_position_pct"] = 101
        before = _zero_counts(self.conn)
        with self.assertRaisesRegex(ProtocolError, "max_position_pct"):
            import_payload(self.conn, payload, hot_pool_codes=self.codes)
        self.assertEqual(_zero_counts(self.conn), before)

    # ── 第 9 类：Claude Code / Codex 独立导入且不覆盖 ──────────
    def test_dual_model_independent_import_no_overwrite(self):
        claude = make_payload(self.codes, self.packets, agent="claude_code", run_key="run-claude-20260803")
        codex = make_payload(self.codes, self.packets, agent="codex", run_key="run-codex-20260803")
        claude_result = import_payload(self.conn, claude, hot_pool_codes=self.codes)
        codex_result = import_payload(self.conn, codex, hot_pool_codes=self.codes)
        self.assertEqual(codex_result["status"], "imported")
        self.assertNotEqual(claude_result["run_id"], codex_result["run_id"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM llm_analysis_run").fetchone()[0], 2)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM llm_stock_analysis").fetchone()[0], 50)
        agents = {
            row[0]
            for row in self.conn.execute("SELECT agent_name FROM llm_analysis_run ORDER BY run_id")
        }
        self.assertEqual(agents, {"claude_code", "codex"})
        # 每只股票在每次运行下恰好一条（UNIQUE(run_id, code)），互不覆盖
        duplicates = self.conn.execute(
            "SELECT run_id, code, COUNT(*) AS n FROM llm_stock_analysis GROUP BY run_id, code HAVING n > 1"
        ).fetchall()
        self.assertEqual(duplicates, [])

    def test_claude_result_unchanged_after_codex_import(self):
        claude = make_payload(self.codes, self.packets, agent="claude_code", run_key="run-claude-20260803")
        import_payload(self.conn, claude, hot_pool_codes=self.codes)
        claude_analysis_ids = self.conn.execute(
            "SELECT code FROM llm_stock_analysis WHERE run_id=(SELECT run_id FROM llm_analysis_run WHERE run_key='run-claude-20260803')"
        ).fetchall()
        codex = make_payload(self.codes, self.packets, agent="codex", run_key="run-codex-20260803")
        import_payload(self.conn, codex, hot_pool_codes=self.codes)
        after = self.conn.execute(
            "SELECT code FROM llm_stock_analysis WHERE run_id=(SELECT run_id FROM llm_analysis_run WHERE run_key='run-claude-20260803')"
        ).fetchall()
        self.assertEqual([r["code"] for r in claude_analysis_ids], [r["code"] for r in after])

    # ── 纯 JSON 文件导入 ──────────────────────────────────────
    def test_import_payload_file_roundtrip(self):
        payload = make_payload(self.codes, self.packets, agent="codex", run_key="run-codex-file")
        path = self.root / "codex.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        result = import_payload_file(self.conn, path, hot_pool_codes=self.codes)
        self.assertEqual(result["status"], "imported")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM llm_analysis_run").fetchone()[0], 1)

    def test_non_json_file_rejected(self):
        path = self.root / "notjson.json"
        path.write_text("this is { not json", encoding="utf-8")
        with self.assertRaisesRegex(ProtocolError, "纯 JSON"):
            import_payload_file(self.conn, path, hot_pool_codes=self.codes)


if __name__ == "__main__":
    unittest.main()
