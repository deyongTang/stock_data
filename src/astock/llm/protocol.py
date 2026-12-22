"""llm-rating-v1 协议：标准库实现的 fail-closed 校验。

与 ``contracts/llm_rating_v1.schema.json`` 等价但更严格：JSON Schema 无法独立表达
的跨字段约束（forecasts 恰好 5/20/60、low<=high、scope_codes 与 analyses 代码集
完全一致、禁止重复代码）在这里强制。本模块只做校验，不读写数据库。

设计约定：
- 一个文件只表示一个代理的一次独立运行；
- 只保存可见结论与证据引用，不要求也不保存隐藏思维链；
- 所有校验失败抛 :class:`ProtocolError`（消息含"协议错误"），绝不部分接受。
"""

from __future__ import annotations

import math
import re
from datetime import date, datetime

SCHEMA_VERSION = "llm-rating-v1"
AGENT_NAMES = ("claude_code", "codex")
OVERALL_DIRECTIONS = ("long", "watch", "avoid")
HORIZON_DIRECTIONS = ("up", "flat", "down")
HORIZON_DAYS = (5, 20, 60)

_CODE = re.compile(r"^\d{6}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_RUN_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

_TOP_LEVEL_FIELDS = frozenset({
    "schema_version", "run_key", "agent_name", "provider", "model_name",
    "model_version", "prompt_version", "evidence_as_of", "generated_at",
    "scope_codes", "analyses",
})
_STOCK_FIELDS = frozenset({
    "code", "evidence_packet_sha256", "overall_direction", "thesis", "bear_case",
    "catalysts", "risks", "entry_condition", "invalidation_condition",
    "exit_condition", "max_position_pct", "forecasts", "evidence_references",
})
_FORECAST_FIELDS = frozenset({
    "horizon_days", "direction", "expected_return_low_pct",
    "expected_return_high_pct", "confidence",
})
_REFERENCE_FIELDS = frozenset({"evidence_id", "claim"})


class ProtocolError(ValueError):
    """llm-rating-v1 输入违反协议，整批拒绝导入。"""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ProtocolError(f"协议错误：{message}")


def _is_number(value) -> bool:
    """有限数字：排除 bool、NaN、Infinity、-Infinity。"""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _require_non_blank(value, path: str) -> None:
    """去除空白后必须非空。"""
    _require(isinstance(value, str) and value.strip(), f"{path} 去除空白后必须非空")


def _require_no_unknown(obj, allowed, path: str) -> None:
    _require(isinstance(obj, dict), f"{path} 必须是对象，实际是 {type(obj).__name__}")
    for key in obj:
        _require(key in allowed, f"{path} 含未知字段 {key!r}")


def _validate_evidence_as_of(value) -> None:
    _require(isinstance(value, str), "evidence_as_of 必须是字符串")
    try:
        date.fromisoformat(value)
    except ValueError as error:
        raise ProtocolError(f"协议错误：evidence_as_of 必须是 YYYY-MM-DD 日期：{value!r}") from error


def _validate_scope_codes(value) -> list[str]:
    _require(isinstance(value, list) and value, "scope_codes 必须是非空数组")
    _require(all(isinstance(code, str) and _CODE.match(code) for code in value),
             "scope_codes 必须是 6 位数字字符串")
    _require(len(value) == len(set(value)), "scope_codes 含重复代码")
    return list(value)


def _validate_forecasts(value) -> None:
    _require(isinstance(value, list) and len(value) == 3, "forecasts 必须恰好 3 项（5/20/60）")
    _require(len({item.get("horizon_days") for item in value}) == 3,
             "forecasts 的 horizon_days 必须互不相同")
    seen = set()
    for item in value:
        _require_no_unknown(item, _FORECAST_FIELDS, "forecasts 项")
        _require(item.get("horizon_days") in HORIZON_DAYS, "horizon_days 必须是 5/20/60")
        seen.add(item["horizon_days"])
        _require(item.get("direction") in HORIZON_DIRECTIONS,
                 f"forecast 方向必须是 {'/'.join(HORIZON_DIRECTIONS)}：{item.get('direction')!r}")
        low, high = item.get("expected_return_low_pct"), item.get("expected_return_high_pct")
        _require(_is_number(low) and _is_number(high), "forecast 收益区间必须是数字")
        _require(low <= high, "expected_return_low_pct 必须 <= expected_return_high_pct")
        confidence = item.get("confidence")
        _require(_is_number(confidence) and 0 <= confidence <= 1,
                 "confidence 必须是 0–1 的数字")
    _require(seen == set(HORIZON_DAYS), "forecasts 必须恰好覆盖 5/20/60 三个周期")


def _validate_evidence_references(value) -> None:
    _require(isinstance(value, list) and value,
             "evidence_references 必须至少 1 项（零证据引用拒绝）")
    for index, ref in enumerate(value):
        _require_no_unknown(ref, _REFERENCE_FIELDS, f"evidence_references[{index}]")
        _require_non_blank(ref.get("evidence_id"), f"evidence_references[{index}].evidence_id")
        _require_non_blank(ref.get("claim"), f"evidence_references[{index}].claim")


def _validate_stock_analysis(value) -> None:
    _require_no_unknown(value, _STOCK_FIELDS, "analyses 项")
    _require(isinstance(value.get("code"), str) and _CODE.match(value["code"]),
             f"股票代码必须是 6 位数字：{value.get('code')!r}")
    _require(isinstance(value.get("evidence_packet_sha256"), str) and _SHA256.match(value["evidence_packet_sha256"]),
             "evidence_packet_sha256 必须是 64 位十六进制")
    _require(value.get("overall_direction") in OVERALL_DIRECTIONS,
             f"overall_direction 必须是 {'/'.join(OVERALL_DIRECTIONS)}：{value.get('overall_direction')!r}")
    for key in ("thesis", "bear_case"):
        _require_non_blank(value.get(key), key)
    for key in ("entry_condition", "invalidation_condition", "exit_condition"):
        _require_non_blank(value.get(key), key)
    for key in ("catalysts", "risks"):
        _require(isinstance(value.get(key), list), f"{key} 必须是字符串数组")
        for index, item in enumerate(value[key]):
            _require_non_blank(item, f"{key}[{index}]")
    _require(isinstance(value.get("risks"), list) and value["risks"],
             "risks 必须至少 1 项")
    cap = value.get("max_position_pct")
    _require(_is_number(cap) and 0 <= cap <= 100, "max_position_pct 必须是 0–100 的有限数字")
    _validate_forecasts(value.get("forecasts"))
    _validate_evidence_references(value.get("evidence_references"))


def _validate_generated_at(value, evidence_as_of: str) -> None:
    _require(isinstance(value, str) and value.strip(), "generated_at 必须是非空字符串")
    text = value.strip().replace("T", " ") if "T" in value else value.strip()
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as error:
        raise ProtocolError(f"协议错误：generated_at 必须是可解析的 ISO datetime：{value!r}") from error
    as_of = date.fromisoformat(evidence_as_of)
    _require(parsed.date() >= as_of,
             f"generated_at 的日期 {parsed.date()} 不得早于 evidence_as_of {as_of}")


def validate_payload(payload) -> None:
    """对单个 llm-rating-v1 文件做全量校验；任何违规抛 ProtocolError。"""
    _require(isinstance(payload, dict),
             f"顶层必须是单个对象（一个代理的一次独立运行），实际是 {type(payload).__name__}")
    _require_no_unknown(payload, _TOP_LEVEL_FIELDS, "顶层")
    _require(payload.get("schema_version") == SCHEMA_VERSION,
             f"schema_version 必须是 {SCHEMA_VERSION!r}：{payload.get('schema_version')!r}")
    run_key = payload.get("run_key")
    _require(isinstance(run_key, str) and _RUN_KEY.match(run_key), "run_key 必须匹配 ^[A-Za-z0-9][A-Za-z0-9._-]*$")
    _require(payload.get("agent_name") in AGENT_NAMES,
             f"agent_name 必须是 {'/'.join(AGENT_NAMES)}：{payload.get('agent_name')!r}")
    for key in ("provider", "model_name", "model_version", "prompt_version"):
        _require_non_blank(payload.get(key), key)
    _validate_evidence_as_of(payload.get("evidence_as_of"))
    _validate_generated_at(payload.get("generated_at"), payload["evidence_as_of"])
    scope = _validate_scope_codes(payload.get("scope_codes"))
    analyses = payload.get("analyses")
    _require(isinstance(analyses, list) and analyses, "analyses 必须是非空数组")
    for analysis in analyses:
        _validate_stock_analysis(analysis)
    codes = [analysis["code"] for analysis in analyses]
    _require(len(codes) == len(set(codes)), "analyses 含重复代码")
    _require(set(codes) == set(scope),
             "analyses 的代码集必须与 scope_codes 完全一致（不能多也不能少）")


def analysis_by_code(payload) -> dict[str, dict]:
    """返回 {code: analysis}，前提是 payload 已通过 validate_payload。"""
    return {analysis["code"]: analysis for analysis in payload["analyses"]}
