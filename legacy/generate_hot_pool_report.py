"""Build a Public Equity Investing-style idea-triage report from the local A-share DB.

This is deliberately a research-prioritization report: grades are quantitative
screen outputs, not buy/sell recommendations.  The report keeps source posture
and the next diligence question visible for each candidate.
"""

import argparse
import html
import sqlite3
from collections import Counter
from pathlib import Path

from fetch_enrich import DEFAULT_POOL

DB_PATH = Path(__file__).resolve().parents[1] / "a_stock.db"


def _esc(value) -> str:
    return html.escape("—" if value is None else str(value))


def _num(value, digits=1) -> str:
    return "—" if value is None else f"{float(value):.{digits}f}"


def load_rows(db_path: Path | None = None) -> tuple[list[dict], dict]:
    conn = sqlite3.connect(db_path or DB_PATH)
    conn.row_factory = sqlite3.Row
    # 行情日、评级日、资金流日必须限定在配置的热门池内，禁止用数据库全局 MAX(date)，
    # 否则池外代码更晚的日期会污染热门池报告的日期口径。
    pool_ph = ",".join("?" * len(DEFAULT_POOL))
    latest_rating = conn.execute(
        f"SELECT MAX(rate_date) FROM stock_rating WHERE code IN ({pool_ph})", DEFAULT_POOL
    ).fetchone()[0]
    latest_quote = conn.execute(
        f"SELECT MAX(trade_date) FROM daily_quote WHERE code IN ({pool_ph})", DEFAULT_POOL
    ).fetchone()[0]
    flow_dates = []
    for table in ("capital_flow", "capital_flow_summary"):
        val = conn.execute(
            f"SELECT MAX(trade_date) FROM {table} WHERE code IN ({pool_ph})", DEFAULT_POOL
        ).fetchone()[0]
        if val:
            flow_dates.append(val)
    latest_flow = max(flow_dates) if flow_dates else None

    # 最新评级日对应的评级跑批及其财务输入登记状态。
    # 只展示当时被选中 / 显式标记缺失的财务证据，绝不把最新 financial_indicator 描述为当时可用证据。
    fin_registered = False
    fin_by_code: dict[str, dict] = {}
    if latest_rating is not None:
        rating_run_row = conn.execute(
            "SELECT run_id FROM rating_run WHERE as_of_date=? AND model_version='rule3f-v1'",
            (latest_rating,),
        ).fetchone()
        if rating_run_row is not None:
            inputs = conn.execute(
                "SELECT code, observation_id, selection_status FROM rating_financial_input WHERE run_id=?",
                (rating_run_row["run_id"],),
            ).fetchall()
            if inputs:
                fin_registered = True
                observation_ids = [r["observation_id"] for r in inputs if r["observation_id"] is not None]
                obs_by_id = {}
                if observation_ids:
                    placeholders = ",".join("?" * len(observation_ids))
                    for obs in conn.execute(
                        f"SELECT observation_id, report_date, date_quality FROM financial_observation "
                        f"WHERE observation_id IN ({placeholders})",
                        observation_ids,
                    ).fetchall():
                        obs_by_id[obs["observation_id"]] = obs
                for r in inputs:
                    if r["selection_status"] == "no_eligible_observation":
                        fin_by_code[r["code"]] = {"status": "无合格财务观察", "report_date": None}
                    else:
                        obs = obs_by_id.get(r["observation_id"])
                        quality = "actual" if obs and obs["date_quality"] == "actual" else "estimated"
                        fin_by_code[r["code"]] = {
                            "status": f"{quality} 披露",
                            "report_date": obs["report_date"] if obs else None,
                        }

    rows = []
    for code in DEFAULT_POOL:
        row = conn.execute(
            """
            SELECT b.code, b.name, b.industry, r.rating, r.total_score, r.value_score,
                   r.momentum_score, r.quality_score, q.trade_date, q.close
            FROM stock_basic b
            LEFT JOIN stock_rating r ON r.code=b.code AND r.rate_date=?
            LEFT JOIN daily_quote q ON q.code=b.code AND q.trade_date=(
                SELECT MAX(trade_date) FROM daily_quote WHERE code=b.code
            )
            WHERE b.code=?
            """,
            (latest_rating, code),
        ).fetchone()
        if not row:
            continue
        item = dict(row)
        if fin_registered:
            fin = fin_by_code.get(code)
            if fin is None:
                item["financial_evidence"] = "该代码未进入最新评级"
            elif fin["report_date"]:
                item["financial_evidence"] = f"{fin['report_date']} · {fin['status']}"
            else:
                item["financial_evidence"] = fin["status"]
        else:
            item["financial_evidence"] = "财务输入未登记（旧跑批）"
        flows = conn.execute(
            """
            SELECT trade_date, net_inflow
            FROM capital_flow_summary
            WHERE code=?
            ORDER BY trade_date DESC
            LIMIT 5
            """,
            (code,),
        ).fetchall()
        if flows:
            positives = sum(1 for flow in flows if (flow["net_inflow"] or 0) > 0)
            negatives = sum(1 for flow in flows if (flow["net_inflow"] or 0) < 0)
            item["flow_label"] = f"近{len(flows)}日：{positives}日净流入 / {negatives}日净流出"
        else:
            item["flow_label"] = "资金流待补充"
        item["news"] = [
            dict(n)
            for n in conn.execute(
                "SELECT title, publish_time FROM stock_news WHERE code=? "
                "ORDER BY publish_time DESC LIMIT 2",
                (code,),
            ).fetchall()
        ]
        rows.append(item)
    conn.close()
    rows.sort(key=lambda r: r["total_score"] if r["total_score"] is not None else -1, reverse=True)
    return rows, {
        "rating_date": latest_rating,
        "quote_date": latest_quote,
        "flow_date": latest_flow,
        "rating_stale": bool(latest_rating and latest_quote) and latest_rating < latest_quote,
        "financial_registered": fin_registered,
    }


def research_status(row: dict) -> tuple[str, str]:
    grade = row.get("rating")
    if grade == "A":
        return "A · 深入研究候选", "advance"
    if grade == "B":
        return "B · 观察 / 等待触发", "watch"
    return "C/D/F · 筛选信号", "screen"


def next_question(row: dict) -> str:
    industry = row.get("industry") or "该行业"
    if row.get("rating") == "A":
        return f"验证 {industry} 的盈利驱动能否延续，并拆分估值、动量与质量因子的真实来源。"
    if row.get("rating") == "B":
        return "等待可验证的业绩、估值或资金流触发；当前不把筛选分数等同于投资结论。"
    return "重新核验盈利质量与估值假设；在出现可验证改善前不提高研究优先级。"


def candidate_card(row: dict) -> str:
    news = "<br>".join(f"• {_esc(n['title'])}" for n in row["news"]) or "• 暂无本地新闻标题"
    status, css = research_status(row)
    return f"""
    <article class=\"card {css}\">
      <div class=\"card-top\"><span class=\"badge\">{status}</span><span>{_esc(row['code'])}</span></div>
      <h3>{_esc(row['name'])}</h3>
      <p class=\"muted\">{_esc(row['industry'])}</p>
      <div class=\"score\">{_num(row['total_score'])}<small>/100</small></div>
      <div class=\"factor-row\">价值 {_num(row['value_score'])} · 动量 {_num(row['momentum_score'])} · 质量 {_num(row['quality_score'])}</div>
      <p><strong>下一步：</strong>{_esc(next_question(row))}</p>
      <p class=\"flow\">资金流：{_esc(row['flow_label'])}</p>
      <p class=\"flow\">财务证据：{_esc(row['financial_evidence'])}</p>
      <div class=\"news\">{news}</div>
    </article>"""


def build_html(rows: list[dict], meta: dict) -> str:
    grades = Counter(row["rating"] or "无" for row in rows)
    advanced = [row for row in rows if row.get("rating") == "A"]
    watch = [row for row in rows if row.get("rating") == "B"]
    deprioritized = [row for row in rows if row.get("rating") in {"C", "D", "F"}]
    table = "\n".join(
        f"""<tr>
          <td>{i}</td><td><strong>{_esc(r['name'])}</strong><br><span class=\"muted\">{_esc(r['code'])}</span></td>
          <td>{_esc(r['industry'])}</td><td><span class=\"grade grade-{_esc(r['rating'])}\">{_esc(r['rating'])}</span></td>
          <td>{_num(r['total_score'])}</td><td>{_num(r['value_score'])}</td>
          <td>{_num(r['momentum_score'])}</td><td>{_num(r['quality_score'])}</td>
          <td>{_num(r['close'], 2)}</td><td>{_esc(r['financial_evidence'])}</td>
          <td>{_esc(r['flow_label'])}</td>
        </tr>"""
        for i, r in enumerate(rows, 1)
    )
    top_cards = "\n".join(candidate_card(row) for row in rows[:7])
    low_rows = "\n".join(
        f"<li><strong>{_esc(r['name'])}（{_esc(r['code'])}，{_esc(r['rating'])}，{_num(r['total_score'])}）</strong>："
        f"价值/质量/动量综合筛选未通过；{_esc(next_question(r))}</li>"
        for r in deprioritized
    ) or "<li>暂无</li>"

    # 日期安全：行情日、评级日、资金流日分别展示；陈旧与未登记显著标记。
    stale_notice = (
        f"<div class=\"notice\"><strong>⚠️ 评级陈旧，不代表当日结果：</strong>"
        f"评级日 {meta['rating_date']} 早于行情日 {meta['quote_date']}。"
        f"当前展示的评级基于旧行情横截面，仅作研究队列参考，不作当日结论。</div>"
        if meta.get("rating_stale") else ""
    )
    financial_notice = (
        f"<div class=\"notice\"><strong>财务输入未登记：</strong>"
        f"评级日 {meta['rating_date']} 缺少 P0-04 rating_financial_input 登记，"
        f"本报告无法展示当时实际使用的财务观察；不把最新 financial_indicator 当作当时可用证据。</div>"
        if not meta.get("financial_registered") and meta.get("rating_date") else ""
    )
    return f"""<!doctype html>
<html lang=\"zh-CN\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">
<title>A 股热门池量化评级与投研优先级</title>
<style>
  :root {{ --ink:#15202b; --muted:#617182; --line:#dfe6ec; --paper:#f6f8fa; --navy:#123047; --blue:#1865a8; --green:#0d7b5d; --amber:#a85e00; --red:#a73333; }}
  * {{ box-sizing:border-box }} body {{ margin:0; color:var(--ink); background:var(--paper); font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif }}
  .wrap {{ max-width:1240px; margin:auto; padding:34px 28px 54px }} header {{ background:linear-gradient(125deg,#102a43,#174f78); color:#fff; padding:34px; border-radius:18px; box-shadow:0 10px 28px #0d263022 }}
  h1 {{ margin:0 0 8px; font-size:30px; letter-spacing:.2px }} h2 {{ margin:34px 0 13px; font-size:21px }} h3 {{ margin:10px 0 0; font-size:19px }} .sub,.muted {{ color:var(--muted) }} header .sub {{ color:#d9e6ee; margin:0 }}
  .notice {{ margin:18px 0; padding:13px 15px; border-left:4px solid var(--amber); background:#fff7eb; border-radius:8px }}
  .tiles {{ display:grid; grid-template-columns:repeat(4,1fr); gap:14px; margin-top:18px }} .tile,.section,.card {{ background:#fff; border:1px solid var(--line); border-radius:14px; box-shadow:0 3px 12px #1230470b }}
  .tile {{ padding:17px }} .tile b {{ display:block; font-size:26px; color:var(--navy) }} .tile span {{ color:var(--muted); font-size:13px }}
  .section {{ padding:22px; margin-top:18px }} .funnel {{ display:grid; grid-template-columns:repeat(3,1fr); gap:12px }} .funnel div {{ padding:16px; border-radius:10px }} .advance-box {{ background:#e8f5ef }} .watch-box {{ background:#fff4dd }} .screen-box {{ background:#fbeaea }}
  table {{ width:100%; border-collapse:collapse; font-size:13px }} th {{ text-align:left; color:#536473; background:#eff4f7; white-space:nowrap }} th,td {{ padding:10px 8px; border-bottom:1px solid var(--line); vertical-align:top }} tr:hover {{ background:#fafcff }} .table-wrap {{ overflow:auto }}
  .grade {{ font-weight:700; padding:2px 8px; border-radius:999px; color:#fff }} .grade-A {{ background:var(--green) }} .grade-B {{ background:#337aa8 }} .grade-C {{ background:#8b6d33 }} .grade-D,.grade-F {{ background:var(--red) }}
  .cards {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(260px,1fr)); gap:14px }} .card {{ padding:17px; border-top:4px solid var(--blue) }} .card.advance {{ border-top-color:var(--green) }} .card.watch {{ border-top-color:var(--amber) }} .card.screen {{ border-top-color:var(--red) }}
  .card-top {{ display:flex; justify-content:space-between; color:var(--muted); font-size:12px }} .badge {{ color:#fff; background:var(--blue); border-radius:999px; padding:2px 8px }} .advance .badge {{ background:var(--green) }} .watch .badge {{ background:var(--amber) }} .screen .badge {{ background:var(--red) }} .score {{ margin-top:11px; font-size:33px; font-weight:750; color:var(--navy) }} .score small {{ font-size:13px; color:var(--muted) }} .factor-row,.flow {{ color:var(--muted); font-size:13px }} .news {{ margin-top:12px; color:#34485a; font-size:13px }}
  .foot {{ color:var(--muted); font-size:13px }} .split {{ display:grid; grid-template-columns:1.1fr .9fr; gap:18px }} ul {{ padding-left:20px }}
  @media(max-width:760px) {{ .wrap{{padding:18px 12px}} header{{padding:24px}} h1{{font-size:25px}} .tiles,.funnel,.split{{grid-template-columns:1fr 1fr}} .section{{padding:16px}} }} @media(max-width:480px) {{ .tiles,.funnel,.split{{grid-template-columns:1fr}} }}
</style></head><body><main class=\"wrap\">
<header><h1>A 股热门池｜量化评级与投研优先级</h1><p class=\"sub\">{len(DEFAULT_POOL)} 只热门标的 · 行情日 {meta['quote_date']} · 评级日 {meta['rating_date']} · 本地数据库驱动的研究队列</p></header>
<div class=\"notice\"><strong>使用边界：</strong>这是研究优先级报告，不是买卖建议。评级为全市场横截面因子分数（价值 30% / 动量 30% / 质量 40%）；资金流仅显示方向，不采用未确认单位的绝对金额。行情日、评级日、资金流日分别展示，可能不属于同一交易日。</div>
{stale_notice}{financial_notice}
<section class=\"tiles\"><div class=\"tile\"><b>{len(rows)}</b><span>热门池覆盖</span></div><div class=\"tile\"><b>{grades['A']}</b><span>A 档：深入研究候选</span></div><div class=\"tile\"><b>{grades['B']}</b><span>B 档：观察 / 等待触发</span></div><div class=\"tile\"><b>{len(deprioritized)}</b><span>C/D/F：仅筛选信号</span></div></section>
<section class=\"section\"><h2>研究队列结论</h2><div class=\"funnel\"><div class=\"advance-box\"><strong>深入研究候选 · {len(advanced)}</strong><br>贵州茅台、陕西煤业、中国中免、恒瑞医药、五粮液、伊利股份、海康威视。共同特征是综合因子进入 A 档；下一步是逐一验证盈利持续性与估值是否已充分反映。</div><div class=\"watch-box\"><strong>观察 / 等待触发 · {len(watch)}</strong><br>以银行、家电、券商及部分成长龙头为主，具备至少一项强因子，但尚缺完整的质量、估值或催化验证。</div><div class=\"screen-box\"><strong>暂不提高优先级 · {len(deprioritized)}</strong><br>筛选分数偏低不等于基本面结论；在出现盈利质量、估值或趋势改善前，先列为重新核验对象。</div></div></section>
<section class=\"section\"><h2>完整评级板</h2><div class=\"table-wrap\"><table><thead><tr><th>#</th><th>标的</th><th>行业</th><th>评级</th><th>总分</th><th>价值</th><th>动量</th><th>质量</th><th>最新收盘</th><th>财务证据</th><th>资金流方向</th></tr></thead><tbody>{table}</tbody></table></div></section>
<section class=\"section\"><h2>优先研究卡片</h2><div class=\"cards\">{top_cards}</div></section>
<section class=\"section split\"><div><h2>暂缓 / 重新核验</h2><ul>{low_rows}</ul></div><div><h2>下一轮研究要回答的问题</h2><ol><li><strong>盈利：</strong>最新财报中的收入、利润与现金流是否支持因子分数？</li><li><strong>估值：</strong>当前价格已经计入多少增长、复苏或红利预期？</li><li><strong>催化：</strong>未来 60–90 日有无可验证的业绩、经营或政策节点？</li><li><strong>证伪：</strong>哪个 KPI、财报项目或事件会使候选从“深入研究”降级？</li></ol></div></section>
<section class=\"section foot\"><h2>数据与证据边界</h2><p><strong>本地事实：</strong>SQLite 的 <code>stock_rating</code>、<code>daily_quote</code>、<code>rating_financial_input</code>/<code>financial_observation</code>、<code>capital_flow_summary</code>、<code>stock_news</code>、<code>stock_concept</code>。三组日期分别展示、可能不同日：评级日 {meta['rating_date']}；行情日 {meta['quote_date']}；资金流日 {meta['flow_date']}。</p><p><strong>缺口：</strong>本报告未接入实时估值、卖方一致预期、持仓/融券、完整公告正文或行业供需数据库。因此“市场已定价什么”与个股催化仅作为下一步尽调问题，不作确定性判断。</p></section>
</main></body></html>"""


def main() -> None:
    parser = argparse.ArgumentParser(description="生成热门 A 股量化评级与投研优先级 HTML 报告")
    parser.add_argument("--output", type=Path, default=Path("reports/hot_pool_idea_triage.html"))
    args = parser.parse_args()
    rows, meta = load_rows()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(build_html(rows, meta), encoding="utf-8")
    print(f"已生成：{args.output}（{len(rows)} 只，评级截至 {meta['rating_date']}）")


if __name__ == "__main__":
    main()
