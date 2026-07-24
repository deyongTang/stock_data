"""rating_backtest.py — 计算历史评级的事后实际收益，填充 rating_performance 表

每次跑完 rate_stocks.py 后建议调用一次（rate_stocks.py 默认自动调用）；
也可以单独运行：
    python rating_backtest.py              # 回看最近 90 个日历天
    python rating_backtest.py --lookback 180
"""

import argparse
from datetime import datetime, timedelta

import pandas as pd

from db import get_conn, init_db, log_fetch

HORIZONS = [5, 10, 20, 60]   # 前瞻收益窗口（交易日数）


def build_trading_calendar(conn) -> list[str]:
    """从 daily_quote 推断真实交易日历：取有 ≥100 只股票行情的日期。"""
    rows = conn.execute(
        "SELECT trade_date FROM daily_quote "
        "GROUP BY trade_date HAVING COUNT(DISTINCT code) >= 100 "
        "ORDER BY trade_date"
    ).fetchall()
    return [r["trade_date"] for r in rows]


def compute_performance(lookback_days: int = 90) -> int:
    """
    对 stock_rating 表中 lookback_days 天内的评级逐条计算事后收益，
    写入 rating_performance（已存在的行只更新收益字段，不重置）。
    返回写入/更新的行数。
    """
    with get_conn() as conn:
        calendar = build_trading_calendar(conn)
        if not calendar:
            print("交易日历为空，请先确认 daily_quote 已有数据")
            return 0
        cal_index = {d: i for i, d in enumerate(calendar)}

        since = (datetime.now() - timedelta(days=lookback_days)).strftime("%Y-%m-%d")

        ratings = conn.execute(
            """
            SELECT r.code, r.rate_date, r.rating, r.total_score,
                   r.value_score, r.momentum_score, r.quality_score
            FROM stock_rating r
            WHERE r.rate_date >= ?
            ORDER BY r.rate_date
            """,
            (since,),
        ).fetchall()

        if not ratings:
            print("没有可计算的历史评级，请先运行 rate_stocks.py")
            return 0

        # 一次性取出所有相关价格，避免逐行查询
        codes = list({r["code"] for r in ratings})
        placeholders = ",".join("?" * len(codes))
        price_rows = conn.execute(
            f"SELECT code, trade_date, close FROM daily_quote "
            f"WHERE code IN ({placeholders}) AND trade_date >= ? AND close IS NOT NULL",
            (*codes, since),
        ).fetchall()
        price_map: dict[tuple, float] = {
            (r["code"], r["trade_date"]): r["close"] for r in price_rows
        }

        rows_to_upsert = []
        for r in ratings:
            code, rate_date = r["code"], r["rate_date"]
            if rate_date not in cal_index:
                continue
            idx = cal_index[rate_date]
            close_on_rate = price_map.get((code, rate_date))
            if close_on_rate is None:
                continue

            fwd: dict[str, float | None] = {}
            for n in HORIZONS:
                fwd_idx = idx + n
                if fwd_idx >= len(calendar):
                    fwd[f"return_{n}d"] = None
                    continue
                fwd_close = price_map.get((code, calendar[fwd_idx]))
                fwd[f"return_{n}d"] = (
                    round((fwd_close / close_on_rate - 1) * 100, 4)
                    if fwd_close
                    else None
                )

            rows_to_upsert.append((
                code, rate_date,
                r["rating"], r["total_score"],
                r["value_score"], r["momentum_score"], r["quality_score"],
                close_on_rate,
                fwd["return_5d"], fwd["return_10d"],
                fwd["return_20d"], fwd["return_60d"],
            ))

        if not rows_to_upsert:
            print("所有评级均未到期（前瞻窗口内暂无行情），稍后再试")
            return 0

        conn.executemany(
            """
            INSERT INTO rating_performance
                (code, rate_date, rating, total_score,
                 value_score, momentum_score, quality_score,
                 close_on_rate, return_5d, return_10d, return_20d, return_60d)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(code, rate_date) DO UPDATE SET
                return_5d   = excluded.return_5d,
                return_10d  = excluded.return_10d,
                return_20d  = excluded.return_20d,
                return_60d  = excluded.return_60d,
                computed_at = datetime('now', 'localtime')
            """,
            rows_to_upsert,
        )

    n = len(rows_to_upsert)
    print(f"已更新 {n} 条评级收益记录（回看 {lookback_days} 天）")
    log_fetch("rating_backtest", None, "success",
              f"upsert {n} rows, lookback={lookback_days}d")
    return n


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="计算历史评级的事后收益")
    parser.add_argument("--lookback", type=int, default=90,
                        help="回看多少个日历天（默认90）")
    args = parser.parse_args()
    init_db()
    compute_performance(args.lookback)
