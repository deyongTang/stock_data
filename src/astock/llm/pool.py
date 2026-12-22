"""热门池配置的严格只读加载。

与 ``fetch_enrich.load_hot_pool`` 语义一致（非空、6 位数字、去重），但本模块保持
纯标准库、离线、无副作用，供证据包构建器与严格导入器共用。禁止在此修改股票池。

P0-4：生产 CLI 必须传 ``expected_size=25``（默认 25 只不得静默缩池）；
单元测试需要小池时只能直接调用本底层函数或传明确参数，不得放宽生产默认路径。
"""

from __future__ import annotations

import json
from pathlib import Path

DEFAULT_POOL_SIZE = 25


def load_hot_pool(path: Path | None = None, expected_size: int | None = None) -> list[str]:
    """读取 config/hot_pool.json，保留配置顺序，fail-closed 严格校验。

    - 重复代码、非法代码显式报错，绝不静默去重；
    - ``expected_size`` 给定时要求恰好该数量（生产 CLI 传 ``DEFAULT_POOL_SIZE``），
      24/26/1 只等任何偏差都抛错，杜绝"以为维护 25 只、实际被缩池"。
    """
    path = path or Path(__file__).resolve().parents[3] / "config" / "hot_pool.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    codes = data.get("codes")
    if not isinstance(codes, list) or not codes:
        raise ValueError(f"{path.name} 必须包含非空 codes 数组")
    if any(not isinstance(code, str) or not code.isdigit() or len(code) != 6 for code in codes):
        raise ValueError(f"{path.name} 中的热门池代码必须是 6 位数字字符串")
    if len(codes) != len(set(codes)):
        raise ValueError(f"{path.name} 包含重复代码，拒绝加载（不得静默去重）")
    if expected_size is not None and len(codes) != expected_size:
        raise ValueError(
            f"{path.name} 热门池必须恰好 {expected_size} 只，实际 {len(codes)} 只，拒绝加载"
        )
    return list(codes)
