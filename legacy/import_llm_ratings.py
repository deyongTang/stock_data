#!/usr/bin/env python3
"""严格导入一个 llm-rating-v1 文件（Claude Code / Codex 独立结果）。

用法：
    python3 import_llm_ratings.py --db <db> --input <llm-rating-v1.json>

- 只导入已存在且哈希匹配的 packet；每个 evidence_id 必须在该 packet 中；
- scope_codes 必须与当前热门池完全一致；
- 先全量校验，再单事务写入；任一失败零写入；
- 同 run_key + 同 payload 幂等，同 run_key + 不同 payload 拒绝；修正必须新 run_key；
- 不产生共识结果，不读另一模型结果，不写 stock_rating；
- 输入必须是纯 JSON，不容忍 Markdown fence 或协议外文本。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

from _compat import enable_src_package

enable_src_package()

from astock.llm.importer import import_payload_file
from astock.llm.ledger import PacketIntegrityError
from astock.llm.pool import DEFAULT_POOL_SIZE, load_hot_pool
from astock.llm.protocol import ProtocolError


def _database_path(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or not path.is_file():
        raise argparse.ArgumentTypeError("--db 必须是已存在的绝对路径")
    return path


def _input_path(value: str) -> Path:
    path = Path(value)
    if not path.is_file():
        raise argparse.ArgumentTypeError(f"--input 必须是已存在的文件：{value}")
    return path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="严格导入 llm-rating-v1 文件（原子/幂等/fail-closed）")
    parser.add_argument("--db", required=True, type=_database_path, help="目标 SQLite 数据库（绝对路径）")
    parser.add_argument("--input", required=True, type=_input_path, help="llm-rating-v1 JSON 文件路径")
    parser.add_argument("--pool", type=Path, default=None, help="热门池配置路径，默认 config/hot_pool.json")
    parser.add_argument(
        "--allow-partial-scope",
        action="store_true",
        help="仅限人工按需评级：允许 --pool 少于 25 只；默认仍严格要求完整热门池",
    )
    args = parser.parse_args(argv)

    try:
        expected_size = None if args.allow_partial_scope else DEFAULT_POOL_SIZE
        hot_pool_codes = load_hot_pool(args.pool, expected_size=expected_size)
    except (ValueError, OSError) as error:
        print(f"import error: 热门池配置非法：{error}", file=sys.stderr)
        return 1

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        result = import_payload_file(conn, args.input, hot_pool_codes=hot_pool_codes)
    except (ProtocolError, PacketIntegrityError) as error:
        print(f"import error: {error}", file=sys.stderr)
        return 2
    except sqlite3.Error as error:
        print(f"import error: 数据库写入失败（已回滚）：{error}", file=sys.stderr)
        return 3
    finally:
        conn.close()

    print(f"status={result['status']} run_id={result['run_id']} count={result['count']} input={args.input}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
