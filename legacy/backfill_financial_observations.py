#!/usr/bin/env python3
"""Idempotently register existing financial_indicator rows as observed now."""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

from _compat import enable_src_package

enable_src_package()

from astock.financial.observations import FACTOR_FIELDS, estimate_disclosure_date, now_local, observe_financial_values


def _database_path(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or not path.is_file():
        raise argparse.ArgumentTypeError("--db 必须是已存在的绝对路径")
    return path


def plan(conn) -> dict[str, int]:
    counts = {"rows": 0, "actual": 0, "estimated": 0, "unresolved": 0}
    for row in conn.execute(
        """SELECT f.code,f.report_date,d.date_quality,d.disclosure_date
           FROM financial_indicator f
           LEFT JOIN financial_disclosure d USING(code,report_date)"""
    ):
        counts["rows"] += 1
        if row["date_quality"] == "actual" and row["disclosure_date"]:
            counts["actual"] += 1
        elif row["date_quality"] == "estimated_deadline" and row["disclosure_date"]:
            counts["estimated"] += 1
        elif estimate_disclosure_date(row["report_date"]):
            counts["estimated"] += 1
        else:
            counts["unresolved"] += 1
    return counts


def apply(conn, observed_at: str | None = None) -> tuple[int, int]:
    observed_at = observed_at or now_local()
    selected = conn.execute(
        f"SELECT code,report_date,{','.join(FACTOR_FIELDS)} FROM financial_indicator ORDER BY code,report_date"
    ).fetchall()
    eligible = unresolved = 0
    for row in selected:
        observation_id = observe_financial_values(
            conn,
            code=row["code"],
            report_date=row["report_date"],
            values={field: row[field] for field in FACTOR_FIELDS},
            data_source="legacy_financial_indicator_backfill",
            observed_at=observed_at,
            touch_existing=False,
        )
        if observation_id is None:
            unresolved += 1
        else:
            eligible += 1
    return eligible, unresolved


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="登记现有财务指标的首次本地观察时间")
    parser.add_argument("--db", required=True, type=_database_path)
    parser.add_argument("--apply", action="store_true", help="显式写入；默认只做 dry-run")
    args = parser.parse_args(argv)
    uri = f"file:{args.db}?mode={'rw' if args.apply else 'ro'}"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        counts = plan(conn)
        print("plan " + " ".join(f"{key}={value}" for key, value in counts.items()))
        if args.apply:
            with conn:
                eligible, unresolved = apply(conn)
            print(f"applied eligible={eligible} unresolved={unresolved}")
        else:
            print("dry-run: no changes")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
