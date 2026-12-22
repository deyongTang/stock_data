"""strategy_review.py — 策略效果评估报告 + 大模型权重优化提示

积累一定历史数据后（建议 ≥30 条有效收益记录）运行：
    python strategy_review.py              # 分析 20 日收益，≥30 个样本
    python strategy_review.py --horizon 10
    python strategy_review.py --horizon 20 --min-samples 50

输出：
    - 终端打印统计摘要
    - reports/strategy_review_YYYY-MM-DD.md （可直接粘贴给大模型分析）
"""

import argparse
from datetime import datetime
from pathlib import Path

import pandas as pd
from scipy import stats

from astock.db.connection import get_conn
from astock.rating.engine import WEIGHTS as CURRENT_WEIGHTS   # 读取当前权重，保持与 rating.py 同步


def format_quality_summary(df: pd.DataFrame) -> list[str]:
    """Return quality disclosure lines for every report outcome, including empty data."""
    return [
        f"质量排除：过期价格无效评级日 {df.attrs.get('invalid_dates', 0)} 个",
        f"质量排除：缺少质量登记评级日 {df.attrs.get('unregistered_dates', 0)} 个",
        f"质量登记可用评级日 {df.attrs.get('quality_usable_dates', 0)} 个",
        f"实际具有成熟收益并进入分析的评级日 {df.attrs.get('analysis_dates', 0)} 个",
        f"财务输入：实际披露观察 {df.attrs.get('financial_actual_inputs', 0)} 条",
        f"财务输入：估算披露观察 {df.attrs.get('financial_estimated_inputs', 0)} 条",
        f"财务输入：无合格观察 {df.attrs.get('financial_missing_inputs', 0)} 条",
        f"财务输入：未登记旧跑批 {df.attrs.get('financial_unregistered_runs', 0)} 个",
        f"财务输入：所选观察存在空因子 {df.attrs.get('financial_null_factor_inputs', 0)} 条",
        f"财务输入：所选非标准报告期 {df.attrs.get('financial_nonstandard_inputs', 0)} 条",
    ]


def load_performance(horizon: int, min_samples: int) -> pd.DataFrame:
    col = f"return_{horizon}d"
    with get_conn() as conn:
        quality_counts = conn.execute(
            """
            WITH rating_dates AS (
                SELECT DISTINCT rate_date FROM stock_rating
            ), classified AS (
                SELECT p.rate_date,
                       EXISTS(SELECT 1 FROM rating_run r WHERE r.as_of_date = p.rate_date) AS has_registry,
                       EXISTS(SELECT 1 FROM rating_run r WHERE r.as_of_date = p.rate_date
                              AND r.data_quality = 'invalid_stale_price') AS is_invalid,
                       EXISTS(SELECT 1 FROM rating_run r WHERE r.as_of_date = p.rate_date
                              AND r.data_quality != 'invalid_stale_price') AS is_usable
                FROM rating_dates p
            )
            SELECT SUM(CASE WHEN has_registry AND is_invalid AND NOT is_usable THEN 1 ELSE 0 END),
                   SUM(CASE WHEN NOT has_registry THEN 1 ELSE 0 END),
                   SUM(CASE WHEN is_usable THEN 1 ELSE 0 END)
            FROM classified
            """
        ).fetchone()
        df = pd.read_sql_query(
            f"""
            SELECT p.code, p.rate_date, p.rating, p.total_score,
                   p.value_score, p.momentum_score, p.quality_score,
                   p.{col} AS forward_return
            FROM rating_performance p
            WHERE p.{col} IS NOT NULL
              AND EXISTS (
                  SELECT 1 FROM rating_run r
                  WHERE r.as_of_date = p.rate_date
                    AND r.data_quality != 'invalid_stale_price'
              )
            """,
            conn,
        )
        has_financial_inputs = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rating_financial_input'"
        ).fetchone() is not None
        if has_financial_inputs:
            financial_counts = conn.execute(
                """
                SELECT
                    SUM(i.selection_status='selected_actual'),
                    SUM(i.selection_status='selected_estimated'),
                    SUM(i.selection_status='no_eligible_observation'),
                    SUM(i.observation_id IS NOT NULL AND (
                        o.eps IS NULL OR o.roe IS NULL OR o.debt_ratio IS NULL OR o.gross_margin IS NULL
                    )),
                    SUM(i.observation_id IS NOT NULL AND substr(o.report_date,6,5)
                        NOT IN ('03-31','06-30','09-30','12-31'))
                FROM rating_financial_input i
                JOIN rating_run r ON r.run_id=i.run_id
                LEFT JOIN financial_observation o ON o.observation_id=i.observation_id
                WHERE r.data_quality!='invalid_stale_price'
                """
            ).fetchone()
            unregistered_runs = conn.execute(
                """SELECT COUNT(*) FROM rating_run r
                   WHERE r.data_quality!='invalid_stale_price'
                     AND NOT EXISTS (SELECT 1 FROM rating_financial_input i WHERE i.run_id=r.run_id)"""
            ).fetchone()[0]
        else:
            financial_counts = (0, 0, 0, 0, 0)
            unregistered_runs = quality_counts[2] or 0
    df.attrs["invalid_dates"] = quality_counts[0] or 0
    df.attrs["unregistered_dates"] = quality_counts[1] or 0
    df.attrs["quality_usable_dates"] = quality_counts[2] or 0
    df.attrs["analysis_dates"] = df["rate_date"].nunique() if not df.empty else 0
    df.attrs["financial_actual_inputs"] = financial_counts[0] or 0
    df.attrs["financial_estimated_inputs"] = financial_counts[1] or 0
    df.attrs["financial_missing_inputs"] = financial_counts[2] or 0
    df.attrs["financial_null_factor_inputs"] = financial_counts[3] or 0
    df.attrs["financial_nonstandard_inputs"] = financial_counts[4] or 0
    df.attrs["financial_unregistered_runs"] = unregistered_runs
    if df.empty or len(df) < min_samples:
        empty = pd.DataFrame()
        empty.attrs = df.attrs
        return empty
    return df


def compute_grade_stats(df: pd.DataFrame, market_avg: float) -> pd.DataFrame:
    """每个评级档的平均收益、跑赢市场比例、正收益比例。"""
    rows = []
    for grade in ["A", "B", "C", "D", "F"]:
        sub = df[df["rating"] == grade]["forward_return"].dropna()
        if len(sub) < 5:
            continue
        rows.append({
            "grade":               grade,
            "n":                   len(sub),
            "avg_return":          round(sub.mean(), 3),
            "std":                 round(sub.std(), 3),
            "median_return":       round(sub.median(), 3),
            "hit_rate_vs_market":  round((sub > market_avg).mean() * 100, 1),
            "positive_rate":       round((sub > 0).mean() * 100, 1),
        })
    return pd.DataFrame(rows)


def compute_factor_ic(df: pd.DataFrame) -> dict:
    """各因子与前瞻收益的 Spearman IC（信息系数）。"""
    ic = {}
    factor_map = {
        "value_score":    "价值",
        "momentum_score": "动量",
        "quality_score":  "质量",
        "total_score":    "综合",
    }
    for col, label in factor_map.items():
        sub = df[[col, "forward_return"]].dropna()
        if len(sub) < 20:
            ic[col] = None
            continue
        corr, pval = stats.spearmanr(sub[col], sub["forward_return"])
        ic[col] = {"label": label, "ic": round(corr, 4), "p_value": round(pval, 4)}
    return ic


def build_report(df: pd.DataFrame, grade_stats: pd.DataFrame,
                 ic: dict, horizon: int) -> str:
    market_avg  = round(df["forward_return"].mean(), 3)
    date_range  = f"{df['rate_date'].min()} ~ {df['rate_date'].max()}"
    n_dates     = df["rate_date"].nunique()

    lines = [
        "# 评级策略效果报告",
        "",
        f"**生成时间**：{datetime.now().strftime('%Y-%m-%d %H:%M')}  ",
        f"**分析区间**：{date_range}（共 {n_dates} 个评级日）  ",
        f"**前瞻收益窗口**：{horizon} 个交易日  ",
        f"**样本量**：{len(df):,} 条评级记录  ",
        f"**因过期价格无效而排除的评级日**：{df.attrs.get('invalid_dates', 0)} 个  ",
        f"**因缺少质量登记而排除的评级日**：{df.attrs.get('unregistered_dates', 0)} 个  ",
        f"**质量登记可用评级日**：{df.attrs.get('quality_usable_dates', 0)} 个  ",
        f"**实际具有成熟收益并进入分析的评级日**：{df.attrs.get('analysis_dates', 0)} 个  ",
        f"**实际披露财务观察**：{df.attrs.get('financial_actual_inputs', 0)} 条  ",
        f"**估算披露财务观察**：{df.attrs.get('financial_estimated_inputs', 0)} 条  ",
        f"**无合格财务观察**：{df.attrs.get('financial_missing_inputs', 0)} 条  ",
        f"**未登记财务输入的旧跑批**：{df.attrs.get('financial_unregistered_runs', 0)} 个  ",
        f"**所选观察存在空因子**：{df.attrs.get('financial_null_factor_inputs', 0)} 条  ",
        f"**所选非标准报告期**：{df.attrs.get('financial_nonstandard_inputs', 0)} 条  ",
        f"**市场同期平均收益**：{market_avg}%  ",
        "",
        "---",
        "",
        "## 各评级档实际收益",
        "",
        "| 评级 | 样本数 | 平均收益 | 中位数 | 标准差 | 跑赢市场 | 正收益比例 |",
        "|---|---|---|---|---|---|---|",
    ]
    for _, row in grade_stats.iterrows():
        lines.append(
            f"| **{row['grade']}** | {row['n']} | {row['avg_return']}% "
            f"| {row['median_return']}% | {row['std']}% "
            f"| {row['hit_rate_vs_market']}% | {row['positive_rate']}% |"
        )

    lines += [
        "",
        "---",
        "",
        "## 因子有效性（Spearman IC）",
        "",
        "> IC > 0.05 视为有参考意义；p < 0.05 视为统计显著。",
        "",
        "| 因子 | 当前权重 | IC | p值 | 显著性 |",
        "|---|---|---|---|---|",
    ]
    weight_map = {
        "value_score":    CURRENT_WEIGHTS["value"],
        "momentum_score": CURRENT_WEIGHTS["momentum"],
        "quality_score":  CURRENT_WEIGHTS["quality"],
        "total_score":    "—",
    }
    for col, v in ic.items():
        w = weight_map.get(col, "—")
        if v is None:
            lines.append(f"| {col} | {w} | — | — | 样本不足 |")
        else:
            sig = "✅ 显著" if v["p_value"] < 0.05 else "⚪ 不显著"
            lines.append(
                f"| {v['label']}因子 | {w} | {v['ic']} | {v['p_value']} | {sig} |"
            )

    # ── LLM 优化提示 ──────────────────────────────────────────────
    lines += [
        "",
        "---",
        "",
        "## 给大模型的权重优化提示",
        "",
        "将下方代码块完整复制，粘贴给大模型分析：",
        "",
        "```",
        f"以下是 A 股量化评级策略的近期回测统计（前瞻 {horizon} 个交易日，{len(df):,} 个样本）：",
        "",
        f"当前因子权重：价值={CURRENT_WEIGHTS['value']}, "
        f"动量={CURRENT_WEIGHTS['momentum']}, 质量={CURRENT_WEIGHTS['quality']}",
        "",
        "因子 IC（Spearman 相关系数，越高说明预测能力越强）：",
    ]
    for col, v in ic.items():
        if col == "total_score":
            continue
        if v:
            lines.append(f"  {v['label']}因子 IC={v['ic']}（p={v['p_value']}）")
        else:
            lines.append(f"  {weight_map.get(col,'?')} 因子：样本不足")

    lines += [
        "",
        "各评级档实际表现（vs 市场均值 {:.3f}%）：".format(market_avg),
    ]
    for _, row in grade_stats.iterrows():
        lines.append(
            f"  {row['grade']} 档：均值 {row['avg_return']}%，"
            f"跑赢市场 {row['hit_rate_vs_market']}%，正收益 {row['positive_rate']}%"
        )
    lines += [
        "",
        "请回答以下问题：",
        "1. 基于 IC 数据，三个因子的当前权重是否合理？"
          "建议将权重调整为多少（三者之和须为 1.0）？",
        "2. A 档股票是否持续跑赢市场？如果没有，主要拖累来自哪个因子？",
        "3. 除调整权重外，还有哪些可以提升模型效果的方向（新增因子、修改打分方式等）？",
        "4. 当前市场环境下，哪个因子应被加强？理由是什么？",
        "```",
    ]

    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="生成策略效果评估报告")
    parser.add_argument("--horizon", type=int, default=20,
                        help="前瞻收益窗口（交易日），默认 20")
    parser.add_argument("--min-samples", type=int, default=30,
                        help="最少有效样本数，默认 30")
    args = parser.parse_args()

    df = load_performance(args.horizon, args.min_samples)
    print("\n".join(format_quality_summary(df)))
    if df.empty:
        if df.attrs.get("quality_usable_dates") == 0:
            print("可用评级日 0 个；请先补齐质量登记或等待新的合格评级")
            return
        print(f"⚠️  有效样本不足（需要 {args.min_samples} 条 {args.horizon} 日收益记录）")
        print(f"请在评级日期 +{args.horizon} 个交易日后再运行，或先运行 rating_backtest.py 补充数据。")
        return

    market_avg  = df["forward_return"].mean()
    grade_stats = compute_grade_stats(df, market_avg)
    ic          = compute_factor_ic(df)
    report      = build_report(df, grade_stats, ic, args.horizon)

    print(report)

    out = Path(f"reports/strategy_review_{datetime.now().strftime('%Y-%m-%d')}.md")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")
    print(f"\n✅ 报告已保存：{out}")
