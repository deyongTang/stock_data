"""
main.py - 一键初始化并抓取全部数据

用法：
    python main.py                 # 建库 + 抓基本信息 + 抓近90天行情
    python main.py --full-history --start 20190101   # 抓全历史行情（耗时较长）
    python main.py --skip-financial                   # 跳过财务数据（财务接口较慢）

这是整个项目的入口，类似Java里的 Application.main() / Spring Boot启动类，
负责把各个模块串起来按顺序执行。
"""

import argparse

from db import init_db
from fetch_basic import fetch_stock_basic
from fetch_daily import run as run_daily
from fetch_financial import run as run_financial
from rating import compute_ratings
from rate_stocks import save_ratings


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", type=str, default=None, help="行情起始日期 YYYYMMDD")
    parser.add_argument("--end", type=str, default=None, help="行情结束日期 YYYYMMDD")
    parser.add_argument("--skip-financial", action="store_true", help="跳过财务数据抓取")
    args = parser.parse_args()

    from datetime import datetime, timedelta
    end_date = args.end or datetime.now().strftime("%Y%m%d")
    start_date = args.start or (datetime.now() - timedelta(days=90)).strftime("%Y%m%d")

    print("=== 第1步：初始化数据库表结构 ===")
    init_db()

    print("\n=== 第2步：抓取股票基本信息 ===")
    codes = fetch_stock_basic()

    print(f"\n=== 第3步：抓取日线行情 ({start_date} ~ {end_date}) ===")
    print("提示：全市场5000+只股票逐个抓取耗时较长（预计30-60分钟），可先用 --codes 测试少量股票")
    run_daily(codes, start_date, end_date)

    if not args.skip_financial:
        print("\n=== 第4步：抓取财务指标 ===")
        run_financial(codes)

    print("\n=== 第5步：跑规则评级 ===")
    rating_df = compute_ratings()
    save_ratings(rating_df)

    print("\n全部完成，数据库文件: a_stock.db")
    print("提示：想让大模型点评评分靠前的股票，跑 python rate_stocks.py --with-llm --top 20")
    print("提示：想让Claude Desktop直接查询这个库，把 mcp_server.py 配置成MCP server（见README）")


if __name__ == "__main__":
    main()
