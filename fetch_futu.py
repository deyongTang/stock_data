#!/usr/bin/env python3
"""富途牛牛 OpenAPI（AppKey + Ed25519/RSA-SHA256）连通性检查与只读探针 CLI。

用法：
    # 1. 检查权限、额度与分市场授权
    python3 fetch_futu.py --check

    # 2. 探测快照 + 资金流 + 筹码分布 + 沪深港通 + 一致预期（单接口失败不中断）
    python3 fetch_futu.py --probe 688825,601225,688981,HK.00981,US.MU
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_SRC_DIR = Path(__file__).resolve().parent / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from astock.sources.futu import (
    FutuAuthError,
    FutuClient,
    FutuError,
    to_futu_symbol,
)


def _preview(data, limit: int = 220) -> str:
    if data is None:
        return "null"
    if isinstance(data, list):
        summary = json.dumps(data[0], ensure_ascii=False) if data else "[]"
        text = f"list(len={len(data)}) sample={summary}"
    elif isinstance(data, dict):
        text = json.dumps(data, ensure_ascii=False)
    else:
        text = str(data)
    if len(text) > limit:
        return text[: limit - 3] + "..."
    return text


def _run_check(client: FutuClient) -> int:
    data = client.get_permissions()
    if not isinstance(data, dict):
        print(f"[check] OK | {_preview(data)}")
        return 0

    granted = data.get("open_api_granted")
    sub_quota = data.get("subscribe_quota", data.get("sub_quota", "—"))
    hist_quota = data.get("history_kline_quota", data.get("hist_kline_quota", "—"))
    print(f"[check] OK | algo={client.sign_algo} | open_api_granted={granted}")
    print(f"  quota: subscribe={sub_quota} | history_kline={hist_quota}")

    markets = data.get("markets") or data.get("market_permissions") or data.get("permissions") or {}
    if isinstance(markets, dict):
        for mkt in ("CN", "HK", "US"):
            if mkt in markets:
                print(f"  market[{mkt}]: {_preview(markets[mkt])}")
        for mkt, info in markets.items():
            if mkt not in ("CN", "HK", "US"):
                print(f"  market[{mkt}]: {_preview(info)}")
    elif isinstance(markets, list):
        for entry in markets:
            print(f"  market: {_preview(entry)}")
    else:
        print(f"  raw: {_preview(data)}")
    return 0


def _run_probe(client: FutuClient, raw_codes: str) -> int:
    symbols = [to_futu_symbol(c) for c in raw_codes.split(",") if c.strip()]
    if not symbols:
        raise ValueError("--probe 未提供有效标的列表")

    print(f"[probe] symbols={','.join(symbols)} | algo={client.sign_algo}")

    try:
        snap = client.get_snapshot(symbols)
        print(f"  [snapshot] OK | {_preview(snap)}")
    except FutuError as exc:
        print(f"  [snapshot] ERR | {type(exc).__name__}(ret_code={exc.ret_code}): {exc}")

    probes = (
        ("capital_flow", lambda s: client.get_capital_flow_history(s, period_type="DAY", count=5)),
        ("chip_distribution", lambda s: client.get_chip_distribution(s, count=1, ktype=2)),
        ("stock_connect", lambda s: client.get_stock_connect_flow(s)),
        ("analyst_consensus", lambda s: client.get_analyst_consensus(s)),
    )
    for sym in symbols:
        print(f"--- {sym} ---")
        for label, fn in probes:
            try:
                res = fn(sym)
                print(f"  [{label}] OK | {_preview(res)}")
            except FutuError as exc:
                print(f"  [{label}] ERR | {type(exc).__name__}(ret_code={exc.ret_code}): {exc}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="富途牛牛 OpenAPI 连通性检查与只读探针")
    parser.add_argument("--env", type=Path, default=None, help="自定义 .env 路径（默认仓库根目录 .env）")
    parser.add_argument("--check", action="store_true", help="查询 OpenAPI 权限与额度")
    parser.add_argument("--probe", help="逗号分隔标的列表（如 688825,601225,688981,HK.00981,US.MU）")
    args = parser.parse_args(argv)

    if not args.check and not args.probe:
        parser.print_help()
        return 2

    try:
        client = FutuClient.from_env(env_path=args.env)
        if args.check:
            _run_check(client)
        if args.probe:
            _run_probe(client, args.probe)
        return 0
    except (FutuAuthError, FutuError, ValueError, OSError) as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
