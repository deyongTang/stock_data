"""llm-rating-v1 严格导入器。

规则（对应任务单第 6 节）：
- 只导入已存在且哈希匹配的 packet；每个 evidence_id 必须在该 packet 中；
- scope_codes 必须与当前热门池完全一致（默认强制）；
- 先全量校验（协议 + 库内 packet 存在性 + 证据引用），再单事务写入；任一失败零写入；
- 同 run_key + 同 payload 幂等（返回 already_imported）；同 run_key + 不同 payload 拒绝；
  修正必须使用新 run_key；
- 不产生共识结果、不读另一模型结果、不写 stock_rating。
"""

from __future__ import annotations

import json
import sqlite3

from .canonical import canonical_hash, canonical_json, collect_evidence_ids
from .ledger import PacketIntegrityError, find_packet, verify_stored_packet
from .packet import now_local
from .protocol import ProtocolError, analysis_by_code, validate_payload


def assert_scope_matches(payload: dict, hot_pool_codes) -> None:
    scope = set(payload["scope_codes"])
    expected = set(hot_pool_codes)
    if scope != expected:
        missing = sorted(expected - scope)
        extra = sorted(scope - expected)
        detail = []
        if missing:
            detail.append(f"缺少 {len(missing)} 只: {','.join(missing)}")
        if extra:
            detail.append(f"多出 {len(extra)} 只: {','.join(extra)}")
        raise ProtocolError(f"协议错误：scope_codes 必须与热门池完全一致（{'；'.join(detail)}）")


def import_payload(
    conn,
    payload: dict,
    *,
    hot_pool_codes,
    imported_at: str | None = None,
) -> dict:
    """严格导入一个已解析的 llm-rating-v1 对象。先全量校验，再单事务写入。

    返回 ``{"status": "imported"|"already_imported", "run_id": int, "count": int}``。
    任何协议/库内校验失败或写库失败都抛异常且零写入（调用方需回滚事务）。
    """
    validate_payload(payload)
    assert_scope_matches(payload, hot_pool_codes)

    run_key = payload["run_key"]
    evidence_as_of = payload["evidence_as_of"]
    analyses = analysis_by_code(payload)
    payload_digest = canonical_hash(payload)
    imported_at = imported_at or now_local()

    # ── 只读校验：run_key 幂等语义 ─────────────────────────────
    existing = conn.execute(
        "SELECT run_id, payload_hash FROM llm_analysis_run WHERE run_key = ?", (run_key,)
    ).fetchone()
    if existing is not None:
        if existing["payload_hash"] != payload_digest:
            raise ProtocolError(
                f"协议错误：run_key {run_key!r} 已存在且 payload 不同，拒绝；更正必须使用新 run_key"
            )
        return {"status": "already_imported", "run_id": existing["run_id"], "count": 0}

    # ── 只读校验：每只股票的 packet 存在、反向校验通过、证据引用可追溯 ──
    packet_ids: dict[str, int] = {}
    for code, analysis in analyses.items():
        packet = find_packet(
            conn, code=code, evidence_as_of=evidence_as_of,
            canonical_hash=analysis["evidence_packet_sha256"],
        )
        if packet is None:
            raise ProtocolError(
                f"协议错误：{code} 的 evidence_packet_sha256 未在库中登记或哈希不匹配"
            )
        try:
            # P0-1：不盲信数据库哈希列，对已存 packet 重做内容/哈希/元数据反向校验
            packet_id = verify_stored_packet(packet, expected_sha=analysis["evidence_packet_sha256"])
        except PacketIntegrityError as error:
            raise ProtocolError(f"协议错误：{code} 的已存证据包校验失败：{error}") from error
        packet_evidence_ids = collect_evidence_ids(json.loads(packet["canonical_json"]))
        for reference in analysis["evidence_references"]:
            if reference["evidence_id"] not in packet_evidence_ids:
                raise ProtocolError(
                    f"协议错误：{code} 引用了 packet 中不存在的 evidence_id "
                    f"{reference['evidence_id']!r}"
                )
        packet_ids[code] = packet_id

    # ── 单事务写入；任一步失败整笔回滚，零残留 ──────────────────
    with conn:
        conn.execute(
            """
            INSERT INTO llm_analysis_run (
                run_key, agent_name, provider, model_name, model_version,
                prompt_version, evidence_as_of, generated_at, imported_at,
                scope_codes_json, raw_payload_json, payload_hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_key,
                payload["agent_name"],
                payload["provider"],
                payload["model_name"],
                payload["model_version"],
                payload["prompt_version"],
                evidence_as_of,
                payload["generated_at"],
                imported_at,
                canonical_json(payload["scope_codes"]),
                canonical_json(payload),
                payload_digest,
            ),
        )
        run_id = conn.execute(
            "SELECT run_id FROM llm_analysis_run WHERE run_key = ?", (run_key,)
        ).fetchone()["run_id"]

        for code, analysis in analyses.items():
            analysis_digest = canonical_hash(analysis)
            conn.execute(
                """
                INSERT INTO llm_stock_analysis (
                    run_id, packet_id, code, overall_direction, thesis, bear_case,
                    catalysts_json, risks_json, entry_condition, invalidation_condition,
                    exit_condition, max_position_pct, raw_analysis_json, analysis_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    packet_ids[code],
                    code,
                    analysis["overall_direction"],
                    analysis["thesis"],
                    analysis["bear_case"],
                    canonical_json(analysis.get("catalysts")),
                    canonical_json(analysis.get("risks")),
                    analysis.get("entry_condition"),
                    analysis.get("invalidation_condition"),
                    analysis.get("exit_condition"),
                    analysis["max_position_pct"],
                    canonical_json(analysis),
                    analysis_digest,
                ),
            )
            analysis_id = conn.execute(
                "SELECT analysis_id FROM llm_stock_analysis WHERE run_id = ? AND code = ?",
                (run_id, code),
            ).fetchone()["analysis_id"]

            for horizon in analysis["forecasts"]:
                conn.execute(
                    """
                    INSERT INTO llm_horizon_forecast (
                        analysis_id, horizon_days, direction,
                        expected_return_low_pct, expected_return_high_pct, confidence
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        analysis_id,
                        horizon["horizon_days"],
                        horizon["direction"],
                        horizon["expected_return_low_pct"],
                        horizon["expected_return_high_pct"],
                        horizon["confidence"],
                    ),
                )

            for order, reference in enumerate(analysis["evidence_references"], start=1):
                conn.execute(
                    """
                    INSERT INTO llm_evidence_reference (analysis_id, reference_order, evidence_id, claim)
                    VALUES (?, ?, ?, ?)
                    """,
                    (analysis_id, order, reference["evidence_id"], reference.get("claim")),
                )

    return {"status": "imported", "run_id": run_id, "count": len(analyses)}


def _reject_constant(name: str):
    """JSON 常量（NaN/Infinity/-Infinity）一律拒绝，杜绝非有限数值（P0-3）。"""
    raise ProtocolError(f"协议错误：JSON 不允许非有限数值常量 {name}")


def import_payload_file(conn, input_path, *, hot_pool_codes, imported_at: str | None = None) -> dict:
    """读取单个 JSON 文件并严格导入。输入必须是纯 JSON，不容忍 Markdown fence。"""
    text = input_path.read_text(encoding="utf-8")
    if text.lstrip().startswith("```"):
        raise ProtocolError("协议错误：输入文件不能是 Markdown fence；必须提交纯 JSON")
    try:
        payload = json.loads(text, parse_constant=_reject_constant)
    except json.JSONDecodeError as error:
        raise ProtocolError(
            f"协议错误：输入必须是纯 JSON（json.loads 失败：{error}）；不支持 Markdown fence"
        ) from error
    if not isinstance(payload, dict):
        raise ProtocolError(
            f"协议错误：顶层必须是单个对象（一个代理的一次独立运行），实际是 {type(payload).__name__}"
        )
    return import_payload(conn, payload, hot_pool_codes=hot_pool_codes, imported_at=imported_at)
