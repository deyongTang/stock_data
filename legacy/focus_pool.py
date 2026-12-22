"""更新 config/focus_pool.json 中重点股票的行情、财务、新闻与增强数据。

用法：
    python3 focus_pool.py
    python3 focus_pool.py --skip-flow --skip-boards
    python3 focus_pool.py --financial-only
"""

import argparse
import json
from datetime import date, datetime, timedelta
from pathlib import Path

from db import get_conn, init_db, log_fetch
from fetch_daily_tx import run as run_daily
from fetch_enrich import enrich_basic_and_quote, fetch_boards, fetch_capital_flow
from fetch_financial import run as run_financial
from fetch_news import run as run_news

POOL_PATH = Path(__file__).resolve().parents[1] / "config" / "focus_pool.json"


def load_codes(path: Path = POOL_PATH) -> list[str]:
    """读取并校验重点池代码，保留配置文件中的顺序。"""
    data = json.loads(path.read_text(encoding="utf-8"))
    codes = data.get("codes")
    if not isinstance(codes, list) or not codes:
        raise ValueError(f"{path.name} 必须包含非空 codes 数组")
    if any(not isinstance(code, str) or not code.isdigit() or len(code) != 6 for code in codes):
        raise ValueError("重点池代码必须是 6 位数字字符串")
    return list(dict.fromkeys(codes))


def daily_start(codes: list[str], today: date, audit_days: int = 250) -> str:
    """覆盖最近几天，并把近一年交易日中缺失/核心字段不全的日期纳入回补。"""
    placeholders = ",".join("?" * len(codes))
    fallback = today - timedelta(days=365)
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT MIN(last_date) AS d FROM ("
            f"SELECT code, MAX(trade_date) AS last_date FROM daily_quote "
            f"WHERE code IN ({placeholders}) GROUP BY code)",
            codes,
        ).fetchone()
        covered = conn.execute(
            f"SELECT COUNT(DISTINCT code) AS n FROM daily_quote WHERE code IN ({placeholders})",
            codes,
        ).fetchone()["n"]
        # 用全市场中至少有 100 只股票的日期作为本地交易日历，避免把周末/节假日误报为缺口。
        calendar = [
            r["trade_date"] for r in conn.execute(
                "SELECT trade_date FROM daily_quote WHERE trade_date>=? "
                "GROUP BY trade_date HAVING COUNT(DISTINCT code)>=100 ORDER BY trade_date DESC LIMIT ?",
                (fallback.strftime("%Y-%m-%d"), audit_days),
            ).fetchall()
        ]
        expected = set(calendar)
        existing = {
            (r["code"], r["trade_date"]): r
            for r in conn.execute(
                f"SELECT code, trade_date, open, close, high, low, volume FROM daily_quote "
                f"WHERE code IN ({placeholders}) AND trade_date>=?",
                (*codes, min(calendar) if calendar else fallback.strftime("%Y-%m-%d")),
            ).fetchall()
        }
    latest = rows["d"]
    if not latest or covered != len(codes):
        return fallback.strftime("%Y%m%d")
    latest_date = datetime.strptime(latest, "%Y-%m-%d").date()
    repair_dates = []
    for code in codes:
        for trade_date in expected:
            row = existing.get((code, trade_date))
            if row is None or any(row[field] is None for field in ("open", "close", "high", "low", "volume")):
                repair_dates.append(trade_date)
    incremental = max(fallback, latest_date - timedelta(days=7))
    if repair_dates:
        repair_start = datetime.strptime(min(repair_dates), "%Y-%m-%d").date()
        print(f"自检发现近 {len(calendar)} 个交易日存在 {len(repair_dates)} 个行情缺口，将从 {repair_start} 回补")
        return min(incremental, repair_start).strftime("%Y%m%d")
    return incremental.strftime("%Y%m%d")


def audit_pool(codes: list[str], audit_days: int = 250) -> list[str]:
    """更新后复检；返回仍需人工关注的缺口，并记录到 fetch_log。"""
    placeholders = ",".join("?" * len(codes))
    issues = []
    with get_conn() as conn:
        calendar = [
            r["trade_date"] for r in conn.execute(
                "SELECT trade_date FROM daily_quote GROUP BY trade_date "
                "HAVING COUNT(DISTINCT code)>=100 ORDER BY trade_date DESC LIMIT ?", (audit_days,)
            ).fetchall()
        ]
        expected = set(calendar)
        if expected:
            rows = conn.execute(
                f"SELECT code, trade_date, open, close, high, low, volume FROM daily_quote "
                f"WHERE code IN ({placeholders}) AND trade_date>=?",
                (*codes, min(expected)),
            ).fetchall()
            existing = {(r["code"], r["trade_date"]): r for r in rows}
            for code in codes:
                missing = [
                    d for d in expected
                    if (r := existing.get((code, d))) is None
                    or any(r[field] is None for field in ("open", "close", "high", "low", "volume"))
                ]
                if missing:
                    issues.append(f"{code}: 日线缺失/不完整 {len(missing)} 个交易日，最早 {min(missing)}")

        for code in codes:
            fin = conn.execute(
                "SELECT report_date, revenue, net_profit, eps, roe, debt_ratio FROM financial_indicator "
                "WHERE code=? ORDER BY report_date DESC LIMIT 1", (code,)
            ).fetchone()
            if not fin:
                issues.append(f"{code}: 没有财务指标")
            else:
                blank = [field for field in ("revenue", "net_profit", "eps", "roe", "debt_ratio") if fin[field] is None]
                if blank:
                    issues.append(f"{code}: {fin['report_date']} 财务字段缺失 {','.join(blank)}")

            quote_date = conn.execute("SELECT MAX(trade_date) AS d FROM daily_quote WHERE code=?", (code,)).fetchone()["d"]
            snapshot_date = conn.execute("SELECT MAX(trade_date) AS d FROM market_snapshot WHERE code=?", (code,)).fetchone()["d"]
            if quote_date and snapshot_date != quote_date:
                issues.append(f"{code}: 估值快照截至 {snapshot_date or '-'}，行情截至 {quote_date}")
            news_count = conn.execute("SELECT COUNT(*) AS n FROM stock_news WHERE code=?", (code,)).fetchone()["n"]
            if not news_count:
                issues.append(f"{code}: 没有新闻数据")

    for issue in issues:
        code = issue.split(":", 1)[0]
        log_fetch("focus_pool_audit", code, "failed", issue)
    if issues:
        print("\n=== 自检仍发现以下待补数据 ===")
        for issue in issues:
            print(f"- {issue}")
    else:
        log_fetch("focus_pool_audit", None, "success", f"{len(codes)} 只重点股票数据完整")
        print(f"\n自检通过：{len(codes)} 只重点股票的近 {len(calendar)} 个交易日行情及核心数据完整")
    return issues


def print_coverage(codes: list[str]) -> None:
    placeholders = ",".join("?" * len(codes))
    with get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT b.code, b.name,
                   (SELECT MAX(trade_date) FROM daily_quote q WHERE q.code=b.code) AS quote_to,
                   (SELECT MAX(report_date) FROM financial_indicator f WHERE f.code=b.code) AS financial_to,
                   (SELECT MAX(publish_time) FROM stock_news n WHERE n.code=b.code) AS news_to,
                   COALESCE(
                       (SELECT MAX(trade_date) FROM capital_flow c WHERE c.code=b.code),
                       (SELECT MAX(trade_date) FROM capital_flow_summary c WHERE c.code=b.code)
                   ) AS flow_to,
                   (SELECT MAX(trade_date) FROM market_snapshot m WHERE m.code=b.code) AS valuation_to
            FROM stock_basic b WHERE b.code IN ({placeholders}) ORDER BY b.code
            """,
            codes,
        ).fetchall()
    print("\n=== 更新后覆盖情况 ===")
    for row in rows:
        print(
            f"{row['code']} {row['name'] or '-'} | 行情={row['quote_to'] or '-'} | "
            f"财务={row['financial_to'] or '-'} | 新闻={row['news_to'] or '-'} | "
            f"资金流={row['flow_to'] or '-'} | 估值={row['valuation_to'] or '-'}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="更新 config/focus_pool.json 中的重点研究股票")
    parser.add_argument("--codes", help="逗号分隔代码；提供时不读取 config/focus_pool.json")
    parser.add_argument("--start", help="日线起始日 YYYYMMDD；默认智能增量回补")
    parser.add_argument("--end", help="日线结束日 YYYYMMDD；默认今天")
    parser.add_argument("--financial-only", action="store_true", help="只刷新财务指标")
    parser.add_argument("--skip-financial", action="store_true")
    parser.add_argument("--skip-news", action="store_true")
    parser.add_argument("--skip-enrich", action="store_true", help="跳过腾讯估值/换手率、资金流和板块")
    parser.add_argument("--skip-flow", action="store_true", help="跳过东财资金流")
    parser.add_argument("--skip-boards", action="store_true", help="跳过东财板块/概念")
    parser.add_argument("--audit-days", type=int, default=250, help="自检近 N 个交易日，默认 250")
    args = parser.parse_args()

    codes = args.codes.split(",") if args.codes else load_codes()
    codes = [code.strip() for code in codes if code.strip()]
    if not codes:
        raise SystemExit("没有可更新的股票代码")

    init_db()
    today = datetime.now().date()
    if args.financial_only:
        print(f"=== 财务指标：{len(codes)} 只 ===")
        run_financial(codes, sleep_sec=0.8)
        print_coverage(codes)
        audit_pool(codes, args.audit_days)
        return

    start = args.start or daily_start(codes, today, args.audit_days)
    end = args.end or today.strftime("%Y%m%d")
    print(f"=== 日线行情：{len(codes)} 只，{start} ~ {end} ===")
    run_daily(codes, start, end, sleep_sec=0.4)
    if not args.skip_financial:
        print("\n=== 财务指标：只写入已公开的报告期 ===")
        run_financial(codes, sleep_sec=0.8)
    if not args.skip_news:
        print("\n=== 个股新闻 ===")
        run_news(codes, sleep_sec=0.8)
    if not args.skip_enrich:
        print("\n=== 腾讯行情：市值/PE/PB/换手率 ===")
        try:
            enrich_basic_and_quote(codes)
        except Exception as exc:
            # 允许后续资金流/板块分别走各自的备用和日志逻辑，避免单一报价源中断整次更新。
            print(f"腾讯行情增强失败: {exc}")
        if not args.skip_flow:
            print("\n=== 资金流：东财串行限流，失败自动转新浪备用 ===")
            fetch_capital_flow(codes)
        if not args.skip_boards:
            print("\n=== 板块与概念：东财串行限流 ===")
            fetch_boards(codes)
    print_coverage(codes)
    audit_pool(codes, args.audit_days)


if __name__ == "__main__":
    main()
