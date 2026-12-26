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
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

_SRC_DIR = Path(__file__).resolve().parent / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from astock.sources.fuyao import (
    FuyaoApiError,
    FuyaoAuthError,
    FuyaoClient,
    FuyaoDailyLimitError,
    FuyaoError,
    SHANGHAI_TZ,
    _normalize_date,
    from_thscode,
    load_api_key,
    load_base_url,
)
from astock.sources.fuyao_prod import (
    DEFAULT_BENCHMARKS,
    QualityGateError,
    default_prod_db_path,
    init_prod_db,
    is_a_share_trading_day,
    latest_a_share_trading_day,
    publish_prod_brief,
    record_sync_failure,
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
        if "benchmarks" in data and data.get("benchmarks") is not None:
            raw_b = data.get("benchmarks")
            if isinstance(raw_b, list):
                benchmarks = [
                    (str(item["thscode"]).strip(), str(item.get("name") or item["thscode"]).strip())
                    for item in raw_b
                    if isinstance(item, dict) and item.get("thscode")
                ]
            else:
                benchmarks = []
            if not benchmarks:
                raise ValueError("监控池配置 benchmarks 无有效指数项")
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
    parser.add_argument("--out-dir", type=Path, default=None, help="原子发布目录（默认 reports/prod；传 --codes 时默认隔离至 reports/adhoc）")
    parser.add_argument("--as-of", default=None, help="指定目标/截止交易日 YYYY-MM-DD（在线覆盖目标日，离线按该日复验）")
    parser.add_argument("--check", action="store_true", help="仅检查 API 连通性，不接触数据库")
    parser.add_argument("--validate-only", action="store_true", help="仅运行质量门禁与发布，不调用 API")
    parser.add_argument("--skip-non-trading-day", action="store_true", help="非 A 股交易日跳过同步与发布（退出码 0）")
    parser.add_argument("--skip-futu", action="store_true", help="跳过富途 OpenAPI 增量补充同步")
    parser.add_argument("--no-futu", action="store_true", help="禁用富途同步及缓存读取，强制输出纯扶摇 v2 底稿")
    parser.add_argument("--allow-partial-latest", action="store_true", help="显式允许 --codes 子集覆盖正式目录 latest.json")
    args = parser.parse_args(argv)

    try:
        if args.check:
            api_key = load_api_key()
            base_url = load_base_url()
            res = FuyaoClient(api_key, base_url=base_url).preflight()
            items = res.get("item") if isinstance(res, dict) else None
            if items is None and isinstance(res, dict):
                items = res.get("items")
            if not isinstance(items, list) or not items:
                print("error: 扶摇 API 连通性校验失败：preflight 返回缺少有效 item 列表", file=sys.stderr)
                return 1
            sample = items[0].get("thscode") if isinstance(items[0], dict) else "ok"
            print(f"扶摇 API 连通性校验成功（base_url={base_url}, sample={sample}）")
            return 0

        if args.out_dir is not None:
            out_dir = args.out_dir
        elif args.codes and args.codes.strip():
            out_dir = root / "reports" / "adhoc"
            print(f"[adhoc] 检测到 --codes 覆盖监控池，输出已自动隔离至 {out_dir}")
        else:
            out_dir = root / "reports" / "prod"

        prod_dir_default = (root / "reports" / "prod").resolve()
        has_codes_override = bool(args.codes and args.codes.strip())
        update_latest = (not has_codes_override) or bool(args.allow_partial_latest) or (out_dir.resolve() != prod_dir_default)

        as_of_arg: str | None = _normalize_date(args.as_of).isoformat() if args.as_of else None
        expected_trade_date: str | None = None
        started_at = datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
        t0 = time.monotonic()

        codes, benchmarks, ah_pairs, overseas_peers = _load_watch_pool_full(args.codes, args.pool)
        conn = init_prod_db(args.db)
        try:
            if not args.validate_only:
                api_key = load_api_key()
                base_url = load_base_url()
                client = FuyaoClient(api_key, base_url=base_url)

                now_sh = datetime.now(SHANGHAI_TZ)
                today = now_sh.date()
                is_trading: bool | None = None
                if as_of_arg:
                    expected_trade_date = as_of_arg
                else:
                    is_trading = is_a_share_trading_day(client, today)
                    if not is_trading and args.skip_non_trading_day:
                        print(f"[skip] {today.isoformat()} 非 A 股交易日，跳过本次定时同步")
                        return 0
                    if is_trading and now_sh.hour >= 15:
                        expected_trade_date = today.isoformat()
                    else:
                        expected_trade_date = latest_a_share_trading_day(client, today - timedelta(days=1))

                end_date = _normalize_date(as_of_arg) if as_of_arg else today
                start_iso = (end_date - timedelta(days=max(30, int(args.days)))).isoformat()
                end_iso = end_date.isoformat()

                # 在线同步全部写入独立暂存库；全部步骤与本轮覆盖校验通过后才原子回写主库，杜绝半截批次污染
                use_staging = str(args.db) != ":memory:"
                staging_path: Path | None = None
                work_conn = conn
                if use_staging:
                    staging_path = args.db.with_name(f".{args.db.name}.staging.{os.getpid()}.db")
                    for p in (staging_path, staging_path.with_name(staging_path.name + "-wal"), staging_path.with_name(staging_path.name + "-shm")):
                        if p.exists():
                            p.unlink()
                    work_conn = sqlite3.connect(staging_path)
                    work_conn.row_factory = sqlite3.Row
                    work_conn.execute("PRAGMA foreign_keys=ON")
                    conn.backup(work_conn)

                try:
                    with work_conn:
                        b_stats = sync_prod_basic_and_boards(work_conn, client, codes)
                    print(
                        f"[basic+boards] 同步 {b_stats['codes']} 只标的，{b_stats['boards']} 条板块，"
                        f"发现 {len(b_stats['industry_indices'])} 个行业指数"
                    )
                    with work_conn:
                        q_stats = sync_prod_daily_quotes(work_conn, client, codes, start_iso, end_iso)
                    print(f"[quotes] 写入 {q_stats['rows']} 条统一前复权日线")

                    all_indices = list(benchmarks) + list(b_stats["industry_indices"])
                    with work_conn:
                        i_stats = sync_prod_index_quotes(work_conn, client, all_indices, start_iso, end_iso)
                    print(
                        f"[indices] 写入 {i_stats['rows']} 条指数日线（覆盖 {i_stats['indices']} 个指数"
                        f"{'，跳过 ' + ','.join(i_stats['skipped']) if i_stats['skipped'] else ''}）"
                    )

                    allow_non_trading_align = (not as_of_arg) and (is_trading is False)
                    with work_conn:
                        v_stats = sync_prod_valuations(
                            work_conn,
                            client,
                            codes,
                            expected_trade_date=expected_trade_date,
                            allow_non_trading_snap_align=allow_non_trading_align,
                        )
                    print(f"[valuations] 写入 {v_stats['rows']} 条 5 维估值快照（{v_stats.get('trade_date')}）")

                    with work_conn:
                        ca_stats = sync_prod_corporate_actions(work_conn, client, codes)
                    print(
                        f"[corp_actions] 写入 {ca_stats['rows']} 条除权除息/分红记录"
                        f"{'（跳过 ' + ','.join(ca_stats['skipped']) + '）' if ca_stats['skipped'] else ''}"
                    )

                    with work_conn:
                        f_stats = sync_prod_financials(work_conn, client, codes, limit=args.fin_limit)
                    print(f"[financials] 写入 {f_stats['rows']} 期三大财报+指标（指标缺期 {f_stats['indicator_errors']}）")

                    with work_conn:
                        n_stats = sync_prod_notices(work_conn, client, codes)
                    print(f"[notices] 保存 {n_stats['notices']} 条官方公告（新增结构化解读 {n_stats['interpreted']} 条）")

                    if as_of_arg:
                        latest_q_row = work_conn.execute(
                            "SELECT MAX(trade_date) FROM fuyao_daily_quote WHERE trade_date <= ?",
                            (as_of_arg,),
                        ).fetchone()
                    else:
                        latest_q_row = work_conn.execute("SELECT MAX(trade_date) FROM fuyao_daily_quote").fetchone()
                    latest_q_date = latest_q_row[0] if (latest_q_row and latest_q_row[0]) else None

                    with work_conn:
                        ms_stats = sync_prod_market_sentiment(work_conn, client)
                    print(
                        f"[sentiment] 写入 {ms_stats['rows']} 条市场情绪温度计"
                        f"（{ms_stats.get('trade_date')}, 涨停 {ms_stats.get('limit_up_count')}, "
                        f"最高 {ms_stats.get('max_consecutive_board')} 板）"
                    )

                    with work_conn:
                        sig_stats = sync_prod_special_signals(work_conn, client, codes, latest_trade_date=latest_q_date)
                    print(
                        f"[signals] 异动 {sig_stats['anomalies']} 条 | "
                        f"热股排名 {sig_stats['hot_ranks']} 条 | "
                        f"龙虎榜机构 {sig_stats['dragon_tiger']} 条"
                    )

                    with work_conn:
                        news_stats = sync_prod_filtered_news(work_conn, client, codes)
                    print(
                        f"[news] 入库高相关资讯 {news_stats['saved']} 条"
                        f"（严格过滤泛市场噪音 {news_stats['filtered_out']} 条）"
                    )

                    # 强制核验本轮在线采集覆盖（支持多股池严格单股停牌隔离，绝不放过全员/基准断更）
                    missing_bench: list[str] = []
                    for b_code, _ in benchmarks:
                        b_ths = str(b_code).strip().upper()
                        if (i_stats.get("per_index_max_date") or {}).get(b_ths) != expected_trade_date:
                            missing_bench.append(f"benchmark:{b_ths}")

                    missing_fresh: list[str] = []
                    healthy_codes: list[str] = []
                    missing_stock_codes: list[str] = []
                    for c in codes:
                        p_code = from_thscode(c)
                        q_ok = (
                            (q_stats.get("per_code_rows") or {}).get(p_code, 0) > 0
                            and (q_stats.get("per_code_max_date") or {}).get(p_code) == expected_trade_date
                        )
                        v_ok = (v_stats.get("per_code_dates") or {}).get(p_code) == expected_trade_date
                        if q_ok and v_ok:
                            healthy_codes.append(p_code)
                        else:
                            if not q_ok:
                                missing_fresh.append(f"quote:{p_code}")
                            if not v_ok:
                                missing_fresh.append(f"valuation:{p_code}")
                            missing_stock_codes.append(p_code)

                    isolated_susp: list[str] = []
                    if missing_stock_codes and len(codes) >= 2 and not missing_bench and len(healthy_codes) >= 1:
                        all_have_history = True
                        for mc in missing_stock_codes:
                            h_row = work_conn.execute(
                                "SELECT COUNT(*) FROM fuyao_daily_quote WHERE code=?", (mc,)
                            ).fetchone()
                            if not h_row or int(h_row[0]) < 1:
                                all_have_history = False
                                break
                        if all_have_history:
                            isolated_susp = list(missing_stock_codes)
                            print(f"[suspended] 疑似停牌隔离（交由质量门禁复验）：{', '.join(isolated_susp)}")

                    if missing_bench or (missing_fresh and not isolated_susp):
                        all_miss = [*missing_fresh, *missing_bench]
                        raise FuyaoApiError(
                            f"本轮在线同步未采集到目标交易日 {expected_trade_date} 完整核心数据"
                            f"（{', '.join(all_miss)}），拒绝复用历史缓存"
                        )

                    if not args.skip_futu and not args.no_futu:
                        if as_of_arg:
                            latest_q_row = work_conn.execute(
                                "SELECT MAX(trade_date) FROM fuyao_daily_quote WHERE trade_date <= ?",
                                (as_of_arg,),
                            ).fetchone()
                        else:
                            latest_q_row = work_conn.execute("SELECT MAX(trade_date) FROM fuyao_daily_quote").fetchone()
                        latest_q_date = latest_q_row[0] if (latest_q_row and latest_q_row[0]) else None
                        try:
                            from astock.sources.futu import FutuClient
                            from astock.sources.futu_enrich import sync_futu_enrichment

                            futu_client = FutuClient.from_env()
                            with work_conn:
                                fu_stats = sync_futu_enrichment(
                                    work_conn,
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

                    if use_staging:
                        work_conn.backup(conn)
                finally:
                    if use_staging:
                        try:
                            work_conn.close()
                        except Exception:
                            pass
                        if staging_path is not None:
                            for p in (
                                staging_path,
                                staging_path.with_name(staging_path.name + "-wal"),
                                staging_path.with_name(staging_path.name + "-shm"),
                            ):
                                if p.exists():
                                    try:
                                        p.unlink()
                                    except OSError:
                                        pass

            duration_ms = max(0, int((time.monotonic() - t0) * 1000))
            pub = publish_prod_brief(
                conn,
                codes,
                benchmarks,
                out_dir,
                ah_pairs=ah_pairs,
                overseas_peers=overseas_peers,
                expected_trade_date=expected_trade_date,
                as_of=as_of_arg,
                use_futu=(not args.no_futu),
                started_at=started_at,
                duration_ms=duration_ms,
                update_latest=update_latest,
                allow_latest_rollback=False,
            )
            print(
                f"[gate=PASS] 交易日 {pub['latest_trade_date']} | SHA-256={pub['brief_sha256'][:12]} | "
                f"已原子发布至 {pub['md_path']}"
                + ("" if pub.get("latest_updated", True) else "（未更新正式 latest.json）")
            )
            if pub["warnings"]:
                print(f"[warnings] {len(pub['warnings'])} 条提示：" + "；".join(pub["warnings"]))
            return 0
        except QualityGateError:
            # 门禁失败已由 publish_prod_brief 落盘 gate_failed，此处严禁二次写入 sync_error
            raise
        except FuyaoDailyLimitError as exc:
            try:
                record_sync_failure(
                    conn,
                    codes=codes,
                    status="daily_limited",
                    message=str(exc),
                    started_at=started_at,
                    duration_ms=max(0, int((time.monotonic() - t0) * 1000)),
                    expected_trade_date=expected_trade_date,
                )
            except Exception:
                pass
            raise
        except (FuyaoAuthError, FuyaoError, ValueError, OSError) as exc:
            try:
                status = "auth_error" if isinstance(exc, FuyaoAuthError) else "sync_error"
                record_sync_failure(
                    conn,
                    codes=codes,
                    status=status,
                    message=str(exc),
                    started_at=started_at,
                    duration_ms=max(0, int((time.monotonic() - t0) * 1000)),
                    expected_trade_date=expected_trade_date,
                )
            except Exception:
                pass
            raise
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
