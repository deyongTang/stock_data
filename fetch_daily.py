"""
fetch_daily.py - 拉取日线行情，写入 daily_quote 表

用法：
    python fetch_daily.py                  # 抓取数据库里全部股票的近90天行情（默认）
    python fetch_daily.py --start 20200101  # 指定起始日期，抓全历史
    python fetch_daily.py --codes 600519,000001   # 只抓指定股票（调试用）

Java类比：
- argparse ≈ 你在Java里用的 picocli / Spring Boot的CommandLineRunner + @Value 解析启动参数
- time.sleep(0.3) ≈ 简单的限流，正经项目里Java可能会用Guava RateLimiter，这里量小用sleep够用
"""

import argparse
import time
from datetime import datetime, timedelta

import akshare as ak

from db import get_conn, log_fetch


def get_all_codes():
    with get_conn() as conn:
        rows = conn.execute("SELECT code FROM stock_basic").fetchall()
    return [r["code"] for r in rows]


def fetch_daily_for_code(code: str, start_date: str, end_date: str):
    """
    抓取单只股票的日线行情。
    ak.stock_zh_a_hist 返回列：日期,开盘,收盘,最高,最低,成交量,成交额,振幅,涨跌幅,涨跌额,换手率
    adjust="qfq" 表示前复权价格，做回测/技术分析一般都用前复权，避免除权除息造成的价格跳空干扰。
    """
    df = ak.stock_zh_a_hist(
        symbol=code, period="daily",
        start_date=start_date, end_date=end_date,
        adjust="qfq",
    )
    if df is None or df.empty:
        return 0

    rows = [
        (
            code,
            str(r["日期"]),
            r["开盘"], r["收盘"], r["最高"], r["最低"],
            r["成交量"], r["成交额"], r["振幅"],
            r["涨跌幅"], r["涨跌额"], r["换手率"],
        )
        for _, r in df.iterrows()
    ]

    with get_conn() as conn:
        conn.executemany(
            """
            INSERT INTO daily_quote
                (code, trade_date, open, close, high, low, volume, amount, amplitude, pct_change, change, turnover)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(code, trade_date) DO UPDATE SET
                open=excluded.open, close=excluded.close, high=excluded.high, low=excluded.low,
                volume=excluded.volume, amount=excluded.amount, amplitude=excluded.amplitude,
                pct_change=excluded.pct_change, change=excluded.change, turnover=excluded.turnover
            """,
            rows,
        )
        conn.executemany("""
            INSERT INTO daily_quote_lineage (code,trade_date,ohlcv_source,price_adjustment,ohlcv_fetched_at,derived_source,derived_status,derived_fetched_at,amount_turnover_source,amount_turnover_fetched_at)
            VALUES (?,?,'东方财富历史 qfq','qfq',datetime('now','localtime'),'东方财富历史 qfq','native',datetime('now','localtime'),'东方财富历史 qfq',datetime('now','localtime'))
            ON CONFLICT(code,trade_date) DO UPDATE SET ohlcv_source=excluded.ohlcv_source,price_adjustment=excluded.price_adjustment,ohlcv_fetched_at=excluded.ohlcv_fetched_at,derived_source=excluded.derived_source,derived_status=excluded.derived_status,derived_fetched_at=excluded.derived_fetched_at,amount_turnover_source=excluded.amount_turnover_source,amount_turnover_fetched_at=excluded.amount_turnover_fetched_at
        """, [(code, str(r["日期"])) for _, r in df.iterrows()])
    return len(rows)


def run(codes, start_date, end_date, sleep_sec=0.3):
    total = 0
    for i, code in enumerate(codes, 1):
        try:
            n = fetch_daily_for_code(code, start_date, end_date)
            total += n
            log_fetch("daily_quote", code, "success", f"{n} rows")
        except Exception as e:
            log_fetch("daily_quote", code, "failed", str(e))
            print(f"[{code}] 抓取失败: {e}")
        if i % 20 == 0:
            print(f"进度 {i}/{len(codes)}，累计写入 {total} 条")
        time.sleep(sleep_sec)
    print(f"完成，共写入/更新 {total} 条日线行情")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--codes", type=str, default="", help="逗号分隔的股票代码，不传则抓全库")
    parser.add_argument("--start", type=str, default=None, help="起始日期 YYYYMMDD，默认近90天")
    parser.add_argument("--end", type=str, default=None, help="结束日期 YYYYMMDD，默认今天")
    args = parser.parse_args()

    end_date = args.end or datetime.now().strftime("%Y%m%d")
    start_date = args.start or (datetime.now() - timedelta(days=90)).strftime("%Y%m%d")

    codes = args.codes.split(",") if args.codes else get_all_codes()
    if not codes:
        print("stock_basic 表为空，请先运行 fetch_basic.py")
    else:
        print(f"准备抓取 {len(codes)} 只股票，{start_date} ~ {end_date}")
        run(codes, start_date, end_date)
