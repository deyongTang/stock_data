#!/usr/bin/env python3
"""生产级同花顺扶摇单一权威源同步、强校验门禁与 Gemini 零噪音底稿发布入口。

用法：
    # 1. 仅校验 API Key 与连通性
    python3 fuyao_prod_sync.py --check

    # 2. 按 config/watch_pool.json 同步洁净库 var/fuyao_prod.db 并原子发布 reports/prod/stock_analysis_report_YYYYMMDD.{md,json}
    python3 fuyao_prod_sync.py

    # 3. 离线仅执行数据质量门禁与发布（不联网）
    python3 fuyao_prod_sync.py --validate-only
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

_SRC_DIR = Path(__file__).resolve().parent / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from astock.sources.fuyao import (
    FuyaoAuthError,
    FuyaoClient,
    FuyaoDailyLimitError,
    FuyaoError,
    SHANGHAI_TZ,
    load_api_key,
    load_base_url,
)
from astock.sources.futu import FutuClient
from astock.sources.futu_enrich import sync_futu_enrichment
from astock.sources.fuyao_prod import (
    DEFAULT_BENCHMARKS,
    QualityGateError,
    default_prod_db_path,
    init_prod_db,
    is_a_share_trading_day,
    publish_prod_brief,
    sync_prod_basic_and_boards,
    sync_prod_corporate_actions,
    sync_prod_daily_quotes,
    sync_prod_filtered_news,
    sync_prod_financials,
    sync_prod_index_quotes,
    sync_prod_market_sentiment,
    sync_prod_notices,
    sync_prod_special_signals,
    sync_prod_valuations,
)


def _load_watch_pool(
    codes_arg: str | None,
    pool_path: Path,
) -> tuple[list[str], list[tuple[str, str]]]:
    benchmarks = list(DEFAULT_BENCHMARKS)
    if pool_path.is_file():
        data = json.loads(pool_path.read_text(encoding="utf-8"))
        raw_b = data.get("benchmarks")
        if isinstance(raw_b, list) and raw_b:
            benchmarks = [
                (str(item["thscode"]).strip(), str(item.get("name") or item["thscode"]).strip())
                for item in raw_b
                if isinstance(item, dict) and item.get("thscode")
            ]
        pool_codes = [str(c).strip() for c in (data.get("codes") or []) if str(c).strip()]
    else:
        pool_codes = []

    if codes_arg and codes_arg.strip():
        codes = [c.strip() for c in codes_arg.split(",") if c.strip()]
    else:
        codes = pool_codes

    if not codes:
        raise ValueError(f"未指定监控股票，且 {pool_path} 无有效 codes")
    return codes, benchmarks


def _load_watch_pool_full(
    codes_arg: str | None,
    pool_path: Path,
) -> tuple[list[str], list[tuple[str, str]], dict[str, str], list[dict]]:
    codes, benchmarks = _load_watch_pool(codes_arg, pool_path)
    ah_pairs: dict[str, str] = {}
    overseas_peers: list[dict] = []
    if pool_path.is_file():
        data = json.loads(pool_path.read_text(encoding="utf-8"))
        raw_ah = data.get("ah_pairs")
        if isinstance(raw_ah, dict):
            ah_pairs = {
                str(k).strip(): str(v).strip()
                for k, v in raw_ah.items()
                if str(k).strip() and str(v).strip()
            }
        raw_peers = data.get("overseas_peers")
        if isinstance(raw_peers, list):
            overseas_peers = [
                {
                    "symbol": str(p["symbol"]).strip(),
                    "name": str(p.get("name") or p["symbol"]).strip(),
                    "role": str(p.get("role") or "").strip(),
                }
                for p in raw_peers
                if isinstance(p, dict) and p.get("symbol")
            ]
    return codes, benchmarks, ah_pairs, overseas_peers


def main(argv=None) -> int:
    root = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="同花顺扶摇生产级洁净同步与门禁发布")
    parser.add_argument("--pool", type=Path, default=root / "config" / "watch_pool.json", help="监控池配置路径")
    parser.add_argument("--codes", help="覆盖监控池，逗号分隔股票代码")
    parser.add_argument("--db", type=Path, default=default_prod_db_path(), help="洁净生产库路径")
    parser.add_argument("--days", type=int, default=400, help="历史日线同步窗口（自然日，默认 400）")
    parser.add_argument("--fin-limit", type=int, default=8, help="三表财务报告期数（默认 8）")
    parser.add_argument("--out-dir", type=Path, default=root / "reports" / "prod", help="原子发布目录")
    parser.add_argument("--check", action="store_true", help="仅检查 API 连通性，不接触数据库")
    parser.add_argument("--validate-only", action="store_true", help="仅运行质量门禁与发布，不调用 API")
    parser.add_argument("--skip-non-trading-day", action="store_true", help="非 A 股交易日跳过同步与发布（退出码 0）")
    parser.add_argument("--skip-futu", action="store_true", help="跳过富途 OpenAPI 增量补充同步")
    args = parser.parse_args(argv)

    try:
        if args.check:
            api_key = load_api_key()
            base_url = load_base_url()
            res = FuyaoClient(api_key, base_url=base_url).preflight()
            items = res.get("item") or res.get("items") or []
            sample = items[0].get("thscode") if items and isinstance(items[0], dict) else "ok"
            print(f"扶摇 API 连通性校验成功（base_url={base_url}, sample={sample}）")
            return 0

        codes, benchmarks, ah_pairs, overseas_peers = _load_watch_pool_full(args.codes, args.pool)
        conn = init_prod_db(args.db)
        try:
            if not args.validate_only:
                api_key = load_api_key()
                base_url = load_base_url()
                client = FuyaoClient(api_key, base_url=base_url)

                today = datetime.now(SHANGHAI_TZ).date()
                if args.skip_non_trading_day and not is_a_share_trading_day(client, today):
                    print(f"[skip] {today.isoformat()} 非 A 股交易日，跳过本次定时同步")
                    return 0

                start_iso = (today - timedelta(days=max(30, int(args.days)))).isoformat()
                end_iso = today.isoformat()

                with conn:
                    b_stats = sync_prod_basic_and_boards(conn, client, codes)
                    print(
                        f"[basic+boards] 同步 {b_stats['codes']} 只标的，{b_stats['boards']} 条板块，"
                        f"发现 {len(b_stats['industry_indices'])} 个行业指数"
                    )
                    q_stats = sync_prod_daily_quotes(conn, client, codes, start_iso, end_iso)
                    print(f"[quotes] 写入 {q_stats['rows']} 条统一前复权日线")

                    all_indices = list(benchmarks) + list(b_stats["industry_indices"])
                    i_stats = sync_prod_index_quotes(conn, client, all_indices, start_iso, end_iso)
                    print(
                        f"[indices] 写入 {i_stats['rows']} 条指数日线（覆盖 {i_stats['indices']} 个指数"
                        f"{'，跳过 ' + ','.join(i_stats['skipped']) if i_stats['skipped'] else ''}）"
                    )

                    v_stats = sync_prod_valuations(conn, client, codes)
                    print(f"[valuations] 写入 {v_stats['rows']} 条 5 维估值快照（{v_stats.get('trade_date')}）")

                    ca_stats = sync_prod_corporate_actions(conn, client, codes)
                    print(
                        f"[corp_actions] 写入 {ca_stats['rows']} 条除权除息/分红记录"
                        f"{'（跳过 ' + ','.join(ca_stats['skipped']) + '）' if ca_stats['skipped'] else ''}"
                    )

                    f_stats = sync_prod_financials(conn, client, codes, limit=args.fin_limit)
                    print(f"[financials] 写入 {f_stats['rows']} 期三大财报+指标（指标缺期 {f_stats['indicator_errors']}）")

                    n_stats = sync_prod_notices(conn, client, codes)
                    print(f"[notices] 保存 {n_stats['notices']} 条官方公告（新增结构化解读 {n_stats['interpreted']} 条）")

                    latest_q_row = conn.execute("SELECT MAX(trade_date) FROM fuyao_daily_quote").fetchone()
                    latest_q_date = latest_q_row[0] if (latest_q_row and latest_q_row[0]) else None

                    ms_stats = sync_prod_market_sentiment(conn, client)
                    print(
                        f"[sentiment] 写入 {ms_stats['rows']} 条市场情绪温度计"
                        f"（{ms_stats.get('trade_date')}, 涨停 {ms_stats.get('limit_up_count')}, "
                        f"最高 {ms_stats.get('max_consecutive_board')} 板）"
                    )

                    sig_stats = sync_prod_special_signals(conn, client, codes, latest_trade_date=latest_q_date)
                    print(
                        f"[signals] 异动 {sig_stats['anomalies']} 条 | "
                        f"热股排名 {sig_stats['hot_ranks']} 条 | "
                        f"龙虎榜机构 {sig_stats['dragon_tiger']} 条"
                    )

                    news_stats = sync_prod_filtered_news(conn, client, codes)
                    print(
                        f"[news] 入库高相关资讯 {news_stats['saved']} 条"
                        f"（严格过滤泛市场噪音 {news_stats['filtered_out']} 条）"
                    )

                if not args.skip_futu:
                    latest_q_row = conn.execute("SELECT MAX(trade_date) FROM fuyao_daily_quote").fetchone()
                    latest_q_date = latest_q_row[0] if (latest_q_row and latest_q_row[0]) else None
                    try:
                        futu_client = FutuClient.from_env()
                        with conn:
                            fu_stats = sync_futu_enrichment(
                                conn,
                                futu_client,
                                codes,
                                ah_pairs=ah_pairs,
                                overseas_peers=overseas_peers,
                                as_of=latest_q_date,
                            )
                        print(
                            f"[futu] 快照 {fu_stats['snapshots']} | 资金流 {fu_stats['capital_flows']} | "
                            f"筹码 {fu_stats['chips']} | 一致预期 {fu_stats['consensus']} | "
                            f"港股通 {fu_stats['stock_connect']} | 局部跳过 {len(fu_stats['errors'])}"
                        )
                        if fu_stats["errors"]:
                            print("[futu-warn] " + "；".join(fu_stats["errors"][:5]))
                    except Exception as exc:
                        print(f"[futu-warn] 富途增量同步不可用，已自动降级继续扶摇发布：{exc}", file=sys.stderr)

            pub = publish_prod_brief(
                conn,
                codes,
                benchmarks,
                args.out_dir,
                ah_pairs=ah_pairs,
                overseas_peers=overseas_peers,
            )
            print(
                f"[gate=PASS] 交易日 {pub['latest_trade_date']} | SHA-256={pub['brief_sha256'][:12]} | "
                f"已原子发布至 {pub['md_path']}"
            )
            if pub["warnings"]:
                print(f"[warnings] {len(pub['warnings'])} 条提示：" + "；".join(pub["warnings"]))
            return 0
        finally:
            conn.close()

    except QualityGateError as exc:
        print(f"GATE_FAILED: {exc}", file=sys.stderr)
        return 3
    except FuyaoDailyLimitError as exc:
        print(f"DAILY_LIMITED: {exc}", file=sys.stderr)
        return 2
    except (FuyaoAuthError, FuyaoError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
