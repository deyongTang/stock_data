#!/usr/bin/env python3
"""多账户模拟盘确定性周/月复盘与 T+5 事后归因报告生成 CLI。

用法：
    python3 paper_review.py
    python3 paper_review.py --friday-only
    python3 paper_review.py --monthly --as-of 2026-12-25
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
_SRC_DIR = _ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from astock.delivery.prod_delivery import _parse_env_file
from astock.paper.engine import (
    PaperError,
    default_paper_config_path,
    default_paper_ledger_path,
    default_paper_out_dir,
)
from astock.paper.reviewer import generate_review_report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="多账户模拟盘确定性复盘与 T+5 事后归因引擎")
    parser.add_argument("--config", type=Path, default=default_paper_config_path())
    parser.add_argument("--ledger-db", type=Path, default=default_paper_ledger_path())
    parser.add_argument("--market-db", type=Path, default=_ROOT / "var" / "fuyao_prod.db")
    parser.add_argument("--etf-market-db", type=Path, default=_ROOT / "var" / "fuyao_etf.db")
    parser.add_argument("--out-dir", type=Path, default=default_paper_out_dir())
    parser.add_argument("--env", type=Path, default=_ROOT / ".env")
    parser.add_argument("--sync-dir", type=Path, default=None)
    parser.add_argument("--no-sync", action="store_true")
    parser.add_argument("--as-of", help="复盘截止交易日 YYYY-MM-DD")
    parser.add_argument("--window-days", type=int, default=5, help="统计窗口交易日数（默认 5）")
    parser.add_argument("--monthly", action="store_true", help="月度复盘模式（等效 --window-days 20）")
    parser.add_argument("--friday-only", action="store_true", help="仅周五/本周最后交易日执行，否则退出码 0 跳过")
    args = parser.parse_args(argv)

    try:
        eff_sync: Path | None = None
        if not args.no_sync:
            if args.sync_dir is not None:
                eff_sync = args.sync_dir
            else:
                gd_raw = (os.environ.get("GDRIVE_SYNC_DIR") or "").strip()
                if not gd_raw:
                    gd_raw = _parse_env_file(args.env).get("GDRIVE_SYNC_DIR", "").strip()
                if gd_raw:
                    eff_sync = Path(gd_raw)

        win = 20 if args.monthly else max(1, int(args.window_days))
        res = generate_review_report(
            config_path=args.config,
            ledger_db_path=args.ledger_db,
            market_db_path=args.market_db,
            etf_market_db_path=args.etf_market_db,
            out_dir=args.out_dir,
            sync_dir=eff_sync,
            as_of=args.as_of,
            window_days=win,
            friday_only=args.friday_only,
        )
        if res["status"] == "skipped_not_friday":
            print(f"[skip] {res['as_of']} 非周五或本周最后交易日，跳过定时周复盘")
            return 0
        print(
            f"[review=ok] as_of={res['as_of']} window={res['window_days']}d "
            f"events={res['events_evaluated']} path={res['local_path']}"
        )
        if res.get("sync_path"):
            print(f"[review-sync] {res['sync_path']}")
        return 0
    except (PaperError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
