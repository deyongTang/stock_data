"""多账户模拟盘报表导出与 Google Drive 非破坏性镜像模块（纯 Python 标准库）。"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from .engine import PaperError, SHANGHAI_TZ, _project_root

_PROMPT_FILES = (
    "SKILL.md",
    "SKILL_ETF.md",
    "etf_allocation_prompt.md",
    "weekly_review_prompt.md",
    "PROMPT_模拟盘通用提示词.md",
    "PARTNER_GUIDE.md",
    "SCHEDULED_TASKS.md",
    "stock_analysis_daily_prompt.md",
    "stock_analysis_weekly_prompt.md",
    "stock_analysis_prompt.md",
)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _atomic_write_md(path: Path, text: str) -> None:
    normalized = text.replace("\r\n", "\n").rstrip() + "\n"
    _atomic_write_bytes(path, normalized.encode("utf-8"))


def _atomic_write_csv(path: Path, headers: list[str], rows: list[list[Any]]) -> None:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(headers)
    writer.writerows(rows)
    _atomic_write_bytes(path, buf.getvalue().encode("utf-8-sig"))


def _fmt_pct(val: float | None, signed: bool = True) -> str:
    if val is None:
        return "—"
    return f"{val:+.2f}%" if signed else f"{val:.2f}%"


def _fmt_money(val: float | None) -> str:
    if val is None:
        return "—"
    return f"{val:,.2f}"


def _build_template_json(
    cfg: dict[str, Any],
    market: dict[str, Any],
    target_date: str,
    track: str,
    *,
    account_codes: list[str] | None = None,
    account_id: str | None = None,
) -> str:
    codes = list(account_codes) if account_codes else list(cfg["pool_codes"])
    decisions = []
    for code in codes:
        name = market["names"].get(code, code)
        decisions.append({
            "code": code,
            "name": name,
            "action": "观望不动",
            "trigger_price_low": None,
            "trigger_price_high": None,
            "take_profit_price": None,
            "stop_loss_price": None,
            "target_weight_pct": None,
            "horizon": "1-5d",
            "confidence": "medium",
            "thesis": "请替换为大模型生成的具体判断（不超过40字）",
        })
    obj: dict[str, Any] = {}
    if account_id:
        obj["account_id"] = account_id
    obj["as_of"] = target_date
    obj["track"] = track
    obj["model"] = "请填写模型名称"
    obj["decisions"] = decisions
    return json.dumps(obj, ensure_ascii=False, indent=2) + "\n"


def _compute_win_rate(conn: sqlite3.Connection, account_id: str) -> tuple[int, int, float | None]:
    rows = conn.execute(
        "SELECT realized_pnl FROM paper_trade WHERE account_id=? AND side='SELL'",
        (account_id,),
    ).fetchall()
    total = len(rows)
    if total == 0:
        return 0, 0, None
    wins = sum(1 for r in rows if float(r["realized_pnl"] or 0.0) > 0.0)
    return wins, total, wins / float(total) * 100.0


def _render_leaderboard_md(
    conn: sqlite3.Connection,
    cfg: dict[str, Any],
    target_date: str,
) -> tuple[str, list[list[Any]]]:
    enabled_accounts = [a for a in cfg["accounts"] if a["enabled"]]
    bench_latest: dict[str, sqlite3.Row] = {}
    for b in cfg["benchmarks"]:
        bid = b["benchmark_id"]
        row = conn.execute(
            "SELECT * FROM paper_benchmark_nav WHERE benchmark_id=? ORDER BY trade_date DESC LIMIT 1",
            (bid,),
        ).fetchone()
        if row:
            bench_latest[bid] = row

    hs300_cum = float(bench_latest["benchmark_hs300"]["cum_return_pct"]) if "benchmark_hs300" in bench_latest else None
    eq_cum = float(bench_latest["benchmark_equal"]["cum_return_pct"]) if "benchmark_equal" in bench_latest else None

    md = [
        "# 多账户 A 股模拟盘总排行榜",
        "",
        f"- **最新结算日**：`{target_date}`",
        "- **交易制度**：统一前复权日线 OHLC 客观撮合｜个股：T+1、万5卖出印花税；ETF：免印花税、100份整倍、按品种区分T+0/T+1",
        "- **税费口径**：个股佣金万 2.5（最低 ¥5）+ 过户费十万分之 1（双向）+ 卖出印花税万 5；ETF 仅佣金万 2.5（最低 ¥5）",
        "",
        "| 账户 / 基准 | 赛道 | 最新日期 | 初始资金 | 最新总资产 | 净值 | 累计收益 | 相对沪深300 | 相对等权 | 最大回撤 | 当前仓位 | 成交笔数 | 平仓胜率 | 累计税费 |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]

    entries: list[tuple[float, str]] = []
    for acc in enabled_accounts:
        aid = acc["account_id"]
        nav = conn.execute(
            "SELECT * FROM paper_daily_nav WHERE account_id=? ORDER BY trade_date DESC LIMIT 1",
            (aid,),
        ).fetchone()
        if nav:
            cum = float(nav["cum_return_pct"])
            ex_hs = (cum - hs300_cum) if hs300_cum is not None else None
            ex_eq = (cum - eq_cum) if eq_cum is not None else None
            wins, closed, wr = _compute_win_rate(conn, aid)
            wr_s = f"{wr:.1f}% ({wins}/{closed})" if wr is not None else "—"
            line = (
                f"| **{acc['display_name']}** (`{aid}`) | {acc['track']} | `{nav['trade_date']}` | "
                f"¥{_fmt_money(acc['initial_cash'])} | ¥{_fmt_money(nav['total_equity'])} | "
                f"{float(nav['nav']):.4f} | {_fmt_pct(cum)} | {_fmt_pct(ex_hs)} | {_fmt_pct(ex_eq)} | "
                f"{_fmt_pct(float(nav['max_drawdown_pct']))} | {_fmt_pct(float(nav['position_ratio_pct']), signed=False)} | "
                f"{int(nav['trade_count_cum'])} | {wr_s} | ¥{_fmt_money(nav['total_fees_cum'])} |"
            )
            entries.append((cum, line))
        else:
            line = (
                f"| **{acc['display_name']}** (`{aid}`) | {acc['track']} | — | "
                f"¥{_fmt_money(acc['initial_cash'])} | ¥{_fmt_money(acc['initial_cash'])} | "
                f"1.0000 | +0.00% | — | — | +0.00% | 0.00% | 0 | — | ¥0.00 |"
            )
            entries.append((0.0, line))

    for b in cfg["benchmarks"]:
        bid = b["benchmark_id"]
        row = bench_latest.get(bid)
        if not row:
            continue
        cum = float(row["cum_return_pct"])
        ex_hs = (cum - hs300_cum) if hs300_cum is not None else None
        ex_eq = (cum - eq_cum) if eq_cum is not None else None
        eq_val = float(row["nav"]) * float(b["initial_cash"])
        line = (
            f"| {b['display_name']} (`{bid}`) | 基准 | `{row['trade_date']}` | "
            f"¥{_fmt_money(b['initial_cash'])} | ¥{_fmt_money(eq_val)} | "
            f"{float(row['nav']):.4f} | {_fmt_pct(cum)} | {_fmt_pct(ex_hs)} | {_fmt_pct(ex_eq)} | "
            f"{_fmt_pct(float(row['max_drawdown_pct']))} | — | — | — | ¥0.00 |"
        )
        entries.append((cum, line))

    for _, line in sorted(entries, key=lambda x: x[0], reverse=True):
        md.append(line)

    md.extend([
        "",
        "> **口径说明**：净值以各账户 `start_date` 首个可用交易日为 1.0000 基准锚点；最大回撤为相对于历史最高净值的负向回撤幅度；仅统计客观已撮合成交，历史已结算批次不可篡改。",
    ])

    # leaderboard.csv：按 trade_date 展开全部账户与基准净值，便于 Google Sheets 直接绘图
    nav_rows = conn.execute(
        """
        SELECT n.trade_date, a.account_id AS entity_id, a.display_name, a.track AS entity_type,
               n.total_equity, n.nav, n.daily_return_pct, n.cum_return_pct, n.max_drawdown_pct, n.position_ratio_pct
        FROM paper_daily_nav n
        JOIN paper_account a ON a.account_id = n.account_id
        WHERE a.enabled = 1
        ORDER BY n.trade_date ASC, a.account_id ASC
        """
    ).fetchall()
    bench_init_map = {b["benchmark_id"]: float(b["initial_cash"]) for b in cfg["benchmarks"]}
    bench_rows = conn.execute(
        """
        SELECT trade_date, benchmark_id AS entity_id, display_name, 'benchmark' AS entity_type,
               nav, daily_return_pct, cum_return_pct, max_drawdown_pct, NULL AS position_ratio_pct
        FROM paper_benchmark_nav
        ORDER BY trade_date ASC, benchmark_id ASC
        """
    ).fetchall()

    csv_rows: list[list[Any]] = []
    for r in nav_rows:
        csv_rows.append([
            r["trade_date"],
            r["entity_id"],
            r["display_name"],
            r["entity_type"],
            round(float(r["total_equity"]), 2) if r["total_equity"] is not None else "",
            round(float(r["nav"]), 6),
            round(float(r["daily_return_pct"]), 4),
            round(float(r["cum_return_pct"]), 4),
            round(float(r["max_drawdown_pct"]), 4),
            round(float(r["position_ratio_pct"]), 2) if r["position_ratio_pct"] is not None else "",
        ])
    for r in bench_rows:
        init_c = bench_init_map.get(r["entity_id"], 200000.0)
        eq_val = round(float(r["nav"]) * init_c, 2)
        csv_rows.append([
            r["trade_date"],
            r["entity_id"],
            r["display_name"],
            r["entity_type"],
            eq_val,
            round(float(r["nav"]), 6),
            round(float(r["daily_return_pct"]), 4),
            round(float(r["cum_return_pct"]), 4),
            round(float(r["max_drawdown_pct"]), 4),
            "",
        ])
    csv_rows.sort(key=lambda x: (x[0], x[1]))
    return "\n".join(md), csv_rows


def _render_account_portfolio(
    conn: sqlite3.Connection,
    account: dict[str, Any],
    cfg: dict[str, Any],
    market: dict[str, Any],
    target_date: str,
    *,
    holding_only_codes: set[str] | None = None,
) -> str:
    aid = account["account_id"]
    acc_row = conn.execute(
        "SELECT cash, initial_cash, max_single_weight_pct, watchlist_json, watchlist_meta_json, profile_warnings_json FROM paper_account WHERE account_id=?",
        (aid,),
    ).fetchone()
    cash = float(acc_row["cash"]) if acc_row else float(account["initial_cash"])
    init_cash = float(acc_row["initial_cash"]) if acc_row else float(account["initial_cash"])
    eff_max_wt = (
        float(acc_row["max_single_weight_pct"])
        if (acc_row and acc_row["max_single_weight_pct"] is not None)
        else float(cfg["risk_limits"]["max_single_weight_pct"])
    )
    eff_wl: list[str] = list(cfg["pool_codes"])
    if acc_row and acc_row["watchlist_json"]:
        try:
            parsed_wl = json.loads(acc_row["watchlist_json"])
            if isinstance(parsed_wl, list) and parsed_wl:
                eff_wl = [str(c) for c in parsed_wl]
        except ValueError:
            pass
    no_buy_tags: dict[str, str] = {}
    if acc_row and "watchlist_meta_json" in acc_row.keys() and acc_row["watchlist_meta_json"]:
        try:
            parsed_meta = json.loads(acc_row["watchlist_meta_json"])
            if isinstance(parsed_meta, list):
                for ent in parsed_meta:
                    if not isinstance(ent, dict) or not ent.get("code"):
                        continue
                    mc = str(ent["code"])
                    us = str(ent.get("user_status") or "启用").strip()
                    if us == "只卖不买":
                        no_buy_tags[mc] = "只卖不买"
                    elif us == "暂停":
                        no_buy_tags[mc] = "已暂停"
        except ValueError:
            pass
    for hc in sorted(holding_only_codes or ()):
        no_buy_tags.setdefault(str(hc), "仅持仓待清仓")
    profile_warnings: list[str] = []
    if acc_row and acc_row["profile_warnings_json"]:
        try:
            parsed_pw = json.loads(acc_row["profile_warnings_json"])
            if isinstance(parsed_pw, list):
                profile_warnings = [str(w) for w in parsed_pw]
        except ValueError:
            pass
    nav = conn.execute(
        "SELECT * FROM paper_daily_nav WHERE account_id=? ORDER BY trade_date DESC LIMIT 1",
        (aid,),
    ).fetchone()
    positions = conn.execute(
        "SELECT code, name, shares, sellable_shares, avg_cost, last_buy_date FROM paper_position WHERE account_id=? ORDER BY code",
        (aid,),
    ).fetchall()

    total_equity = float(nav["total_equity"]) if nav else cash
    mv_total = float(nav["market_value"]) if nav else 0.0
    latest_d = nav["trade_date"] if nav else target_date

    md = [
        f"# 模拟盘账户快照：{account['display_name']}（`{aid}`）",
        "",
        f"- **下单投递目录**：`paper_trading/accounts/{aid}/orders_inbox/`（放入 `.md` / `.txt` / `.json`，勿放 `.gdoc`）",
        f"- **赛道**：`{account['track']}`｜**最新结算日**：`{latest_d}`｜**起始日**：`{account['start_date']}`｜**单股仓位上限**：`{eff_max_wt:g}%`｜**有效自选股数**：`{len(eff_wl)}`",
        (
            f"- **总资产**：¥{_fmt_money(total_equity)}（初始 ¥{_fmt_money(init_cash)}）｜"
            f"**可用现金**：¥{_fmt_money(cash)}｜**持仓市值**：¥{_fmt_money(mv_total)}（仓位 {_fmt_pct(float(nav['position_ratio_pct']) if nav else 0.0, signed=False)}）"
        ),
        (
            f"- **净值**：`{float(nav['nav']) if nav else 1.0:.4f}`｜"
            f"**累计收益**：{_fmt_pct(float(nav['cum_return_pct']) if nav else 0.0)}｜"
            f"**最大回撤**：{_fmt_pct(float(nav['max_drawdown_pct']) if nav else 0.0)}｜"
            f"**累计税费**：¥{_fmt_money(float(nav['total_fees_cum']) if nav else 0.0)}｜"
            f"**成交笔数**：{int(nav['trade_count_cum']) if nav else 0}"
        ),
        "",
        "## 一、当前持仓明细",
        "",
    ]

    held_lines_for_llm: list[str] = []
    if positions:
        md.append("| 代码 | 名称 | 持仓股数 | 可卖股数(T+1) | 含费均价 | 最新收盘 | 市值 | 浮动盈亏 | 盈亏率 | 仓位占比 | 最近买入日 | 参考止损 | 参考止盈 | 入场/持有逻辑 |")
        md.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---|")
        for p in positions:
            code = p["code"]
            sh = int(p["shares"])
            sellable = int(p["sellable_shares"])
            avg_c = float(p["avg_cost"])
            px = market["closes_by_code"].get(code, {}).get(latest_d, avg_c)
            mv = sh * px
            upnl = (px - avg_c) * sh
            upnl_pct = ((px / avg_c - 1.0) * 100.0) if avg_c > 0 else 0.0
            wt = (mv / total_equity * 100.0) if total_equity > 0 else 0.0

            last_buy_d = str(p["last_buy_date"] or "").strip() or None
            if not last_buy_d:
                bt = conn.execute(
                    "SELECT MAX(trade_date) FROM paper_trade WHERE account_id=? AND code=? AND side='BUY'",
                    (aid, code),
                ).fetchone()
                if bt and bt[0]:
                    last_buy_d = str(bt[0])
            ev_ctx = conn.execute(
                """
                SELECT stop_loss_price, take_profit_price, thesis
                FROM paper_order_event
                WHERE account_id=? AND code=? AND action IN ('买入建仓','回调低吸','加仓','持有不动')
                ORDER BY event_id DESC LIMIT 1
                """,
                (aid, code),
            ).fetchone()
            buy_ctx = conn.execute(
                """
                SELECT stop_loss_price, take_profit_price, thesis
                FROM paper_order_event
                WHERE account_id=? AND code=? AND action IN ('买入建仓','回调低吸','加仓') AND fill_shares > 0
                ORDER BY event_id DESC LIMIT 1
                """,
                (aid, code),
            ).fetchone()
            sl_val = (ev_ctx["stop_loss_price"] if (ev_ctx and ev_ctx["stop_loss_price"] is not None) else (buy_ctx["stop_loss_price"] if buy_ctx else None))
            tp_val = (ev_ctx["take_profit_price"] if (ev_ctx and ev_ctx["take_profit_price"] is not None) else (buy_ctx["take_profit_price"] if buy_ctx else None))
            thesis_val = (
                (str(ev_ctx["thesis"]).strip() if (ev_ctx and ev_ctx["thesis"] and str(ev_ctx["thesis"]).strip()) else None)
                or (str(buy_ctx["thesis"]).strip() if (buy_ctx and buy_ctx["thesis"] and str(buy_ctx["thesis"]).strip()) else None)
            )
            sl_s = f"{float(sl_val):.2f}" if sl_val is not None else "—"
            tp_s = f"{float(tp_val):.2f}" if tp_val is not None else "—"
            th_s = thesis_val.replace("|", "／").replace("\n", " ") if thesis_val else "—"
            lbd_s = last_buy_d or "—"

            md.append(
                f"| `{code}` | {p['name']} | {sh} | {sellable} | {avg_c:.3f} | {px:.2f} | "
                f"¥{_fmt_money(mv)} | {upnl:+,.2f} | {_fmt_pct(upnl_pct)} | {wt:.1f}% | "
                f"{lbd_s} | {sl_s} | {tp_s} | {th_s} |"
            )
            extras: list[str] = []
            if sl_val is not None:
                extras.append(f"止损参考 {float(sl_val):.2f}")
            if tp_val is not None:
                extras.append(f"止盈参考 {float(tp_val):.2f}")
            if thesis_val:
                extras.append(f"入场逻辑：{th_s}")
            extra_txt = f"（{'，'.join(extras)}）" if extras else ""
            held_lines_for_llm.append(
                f"{code} {p['name']} {sh} 股（可卖 {sellable} 股，次交易日预计可卖 {sh} 股）成本 {avg_c:.3f}{extra_txt}"
            )
    else:
        md.append("当前空仓（100% 现金）。")

    max_wt = eff_max_wt
    llm_holdings = "；".join(held_lines_for_llm) if held_lines_for_llm else "空仓（0 股）"
    wl_names_map = market.get("names") or {}
    enabled_wl_str = "、".join(f"{c} {wl_names_map.get(c, c)}" for c in eff_wl) if eff_wl else "无"
    llm_block = [
        "[我的当前持仓与可用资金]",
        f"- 持仓明细：{llm_holdings}",
        f"- 可用现金 / 总资产 / 单股上限：可用现金 ¥{cash:,.2f}，总资产 ¥{total_equity:,.2f}，单股上限 {max_wt:.0f}%",
        f"- 启用自选股（仅针对以下标的决策）：{enabled_wl_str}",
    ]
    if no_buy_tags:
        nb_str = "，".join(f"{c}({tag})" for c, tag in sorted(no_buy_tags.items()))
        llm_block.append(f"- 禁买约束（仅许持有/卖出）：{nb_str}")
    md.extend([
        "",
        "## 二、可直接粘贴给大模型的当前持仓块",
        "",
        "```text",
        *llm_block,
        "```",
        "",
        "## 三、待执行挂单",
        "",
    ])

    pending_batches = conn.execute(
        "SELECT batch_id, as_of, track, model, source_file FROM paper_order_batch WHERE account_id=? AND status='pending' ORDER BY as_of ASC",
        (aid,),
    ).fetchall()
    if pending_batches:
        for pb in pending_batches:
            md.append(f"- 批次 `as_of={pb['as_of']}`（来源 `{pb['source_file']}`，模型 `{pb['model'] or '—'}`）")
    else:
        md.append("当前无待执行挂单。")

    md.extend([
        "",
        "## 四、最近 15 条委托与成交回执",
        "",
    ])
    recent_events = conn.execute(
        """
        SELECT as_of, exec_date, code, name, action, trigger_price_low, trigger_price_high,
               status, fill_price, fill_shares, total_fee, realized_pnl, reason, thesis
        FROM paper_order_event
        WHERE account_id=?
        ORDER BY event_id DESC
        LIMIT 15
        """,
        (aid,),
    ).fetchall()
    if recent_events:
        md.append("| 指令日 | 执行日 | 标的 | 动作 | 价格区间 | 状态 | 成交价 | 成交股数 | 税费 | 已实现盈亏 | 说明 | 判断逻辑 |")
        md.append("|---|---|---|---|---|---|---:|---:|---:|---:|---|---|")
        for ev in recent_events:
            p_low = ev["trigger_price_low"]
            p_high = ev["trigger_price_high"]
            if p_low is not None and p_high is not None:
                rng = f"{p_low:.2f}–{p_high:.2f}"
            elif p_high is not None:
                rng = f"≤{p_high:.2f}"
            elif p_low is not None:
                rng = f"≥{p_low:.2f}"
            else:
                rng = "—"
            fp_s = f"{float(ev['fill_price']):.2f}" if ev["fill_price"] is not None else "—"
            rpnl = f"{float(ev['realized_pnl']):+,.2f}" if ev["fill_shares"] else "—"
            th_s = str(ev["thesis"]).strip().replace("|", "／").replace("\n", " ") if ev["thesis"] else "—"
            md.append(
                f"| `{ev['as_of']}` | `{ev['exec_date'] or '—'}` | {ev['name'] or ev['code']}(`{ev['code']}`) | "
                f"{ev['action']} | {rng} | `{ev['status']}` | {fp_s} | {int(ev['fill_shares'] or 0)} | "
                f"¥{_fmt_money(float(ev['total_fee'] or 0.0))} | {rpnl} | {ev['reason'] or '—'} | {th_s} |"
            )
    else:
        md.append("暂无委托记录。")

    errs = conn.execute(
        "SELECT recorded_at, source_file, error_code, error_message FROM paper_inbox_error WHERE account_id=? ORDER BY error_id DESC LIMIT 10",
        (aid,),
    ).fetchall()
    if errs:
        md.extend(["", "## 五、收件箱解析告警（不影响其他账户结算）", ""])
        for er in errs:
            md.append(f"- [`{er['recorded_at']}`] `{er['source_file']}` (`{er['error_code']}`)：{er['error_message']}")

    if profile_warnings:
        md.extend(["", "## 六、`my_profile.txt` 配置告警", ""])
        for w in profile_warnings:
            md.append(f"- {w}")

    return "\n".join(md)


def export_paper_reports(
    conn: sqlite3.Connection,
    cfg: dict[str, Any],
    market: dict[str, Any],
    target_date: str,
    out_dir: Path,
    *,
    sync_dir: Path | None = None,
    active_pool_meta: dict[str, Any] | None = None,
    etf_market: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """导出本地模拟盘报表，并在配置 sync_dir 时安全镜像至 Google Drive（绝不删除收件箱文件）。"""
    from .excel_book import export_account_excel, export_leaderboard_excel
    from .profiles import PROFILE_FILENAME, render_default_profile

    enabled_accounts = [a for a in cfg["accounts"] if a["enabled"]]
    base_codes = (active_pool_meta or {}).get("base_codes") or cfg["pool_codes"]
    holding_only_set = set((active_pool_meta or {}).get("holding_only_codes") or ())
    risk_limits = cfg["risk_limits"]
    wl_limits = cfg.get("watchlist_limits") or {}
    date_tag = target_date.replace("-", "")
    written_local: list[str] = []

    lb_md, lb_csv_rows = _render_leaderboard_md(conn, cfg, target_date)
    lb_md_path = out_dir / "leaderboard.md"
    lb_csv_path = out_dir / "leaderboard.csv"
    lb_csv_headers = [
        "trade_date", "entity_id", "display_name", "entity_type",
        "total_equity", "nav", "daily_return_pct", "cum_return_pct",
        "max_drawdown_pct", "position_ratio_pct",
    ]
    _atomic_write_md(lb_md_path, lb_md)
    _atomic_write_csv(lb_csv_path, lb_csv_headers, lb_csv_rows)
    lb_xlsx_path = out_dir / "leaderboard.xlsx"
    export_leaderboard_excel(conn=conn, cfg=cfg, target_date=target_date, xlsx_path=lb_xlsx_path)
    written_local.extend([str(lb_md_path), str(lb_csv_path), str(lb_xlsx_path)])

    # 准备 Google Drive 目标目录校验（fail-closed）
    gd_paper: Path | None = None
    gd_prompts: Path | None = None
    if sync_dir is not None:
        sd = Path(sync_dir).expanduser()
        if not sd.is_dir() and not sd.parent.is_dir():
            raise PaperError(f"Google Drive 同步目录未挂载或父目录不存在：{sd}")
        sd.mkdir(exist_ok=True)
        gd_paper = sd / "paper_trading"
        gd_prompts = sd / "prompts"
        gd_paper.mkdir(exist_ok=True)
        gd_prompts.mkdir(exist_ok=True)
        _atomic_write_md(gd_paper / "leaderboard.md", lb_md)
        _atomic_write_csv(gd_paper / "leaderboard.csv", lb_csv_headers, lb_csv_rows)
        export_leaderboard_excel(conn=conn, cfg=cfg, target_date=target_date, xlsx_path=gd_paper / "leaderboard.xlsx")

    trade_headers = [
        "trade_date", "as_of", "code", "name", "side", "action", "shares",
        "price", "gross_amount", "commission", "stamp_duty", "transfer_fee",
        "total_fee", "net_cash_delta", "avg_cost_before", "avg_cost_after",
        "realized_pnl", "thesis",
    ]
    nav_headers = [
        "trade_date", "cash", "market_value", "total_equity", "nav",
        "daily_return_pct", "cum_return_pct", "max_drawdown_pct",
        "position_ratio_pct", "realized_pnl_cum", "unrealized_pnl",
        "total_fees_cum", "trade_count_cum",
    ]

    for acc in enabled_accounts:
        aid = acc["account_id"]
        is_etf_acct = acc.get("asset_type") == "etf"
        acct_mkt = (etf_market if (is_etf_acct and etf_market) else market)
        acct_base = (list(cfg.get("etf_pool_codes") or []) if is_etf_acct else list(base_codes)) or list(base_codes)
        acct_ho = set() if is_etf_acct else holding_only_set
        acct_def_w = (
            float(acc["max_single_weight_pct"])
            if acc.get("max_single_weight_pct") is not None
            else float(risk_limits["max_single_weight_pct"])
        )
        acc_dir = out_dir / "accounts" / aid
        inbox_dir = acc_dir / "orders_inbox"
        inbox_dir.mkdir(parents=True, exist_ok=True)

        port_md = _render_account_portfolio(
            conn, acc, cfg, acct_mkt, target_date, holding_only_codes=acct_ho
        )
        _atomic_write_md(acc_dir / "portfolio_latest.md", port_md)

        t_rows = [
            [r[k] for k in trade_headers]
            for r in conn.execute(
                f"SELECT {', '.join(trade_headers)} FROM paper_trade WHERE account_id=? ORDER BY trade_date ASC, trade_id ASC",
                (aid,),
            ).fetchall()
        ]
        _atomic_write_csv(acc_dir / "trades_ledger.csv", trade_headers, t_rows)

        n_rows = [
            [r[k] for k in nav_headers]
            for r in conn.execute(
                f"SELECT {', '.join(nav_headers)} FROM paper_daily_nav WHERE account_id=? ORDER BY trade_date ASC",
                (aid,),
            ).fetchall()
        ]
        _atomic_write_csv(acc_dir / "nav_history.csv", nav_headers, n_rows)

        acct_wl_row = conn.execute(
            "SELECT watchlist_json FROM paper_account WHERE account_id=?", (aid,)
        ).fetchone()
        tpl_codes: list[str] = []
        if acct_wl_row and acct_wl_row["watchlist_json"]:
            try:
                raw_wl = json.loads(acct_wl_row["watchlist_json"])
                if isinstance(raw_wl, list):
                    tpl_codes = [str(c) for c in raw_wl]
            except ValueError:
                pass
        held_codes = [
            str(r["code"])
            for r in conn.execute(
                "SELECT code FROM paper_position WHERE account_id=? AND shares > 0 ORDER BY code", (aid,)
            ).fetchall()
        ]
        ordered_tpl_codes = list(dict.fromkeys([*tpl_codes, *held_codes])) or list(acct_base)

        tpl_name = "TEMPLATE_ORDER.json"
        tpl_text = _build_template_json(
            cfg, acct_mkt, target_date, acc["track"], account_codes=ordered_tpl_codes, account_id=aid
        )
        tpl_path = inbox_dir / tpl_name
        if not tpl_path.is_file() or tpl_path.read_text(encoding="utf-8") != tpl_text:
            _atomic_write_bytes(tpl_path, tpl_text.encode("utf-8"))

        # 确保本地 my_profile.txt 仅在缺失时创建，绝不覆盖用户/伙伴已编辑的文件
        local_profile = acc_dir / PROFILE_FILENAME
        default_profile_text = render_default_profile(
            initial_cash=float(acc["initial_cash"]),
            max_single_weight_pct=acct_def_w,
            base_codes=acct_base,
            min_single_weight_pct=float(risk_limits.get("min_single_weight_pct", 10.0)),
            max_allowed_single_weight_pct=float(risk_limits.get("max_allowed_single_weight_pct", 50.0)),
            max_personal_codes=int(wl_limits.get("max_personal_codes_per_account", 5)),
            max_total_codes=int(wl_limits.get("max_total_pool_codes", 15)),
        )
        if not local_profile.is_file():
            _atomic_write_bytes(local_profile, default_profile_text.encode("utf-8"))

        # 生成本地 5-Sheet Excel 工作簿
        local_xlsx = acc_dir / f"{aid}.xlsx"
        export_account_excel(
            conn=conn,
            account=acc,
            cfg=cfg,
            market=acct_mkt,
            target_date=target_date,
            xlsx_path=local_xlsx,
            base_codes=acct_base,
            holding_only_codes=acct_ho,
        )

        written_local.extend([str(acc_dir / "portfolio_latest.md"), str(local_xlsx)])

        if gd_paper is not None:
            # Google Drive 账户目录保持极致清爽：仅保留 <aid>.xlsx + portfolio_latest.md + orders_inbox/
            gd_acc_dir = gd_paper / "accounts" / aid
            gd_inbox = gd_acc_dir / "orders_inbox"
            gd_inbox.mkdir(parents=True, exist_ok=True)
            _atomic_write_md(gd_acc_dir / "portfolio_latest.md", port_md)
            gd_tpl = gd_inbox / tpl_name
            if not gd_tpl.is_file() or gd_tpl.read_text(encoding="utf-8") != tpl_text:
                _atomic_write_bytes(gd_tpl, tpl_text.encode("utf-8"))
            gd_xlsx = gd_acc_dir / f"{aid}.xlsx"
            export_account_excel(
                conn=conn,
                account=acc,
                cfg=cfg,
                market=acct_mkt,
                target_date=target_date,
                xlsx_path=gd_xlsx,
                base_codes=acct_base,
                holding_only_codes=acct_ho,
            )

    prompts_synced: list[str] = []
    prompts_sha256: dict[str, str] = {}
    if gd_prompts is not None:
        prompts_root = _project_root() / "prompts"
        for fname in _PROMPT_FILES:
            src_prompt = prompts_root / fname
            if src_prompt.is_file():
                p_bytes = src_prompt.read_bytes()
                _atomic_write_bytes(gd_prompts / fname, p_bytes)
                prompts_synced.append(fname)
                prompts_sha256[fname] = hashlib.sha256(p_bytes).hexdigest()

    # 全部账户持仓与提示词落盘完成后最后写入不可变发布清单（防 AI 读到跨批次混合文件）
    accounts_manifest: dict[str, dict[str, str]] = {}
    for acc in enabled_accounts:
        aid = acc["account_id"]
        port_path = out_dir / "accounts" / aid / "portfolio_latest.md"
        if port_path.is_file():
            accounts_manifest[aid] = {
                "track": str(acc["track"]),
                "portfolio_sha256": hashlib.sha256(port_path.read_bytes()).hexdigest(),
            }
    generated_at = datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
    digest_src = json.dumps(
        {"trade_date": target_date, "accounts": accounts_manifest, "prompts": prompts_sha256},
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")
    release_id = f"{target_date.replace('-', '')}-{hashlib.sha256(digest_src).hexdigest()[:10]}"
    manifest_payload = {
        "schema_version": 1,
        "release_id": release_id,
        "trade_date": target_date,
        "generated_at": generated_at,
        "accounts": accounts_manifest,
        "prompts_sha256": prompts_sha256,
    }
    manifest_bytes = (json.dumps(manifest_payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    manifest_path = out_dir / "release_manifest.json"
    _atomic_write_bytes(manifest_path, manifest_bytes)
    if gd_paper is not None:
        _atomic_write_bytes(gd_paper / "release_manifest.json", manifest_bytes)

    return {
        "local_dir": str(out_dir),
        "sync_dir": str(sync_dir) if sync_dir is not None else None,
        "local_files": written_local,
        "prompts_synced": prompts_synced,
        "release_id": release_id,
        "release_manifest": str(manifest_path),
    }
