"""
fetch_financial.py - 拉取财务指标，写入 financial_indicator 表

用法：
    python fetch_financial.py                       # 全库股票
    python fetch_financial.py --codes 600519,000001  # 指定股票（调试用）

数据源：ak.stock_financial_analysis_indicator（新浪财务指标接口），
按年度/季度返回历史每股收益、净资产收益率、资产负债率等指标。
"""

import argparse
import time

import akshare as ak
import pandas as pd

from db import get_conn, log_fetch
from fetch_daily import get_all_codes
from astock.financial.observations import FACTOR_FIELDS, now_local, observe_financial_values


def _financial_summary_values(code: str) -> dict:
    """从新浪财务摘要取营业总收入和归母净利润，键为 YYYY-MM-DD。

    analysis_indicator 当前不再稳定返回这两个绝对金额字段；摘要接口的金额单位是元，
    与 financial_indicator.revenue/net_profit 的表定义一致。失败时由调用方保留其他指标。
    """
    df = ak.stock_financial_abstract(symbol=code)
    if df is None or df.empty:
        return {}

    result = {}
    for _, row in df[df["指标"].isin(["营业总收入", "归母净利润"])].iterrows():
        metric = "revenue" if row["指标"] == "营业总收入" else "net_profit"
        for column, value in row.items():
            if not isinstance(column, str) or len(column) != 8 or not column.isdigit() or pd.isna(value):
                continue
            report_date = f"{column[:4]}-{column[4:6]}-{column[6:8]}"
            # 相同指标在“常用指标/成长能力”等分类下可能重复，取第一个非空值即可。
            result.setdefault(report_date, {}).setdefault(metric, value)
    return result


def fetch_financial_for_code(code: str, start_year: str = None):
    """
    start_year: 新浪接口要求这个参数必须等于财报年份下拉框里的某一年，
    否则直接返回空结果（不是报错）。默认用股票上市年份，比"1900"这种默认值更可能命中。
    """
    df = ak.stock_financial_analysis_indicator(symbol=code, start_year=start_year or "1900")
    if df is None or df.empty:
        return 0

    try:
        summary_values = _financial_summary_values(code)
    except Exception as e:
        # 不让收入/利润的补充源影响 EPS、ROE、负债率等主指标入库。
        summary_values = {}
        print(f"[{code}] 财务摘要补充失败，收入/净利润可能为空: {e}")

    rows = []
    for _, r in df.iterrows():
        report_date = str(r.get("日期"))
        summary = summary_values.get(report_date, {})
        rows.append((
            code,
            report_date,
            summary.get("revenue") or r.get("营业总收入") or r.get("主营业务收入(万元)"),
            summary.get("net_profit") or r.get("归母净利润") or r.get("净利润") or r.get("净利润(万元)"),
            r.get("摊薄每股收益(元)") or r.get("加权每股收益"),
            r.get("净资产收益率(%)") or r.get("加权净资产收益率(%)"),
            r.get("资产负债率(%)"),
            r.get("销售毛利率(%)"),
        ))

    observed_at = now_local()
    with get_conn() as conn:
        conn.executemany(
            """
            INSERT INTO financial_indicator
                (code, report_date, revenue, net_profit, eps, roe, debt_ratio, gross_margin)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(code, report_date) DO UPDATE SET
                revenue=excluded.revenue, net_profit=excluded.net_profit, eps=excluded.eps,
                roe=excluded.roe, debt_ratio=excluded.debt_ratio, gross_margin=excluded.gross_margin
            """,
            rows,
        )
        for row in rows:
            observe_financial_values(
                conn,
                code=row[0],
                report_date=row[1],
                values=dict(zip(FACTOR_FIELDS, row[2:])),
                data_source="新浪财务指标+摘要",
                observed_at=observed_at,
            )
    return len(rows)


def _list_years(codes):
    """从 stock_basic 查上市日期，取年份作为新浪接口的 start_year 参数"""
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT code, list_date FROM stock_basic WHERE code IN ({','.join('?' * len(codes))})",
            codes,
        ).fetchall()
    return {r["code"]: (r["list_date"][:4] if r["list_date"] else None) for r in rows}


def run(codes, sleep_sec=0.5):
    list_years = _list_years(codes)
    total = 0
    for i, code in enumerate(codes, 1):
        try:
            n = fetch_financial_for_code(code, start_year=list_years.get(code))
            total += n
            log_fetch("financial_indicator", code, "success", f"{n} rows")
        except Exception as e:
            log_fetch("financial_indicator", code, "failed", str(e))
            print(f"[{code}] 抓取失败: {e}")
        if i % 20 == 0:
            print(f"进度 {i}/{len(codes)}")
        time.sleep(sleep_sec)
    print(f"完成，共写入/更新 {total} 条财务记录")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--codes", type=str, default="")
    args = parser.parse_args()

    codes = args.codes.split(",") if args.codes else get_all_codes()
    if not codes:
        print("stock_basic 表为空，请先运行 fetch_basic.py")
    else:
        print(f"准备抓取 {len(codes)} 只股票的财务数据")
        run(codes)
