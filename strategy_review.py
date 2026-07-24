"""Temporary REF-001 compatibility wrapper for :mod:`astock.evaluation.reports`."""

from _compat import enable_src_package

enable_src_package()

from astock.evaluation.reports import build_report, compute_factor_ic, compute_grade_stats, load_performance, main

__all__ = ["build_report", "compute_factor_ic", "compute_grade_stats", "load_performance", "main"]


if __name__ == "__main__":
    main()
