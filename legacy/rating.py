"""Temporary REF-001 compatibility wrapper for :mod:`astock.rating.engine`."""

from _compat import enable_src_package

enable_src_package()

from astock.rating.engine import RATING_BANDS, WEIGHTS, _percentile_score, _rating_label, compute_ratings, load_factor_raw_data

__all__ = [
    "RATING_BANDS", "WEIGHTS", "_percentile_score", "_rating_label",
    "compute_ratings", "load_factor_raw_data",
]


if __name__ == "__main__":
    result = compute_ratings()
    print(result.sort_values("total_score", ascending=False).head(20))
