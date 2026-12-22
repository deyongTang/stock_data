#!/usr/bin/env python3
"""Fetch recent CNINFO disclosure dates in one full-market request per period."""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

import akshare as ak

from _compat import enable_src_package

enable_src_package()

from astock.financial.disclosures import apply_disclosure_frame


def _database_path(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or not path.is_file():
        raise argparse.ArgumentTypeError("--db 必须是已存在的绝对路径")
    return path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="批量抓取巨潮近四期实际披露日期")
    parser.add_argument("--db", required=True, type=_database_path)
    parser.add_argument("--periods", required=True, help="逗号分隔，如 2026一季,2025年报")
    parser.add_argument("--codes", help="只控制落库范围；网络仍按报告期返回沪深京全市场")
    args = parser.parse_args(argv)
    periods = [item.strip() for item in args.periods.split(",") if item.strip()]
    codes = {item.strip() for item in args.codes.split(",") if item.strip()} if args.codes else None
    if not periods:
        parser.error("--periods 不能为空")

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        for period in periods:
            frame = ak.stock_report_disclosure(market="沪深京", period=period)
            with conn:
                stats = apply_disclosure_frame(conn, period=period, frame=frame, codes=codes)
            print(
                f"{period}: received={stats.received} matched={stats.matched} "
                f"actual={stats.actual} estimated={stats.estimated} observations={stats.observations}"
            )
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
