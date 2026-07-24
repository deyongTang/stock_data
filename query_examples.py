"""
query_examples.py - 常见选股/回测查询示例

Java类比：
- pandas.read_sql() ≈ 用MyBatis/JPA把查询结果直接映射成List<DTO>，
  只不过Python里映射成的是DataFrame（表格结构），后续可以直接算均线、算收益率。
"""

import pandas as pd

from db import get_conn


def screen_by_fundamentals(min_roe=15, max_debt_ratio=60):
    """
    基本面选股示例：最新报告期 ROE > min_roe% 且 资产负债率 < max_debt_ratio%
    思路：先按股票分组取每只股票最新的一条财务记录，再做条件过滤。
    """
    sql = """
        WITH latest AS (
            SELECT code, MAX(report_date) AS max_date
            FROM financial_indicator
            GROUP BY code
        )
        SELECT f.code, b.name, f.report_date, f.roe, f.debt_ratio, f.eps
        FROM financial_indicator f
        JOIN latest l ON f.code = l.code AND f.report_date = l.max_date
        JOIN stock_basic b ON b.code = f.code
        WHERE f.roe > ? AND f.debt_ratio < ?
        ORDER BY f.roe DESC
    """
    with get_conn() as conn:
        return pd.read_sql_query(sql, conn, params=(min_roe, max_debt_ratio))


def screen_by_momentum(pct_change_min=5.0, turnover_min=3.0, trade_date=None):
    """
    技术面选股示例：某交易日涨幅 > pct_change_min% 且换手率 > turnover_min%
    （放量上涨，常用于短线选股的初筛条件之一）
    """
    with get_conn() as conn:
        if trade_date is None:
            trade_date = conn.execute(
                "SELECT MAX(trade_date) AS d FROM daily_quote"
            ).fetchone()["d"]

        sql = """
            SELECT q.code, b.name, q.trade_date, q.close, q.pct_change, q.turnover
            FROM daily_quote q
            JOIN stock_basic b ON b.code = q.code
            WHERE q.trade_date = ? AND q.pct_change > ? AND q.turnover > ?
            ORDER BY q.pct_change DESC
        """
        return pd.read_sql_query(sql, conn, params=(trade_date, pct_change_min, turnover_min))


def get_price_history(code: str) -> pd.DataFrame:
    """取单只股票完整历史行情，用于后续算均线/做简单回测"""
    with get_conn() as conn:
        df = pd.read_sql_query(
            "SELECT trade_date, open, close, high, low, volume FROM daily_quote WHERE code=? ORDER BY trade_date",
            conn, params=(code,),
        )
    df["trade_date"] = pd.to_datetime(df["trade_date"])
    return df.set_index("trade_date")


def simple_ma_backtest(code: str, short_win=5, long_win=20):
    """
    最简单的均线金叉/死叉回测示例：
    短均线上穿长均线 -> 买入信号；短均线下穿长均线 -> 卖出信号
    只是演示DataFrame怎么算指标，不是严谨的回测框架（没考虑手续费、滑点等）
    """
    df = get_price_history(code)
    if df.empty:
        print(f"{code} 没有行情数据，请先抓取")
        return None

    df["ma_short"] = df["close"].rolling(short_win).mean()
    df["ma_long"] = df["close"].rolling(long_win).mean()
    df["signal"] = 0
    df.loc[df["ma_short"] > df["ma_long"], "signal"] = 1   # 持仓
    df["position_change"] = df["signal"].diff()

    buys = df[df["position_change"] == 1]
    sells = df[df["position_change"] == -1]
    print(f"{code} 均线策略：买入信号 {len(buys)} 次，卖出信号 {len(sells)} 次")
    return df


if __name__ == "__main__":
    print("=== 基本面选股：ROE>15%, 负债率<60% ===")
    print(screen_by_fundamentals().head(20))

    print("\n=== 技术面选股：最新交易日涨幅>5%且换手率>3% ===")
    print(screen_by_momentum().head(20))
