"""Temporary REF-001 compatibility wrapper for :mod:`astock.evaluation.performance`."""

import argparse

from _compat import enable_src_package

enable_src_package()

from astock.db.connection import init_db
from astock.evaluation.performance import HORIZONS, build_trading_calendar, compute_performance

__all__ = ["HORIZONS", "build_trading_calendar", "compute_performance"]


def main() -> None:
    parser = argparse.ArgumentParser(description="计算历史评级的事后收益")
    parser.add_argument("--lookback", type=int, default=90, help="回看多少个日历天（默认90）")
    args = parser.parse_args()
    init_db()
    compute_performance(args.lookback)


if __name__ == "__main__":
    main()
