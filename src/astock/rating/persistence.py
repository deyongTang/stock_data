"""Persistence for calculated ratings; orchestration remains in root CLI wrappers."""

from __future__ import annotations

import pandas as pd

from astock.db.connection import get_conn


def save_ratings(df: pd.DataFrame) -> None:
    if df.empty:
        print("没有可评级的数据，请确认 daily_quote / financial_indicator 是否已有数据")
        return

    rows = list(
        df[["code", "rate_date", "value_score", "momentum_score", "quality_score", "total_score", "rating"]]
        .itertuples(index=False, name=None)
    )
    with get_conn() as conn:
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
    print(f"已写入 {len(rows)} 条评级记录（评级日期: {df['rate_date'].iloc[0]}）")
