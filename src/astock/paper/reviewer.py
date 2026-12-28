"""多账户模拟盘确定性复盘与 T+5 事后归因引擎（严格只读访问账本与行情库）。"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from .engine import (
    BUY_ACTIONS,
    SELL_ACTIONS,
    PaperError,
    SHANGHAI_TZ,
    _open_market_readonly,
    _project_root,
    load_paper_config,
)


def _atomic_write_md(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_bytes((text.replace("\r\n", "\n").rstrip() + "\n").encode("utf-8"))
    os.replace(tmp, path)


def _fmt_pct(val: float | None, signed: bool = True) -> str:
    if val is None:
        return "—"
    return f"{val:+.2f}%" if signed else f"{val:.2f}%"


def _fmt_num(val: float | None, digits: int = 2) -> str:
    if val is None:
        return "—"
    return f"{val:.{digits}f}"


def _open_readonly(path: Path) -> sqlite3.Connection:
    resolved = path.resolve()
    if not resolved.is_file():
        raise PaperError(f"数据库文件不存在：{resolved}")
    conn = sqlite3.connect(f"file:{resolved}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _load_close_series(
    db_path: Path | None,
    *,
    is_etf: bool,
    max_date: str | None = None,
) -> tuple[list[str], dict[str, dict[str, float]]]:
    if db_path is None or not db_path.is_file():
        return [], {}
    conn = _open_market_readonly(db_path)
    try:
        tbl = "etf_daily_quote" if is_etf else "fuyao_daily_quote"
        if max_date:
            rows = conn.execute(
                f"SELECT code, trade_date, close FROM {tbl} WHERE close > 0 AND trade_date <= ? ORDER BY trade_date ASC",
                (max_date,),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT code, trade_date, close FROM {tbl} WHERE close > 0 ORDER BY trade_date ASC"
            ).fetchall()
        dates_set: set[str] = set()
        closes: dict[str, dict[str, float]] = {}
        for r in rows:
            c = str(r["code"])
            d = str(r["trade_date"])
            dates_set.add(d)
            closes.setdefault(c, {})[d] = float(r["close"])
        return sorted(dates_set), closes
    except sqlite3.OperationalError:
        return [], {}
    finally:
        conn.close()


def _is_week_end_or_friday(target_date: str, stock_dates: list[str]) -> bool:
    d_obj = datetime.strptime(target_date, "%Y-%m-%d").date()
    if d_obj.weekday() == 4:
        return True
    # 若该交易日所在 ISO 周在行情库里存在后续交易日，则非本周最后一个交易日
    iso_year, iso_week, _ = d_obj.isocalendar()
    for d_s in stock_dates:
        if d_s <= target_date:
            continue
        other = datetime.strptime(d_s, "%Y-%m-%d").date()
        oy, ow, _ = other.isocalendar()
        if (oy, ow) == (iso_year, iso_week):
            return False
    return d_obj.weekday() >= 3  # 周四假期提前收官也可触发


def _eval_t_plus_k(
    ref_date: str,
    code: str,
    ref_price: float | None,
    dates: list[str],
    closes_by_code: dict[str, dict[str, float]],
    k: int = 5,
) -> tuple[int | None, float | None, float | None]:
    """返回 (实际向后天数, 目标收盘价, 相对 ref_price 涨跌幅%)。"""
    if ref_price is None or ref_price <= 0:
        return None, None, None
    c_map = closes_by_code.get(code) or {}
    future_dates = [d for d in dates if d > ref_date and d in c_map]
    if not future_dates:
        return 0, None, None
    pick_idx = min(k - 1, len(future_dates) - 1)
    target_d = future_dates[pick_idx]
    px = c_map[target_d]
    pct = (px / ref_price - 1.0) * 100.0
    return pick_idx + 1, px, pct


def _window_return(rows: list[sqlite3.Row], window_days: int) -> float | None:
    if not rows:
        return None
    if len(rows) == 1:
        return 0.0
    base_idx = max(0, len(rows) - 1 - window_days)
    base_nav = float(rows[base_idx]["nav"])
    end_nav = float(rows[-1]["nav"])
    if base_nav <= 0:
        return None
    return (end_nav / base_nav - 1.0) * 100.0


def generate_review_report(
    *,
    config_path: Path,
    ledger_db_path: Path,
    market_db_path: Path,
    etf_market_db_path: Path | None = None,
    out_dir: Path,
    sync_dir: Path | None = None,
    as_of: str | None = None,
    window_days: int = 5,
    friday_only: bool = False,
) -> dict[str, Any]:
    """生成确定性周/月复盘与 T+5 事后归因底稿 Markdown。"""
    cfg = load_paper_config(config_path)
    eff_etf_db = etf_market_db_path if etf_market_db_path is not None else (_project_root() / "var" / "fuyao_etf.db")

    ledger_conn = _open_readonly(ledger_db_path)
    try:
        if as_of:
            eff_as_of = as_of.strip()[:10]
        else:
            r_max = ledger_conn.execute("SELECT MAX(trade_date) FROM paper_daily_nav").fetchone()
            if r_max and r_max[0]:
                eff_as_of = str(r_max[0])
            else:
                tmp_dates, _ = _load_close_series(market_db_path, is_etf=False)
                eff_as_of = tmp_dates[-1] if tmp_dates else datetime.now(SHANGHAI_TZ).date().isoformat()

        # 严格按 eff_as_of 截断加载行情序列，绝不允许未来 K 线进入历史复盘
        stock_dates, stock_closes = _load_close_series(market_db_path, is_etf=False, max_date=eff_as_of)
        etf_dates, etf_closes = _load_close_series(eff_etf_db, is_etf=True, max_date=eff_as_of)

        if friday_only and not _is_week_end_or_friday(eff_as_of, stock_dates):
            return {
                "status": "skipped_not_friday",
                "as_of": eff_as_of,
                "local_path": None,
                "sync_path": None,
            }

        enabled_accounts = [a for a in cfg["accounts"] if a["enabled"]]
        # 读取各基准数据
        bench_stats: dict[str, dict[str, Any]] = {}
        for b in cfg["benchmarks"]:
            bid = b["benchmark_id"]
            b_rows = ledger_conn.execute(
                "SELECT * FROM paper_benchmark_nav WHERE benchmark_id=? AND trade_date <= ? ORDER BY trade_date ASC",
                (bid, eff_as_of),
            ).fetchall()
            if not b_rows:
                continue
            last_b = b_rows[-1]
            bench_stats[bid] = {
                "display_name": b["display_name"],
                "latest_date": str(last_b["trade_date"]),
                "win_ret": _window_return(b_rows, window_days),
                "cum_ret": float(last_b["cum_return_pct"]),
                "mdd": float(last_b["max_drawdown_pct"]),
                "nav": float(last_b["nav"]),
            }

        hs300_cum = bench_stats["benchmark_hs300"]["cum_ret"] if "benchmark_hs300" in bench_stats else None
        hs300_win = bench_stats["benchmark_hs300"]["win_ret"] if "benchmark_hs300" in bench_stats else None
        bal_cum = bench_stats["benchmark_etf_balanced"]["cum_ret"] if "benchmark_etf_balanced" in bench_stats else None

        period_title = "月度" if window_days >= 18 else "周度"
        md: list[str] = [
            f"# 多账户模拟盘{period_title}客观复盘与 T+5 事后归因底稿",
            "",
            f"- **复盘截止日**：`{eff_as_of}`｜**统计窗口**：近 `{window_days}` 个交易日｜**生成时间**：`{datetime.now(SHANGHAI_TZ).strftime('%Y-%m-%d %H:%M:%S')}`",
            "- **数据口径**：100% 确定性 Python 统计，严格只读访问账本与行情库（严格截断至截止日，杜绝未来函数）；所有结论仅供复盘校验纪律，非投资建议。",
            "",
            "## 一、三线对照与基准总览",
            "",
            "| 账户 / 基准 | 赛道 | 窗口收益 | 窗口超额(沪深300) | 累计收益 | 相对沪深300 | 相对全天候ETF | 最大回撤 | 卡玛比率 | 当前仓位 | 成交笔数 | 累计换手 | 税费侵蚀 |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]

        for acc in enabled_accounts:
            aid = acc["account_id"]
            n_rows = ledger_conn.execute(
                "SELECT * FROM paper_daily_nav WHERE account_id=? AND trade_date <= ? ORDER BY trade_date ASC",
                (aid, eff_as_of),
            ).fetchall()
            if not n_rows:
                continue
            last_n = n_rows[-1]
            win_ret = _window_return(n_rows, window_days)
            win_ex_hs = (win_ret - hs300_win) if (win_ret is not None and hs300_win is not None) else None
            cum_ret = float(last_n["cum_return_pct"])
            mdd = float(last_n["max_drawdown_pct"])
            calmar = (cum_ret / abs(mdd)) if mdd < -1e-6 else None
            ex_hs = (cum_ret - hs300_cum) if hs300_cum is not None else None
            ex_bal = (cum_ret - bal_cum) if bal_cum is not None else None
            init_cash = float(acc["initial_cash"])
            gross_sum = ledger_conn.execute(
                "SELECT COALESCE(SUM(gross_amount), 0.0) FROM paper_trade WHERE account_id=? AND trade_date <= ?",
                (aid, eff_as_of),
            ).fetchone()[0]
            turnover_pct = (float(gross_sum) / init_cash * 100.0) if init_cash > 0 else 0.0
            fee_drag_pct = (float(last_n["total_fees_cum"]) / init_cash * 100.0) if init_cash > 0 else 0.0
            md.append(
                f"| **{acc['display_name']}** (`{aid}`) | {acc['track']} | {_fmt_pct(win_ret)} | {_fmt_pct(win_ex_hs)} | "
                f"{_fmt_pct(cum_ret)} | {_fmt_pct(ex_hs)} | {_fmt_pct(ex_bal)} | {_fmt_pct(mdd)} | "
                f"{_fmt_num(calmar, 2)} | {_fmt_pct(float(last_n['position_ratio_pct']), False)} | "
                f"{int(last_n['trade_count_cum'])} | {_fmt_pct(turnover_pct, False)} | {_fmt_pct(fee_drag_pct, False)} |"
            )

        for bid, bs in bench_stats.items():
            calmar = (bs["cum_ret"] / abs(bs["mdd"])) if bs["mdd"] < -1e-6 else None
            ex_win_hs = (bs["win_ret"] - hs300_win) if (bs["win_ret"] is not None and hs300_win is not None) else None
            ex_hs = (bs["cum_ret"] - hs300_cum) if hs300_cum is not None else None
            ex_bal = (bs["cum_ret"] - bal_cum) if bal_cum is not None else None
            md.append(
                f"| {bs['display_name']} (`{bid}`) | 基准 | {_fmt_pct(bs['win_ret'])} | {_fmt_pct(ex_win_hs)} | "
                f"{_fmt_pct(bs['cum_ret'])} | {_fmt_pct(ex_hs)} | {_fmt_pct(ex_bal)} | {_fmt_pct(bs['mdd'])} | "
                f"{_fmt_num(calmar, 2)} | — | — | — | 0.00% |"
            )

        # 二、交易质量拆解
        md.extend(["", "## 二、各账户交易质量拆解", ""])
        any_trade_section = False
        for acc in enabled_accounts:
            aid = acc["account_id"]
            t_rows = ledger_conn.execute(
                "SELECT * FROM paper_trade WHERE account_id=? AND trade_date <= ? ORDER BY trade_date ASC, trade_id ASC",
                (aid, eff_as_of),
            ).fetchall()
            if not t_rows:
                continue
            any_trade_section = True
            sells = [r for r in t_rows if r["side"] == "SELL"]
            wins = [float(r["realized_pnl"]) for r in sells if float(r["realized_pnl"]) > 0]
            losses = [float(r["realized_pnl"]) for r in sells if float(r["realized_pnl"]) < 0]
            win_rate = (len(wins) / len(sells) * 100.0) if sells else None
            avg_win = (sum(wins) / len(wins)) if wins else None
            avg_loss = (sum(losses) / len(losses)) if losses else None
            payoff = (avg_win / abs(avg_loss)) if (avg_win is not None and avg_loss is not None and avg_loss < 0) else None
            md.append(f"### {acc['display_name']}（`{aid}`）")
            md.append(
                f"- **总成交**：{len(t_rows)} 笔｜**平仓笔数**：{len(sells)} 笔｜"
                f"**平仓胜率**：{_fmt_pct(win_rate, False)}｜**盈亏比**：{_fmt_num(payoff, 2)}"
            )
            if sells:
                top_w = sorted(sells, key=lambda r: float(r["realized_pnl"]), reverse=True)[:3]
                top_l = sorted(sells, key=lambda r: float(r["realized_pnl"]))[:3]
                w_str = "；".join(
                    f"`{r['code']}`({r['trade_date']}, ¥{float(r['realized_pnl']):+,.2f}, 逻辑:{r['thesis'] or '—'})"
                    for r in top_w if float(r["realized_pnl"]) > 0
                )
                l_str = "；".join(
                    f"`{r['code']}`({r['trade_date']}, ¥{float(r['realized_pnl']):+,.2f}, 逻辑:{r['thesis'] or '—'})"
                    for r in top_l if float(r["realized_pnl"]) < 0
                )
                if w_str:
                    md.append(f"- **盈利 Top 3**：{w_str}")
                if l_str:
                    md.append(f"- **亏损 Top 3**：{l_str}")
            md.append("")
        if not any_trade_section:
            md.extend(["当前周期尚无已成交记录。", ""])

        # 三、事后 T+5 客观检验（严格截断 exec_date <= eff_as_of；T+1..T+4 未成熟绝不提前定性）
        md.extend([
            "## 三、事后 T+5 客观检验（止损有效性 / 限价踏空 / 买入兑现）",
            "",
            "| 账户 | 指令日 | 执行日 | 标的 | 动作 | 状态 | 参考价 | 检验窗口 | T+5收盘 | 事后涨跌 | 归因判定 |",
            "|---|---|---|---|---|---|---:|---|---:|---:|---|",
        ])
        ev_count = 0
        for acc in enabled_accounts:
            aid = acc["account_id"]
            is_etf = acc.get("asset_type") == "etf"
            m_dates = etf_dates if (is_etf and etf_dates) else stock_dates
            m_closes = etf_closes if (is_etf and etf_closes) else stock_closes
            window_start_d = m_dates[max(0, len(m_dates) - max(window_days + 5, 10))] if m_dates else "0000-01-01"
            evs = ledger_conn.execute(
                """
                SELECT as_of, exec_date, code, name, action, status,
                       fill_price, trigger_price_high, trigger_price_low, thesis
                FROM paper_order_event
                WHERE account_id=?
                  AND as_of <= ?
                  AND COALESCE(exec_date, as_of) <= ?
                  AND COALESCE(exec_date, as_of) >= ?
                  AND status IN ('filled', 'auto_stopped', 'unfilled_price_not_reached', 'expired', 'no_action')
                ORDER BY
                    CASE WHEN status = 'no_action' THEN 1 ELSE 0 END ASC,
                    COALESCE(exec_date, as_of) DESC,
                    event_id DESC
                """,
                (aid, eff_as_of, eff_as_of, window_start_d),
            ).fetchall()
            shown_for_acct = 0
            for ev in evs:
                ev_count += 1
                if shown_for_acct >= 60:
                    continue
                shown_for_acct += 1
                code = str(ev["code"])
                ref_d = str(ev["exec_date"] or ev["as_of"])
                action = str(ev["action"])
                status = str(ev["status"])
                ref_px: float | None = None
                if status in ("filled", "auto_stopped") and ev["fill_price"] is not None:
                    ref_px = float(ev["fill_price"])
                elif status in ("unfilled_price_not_reached", "expired"):
                    if ev["trigger_price_high"] is not None:
                        ref_px = float(ev["trigger_price_high"])
                    elif ev["trigger_price_low"] is not None:
                        ref_px = float(ev["trigger_price_low"])
                elif status == "no_action":
                    ref_px = (m_closes.get(code) or {}).get(ref_d)

                k_days, t5_px, t5_pct = _eval_t_plus_k(ref_d, code, ref_px, m_dates, m_closes, k=5)
                win_lbl = f"T+{k_days}" if (k_days is not None and k_days >= 5) else (f"T+{k_days} (进行中)" if k_days else "待验证")
                if k_days is None or k_days < 5 or t5_pct is None:
                    verdict = "观察中（未满T+5）"
                elif status == "auto_stopped" or (status == "filled" and action in SELL_ACTIONS):
                    if t5_pct <= 0:
                        verdict = "止损/止盈有效 ✅"
                    elif t5_pct > 3.0:
                        verdict = "疑似卖飞/被洗出 ⚠️"
                    else:
                        verdict = "震荡观察"
                elif status in ("unfilled_price_not_reached", "expired") and action in BUY_ACTIONS:
                    if t5_pct > 3.0:
                        verdict = "挂价保守踏空 ⚠️"
                    elif t5_pct < -3.0:
                        verdict = "避开下跌有效 ✅"
                    else:
                        verdict = "中性"
                elif status == "filled" and action in BUY_ACTIONS:
                    if t5_pct > 0:
                        verdict = "正向收益 ✅"
                    elif t5_pct < -3.0:
                        verdict = "短期浮亏 ⚠️"
                    else:
                        verdict = "震荡观察"
                elif status == "no_action":
                    if action == "持有不动":
                        if t5_pct > 3.0:
                            verdict = "持有盈利 ✅"
                        elif t5_pct < -3.0:
                            verdict = "持有回撤 ⚠️"
                        else:
                            verdict = "持有震荡"
                    else:
                        if t5_pct < -3.0:
                            verdict = "不动躲跌 ✅"
                        elif t5_pct > 3.0:
                            verdict = "错失波段"
                        else:
                            verdict = "中性"
                else:
                    verdict = "—"
                md.append(
                    f"| `{aid}` | `{ev['as_of']}` | `{ev['exec_date'] or '—'}` | "
                    f"{ev['name'] or code}(`{code}`) | {action} | `{status}` | "
                    f"{_fmt_num(ref_px, 3 if is_etf else 2)} | {win_lbl} | "
                    f"{_fmt_num(t5_px, 3 if is_etf else 2)} | {_fmt_pct(t5_pct)} | {verdict} |"
                )
        if ev_count == 0:
            md.append("| — | — | — | — | — | — | — | — | — | — | 暂无可检验事件 |")

        # 四、模型与提示词版本切片统计（P1-8，严格过滤 trade_date <= eff_as_of）
        md.extend([
            "",
            "## 四、模型与提示词版本归因切片",
            "",
            "| 模型 | 提示词版本 | 批次数 | 成交笔数 | 已实现盈亏 |",
            "|---|---|---:|---:|---:|",
        ])
        pv_cols = {r[1] for r in ledger_conn.execute("PRAGMA table_info(paper_order_batch)").fetchall()}
        pv_expr = "COALESCE(NULLIF(TRIM(b.prompt_version), ''), '—')" if "prompt_version" in pv_cols else "'—'"
        mv_rows = ledger_conn.execute(
            f"""
            SELECT COALESCE(NULLIF(TRIM(b.model), ''), '—') AS model_name,
                   {pv_expr} AS pv_name,
                   COUNT(DISTINCT b.batch_id) AS batches,
                   COUNT(DISTINCT t.trade_id) AS trades,
                   COALESCE(SUM(t.realized_pnl), 0.0) AS rpnl
            FROM paper_order_batch b
            LEFT JOIN paper_order_event e ON e.batch_id = b.batch_id
            LEFT JOIN paper_trade t ON t.event_id = e.event_id AND t.trade_date <= ?
            WHERE b.as_of <= ?
            GROUP BY model_name, pv_name
            ORDER BY batches DESC, model_name ASC
            """,
            (eff_as_of, eff_as_of),
        ).fetchall()
        if mv_rows:
            for r in mv_rows:
                md.append(
                    f"| `{r['model_name']}` | `{r['pv_name']}` | {int(r['batches'])} | "
                    f"{int(r['trades'])} | ¥{float(r['rpnl']):+,.2f} |"
                )
        else:
            md.append("| — | — | 0 | 0 | ¥0.00 |")

        report_text = "\n".join(md) + "\n"
        date_tag = eff_as_of.replace("-", "")
        reviews_dir = out_dir / "reviews"
        dated_path = reviews_dir / f"weekly_review_data_{date_tag}.md"
        latest_path = reviews_dir / "weekly_review_latest.md"
        _atomic_write_md(dated_path, report_text)
        _atomic_write_md(latest_path, report_text)

        sync_path: str | None = None
        if sync_dir is not None:
            sd = Path(sync_dir).expanduser()
            if sd.is_dir() or sd.parent.is_dir():
                sd.mkdir(exist_ok=True)
                gd_rev_dir = sd / "paper_trading" / "reviews"
                _atomic_write_md(gd_rev_dir / f"weekly_review_data_{date_tag}.md", report_text)
                _atomic_write_md(gd_rev_dir / "weekly_review_latest.md", report_text)
                sync_path = str(gd_rev_dir / "weekly_review_latest.md")

        return {
            "status": "ok",
            "as_of": eff_as_of,
            "window_days": window_days,
            "local_path": str(dated_path),
            "latest_path": str(latest_path),
            "sync_path": sync_path,
            "events_evaluated": ev_count,
        }
    finally:
        ledger_conn.close()
