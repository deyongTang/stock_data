"""
rating.py - 规则打分核心逻辑（量化因子评级）

设计思路：
1. 只用现有两张表就能算出三类经典量化因子，不需要额外数据源：
   - 价值因子(value)：简易PE = 最新收盘价 / 最新EPS，越低越"便宜"，得分越高
   - 动量因子(momentum)：近20个交易日涨跌幅，越强得分越高（趋势跟随的逻辑）
   - 质量因子(quality)：ROE、毛利率越高越好，资产负债率越低越好
2. 每个因子在"全市场当天"做分位数排名（cross-sectional rank），转成0-100分。
   这是量化里的标准做法：不是看绝对值，而是看这只股票在全市场里排第几，
   避免不同量纲的指标没法比较（PE和ROE数值范围完全不同）。
3. 综合得分 = 三个因子加权求和，再映射成 A/B/C/D/F 评级档位。

Java类比：
- pandas 的 rank(pct=True) 有点像你自己写一个 Comparator 排序后算 (index/total)，
  但pandas帮你处理了并列排名、缺失值等边界情况，不用手写。
- 这里没有用真实的机器学习模型，纯粹是"加权评分卡"，
  这是金融行业最经典也最容易解释给业务/客户听的评级方法（对应Java里你熟悉的"规则引擎"）。
"""

from datetime import datetime

import pandas as pd

from astock.db.connection import get_conn

# 三个因子的权重，加起来等于1，可以按自己的偏好调整
WEIGHTS = {"value": 0.3, "momentum": 0.3, "quality": 0.4}

RATING_BANDS = [
    (80, "A"),  # >=80分
    (60, "B"),  # >=60分
    (40, "C"),  # >=40分
    (20, "D"),  # >=20分
    (0, "F"),   # 其余
]


def _rating_label(score: float) -> str:
    for threshold, label in RATING_BANDS:
        if score >= threshold:
            return label
    return "F"


def _percentile_score(series: pd.Series, ascending: bool) -> pd.Series:
    """
    把一列指标转换成0-100的全市场分位数得分。
    ascending=True 表示"数值越小越好"（比如PE、负债率），排名要反过来算分。
    """
    ranked = series.rank(pct=True, ascending=not ascending)
    return (ranked * 100).round(2)


def load_factor_raw_data() -> pd.DataFrame:
    """
    从数据库拼出算因子需要的原始数据：
    - 每只股票最新一条财务记录（EPS、ROE、负债率、毛利率）
    - 每只股票最新收盘价 + 20个交易日前收盘价（算动量）
    """
    with get_conn() as conn:
        fin = pd.read_sql_query(
            """
            WITH latest AS (
                SELECT code, MAX(report_date) AS max_date
                FROM financial_indicator GROUP BY code
            )
            SELECT f.code, f.eps, f.roe, f.debt_ratio, f.gross_margin
            FROM financial_indicator f
            JOIN latest l ON f.code = l.code AND f.report_date = l.max_date
            """,
            conn,
        )

        price = pd.read_sql_query(
            """
            WITH ranked AS (
                SELECT code, trade_date, close,
                       ROW_NUMBER() OVER (PARTITION BY code ORDER BY trade_date DESC) AS rn
                FROM daily_quote
            )
            SELECT code, trade_date, close, rn FROM ranked WHERE rn IN (1, 20)
            """,
            conn,
        )

        basic = pd.read_sql_query("SELECT code, name FROM stock_basic", conn)

    if price.empty:
        return pd.DataFrame()

    latest_price = price[price["rn"] == 1][["code", "close", "trade_date"]].rename(
        columns={"close": "latest_close", "trade_date": "rate_date"}
    )
    old_price = price[price["rn"] == 20][["code", "close"]].rename(columns={"close": "close_20d_ago"})

    df = basic.merge(latest_price, on="code", how="inner")
    df = df.merge(old_price, on="code", how="left")
    df = df.merge(fin, on="code", how="left")

    df["mom_20d"] = (df["latest_close"] / df["close_20d_ago"] - 1) * 100
    # 简易PE：EPS<=0（亏损股）直接给一个很差的PE，避免除以负数算出诡异的结果
    df["pe_approx"] = df.apply(
        lambda r: r["latest_close"] / r["eps"] if pd.notna(r["eps"]) and r["eps"] > 0 else 9999,
        axis=1,
    )
    return df


def compute_ratings() -> pd.DataFrame:
    """计算全市场评级，返回可以直接写库的DataFrame"""
    df = load_factor_raw_data()
    if df.empty:
        return df

    rate_date = df["rate_date"].max()

    df["value_score"] = _percentile_score(df["pe_approx"], ascending=True)      # PE越低分越高
    df["momentum_score"] = _percentile_score(df["mom_20d"], ascending=False)    # 涨幅越大分越高
    # 质量因子：ROE、毛利率越高越好，负债率越低越好，三者各占1/3再求平均。
    # 毛利率这个字段数据源（新浪财务指标接口）目前全market性地缺失，
    # 缺了就只用ROE+负债率两项平均，避免因为一列全NaN把整个质量分算成NaN。
    q_roe = _percentile_score(df["roe"].fillna(df["roe"].median()), ascending=False)
    q_debt = _percentile_score(df["debt_ratio"].fillna(df["debt_ratio"].median()), ascending=True)
    if df["gross_margin"].notna().any():
        q_gm = _percentile_score(df["gross_margin"].fillna(df["gross_margin"].median()), ascending=False)
        df["quality_score"] = ((q_roe + q_gm + q_debt) / 3).round(2)
    else:
        df["quality_score"] = ((q_roe + q_debt) / 2).round(2)

    df["total_score"] = (
        df["value_score"] * WEIGHTS["value"]
        + df["momentum_score"] * WEIGHTS["momentum"]
        + df["quality_score"] * WEIGHTS["quality"]
    ).round(2)
    df["rating"] = df["total_score"].apply(_rating_label)
    df["rate_date"] = rate_date

    return df[["code", "name", "rate_date", "value_score", "momentum_score", "quality_score", "total_score", "rating"]]


if __name__ == "__main__":
    result = compute_ratings()
    print(result.sort_values("total_score", ascending=False).head(20))
