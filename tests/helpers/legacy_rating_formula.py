"""Scoring layer copied from 1779166:rating.py for P0-02 formula locking."""

import pandas as pd


WEIGHTS = {"value": 0.3, "momentum": 0.3, "quality": 0.4}
RATING_BANDS = [(80, "A"), (60, "B"), (40, "C"), (20, "D"), (0, "F")]


def _rating_label(score: float) -> str:
    for threshold, label in RATING_BANDS:
        if score >= threshold:
            return label
    return "F"


def _percentile_score(series: pd.Series, ascending: bool) -> pd.Series:
    ranked = series.rank(pct=True, ascending=not ascending)
    return (ranked * 100).round(2)


def score_factor_input(df: pd.DataFrame) -> pd.DataFrame:
    """Apply the frozen legacy score layer to an already selected cross-section."""
    df = df.copy()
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
    return df
