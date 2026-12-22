"""
daily_update.py - 每日增量更新：初始化数据库表结构（如果还没建） + 抓当天的行情数据

用法：
    python daily_update.py              # 抓今天的行情，写入 daily_quote
    python daily_update.py --date 20260709   # 指定某一天（比如补抓漏掉的交易日）

数据源：默认用腾讯（fetch_daily_tx），东方财富的 push2 接口经常被限流/重置连接，
腾讯是完全不同的服务器，实测更稳定。如果东财恢复了想切回去，把下面的 import 换成
`from fetch_daily import get_all_codes, run as run_daily` 即可。

建议：每个交易日收盘后跑一次，可配合 cron / Windows 计划任务实现自动化。
不跑规则评级，评级请单独跑 python rate_stocks.py。
"""

import argparse
from datetime import datetime

from db import init_db
from fetch_daily import get_all_codes
from fetch_daily_tx import run as run_daily
from astock.db.connection import get_conn
from astock.rating import engine


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", type=str, default=None, help="要抓取的交易日 YYYYMMDD，默认今天")
    args = parser.parse_args()

    date = args.date or datetime.now().strftime("%Y%m%d")

    print("=== 第1步：确保数据库表结构已初始化 ===")
    init_db()

    print(f"\n=== 第2步：抓取 {date} 的行情数据 ===")
    codes = get_all_codes()
    if not codes:
        print("stock_basic 表为空，请先运行 python fetch_basic.py")
        return

    print(f"共 {len(codes)} 只股票")
    run_daily(codes, date, date)

    print("\n=== 第3步：刷新本地行情完整度日历 ===")
    with get_conn() as conn:
        engine.refresh_market_calendar(conn)

    print("\n每日更新完成。想更新评级请另外运行 python rate_stocks.py")


if __name__ == "__main__":
    main()
