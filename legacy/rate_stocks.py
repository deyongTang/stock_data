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

from _compat import enable_src_package

enable_src_package()

from astock.db.connection import get_conn
from astock.rating.engine import RatingGateError, compute_ratings
from astock.rating.persistence import save_ratings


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
    parser.add_argument("--as-of", type=str, default=None, help="评级数据截止日 YYYY-MM-DD")
    parser.add_argument("--with-llm", action="store_true", help="规则打分之后再跑大模型点评")
    parser.add_argument("--top", type=int, default=None, help="只对得分最高的N只跑大模型点评")
    args = parser.parse_args()

    try:
        result = compute_ratings(as_of_date=args.as_of)
    except RatingGateError as error:
        print(error)
        raise SystemExit(2) from error
    save_ratings(result)

    # 每次评级后自动更新事后收益（90天回看窗口），为策略优化积累数据
    if not result.empty:
        from rating_backtest import compute_performance
        compute_performance(lookback_days=90)

    if args.with_llm and not result.empty:
        run_llm_comments(result, top_n=args.top)
