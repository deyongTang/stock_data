"""统一证据包构建测试（任务单必测第 2/3/4/5 类）。

25 只配置严格校验、同截面生成与登记幂等、未来数据不入包、财务披露/首观察日等于
截面不可用、日期分日展示/缺失明示、概念非 PIT、规则评级只是基线。
全部临时库 + 离线 fixture。
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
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

from astock.financial.observations import observe_financial_values, upsert_disclosure
from astock.llm import PacketBuildError, PacketIntegrityError, canonical_hash, canonical_json, register_packet
from astock.llm.packet import assert_required_tables, build_stock_packet
from astock.llm.pool import load_hot_pool

AS_OF = "2026-08-03"


class LlmEvidencePacketTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / "fixture.db"
        self.codes = create_seeded_db(self.db, as_of=AS_OF)
        self.conn = connect(self.db)

    def tearDown(self):
        self.conn.close()
        self.temp.cleanup()

    # ── 第 2 类：25 只配置严格校验 ─────────────────────────────
    def test_hot_pool_config_has_25_codes_in_order(self):
        self.assertEqual(len(self.codes), 25)
        self.assertEqual(len(set(self.codes)), 25)
        self.assertEqual(self.codes, load_hot_pool())

    def test_hot_pool_config_duplicate_codes_rejected(self):
        path = self.root / "dup_pool.json"
        path.write_text(json.dumps({"codes": ["600519", "600519", "000001"]}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "重复代码"):
            load_hot_pool(path)

    def test_hot_pool_config_bad_code_rejected(self):
        path = self.root / "bad_pool.json"
        path.write_text(json.dumps({"codes": ["600519", "abc123"]}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "6 位数字"):
            load_hot_pool(path)

    def test_hot_pool_config_empty_rejected(self):
        path = self.root / "empty_pool.json"
        path.write_text(json.dumps({"codes": []}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "非空"):
            load_hot_pool(path)

    # ── 第 3 类：同截面生成与登记幂等 ──────────────────────────
    def test_generation_deterministic_and_registration_idempotent(self):
        first = build_stock_packet(self.conn, code="600519", evidence_as_of=AS_OF,
                                   generated_at="2026-08-03 20:00:00")
        second = build_stock_packet(self.conn, code="600519", evidence_as_of=AS_OF,
                                    generated_at="2026-08-03 23:00:00")
        self.assertEqual(first.canonical_hash, second.canonical_hash)
        self.assertEqual(first.canonical_json, second.canonical_json)
        # created_at 不参与哈希：不同 generated_at 但内容相同 → 同哈希
        packets = build_and_register_all(self.conn, self.codes, as_of=AS_OF)
        count = self.conn.execute("SELECT COUNT(*) FROM llm_evidence_packet").fetchone()[0]
        self.assertEqual(count, 25)
        build_and_register_all(self.conn, self.codes, as_of=AS_OF)  # 重复登记幂等
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM llm_evidence_packet").fetchone()[0], 25)
        self.assertEqual(packets["600519"].packet["canonical_sha256"],
                         self.conn.execute(
                             "SELECT canonical_hash FROM llm_evidence_packet WHERE code='600519' AND evidence_as_of=?",
                             (AS_OF,)).fetchone()[0])

    # ── 第 4 类：未来数据不入包；等于截面不可用 ─────────────────
    def test_future_data_excluded_from_packet(self):
        packet = build_stock_packet(self.conn, code="600519", evidence_as_of=AS_OF,
                                    generated_at="2026-08-03 20:00:00").packet
        quotes = packet["sections"]["quotes_60d"]["rows"]
        self.assertTrue(all(row["trade_date"] <= AS_OF for row in quotes))
        self.assertEqual(len(quotes), 60)
        news = packet["sections"]["news"]
        self.assertTrue(all(row["publish_time"][:10] <= AS_OF for row in news))
        self.assertEqual(packet["data_dates"]["quotes_as_of"], AS_OF)

    def test_financial_disclosure_or_first_observed_equal_to_as_of_not_eligible(self):
        # 报告期更新（2026-06-30），披露日与首观察日都等于截面 → 双重不合格
        with self.conn:
            upsert_disclosure(
                self.conn, code="600519", report_date="2026-06-30", disclosure_date=AS_OF,
                date_quality="actual", date_source="fixture", observed_at="2026-08-03 09:00:00",
            )
            observe_financial_values(
                self.conn, code="600519", report_date="2026-06-30",
                values={"eps": 2.0, "roe": 15.0, "debt_ratio": 25.0},
                data_source="fixture", observed_at="2026-08-03 09:00:00",
            )
        financial = build_stock_packet(self.conn, code="600519", evidence_as_of=AS_OF,
                                       generated_at="2026-08-03 20:00:00").packet["sections"]["financial_observation"]
        self.assertEqual(financial["report_date"], "2026-03-31")  # 回退到更早的合格观察

    def test_future_report_period_not_eligible(self):
        # 披露截止日在截面之后 → 不可用，选数不得使用全表最大报告期
        with self.conn:
            upsert_disclosure(
                self.conn, code="600519", report_date="2026-06-30", disclosure_date="2026-08-31",
                date_quality="estimated_deadline", date_source="fixture", observed_at="2026-08-03 10:00:00",
            )
            observe_financial_values(
                self.conn, code="600519", report_date="2026-06-30",
                values={"eps": 2.0, "roe": 15.0, "debt_ratio": 25.0},
                data_source="fixture", observed_at="2026-08-03 10:00:00",
            )
        financial = build_stock_packet(self.conn, code="600519", evidence_as_of=AS_OF,
                                       generated_at="2026-08-03 20:00:00").packet["sections"]["financial_observation"]
        self.assertEqual(financial["report_date"], "2026-03-31")

    # ── 第 5 类：日期分日展示 / 缺失明示 / 概念非 PIT / 规则只是基线 ──
    def test_data_dates_break_out_each_category(self):
        packet = build_stock_packet(self.conn, code="600519", evidence_as_of=AS_OF,
                                    generated_at="2026-08-03 20:00:00").packet
        dates = packet["data_dates"]
        self.assertEqual(dates["quotes_as_of"], AS_OF)
        self.assertEqual(dates["financial_disclosure_date"], "2026-04-25")
        self.assertEqual(dates["financial_first_observed_at"], "2026-04-26 10:00:00")
        self.assertEqual(dates["valuation_as_of"], AS_OF)
        self.assertEqual(dates["capital_flow_eastmoney_as_of"], AS_OF)
        self.assertEqual(dates["capital_flow_sina_as_of"], AS_OF)
        self.assertEqual(dates["rule_rating_as_of"], "2026-08-01")
        self.assertFalse(dates["concepts_are_point_in_time"])

    def test_missing_data_is_explicit_but_packet_still_generated(self):
        with self.conn:
            self.conn.execute("INSERT INTO stock_basic(code,name) VALUES('600001','空数据股')")
        packet = build_stock_packet(self.conn, code="600001", evidence_as_of=AS_OF,
                                    generated_at="2026-08-03 20:00:00").packet
        self.assertIn("quotes_60d", packet["missing_data"])
        self.assertIn("financial_observation", packet["missing_data"])
        self.assertIn("capital_flow_eastmoney", packet["missing_data"])
        self.assertIn("rule_rating", packet["missing_data"])
        self.assertEqual(packet["sections"]["financial_observation"], None)
        self.assertEqual(packet["canonical_sha256"], packet["canonical_sha256"])

    def test_concepts_marked_point_in_time_false_and_rule_rating_baseline(self):
        packet = build_stock_packet(self.conn, code="600519", evidence_as_of=AS_OF,
                                    generated_at="2026-08-03 20:00:00").packet
        self.assertTrue(all(concept["point_in_time"] is False for concept in packet["sections"]["concepts"]))
        rating = packet["sections"]["rule_rating"]
        self.assertEqual(rating["role"], "baseline_not_final_rating")
        self.assertEqual(rating["rate_date"], "2026-08-01")

    def test_quotes_include_lineage(self):
        packet = build_stock_packet(self.conn, code="600519", evidence_as_of=AS_OF,
                                    generated_at="2026-08-03 20:00:00").packet
        row = packet["sections"]["quotes_60d"]["rows"][-1]
        self.assertEqual(row["lineage"]["ohlcv_source"], "腾讯历史 qfq")
        self.assertEqual(row["lineage"]["price_adjustment"], "qfq")

    # ── fail-closed：库/表非法整批关闭 ───────────────────────────
    def test_build_fails_closed_when_required_table_missing(self):
        path = self.root / "partial.db"
        setup = sqlite3.connect(path)
        try:
            setup.executescript("""
                CREATE TABLE stock_basic (code TEXT PRIMARY KEY, name TEXT);
                CREATE TABLE daily_quote (code TEXT, trade_date TEXT);
            """)
        finally:
            setup.close()
        conn = connect(path)
        try:
            with self.assertRaisesRegex(PacketBuildError, "缺少证据包所需表"):
                assert_required_tables(conn)
        finally:
            conn.close()

    def test_build_fails_closed_on_unknown_code(self):
        with self.assertRaisesRegex(PacketBuildError, "不存在代码"):
            build_stock_packet(self.conn, code="999999", evidence_as_of=AS_OF,
                               generated_at="2026-08-03 20:00:00")

    def test_build_fails_closed_on_invalid_as_of(self):
        with self.assertRaisesRegex(PacketBuildError, "evidence_as_of"):
            build_stock_packet(self.conn, code="600519", evidence_as_of="2026-13-40",
                               generated_at="2026-08-03 20:00:00")

    # ── P0-1：证据包反向校验（哈希 / canonical 文本 / 列元数据一致）──
    def test_register_packet_forged_hash_zero_write(self):
        built = build_stock_packet(self.conn, code="600519", evidence_as_of=AS_OF,
                                   generated_at="2026-08-03 20:00:00")
        with self.assertRaisesRegex(PacketIntegrityError, "哈希不一致"):
            register_packet(
                self.conn, code="600519", evidence_as_of=AS_OF,
                canonical_json_text=built.canonical_json, canonical_hash="0" * 64,
            )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM llm_evidence_packet").fetchone()[0], 0)

    def test_register_packet_metadata_mismatch_zero_write(self):
        built = build_stock_packet(self.conn, code="600519", evidence_as_of=AS_OF,
                                   generated_at="2026-08-03 20:00:00")
        parsed = json.loads(built.canonical_json)
        parsed["code"] = "600001"  # JSON 内 code 与表字段 code 不一致
        forged = canonical_json(parsed)
        with self.assertRaisesRegex(PacketIntegrityError, "与表字段"):
            register_packet(
                self.conn, code="600519", evidence_as_of=AS_OF,
                canonical_json_text=forged, canonical_hash=canonical_hash(parsed),
            )
        parsed = json.loads(built.canonical_json)
        parsed["schema_version"] = "llm-evidence-packet-v9"
        forged = canonical_json(parsed)
        with self.assertRaisesRegex(PacketIntegrityError, "与表字段"):
            register_packet(
                self.conn, code="600519", evidence_as_of=AS_OF,
                canonical_json_text=forged, canonical_hash=canonical_hash(parsed),
            )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM llm_evidence_packet").fetchone()[0], 0)

    def test_register_packet_non_canonical_text_rejected(self):
        built = build_stock_packet(self.conn, code="600519", evidence_as_of=AS_OF,
                                   generated_at="2026-08-03 20:00:00")
        pretty = json.dumps(json.loads(built.canonical_json), ensure_ascii=False, indent=2)
        with self.assertRaisesRegex(PacketIntegrityError, "不是 canonical JSON"):
            register_packet(
                self.conn, code="600519", evidence_as_of=AS_OF,
                canonical_json_text=pretty, canonical_hash=canonical_hash(json.loads(pretty)),
            )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM llm_evidence_packet").fetchone()[0], 0)

    # ── P0-4：热门池锁死 25 只 ─────────────────────────────────
    def test_hot_pool_config_exact_size_enforced(self):
        cases = {
            24: self.codes[:24],
            26: self.codes[:25] + ["000009"],
            1: ["600519"],
        }
        for size, codes in cases.items():
            path = self.root / f"pool{size}.json"
            path.write_text(json.dumps({"codes": codes}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "恰好 25 只"):
                load_hot_pool(path, expected_size=25)

    def test_build_cli_fails_before_output_and_db_write_for_bad_pool_size(self):
        # P0-4：1/24/26 只配置在创建输出目录和写库前失败
        db = self.root / "cli_build.db"
        create_seeded_db(db)
        bad_pools = {
            1: ["600519"],
            24: self.codes[:24],
            26: self.codes[:25] + ["000009"],
        }
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        for size, codes in bad_pools.items():
            pool = self.root / f"pool{size}.json"
            pool.write_text(json.dumps({"codes": codes}), encoding="utf-8")
            out = self.root / f"out{size}"
            result = subprocess.run(
                [sys.executable, "legacy/build_llm_evidence_packets.py",
                 "--db", str(db), "--as-of", AS_OF, "--output", str(out), "--pool", str(pool)],
                cwd=ROOT, env=env, text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("恰好 25 只", result.stderr)
            self.assertFalse(out.exists())  # 输出目录在任何写入前未创建
        conn = connect(db)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM llm_evidence_packet").fetchone()[0], 0)
        finally:
            conn.close()

    def test_import_cli_fails_before_db_write_for_bad_pool_size(self):
        # P0-4：1/24/26 只配置在写库前失败
        db = self.root / "cli_import.db"
        codes = create_seeded_db(db)
        conn = connect(db)
        packets = build_and_register_all(conn, codes)
        payload = make_payload(codes, packets, agent="claude_code", run_key="run-cli-1")
        input_path = self.root / "cli.json"
        input_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        conn.close()
        bad_pools = {
            1: ["600519"],
            24: codes[:24],
            26: codes[:25] + ["000009"],
        }
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        for size, pool_codes in bad_pools.items():
            pool = self.root / f"pool{size}.json"
            pool.write_text(json.dumps({"codes": pool_codes}), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, "legacy/import_llm_ratings.py",
                 "--db", str(db), "--input", str(input_path), "--pool", str(pool)],
                cwd=ROOT, env=env, text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("恰好 25 只", result.stderr)
        conn = connect(db)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM llm_analysis_run").fetchone()[0], 0)
        finally:
            conn.close()

    def test_partial_scope_cli_requires_explicit_flag_and_then_succeeds(self):
        db = self.root / "partial.db"
        codes = create_seeded_db(db)
        selected = codes[:3]
        pool = self.root / "partial_pool.json"
        pool.write_text(json.dumps({"codes": selected}), encoding="utf-8")
        output = self.root / "partial_packets"
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        build = subprocess.run(
            [
                sys.executable, "legacy/build_llm_evidence_packets.py",
                "--db", str(db), "--as-of", AS_OF, "--output", str(output),
                "--pool", str(pool), "--allow-partial-scope",
            ],
            cwd=ROOT, env=env, text=True, capture_output=True, check=False,
        )
        self.assertEqual(build.returncode, 0, build.stderr)
        manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["codes"], selected)

        conn = connect(db)
        try:
            packets = {}
            for code in selected:
                row = conn.execute(
                    "SELECT canonical_json, canonical_hash FROM llm_evidence_packet "
                    "WHERE code=? AND evidence_as_of=?",
                    (code, AS_OF),
                ).fetchone()
                packets[code] = type(
                    "Packet",
                    (),
                    {
                        "canonical_hash": row["canonical_hash"],
                        "packet": json.loads(row["canonical_json"]),
                    },
                )()
            payload = make_payload(selected, packets, agent="codex", run_key="run-partial-cli")
        finally:
            conn.close()
        input_path = self.root / "partial.json"
        input_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        imported = subprocess.run(
            [
                sys.executable, "legacy/import_llm_ratings.py",
                "--db", str(db), "--input", str(input_path),
                "--pool", str(pool), "--allow-partial-scope",
            ],
            cwd=ROOT, env=env, text=True, capture_output=True, check=False,
        )
        self.assertEqual(imported.returncode, 0, imported.stderr)
        conn = connect(db)
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM llm_stock_analysis").fetchone()[0],
                len(selected),
            )
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
