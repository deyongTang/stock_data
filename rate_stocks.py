"""
rate_stocks.py - 批量跑规则评级，写入 stock_rating 表

用法：
    python rate_stocks.py                 # 只跑规则打分
    python rate_stocks.py --with-llm       # 规则打分 + 大模型点评（较慢，逐只调用大模型API）
    python rate_stocks.py --with-llm --top 20   # 只对得分最高的20只跑大模型点评（省钱省时间）

建议日常用法：每天收盘后先跑一遍纯规则打分（几秒钟，全市场都算），
再对排名靠前的一小部分股票跑大模型点评（大模型调用有延迟和成本，不适合全市场跑）。
"""

import argparse

from db import get_conn
from rating import compute_ratings


def save_ratings(df):
    if df.empty:
        print("没有可评级的数据，请确认 daily_quote / financial_indicator 是否已有数据")
        return

    rows = list(
        df[["code", "rate_date", "value_score", "momentum_score", "quality_score", "total_score", "rating"]]
        .itertuples(index=False, name=None)
    )
    with get_conn() as conn:
        conn.executemany(
            """
            INSERT INTO stock_rating (code, rate_date, value_score, momentum_score, quality_score, total_score, rating)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(code, rate_date) DO UPDATE SET
                value_score=excluded.value_score, momentum_score=excluded.momentum_score,
                quality_score=excluded.quality_score, total_score=excluded.total_score,
                rating=excluded.rating
            """,
            rows,
        )
    print(f"已写入 {len(rows)} 条评级记录（评级日期: {df['rate_date'].iloc[0]}）")


def run_llm_comments(df, top_n=None):
    from llm_rating import generate_comment_for_code

    target = df.sort_values("total_score", ascending=False)
    if top_n:
        target = target.head(top_n)

    for _, r in target.iterrows():
        try:
            comment = generate_comment_for_code(r["code"], r["rate_date"])
            with get_conn() as conn:
                conn.execute(
                    "UPDATE stock_rating SET llm_comment=? WHERE code=? AND rate_date=?",
                    (comment, r["code"], r["rate_date"]),
                )
            print(f"[{r['code']}] {r['name']} 大模型点评完成")
        except Exception as e:
            print(f"[{r['code']}] 大模型点评失败: {e}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--with-llm", action="store_true", help="规则打分之后再跑大模型点评")
    parser.add_argument("--top", type=int, default=None, help="只对得分最高的N只跑大模型点评")
    args = parser.parse_args()

    result = compute_ratings()
    save_ratings(result)

    # 每次评级后自动更新事后收益（90天回看窗口），为策略优化积累数据
    if not result.empty:
        from rating_backtest import compute_performance
        compute_performance(lookback_days=90)

    if args.with_llm and not result.empty:
        run_llm_comments(result, top_n=args.top)
