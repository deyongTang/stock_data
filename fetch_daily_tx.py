"""
fetch_daily_tx.py - 拉取日线行情（腾讯数据源），写入 daily_quote 表

背景：ak.stock_zh_a_hist（东方财富接口）被限流/被反爬拦截时，用这个脚本作为备用数据源。
底层调用 ak.stock_zh_a_hist_tx，域名是 proxy.finance.qq.com，跟东方财富是完全不同的服务器，
两边限流状态互不影响。

局限：
- 腾讯接口不返回成交额（元）、换手率，这里用 None 占位；涨跌幅/涨跌额/振幅是本脚本自己用相邻交易日收盘价算出来的
- 不支持北交所（BJ）代码，会在 fetch_log 里记为 failed，不影响其他股票

用法：
    python fetch_daily_tx.py                          # 抓库里全部股票（沪深）
    python fetch_daily_tx.py --codes 600519,300700     # 只抓指定股票
    python fetch_daily_tx.py --start 20250101
"""

import argparse
import time
from datetime import datetime, timedelta

import akshare as ak
import requests
import pandas as pd

from db import get_conn, log_fetch
from fetch_daily import get_all_codes


def _tx_symbol(code: str) -> str:
    if code.startswith(("60", "68")):
        return f"sh{code}"
    if code.startswith(("00", "30")):
        return f"sz{code}"
    return None  # 北交所等腾讯接口不支持，返回None让调用方跳过


def _fetch_qfq_history(symbol: str, start_date: str, end_date: str):
    """Tencent fqkline endpoint: one HTTP request, unlike akshare's year loop."""
    url = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get"
    response = requests.get(url, params={"param": f"{symbol},day,{start_date},{end_date},640,qfq"}, timeout=15)
    response.raise_for_status()
    values = response.json().get("data", {}).get(symbol, {}).get("qfqday", [])
    df = pd.DataFrame(values, columns=["date", "open", "close", "high", "low", "amount"])
    for column in ("open", "close", "high", "low", "amount"):
        df[column] = pd.to_numeric(df[column], errors="coerce")
    return df


def fetch_daily_tx_for_code(code: str, start_date: str, end_date: str):
    symbol = _tx_symbol(code)
    if symbol is None:
        return 0

    # One request only: 400 calendar days reliably crosses normal holidays; a longer
    # suspension degrades to explicit missing prior-close rather than another source.
    context_start = (datetime.strptime(start_date, "%Y%m%d") - timedelta(days=400)).strftime("%Y%m%d")
    df = _fetch_qfq_history(symbol, context_start, end_date)
    if df is None or df.empty:
        return 0

    df = df.sort_values("date").reset_index(drop=True)
    df["prev_close"] = df["close"].shift(1)
    df["change"] = df["close"] - df["prev_close"]
    df["pct_change"] = (df["change"] / df["prev_close"] * 100).round(2)
    df["amplitude"] = ((df["high"] - df["low"]) / df["prev_close"] * 100).round(2)

    requested = df[(df["date"].astype(str) >= start_date[:4] + "-" + start_date[4:6] + "-" + start_date[6:]) & (df["date"].astype(str) <= end_date[:4] + "-" + end_date[4:6] + "-" + end_date[6:])]
    rows = [
        (
            code,
            str(r["date"]),
            r["open"], r["close"], r["high"], r["low"],
            r["amount"],  # 腾讯接口这一列实际是成交量（手），不是成交额
            None,  # 成交额（元）腾讯接口不提供
            r["amplitude"] if pd_notna(r["amplitude"]) else None,
            r["pct_change"] if pd_notna(r["pct_change"]) else None,
            r["change"] if pd_notna(r["change"]) else None,
            None,  # 换手率腾讯接口不提供
        )
        for _, r in requested.iterrows()
    ]

    with get_conn() as conn:
        conn.executemany(
            """
            INSERT INTO daily_quote
                (code, trade_date, open, close, high, low, volume, amount, amplitude, pct_change, change, turnover)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(code, trade_date) DO UPDATE SET
                open=excluded.open, close=excluded.close, high=excluded.high, low=excluded.low,
                volume=excluded.volume, amplitude=excluded.amplitude,
                pct_change=excluded.pct_change, change=excluded.change
            """,
            rows,
        )
        lineage = []
        for _, r in requested.iterrows():
            previous = df.loc[r.name - 1, "date"] if r.name > 0 else None
            status = "derived_from_prior_close" if pd_notna(r["prev_close"]) else "missing_prior_close"
            lineage.append((code, str(r["date"]), "腾讯历史 qfq", "qfq", "腾讯历史 qfq", str(previous) if pd_notna(previous) else None, status))
        conn.executemany("""
            INSERT INTO daily_quote_lineage (code,trade_date,ohlcv_source,price_adjustment,ohlcv_fetched_at,derived_source,previous_trade_date,derived_status,derived_fetched_at)
            VALUES (?,? ,?, ?,datetime('now','localtime'), ?,?,?,datetime('now','localtime'))
            ON CONFLICT(code,trade_date) DO UPDATE SET ohlcv_source=excluded.ohlcv_source,price_adjustment=excluded.price_adjustment,ohlcv_fetched_at=excluded.ohlcv_fetched_at,derived_source=excluded.derived_source,previous_trade_date=excluded.previous_trade_date,derived_status=excluded.derived_status,derived_fetched_at=excluded.derived_fetched_at
        """, lineage)
    return len(rows)


def pd_notna(v):
    import pandas as pd
    return pd.notna(v)


def run(codes, start_date, end_date, sleep_sec=0.3):
    total = 0
    skipped = 0
    for i, code in enumerate(codes, 1):
        try:
            n = fetch_daily_tx_for_code(code, start_date, end_date)
            if n == 0 and _tx_symbol(code) is None:
                skipped += 1
                continue
            total += n
            log_fetch("daily_quote_tx", code, "success", f"{n} rows")
        except Exception as e:
            log_fetch("daily_quote_tx", code, "failed", str(e))
            print(f"[{code}] 抓取失败: {e}")
        if i % 20 == 0:
            print(f"进度 {i}/{len(codes)}，累计写入 {total} 条")
        time.sleep(sleep_sec)
    print(f"完成，共写入/更新 {total} 条日线行情（跳过不支持的代码 {skipped} 个，如北交所）")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--codes", type=str, default="", help="逗号分隔的股票代码，不传则抓全库")
    parser.add_argument("--start", type=str, default=None, help="起始日期 YYYYMMDD，默认近90天")
    parser.add_argument("--end", type=str, default=None, help="结束日期 YYYYMMDD，默认今天")
    parser.add_argument("--sleep", type=float, default=0.3, help="每只股票抓取后的等待秒数，默认0.3")
    args = parser.parse_args()

    end_date = args.end or datetime.now().strftime("%Y%m%d")
    start_date = args.start or (datetime.now() - timedelta(days=90)).strftime("%Y%m%d")

    codes = args.codes.split(",") if args.codes else get_all_codes()
    if not codes:
        print("stock_basic 表为空，请先运行 fetch_basic.py")
    else:
        print(f"准备抓取 {len(codes)} 只股票，{start_date} ~ {end_date}（数据源：腾讯）")
        run(codes, start_date, end_date, sleep_sec=max(0, args.sleep))
