"""Persistence for calculated ratings; orchestration remains in root CLI wrappers."""

from __future__ import annotations

import pandas as pd

from astock.db.connection import get_conn


def save_ratings(df: pd.DataFrame) -> None:
    """Persist one verified rating run and its exclusions atomically."""
    run = df.attrs.get("rating_run")
    exclusions = df.attrs.get("rating_exclusions")
    financial_inputs = df.attrs.get("rating_financial_inputs")
    if run is None or exclusions is None or financial_inputs is None:
        raise ValueError("评级结果缺少 P0-02 跑批元数据，拒绝写入")

    rows = list(
        df[["code", "rate_date", "value_score", "momentum_score", "quality_score", "total_score", "rating"]]
        .itertuples(index=False, name=None)
    )
    if {row[0] for row in financial_inputs} != {row[0] for row in rows}:
        raise ValueError("评级财务输入与评级代码集合不一致，拒绝写入")
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT COUNT(*) FROM stock_rating WHERE rate_date = ?", (run["as_of_date"],)
        ).fetchone()[0]
        existing_run = conn.execute(
            "SELECT run_id FROM rating_run WHERE as_of_date = ? AND model_version = ?",
            (run["as_of_date"], run["model_version"]),
        ).fetchone()
        if existing and existing_run is None:
            raise ValueError(f"{run['as_of_date']} 存在历史评级，P0-02 不允许覆盖")
        if existing_run is not None:
            conn.execute("DELETE FROM stock_rating WHERE rate_date = ?", (run["as_of_date"],))
            conn.execute("DELETE FROM rating_exclusion WHERE run_id = ?", (existing_run["run_id"],))
            conn.execute("DELETE FROM rating_financial_input WHERE run_id = ?", (existing_run["run_id"],))
        conn.executemany(
            """
            INSERT INTO stock_rating (code, rate_date, value_score, momentum_score, quality_score, total_score, rating)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(code, rate_date) DO UPDATE SET
                value_score=excluded.value_score, momentum_score=excluded.momentum_score,
                quality_score=excluded.quality_score, total_score=excluded.total_score,
                rating=excluded.rating
            """,
            rows,
        )
        conn.execute(
            """
            INSERT INTO rating_run (
                as_of_date, model_version, data_quality, momentum_base_date,
                universe_size, quote_count, coverage_ratio, gate_threshold,
                rated_count, excluded_count, code_version, config_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(as_of_date, model_version) DO UPDATE SET
                data_quality=excluded.data_quality,
                momentum_base_date=excluded.momentum_base_date,
                universe_size=excluded.universe_size,
                quote_count=excluded.quote_count,
                coverage_ratio=excluded.coverage_ratio,
                gate_threshold=excluded.gate_threshold,
                rated_count=excluded.rated_count,
                excluded_count=excluded.excluded_count,
                code_version=excluded.code_version,
                config_json=excluded.config_json
            """,
            tuple(run.values()),
        )
        run_id = conn.execute(
            "SELECT run_id FROM rating_run WHERE as_of_date = ? AND model_version = ?",
            (run["as_of_date"], run["model_version"]),
        ).fetchone()["run_id"]
        conn.executemany(
            "INSERT INTO rating_exclusion (run_id, code, reason) VALUES (?, ?, ?)",
            [(run_id, code, reason) for code, reason in exclusions],
        )
        conn.executemany(
            """INSERT INTO rating_financial_input (run_id, code, observation_id, selection_status)
               VALUES (?, ?, ?, ?)""",
            [(run_id, code, observation_id, status) for code, observation_id, status in financial_inputs],
        )
    print(f"已写入 {len(rows)} 条评级记录（评级日期: {run['as_of_date']}）")
