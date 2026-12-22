"""llm-rating-v1 协议 fail-closed 校验测试（任务单必测第 6 类）。

未知字段、周期错误、越界值、无效方向、重复代码、Markdown fence 全部拒绝；
canonical 哈希确定性与数值归一。
"""

from __future__ import annotations

import copy
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from astock.llm import ProtocolError
from astock.llm.canonical import canonical_hash, canonical_json, collect_evidence_ids
from astock.llm.importer import assert_scope_matches, import_payload_file
from astock.llm.protocol import validate_payload

_SHA = "a" * 64


def _valid_analysis(code: str) -> dict:
    return {
        "code": code,
        "evidence_packet_sha256": _SHA,
        "overall_direction": "long",
        "thesis": "龙头稳增",
        "bear_case": "估值偏高",
        "catalysts": ["行业回暖"],
        "risks": ["政策风险"],
        "entry_condition": "突破平台",
        "invalidation_condition": "跌破止损",
        "exit_condition": "达到目标位",
        "max_position_pct": 5,
        "forecasts": [
            {"horizon_days": 5, "direction": "up", "expected_return_low_pct": 1,
             "expected_return_high_pct": 3, "confidence": 0.6},
            {"horizon_days": 20, "direction": "up", "expected_return_low_pct": 3,
             "expected_return_high_pct": 8, "confidence": 0.5},
            {"horizon_days": 60, "direction": "up", "expected_return_low_pct": 5,
             "expected_return_high_pct": 15, "confidence": 0.4},
        ],
        "evidence_references": [
            {"evidence_id": f"quote:{code}:2026-08-03", "claim": "收盘价"},
        ],
    }


def _valid_payload(agent: str = "claude_code", run_key: str = "run-1", codes=("600519", "000001")) -> dict:
    return {
        "schema_version": "llm-rating-v1",
        "run_key": run_key,
        "agent_name": agent,
        "provider": "anthropic",
        "model_name": "claude-sonnet-5",
        "model_version": "2026-08",
        "prompt_version": "prompt-v1",
        "evidence_as_of": "2026-08-03",
        "generated_at": "2026-08-03 22:00:00",
        "scope_codes": list(codes),
        "analyses": [_valid_analysis(code) for code in codes],
    }


class LlmProtocolTests(unittest.TestCase):
    def test_valid_payload_passes(self):
        validate_payload(_valid_payload())

    def test_unknown_top_level_field_rejected(self):
        payload = _valid_payload()
        payload["chain_of_thought"] = "hidden"
        with self.assertRaisesRegex(ProtocolError, "未知字段"):
            validate_payload(payload)

    def test_wrong_schema_version_rejected(self):
        payload = _valid_payload()
        payload["schema_version"] = "llm-rating-v2"
        with self.assertRaisesRegex(ProtocolError, "schema_version"):
            validate_payload(payload)

    def test_bad_agent_name_rejected(self):
        payload = _valid_payload()
        payload["agent_name"] = "gpt5"
        with self.assertRaisesRegex(ProtocolError, "agent_name"):
            validate_payload(payload)

    def test_top_level_list_rejected(self):
        with self.assertRaisesRegex(ProtocolError, "顶层必须是单个对象"):
            validate_payload([_valid_payload()])

    def test_duplicate_analysis_codes_rejected(self):
        payload = _valid_payload()
        payload["analyses"].append(payload["analyses"][0])
        with self.assertRaisesRegex(ProtocolError, "重复代码"):
            validate_payload(payload)

    def test_analysis_codes_mismatch_scope_rejected(self):
        payload = _valid_payload()
        payload["analyses"][0]["code"] = "600519"
        payload["analyses"][1]["code"] = "600036"
        payload["scope_codes"] = ["600519", "000001"]
        with self.assertRaisesRegex(ProtocolError, "完全一致"):
            validate_payload(payload)

    def test_unknown_stock_field_rejected(self):
        payload = _valid_payload()
        payload["analyses"][0]["hidden_reasoning"] = "secret"
        with self.assertRaisesRegex(ProtocolError, "未知字段"):
            validate_payload(payload)

    def test_invalid_overall_direction_rejected(self):
        payload = _valid_payload()
        payload["analyses"][0]["overall_direction"] = "buy"
        with self.assertRaisesRegex(ProtocolError, "overall_direction"):
            validate_payload(payload)

    def test_bad_evidence_packet_hash_rejected(self):
        payload = _valid_payload()
        payload["analyses"][0]["evidence_packet_sha256"] = "zz"
        with self.assertRaisesRegex(ProtocolError, "evidence_packet_sha256"):
            validate_payload(payload)

    def test_max_position_out_of_range_rejected(self):
        payload = _valid_payload()
        payload["analyses"][0]["max_position_pct"] = 120
        with self.assertRaisesRegex(ProtocolError, "max_position_pct"):
            validate_payload(payload)
        payload = _valid_payload()
        payload["analyses"][0]["max_position_pct"] = -1
        with self.assertRaisesRegex(ProtocolError, "max_position_pct"):
            validate_payload(payload)

    def test_wrong_horizon_days_rejected(self):
        payload = _valid_payload()
        payload["analyses"][0]["forecasts"][1]["horizon_days"] = 10
        with self.assertRaisesRegex(ProtocolError, "5/20/60"):
            validate_payload(payload)

    def test_forecast_missing_horizon_rejected(self):
        payload = _valid_payload()
        payload["analyses"][0]["forecasts"] = payload["analyses"][0]["forecasts"][:2]
        with self.assertRaisesRegex(ProtocolError, "恰好 3 项"):
            validate_payload(payload)

    def test_forecast_duplicate_horizon_rejected(self):
        payload = _valid_payload()
        payload["analyses"][0]["forecasts"][1]["horizon_days"] = 5
        with self.assertRaisesRegex(ProtocolError, "互不相同"):
            validate_payload(payload)

    def test_low_gt_high_rejected(self):
        payload = _valid_payload()
        forecast = payload["analyses"][0]["forecasts"][0]
        forecast["expected_return_low_pct"], forecast["expected_return_high_pct"] = 8, 3
        with self.assertRaisesRegex(ProtocolError, "expected_return_low_pct"):
            validate_payload(payload)

    def test_confidence_out_of_range_rejected(self):
        payload = _valid_payload()
        payload["analyses"][0]["forecasts"][0]["confidence"] = 1.5
        with self.assertRaisesRegex(ProtocolError, "confidence"):
            validate_payload(payload)

    def test_invalid_forecast_direction_rejected(self):
        payload = _valid_payload()
        payload["analyses"][0]["forecasts"][0]["direction"] = "sideways"
        with self.assertRaisesRegex(ProtocolError, "forecast 方向"):
            validate_payload(payload)

    def test_bad_evidence_as_of_rejected(self):
        payload = _valid_payload()
        payload["evidence_as_of"] = "2026-08-32"
        with self.assertRaisesRegex(ProtocolError, "evidence_as_of"):
            validate_payload(payload)

    def test_scope_match_enforced(self):
        payload = _valid_payload(codes=("600519", "000001"))
        assert_scope_matches(payload, ["600519", "000001"])
        with self.assertRaisesRegex(ProtocolError, "缺少 1 只"):
            assert_scope_matches(payload, ["600519", "000001", "300750"])
        with self.assertRaisesRegex(ProtocolError, "多出 1 只"):
            assert_scope_matches(payload, ["600519"])

    def test_markdown_fence_input_rejected(self):
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "fence.json"
            path.write_text("```json\n{}\n```", encoding="utf-8")
            with self.assertRaisesRegex(ProtocolError, "纯 JSON"):
                import_payload_file(None, path, hot_pool_codes=["600519"])

    def test_canonical_hash_number_normalized_and_keys_sorted(self):
        self.assertEqual(canonical_json({"b": 1, "a": 2.0}), '{"a":2,"b":1}')
        self.assertEqual(
            canonical_hash({"n": 1, "f": 1.0, "g": "1"}),
            canonical_hash({"n": 1.0, "f": 1, "g": "1"}),
        )
        payload_a = _valid_payload()
        payload_b = json.loads(json.dumps(payload_a))
        payload_b["analyses"][0]["max_position_pct"] = 5.0
        self.assertEqual(canonical_hash(payload_a), canonical_hash(payload_b))

    def test_collect_evidence_ids_walks_nested_sections(self):
        packet = {
            "sections": {
                "quotes_60d": {"rows": [{"evidence_id": "quote:600519:2026-08-03"}]},
                "financial_observation": {"evidence_id": "financial_obs:600519:1"},
                "capital_flow": {"eastmoney": [{"evidence_id": "capital_flow:600519:2026-08-03:eastmoney"}]},
            }
        }
        self.assertEqual(
            collect_evidence_ids(packet),
            {"quote:600519:2026-08-03", "financial_obs:600519:1",
             "capital_flow:600519:2026-08-03:eastmoney"},
        )

    # ── P0-2：拒绝"空评级、零证据" ──────────────────────────────
    def test_empty_thesis_rejected(self):
        for blank in ("", "   "):
            payload = _valid_payload()
            payload["analyses"][0]["thesis"] = blank
            with self.assertRaisesRegex(ProtocolError, "thesis"):
                validate_payload(payload)

    def test_empty_bear_case_rejected(self):
        payload = _valid_payload()
        payload["analyses"][0]["bear_case"] = "   "
        with self.assertRaisesRegex(ProtocolError, "bear_case"):
            validate_payload(payload)

    def test_empty_trading_conditions_rejected(self):
        for key in ("entry_condition", "invalidation_condition", "exit_condition"):
            payload = _valid_payload()
            payload["analyses"][0][key] = ""
            with self.assertRaisesRegex(ProtocolError, key):
                validate_payload(payload)

    def test_empty_risks_rejected(self):
        payload = _valid_payload()
        payload["analyses"][0]["risks"] = []
        with self.assertRaisesRegex(ProtocolError, "risks"):
            validate_payload(payload)

    def test_blank_risks_item_rejected(self):
        payload = _valid_payload()
        payload["analyses"][0]["risks"] = ["政策风险", "  "]
        with self.assertRaisesRegex(ProtocolError, "risks\\[1\\]"):
            validate_payload(payload)

    def test_blank_catalysts_item_rejected(self):
        payload = _valid_payload()
        payload["analyses"][0]["catalysts"] = ["行业回暖", " "]
        with self.assertRaisesRegex(ProtocolError, "catalysts\\[1\\]"):
            validate_payload(payload)

    def test_zero_evidence_references_rejected(self):
        payload = _valid_payload()
        payload["analyses"][0]["evidence_references"] = []
        with self.assertRaisesRegex(ProtocolError, "至少 1 项"):
            validate_payload(payload)

    def test_blank_evidence_id_rejected(self):
        payload = _valid_payload()
        payload["analyses"][0]["evidence_references"][0]["evidence_id"] = "   "
        with self.assertRaisesRegex(ProtocolError, "evidence_id"):
            validate_payload(payload)

    def test_blank_claim_rejected(self):
        payload = _valid_payload()
        payload["analyses"][0]["evidence_references"][0]["claim"] = "   "
        with self.assertRaisesRegex(ProtocolError, "claim"):
            validate_payload(payload)

    # ── P0-3：拒绝 NaN/Infinity 与无效 generated_at ────────────
    def test_nan_rejected(self):
        for field in ("confidence", "expected_return_low_pct", "expected_return_high_pct"):
            payload = _valid_payload()
            payload["analyses"][0]["forecasts"][0][field] = math.nan
            with self.assertRaisesRegex(ProtocolError, "协议错误"):
                validate_payload(payload)

    def test_infinity_rejected(self):
        for field, value in (
            ("expected_return_low_pct", -math.inf),
            ("expected_return_high_pct", math.inf),
            ("max_position_pct", math.inf),
            ("confidence", math.inf),
        ):
            payload = _valid_payload()
            target = payload["analyses"][0]
            if field == "max_position_pct":
                target[field] = value
            else:
                target["forecasts"][0][field] = value
            with self.assertRaisesRegex(ProtocolError, "协议错误"):
                validate_payload(payload)

    def test_generated_at_not_iso_rejected(self):
        payload = _valid_payload()
        payload["generated_at"] = "not-a-time"
        with self.assertRaisesRegex(ProtocolError, "generated_at"):
            validate_payload(payload)

    def test_generated_at_before_as_of_rejected(self):
        payload = _valid_payload()
        payload["generated_at"] = "2026-08-02 22:00:00"
        with self.assertRaisesRegex(ProtocolError, "不得早于"):
            validate_payload(payload)

    def test_generated_at_same_day_accepted(self):
        payload = _valid_payload()
        payload["generated_at"] = "2026-08-03 00:00:00"
        validate_payload(payload)

    def test_strict_json_rejects_nan_literal(self):
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "nan.json"
            path.write_text('{"confidence": NaN}', encoding="utf-8")
            with self.assertRaisesRegex(ProtocolError, "非有限数值常量"):
                import_payload_file(None, path, hot_pool_codes=["600519", "000001"])

    def test_canonical_json_rejects_nan(self):
        with self.assertRaises(ValueError):
            canonical_json({"value": math.nan})


if __name__ == "__main__":
    unittest.main()
