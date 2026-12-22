"""Batch financial disclosure-date ingestion from CNINFO through AKShare."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

import pandas as pd

from .observations import FACTOR_FIELDS, estimate_disclosure_date, now_local, observe_financial_values, upsert_disclosure


PERIOD_PATTERN = re.compile(r"^(?P<year>\d{4})(?P<kind>一季|半年报|三季|年报)$")
PERIOD_ENDS = {"一季": "03-31", "半年报": "06-30", "三季": "09-30", "年报": "12-31"}
RESERVATION_COLUMNS = ("首次预约", "初次变更", "二次变更", "三次变更")


@dataclass(frozen=True)
class DisclosureStats:
    period: str
    received: int
    matched: int
    actual: int
    estimated: int
    observations: int


def report_date_for_period(period: str) -> str:
    match = PERIOD_PATTERN.fullmatch(period)
    if match is None:
        raise ValueError(f"报告期必须形如 2026一季/2025年报：{period!r}")
    return f"{match.group('year')}-{PERIOD_ENDS[match.group('kind')]}"


def _date_text(value) -> str | None:
    if value is None or pd.isna(value) or str(value).strip() in {"", "-"}:
        return None
    return pd.to_datetime(value).date().isoformat()


def _source_detail(row) -> str:
    detail = {column: _date_text(row.get(column)) for column in RESERVATION_COLUMNS}
    return json.dumps(detail, ensure_ascii=False, sort_keys=True)


def apply_disclosure_frame(
    conn,
    *,
    period: str,
    frame: pd.DataFrame,
    codes: set[str] | None = None,
    observed_at: str | None = None,
) -> DisclosureStats:
    """Persist one full-market disclosure frame and materialise observations when possible."""
    required = {"股票代码", "实际披露"}
    missing = required.difference(frame.columns)
    if missing:
        raise ValueError(f"披露接口缺少列：{sorted(missing)}")
    observed_at = observed_at or now_local()
    report_date = report_date_for_period(period)
    stock_codes = {row[0] for row in conn.execute("SELECT code FROM stock_basic")}
    if len(frame) < max(1, int(len(stock_codes) * 0.9)):
        raise ValueError(f"披露数据疑似不完整：received={len(frame)}, stock_basic={len(stock_codes)}")
    target = stock_codes if codes is None else stock_codes.intersection(codes)
    indicator_rows = {
        row["code"]: row
        for row in conn.execute(
            f"SELECT code,{','.join(FACTOR_FIELDS)} FROM financial_indicator WHERE report_date=?",
            (report_date,),
        )
    }

    matched = actual_count = estimated_count = observation_count = 0
    for _, row in frame.iterrows():
        code = str(row["股票代码"]).split(".")[0].zfill(6)
        if code not in target:
            continue
        matched += 1
        actual = _date_text(row.get("实际披露"))
        if actual is not None:
            disclosure_date, quality, source = actual, "actual", "巨潮资讯实际披露"
            actual_count += 1
        else:
            disclosure_date = estimate_disclosure_date(report_date)
            quality = "estimated_deadline" if disclosure_date else "unresolved"
            source = "statutory_deadline" if disclosure_date else "nonstandard_period"
            estimated_count += int(disclosure_date is not None)
        upsert_disclosure(
            conn,
            code=code,
            report_date=report_date,
            disclosure_date=disclosure_date,
            date_quality=quality,
            date_source=source,
            source_detail=_source_detail(row),
            observed_at=observed_at,
        )
        indicator = indicator_rows.get(code)
        if indicator is not None:
            observation_id = observe_financial_values(
                conn,
                code=code,
                report_date=report_date,
                values={field: indicator[field] for field in FACTOR_FIELDS},
                data_source="新浪财务指标兼容表",
                observed_at=observed_at,
            )
            observation_count += int(observation_id is not None)
    return DisclosureStats(period, len(frame), matched, actual_count, estimated_count, observation_count)
