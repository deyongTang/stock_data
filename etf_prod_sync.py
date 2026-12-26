#!/usr/bin/env python3
"""C 线中长线跨资产 ETF 生产级同步、门禁校验与 Google Drive 冷热归档发布入口。

用法：
    python3 etf_prod_sync.py --pool config/etf_pool.json --db var/fuyao_etf.db --out-dir reports/etf --skip-non-trading-day --sync-drive
    python3 etf_prod_sync.py --validate-only
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
_SRC_DIR = _ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from astock.delivery.prod_delivery import (
    DeliveryError,
    _parse_env_file,
    load_verified_latest_release,
    sync_etf_release_to_gdrive_dir,
)
from astock.sources.fuyao import (
    FuyaoApiError,
    FuyaoAuthError,
    FuyaoClient,
    FuyaoDailyLimitError,
    FuyaoError,
    SHANGHAI_TZ,
    load_api_key,
    load_base_url,
)
from astock.sources.fuyao_etf import (
    EtfQualityGateError,
    default_etf_db_path,
    default_etf_pool_path,
    init_etf_db,
    load_etf_pool,
    publish_etf_brief,
    sync_and_publish_etf_staging,
)
from astock.sources.fuyao_prod import is_a_share_trading_day, latest_a_share_trading_day


def _resolve_drive_dir(env_path: Path, explicit: Path | None, no_drive: bool) -> Path | None:
    if no_drive:
        return None
    if explicit is not None:
        return explicit
    gd = (os.environ.get("GDRIVE_SYNC_DIR") or "").strip()
    if not gd:
        gd = _parse_env_file(env_path).get("GDRIVE_SYNC_DIR", "").strip()
    return Path(gd) if gd else None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="C 线跨资产 ETF 生产级同步与底稿发布（同花顺扶摇 /api/fund/*）")
    parser.add_argument("--pool", type=Path, default=default_etf_pool_path(), help="ETF 监控池配置文件")
    parser.add_argument("--db", type=Path, default=default_etf_db_path(), help="独立 ETF 生产库路径")
    parser.add_argument("--out-dir", type=Path, default=_ROOT / "reports" / "etf", help="ETF 报告输出目录")
    parser.add_argument("--env", type=Path, default=_ROOT / ".env", help=".env 路径")
    parser.add_argument("--days", type=int, default=400, help="历史日线回溯自然日（默认 400）")
    parser.add_argument("--as-of", help="显式指定交易日 YYYY-MM-DD")
    parser.add_argument("--skip-non-trading-day", action="store_true", help="非 A 股交易日直接退出 0 跳过")
    parser.add_argument("--validate-only", action="store_true", help="仅离线门禁校验并重导出底稿（不联网）")
    parser.add_argument("--sync-drive", action="store_true", help="同步至 Google Drive（默认开启除非传 --no-drive）")
    parser.add_argument("--no-drive", action="store_true", help="跳过 Google Drive 同步")
    parser.add_argument("--sync-dir", type=Path, default=None, help="显式指定 Google Drive 目录")
    args = parser.parse_args(argv)

    try:
        pool = load_etf_pool(args.pool)
        codes = pool["codes"]

        if args.validate_only:
            conn = init_etf_db(args.db)
            try:
                pub = publish_etf_brief(
                    conn, codes, args.out_dir,
                    expected_trade_date=args.as_of,
                    as_of=args.as_of,
                )
            finally:
                conn.close()
            print(f"[etf=PASS] 交易日 {pub['as_of']} | SHA-256={pub['md_sha256'][:12]} | {pub['md_path']}")
        else:
            api_key = load_api_key()
            base_url = load_base_url()
            client = FuyaoClient(api_key=api_key, base_url=base_url)

            if args.as_of:
                expected_td = args.as_of
            else:
                now_sh = datetime.now(SHANGHAI_TZ)
                today = now_sh.date()
                is_td = is_a_share_trading_day(client, today)
                if not is_td and args.skip_non_trading_day:
                    print(f"[skip] {today.isoformat()} 非 A 股交易日，跳过本次 ETF 同步")
                    return 0
                if is_td and now_sh.hour >= 15:
                    expected_td = today.isoformat()
                else:
                    expected_td = latest_a_share_trading_day(client, today - timedelta(days=1))

            pub = sync_and_publish_etf_staging(
                client=client,
                pool_path=args.pool,
                db_path=args.db,
                out_dir=args.out_dir,
                days=args.days,
                expected_trade_date=expected_td,
            )
            st = pub.get("sync_stats") or {}
            print(
                f"[etf=PASS] 交易日 {pub['as_of']} | 档案={st.get('basic', 0)} 日线={st.get('quotes', 0)} "
                f"净值={st.get('nav', 0)} 指标={st.get('indicators', 0)} 重仓={st.get('holdings', 0)} 分红={st.get('dividends', 0)} | "
                f"SHA-256={pub['md_sha256'][:12]}"
            )

        if args.sync_drive or (not args.no_drive and not args.validate_only):
            gd_dir = _resolve_drive_dir(args.env, args.sync_dir, args.no_drive)
            if gd_dir is not None:
                rel = load_verified_latest_release(args.out_dir)
                gd_res = sync_etf_release_to_gdrive_dir(rel, gd_dir)
                print(f"[etf-drive={gd_res['status']}] latest={gd_res['latest_path']} dated={gd_res['dated_path']}")
        return 0

    except (EtfQualityGateError, DeliveryError, FuyaoDailyLimitError, FuyaoAuthError, FuyaoApiError, FuyaoError, ValueError, FileNotFoundError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
