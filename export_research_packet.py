"""Export a local A-share evidence packet for the Public Equity Investing plugin.

The official plugin cannot directly reach the local SQLite database.  This command
creates a compact Markdown brief that can be pasted into a plugin chat, keeping
our locally collected A-share facts separate from the plugin's research workflow.
"""

import argparse
from pathlib import Path

from llm_rating import get_stock_context
from db import get_conn


def build_packet(code: str) -> str:
    context = get_stock_context(code)
    basic = context["basic"]

    with get_conn() as conn:
        flows = conn.execute(
            """
            SELECT trade_date, close, net_inflow, large_order_inflow, turnover, source
            FROM capital_flow_summary
            WHERE code=?
            ORDER BY trade_date DESC
            LIMIT 5
            """,
            (code,),
        ).fetchall()

    rating = context["factor_scores"] or {}
    quote = (context["recent_20d_quotes"] or [{}])[0]
    financial = (context["recent_financials"] or [{}])[0]
    concepts = "、".join(context["concepts"][:12]) or "暂无"

    lines = [
        f"# {basic['name']}（{code}）本地 A 股投研数据包",
        "",
        "> 数据来自本地 SQLite A 股库；仅作事实底稿，需与公开资料交叉核验，不构成投资建议。",
        "",
        "## 最新市场与量化评级",
        f"- 最新交易日：{quote.get('trade_date', '暂无')}；收盘：{quote.get('close', '暂无')}；当日涨跌：{quote.get('pct_change', '暂无')}%",
        f"- 综合评级：{rating.get('rating', '暂无')}（{rating.get('total_score', '暂无')}）",
        f"- 因子：价值 {rating.get('value_score', '暂无')}；动量 {rating.get('momentum_score', '暂无')}；质量 {rating.get('quality_score', '暂无')}",
        "",
        "## 最新财务指标",
        f"- 报告期：{financial.get('report_date', '暂无')}；ROE：{financial.get('roe', '暂无')}；资产负债率：{financial.get('debt_ratio', '暂无')}；EPS：{financial.get('eps', '暂无')}",
        f"- 所属概念/板块：{concepts}",
        "",
        "## 近五日资金流（新浪备用源，字段单位以源端定义为准）",
    ]
    if flows:
        lines.extend(
            f"- {r['trade_date']}：净流入 {r['net_inflow']}；大单 {r['large_order_inflow']}；换手 {r['turnover']}"
            for r in flows
        )
    else:
        lines.append("- 暂无")

    lines.extend(["", "## 近期新闻标题"])
    news = context["recent_news_titles"]
    if news:
        lines.extend(f"- {r.get('publish_time', '')}｜{r.get('title', '')}" for r in news)
    else:
        lines.append("- 暂无")

    lines.extend(
        [
            "",
            "## 给 Public Equity Investing 的任务",
            "基于上述本地事实底稿，并使用可获得的公开/已授权资料：",
            "1. 判断市场当前定价了什么、可能遗漏什么；",
            "2. 给出多头、基准、空头三种情景及关键催化剂；",
            "3. 列出会证伪投资逻辑的指标、下一步需核实的证据；",
            "4. 明确区分数据库事实、外部来源事实与分析推断。",
        ]
    )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="导出 Public Equity Investing 可用的本地 A 股投研数据包")
    parser.add_argument("code", help="6 位股票代码，例如 600519")
    parser.add_argument("--output", type=Path, help="输出 Markdown 文件路径；不填则打印到终端")
    args = parser.parse_args()

    packet = build_packet(args.code)
    if args.output:
        args.output.write_text(packet, encoding="utf-8")
        print(f"已导出：{args.output}")
    else:
        print(packet, end="")


if __name__ == "__main__":
    main()
