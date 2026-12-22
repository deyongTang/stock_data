#!/usr/bin/env python3
"""Safely inspect or apply the legacy rating quality-registry backfill."""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

from _compat import enable_src_package

enable_src_package()

from astock.rating.backfill import apply_backfill, plan_backfill


def _print_plans(plans) -> None:
    for plan in plans:
        details = f"; quality={plan.data_quality}" if plan.data_quality else ""
        print(f"{plan.action:6} {plan.as_of_date} — {plan.reason}{details}")


def _summary(conn) -> str:
    calendar = conn.execute("SELECT COUNT(*) FROM market_calendar").fetchone()[0]
    runs = conn.execute("SELECT COUNT(*) FROM rating_run").fetchone()[0]
    return f"market_calendar={calendar}, rating_run={runs}"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Backfill historical rating quality registry.")
    parser.add_argument("--db", required=True, type=Path, help="absolute path to an existing SQLite database")
    parser.add_argument("--apply", action="store_true", help="write changes; default is dry-run")
    args = parser.parse_args(argv)
    if not args.db.is_absolute():
        parser.error("--db 必须为绝对路径")
    if not args.db.is_file():
        parser.error("--db 指向的数据库必须已存在")

    if not args.apply:
        conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            print(f"dry-run before: {_summary(conn)}")
            _print_plans(plan_backfill(conn))
            print(f"dry-run after:  {_summary(conn)}")
        finally:
            conn.close()
        return 0

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    try:
        print(f"apply before: {_summary(conn)}")
        conn.execute("BEGIN IMMEDIATE")
        plans = apply_backfill(conn)
        conn.commit()
        _print_plans(plans)
        print(f"apply after:  {_summary(conn)}")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
