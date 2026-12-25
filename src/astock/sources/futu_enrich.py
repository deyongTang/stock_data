"""富途牛牛 OpenAPI 物理隔离增量补充同步与读取层。

设计铁律：
1. 保持同花顺扶摇（`fuyao_*`）为 A 股唯一权威主数据源，本模块仅写入 `futu_*` 独立表；
2. 严禁使用富途 A 股 `dividend_lfy` / `dividend_lfy_ratio` 覆盖扶摇分红数据；
3. 严禁将富途 `0`-as-missing 占位值写入或展示为 `0`（统一规范为 `None` / `—`）；
4. 每个子接口单独容错隔离，局部权限不足/空数据/网络异常绝不中断其他标的或主流程。
"""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Sequence
from zoneinfo import ZoneInfo

from astock.financial.observations import now_local
from astock.sources.futu import FutuClient, FutuError, from_futu_symbol, to_futu_symbol

SHANGHAI_TZ = timezone(timedelta(hours=8))
try:
    NEW_YORK_TZ = ZoneInfo("America/New_York")
except Exception:
    NEW_YORK_TZ = timezone.utc

_FX_DEFAULT_SYMBOLS: tuple[str, ...] = ("FX.HKDCNH", "FX.USDCNH")
_FUTU_TABLES: tuple[str, ...] = (
    "futu_quote_snapshot",
    "futu_capital_flow",
    "futu_chip_distribution",
    "futu_analyst_consensus",
    "futu_stock_connect",
)


def _to_float(val, *, zero_is_none: bool = False) -> float | None:
    if val is None or val == "" or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    if zero_is_none and num == 0.0:
        return None
    return num


def _to_int(val, *, zero_is_none: bool = False) -> int | None:
    num = _to_float(val, zero_is_none=zero_is_none)
    if num is None:
        return None
    return int(num)


def _market_of(symbol: str) -> str:
    return symbol.split(".", 1)[0].upper() if "." in symbol else ""


def _tz_for_market(market: str):
    if market == "US":
        return NEW_YORK_TZ
    return SHANGHAI_TZ


def _ms_to_market_date(ts_ms: int | float | str | None, market: str) -> str | None:
    num = _to_float(ts_ms, zero_is_none=True)
    if num is None or num <= 0:
        return None
    sec = num / 1000.0 if num > 1e12 else num
    try:
        return datetime.fromtimestamp(sec, tz=_tz_for_market(market)).date().isoformat()
    except (OSError, OverflowError, ValueError):
        return None


def _sec_to_market_date(ts_sec: int | float | str | None, market: str) -> str | None:
    num = _to_float(ts_sec, zero_is_none=True)
    if num is None or num <= 0:
        return None
    sec = num / 1000.0 if num > 1e12 else num
    try:
        return datetime.fromtimestamp(sec, tz=_tz_for_market(market)).date().isoformat()
    except (OSError, OverflowError, ValueError):
        return None


def _parse_date_str(raw, market: str) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.isdigit():
        return _ms_to_market_date(int(text), market)
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    return None


def _pct_change(last: float | None, base: float | None) -> float | None:
    if last is None or base is None or base <= 0:
        return None
    return (last / base - 1.0) * 100.0


def _extract_snapshot_items(data) -> list[dict]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("snapshot_list", "item", "items", "list", "snapshots"):
            val = data.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


def _extract_time_ms(item: dict) -> int | None:
    for key in ("update_time_ms", "data_time_ms", "update_time", "timestamp"):
        raw = item.get(key)
        if raw is None or raw == "":
            continue
        num = _to_float(raw, zero_is_none=True)
        if num is not None and num > 0:
            return int(num * 1000) if num < 1e12 else int(num)
    return None


def sync_futu_enrichment(
    conn: sqlite3.Connection,
    futu_client: FutuClient,
    codes: Sequence[str],
    *,
    ah_pairs: dict[str, str] | None = None,
    overseas_peers: Sequence[dict] | None = None,
    as_of: str | None = None,
) -> dict:
    """增量同步富途快照、主力资金流、筹码分布、一致预期、港股通南向及海外同行/汇率。"""
    now = now_local()
    today_sh = datetime.now(SHANGHAI_TZ).date().isoformat()
    default_date = (as_of or today_sh).strip()[:10]

    a_symbols = list(dict.fromkeys(to_futu_symbol(c) for c in codes if str(c).strip()))
    hk_symbols: list[str] = []
    if ah_pairs:
        for _, hk_code in ah_pairs.items():
            if hk_code and str(hk_code).strip():
                hk_sym = to_futu_symbol(str(hk_code))
                if hk_sym not in hk_symbols:
                    hk_symbols.append(hk_sym)

    peer_symbols: list[str] = []
    if overseas_peers:
        for peer in overseas_peers:
            if isinstance(peer, dict) and peer.get("symbol"):
                p_sym = to_futu_symbol(str(peer["symbol"]))
                if p_sym not in peer_symbols:
                    peer_symbols.append(p_sym)

    all_symbols = list(dict.fromkeys([*a_symbols, *hk_symbols, *peer_symbols, *_FX_DEFAULT_SYMBOLS]))

    stats = {
        "snapshots": 0,
        "capital_flows": 0,
        "chips": 0,
        "consensus": 0,
        "stock_connect": 0,
        "errors": [],
    }
    snap_dates: dict[str, str] = {}

    # 1. 批量快照（注意：禁用 dividend_lfy / dividend_lfy_ratio，严禁覆盖扶摇分红）
    if all_symbols:
        try:
            snap_data = futu_client.get_snapshot(all_symbols)
            for item in _extract_snapshot_items(snap_data):
                raw_sym = item.get("code") or item.get("symbol") or item.get("thscode")
                if not raw_sym:
                    continue
                try:
                    sym = to_futu_symbol(str(raw_sym))
                except ValueError:
                    continue
                market = _market_of(sym)
                data_time_ms = _extract_time_ms(item)
                t_date = (
                    _parse_date_str(item.get("data_date"), market)
                    or _ms_to_market_date(data_time_ms, market)
                )
                if not t_date:
                    stats["errors"].append(f"snapshot[{sym}]: 缺少有效时间戳/日期，已拒写")
                    continue
                snap_dates[sym] = t_date

                is_fx = market == "FX"
                susp_raw = item.get("suspension")
                susp = None if susp_raw is None else (1 if bool(susp_raw) and str(susp_raw) != "0" else 0)
                conn.execute(
                    """
                    INSERT INTO futu_quote_snapshot (
                        symbol, trade_date, market, name,
                        last_price, prev_close_price, open_price, high_price, low_price,
                        volume, turnover, turnover_rate, amplitude,
                        issued_shares, outstanding_shares, total_market_val, circular_market_val,
                        pe_ratio, pe_ttm_ratio, pb_ratio,
                        close_price_5day, close_price_20day, close_price_60day,
                        highest52weeks_price, lowest52weeks_price,
                        sec_status, suspension, data_time_ms, raw_json, fetched_at
                    ) VALUES (
                        ?, ?, ?, ?,
                        ?, ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?,
                        ?, ?, ?,
                        ?, ?,
                        ?, ?, ?, ?, ?
                    )
                    ON CONFLICT(symbol, trade_date) DO UPDATE SET
                        market=excluded.market,
                        name=COALESCE(excluded.name, futu_quote_snapshot.name),
                        last_price=COALESCE(excluded.last_price, futu_quote_snapshot.last_price),
                        prev_close_price=COALESCE(excluded.prev_close_price, futu_quote_snapshot.prev_close_price),
                        open_price=COALESCE(excluded.open_price, futu_quote_snapshot.open_price),
                        high_price=COALESCE(excluded.high_price, futu_quote_snapshot.high_price),
                        low_price=COALESCE(excluded.low_price, futu_quote_snapshot.low_price),
                        volume=COALESCE(excluded.volume, futu_quote_snapshot.volume),
                        turnover=COALESCE(excluded.turnover, futu_quote_snapshot.turnover),
                        turnover_rate=COALESCE(excluded.turnover_rate, futu_quote_snapshot.turnover_rate),
                        amplitude=COALESCE(excluded.amplitude, futu_quote_snapshot.amplitude),
                        issued_shares=COALESCE(excluded.issued_shares, futu_quote_snapshot.issued_shares),
                        outstanding_shares=COALESCE(excluded.outstanding_shares, futu_quote_snapshot.outstanding_shares),
                        total_market_val=COALESCE(excluded.total_market_val, futu_quote_snapshot.total_market_val),
                        circular_market_val=COALESCE(excluded.circular_market_val, futu_quote_snapshot.circular_market_val),
                        pe_ratio=COALESCE(excluded.pe_ratio, futu_quote_snapshot.pe_ratio),
                        pe_ttm_ratio=COALESCE(excluded.pe_ttm_ratio, futu_quote_snapshot.pe_ttm_ratio),
                        pb_ratio=COALESCE(excluded.pb_ratio, futu_quote_snapshot.pb_ratio),
                        close_price_5day=COALESCE(excluded.close_price_5day, futu_quote_snapshot.close_price_5day),
                        close_price_20day=COALESCE(excluded.close_price_20day, futu_quote_snapshot.close_price_20day),
                        close_price_60day=COALESCE(excluded.close_price_60day, futu_quote_snapshot.close_price_60day),
                        highest52weeks_price=COALESCE(excluded.highest52weeks_price, futu_quote_snapshot.highest52weeks_price),
                        lowest52weeks_price=COALESCE(excluded.lowest52weeks_price, futu_quote_snapshot.lowest52weeks_price),
                        sec_status=COALESCE(excluded.sec_status, futu_quote_snapshot.sec_status),
                        suspension=COALESCE(excluded.suspension, futu_quote_snapshot.suspension),
                        data_time_ms=COALESCE(excluded.data_time_ms, futu_quote_snapshot.data_time_ms),
                        raw_json=excluded.raw_json,
                        fetched_at=excluded.fetched_at
                    """,
                    (
                        sym,
                        t_date,
                        market,
                        str(item.get("name")).strip() if item.get("name") else None,
                        _to_float(item.get("last_price"), zero_is_none=True),
                        _to_float(item.get("prev_close_price"), zero_is_none=True),
                        _to_float(item.get("open_price"), zero_is_none=True),
                        _to_float(item.get("high_price"), zero_is_none=True),
                        _to_float(item.get("low_price"), zero_is_none=True),
                        _to_float(item.get("volume"), zero_is_none=is_fx),
                        _to_float(item.get("turnover"), zero_is_none=is_fx),
                        _to_float(item.get("turnover_rate"), zero_is_none=True),
                        _to_float(item.get("amplitude"), zero_is_none=True),
                        _to_float(item.get("issued_shares"), zero_is_none=True),
                        _to_float(item.get("outstanding_shares"), zero_is_none=True),
                        _to_float(item.get("total_market_val"), zero_is_none=True),
                        _to_float(item.get("circular_market_val"), zero_is_none=True),
                        _to_float(item.get("pe_ratio"), zero_is_none=True),
                        _to_float(item.get("pe_ttm_ratio"), zero_is_none=True),
                        _to_float(item.get("pb_ratio"), zero_is_none=True),
                        _to_float(item.get("close_price_5day"), zero_is_none=True),
                        _to_float(item.get("close_price_20day"), zero_is_none=True),
                        _to_float(item.get("close_price_60day"), zero_is_none=True),
                        _to_float(item.get("highest52weeks_price"), zero_is_none=True),
                        _to_float(item.get("lowest52weeks_price"), zero_is_none=True),
                        str(item.get("sec_status")).strip() if item.get("sec_status") is not None else None,
                        susp,
                        data_time_ms,
                        json.dumps(item, ensure_ascii=False),
                        now,
                    ),
                )
                stats["snapshots"] += 1
        except (FutuError, ValueError) as exc:
            stats["errors"].append(f"snapshot: {type(exc).__name__}({exc})")

    # 2. A 股与 A+H 对应港股：资金流 + 筹码分布 + 分析师一致预期
    for sym in list(dict.fromkeys([*a_symbols, *hk_symbols])):
        market = _market_of(sym)

        # 2a. 资金流历史（20 日）
        try:
            cf_data = futu_client.get_capital_flow_history(sym, period_type="DAY", count=20)
            flow_list = []
            if isinstance(cf_data, dict) and isinstance(cf_data.get("flow_list"), list):
                flow_list = cf_data["flow_list"]
            elif isinstance(cf_data, list):
                flow_list = cf_data
            for row in flow_list:
                if not isinstance(row, dict):
                    continue
                t_date = _parse_date_str(row.get("capital_flow_item_time"), market)
                if not t_date:
                    t_date = _parse_date_str(row.get("trade_date") or row.get("time"), market)
                if not t_date:
                    continue
                conn.execute(
                    """
                    INSERT INTO futu_capital_flow (
                        symbol, trade_date, in_flow, main_in_flow, super_in_flow,
                        big_in_flow, mid_in_flow, sml_in_flow, main_deal_ratio,
                        acc_main_in_flow, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(symbol, trade_date) DO UPDATE SET
                        in_flow=excluded.in_flow,
                        main_in_flow=excluded.main_in_flow,
                        super_in_flow=excluded.super_in_flow,
                        big_in_flow=excluded.big_in_flow,
                        mid_in_flow=excluded.mid_in_flow,
                        sml_in_flow=excluded.sml_in_flow,
                        main_deal_ratio=excluded.main_deal_ratio,
                        acc_main_in_flow=excluded.acc_main_in_flow,
                        fetched_at=excluded.fetched_at
                    """,
                    (
                        sym,
                        t_date,
                        _to_float(row.get("in_flow")),
                        _to_float(row.get("main_in_flow")),
                        _to_float(row.get("super_in_flow")),
                        _to_float(row.get("big_in_flow")),
                        _to_float(row.get("mid_in_flow")),
                        _to_float(row.get("sml_in_flow")),
                        _to_float(row.get("main_deal_ratio")),
                        _to_float(row.get("acc_main_in_flow")),
                        now,
                    ),
                )
                stats["capital_flows"] += 1
        except (FutuError, ValueError) as exc:
            stats["errors"].append(f"capital_flow[{sym}]: {type(exc).__name__}({exc})")

        # 2b. 筹码分布
        try:
            chip_data = futu_client.get_chip_distribution(sym, count=1, ktype=2)
            items = []
            if isinstance(chip_data, dict) and isinstance(chip_data.get("items"), list):
                items = chip_data["items"]
            elif isinstance(chip_data, list):
                items = chip_data
            for item in items:
                if not isinstance(item, dict):
                    continue
                t_date = _sec_to_market_date(item.get("timestamp"), market)
                if not t_date:
                    stats["errors"].append(f"chip[{sym}]: 缺少有效 timestamp，已拒写")
                    continue
                conn.execute(
                    """
                    INSERT INTO futu_chip_distribution (
                        symbol, trade_date, current_price, avg_cost,
                        high_avg_cost, low_avg_cost, profit_ratio,
                        seventy_begin, seventy_end, ninety_begin, ninety_end,
                        interval_overlap, interpretation, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(symbol, trade_date) DO UPDATE SET
                        current_price=excluded.current_price,
                        avg_cost=excluded.avg_cost,
                        high_avg_cost=excluded.high_avg_cost,
                        low_avg_cost=excluded.low_avg_cost,
                        profit_ratio=excluded.profit_ratio,
                        seventy_begin=excluded.seventy_begin,
                        seventy_end=excluded.seventy_end,
                        ninety_begin=excluded.ninety_begin,
                        ninety_end=excluded.ninety_end,
                        interval_overlap=excluded.interval_overlap,
                        interpretation=excluded.interpretation,
                        fetched_at=excluded.fetched_at
                    """,
                    (
                        sym,
                        t_date,
                        _to_float(item.get("current_price"), zero_is_none=True),
                        _to_float(item.get("avg_cost"), zero_is_none=True),
                        _to_float(item.get("high_avg_cost"), zero_is_none=True),
                        _to_float(item.get("low_avg_cost"), zero_is_none=True),
                        _to_float(item.get("profit_ratio")),
                        _to_float(item.get("seventy_begin"), zero_is_none=True),
                        _to_float(item.get("seventy_end"), zero_is_none=True),
                        _to_float(item.get("ninety_begin"), zero_is_none=True),
                        _to_float(item.get("ninety_end"), zero_is_none=True),
                        _to_float(item.get("interval_overlap")),
                        str(item.get("interpretation")).strip() if item.get("interpretation") else None,
                        now,
                    ),
                )
                stats["chips"] += 1
        except (FutuError, ValueError) as exc:
            stats["errors"].append(f"chip[{sym}]: {type(exc).__name__}({exc})")

        # 2c. 卖方分析师一致预期
        _sync_consensus_one(conn, futu_client, sym, snap_dates.get(sym) or default_date, now, stats)

    # 3. 港股通南向资金（仅对 ah_pairs 中的港股）
    for hk_sym in hk_symbols:
        try:
            sc_data = futu_client.get_stock_connect_flow(hk_sym)
            if not isinstance(sc_data, dict):
                continue
            day = sc_data.get("day") if isinstance(sc_data.get("day"), dict) else {}
            week = sc_data.get("week") if isinstance(sc_data.get("week"), dict) else {}
            month = sc_data.get("month") if isinstance(sc_data.get("month"), dict) else {}
            quarter = sc_data.get("quarter") if isinstance(sc_data.get("quarter"), dict) else {}

            def _period_vals(p: dict) -> tuple[float | None, float | None, int | None]:
                return (
                    _to_float(p.get("shares")),
                    _to_float(p.get("amount")),
                    _to_int(p.get("rank"), zero_is_none=True),
                )

            d_sh, d_am, d_rk = _period_vals(day)
            w_sh, w_am, w_rk = _period_vals(week)
            m_sh, m_am, m_rk = _period_vals(month)
            q_sh, q_am, q_rk = _period_vals(quarter)

            has_any = any(v is not None for v in (d_sh, d_am, w_sh, w_am, m_sh, m_am, q_sh, q_am))
            if not has_any:
                continue

            t_date = snap_dates.get(hk_sym) or (as_of.strip()[:10] if as_of else None)
            if not t_date:
                stats["errors"].append(f"stock_connect[{hk_sym}]: 缺少港股快照日期与显式 as_of，已拒写")
                continue
            latest_flag_raw = sc_data.get("latest_daily_data")
            latest_flag = (
                None
                if latest_flag_raw is None
                else (1 if bool(latest_flag_raw) and str(latest_flag_raw) != "0" else 0)
            )
            conn.execute(
                """
                INSERT INTO futu_stock_connect (
                    symbol, trade_date, latest_daily_data,
                    day_shares, day_amount, day_rank,
                    week_shares, week_amount, week_rank,
                    month_shares, month_amount, month_rank,
                    quarter_shares, quarter_amount, quarter_rank,
                    fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol, trade_date) DO UPDATE SET
                    latest_daily_data=excluded.latest_daily_data,
                    day_shares=excluded.day_shares, day_amount=excluded.day_amount, day_rank=excluded.day_rank,
                    week_shares=excluded.week_shares, week_amount=excluded.week_amount, week_rank=excluded.week_rank,
                    month_shares=excluded.month_shares, month_amount=excluded.month_amount, month_rank=excluded.month_rank,
                    quarter_shares=excluded.quarter_shares, quarter_amount=excluded.quarter_amount, quarter_rank=excluded.quarter_rank,
                    fetched_at=excluded.fetched_at
                """,
                (
                    hk_sym, t_date, latest_flag,
                    d_sh, d_am, d_rk,
                    w_sh, w_am, w_rk,
                    m_sh, m_am, m_rk,
                    q_sh, q_am, q_rk,
                    now,
                ),
            )
            stats["stock_connect"] += 1
        except (FutuError, ValueError) as exc:
            stats["errors"].append(f"stock_connect[{hk_sym}]: {type(exc).__name__}({exc})")

    # 4. 海外映射同行一致预期
    for peer_sym in peer_symbols:
        _sync_consensus_one(conn, futu_client, peer_sym, default_date, now, stats)

    return stats


def _sync_consensus_one(
    conn: sqlite3.Connection,
    futu_client: FutuClient,
    symbol: str,
    as_of_date: str,
    now: str,
    stats: dict,
) -> None:
    try:
        data = futu_client.get_analyst_consensus(symbol)
        if not isinstance(data, dict) or not data:
            return
        avg_t = _to_float(data.get("average") if "average" in data else data.get("average_target"), zero_is_none=True)
        hi_t = _to_float(data.get("highest") if "highest" in data else data.get("highest_target"), zero_is_none=True)
        lo_t = _to_float(data.get("lowest") if "lowest" in data else data.get("lowest_target"), zero_is_none=True)
        total = _to_int(data.get("total"))
        rating = _to_int(data.get("rating"), zero_is_none=True)
        num_analysts = _to_int(data.get("num_of_target_analysts"), zero_is_none=True)
        if all(v is None for v in (avg_t, hi_t, lo_t, rating)) and not total:
            return
        market = _market_of(symbol)
        raw_upd_str = str(data.get("update_time_str")).strip() if data.get("update_time_str") else None
        upd_date = _parse_date_str(raw_upd_str, market) or _sec_to_market_date(data.get("update_time"), market)
        stored_upd_str = raw_upd_str or upd_date
        eff_as_of_date = max(as_of_date, upd_date) if (upd_date and len(upd_date) == 10) else as_of_date
        conn.execute(
            """
            INSERT INTO futu_analyst_consensus (
                symbol, as_of_date, update_time_str, rating, total,
                strong_buy, buy, hold, underperform, sell,
                average_target, highest_target, lowest_target,
                num_of_target_analysts, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, as_of_date) DO UPDATE SET
                update_time_str=excluded.update_time_str,
                rating=excluded.rating,
                total=excluded.total,
                strong_buy=excluded.strong_buy,
                buy=excluded.buy,
                hold=excluded.hold,
                underperform=excluded.underperform,
                sell=excluded.sell,
                average_target=excluded.average_target,
                highest_target=excluded.highest_target,
                lowest_target=excluded.lowest_target,
                num_of_target_analysts=excluded.num_of_target_analysts,
                fetched_at=excluded.fetched_at
            """,
            (
                symbol,
                eff_as_of_date,
                stored_upd_str,
                rating,
                total,
                _to_float(data.get("strong_buy")),
                _to_float(data.get("buy")),
                _to_float(data.get("hold")),
                _to_float(data.get("underperform")),
                _to_float(data.get("sell")),
                avg_t,
                hi_t,
                lo_t,
                num_analysts,
                now,
            ),
        )
        stats["consensus"] += 1
    except (FutuError, ValueError) as exc:
        stats["errors"].append(f"consensus[{symbol}]: {type(exc).__name__}({exc})")


def _existing_futu_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'futu_%'"
    ).fetchall()
    return {r[0] for r in rows}


def _age_days(trade_date: str | None, as_of: str) -> int | None:
    if not trade_date or not as_of:
        return None
    try:
        d_td = datetime.fromisoformat(trade_date[:10]).date()
        d_as = datetime.fromisoformat(as_of[:10]).date()
    except ValueError:
        return None
    return (d_as - d_td).days


def _is_market_fresh(market: str, age: int | None) -> bool:
    if age is None or age < 0:
        return False
    if market in ("SH", "SZ", "BJ"):
        return age == 0
    return age <= 3


def _latest_snapshot(conn: sqlite3.Connection, tables: set[str], symbol: str, as_of: str) -> dict | None:
    if "futu_quote_snapshot" not in tables:
        return None
    row = conn.execute(
        """
        SELECT symbol, trade_date, market, name,
               last_price, prev_close_price, open_price, high_price, low_price,
               volume, turnover, turnover_rate, amplitude,
               issued_shares, outstanding_shares, total_market_val, circular_market_val,
               pe_ratio, pe_ttm_ratio, pb_ratio,
               close_price_5day, close_price_20day, close_price_60day,
               highest52weeks_price, lowest52weeks_price,
               sec_status, suspension, data_time_ms
        FROM futu_quote_snapshot
        WHERE symbol=? AND trade_date <= ?
        ORDER BY trade_date DESC
        LIMIT 1
        """,
        (symbol, as_of),
    ).fetchone()
    if row is None:
        return None
    out = dict(row)
    issued = out.get("issued_shares")
    outstanding = out.get("outstanding_shares")
    out["float_ratio_pct"] = (
        round(outstanding / issued * 100.0, 2)
        if (issued is not None and issued > 0 and outstanding is not None and outstanding > 0)
        else None
    )
    age = _age_days(out.get("trade_date"), as_of)
    out["age_days"] = age
    out["is_fresh"] = _is_market_fresh(_market_of(symbol), age)
    return out


def _latest_consensus(
    conn: sqlite3.Connection,
    tables: set[str],
    symbol: str,
    as_of: str,
    ref_price: float | None,
) -> dict | None:
    if "futu_analyst_consensus" not in tables:
        return None
    row = conn.execute(
        """
        SELECT symbol, as_of_date, update_time_str, rating, total,
               strong_buy, buy, hold, underperform, sell,
               average_target, highest_target, lowest_target, num_of_target_analysts
        FROM futu_analyst_consensus
        WHERE symbol=? AND as_of_date <= ? AND (update_time_str IS NULL OR substr(update_time_str, 1, 10) <= ?)
        ORDER BY as_of_date DESC
        LIMIT 1
        """,
        (symbol, as_of, as_of),
    ).fetchone()
    if row is None:
        return None
    out = dict(row)
    avg_t = out.get("average_target")
    out["upside_pct"] = (
        round((avg_t / ref_price - 1.0) * 100.0, 2)
        if (avg_t is not None and ref_price is not None and ref_price > 0)
        else None
    )
    return out


def load_futu_context(
    conn: sqlite3.Connection,
    codes: Sequence[str],
    as_of: str,
    *,
    ah_pairs: dict[str, str] | None = None,
    overseas_peers: Sequence[dict] | None = None,
    a_prices: dict[str, float] | None = None,
    expected_prev_dates: dict[str, str] | None = None,
    trading_dates_by_code: dict[str, Sequence[str]] | None = None,
) -> dict:
    """从 `futu_*` 物理隔离表中读取截至 `as_of` 的增量上下文，缺失或空表时优雅回退。"""
    empty = {
        "has_data": False,
        "stocks": {},
        "cross_market": {"fx": {}, "overseas_peers": []},
    }
    tables = _existing_futu_tables(conn)
    if not tables:
        return empty

    any_row = False
    for tbl in _FUTU_TABLES:
        if tbl in tables:
            cnt = conn.execute(f"SELECT 1 FROM {tbl} LIMIT 1").fetchone()
            if cnt is not None:
                any_row = True
                break
    if not any_row:
        return empty

    # 外汇汇率快照
    fx_map: dict[str, dict] = {}
    for fx_sym, key in (("FX.HKDCNH", "HKDCNH"), ("FX.USDCNH", "USDCNH")):
        fx_snap = _latest_snapshot(conn, tables, fx_sym, as_of)
        if fx_snap and fx_snap.get("last_price") is not None:
            fx_map[key] = {
                "symbol": fx_sym,
                "last_price": fx_snap["last_price"],
                "trade_date": fx_snap["trade_date"],
                "age_days": fx_snap["age_days"],
                "is_fresh": fx_snap["is_fresh"],
            }

    fx_hkdcnh_info = fx_map.get("HKDCNH")
    fx_hkdcnh = (fx_hkdcnh_info or {}).get("last_price")
    fx_hkdcnh_fresh = bool(fx_hkdcnh_info and fx_hkdcnh_info.get("is_fresh"))

    # 海外同行映射
    peer_list: list[dict] = []
    for peer in overseas_peers or []:
        if not isinstance(peer, dict) or not peer.get("symbol"):
            continue
        p_sym = to_futu_symbol(str(peer["symbol"]))
        p_snap = _latest_snapshot(conn, tables, p_sym, as_of)
        if not p_snap:
            continue
        last_p = p_snap.get("last_price")
        cons = _latest_consensus(conn, tables, p_sym, as_of, last_p)
        peer_list.append({
            "symbol": p_sym,
            "name": str(peer.get("name") or p_snap.get("name") or p_sym),
            "role": str(peer.get("role") or ""),
            "trade_date": p_snap["trade_date"],
            "age_days": p_snap["age_days"],
            "is_fresh": p_snap["is_fresh"],
            "last_price": last_p,
            "pct_1d": round(_pct_change(last_p, p_snap.get("prev_close_price")), 2)
            if _pct_change(last_p, p_snap.get("prev_close_price")) is not None
            else None,
            "pct_5d": round(_pct_change(last_p, p_snap.get("close_price_5day")), 2)
            if _pct_change(last_p, p_snap.get("close_price_5day")) is not None
            else None,
            "pct_20d": round(_pct_change(last_p, p_snap.get("close_price_20day")), 2)
            if _pct_change(last_p, p_snap.get("close_price_20day")) is not None
            else None,
            "pct_60d": round(_pct_change(last_p, p_snap.get("close_price_60day")), 2)
            if _pct_change(last_p, p_snap.get("close_price_60day")) is not None
            else None,
            "pe_ttm_ratio": p_snap.get("pe_ttm_ratio"),
            "pb_ratio": p_snap.get("pb_ratio"),
            "total_market_val": p_snap.get("total_market_val"),
            "highest52weeks_price": p_snap.get("highest52weeks_price"),
            "lowest52weeks_price": p_snap.get("lowest52weeks_price"),
            "consensus": cons,
        })

    # 个股增量上下文
    norm_ah = {from_futu_symbol(to_futu_symbol(k)): to_futu_symbol(v) for k, v in (ah_pairs or {}).items() if k and v}
    stocks_ctx: dict[str, dict] = {}
    has_stock_data = False

    # 资金流下界：仅看截至 as_of 近 60 个自然日，彻底屏蔽过期历史行
    try:
        cf_start_iso = (datetime.fromisoformat(as_of[:10]).date() - timedelta(days=60)).isoformat()
    except ValueError:
        cf_start_iso = "0000-01-01"

    for raw_code in codes:
        sym = to_futu_symbol(raw_code)
        code = from_futu_symbol(sym)
        market = _market_of(sym)
        snap = _latest_snapshot(conn, tables, sym, as_of)

        # 资金流最近 20 条（限定近 60 个自然日内）
        cf_ctx = None
        if "futu_capital_flow" in tables:
            cf_rows = conn.execute(
                """
                SELECT trade_date, in_flow, main_in_flow, super_in_flow,
                       big_in_flow, mid_in_flow, sml_in_flow, main_deal_ratio, acc_main_in_flow
                FROM futu_capital_flow
                WHERE symbol=? AND trade_date >= ? AND trade_date <= ?
                ORDER BY trade_date DESC
                LIMIT 20
                """,
                (sym, cf_start_iso, as_of),
            ).fetchall()
            if cf_rows:
                day_1 = dict(cf_rows[0])
                cf_by_date = {r["trade_date"]: r["main_in_flow"] for r in cf_rows}
                td_seq = list((trading_dates_by_code or {}).get(code) or [])
                if td_seq and len(td_seq) >= 5:
                    win5 = td_seq[-5:]
                    vals_5_strict = [cf_by_date.get(d) for d in win5]
                    valid_days_5 = sum(1 for v in vals_5_strict if v is not None)
                    days_5 = 5
                    sum_5d = sum(vals_5_strict) if valid_days_5 == 5 else None
                else:
                    days_5 = min(len(cf_rows), 5)
                    vals_5 = [r["main_in_flow"] for r in cf_rows[:days_5] if r["main_in_flow"] is not None]
                    valid_days_5 = len(vals_5)
                    sum_5d = sum(vals_5) if (days_5 == 5 and valid_days_5 == 5) else None

                if td_seq and len(td_seq) >= 20:
                    win20 = td_seq[-20:]
                    vals_20_strict = [cf_by_date.get(d) for d in win20]
                    valid_days_20 = sum(1 for v in vals_20_strict if v is not None)
                    days_20 = 20
                    sum_20d = sum(vals_20_strict) if valid_days_20 == 20 else None
                else:
                    days_20 = len(cf_rows)
                    vals_20 = [r["main_in_flow"] for r in cf_rows[:days_20] if r["main_in_flow"] is not None]
                    valid_days_20 = len(vals_20)
                    sum_20d = sum(vals_20) if (days_20 == 20 and valid_days_20 == 20) else None

                cf_age = _age_days(day_1["trade_date"], as_of)
                cf_ctx = {
                    "latest_date": day_1["trade_date"],
                    "age_days": cf_age,
                    "is_fresh": _is_market_fresh(market, cf_age),
                    "day_1": day_1,
                    "days_5": days_5,
                    "valid_days_5": valid_days_5,
                    "sum_5d_main_in_flow": sum_5d,
                    "days_20": days_20,
                    "valid_days_20": valid_days_20,
                    "sum_20d_main_in_flow": sum_20d,
                }

        # 筹码分布（取近 2 条用于计算 profit_ratio 日环比，严格校验上一交易日）
        chip_ctx = None
        if "futu_chip_distribution" in tables:
            chip_rows = conn.execute(
                """
                SELECT trade_date, current_price, avg_cost, high_avg_cost, low_avg_cost,
                       profit_ratio, seventy_begin, seventy_end, ninety_begin, ninety_end,
                       interval_overlap, interpretation
                FROM futu_chip_distribution
                WHERE symbol=? AND trade_date <= ?
                ORDER BY trade_date DESC
                LIMIT 2
                """,
                (sym, as_of),
            ).fetchall()
            if chip_rows:
                chip_ctx = dict(chip_rows[0])
                chip_age = _age_days(chip_ctx.get("trade_date"), as_of)
                chip_ctx["age_days"] = chip_age
                chip_ctx["is_fresh"] = _is_market_fresh(market, chip_age)
                prev_chip = dict(chip_rows[1]) if len(chip_rows) >= 2 else None
                prev_td_str = prev_chip["trade_date"] if prev_chip else None
                chip_ctx["prev_trade_date"] = prev_td_str
                curr_pr = chip_ctx.get("profit_ratio")
                prev_pr = prev_chip.get("profit_ratio") if prev_chip else None
                prev_is_adjacent = False
                if prev_td_str:
                    exp_prev = (expected_prev_dates or {}).get(code)
                    if exp_prev:
                        prev_is_adjacent = (prev_td_str == exp_prev)
                    else:
                        gap = _age_days(prev_td_str, chip_ctx["trade_date"])
                        prev_is_adjacent = (gap is not None and 1 <= gap <= 4)
                chip_ctx["profit_ratio_delta_pct"] = (
                    round(curr_pr - prev_pr, 2)
                    if (prev_is_adjacent and curr_pr is not None and prev_pr is not None)
                    else None
                )

        ref_price = (a_prices or {}).get(code)
        if ref_price is None or ref_price <= 0:
            ref_price = snap.get("last_price") if snap else None

        cons_ctx = _latest_consensus(conn, tables, sym, as_of, ref_price)

        # A+H 双市场联合计算
        ah_ctx = None
        hk_sym = norm_ah.get(code)
        if hk_sym:
            hk_snap = _latest_snapshot(conn, tables, hk_sym, as_of)
            sc_row = None
            if "futu_stock_connect" in tables:
                sc_r = conn.execute(
                    """
                    SELECT trade_date, latest_daily_data,
                           day_shares, day_amount, day_rank,
                           week_shares, week_amount, week_rank,
                           month_shares, month_amount, month_rank,
                           quarter_shares, quarter_amount, quarter_rank
                    FROM futu_stock_connect
                    WHERE symbol=? AND trade_date <= ?
                    ORDER BY trade_date DESC
                    LIMIT 1
                    """,
                    (hk_sym, as_of),
                ).fetchone()
                sc_row = dict(sc_r) if sc_r else None
            hk_cons = _latest_consensus(
                conn,
                tables,
                hk_sym,
                as_of,
                hk_snap.get("last_price") if hk_snap else None,
            )
            if hk_snap or sc_row or hk_cons:
                stale_reasons: list[str] = []
                hk_fresh = bool(hk_snap and hk_snap.get("is_fresh"))
                if hk_snap and not hk_fresh:
                    stale_reasons.append(f"港股快照滞后({hk_snap.get('trade_date')})")
                if fx_hkdcnh_info and not fx_hkdcnh_fresh:
                    stale_reasons.append(f"HKDCNH汇率滞后({fx_hkdcnh_info.get('trade_date')})")
                a_snap_fresh = bool(snap and snap.get("is_fresh"))
                ah_pair_fresh = hk_fresh and fx_hkdcnh_fresh

                hk_last = hk_snap.get("last_price") if hk_snap else None
                hk_price_cny = (
                    (hk_last * fx_hkdcnh)
                    if (ah_pair_fresh and hk_last is not None and hk_last > 0 and fx_hkdcnh is not None and fx_hkdcnh > 0)
                    else None
                )
                ah_premium_pct = (
                    ((ref_price / hk_price_cny - 1.0) * 100.0)
                    if (ah_pair_fresh and ref_price is not None and ref_price > 0 and hk_price_cny is not None and hk_price_cny > 0)
                    else None
                )
                a_issued = snap.get("issued_shares") if (snap and a_snap_fresh) else None
                hk_outstanding = hk_snap.get("outstanding_shares") if (hk_snap and hk_fresh) else None
                a_shares = (
                    (a_issued - hk_outstanding)
                    if (
                        ah_pair_fresh
                        and a_snap_fresh
                        and a_issued is not None
                        and a_issued > 0
                        and hk_outstanding is not None
                        and hk_outstanding > 0
                        and a_issued > hk_outstanding
                    )
                    else None
                )
                ah_total_mcap_cny = (
                    (a_shares * ref_price + hk_outstanding * hk_price_cny)
                    if (
                        ah_pair_fresh
                        and a_snap_fresh
                        and a_shares is not None
                        and a_shares > 0
                        and ref_price is not None
                        and ref_price > 0
                        and hk_outstanding is not None
                        and hk_outstanding > 0
                        and hk_price_cny is not None
                        and hk_price_cny > 0
                    )
                    else None
                )
                ah_ctx = {
                    "hk_symbol": hk_sym,
                    "hk_snapshot": hk_snap,
                    "fx_hkdcnh": fx_hkdcnh if fx_hkdcnh_fresh else None,
                    "hk_price_cny": hk_price_cny,
                    "a_price_used": ref_price,
                    "ah_premium_pct": round(ah_premium_pct, 2) if ah_premium_pct is not None else None,
                    "a_shares": a_shares,
                    "hk_shares": hk_outstanding,
                    "ah_total_mcap_cny": ah_total_mcap_cny,
                    "ah_pe_ttm": None,
                    "stock_connect": sc_row,
                    "hk_consensus": hk_cons,
                    "is_fresh": ah_pair_fresh,
                    "stale_reasons": stale_reasons,
                }

        if any(x is not None for x in (snap, cf_ctx, chip_ctx, cons_ctx, ah_ctx)):
            has_stock_data = True
            stocks_ctx[code] = {
                "snapshot": snap,
                "capital_flow": cf_ctx,
                "chip": chip_ctx,
                "consensus": cons_ctx,
                "ah_pair": ah_ctx,
            }

    has_data = bool(has_stock_data or fx_map or peer_list)
    return {
        "has_data": has_data,
        "stocks": stocks_ctx,
        "cross_market": {
            "fx": fx_map,
            "overseas_peers": peer_list,
        },
    }
