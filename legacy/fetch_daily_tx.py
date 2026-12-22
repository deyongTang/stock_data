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


class TencentQuoteStructureError(RuntimeError):
    """腾讯日线响应结构异常。

    2026-08-03 实测：param 日期必须是虚线 YYYY-MM-DD；紧凑 YYYYMMDD 会让响应的
    ``data`` 变成空 list，旧代码 ``.get(symbol)`` 因此崩溃。本异常让调用方（fetch_daily_tx
    的 run → hot_pool_daily）把结构异常记为 daily_quote_tx/failed，**绝不**把
    "结构异常/空响应" 误判为 "非交易日 / 0 行"。
    """


def _to_dashed(value: str) -> str:
    """YYYYMMDD → YYYY-MM-DD；已是虚线格式则原样返回。"""
    value = value.strip()
    if "-" in value:
        return value
    if len(value) != 8 or not value.isdigit():
        raise TencentQuoteStructureError(f"腾讯响应结构异常：param 日期格式非法 {value!r}")
    return f"{value[:4]}-{value[4:6]}-{value[6:]}"


def _is_day_row(value) -> bool:
    """判断一条日线行：列表/元组、至少 6 字段、首字段为合法日期。"""
    if not isinstance(value, (list, tuple)) or len(value) < 6:
        return False
    try:
        datetime.strptime(str(value[0]).strip(), "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _extract_qfq_rows(data, symbol):
    """从响应 data 中解析目标 symbol 的日线行数组；结构异常 fail-closed。

    兼容两种结构：
    - dict（当前真实结构，虚线日期）：data[symbol]['qfqday'|'day'|'hfqday']
    - list（紧凑日期/未来变化）：若是扁平日线行数组则直接采用；若是
      [{'symbol': {'qfqday': [...]}}] 包装则取出；否则视为异常。
    """
    if isinstance(data, dict):
        sym = data.get(symbol)
        if not isinstance(sym, dict):
            raise TencentQuoteStructureError(
                f"腾讯响应结构异常：data 缺少目标 symbol {symbol!r}（data 键: {list(data.keys())}）"
            )
        for key in ("qfqday", "day", "hfqday"):
            arr = sym.get(key)
            if isinstance(arr, list):
                return arr
        raise TencentQuoteStructureError(
            f"腾讯响应结构异常：symbol {symbol!r} 下缺少 day/qfqday/hfqday 数组"
        )
    if isinstance(data, list):
        if data and all(_is_day_row(row) for row in data):
            return data  # data 本身就是日线行数组
        for item in data:
            if isinstance(item, dict) and isinstance(item.get(symbol), dict):
                for key in ("qfqday", "day", "hfqday"):
                    arr = item[symbol].get(key)
                    if isinstance(arr, list):
                        return arr
        raise TencentQuoteStructureError(
            f"腾讯响应结构异常：data 为 list 且不含 {symbol!r} 的日线数组"
        )
    raise TencentQuoteStructureError(f"腾讯响应结构异常：data 类型未知 {type(data).__name__}")


def _validate_rows(rows, symbol):
    """严格校验日线行：数组非空、每行至少 6 个字段、首字段为合法日期。"""
    if not rows:
        raise TencentQuoteStructureError(f"腾讯响应结构异常：{symbol} 日线数组为空")
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            size = len(row) if isinstance(row, (list, tuple)) else type(row).__name__
            raise TencentQuoteStructureError(f"腾讯响应结构异常：日线行字段数不足（{size} < 6）")
        date_text = str(row[0]).strip()
        try:
            datetime.strptime(date_text, "%Y-%m-%d")
        except ValueError:
            raise TencentQuoteStructureError(
                f"腾讯响应结构异常：日线行日期非法 {date_text!r}"
            ) from None


def _fetch_qfq_history(symbol: str, start_date: str, end_date: str):
    """Tencent fqkline endpoint: one HTTP request, unlike akshare's year loop.

    2026-08-03 实测根因：param 日期必须是虚线 YYYY-MM-DD；紧凑 YYYYMMDD 会让 data
    变为空 list。本适配器把日期转成虚线格式（单请求跨年份不变），并同时兼容 dict 与
    list 结构；对空响应 / 类型未知 / 缺 symbol / 字段异常一律抛出
    TencentQuoteStructureError（消息含"腾讯响应结构异常"），绝不静默返回空行情。

    2026-08-05 实测：newfqkline/get 在任何起止窗口下都稳定返回最近 640 个交易日
    且包含当天；fqkline/get 对部分窗口会滞后一天（例如 2026-01-01..2027-12-31
    只返回到 2026-08-04）。这里改用 newfqkline/get，仍然单次请求。
    """
    url = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
    param = f"{symbol},day,{_to_dashed(start_date)},{_to_dashed(end_date)},640,qfq"
    response = requests.get(url, params={"param": param}, timeout=15)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise TencentQuoteStructureError(f"腾讯响应结构异常：顶层类型 {type(payload).__name__}")
    rows = _extract_qfq_rows(payload.get("data"), symbol)
    _validate_rows(rows, symbol)
    df = pd.DataFrame([row[:6] for row in rows], columns=["date", "open", "close", "high", "low", "amount"])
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
