"""Immutable financial observations and disclosure-date evidence."""

from __future__ import annotations

import hashlib
from datetime import date, datetime
from typing import Mapping

import pandas as pd


FACTOR_FIELDS = ("revenue", "net_profit", "eps", "roe", "debt_ratio", "gross_margin")


def now_local() -> str:
    return datetime.now().replace(microsecond=0).isoformat(sep=" ")


def estimate_disclosure_date(report_date: str) -> str | None:
    """Return the conservative statutory deadline for a standard A-share period."""
    parsed = date.fromisoformat(report_date)
    month_day = (parsed.month, parsed.day)
    if month_day == (3, 31):
        return date(parsed.year, 4, 30).isoformat()
    if month_day == (6, 30):
        return date(parsed.year, 8, 31).isoformat()
    if month_day == (9, 30):
        return date(parsed.year, 10, 31).isoformat()
    if month_day == (12, 31):
        return date(parsed.year + 1, 4, 30).isoformat()
    return None


def _normalise_number(value) -> str:
    if value is None or (isinstance(value, str) and value == "") or pd.isna(value):
        return "<NULL>"
    return format(float(value), ".17g")


def _db_number(value):
    if value is None or (isinstance(value, str) and value == "") or pd.isna(value):
        return None
    return float(value)


def value_hash(values: Mapping[str, object]) -> str:
    payload = "|".join(_normalise_number(values.get(field)) for field in FACTOR_FIELDS)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def upsert_disclosure(
    conn,
    *,
    code: str,
    report_date: str,
    disclosure_date: str | None,
    date_quality: str,
    date_source: str,
    source_detail: str | None = None,
    observed_at: str | None = None,
) -> None:
    """Upsert current disclosure evidence without downgrading actual to estimated."""
    observed_at = observed_at or now_local()
    if date_quality not in {"actual", "estimated_deadline", "unresolved"}:
        raise ValueError(f"unsupported disclosure quality: {date_quality}")
    if date_quality == "unresolved":
        disclosure_date = None
    elif disclosure_date is None:
        raise ValueError(f"{date_quality} requires disclosure_date")
    if disclosure_date is not None:
        disclosure_date = date.fromisoformat(disclosure_date).isoformat()
    report_date = date.fromisoformat(report_date).isoformat()

    existing = conn.execute(
        "SELECT date_quality FROM financial_disclosure WHERE code=? AND report_date=?",
        (code, report_date),
    ).fetchone()
    if existing is not None and existing[0] == "actual" and date_quality != "actual":
        return
    conn.execute(
        """
        INSERT INTO financial_disclosure (
            code, report_date, disclosure_date, date_quality, date_source, source_detail, observed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(code, report_date) DO UPDATE SET
            disclosure_date=excluded.disclosure_date,
            date_quality=excluded.date_quality,
            date_source=excluded.date_source,
            source_detail=excluded.source_detail,
            observed_at=excluded.observed_at
        """,
        (code, report_date, disclosure_date, date_quality, date_source, source_detail, observed_at),
    )


def ensure_disclosure(conn, code: str, report_date: str, observed_at: str) -> object:
    row = conn.execute(
        "SELECT disclosure_date,date_quality,date_source FROM financial_disclosure WHERE code=? AND report_date=?",
        (code, report_date),
    ).fetchone()
    if row is not None:
        return row
    estimated = estimate_disclosure_date(report_date)
    if estimated is None:
        upsert_disclosure(
            conn,
            code=code,
            report_date=report_date,
            disclosure_date=None,
            date_quality="unresolved",
            date_source="nonstandard_period",
            observed_at=observed_at,
        )
    else:
        upsert_disclosure(
            conn,
            code=code,
            report_date=report_date,
            disclosure_date=estimated,
            date_quality="estimated_deadline",
            date_source="statutory_deadline",
            observed_at=observed_at,
        )
    return conn.execute(
        "SELECT disclosure_date,date_quality,date_source FROM financial_disclosure WHERE code=? AND report_date=?",
        (code, report_date),
    ).fetchone()


def _disclosure_fields(row) -> tuple[str | None, str, str]:
    if hasattr(row, "keys"):
        return row["disclosure_date"], row["date_quality"], row["date_source"]
    return row[0], row[1], row[2]


def observe_financial_values(
    conn,
    *,
    code: str,
    report_date: str,
    values: Mapping[str, object],
    data_source: str,
    observed_at: str | None = None,
    touch_existing: bool = True,
) -> int | None:
    """Append or touch one immutable financial version; unresolved periods stay unusable."""
    observed_at = observed_at or now_local()
    report_date = date.fromisoformat(report_date).isoformat()
    disclosure = ensure_disclosure(conn, code, report_date, observed_at)
    disclosure_date, date_quality, date_source = _disclosure_fields(disclosure)
    if date_quality == "unresolved" or disclosure_date is None:
        return None

    normalised = {field: _db_number(values.get(field)) for field in FACTOR_FIELDS}
    digest = value_hash(normalised)
    identity = (
        code,
        report_date,
        disclosure_date,
        date_quality,
        data_source,
        digest,
    )
    if not touch_existing:
        existing = conn.execute(
            """
            SELECT observation_id FROM financial_observation
            WHERE code=? AND report_date=? AND disclosure_date=? AND date_quality=?
              AND data_source=? AND value_hash=?
            """,
            identity,
        ).fetchone()
        if existing is not None:
            return existing[0]
    conflict_action = (
        "DO UPDATE SET last_observed_at=excluded.last_observed_at"
        if touch_existing
        else "DO NOTHING"
    )
    conn.execute(
        f"""
        INSERT INTO financial_observation (
            code, report_date, {', '.join(FACTOR_FIELDS)}, disclosure_date,
            date_quality, date_source, data_source, value_hash,
            first_observed_at, last_observed_at
        ) VALUES (?, ?, {', '.join('?' for _ in FACTOR_FIELDS)}, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(code, report_date, disclosure_date, date_quality, data_source, value_hash)
        {conflict_action}
        """,
        (
            code,
            report_date,
            *(normalised[field] for field in FACTOR_FIELDS),
            disclosure_date,
            date_quality,
            date_source,
            data_source,
            digest,
            observed_at,
            observed_at,
        ),
    )
    row = conn.execute(
        """
        SELECT observation_id FROM financial_observation
        WHERE code=? AND report_date=? AND disclosure_date=? AND date_quality=?
          AND data_source=? AND value_hash=?
        """,
        identity,
    ).fetchone()
    return row[0]
