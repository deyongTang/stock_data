"""
fetch_news.py - 拉取个股新闻，写入 stock_news 表

这是给大模型分析补的"为什么"数据：财务数字能告诉你ROE跌了，只有新闻能告诉你
是因为行业周期、诉讼、还是管理层变动。数据源 ak.stock_news_em，走的是东方财富
的新闻搜索接口，跟被限流的 push2 行情接口是不同的后端，实测没受影响。

用法：
    python fetch_news.py                          # 抓库里全部股票（每只最近约10条新闻）
    python fetch_news.py --codes 600519,300700     # 只抓指定股票
"""

import argparse
import time

import akshare as ak

from db import get_conn, log_fetch
from fetch_daily import get_all_codes


def fetch_news_for_code(code: str):
    df = ak.stock_news_em(symbol=code)
    if df is None or df.empty:
        return 0

    rows = []
    for _, r in df.iterrows():
        url = r.get("新闻链接")
        if not url:
            continue
        rows.append((
            code,
            r.get("新闻标题"),
            r.get("新闻内容"),
            r.get("发布时间"),
            r.get("文章来源"),
            url,
        ))

    with get_conn() as conn:
        conn.executemany(
            """
            INSERT INTO stock_news (code, title, content, publish_time, source, url)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(url) DO NOTHING
            """,
            rows,
        )
    return len(rows)


def run(codes, sleep_sec=0.5):
    total = 0
    for i, code in enumerate(codes, 1):
        try:
            n = fetch_news_for_code(code)
            total += n
            log_fetch("stock_news", code, "success", f"{n} rows")
        except Exception as e:
            log_fetch("stock_news", code, "failed", str(e))
            print(f"[{code}] 抓取失败: {e}")
        if i % 20 == 0:
            print(f"进度 {i}/{len(codes)}")
        time.sleep(sleep_sec)
    print(f"完成，共写入/更新 {total} 条新闻（同一篇新闻按链接去重，重复不会计入更新）")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--codes", type=str, default="")
    args = parser.parse_args()

    codes = args.codes.split(",") if args.codes else get_all_codes()
    if not codes:
        print("stock_basic 表为空，请先运行 fetch_basic.py")
    else:
        print(f"准备抓取 {len(codes)} 只股票的新闻")
        run(codes)
