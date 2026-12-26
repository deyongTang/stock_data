#!/usr/bin/env python3
"""多账户 A 股客观模拟盘 CLI（独立于行情权威库 var/fuyao_prod.db）。

用法：
    # 1. 初始化账本与收件箱模板（仅锚定 start_date 净值，不执行撮合）
    python3 paper_trade.py --init

    # 2. 日常结算与导出（自动读取 .env 中 GDRIVE_SYNC_DIR 进行镜像，休市日配 --expected-date 跳过）
    python3 paper_trade.py --settle --expected-date 2026-12-26

    # 3. 演练模式（内存副本运算，绝不修改正式账本与云盘）
    python3 paper_trade.py --settle --dry-run

    # 4. 提交一份大模型指令文件进指定账户收件箱
    python3 paper_trade.py --submit --account deyong_daily --file path/to/20261225.md

    # 5. 查看全部启用账户与基准最新净值状态
    python3 paper_trade.py --status
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

_SRC_DIR = Path(__file__).resolve().parent / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from astock.delivery.prod_delivery import _parse_env_file
from astock.paper.engine import (
    PaperError,
    default_paper_config_path,
    default_paper_ledger_path,
    default_paper_out_dir,
    get_paper_status,
    run_paper_trading,
    submit_order_file,
)
from astock.paper.backup import backup_ledger_db, default_paper_backup_dir
from astock.paper.profiles import (
    default_active_pool_path,
    sync_account_profiles,
)


def _default_market_db_path() -> Path:
    return Path(__file__).resolve().parent / "var" / "fuyao_prod.db"


def main(argv=None) -> int:
    root = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="多账户 A 股客观模拟盘引擎（只读扶摇库，独立账本）")
    parser.add_argument("--config", type=Path, default=default_paper_config_path(), help="模拟盘配置文件")
    parser.add_argument("--market-db", type=Path, default=_default_market_db_path(), help="只读个股行情库路径")
    parser.add_argument("--etf-market-db", type=Path, default=root / "var" / "fuyao_etf.db", help="只读 ETF 行情库路径")
    parser.add_argument("--ledger-db", type=Path, default=default_paper_ledger_path(), help="独立模拟盘账本库路径")
    parser.add_argument("--out-dir", type=Path, default=default_paper_out_dir(), help="本地报表与收件箱根目录")
    parser.add_argument("--env", type=Path, default=root / ".env", help=".env 路径（用于读取 GDRIVE_SYNC_DIR）")
    parser.add_argument("--sync-dir", type=Path, default=None, help="显式指定 Google Drive 同步根目录")
    parser.add_argument("--no-sync", action="store_true", help="禁用 Google Drive 目录扫描与镜像")
    parser.add_argument("--init", action="store_true", help="初始化账户锚点与收件箱模板")
    parser.add_argument("--settle", action="store_true", help="扫描收件箱、按交易日撮合结算并导出报表")
    parser.add_argument("--sync-profiles", action="store_true", help="同步各账户 my_profile.txt 并生成动态并集池与 watchlist.md")
    parser.add_argument("--verify-online", action="store_true", help="配合 --sync-profiles 调用扶摇 API 校验新自选股代码")
    parser.add_argument("--active-pool", type=Path, default=default_active_pool_path(), help="动态合并监控池输出/读取路径")
    parser.add_argument("--status", action="store_true", help="查看最新账户与基准状态")
    parser.add_argument("--submit", action="store_true", help="提交一份指令文件至指定账户收件箱")
    parser.add_argument("--account", help="配合 --submit 指定目标账户 ID")
    parser.add_argument("--file", type=Path, help="配合 --submit 指定挂单文件路径")
    parser.add_argument("--expected-date", help="期望最新交易日 YYYY-MM-DD（休市日不匹配则退出码 0 跳过）")
    parser.add_argument("--as-of", help="截止结算交易日 YYYY-MM-DD（可选）")
    parser.add_argument("--dry-run", action="store_true", help="演练模式（内存副本结算，不写正式账本/云盘）")
    parser.add_argument("--ignore-cutoff", action="store_true", help="管理员紧急补录：显式绕过盘前截单门禁")
    parser.add_argument("--backup", action="store_true", help="对独立模拟盘账本执行 gzip 在线热备并滚动清理")
    parser.add_argument("--backup-dir", type=Path, default=None, help="账本备份目录（严禁位于 Google Drive 共享目录下）")
    parser.add_argument("--keep-days", type=int, default=14, help="账本滚动备份保留份数（默认 14）")
    args = parser.parse_args(argv)

    try:
        eff_sync_dir: Path | None = None
        if not args.no_sync:
            if args.sync_dir is not None:
                eff_sync_dir = args.sync_dir
            else:
                gd_raw = (os.environ.get("GDRIVE_SYNC_DIR") or "").strip()
                if not gd_raw:
                    gd_raw = _parse_env_file(args.env).get("GDRIVE_SYNC_DIR", "").strip()
                if gd_raw:
                    eff_sync_dir = Path(gd_raw)

        if args.status:
            st = get_paper_status(config_path=args.config, ledger_db_path=args.ledger_db)
            if not st["initialized"]:
                print("模拟盘账本尚未初始化，请先运行 python3 paper_trade.py --init")
                return 0
            for a in st["accounts"]:
                print(
                    f"[account] {a['display_name']}({a['account_id']}) | date={a['latest_date'] or '—'} | "
                    f"equity=¥{a['total_equity']:,.2f} | nav={a['nav']:.4f} | "
                    f"cum={a['cum_return_pct']:+.2f}% | mdd={a['max_drawdown_pct']:.2f}% | "
                    f"pending={a['pending_batches']} | inbox_err={a['inbox_errors']}"
                )
            for b in st["benchmarks"]:
                print(
                    f"[bench] {b['display_name']}({b['benchmark_id']}) | date={b['trade_date']} | "
                    f"nav={b['nav']:.4f} | cum={b['cum_return_pct']:+.2f}% | mdd={b['max_drawdown_pct']:.2f}%"
                )
            return 0

        if args.submit:
            if not args.account or not args.file:
                print("error: --submit 必须同时指定 --account 与 --file", file=sys.stderr)
                return 2
            res = submit_order_file(
                config_path=args.config,
                account_id=args.account.strip(),
                order_file=args.file,
                out_dir=args.out_dir,
                sync_dir=eff_sync_dir,
            )
            print(
                f"[submit] account={res['account_id']} | as_of={res['as_of']} | "
                f"decisions={res['decisions']} | files={', '.join(res['written'])}"
            )
            return 0

        if args.backup:
            b_dir = args.backup_dir
            if b_dir is None:
                raw_bd = (os.environ.get("PAPER_BACKUP_DIR") or "").strip()
                if not raw_bd:
                    raw_bd = _parse_env_file(args.env).get("PAPER_BACKUP_DIR", "").strip()
                b_dir = Path(raw_bd) if raw_bd else default_paper_backup_dir()
            # 校验安全围栏时总是检查 GDRIVE_SYNC_DIR（即便传了 --no-sync 也不允许误备进云盘共享目录）
            gd_check = eff_sync_dir
            if gd_check is None:
                raw_gd = (os.environ.get("GDRIVE_SYNC_DIR") or "").strip()
                if not raw_gd:
                    raw_gd = _parse_env_file(args.env).get("GDRIVE_SYNC_DIR", "").strip()
                gd_check = Path(raw_gd) if raw_gd else None
            bk_res = backup_ledger_db(
                args.ledger_db,
                backup_dir=b_dir,
                keep_days=args.keep_days,
                sync_dir=gd_check,
                target_date=args.as_of,
            )
            print(
                f"[backup=ok] {bk_res['backup_path']} | raw={bk_res['raw_bytes']}B "
                f"gz={bk_res['gz_bytes']}B | kept={bk_res['kept']} pruned={len(bk_res['pruned'])}"
            )
            if not args.settle and not args.init and not args.sync_profiles:
                return 0

        if args.sync_profiles:
            prof_res = sync_account_profiles(
                config_path=args.config,
                ledger_db_path=args.ledger_db,
                out_dir=args.out_dir,
                market_db_path=args.market_db,
                etf_market_db_path=args.etf_market_db,
                sync_dir=eff_sync_dir,
                active_pool_path=args.active_pool,
                verify_online=args.verify_online,
            )
            print(
                f"[profiles=ok] base={len(prof_res['base_codes'])} merged={len(prof_res['merged_codes'])} "
                f"holding_only={len(prof_res['holding_only_codes'])} active_pool={prof_res['active_pool_path']}"
            )
            for aid, info in prof_res["account_profiles"].items():
                if info["warnings"]:
                    for w in info["warnings"]:
                        print(f"  [warn] {aid}: {w}")
            if not args.settle and not args.init:
                return 0

        # 默认执行 --settle（若仅指定 --init 则 init_only=True）
        init_only = bool(args.init and not args.settle)
        eff_active_pool = args.active_pool if (args.active_pool and args.active_pool.is_file()) else None
        res = run_paper_trading(
            config_path=args.config,
            market_db_path=args.market_db,
            ledger_db_path=args.ledger_db,
            out_dir=args.out_dir,
            sync_dir=eff_sync_dir,
            active_pool_path=eff_active_pool,
            etf_market_db_path=args.etf_market_db,
            as_of=args.as_of,
            expected_date=args.expected_date,
            init_only=init_only,
            dry_run=args.dry_run,
            export_reports=not args.dry_run,
            ignore_cutoff=args.ignore_cutoff,
        )
        if res["status"] == "skipped_non_trading_day":
            print(
                f"[skip] 行情最新交易日({res['latest_market_date']})非目标日期({res['expected_date']})，跳过模拟盘结算"
            )
            return 0

        print(
            f"[paper={res['status']}] target={res['target_date']} | "
            f"settled_dates={res['settled_dates'] or '无新增'}"
        )
        for aid, info in res["accounts"].items():
            ib = info.get("inbox") or {}
            print(
                f"  - {aid}: settled_days={info['settled_days']} trades={info['trades']} "
                f"inbox(new={ib.get('ingested', 0)}, upd={ib.get('updated', 0)}, "
                f"err={ib.get('errors', 0)}, late={ib.get('rejected_late', 0)}, ign={ib.get('ignored_settled', 0)})"
            )
        if res.get("export") and res["export"].get("sync_dir"):
            print(f"[paper-sync] 已镜像至 {res['export']['sync_dir']}/paper_trading（prompts={len(res['export']['prompts_synced'])}）")
        return 0

    except (PaperError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
