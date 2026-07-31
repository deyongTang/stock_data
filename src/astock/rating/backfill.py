"""Idempotent quality-registry backfill for pre-P0-02 rating dates."""

from __future__ import annotations

from dataclasses import dataclass

from astock.rating import engine


LEGACY_MODEL_VERSION = "legacy-unknown"


@dataclass(frozen=True)
class BackfillPlan:
    as_of_date: str
    action: str
    reason: str
    rated_count: int = 0
    quote_count: int = 0
    coverage_ratio: float | None = None
    data_quality: str | None = None


def plan_backfill(conn) -> list[BackfillPlan]:
    """Classify rating dates without modifying the database."""
    rows = conn.execute(
        """
        SELECT r.rate_date AS as_of_date,
               COUNT(*) AS rated_count,
               SUM(CASE WHEN q.code IS NOT NULL THEN 1 ELSE 0 END) AS quote_count,
               SUM(CASE WHEN q.code IS NULL THEN 1 ELSE 0 END) AS stale_count,
               EXISTS(
                   SELECT 1 FROM rating_run verified
                   WHERE verified.as_of_date = r.rate_date
                     AND verified.data_quality = 'verified'
               ) AS has_verified,
               EXISTS(
                   SELECT 1 FROM rating_run legacy
                   WHERE legacy.as_of_date = r.rate_date
                     AND legacy.model_version = ?
               ) AS has_legacy
        FROM stock_rating r
        LEFT JOIN daily_quote q ON q.code = r.code AND q.trade_date = r.rate_date
        GROUP BY r.rate_date
        ORDER BY r.rate_date
        """,
        (LEGACY_MODEL_VERSION,),
    ).fetchall()
    plans: list[BackfillPlan] = []
    for row in rows:
        rated_count, quote_count = row["rated_count"], row["quote_count"]
        coverage = quote_count / rated_count if rated_count else None
        if row["has_verified"]:
            plans.append(BackfillPlan(row["as_of_date"], "skip", "verified run exists"))
        elif row["has_legacy"]:
            plans.append(BackfillPlan(row["as_of_date"], "skip", "legacy registry already exists"))
        else:
            quality = "invalid_stale_price" if row["stale_count"] else "legacy_unverified"
            plans.append(BackfillPlan(
                row["as_of_date"], "insert", "historical rating requires registry",
                rated_count, quote_count, coverage, quality,
            ))
    return plans


def apply_backfill(conn) -> list[BackfillPlan]:
    """Refresh the local calendar and insert missing legacy registry rows."""
    engine.refresh_market_calendar(conn)
    plans = plan_backfill(conn)
    for plan in plans:
        if plan.action != "insert":
            continue
        conn.execute(
            """
            INSERT INTO rating_run (
                as_of_date, model_version, data_quality, quote_count,
                coverage_ratio, rated_count
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (plan.as_of_date, LEGACY_MODEL_VERSION, plan.data_quality,
             plan.quote_count, plan.coverage_ratio, plan.rated_count),
        )
    return plans
