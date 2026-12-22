"""LLM 证据账本的只写辅助：证据包反向校验与幂等登记。

五张账本表（llm_evidence_packet / llm_analysis_run / llm_stock_analysis /
llm_horizon_forecast / llm_evidence_reference）在数据库层禁止 UPDATE/DELETE，
更正只能新增 packet/run。登记用 ``INSERT ... ON CONFLICT DO NOTHING``，不触发
UPDATE 触发器，幂等。

P0-1 反向校验：不可变触发器只能防“后续修改”，无法防止“第一次写入就错”。因此
登记前必须重算 SHA-256 并确认与传入哈希一致、文本本身是 canonical JSON、JSON 内
的 code/evidence_as_of/schema_version 与表字段一致；导入时对已存 packet 重做同样
校验，不盲信数据库哈希列。
"""

from __future__ import annotations

import json
import sqlite3

from .canonical import canonical_hash, canonical_json
from .packet import PACKET_SCHEMA_VERSION, now_local


class PacketIntegrityError(ValueError):
    """证据包内容/哈希/元数据反向校验失败，拒绝登记或导入。"""


def verify_packet_json(
    json_text,
    *,
    code: str,
    evidence_as_of: str,
    schema_version: str,
    expected_hash: str | None = None,
) -> str:
    """反向校验一份证据包内容，返回重算的 canonical SHA-256。

    - 文本必须是 canonical JSON（解析后重新 canonical_json 与原文一致）；
    - 重算哈希与 ``expected_hash``（若给出）必须一致；
    - JSON 内 ``code`` / ``evidence_as_of`` / ``schema_version`` 必须与给定列一致。

    任一不符抛 :class:`PacketIntegrityError`（消息含"证据包校验失败"）。
    """
    if not isinstance(json_text, str) or not json_text.strip():
        raise PacketIntegrityError("证据包校验失败：canonical_json 为空")
    text = json_text.strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as error:
        raise PacketIntegrityError(f"证据包校验失败：canonical_json 无法解析（{error}）") from error
    try:
        if canonical_json(parsed) != text:
            raise PacketIntegrityError("证据包校验失败：文本不是 canonical JSON（键序/空白/数值表示不一致）")
        digest = canonical_hash(parsed)
    except ValueError as error:  # allow_nan=False：内容含非有限数值
        raise PacketIntegrityError(f"证据包校验失败：canonical JSON 含非有限数值（{error}）") from error
    if expected_hash is not None and digest != expected_hash:
        raise PacketIntegrityError("证据包校验失败：canonical SHA-256 与传入哈希不一致")
    for key, expected in (("code", code), ("evidence_as_of", evidence_as_of), ("schema_version", schema_version)):
        if parsed.get(key) != expected:
            raise PacketIntegrityError(
                f"证据包校验失败：JSON 内 {key}={parsed.get(key)!r} 与表字段 {expected!r} 不一致"
            )
    return digest


def register_packet(
    conn,
    *,
    code: str,
    evidence_as_of: str,
    schema_version: str = PACKET_SCHEMA_VERSION,
    canonical_json_text: str,
    canonical_hash: str,
    created_at: str | None = None,
) -> int:
    """反向校验后幂等登记一份证据包；返回 packet_id（已存在则复用）。

    先 ``verify_packet_json`` 全量校验，再写入；校验失败在写库前抛出 → 零写入。
    """
    verify_packet_json(
        canonical_json_text,
        code=code,
        evidence_as_of=evidence_as_of,
        schema_version=schema_version,
        expected_hash=canonical_hash,
    )
    created_at = created_at or now_local()
    conn.execute(
        """
        INSERT INTO llm_evidence_packet
            (code, evidence_as_of, schema_version, canonical_json, canonical_hash, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(code, evidence_as_of, schema_version, canonical_hash) DO NOTHING
        """,
        (code, evidence_as_of, schema_version, canonical_json_text, canonical_hash, created_at),
    )
    row = conn.execute(
        """
        SELECT packet_id FROM llm_evidence_packet
        WHERE code = ? AND evidence_as_of = ? AND schema_version = ? AND canonical_hash = ?
        """,
        (code, evidence_as_of, schema_version, canonical_hash),
    ).fetchone()
    return row["packet_id"]


def find_packet(conn, *, code: str, evidence_as_of: str, canonical_hash: str) -> sqlite3.Row | None:
    """按 code + 截面 + 内容哈希查找已登记证据包（导入器校验用）。"""
    return conn.execute(
        """
        SELECT packet_id, code, evidence_as_of, schema_version, canonical_json, canonical_hash
        FROM llm_evidence_packet
        WHERE code = ? AND evidence_as_of = ? AND canonical_hash = ?
        """,
        (code, evidence_as_of, canonical_hash),
    ).fetchone()


def verify_stored_packet(row, expected_sha: str) -> int:
    """导入时对已存 packet 重做反向校验，不盲信数据库哈希列。

    ``row`` 须来自 :func:`find_packet`；``expected_sha`` 是分析引用的
    ``evidence_packet_sha256``。返回 packet_id。
    """
    verify_packet_json(
        row["canonical_json"],
        code=row["code"],
        evidence_as_of=row["evidence_as_of"],
        schema_version=row["schema_version"],
        expected_hash=expected_sha,
    )
    return row["packet_id"]
