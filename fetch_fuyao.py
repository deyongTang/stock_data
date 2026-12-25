#!/usr/bin/env python3
"""同花顺扶摇金融数据 API（https://fuyao.aicubes.cn）本地同步与 Gemini 简报导出工具。

常用命令：
    # 1. 只验证 API Key 与连通性（不写入数据库）
    python3 fetch_fuyao.py --check

    # 2. 按指定股票拉取近 90 天行情/估值/财报/板块/新闻，并导出 Gemini 盘后简报
    python3 fetch_fuyao.py --codes 688825,601225,688981 --brief-out reports/gemini_brief.md

    # 3. 按 config/hot_pool.json 拉取并导出简报
    python3 fetch_fuyao.py --pool config/hot_pool.json --start 20261001 --brief-out reports/gemini_brief.md

    # 4. 完全离线，仅从本地库导出简报
    python3 fetch_fuyao.py --codes 688825,601225,688981 --brief-only --brief-out reports/gemini_brief.md
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

_SRC_DIR = Path(__file__).resolve().parent / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from astock.config import database_path
from astock.sources.fuyao import (
    FuyaoAuthError,
    FuyaoClient,
    FuyaoDailyLimitError,
    FuyaoError,
    SHANGHAI_TZ,
    export_gemini_brief,
    load_api_key,
    load_base_url,
    sync_boards,
    sync_daily_quotes,
    sync_financials,
    sync_news_and_notices,
    sync_valuations,
)

ALL_SECTIONS = ("quotes", "valuations", "financials", "boards", "news")


def _load_codes(codes_arg: str | None, pool_path: Path) -> list[str]:
    if codes_arg and codes_arg.strip():
        return [item.strip() for item in codes_arg.split(",") if item.strip()]
    data = json.loads(pool_path.read_text(encoding="utf-8"))
    codes = data.get("codes")
    if not isinstance(codes, list) or not codes:
        raise ValueError(f"{pool_path} 必须包含非空 codes 数组")
    return [str(c).strip() for c in codes if str(c).strip()]


def _parse_only(value: str | None) -> tuple[str, ...]:
    if not value or not value.strip():
        return ALL_SECTIONS
    selected = tuple(dict.fromkeys(item.strip().lower() for item in value.split(",") if item.strip()))
    invalid = [item for item in selected if item not in ALL_SECTIONS]
    if invalid:
        raise ValueError(f"不支持的 --only 选项：{', '.join(invalid)}（可选：{', '.join(ALL_SECTIONS)}）")
    return selected


def _resolve_db_path(db_arg: str | None) -> Path:
    if not db_arg:
        return database_path()
    path = Path(db_arg)
    if not path.is_absolute():
        raise ValueError("--db 必须是绝对路径")
    return path


def main(argv=None) -> int:
    today_sh = datetime.now(SHANGHAI_TZ).date()
    default_start = (today_sh - timedelta(days=180)).isoformat()
    default_end = today_sh.isoformat()
    default_pool = Path(__file__).resolve().parent / "config" / "hot_pool.json"

    parser = argparse.ArgumentParser(description="同花顺扶摇 API 数据同步与 Gemini 简报导出")
    parser.add_argument("--codes", help="逗号分隔的股票代码（如 688825,601225,688981）")
    parser.add_argument("--pool", type=Path, default=default_pool, help="股票池 JSON 路径（默认 config/hot_pool.json）")
    parser.add_argument("--start", default=default_start, help="日线起始日期 YYYY-MM-DD 或 YYYYMMDD")
    parser.add_argument("--end", default=default_end, help="日线结束日期 YYYY-MM-DD 或 YYYYMMDD")
    parser.add_argument("--adjust", choices=("forward", "backward", "none"), default="forward", help="日线复权方式")
    parser.add_argument("--db", help="SQLite 数据库绝对路径（默认项目根目录归档库 a_stock.db，写入须显式加 --allow-legacy-db）")
    parser.add_argument("--allow-legacy-db", action="store_true", help="显式允许写入归档库 a_stock.db（默认禁止误写）")
    parser.add_argument("--only", help="仅执行指定模块，逗号分隔：quotes,valuations,financials,boards,news")
    parser.add_argument("--fin-limit", type=int, default=4, help="每只股票拉取最近 N 期季报（默认 4）")
    parser.add_argument("--check", action="store_true", help="仅检查 API Key 与连通性，不接触数据库")
    parser.add_argument("--brief-out", type=Path, help="导出供 Gemini 使用的 Markdown 简报路径")
    parser.add_argument("--brief-only", action="store_true", help="仅离线导出简报，不调用同花顺 API")
    parser.add_argument("--as-of", help="简报截止日期 YYYY-MM-DD（可选）")
    args = parser.parse_args(argv)

    try:
        if args.check:
            api_key = load_api_key()
            base_url = load_base_url()
            client = FuyaoClient(api_key, base_url=base_url)
            res = client.preflight()
            items = res.get("item") or res.get("items") or []
            sample = items[0].get("thscode") if items and isinstance(items[0], dict) else "ok"
            print(f"扶摇 API 连通性校验成功（base_url={base_url}, sample={sample}）")
            return 0

        codes = _load_codes(args.codes, args.pool)
        db_file = _resolve_db_path(args.db)
        if not db_file.is_file():
            print(f"error: 数据库不存在：{db_file}", file=sys.stderr)
            return 1

        if args.brief_only:
            conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            try:
                brief = export_gemini_brief(conn, codes, as_of=args.as_of, output_path=args.brief_out)
            finally:
                conn.close()
            if args.brief_out:
                print(f"已离线导出 Gemini 简报：{args.brief_out}（{len(codes)} 只）")
            else:
                print(brief)
            return 0

        root_legacy_db = (Path(__file__).resolve().parent / "a_stock.db").resolve()
        resolved_target = db_file.resolve()
        if not args.allow_legacy_db and resolved_target in {database_path().resolve(), root_legacy_db}:
            print(
                f"error: 拒绝默认写入归档库 {db_file}。"
                "日常生产请使用 fuyao_prod_sync.py；调试请通过 --db /abs/path/to/scratch.db 指定独立库，"
                "或显式添加 --allow-legacy-db。",
                file=sys.stderr,
            )
            return 1

        sections = _parse_only(args.only)
        api_key = load_api_key()
        base_url = load_base_url()
        client = FuyaoClient(api_key, base_url=base_url)

        conn = sqlite3.connect(db_file)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            with conn:
                if "quotes" in sections:
                    stats = sync_daily_quotes(conn, client, codes, args.start, args.end, adjust=args.adjust)
                    print(f"[quotes] 写入 {stats['rows']} 条日线（来源：{stats['source']}）")
                if "valuations" in sections:
                    stats = sync_valuations(conn, client, codes)
                    print(f"[valuations] 写入 {stats['rows']} 条估值快照（来源：{stats['source']}）")
                if "financials" in sections:
                    stats = sync_financials(conn, client, codes, limit=args.fin_limit)
                    print(f"[financials] 写入 {stats['rows']} 条财报（指标缺失/暂不可用 {stats['indicator_errors']} 期）")
                if "boards" in sections:
                    stats = sync_boards(conn, client, codes)
                    print(f"[boards] 写入 {stats['concepts']} 条板块关系，更新 {stats['industries']} 只行业")
                if "news" in sections:
                    stats = sync_news_and_notices(conn, client, codes)
                    print(f"[news] 新增新闻 {stats['news_inserted']} 条，公告 {stats['notices_inserted']} 条")

            if args.brief_out:
                export_gemini_brief(conn, codes, as_of=args.as_of, output_path=args.brief_out)
                print(f"[brief] 已导出 Gemini 简报：{args.brief_out}")
        finally:
            conn.close()
        return 0

    except FuyaoDailyLimitError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except FuyaoAuthError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except (FuyaoError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
