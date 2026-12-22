"""确定性 canonical JSON 与 SHA-256。

同库/截面/schema 必须生成相同 canonical JSON SHA-256：整型浮点归一（1.0 -> 1）、
递归按键排序、紧凑分隔符，杜绝"同值异哈希"。``created_at``/``generated_at`` 等
运行时刻字段不参与哈希。
"""

from __future__ import annotations

import hashlib
import json


def canonical(value):
    """递归归一为可确定性序列化的对象。

    - 整型浮点归一为 int（1.0 -> 1），杜绝 ``1``/``1.0`` 同值异哈希；
    - dict 键转字符串并排序（json.dumps(sort_keys=True) 负责排序）；
    - bool 保持不变（不是 int）。
    """
    if isinstance(value, float):
        return int(value) if value.is_integer() else value
    if isinstance(value, dict):
        return {str(key): canonical(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [canonical(item) for item in value]
    return value


def canonical_json(value) -> str:
    """确定性序列化：键排序 + 紧凑分隔符 + 保留非 ASCII。

    ``allow_nan=False``：任何 NaN/Infinity/-Infinity 进入序列化都会抛 ValueError，
    从根上杜绝非有限数值进入 canonical JSON / 哈希（P0-3）。
    """
    return json.dumps(
        canonical(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_hash(value) -> str:
    return sha256_hex(canonical_json(value))


def collect_evidence_ids(packet) -> set[str]:
    """递归收集 packet 中所有 ``evidence_id`` 字段的值。

    供导入器校验"每个 evidence_id 必须在该 packet 中"。
    """
    found: set[str] = set()
    stack = [packet]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, child in item.items():
                if key == "evidence_id" and isinstance(child, str) and child:
                    found.add(child)
                elif isinstance(child, (dict, list)):
                    stack.append(child)
        elif isinstance(item, list):
            stack.extend(item)
    return found
