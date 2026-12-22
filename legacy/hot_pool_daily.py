#!/usr/bin/env python3
"""OPS-001 热门池每日运营闭环：只维护 config/hot_pool.json 的 25 只热门池。

日期显式，范围固定，不制造陈旧评级：
- 只抓 config/hot_pool.json 的 25 只当日日线（腾讯，串行节流）；
- fail-closed：非 25 只/重复/非法代码、非法日历日期都在任何网络调用前退出；
- 区分"非交易日 0 行"与"抓取失败 0 行"：抓取前记录 fetch_log.id 水位，抓取后读取
  本轮 daily_quote_tx 失败记录；0 行且无失败=非交易日成功退出，0 行且存在失败=
  顶层 failed 退出非零；部分有数且部分失败=保留成功数据、继续安全 enrich、顶层
  failed 并列出失败代码；run_daily 自身抛异常同样按抓取失败处理；
- OPS-004：发起 25 只逐股请求前先做一次严格超时的腾讯连通预检，DNS/连接/TLS 失败
  分类为 environment_network_unavailable 并立即失败退出，不逐股票重试 25 次、不进入
  enrich；熔断以"本轮 daily_quote_tx 成功/失败日志"为准，落库陈旧行不得掩盖"本轮
  0 写入 + 全失败"；代理仅可经 HTTP(S)_PROXY 注入，代码默认直连；
- OPS-004R：定时任务默认绝不评级——评级仅限人工宿主机显式传 --allow-rule-rating
  （默认关闭）且三项安全门槛全满足；launchd wrapper 绝不传该参数，定时任务硬性不评级；
- 评级（人工路径）只允许显式 as-of 日期，且需同时满足：稳定全市场锚点>=
  MIN_MARKET_ANCHOR、当日有效覆盖率（quote_count/锚点）>= 门槛、
  market_calendar.is_complete=1；25/25 绝不判为完整市场；
- 覆盖不足记录 rating_skipped_insufficient_market_coverage（success，保护机制正常
  工作），零写入，绝不回退旧日期；
- 结束时输出当日运营审计（行情/锚点/估值/资金流/财务证据/评级状态/失败项）。

禁止：全市场同步、无参数评级、把热门池分数冒充全市场分位数、调用 LLM。
"""

from __future__ import annotations

import argparse
from datetime import datetime

from db import get_conn, init_db, log_fetch
from fetch_daily_tx import run as run_daily
from fetch_enrich import enrich_basic_and_quote, fetch_boards, fetch_capital_flow, load_hot_pool
from astock.rating import engine
from astock.rating.persistence import save_ratings
from astock.ops.preflight import PREFLIGHT_TIMEOUT, PreflightError, preflight_tencent

GATE_THRESHOLD = 0.95
# 稳定全市场锚点下限：历史单日 distinct quote count 低于它就不存在全市场历史，
# 即使当日 25/25 也不允许当作完整市场评级。
MIN_MARKET_ANCHOR = 1000
EXPECTED_HOT_POOL_SIZE = 25


def _parse_date(value: str) -> str:
    """把 YYYYMMDD 严格解析为 YYYY-MM-DD；拒绝 20261399 等非法日历日期。"""
    value = value.strip()
    if len(value) != 8 or not value.isdigit():
        raise SystemExit(f"日期必须是 8 位 YYYYMMDD：{value!r}")
    try:
        parsed = datetime.strptime(value, "%Y%m%d").date()
    except ValueError:
        raise SystemExit(f"非法日期：{value!r}")
    return parsed.isoformat()


def _stable_market_anchor(conn, date_iso):
    """目标日期之前，各历史交易日 distinct quote count 的最大值；不存在则返回 None。

    不随 market_calendar 的 30 日窗口衰减：历史全市场同步后约为 5000+，
    即使长期只维护 25 只也保持该锚点，防止热门池被误判为完整市场。
    """
    row = conn.execute(
        """
        SELECT MAX(cnt) AS anchor
        FROM (SELECT COUNT(DISTINCT code) AS cnt
              FROM daily_quote
              WHERE trade_date < ? GROUP BY trade_date)
        """,
        (date_iso,),
    ).fetchone()
    return row["anchor"]


def _fetch_round_failures(conn, watermark: int) -> list[str]:
    """本轮（id > 水位）fetch_daily_tx 写下的 daily_quote_tx 失败代码列表。"""
    rows = conn.execute(
        "SELECT DISTINCT code FROM fetch_log "
        "WHERE id > ? AND task_name='daily_quote_tx' AND status='failed' AND code IS NOT NULL",
        (watermark,),
    ).fetchall()
    return [r["code"] for r in rows]


def _fetch_round_successes(conn, watermark: int) -> int:
    """本轮（id > 水位）fetch_daily_tx 成功日志的 distinct 代码数。

    OPS-004：熔断以"本轮写入"为准，不信任落库行数——陈旧行（如重复运行 / 受限
    沙箱重跑场景）会掩盖"本轮 0 写入 + 全失败"，导致误进 enrich。
    """
    row = conn.execute(
        "SELECT COUNT(DISTINCT code) FROM fetch_log "
        "WHERE id > ? AND task_name='daily_quote_tx' AND status='success' AND code IS NOT NULL",
        (watermark,),
    ).fetchone()
    return row[0]


def quote_rows(conn, codes, date_iso):
    """以落库行数为准判断当日行情：返回 (行数, 缺失代码列表)。"""
    placeholders = ",".join("?" * len(codes))
    rows = conn.execute(
        f"SELECT code FROM daily_quote WHERE trade_date=? AND code IN ({placeholders})",
        (date_iso, *codes),
    ).fetchall()
    present = {row["code"] for row in rows}
    missing = [code for code in codes if code not in present]
    return len(rows), missing


def _financial_audit(conn, codes, date_iso):
    """对指定日期统计热门池可用的财务 observation：actual / estimated / no eligible。"""
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='financial_observation'"
    ).fetchone() is None:
        return {"available": False, "actual": None, "estimated": None, "no_eligible": None}
    placeholders = ",".join("?" * len(codes))
    rows = conn.execute(
        f"""
        WITH eligible AS (
            SELECT o.code, o.date_quality,
                   ROW_NUMBER() OVER (
                       PARTITION BY o.code
                       ORDER BY o.report_date DESC, o.first_observed_at DESC, o.observation_id DESC
                   ) AS rn
            FROM financial_observation o
            WHERE o.code IN ({placeholders})
              AND date(o.disclosure_date) < date(?)
              AND date(o.first_observed_at) < date(?)
        )
        SELECT code, date_quality FROM eligible WHERE rn = 1
        """,
        (*codes, date_iso, date_iso),
    ).fetchall()
    by_code = {row["code"]: row["date_quality"] for row in rows}
    actual = estimated = no_eligible = 0
    for code in codes:
        quality = by_code.get(code)
        if quality == "actual":
            actual += 1
        elif quality == "estimated_deadline":
            estimated += 1
        else:
            no_eligible += 1
    return {"available": True, "actual": actual, "estimated": estimated, "no_eligible": no_eligible}


def gather_audit(conn, codes, date_iso, row_count, missing) -> dict:
    """汇总当日运营审计字段（纯只读），含稳定锚点与有效覆盖率。"""
    placeholders = ",".join("?" * len(codes))
    per_code = conn.execute(
        f"SELECT code, MAX(trade_date) AS d FROM daily_quote "
        f"WHERE code IN ({placeholders}) AND trade_date<=? GROUP BY code",
        (*codes, date_iso),
    ).fetchall()
    market = conn.execute(
        "SELECT quote_count, universe_size, coverage_ratio, is_complete "
        "FROM market_calendar WHERE trade_date=?",
        (date_iso,),
    ).fetchone()
    anchor = _stable_market_anchor(conn, date_iso)
    effective = (market["quote_count"] / anchor) if (market and anchor) else None
    snapshot = conn.execute(
        f"SELECT MAX(trade_date) FROM market_snapshot WHERE code IN ({placeholders})", codes
    ).fetchone()[0]
    flow_em = conn.execute(
        f"SELECT MAX(trade_date) FROM capital_flow WHERE code IN ({placeholders})", codes
    ).fetchone()[0]
    flow_sina = conn.execute(
        f"SELECT MAX(trade_date) FROM capital_flow_summary WHERE code IN ({placeholders})", codes
    ).fetchone()[0]
    latest_rating = conn.execute(
        f"SELECT MAX(rate_date) FROM stock_rating WHERE code IN ({placeholders})", codes
    ).fetchone()[0]
    return {
        "date_iso": date_iso,
        "pool_size": len(codes),
        "row_count": row_count,
        "missing": missing,
        "per_code_latest": {row["code"]: row["d"] for row in per_code},
        "market": dict(market) if market else None,
        "anchor": anchor,
        "effective_coverage": effective,
        "snapshot_date": snapshot,
        "flow_em_date": flow_em,
        "flow_sina_date": flow_sina,
        "latest_rating_date": latest_rating,
        "financial": _financial_audit(conn, codes, date_iso),
    }


def rating_gate(conn, date_iso, threshold: float = GATE_THRESHOLD):
    """返回 (放行?, 审计信息)。放行仅当三项同时满足：

    1. 稳定全市场锚点 >= MIN_MARKET_ANCHOR；
    2. 当日有效覆盖率（quote_count / 锚点）>= 门槛；
    3. market_calendar.is_complete = 1。

    绝不回退到最近完整旧日期；24/24 绝不判为完整市场。
    """
    engine.refresh_market_calendar(conn, threshold)
    row = conn.execute(
        "SELECT quote_count, coverage_ratio, is_complete FROM market_calendar WHERE trade_date=?",
        (date_iso,),
    ).fetchone()
    if row is None:
        return False, {
            "reason": f"市场日历无该日记录，不评级：{date_iso}",
            "quote_count": None, "anchor": None, "effective_coverage": None, "is_complete": None,
        }
    anchor = _stable_market_anchor(conn, date_iso)
    effective = (row["quote_count"] / anchor) if anchor else 0.0
    info = {
        "quote_count": row["quote_count"],
        "anchor": anchor,
        "effective_coverage": effective,
        "is_complete": row["is_complete"],
    }
    if anchor is None or anchor < MIN_MARKET_ANCHOR:
        info["reason"] = f"稳定全市场锚点不足，不评级：anchor={anchor} < {MIN_MARKET_ANCHOR}"
        return False, info
    if effective < threshold or not row["is_complete"]:
        info["reason"] = (
            f"覆盖不足跳过评级：date={date_iso} quote_count={row['quote_count']} "
            f"anchor={anchor} effective_coverage={effective:.4f} threshold={threshold:.4f} "
            f"is_complete={row['is_complete']}"
        )
        return False, info
    info["reason"] = None
    return True, info


def run_rating(date_iso: str, threshold: float = GATE_THRESHOLD):
    """门槛放行后调用显式 as-of 评级并落库。失败由调用方记录，不伪造成功。"""
    result = engine.compute_ratings(as_of_date=date_iso, gate_threshold=threshold)
    save_ratings(result)
    return result


def _print_audit(audit: dict, failures: list[str]) -> None:
    market = audit["market"]
    financial = audit["financial"]
    rating_date = audit["latest_rating_date"]
    stale = bool(rating_date) and audit["date_iso"] > rating_date
    print("\n=== 热门池每日运营审计 ===")
    print(f"目标日期：{audit['date_iso']}  热门池大小：{audit['pool_size']}")
    print(
        f"当日日线行数：{audit['row_count']}"
        f"  缺失代码：{','.join(audit['missing']) if audit['missing'] else '无'}"
    )
    print("热门池各代码最新交易日：")
    for code in sorted(audit["per_code_latest"]):
        print(f"  {code} → {audit['per_code_latest'][code] or '-'}")
    if market:
        print(
            f"市场当日 quote_count={market['quote_count']} universe_size={market['universe_size']} "
            f"coverage_ratio={market['coverage_ratio']:.4f} is_complete={market['is_complete']}"
        )
    else:
        print("市场当日：market_calendar 无记录")
    print(f"稳定全市场锚点（历史单日最大 distinct quote count）：{audit['anchor'] or '-'}")
    if audit["effective_coverage"] is not None:
        print(f"当日有效覆盖率（quote_count / 锚点）：{audit['effective_coverage']:.4f}")
    else:
        print("当日有效覆盖率：无（无稳定锚点）")
    print(f"评级状态：{audit.get('rating_status', '未评级')}")
    print(f"market_snapshot 最新日期：{audit['snapshot_date'] or '-'}")
    print(
        f"资金流最新日期：东财 capital_flow={audit['flow_em_date'] or '-'}；"
        f"新浪 capital_flow_summary={audit['flow_sina_date'] or '-'}"
    )
    if financial.get("available"):
        print(
            f"财务 observation（当日可用）：actual={financial['actual']} "
            f"estimated={financial['estimated']} no_eligible={financial['no_eligible']}"
        )
    else:
        print("财务 observation：financial_observation 表不存在（0003 未应用）")
    print(f"最新评级日：{rating_date or '-'}（{'早于当日，评级陈旧' if stale else '不早于当日' if rating_date else ''}）")
    if failures:
        print("数据源失败项：")
        for failure in failures:
            print(f"  - {failure}")
    else:
        print("数据源失败项：无")


def run_pool(args) -> int:
    # 任何网络调用前：先校验日期与配置（fail-closed）
    date_iso = _parse_date(args.date)
    init_db()
    try:
        codes = load_hot_pool()
    except ValueError as exc:
        log_fetch("hot_pool_daily", None, "failed", f"配置校验失败: {exc}")
        print(f"[配置失败] {exc}")
        return 1
    if len(codes) != EXPECTED_HOT_POOL_SIZE:
        log_fetch(
            "hot_pool_daily", None, "failed",
            f"热门池必须为 {EXPECTED_HOT_POOL_SIZE} 只，实际 {len(codes)}",
        )
        print(f"[配置失败] 热门池必须为 {EXPECTED_HOT_POOL_SIZE} 只，实际 {len(codes)}")
        return 1

    failures: list[str] = []
    fetch_failed_codes: list[str] = []

    # 1) 网络预检：发起 25 只逐股请求前，仅对腾讯做一次严格超时的只读连通预检。
    #    OPS-004：DNS/连接/TLS 失败分类为 environment_network_unavailable，立即失败
    #    退出，不逐股票重试 25 次、不进入 enrich；任何预检失败都一次性记录并退出非零。
    try:
        preflight_tencent(timeout=PREFLIGHT_TIMEOUT)
        print("腾讯连通预检：通过")
    except PreflightError as exc:
        message = f"腾讯连通预检失败（{exc.category}）: {exc}"
        failures.append(message)
        log_fetch("hot_pool_preflight", None, "failed", message)
        print(f"[预检失败] {message}")
        with get_conn() as conn:
            audit = gather_audit(conn, codes, date_iso, 0, list(codes))
        audit["rating_status"] = "skipped_preflight_failed"
        audit["failures"] = failures
        _print_audit(audit, failures)
        log_fetch(
            "hot_pool_daily", None, "failed",
            f"{date_iso} 网络预检失败（{exc.category}），不抓取、不 enrich、不评级",
        )
        return 1

    # 本轮抓取前水位：区分本轮 daily_quote_tx 日志与历史日志
    with get_conn() as conn:
        watermark = conn.execute("SELECT COALESCE(MAX(id), 0) FROM fetch_log").fetchone()[0]

    # 2) 只抓 25 只当天日线（腾讯，串行节流）
    print(f"=== 热门池日线：{len(codes)} 只，{args.date} ===")
    fetch_exception: str | None = None
    try:
        run_daily(codes, args.date, args.date, sleep_sec=0.3)
    except Exception as exc:
        fetch_exception = str(exc)
        failures.append(f"日线抓取异常（run_daily 抛异常）: {exc}")
        log_fetch("daily_quote_tx", None, "failed", f"hot_pool_daily: run_daily 抛异常 {exc}")

    # 3) 只读本轮 daily_quote_tx 成功/失败日志：熔断以"本轮写入"为准，不信任落库行数
    #    （陈旧行会掩盖"本轮 0 写入 + 全失败"，如重复运行/受限沙箱重跑场景）。
    with get_conn() as conn:
        fetch_failed_codes = _fetch_round_failures(conn, watermark)
        for code in fetch_failed_codes:
            failures.append(f"日线抓取失败: {code}")
        round_successes = _fetch_round_successes(conn, watermark)
        engine.refresh_market_calendar(conn, GATE_THRESHOLD)
        row_count, missing = quote_rows(conn, codes, date_iso)

    # 4) 全失败熔断：本轮 0 条成功 + 存在失败 → 顶层 failed、退出非零；无论落库是否
    #    已有陈旧行，一律不运行 enrich/评级/报告。
    if (fetch_exception or fetch_failed_codes) and round_successes == 0:
        with get_conn() as conn:
            audit = gather_audit(conn, codes, date_iso, row_count, missing)
        audit["rating_status"] = "skipped_no_quotes（本轮 0 写入且抓取失败）"
        audit["failures"] = failures
        _print_audit(audit, failures)
        detail = "（run_daily 抛异常）" if fetch_exception else f"：{','.join(fetch_failed_codes)}"
        stale_note = f"（落库 {row_count} 行为历史陈旧数据）" if row_count else ""
        log_fetch(
            "hot_pool_daily", None, "failed",
            f"{date_iso} 本轮日线 0 写入且存在抓取失败{detail}{stale_note}，不运行 enrich 与评级",
        )
        return 1

    # 5) 0 行 + 无失败：非交易日/数据未出，success 退出，不运行 enrich/评级
    if row_count == 0:
        with get_conn() as conn:
            audit = gather_audit(conn, codes, date_iso, 0, missing)
        audit["rating_status"] = "skipped_no_quotes（非交易日/数据未出）"
        audit["failures"] = []
        _print_audit(audit, [])
        log_fetch(
            "hot_pool_daily", None, "success",
            f"{date_iso} 热门池日线 0 行（非交易日/数据未出），跳过 enrich 与评级",
        )
        return 0

    # 6) 热门池 enrich：逐数据源独立失败记录，不抹掉其他成功结果
    if not args.skip_enrich:
        try:
            enrich_basic_and_quote(codes)
        except Exception as exc:
            failures.append(f"腾讯行情/估值 enrich 失败: {exc}")
            log_fetch("hot_pool_enrich", None, "failed", f"腾讯行情/估值: {exc}")
            print(f"[enrich] 腾讯行情失败: {exc}")
        if not args.skip_flow:
            try:
                fetch_capital_flow(codes)
            except Exception as exc:
                failures.append(f"资金流 enrich 失败: {exc}")
                log_fetch("hot_pool_enrich", None, "failed", f"资金流: {exc}")
                print(f"[enrich] 资金流失败: {exc}")
        if not args.skip_boards:
            try:
                fetch_boards(codes)
            except Exception as exc:
                failures.append(f"板块 enrich 失败: {exc}")
                log_fetch("hot_pool_enrich", None, "failed", f"板块: {exc}")
                print(f"[enrich] 板块失败: {exc}")
    else:
        print("已跳过 enrich（--skip-enrich）")

    # 7) 评级安全门槛（OPS-004R）：默认绝不评级——仅显式 --allow-rule-rating（人工
    #    宿主机命令）且稳定锚点 + 有效覆盖率 + is_complete 三项全满足才放行；否则零写入。
    with get_conn() as conn:
        gate_ok, gate_info = rating_gate(conn, date_iso)
    if gate_ok and args.allow_rule_rating:
        try:
            run_rating(date_iso)
            rating_status = f"rated as_of {date_iso}"
        except Exception as exc:
            rating_status = f"rating_failed: {exc}"
            log_fetch("rating_failed", None, "failed", str(exc))
            failures.append(f"评级失败: {exc}")
    elif gate_ok:
        # 定时任务默认路径：gate 虽满足，但未显式授权人工评级 → 硬性不评级，零写入
        rating_status = "rating_skipped（定时任务默认不评级，需 --allow-rule-rating）"
        log_fetch(
            "rating_skipped_scheduled_no_rating", None, "success",
            f"{date_iso} 定时任务默认不评级（gate 满足但未传 --allow-rule-rating），零写入",
        )
        print("[rating] 定时任务默认不评级（gate 满足但未传 --allow-rule-rating），零写入")
    else:
        rating_status = gate_info["reason"]
        # 覆盖不足/锚点不足是保护机制正常工作，记 success（消息明确 skipped），不作为系统故障告警
        log_fetch("rating_skipped_insufficient_market_coverage", None, "success", gate_info["reason"])
        print(f"[rating] {gate_info['reason']}（正确跳过，不回退旧日期）")

    # 8) 当日运营审计输出并记录（存在任何数据源失败时不得伪造全成功状态）
    with get_conn() as conn:
        audit = gather_audit(conn, codes, date_iso, row_count, missing)
    audit["rating_status"] = rating_status
    audit["failures"] = failures
    audit["gate"] = gate_info
    _print_audit(audit, failures)
    missing_codes = ",".join(missing) if missing else "无"
    failed_codes_text = ",".join(fetch_failed_codes) if fetch_failed_codes else "无"
    summary = (
        f"{date_iso} rows={row_count} missing={missing_codes} "
        f"rating={rating_status} fetch_failed={failed_codes_text}"
    )
    if failures:
        log_fetch("hot_pool_daily", None, "failed", summary + f" failures={len(failures)}")
        return 1
    log_fetch("hot_pool_daily", None, "success", summary)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="热门池每日运营闭环（OPS-001）")
    parser.add_argument("--date", type=str, default=None, help="交易日 YYYYMMDD，默认今天")
    parser.add_argument("--skip-enrich", action="store_true", help="跳过腾讯估值/资金流/板块 enrich")
    parser.add_argument("--skip-flow", action="store_true", help="跳过东财资金流")
    parser.add_argument("--skip-boards", action="store_true", help="跳过东财板块/概念")
    parser.add_argument(
        "--allow-rule-rating", action="store_true",
        help="人工规则评级（默认关闭）：仅宿主机人工命令可传；定时任务/launchd 绝不传",
    )
    args = parser.parse_args(argv)
    args.date = args.date or datetime.now().strftime("%Y%m%d")
    return run_pool(args)


if __name__ == "__main__":
    raise SystemExit(main())
