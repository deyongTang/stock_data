#!/usr/bin/env python3
"""为热门池生成 llm-evidence-packet-v1 统一证据包（完全离线）。

用法：
    python3 build_llm_evidence_packets.py --db <db> --as-of YYYY-MM-DD --output <dir>

- 参数必填；默认严格读取 config/hot_pool.json 的 25 只及原顺序；
- 完全离线：不抓取、不调用 LLM、不运行规则评级；
- 输出 25 个单股 JSON 和 manifest，并幂等登记 llm_evidence_packet；
- 同库/截面/schema 生成相同 canonical JSON SHA-256，created_at 不参与哈希；
- 单股缺数据仍生成包并写入 missing_data[]；配置/库/表非法时整批关闭失败。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from _compat import enable_src_package

enable_src_package()

from astock.llm.ledger import PacketIntegrityError, register_packet
from astock.llm.packet import PACKET_SCHEMA_VERSION, PacketBuildError, assert_required_tables, build_stock_packet
from astock.llm.pool import DEFAULT_POOL_SIZE, load_hot_pool


def _database_path(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or not path.is_file():
        raise argparse.ArgumentTypeError("--db 必须是已存在的绝对路径")
    return path


def _as_of(value: str) -> str:
    from datetime import date

    try:
        return date.fromisoformat(value).isoformat()
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"--as-of 必须是 YYYY-MM-DD：{value!r}") from error


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="为热门池生成统一证据包（严格时间截面，完全离线）")
    parser.add_argument("--db", required=True, type=_database_path, help="目标 SQLite 数据库（绝对路径）")
    parser.add_argument("--as-of", required=True, type=_as_of, help="证据时间截面 YYYY-MM-DD")
    parser.add_argument("--output", required=True, type=Path, help="输出目录（存放 25 个单股 JSON + manifest.json）")
    parser.add_argument("--pool", type=Path, default=None, help="热门池配置路径，默认 config/hot_pool.json")
    parser.add_argument(
        "--allow-partial-scope",
        action="store_true",
        help="仅限人工按需评级：允许 --pool 少于 25 只；默认仍严格要求完整热门池",
    )
    args = parser.parse_args(argv)

    # P0-4：生产 CLI 锁死 25 只；24/26/1 只在任何输出/DB 写入前失败
    try:
        expected_size = None if args.allow_partial_scope else DEFAULT_POOL_SIZE
        codes = load_hot_pool(args.pool, expected_size=expected_size)
    except (ValueError, OSError) as error:
        print(f"build error: 热门池配置非法：{error}", file=sys.stderr)
        return 1

    output_dir = args.output
    output_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        try:
            assert_required_tables(conn)
        except PacketBuildError as error:
            print(f"build error: {error}", file=sys.stderr)
            return 1

        manifest = {
            "schema_version": "llm-evidence-manifest-v1",
            "packet_schema_version": PACKET_SCHEMA_VERSION,
            "evidence_as_of": args.as_of,
            "codes": codes,
            "generated_at": None,  # 运行时刻，仅用于展示，不参与任何哈希
            "packets": [],
        }
        try:
            with conn:
                for code in codes:
                    built = build_stock_packet(conn, code=code, evidence_as_of=args.as_of)
                    register_packet(
                        conn,
                        code=code,
                        evidence_as_of=args.as_of,
                        canonical_json_text=built.canonical_json,
                        canonical_hash=built.canonical_hash,
                    )
                    (output_dir / f"{code}.json").write_text(
                        json.dumps(built.packet, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                    )
                    manifest["packets"].append({
                        "code": code,
                        "canonical_sha256": built.canonical_hash,
                        "missing_data": built.packet["missing_data"],
                    })
        except (PacketIntegrityError, PacketBuildError) as error:
            print(f"build error: {error}", file=sys.stderr)
            return 1
        manifest["generated_at"] = conn.execute("SELECT datetime('now','localtime') AS t").fetchone()["t"]
        (output_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    finally:
        conn.close()

    print(f"已生成 {len(codes)} 个证据包与 manifest.json → {output_dir}")
    print(f"evidence_as_of={args.as_of}；schema={PACKET_SCHEMA_VERSION}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
