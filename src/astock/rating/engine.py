"""Rule-based ratings with a strict, local-data time cross-section."""

from __future__ import annotations

import json
import subprocess
from datetime import date
from pathlib import Path

import pandas as pd

from astock.db.connection import get_conn, log_fetch

WEIGHTS = {"value": 0.3, "momentum": 0.3, "quality": 0.4}

RATING_BANDS = [
    (80, "A"),
    (60, "B"),
    (40, "C"),
    (20, "D"),
    (0, "F"),
]

MODEL_VERSION = "rule3f-v1"
DEFAULT_GATE_THRESHOLD = 0.95


class RatingError(RuntimeError):
    """The requested rating time cross-section cannot be constructed."""


class RatingGateError(RatingError):
    """The requested date failed the local quote-coverage gate."""


def _rating_label(score: float) -> str:
    for threshold, label in RATING_BANDS:
        if score >= threshold:
            return label
    return "F"


def _percentile_score(series: pd.Series, ascending: bool) -> pd.Series:
    """Convert a factor into a 0--100 cross-sectional percentile score."""
    ranked = series.rank(pct=True, ascending=not ascending)
    return (ranked * 100).round(2)


def _validate_date(value: str) -> str:
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError) as error:
        raise RatingError(f"as_of_date 必须是 YYYY-MM-DD：{value!r}") from error


def refresh_market_calendar(conn, gate_threshold: float = DEFAULT_GATE_THRESHOLD) -> None:
    """Idempotently derive local quote completeness; never uses future dates."""
    conn.execute(
        """
        INSERT INTO market_calendar (
            trade_date, quote_count, universe_size, coverage_ratio, is_complete, source
        )
        SELECT
            dates.trade_date,
            dates.quote_count,
            dates.universe_size,
            CAST(dates.quote_count AS REAL) / dates.universe_size,
            CASE WHEN CAST(dates.quote_count AS REAL) / dates.universe_size >= ? THEN 1 ELSE 0 END,
            'derived_from_daily_quote'
        FROM (
            SELECT d.trade_date, COUNT(*) AS quote_count,
                   (
                       SELECT COUNT(DISTINCT w.code)
                       FROM daily_quote w
                       WHERE w.trade_date BETWEEN date(d.trade_date, '-30 days') AND d.trade_date
                   ) AS universe_size
            FROM daily_quote d
            GROUP BY d.trade_date
        ) AS dates
        WHERE 1
        ON CONFLICT(trade_date) DO UPDATE SET
            quote_count = excluded.quote_count,
            universe_size = excluded.universe_size,
            coverage_ratio = excluded.coverage_ratio,
            is_complete = excluded.is_complete,
            source = excluded.source,
            computed_at = datetime('now', 'localtime')
        """,
        (gate_threshold,),
    )


def _select_run_dates(conn, requested_date: str | None, gate_threshold: float):
    refresh_market_calendar(conn, gate_threshold)
    if requested_date is None:
        row = conn.execute(
            """
            SELECT trade_date, quote_count, universe_size, coverage_ratio
            FROM market_calendar WHERE is_complete = 1
            ORDER BY trade_date DESC LIMIT 1
            """
        ).fetchone()
        if row is None:
            raise RatingGateError("没有通过本地行情覆盖率门槛的日期")
    else:
        requested_date = _validate_date(requested_date)
        row = conn.execute(
            """
            SELECT trade_date, quote_count, universe_size, coverage_ratio
            FROM market_calendar WHERE trade_date = ?
            """,
            (requested_date,),
        ).fetchone()
        if row is None:
            raise RatingGateError(f"评级日期不存在于本地行情完整度记录中：{requested_date}")

    if row["coverage_ratio"] < gate_threshold:
        raise RatingGateError(
            f"rating gate failed: date={row['trade_date']}, "
            f"coverage_ratio={row['coverage_ratio']:.4f}, threshold={gate_threshold:.4f}"
        )

    base_rows = conn.execute(
        """
        SELECT trade_date FROM market_calendar
        WHERE is_complete = 1 AND trade_date <= ?
        ORDER BY trade_date DESC LIMIT 20
        """,
        (row["trade_date"],),
    ).fetchall()
    if len(base_rows) < 20:
        raise RatingError(f"{row['trade_date']} 之前不足 20 个完整本地行情日")
    return row, base_rows[-1]["trade_date"]


def _load_factor_raw_data(conn, as_of_date: str, momentum_base_date: str):
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='financial_observation'"
    ).fetchone() is None:
        raise RatingError("缺少 financial_observation；请先应用 P0-04 迁移 0003")
    fin = pd.read_sql_query(
        """
        WITH eligible AS (
            SELECT o.*,
                   ROW_NUMBER() OVER (
                       PARTITION BY o.code
                       ORDER BY o.report_date DESC, o.first_observed_at DESC, o.observation_id DESC
                   ) AS rn
            FROM financial_observation o
            WHERE date(o.disclosure_date) < date(?)
              AND date(o.first_observed_at) < date(?)
        )
        SELECT code, observation_id, report_date, disclosure_date, first_observed_at,
               date_quality, revenue, net_profit, eps, roe, debt_ratio, gross_margin
        FROM eligible WHERE rn = 1
        """,
        conn,
        params=(as_of_date, as_of_date),
    )
    prices = pd.read_sql_query(
        """
        SELECT code, trade_date, close FROM daily_quote
        WHERE trade_date IN (?, ?)
        """,
        conn,
        params=(as_of_date, momentum_base_date),
    )
    basic = pd.read_sql_query("SELECT code, name FROM stock_basic", conn)
    today = prices[prices["trade_date"] == as_of_date][["code", "close"]].rename(
        columns={"close": "latest_close"}
    )
    base = prices[prices["trade_date"] == momentum_base_date][["code", "close"]].rename(
        columns={"close": "close_20d_ago"}
    )
    df = basic.merge(today, on="code", how="left").merge(base, on="code", how="left")
    exclusions = []
    for row in df.itertuples(index=False):
        if pd.isna(row.latest_close):
            exclusions.append((row.code, "no_quote_on_as_of"))
        elif pd.isna(row.close_20d_ago):
            exclusions.append((row.code, "no_momentum_base_quote"))
    df = df.dropna(subset=["latest_close", "close_20d_ago"])
    df = df.merge(fin, on="code", how="left")
    financial_inputs = []
    for row in df[["code", "observation_id", "date_quality"]].itertuples(index=False):
        if pd.isna(row.observation_id):
            financial_inputs.append((row.code, None, "no_eligible_observation"))
        else:
            status = "selected_actual" if row.date_quality == "actual" else "selected_estimated"
            financial_inputs.append((row.code, int(row.observation_id), status))
    df["mom_20d"] = (df["latest_close"] / df["close_20d_ago"] - 1) * 100
    df["pe_approx"] = df.apply(
        lambda r: r["latest_close"] / r["eps"] if pd.notna(r["eps"]) and r["eps"] > 0 else 9999,
        axis=1,
    )
    return df, exclusions, financial_inputs


def load_factor_raw_data(as_of_date: str | None = None, gate_threshold: float = DEFAULT_GATE_THRESHOLD) -> pd.DataFrame:
    """Load the strict, eligible factor cross-section without calculating scores."""
    with get_conn() as conn:
        run, base_date = _select_run_dates(conn, as_of_date, gate_threshold)
        df, _, _ = _load_factor_raw_data(conn, run["trade_date"], base_date)
    return df


def _code_version() -> str:
    root = Path(__file__).resolve().parents[3]
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, text=True, stderr=subprocess.DEVNULL
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def compute_ratings(as_of_date: str | None = None, gate_threshold: float = DEFAULT_GATE_THRESHOLD) -> pd.DataFrame:
    """Calculate a verified single-date rating cross-section, without writing it."""
    try:
        with get_conn() as conn:
            run, base_date = _select_run_dates(conn, as_of_date, gate_threshold)
            df, exclusions, financial_inputs = _load_factor_raw_data(conn, run["trade_date"], base_date)
    except RatingGateError as error:
        log_fetch("rating_gate", None, "failed", str(error))
        raise

    if df.empty:
        result = pd.DataFrame(columns=["code", "name", "rate_date", "value_score", "momentum_score", "quality_score", "total_score", "rating"])
    else:
        df["value_score"] = _percentile_score(df["pe_approx"], ascending=True)
        df["momentum_score"] = _percentile_score(df["mom_20d"], ascending=False)
        q_roe = _percentile_score(df["roe"].fillna(df["roe"].median()), ascending=False)
        q_debt = _percentile_score(df["debt_ratio"].fillna(df["debt_ratio"].median()), ascending=True)
        if df["gross_margin"].notna().any():
            q_gm = _percentile_score(df["gross_margin"].fillna(df["gross_margin"].median()), ascending=False)
            df["quality_score"] = ((q_roe + q_gm + q_debt) / 3).round(2)
        else:
            df["quality_score"] = ((q_roe + q_debt) / 2).round(2)
        df["total_score"] = (
            df["value_score"] * WEIGHTS["value"]
            + df["momentum_score"] * WEIGHTS["momentum"]
            + df["quality_score"] * WEIGHTS["quality"]
        ).round(2)
        df["rating"] = df["total_score"].apply(_rating_label)
        df["rate_date"] = run["trade_date"]
        result = df[["code", "name", "rate_date", "value_score", "momentum_score", "quality_score", "total_score", "rating"]]

    result.attrs["rating_run"] = {
        "as_of_date": run["trade_date"],
        "model_version": MODEL_VERSION,
        "data_quality": "verified",
        "momentum_base_date": base_date,
        "universe_size": run["universe_size"],
        "quote_count": run["quote_count"],
        "coverage_ratio": run["coverage_ratio"],
        "gate_threshold": gate_threshold,
        "rated_count": len(result),
        "excluded_count": len(exclusions),
        "code_version": _code_version(),
        "config_json": json.dumps({"weights": WEIGHTS, "rating_bands": RATING_BANDS}, ensure_ascii=False, sort_keys=True),
    }
    result.attrs["rating_exclusions"] = exclusions
    result.attrs["rating_financial_inputs"] = financial_inputs
    result.attrs["factor_input"] = df.copy()
    return result


if __name__ == "__main__":
    result = compute_ratings()
    print(result.sort_values("total_score", ascending=False).head(20))
