"""C 线中长线跨资产 ETF 生产级数据同步、门禁校验与配置底稿生成模块（同花顺扶摇 /api/fund/*）。"""

from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import sqlite3
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Sequence

from .fuyao import (
    FuyaoApiError,
    FuyaoClient,
    SHANGHAI_TZ,
    _normalize_date,
    _to_float_or_none,
    chunked,
    date_to_ms,
    from_thscode,
    ms_to_date,
    to_thscode,
)


class EtfQualityGateError(RuntimeError):
    """ETF 生产质量门禁未通过异常（fail-closed）。"""


def _project_root() -> Path:
    return Path(__file__).resolve().parents[3]


def default_etf_schema_path() -> Path:
    return _project_root() / "schema_etf.sql"


def default_etf_db_path() -> Path:
    return _project_root() / "var" / "fuyao_etf.db"


def default_etf_pool_path() -> Path:
    return _project_root() / "config" / "etf_pool.json"


def _now_local() -> str:
    return datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _is_finite(val: Any) -> bool:
    if val is None or isinstance(val, bool):
        return False
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def _is_finite_pos(val: Any) -> bool:
    return _is_finite(val) and float(val) > 0.0


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


def init_etf_db(db_path: Path, schema_path: Path | None = None) -> sqlite3.Connection:
    schema_file = schema_path or default_etf_schema_path()
    if not schema_file.is_file():
        raise FileNotFoundError(f"ETF schema 文件不存在：{schema_file}")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(schema_file.read_text(encoding="utf-8"))
    return conn


def load_etf_pool(pool_path: Path | None = None) -> dict[str, Any]:
    path = pool_path or default_etf_pool_path()
    if not path.is_file():
        raise FileNotFoundError(f"ETF 监控池配置文件不存在：{path}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    etfs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw.get("etfs") or []:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "").strip()
        if not code and item.get("thscode"):
            code = from_thscode(str(item["thscode"]))
        if not code or code in seen:
            continue
        seen.add(code)
        ths = str(item.get("thscode") or to_thscode(code)).strip().upper()
        etfs.append({
            "code": code,
            "thscode": ths,
            "name": str(item.get("name") or code).strip(),
            "asset_class": str(item.get("asset_class") or "").strip(),
            "t_plus": int(item.get("t_plus", 1)),
            "limit_pct": float(item.get("limit_pct", 10.0)),
            "is_qdii": bool(item.get("is_qdii", False)),
        })
    if not etfs:
        raise ValueError(f"ETF 监控池配置 {path} 无有效 etfs 条目")
    weights = {
        str(k).strip(): float(v)
        for k, v in (raw.get("balanced_benchmark_weights") or {}).items()
        if str(k).strip()
    }
    return {
        "name": str(raw.get("name") or "C线中长线跨资产 ETF 配置池"),
        "purpose": str(raw.get("purpose") or ""),
        "etfs": etfs,
        "codes": [e["code"] for e in etfs],
        "balanced_benchmark_weights": weights,
    }


def _to_date_str(raw: Any) -> str | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        try:
            if raw > 1e11:
                return ms_to_date(int(raw))
            if raw > 1e8:
                return ms_to_date(int(raw * 1000))
        except (ValueError, OverflowError, OSError):
            return None
    s = str(raw).strip()
    if not s:
        return None
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s[:10]


def _extract_item_list(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        return []
    for k in ("item", "items", "list", "data"):
        val = data.get(k)
        if isinstance(val, list):
            return [x for x in val if isinstance(x, dict)]
    return []


def sync_etf_universe(
    conn: sqlite3.Connection,
    client: FuyaoClient,
    etfs: Sequence[dict[str, Any]],
    *,
    days: int = 400,
    end_date: str | date | None = None,
) -> dict[str, Any]:
    """从扶摇原生 /api/fund/* 端点全量同步 ETF 档案、历史日线、净值、指标、业绩与重仓。"""
    now = _now_local()
    end_d = end_date if isinstance(end_date, date) else (_normalize_date(end_date) if end_date else datetime.now(SHANGHAI_TZ).date())
    start_d = end_d - timedelta(days=max(90, int(days)))
    nav_start_d = end_d - timedelta(days=14)
    ind_start_d = end_d - timedelta(days=30)

    start_iso = start_d.isoformat()
    end_iso = end_d.isoformat()
    start_ms = date_to_ms(start_iso)
    end_ms = date_to_ms(end_iso, end_of_day=True)
    nav_start_ms = date_to_ms(nav_start_d.isoformat())
    ind_start_ms = date_to_ms(ind_start_d.isoformat())

    stats: dict[str, Any] = {
        "basic": 0,
        "quotes": 0,
        "nav": 0,
        "indicators": 0,
        "performance": 0,
        "holdings": 0,
        "dividends": 0,
        "per_code_max_date": {},
    }

    # 1. 基础档案 /api/fund/profile/detail
    with conn:
        for meta in etfs:
            code = meta["code"]
            ths = meta["thscode"]
            prof: dict[str, Any] = {}
            try:
                resp = client.get("/api/fund/profile/detail", params={"thscode": ths})
                if isinstance(resp, dict):
                    items = _extract_item_list(resp)
                    prof = items[0] if items else resp
            except FuyaoApiError as exc:
                if exc.code not in (3001, 3002, 3004):
                    raise
            name = str(prof.get("fund_name") or meta["name"] or code).strip()
            mgmt = str(prof.get("mgmt_name")).strip() if prof.get("mgmt_name") else None
            manager = str(prof.get("manager_name")).strip() if prof.get("manager_name") else None
            estab = _to_date_str(prof.get("estab_date"))
            scale = _to_float_or_none(prof.get("fund_scale"))
            unit_nav = _to_float_or_none(prof.get("unit_nav"))
            conn.execute(
                """
                INSERT INTO etf_basic (
                    code, thscode, name, asset_class, t_plus, limit_pct, is_qdii,
                    mgmt_name, manager_name, estab_date, fund_scale, unit_nav, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                    thscode=excluded.thscode,
                    name=excluded.name,
                    asset_class=excluded.asset_class,
                    t_plus=excluded.t_plus,
                    limit_pct=excluded.limit_pct,
                    is_qdii=excluded.is_qdii,
                    mgmt_name=COALESCE(excluded.mgmt_name, etf_basic.mgmt_name),
                    manager_name=COALESCE(excluded.manager_name, etf_basic.manager_name),
                    estab_date=COALESCE(excluded.estab_date, etf_basic.estab_date),
                    fund_scale=COALESCE(excluded.fund_scale, etf_basic.fund_scale),
                    unit_nav=COALESCE(excluded.unit_nav, etf_basic.unit_nav),
                    updated_at=excluded.updated_at
                """,
                (
                    code, ths, name, meta["asset_class"], int(meta["t_plus"]),
                    float(meta["limit_pct"]), 1 if meta["is_qdii"] else 0,
                    mgmt, manager, estab, scale, unit_nav, now,
                ),
            )
            stats["basic"] += 1

    # 2. 批量历史日线 /api/fund/market/historical-batch（每批最多 8 只）
    ths_list = [e["thscode"] for e in etfs]
    for batch in chunked(ths_list, 8):
        data = client.get(
            "/api/fund/market/historical-batch",
            params={"thscodes": ",".join(batch), "start": start_ms, "end": end_ms},
        )
        groups = _extract_item_list(data)
        with conn:
            for grp in groups:
                ths = str(grp.get("thscode") or "").strip().upper()
                if not ths:
                    continue
                code = from_thscode(ths)
                raw_bars = _extract_item_list(grp)
                if not raw_bars:
                    continue
                # 合并库内已有收盘价以准确计算相邻日涨跌
                by_date: dict[str, dict[str, Any]] = {}
                for row in conn.execute(
                    "SELECT trade_date, close FROM etf_daily_quote WHERE code=?", (code,)
                ).fetchall():
                    if _is_finite_pos(row["close"]):
                        by_date[str(row["trade_date"])] = {"close": float(row["close"]), "_existing": True}

                parsed_bars: list[dict[str, Any]] = []
                for b in raw_bars:
                    d_str = _to_date_str(b.get("date_ms") if b.get("date_ms") is not None else b.get("date"))
                    if not d_str:
                        continue
                    rec = {
                        "trade_date": d_str,
                        "open": _to_float_or_none(b.get("open_price")),
                        "high": _to_float_or_none(b.get("high_price")),
                        "low": _to_float_or_none(b.get("low_price")),
                        "close": _to_float_or_none(b.get("close_price")),
                        "volume": _to_float_or_none(b.get("volume")),
                        "turnover": _to_float_or_none(b.get("turnover")),
                    }
                    by_date[d_str] = rec
                    parsed_bars.append(rec)

                ordered_dates = sorted(by_date.keys())
                prev_close_map: dict[str, float | None] = {}
                last_c: float | None = None
                for d in ordered_dates:
                    prev_close_map[d] = last_c
                    c_val = by_date[d].get("close")
                    if _is_finite_pos(c_val):
                        last_c = float(c_val)

                max_d: str | None = None
                for rec in parsed_bars:
                    d_str = rec["trade_date"]
                    if max_d is None or d_str > max_d:
                        max_d = d_str
                    pc = prev_close_map.get(d_str)
                    cl = rec["close"]
                    hi = rec["high"]
                    lo = rec["low"]
                    chg = (cl - pc) if (_is_finite_pos(cl) and _is_finite_pos(pc)) else None
                    pct = (chg / pc * 100.0) if (chg is not None and _is_finite_pos(pc)) else None
                    amp = ((hi - lo) / pc * 100.0) if (_is_finite_pos(hi) and _is_finite_pos(lo) and _is_finite_pos(pc)) else None
                    conn.execute(
                        """
                        INSERT INTO etf_daily_quote (
                            code, trade_date, open, close, high, low, volume_shares, amount_yuan,
                            change, pct_change, amplitude, fetched_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(code, trade_date) DO UPDATE SET
                            open=excluded.open,
                            close=excluded.close,
                            high=excluded.high,
                            low=excluded.low,
                            volume_shares=excluded.volume_shares,
                            amount_yuan=excluded.amount_yuan,
                            change=excluded.change,
                            pct_change=excluded.pct_change,
                            amplitude=excluded.amplitude,
                            fetched_at=excluded.fetched_at
                        """,
                        (
                            code, d_str, rec["open"], cl, hi, lo, rec["volume"], rec["turnover"],
                            round(chg, 6) if chg is not None else None,
                            round(pct, 4) if pct is not None else None,
                            round(amp, 4) if amp is not None else None,
                            now,
                        ),
                    )
                    stats["quotes"] += 1
                stats["per_code_max_date"][code] = max_d

    # 3. 净值、指标、收益/回撤、重仓（逐只拉取，非关键接口 3001/3002/3004 优雅降级保留 NULL）
    for meta in etfs:
        code = meta["code"]
        ths = meta["thscode"]

        # 3a. 最新净值 /api/fund/performance/nav
        try:
            nav_resp = client.get(
                "/api/fund/performance/nav",
                params={"thscode": ths, "start": nav_start_ms, "end": end_ms},
            )
            nav_items = _extract_item_list(nav_resp)
            if nav_items:
                valid_navs = []
                for it in nav_items:
                    nd = _to_date_str(it.get("nav_date") or it.get("date_ms") or it.get("date"))
                    if nd:
                        valid_navs.append((nd, _to_float_or_none(it.get("unit_nav")), _to_float_or_none(it.get("adj_nav"))))
                if valid_navs:
                    valid_navs.sort(key=lambda x: x[0])
                    latest_nd, latest_un, latest_an = valid_navs[-1]
                    with conn:
                        conn.execute(
                            """
                            INSERT INTO etf_nav_snapshot (code, nav_date, unit_nav, adj_nav, fetched_at)
                            VALUES (?, ?, ?, ?, ?)
                            ON CONFLICT(code, nav_date) DO UPDATE SET
                                unit_nav=excluded.unit_nav,
                                adj_nav=excluded.adj_nav,
                                fetched_at=excluded.fetched_at
                            """,
                            (code, latest_nd, latest_un, latest_an, now),
                        )
                        if latest_un is not None:
                            conn.execute("UPDATE etf_basic SET unit_nav=?, updated_at=? WHERE code=?", (latest_un, now, code))
                    stats["nav"] += 1
        except FuyaoApiError as exc:
            if exc.code not in (3001, 3002, 3004):
                raise

        # 3b. 技术与估值分位 /api/fund/performance/indicators-historical
        try:
            ind_resp = client.get(
                "/api/fund/performance/indicators-historical",
                params={"thscode": ths, "start": ind_start_ms, "end": end_ms},
            )
            ind_items = _extract_item_list(ind_resp)
            if ind_items:
                with conn:
                    for it in ind_items:
                        td = _to_date_str(it.get("date_ms") if it.get("date_ms") is not None else it.get("date"))
                        if not td:
                            continue
                        rsi = _to_float_or_none(it.get("rsi_pct"))
                        don = _to_float_or_none(it.get("donchian_channel"))
                        pe5 = _to_float_or_none(it.get("track_index_pe_ttm_five_year_percentile"))
                        conn.execute(
                            """
                            INSERT INTO etf_indicator (code, trade_date, rsi_pct, donchian_channel, track_pe_5y_pct, fetched_at)
                            VALUES (?, ?, ?, ?, ?, ?)
                            ON CONFLICT(code, trade_date) DO UPDATE SET
                                rsi_pct=excluded.rsi_pct,
                                donchian_channel=excluded.donchian_channel,
                                track_pe_5y_pct=excluded.track_pe_5y_pct,
                                fetched_at=excluded.fetched_at
                            """,
                            (code, td, rsi, don, pe5, now),
                        )
                        stats["indicators"] += 1
        except FuyaoApiError as exc:
            if exc.code not in (3001, 3002, 3004):
                raise

        # 3c. 收益与回撤 /api/fund/performance/returns & /api/fund/performance/drawdowns
        ret_d: dict[str, Any] = {}
        dd_d: dict[str, Any] = {}
        try:
            r_resp = client.get("/api/fund/performance/returns", params={"thscode": ths})
            if isinstance(r_resp, dict):
                r_items = _extract_item_list(r_resp)
                ret_d = r_items[0] if r_items else r_resp
        except FuyaoApiError as exc:
            if exc.code not in (3001, 3002, 3004):
                raise
        try:
            d_resp = client.get("/api/fund/performance/drawdowns", params={"thscode": ths})
            if isinstance(d_resp, dict):
                d_items = _extract_item_list(d_resp)
                dd_d = d_items[0] if d_items else d_resp
        except FuyaoApiError as exc:
            if exc.code not in (3001, 3002, 3004):
                raise
        if ret_d or dd_d:
            as_of_d = stats["per_code_max_date"].get(code) or end_iso
            with conn:
                conn.execute(
                    """
                    INSERT INTO etf_performance (
                        code, as_of_date, ret_1w, ret_1m, ret_3m, ret_6m, ret_1y, ret_ytd,
                        dd_1m, dd_3m, dd_1y, dd_ytd, dd_all, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(code, as_of_date) DO UPDATE SET
                        ret_1w=excluded.ret_1w, ret_1m=excluded.ret_1m, ret_3m=excluded.ret_3m,
                        ret_6m=excluded.ret_6m, ret_1y=excluded.ret_1y, ret_ytd=excluded.ret_ytd,
                        dd_1m=excluded.dd_1m, dd_3m=excluded.dd_3m, dd_1y=excluded.dd_1y,
                        dd_ytd=excluded.dd_ytd, dd_all=excluded.dd_all, fetched_at=excluded.fetched_at
                    """,
                    (
                        code, as_of_d,
                        _to_float_or_none(ret_d.get("return_week")),
                        _to_float_or_none(ret_d.get("return_month")),
                        _to_float_or_none(ret_d.get("return_tmonth")),
                        _to_float_or_none(ret_d.get("return_hyear")),
                        _to_float_or_none(ret_d.get("return_year")),
                        _to_float_or_none(ret_d.get("return_nowyear")),
                        _to_float_or_none(dd_d.get("month")),
                        _to_float_or_none(dd_d.get("tmonth")),
                        _to_float_or_none(dd_d.get("year")),
                        _to_float_or_none(dd_d.get("nowyear")),
                        _to_float_or_none(dd_d.get("now")),
                        now,
                    ),
                )
            stats["performance"] += 1

        # 3d. 前 5 重仓 /api/fund/portfolio/holdings（黄金/国债为空优雅跳过）
        try:
            h_resp = client.get("/api/fund/portfolio/holdings", params={"thscode": ths})
            if isinstance(h_resp, dict):
                h_items = _extract_item_list(h_resp)[:5]
                stock_ratio_pct = _to_float_or_none(h_resp.get("stock_ratio_pct"))
                main_industry = str(h_resp.get("main_industry")).strip() if h_resp.get("main_industry") else None
                with conn:
                    conn.execute("DELETE FROM etf_holding WHERE code=?", (code,))
                    for rank, hi in enumerate(h_items, start=1):
                        sc = str(hi.get("ticker") or hi.get("stock_code") or "").strip() or None
                        sn = str(hi.get("stock_name") or "").strip() or None
                        hr = _to_float_or_none(hi.get("hold_ratio") if hi.get("hold_ratio") is not None else hi.get("hold_ratio_pct"))
                        conn.execute(
                            """
                            INSERT INTO etf_holding (
                                code, rank, stock_code, stock_name, hold_ratio_pct, main_industry, stock_ratio_pct, fetched_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (code, rank, sc, sn, hr, main_industry, stock_ratio_pct, now),
                        )
                        stats["holdings"] += 1
        except FuyaoApiError as exc:
            if exc.code not in (3001, 3002, 3004):
                raise

    div_stats = sync_etf_dividends(conn, client, etfs)
    stats["dividends"] = div_stats.get("rows", 0)
    return stats


def sync_etf_dividends(
    conn: sqlite3.Connection,
    client: FuyaoClient,
    etfs: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """同步 ETF 历史分红除息记录（/api/fund/corporate-actions/dividends，失败优雅降级不阻断主流程）。"""
    now = _now_local()
    rows = 0
    errors: list[str] = []
    for meta in etfs:
        code = meta["code"]
        ths = meta["thscode"]
        try:
            resp = client.get("/api/fund/corporate-actions/dividends", params={"thscode": ths})
            items = _extract_item_list(resp)
            if not items:
                continue
            with conn:
                for it in items:
                    ex_d = _to_date_str(it.get("ex_dividend_date_ms") if it.get("ex_dividend_date_ms") is not None else it.get("ex_date"))
                    if not ex_d:
                        continue
                    per_ten = _to_float_or_none(it.get("per_ten_cash_after_tax"))
                    if per_ten is None:
                        per_ten = _to_float_or_none(it.get("per_ten_cash_before_tax"))
                    if per_ten is None:
                        continue
                    dps = round(per_ten / 10.0, 6)
                    conn.execute(
                        """
                        INSERT INTO etf_dividend (code, ex_date, dividend_per_share, fetched_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(code, ex_date) DO UPDATE SET
                            dividend_per_share=excluded.dividend_per_share,
                            fetched_at=excluded.fetched_at
                        """,
                        (code, ex_d, dps, now),
                    )
                    rows += 1
        except (FuyaoApiError, KeyError, TypeError, ValueError) as exc:
            errors.append(f"{code}: {exc}")
    return {"rows": rows, "errors": errors}


def validate_etf_snapshot(
    conn: sqlite3.Connection,
    codes: Sequence[str],
    *,
    expected_trade_date: str | None = None,
    min_history_days: int = 60,
) -> dict[str, Any]:
    """Fail-closed ETF 生产质量门禁。"""
    errors: list[str] = []
    warnings: list[str] = []
    if not codes:
        return {"passed": False, "latest_trade_date": None, "errors": ["ETF 监控池为空"], "warnings": []}

    ph = ",".join("?" for _ in codes)
    cutoff = _normalize_date(expected_trade_date).isoformat() if expected_trade_date else None
    if cutoff:
        row = conn.execute(
            f"SELECT MAX(trade_date) FROM etf_daily_quote WHERE code IN ({ph}) AND trade_date <= ?",
            (*codes, cutoff),
        ).fetchone()
    else:
        row = conn.execute(
            f"SELECT MAX(trade_date) FROM etf_daily_quote WHERE code IN ({ph})",
            tuple(codes),
        ).fetchone()
    latest_date = str(row[0]) if (row and row[0]) else None
    if not latest_date:
        errors.append("ETF 库中无任何有效日线行情")
        return {"passed": False, "latest_trade_date": None, "errors": errors, "warnings": warnings}

    if cutoff and latest_date != cutoff:
        errors.append(f"ETF 最新交易日({latest_date})未达到目标交易日({cutoff})")

    for code in codes:
        basic = conn.execute("SELECT name FROM etf_basic WHERE code=?", (code,)).fetchone()
        label = f"{code}({basic['name']})" if (basic and basic["name"]) else code
        if cutoff:
            bars = conn.execute(
                "SELECT trade_date, open, close, high, low FROM etf_daily_quote WHERE code=? AND trade_date <= ? ORDER BY trade_date DESC",
                (code, cutoff),
            ).fetchall()
        else:
            bars = conn.execute(
                "SELECT trade_date, open, close, high, low FROM etf_daily_quote WHERE code=? ORDER BY trade_date DESC",
                (code,),
            ).fetchall()
        if not bars:
            errors.append(f"{label}: 缺失日线行情")
            continue
        if len(bars) < min_history_days:
            errors.append(f"{label}: 历史交易日仅 {len(bars)} 天（要求 >= {min_history_days}）")
        latest_bar = bars[0]
        if str(latest_bar["trade_date"]) != latest_date:
            errors.append(f"{label}: 最新行情日({latest_bar['trade_date']})滞后于截面日({latest_date})")
        o, c, h, l = latest_bar["open"], latest_bar["close"], latest_bar["high"], latest_bar["low"]
        if not all(_is_finite_pos(v) for v in (o, c, h, l)):
            errors.append(f"{label}: 最新 OHLC 存在非有限或非正异常值 (O={o!r}, H={h!r}, L={l!r}, C={c!r})")
        elif float(l) > float(h) or float(o) < float(l) or float(o) > float(h) or float(c) < float(l) or float(c) > float(h):
            errors.append(f"{label}: 最新 OHLC 逻辑倒挂 (O={o}, H={h}, L={l}, C={c})")

        # 校验历史 260 日内无非有限/非正收盘价
        for b in bars[:260]:
            if not _is_finite_pos(b["close"]):
                errors.append(f"{label}: 历史行情 {b['trade_date']} 收盘价异常({b['close']!r})")
                break

        nav_row = conn.execute(
            "SELECT nav_date, unit_nav FROM etf_nav_snapshot WHERE code=? ORDER BY nav_date DESC LIMIT 1",
            (code,),
        ).fetchone()
        if not nav_row or not _is_finite_pos(nav_row["unit_nav"]):
            warnings.append(f"{label}: 缺少最新单位净值快照（溢价率置为 —）")

    return {
        "passed": len(errors) == 0,
        "latest_trade_date": latest_date,
        "errors": errors,
        "warnings": warnings,
    }


def _calc_ma(closes: list[float], window: int) -> float | None:
    if len(closes) < window:
        return None
    sub = closes[-window:]
    return sum(sub) / float(window)


def _calc_ret(closes: list[float], lag: int) -> float | None:
    if len(closes) <= lag:
        return None
    base = closes[-(lag + 1)]
    cur = closes[-1]
    if base <= 0:
        return None
    return (cur / base - 1.0) * 100.0


def _calc_mdd(closes: list[float], window: int) -> float | None:
    sub = closes[-window:] if len(closes) >= window else closes
    if len(sub) < 2:
        return None
    peak = sub[0]
    mdd = 0.0
    for px in sub[1:]:
        if px > peak:
            peak = px
        if peak > 0:
            dd = (px / peak - 1.0) * 100.0
            if dd < mdd:
                mdd = dd
    return mdd


def _calc_sample_std(vals: list[float]) -> float | None:
    if len(vals) < 2:
        return None
    mean = sum(vals) / float(len(vals))
    var = sum((v - mean) ** 2 for v in vals) / float(len(vals) - 1)
    return math.sqrt(var)


def _calc_pearson(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) != len(ys) or len(xs) < 10:
        return None
    mx = sum(xs) / float(len(xs))
    my = sum(ys) / float(len(ys))
    vx = sum((x - mx) ** 2 for x in xs)
    vy = sum((y - my) ** 2 for y in ys)
    if vx <= 0 or vy <= 0:
        return None
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return cov / math.sqrt(vx * vy)


def _fmt(val: float | None, digits: int = 2, suffix: str = "", signed: bool = False) -> str:
    if val is None or not _is_finite(val):
        return "—"
    v = float(val)
    return f"{v:+.{digits}f}{suffix}" if signed else f"{v:.{digits}f}{suffix}"


def _fmt_scale_yi(val: float | None) -> str:
    if val is None or not _is_finite(val):
        return "—"
    v = float(val)
    return f"{v / 1e8:.2f}" if v >= 1e6 else f"{v:.2f}"


def _premium_label(pct: float | None) -> str:
    if pct is None:
        return "—"
    if pct >= 5.0:
        return "严禁追高(高溢价)"
    if pct >= 3.0:
        return "高溢价警惕"
    if pct <= -1.0:
        return "折价关注"
    return "正常"


def build_etf_brief(
    conn: sqlite3.Connection,
    codes: Sequence[str],
    *,
    as_of: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """构建纯确定性数学计算的 ETF 配置底稿 Markdown 与 JSON。"""
    ph = ",".join("?" for _ in codes)
    if as_of:
        eff_as_of = _normalize_date(as_of).isoformat()
    else:
        r_max = conn.execute(
            f"SELECT MAX(trade_date) FROM etf_daily_quote WHERE code IN ({ph})", tuple(codes)
        ).fetchone()
        eff_as_of = str(r_max[0]) if (r_max and r_max[0]) else datetime.now(SHANGHAI_TZ).date().isoformat()

    etf_items: list[dict[str, Any]] = []
    ret_series_by_code: dict[str, dict[str, float]] = {}
    vol_map: dict[str, float | None] = {}
    name_map: dict[str, str] = {}

    for code in codes:
        b = conn.execute("SELECT * FROM etf_basic WHERE code=?", (code,)).fetchone()
        name = str(b["name"]) if (b and b["name"]) else code
        name_map[code] = name
        asset_class = str(b["asset_class"] or "—") if b else "—"
        t_plus = int(b["t_plus"]) if b else 1
        limit_pct = float(b["limit_pct"]) if b else 10.0
        is_qdii = bool(b["is_qdii"]) if b else False
        fund_scale = _to_float_or_none(b["fund_scale"]) if b else None

        q_rows = conn.execute(
            """
            SELECT trade_date, open, close, high, low, volume_shares, amount_yuan, pct_change
            FROM etf_daily_quote
            WHERE code=? AND trade_date <= ? AND close > 0
            ORDER BY trade_date ASC
            """,
            (code, eff_as_of),
        ).fetchall()
        dates = [str(r["trade_date"]) for r in q_rows]
        closes = [float(r["close"]) for r in q_rows]
        latest_close = closes[-1] if closes else None
        latest_amount = _to_float_or_none(q_rows[-1]["amount_yuan"]) if q_rows else None

        # 收益与回撤
        ret_1d = _calc_ret(closes, 1)
        ret_5d = _calc_ret(closes, 5)
        ret_20d = _calc_ret(closes, 20)
        ret_60d = _calc_ret(closes, 60)
        ret_120d = _calc_ret(closes, 120)
        ret_250d = _calc_ret(closes, 250)

        ma20 = _calc_ma(closes, 20)
        ma60 = _calc_ma(closes, 60)
        ma120 = _calc_ma(closes, 120)
        ma250 = _calc_ma(closes, 250)

        def _dev(ma: float | None) -> float | None:
            if latest_close is None or ma is None or ma <= 0:
                return None
            return (latest_close / ma - 1.0) * 100.0

        if latest_close is not None and ma60 is not None and ma120 is not None:
            if latest_close > ma60 > ma120:
                trend = "多头趋势"
            elif latest_close < ma60 < ma120:
                trend = "空头趋势"
            else:
                trend = "震荡整理"
        else:
            trend = "数据不足"

        mdd_60d = _calc_mdd(closes, 60)
        mdd_250d = _calc_mdd(closes, 250)

        # 日收益率序列（近 60 日用于相关性与年化波动率）
        r_map: dict[str, float] = {}
        for i in range(1, len(closes)):
            if closes[i - 1] > 0:
                r_map[dates[i]] = (closes[i] / closes[i - 1]) - 1.0
        ret_series_by_code[code] = r_map
        last_60_rets = [r_map[d] for d in dates[-60:] if d in r_map]
        std_60 = _calc_sample_std(last_60_rets)
        vol_60_ann = (std_60 * math.sqrt(252.0) * 100.0) if (std_60 is not None and std_60 > 0) else None
        vol_map[code] = vol_60_ann

        # 最新净值与场内折溢价率
        nav_row = conn.execute(
            "SELECT nav_date, unit_nav, adj_nav FROM etf_nav_snapshot WHERE code=? AND nav_date <= ? ORDER BY nav_date DESC LIMIT 1",
            (code, eff_as_of),
        ).fetchone()
        unit_nav = _to_float_or_none(nav_row["unit_nav"]) if nav_row else (_to_float_or_none(b["unit_nav"]) if b else None)
        nav_date = str(nav_row["nav_date"]) if nav_row else None
        premium_pct = (
            (latest_close / unit_nav - 1.0) * 100.0
            if (_is_finite_pos(latest_close) and _is_finite_pos(unit_nav))
            else None
        )
        prem_tag = _premium_label(premium_pct)

        # 最新指标（RSI、5年PE分位）
        ind_row = conn.execute(
            "SELECT trade_date, rsi_pct, donchian_channel, track_pe_5y_pct FROM etf_indicator WHERE code=? AND trade_date <= ? ORDER BY trade_date DESC LIMIT 1",
            (code, eff_as_of),
        ).fetchone()
        rsi_pct = _to_float_or_none(ind_row["rsi_pct"]) if ind_row else None
        donchian = _to_float_or_none(ind_row["donchian_channel"]) if ind_row else None
        pe_5y_pct = _to_float_or_none(ind_row["track_pe_5y_pct"]) if ind_row else None

        # 业绩与回撤
        perf_row = conn.execute(
            "SELECT * FROM etf_performance WHERE code=? AND as_of_date <= ? ORDER BY as_of_date DESC LIMIT 1",
            (code, eff_as_of),
        ).fetchone()
        perf = dict(perf_row) if perf_row else {}

        # 前 5 重仓
        h_rows = conn.execute(
            "SELECT rank, stock_code, stock_name, hold_ratio_pct, main_industry, stock_ratio_pct FROM etf_holding WHERE code=? ORDER BY rank ASC LIMIT 5",
            (code,),
        ).fetchall()
        holdings = [dict(hr) for hr in h_rows]

        etf_items.append({
            "code": code,
            "name": name,
            "asset_class": asset_class,
            "t_plus": t_plus,
            "limit_pct": limit_pct,
            "is_qdii": is_qdii,
            "fund_scale": fund_scale,
            "latest_close": latest_close,
            "latest_amount_yuan": latest_amount,
            "unit_nav": unit_nav,
            "nav_date": nav_date,
            "premium_pct": round(premium_pct, 2) if premium_pct is not None else None,
            "premium_tag": prem_tag,
            "rsi_pct": rsi_pct,
            "donchian_channel": donchian,
            "track_pe_5y_pct": pe_5y_pct,
            "returns": {
                "ret_1d": round(ret_1d, 2) if ret_1d is not None else None,
                "ret_5d": round(ret_5d, 2) if ret_5d is not None else None,
                "ret_20d": round(ret_20d, 2) if ret_20d is not None else None,
                "ret_60d": round(ret_60d, 2) if ret_60d is not None else None,
                "ret_120d": round(ret_120d, 2) if ret_120d is not None else None,
                "ret_250d": round(ret_250d, 2) if ret_250d is not None else None,
            },
            "trend": {
                "ma20": round(ma20, 4) if ma20 is not None else None,
                "ma60": round(ma60, 4) if ma60 is not None else None,
                "ma120": round(ma120, 4) if ma120 is not None else None,
                "ma250": round(ma250, 4) if ma250 is not None else None,
                "dev_ma20_pct": round(_dev(ma20), 2) if _dev(ma20) is not None else None,
                "dev_ma60_pct": round(_dev(ma60), 2) if _dev(ma60) is not None else None,
                "dev_ma120_pct": round(_dev(ma120), 2) if _dev(ma120) is not None else None,
                "dev_ma250_pct": round(_dev(ma250), 2) if _dev(ma250) is not None else None,
                "state": trend,
                "mdd_60d_pct": round(mdd_60d, 2) if mdd_60d is not None else None,
                "mdd_250d_pct": round(mdd_250d, 2) if mdd_250d is not None else None,
                "vol_60d_ann_pct": round(vol_60_ann, 2) if vol_60_ann is not None else None,
            },
            "profile": {
                "mgmt_name": str(b["mgmt_name"]) if (b and b["mgmt_name"]) else None,
                "manager_name": str(b["manager_name"]) if (b and b["manager_name"]) else None,
                "estab_date": str(b["estab_date"]) if (b and b["estab_date"]) else None,
            },
            "performance": {
                k: perf.get(k)
                for k in ("ret_1w", "ret_1m", "ret_3m", "ret_6m", "ret_1y", "ret_ytd", "dd_1m", "dd_3m", "dd_1y", "dd_ytd", "dd_all")
            },
            "holdings": holdings,
        })

    # 60日相关系数矩阵
    corr_matrix: dict[str, dict[str, float | None]] = {}
    for c1 in codes:
        corr_matrix[c1] = {}
        r1 = ret_series_by_code.get(c1, {})
        for c2 in codes:
            if c1 == c2:
                corr_matrix[c1][c2] = 1.0
                continue
            r2 = ret_series_by_code.get(c2, {})
            common = sorted(set(r1.keys()) & set(r2.keys()))[-60:]
            val = _calc_pearson([r1[d] for d in common], [r2[d] for d in common])
            corr_matrix[c1][c2] = round(val, 2) if val is not None else None

    # 逆波动率风险平价参考权重（归一化至 100.0%）
    inv_vols = {c: (1.0 / v) for c, v in vol_map.items() if v is not None and v > 0}
    risk_parity_weights: dict[str, float | None] = {}
    if inv_vols:
        inv_sum = sum(inv_vols.values())
        rp_keys = [c for c in codes if c in inv_vols]
        running = 0.0
        for idx, c in enumerate(rp_keys):
            if idx == len(rp_keys) - 1:
                w_pct = round(100.0 - running, 2)
            else:
                w_pct = round(inv_vols[c] / inv_sum * 100.0, 2)
                running += w_pct
            risk_parity_weights[c] = w_pct
        for c in codes:
            risk_parity_weights.setdefault(c, None)
    else:
        for c in codes:
            risk_parity_weights[c] = None

    # 渲染 Markdown
    gen_at = _now_local()
    md = [
        "# C 线中长线跨资产 ETF 配置数据底稿（同花顺扶摇单一权威源）",
        "",
        f"- **数据交易日**：`{eff_as_of}`｜**生成时间**：`{gen_at}`｜**标的数量**：{len(codes)}",
        "- **口径说明**：全部行情、净值、指标与重仓来自同花顺扶摇 `/api/fund/*` 原生接口；空值严格保留为 `—`，绝不补 0；纯确定性数学计算。",
        "",
        "## 〇、大类资产边际与溢价预警速览",
        "",
        "| 代码 | 名称 | 大类属性 | 制度 | 收盘价 | 1日 | 5日 | 20日 | 60日 | 120日 | 250日 | 最新净值(日) | 折溢价率 | 溢价状态 | RSI | 5年PE分位 | 规模(亿) | 成交额(亿) |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|---:|---|---:|---:|---:|---:|",
    ]

    prem_alerts: list[str] = []
    for it in etf_items:
        r = it["returns"]
        t_lbl = f"T+{it['t_plus']}"
        nav_s = f"{it['unit_nav']:.4f}({it['nav_date'] or '—'})" if it["unit_nav"] is not None else "—"
        amt_yi = _fmt(it["latest_amount_yuan"] / 1e8 if it["latest_amount_yuan"] is not None else None, 2)
        md.append(
            f"| `{it['code']}` | {it['name']} | {it['asset_class']} | {t_lbl} | "
            f"{_fmt(it['latest_close'], 3)} | {_fmt(r['ret_1d'], 2, '%', True)} | "
            f"{_fmt(r['ret_5d'], 2, '%', True)} | {_fmt(r['ret_20d'], 2, '%', True)} | "
            f"{_fmt(r['ret_60d'], 2, '%', True)} | {_fmt(r['ret_120d'], 2, '%', True)} | "
            f"{_fmt(r['ret_250d'], 2, '%', True)} | {nav_s} | {_fmt(it['premium_pct'], 2, '%', True)} | "
            f"{it['premium_tag']} | {_fmt(it['rsi_pct'], 1)} | {_fmt(it['track_pe_5y_pct'], 1, '%')} | "
            f"{_fmt_scale_yi(it['fund_scale'])} | {amt_yi} |"
        )
        if it["premium_pct"] is not None and it["premium_pct"] >= 3.0:
            prem_alerts.append(f"{it['name']}(`{it['code']}`) 折溢价率 **{_fmt(it['premium_pct'], 2, '%', True)}**（{it['premium_tag']}）")

    if prem_alerts:
        md.extend(["", f"**溢价预警**：{'；'.join(prem_alerts)}。"])

    md.extend([
        "",
        "## 一、中长期趋势与波动回撤表",
        "",
        "| 代码 | 名称 | MA20偏离 | MA60偏离 | MA120偏离 | MA250偏离 | 趋势状态 | 60日最大回撤 | 250日最大回撤 | 60日年化波动率 | 逆波动率参考权重 |",
        "|---|---|---:|---:|---:|---:|---|---:|---:|---:|---:|",
    ])
    for it in etf_items:
        tr = it["trend"]
        md.append(
            f"| `{it['code']}` | {it['name']} | {_fmt(tr['dev_ma20_pct'], 2, '%', True)} | "
            f"{_fmt(tr['dev_ma60_pct'], 2, '%', True)} | {_fmt(tr['dev_ma120_pct'], 2, '%', True)} | "
            f"{_fmt(tr['dev_ma250_pct'], 2, '%', True)} | {tr['state']} | "
            f"{_fmt(tr['mdd_60d_pct'], 2, '%')} | {_fmt(tr['mdd_250d_pct'], 2, '%')} | "
            f"{_fmt(tr['vol_60d_ann_pct'], 2, '%')} | {_fmt(risk_parity_weights.get(it['code']), 2, '%')} |"
        )

    md.extend([
        "",
        "## 二、60 日跨资产相关性矩阵 & 逆波动率风险平价参考权重",
        "",
        "| 标的 | " + " | ".join(name_map[c] for c in codes) + " |",
        "|---|" + "|".join("---:" for _ in codes) + "|",
    ])
    for c1 in codes:
        row_vals = [
            f"{corr_matrix[c1][c2]:.2f}" if corr_matrix[c1][c2] is not None else "—"
            for c2 in codes
        ]
        md.append(f"| {name_map[c1]}(`{c1}`) | " + " | ".join(row_vals) + " |")

    rp_summary = "、".join(
        f"{name_map[c]} {_fmt(risk_parity_weights[c], 2, '%')}"
        for c in codes
        if risk_parity_weights.get(c) is not None
    )
    if rp_summary:
        md.extend(["", f"- **逆波动率风险平价参考权重（归一化至 100%）**：{rp_summary}。"])

    md.extend(["", "## 三、各 ETF 档案、历史业绩回撤与前 5 重仓结构", ""])
    for it in etf_items:
        p = it["profile"]
        pf = it["performance"]
        md.append(f"### {it['name']}（`{it['code']}` · {it['asset_class']}）")
        md.append(
            f"- **管理人**：{p['mgmt_name'] or '—'}｜**基金经理**：{p['manager_name'] or '—'}｜"
            f"**成立日**：{p['estab_date'] or '—'}｜**规模**：{_fmt_scale_yi(it['fund_scale'])} 亿"
        )
        md.append(
            f"- **阶段收益**：近1周 {_fmt(pf['ret_1w'], 2, '%', True)} / 近1月 {_fmt(pf['ret_1m'], 2, '%', True)} / "
            f"近3月 {_fmt(pf['ret_3m'], 2, '%', True)} / 近6月 {_fmt(pf['ret_6m'], 2, '%', True)} / "
            f"近1年 {_fmt(pf['ret_1y'], 2, '%', True)} / 今年以来 {_fmt(pf['ret_ytd'], 2, '%', True)}"
        )
        md.append(
            f"- **历史回撤**：近1月 {_fmt(pf['dd_1m'], 2, '%')} / 近3月 {_fmt(pf['dd_3m'], 2, '%')} / "
            f"近1年 {_fmt(pf['dd_1y'], 2, '%')} / 今年以来 {_fmt(pf['dd_ytd'], 2, '%')} / 成立以来 {_fmt(pf['dd_all'], 2, '%')}"
        )
        hs = it["holdings"]
        if hs:
            top_str = "、".join(
                f"{h['stock_name'] or h['stock_code']}({_fmt(h['hold_ratio_pct'], 2, '%')})"
                for h in hs
            )
            sr = _fmt(hs[0].get("stock_ratio_pct"), 2, "%")
            ind = hs[0].get("main_industry") or "—"
            md.append(f"- **前 5 重仓**（股票仓位 {sr}，主行业 {ind}）：{top_str}")
        else:
            md.append("- **前 5 重仓**：无股票重仓（商品/债券型或暂未披露）")
        md.append("")

    payload: dict[str, Any] = {
        "schema_version": "fuyao-etf-allocation-v1",
        "as_of": eff_as_of,
        "generated_at": gen_at,
        "codes": list(codes),
        "etfs": etf_items,
        "correlation_60d": corr_matrix,
        "risk_parity_weights_pct": risk_parity_weights,
    }
    return "\n".join(md).rstrip() + "\n", payload


def publish_etf_brief(
    conn: sqlite3.Connection,
    codes: Sequence[str],
    out_dir: Path,
    *,
    expected_trade_date: str | None = None,
    as_of: str | None = None,
    min_history_days: int = 60,
) -> dict[str, Any]:
    """执行门禁并在通过后以不可变 releases/<run_id>/ + latest.json 原子发布双文件。"""
    gate = validate_etf_snapshot(
        conn, codes, expected_trade_date=expected_trade_date or as_of, min_history_days=min_history_days
    )
    run_at = _now_local()
    if not gate["passed"]:
        msg = f"ETF 数据质量门禁未通过（{len(gate['errors'])} 项错误）：{'；'.join(gate['errors'])}"
        with conn:
            conn.execute(
                """
                INSERT INTO etf_sync_run (
                    run_at, expected_trade_date, status, scope_codes_json, gate_passed, gate_report_json, brief_sha256, message
                ) VALUES (?, ?, 'gate_failed', ?, 0, ?, NULL, ?)
                """,
                (run_at, expected_trade_date or as_of, json.dumps(list(codes)), json.dumps(gate, ensure_ascii=False), msg),
            )
        raise EtfQualityGateError(msg)

    eff_as_of = _normalize_date(as_of).isoformat() if as_of else gate["latest_trade_date"]
    md_text, js_payload = build_etf_brief(conn, codes, as_of=eff_as_of)
    date_tag = eff_as_of.replace("-", "")
    run_id = f"{datetime.now(SHANGHAI_TZ).strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(4)}"

    rel_dir = out_dir / "releases" / run_id
    rel_dir.mkdir(parents=True, exist_ok=True)
    md_name = f"etf_allocation_report_{date_tag}.md"
    js_name = f"etf_allocation_report_{date_tag}.json"
    md_path = rel_dir / md_name
    js_path = rel_dir / js_name

    md_bytes = md_text.encode("utf-8")
    js_bytes = (json.dumps(js_payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")

    _atomic_write_bytes(md_path, md_bytes)
    _atomic_write_bytes(js_path, js_bytes)

    md_sha = hashlib.sha256(md_path.read_bytes()).hexdigest()
    js_sha = hashlib.sha256(js_path.read_bytes()).hexdigest()
    if md_sha != hashlib.sha256(md_bytes).hexdigest() or js_sha != hashlib.sha256(js_bytes).hexdigest():
        raise EtfQualityGateError("ETF 报告写入回读 SHA-256 校验失败")

    manifest = {
        "schema_version": js_payload["schema_version"],
        "run_id": run_id,
        "as_of": eff_as_of,
        "generated_at": js_payload["generated_at"],
        "codes": list(codes),
        "md_file": f"releases/{run_id}/{md_name}",
        "json_file": f"releases/{run_id}/{js_name}",
        "md_sha256": md_sha,
        "json_sha256": js_sha,
    }
    _atomic_write_text(out_dir / "latest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")

    with conn:
        conn.execute(
            """
            INSERT INTO etf_sync_run (
                run_at, expected_trade_date, status, scope_codes_json, gate_passed, gate_report_json, brief_sha256, message
            ) VALUES (?, ?, 'success', ?, 1, ?, ?, ?)
            """,
            (
                run_at, expected_trade_date or eff_as_of, json.dumps(list(codes)),
                json.dumps(gate, ensure_ascii=False), md_sha, f"published {manifest['md_file']}",
            ),
        )

    return {
        "status": "success",
        "run_id": run_id,
        "as_of": eff_as_of,
        "md_path": str(md_path),
        "json_path": str(js_path),
        "md_sha256": md_sha,
        "json_sha256": js_sha,
        "warnings": gate["warnings"],
    }


def sync_and_publish_etf_staging(
    *,
    client: FuyaoClient,
    pool_path: Path,
    db_path: Path,
    out_dir: Path,
    days: int = 400,
    expected_trade_date: str | None = None,
    min_history_days: int = 60,
) -> dict[str, Any]:
    """在临时 staging 库执行在线同步 + 门禁校验，仅全绿时原子备份覆盖生产库并发布。"""
    pool = load_etf_pool(pool_path)
    etfs = pool["etfs"]
    codes = pool["codes"]

    db_path.parent.mkdir(parents=True, exist_ok=True)
    target_conn = init_etf_db(db_path)
    fd, tmp_name = tempfile.mkstemp(prefix=".etf_staging_", suffix=".db", dir=str(db_path.parent))
    os.close(fd)
    staging_path = Path(tmp_name)
    staging_conn: sqlite3.Connection | None = None
    try:
        staging_conn = init_etf_db(staging_path)
        target_conn.backup(staging_conn)
        staging_conn.execute("PRAGMA foreign_keys=ON")

        end_d = _normalize_date(expected_trade_date) if expected_trade_date else None
        stats = sync_etf_universe(staging_conn, client, etfs, days=days, end_date=end_d)
        gate = validate_etf_snapshot(
            staging_conn, codes, expected_trade_date=expected_trade_date, min_history_days=min_history_days
        )
        if not gate["passed"]:
            msg = f"ETF staging 门禁未通过（{len(gate['errors'])} 项错误）：{'；'.join(gate['errors'])}"
            with target_conn:
                target_conn.execute(
                    """
                    INSERT INTO etf_sync_run (
                        run_at, expected_trade_date, status, scope_codes_json, gate_passed, gate_report_json, brief_sha256, message
                    ) VALUES (?, ?, 'gate_failed', ?, 0, ?, NULL, ?)
                    """,
                    (_now_local(), expected_trade_date, json.dumps(codes), json.dumps(gate, ensure_ascii=False), msg),
                )
            raise EtfQualityGateError(msg)

        # 门禁全绿，原子备份回正式生产库并发布
        staging_conn.backup(target_conn)
        pub = publish_etf_brief(
            target_conn, codes, out_dir,
            expected_trade_date=expected_trade_date,
            min_history_days=min_history_days,
        )
        pub["sync_stats"] = stats
        return pub
    finally:
        if staging_conn is not None:
            staging_conn.close()
        target_conn.close()
        for suf in ("", "-wal", "-shm"):
            p = Path(str(staging_path) + suf)
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass
