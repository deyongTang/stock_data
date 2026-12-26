#!/usr/bin/env python3
"""管理员基础监控池管理工具（config/watch_pool.json）。

用法：
    python3 watchlist.py list
    python3 watchlist.py add 300750 600519 [--verify-online] [--sync]
    python3 watchlist.py remove 600580 [--sync]
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
_SRC_DIR = _ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from astock.delivery.prod_delivery import _parse_env_file
from astock.paper.engine import (
    PaperError,
    _normalize_code,
    default_paper_config_path,
    default_paper_ledger_path,
    default_paper_out_dir,
)
from astock.paper.profiles import (
    _make_default_fuyao_verifier,
    default_active_pool_path,
    sync_account_profiles,
)


def _atomic_write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _load_holding_counts(ledger_db: Path) -> dict[str, int]:
    if not ledger_db.is_file():
        return {}
    conn = sqlite3.connect(f"file:{ledger_db.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    try:
        rows = conn.execute(
            "SELECT code, COUNT(DISTINCT account_id) AS cnt FROM paper_position WHERE shares > 0 GROUP BY code"
        ).fetchall()
        return {str(r["code"]): int(r["cnt"]) for r in rows}
    except sqlite3.OperationalError:
        return {}
    finally:
        conn.close()


def _resolve_sync_dir(env_path: Path, sync_dir_arg: Path | None, no_sync: bool) -> Path | None:
    if no_sync:
        return None
    if sync_dir_arg is not None:
        return sync_dir_arg
    gd_raw = (os.environ.get("GDRIVE_SYNC_DIR") or "").strip()
    if not gd_raw:
        gd_raw = _parse_env_file(env_path).get("GDRIVE_SYNC_DIR", "").strip()
    return Path(gd_raw) if gd_raw else None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="基础监控池（config/watch_pool.json）管理工具")
    parser.add_argument("--pool", type=Path, default=_ROOT / "config" / "watch_pool.json")
    parser.add_argument("--active-pool", type=Path, default=default_active_pool_path())
    parser.add_argument("--paper-config", type=Path, default=default_paper_config_path())
    parser.add_argument("--ledger-db", type=Path, default=default_paper_ledger_path())
    parser.add_argument("--market-db", type=Path, default=_ROOT / "var" / "fuyao_prod.db")
    parser.add_argument("--out-dir", type=Path, default=default_paper_out_dir())
    parser.add_argument("--env", type=Path, default=_ROOT / ".env")
    parser.add_argument("--sync-dir", type=Path, default=None)
    parser.add_argument("--no-sync", action="store_true")

    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="查看基础池、动态合并池与模拟盘持仓占用")

    p_add = sub.add_parser("add", help="向基础池添加股票代码")
    p_add.add_argument("codes", nargs="+", help="6位 A 股代码列表")
    p_add.add_argument("--verify-online", action="store_true", help="调用扶摇 API 校验代码有效性")
    p_add.add_argument("--sync", action="store_true", help="变更后立即重算动态合并池")

    p_rm = sub.add_parser("remove", help="从基础池移除股票代码（若有持仓将提示转入清仓保护）")
    p_rm.add_argument("codes", nargs="+", help="6位 A 股代码列表")
    p_rm.add_argument("--sync", action="store_true", help="变更后立即重算动态合并池")

    args = parser.parse_args(argv)

    try:
        if not args.pool.is_file():
            raise PaperError(f"基础池配置不存在：{args.pool}")
        pool_data = json.loads(args.pool.read_text(encoding="utf-8"))
        base_codes = [_normalize_code(str(c)) for c in (pool_data.get("codes") or [])]
        holdings = _load_holding_counts(args.ledger_db)

        if args.cmd == "list":
            print(f"[base_pool] ({len(base_codes)}): {', '.join(base_codes)}")
            if args.active_pool.is_file():
                ap = json.loads(args.active_pool.read_text(encoding="utf-8"))
                print(f"[active_pool] ({len(ap.get('codes') or [])}): {', '.join(ap.get('codes') or [])}")
                if ap.get("holding_only_codes"):
                    print(f"[holding_only]: {', '.join(ap['holding_only_codes'])}")
            else:
                print("[active_pool]: 尚未生成（可执行 python3 paper_trade.py --sync-profiles）")
            if holdings:
                h_str = ", ".join(f"{c}({cnt}账户)" for c, cnt in sorted(holdings.items()))
                print(f"[holdings]: {h_str}")
            else:
                print("[holdings]: 当前无持仓")
            return 0

        if args.cmd == "add":
            verifier = _make_default_fuyao_verifier() if args.verify_online else None
            added: list[str] = []
            for raw_c in args.codes:
                code = _normalize_code(raw_c)
                if code in base_codes:
                    print(f"[skip] {code} 已在基础池中")
                    continue
                if verifier is not None:
                    hit = verifier(code)
                    if not hit:
                        print(f"[skip] {code} 未通过扶摇代码校验，未添加", file=sys.stderr)
                        continue
                    print(f"[verified] {code} {hit.get('name', '')}")
                base_codes.append(code)
                added.append(code)
            pool_data["codes"] = base_codes
            if added:
                _atomic_write_json(args.pool, pool_data)
                print(f"[add] 已添加 {len(added)} 只：{', '.join(added)}（基础池共 {len(base_codes)} 只）")
            if args.sync:
                eff_sync = _resolve_sync_dir(args.env, args.sync_dir, args.no_sync)
                sync_account_profiles(
                    config_path=args.paper_config,
                    ledger_db_path=args.ledger_db,
                    out_dir=args.out_dir,
                    market_db_path=args.market_db,
                    sync_dir=eff_sync,
                    active_pool_path=args.active_pool,
                    verify_online=args.verify_online,
                )
                print(f"[sync] 已更新 {args.active_pool}")
            return 0

        if args.cmd == "remove":
            removed: list[str] = []
            for raw_c in args.codes:
                code = _normalize_code(raw_c)
                if code not in base_codes:
                    print(f"[skip] {code} 不在基础池中")
                    continue
                base_codes.remove(code)
                removed.append(code)
                if holdings.get(code, 0) > 0:
                    print(
                        f"[warning] {code} 仍有 {holdings[code]} 个模拟盘账户持仓；已从基础池移除，"
                        "将转入 holding_only 清仓保护状态继续拉取行情，请勿硬删历史行情！"
                    )
            if not base_codes:
                raise PaperError("基础池至少需保留 1 只股票，已取消保存")
            pool_data["codes"] = base_codes
            if removed:
                _atomic_write_json(args.pool, pool_data)
                print(f"[remove] 已移除 {len(removed)} 只：{', '.join(removed)}（基础池共 {len(base_codes)} 只）")
            if args.sync:
                eff_sync = _resolve_sync_dir(args.env, args.sync_dir, args.no_sync)
                sync_account_profiles(
                    config_path=args.paper_config,
                    ledger_db_path=args.ledger_db,
                    out_dir=args.out_dir,
                    market_db_path=args.market_db,
                    sync_dir=eff_sync,
                    active_pool_path=args.active_pool,
                )
                print(f"[sync] 已更新 {args.active_pool}")
            return 0

        return 1
    except (PaperError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
