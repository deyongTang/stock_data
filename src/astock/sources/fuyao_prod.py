"""生产级同花顺扶摇单一数据源管线、强校验门禁与零噪音 Gemini 简报发布器。

核心铁律：
1. 物理隔离：写入独立洁净库（默认 var/fuyao_prod.db），绝不混入旧爬虫数据；
2. 权威原生：只消费同花顺扶摇原生行情、指数基准、三大财务报表/指标与官方公告解读；
3. 宁缺毋滥：发布前必须通过 validate_prod_snapshot 强校验门禁；任何硬性校验不通过，
   禁止覆盖已有简报文件、禁止发布，并在 fuyao_sync_run 留痕审计。
"""

from __future__ import annotations

import hashlib
import html
import json
import math
import os
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Sequence

from astock.financial.observations import now_local
from astock.sources.fuyao import (
    FuyaoApiError,
    FuyaoClient,
    FuyaoError,
    SHANGHAI_TZ,
    _calc_ma,
    _calc_max_drawdown,
    _calc_return,
    _extract_indicator_map,
    _market_label,
    _normalize_date,
    _to_float_or_none,
    chunked,
    date_to_ms,
    from_thscode,
    ms_to_compact_time,
    ms_to_date,
    ms_to_datetime,
    report_date_to_fuyao_period,
    to_thscode,
)

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")
_ANOMALY_DISCLAIMER_RE = re.compile(r"[（(]\s*免责声明[:：].*?[)）]\s*$", re.DOTALL)

DEFAULT_BENCHMARKS: tuple[tuple[str, str], ...] = (
    ("000300.SH", "沪深300"),
    ("000688.SH", "科创50"),
    ("000001.SH", "上证指数"),
)


class QualityGateError(FuyaoError):
    """生产数据质量门禁未通过，拒绝输出或覆盖简报。"""

    def __init__(self, report: dict):
        errors = report.get("errors") or []
        summary = "；".join(errors[:5]) if errors else "未知校验错误"
        super().__init__(f"生产数据质量门禁未通过（共 {len(errors)} 项错误）：{summary}")
        self.report = report


def default_prod_schema_path() -> Path:
    return Path(__file__).resolve().parents[3] / "schema_fuyao.sql"


def default_prod_db_path() -> Path:
    return Path(__file__).resolve().parents[3] / "var" / "fuyao_prod.db"


def init_prod_db(db_path: Path, schema_path: Path | None = None) -> sqlite3.Connection:
    """初始化并返回启用外键与 WAL 的洁净生产库连接。"""
    schema_file = schema_path or default_prod_schema_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(schema_file.read_text(encoding="utf-8"))
    return conn


def _to_int_or_none(value) -> int | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        num = float(value)
        if not math.isfinite(num):
            return None
        return int(num)
    except (TypeError, ValueError):
        return None


def _strip_html(raw: str | None) -> str:
    if not raw:
        return ""
    unescaped = html.unescape(str(raw))
    no_tags = _HTML_TAG_RE.sub(" ", unescaped)
    return _SPACE_RE.sub(" ", no_tags).strip()


def _clean_anomaly_text(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = _ANOMALY_DISCLAIMER_RE.sub("", str(raw)).strip()
    cleaned = _SPACE_RE.sub(" ", cleaned).strip()
    return cleaned or None


def sync_prod_corporate_actions(
    conn: sqlite3.Connection,
    client: FuyaoClient,
    codes: Sequence[str],
) -> dict:
    """同步除权除息与每股现金分红记录（官方复权因子接口）。"""
    thscodes = list(dict.fromkeys(to_thscode(c) for c in codes))
    now = now_local()
    total_rows = 0
    skipped: list[str] = []

    for ths in thscodes:
        code = from_thscode(ths)
        try:
            data = client.get(
                "/api/a-share/corporate-actions/adjustment-factors",
                params={"thscode": ths},
            )
        except FuyaoApiError as exc:
            if exc.code in (3001, 3002):
                skipped.append(code)
                continue
            raise

        rows = []
        for item in data.get("item") or []:
            if not isinstance(item, dict):
                continue
            ex_ms = item.get("ex_date_ms")
            if ex_ms is None:
                continue
            ex_date = ms_to_date(int(ex_ms))
            div_ps = _to_float_or_none(item.get("dividend_per_share"))
            bonus_ps = _to_float_or_none(item.get("per_share_bonus"))
            rows.append((code, ex_date, div_ps, bonus_ps, now))

        if rows:
            conn.executemany(
                """
                INSERT INTO fuyao_corporate_action (
                    code, ex_date, dividend_per_share, per_share_bonus, fetched_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(code, ex_date) DO UPDATE SET
                    dividend_per_share=excluded.dividend_per_share,
                    per_share_bonus=excluded.per_share_bonus,
                    fetched_at=excluded.fetched_at
                """,
                rows,
            )
            total_rows += len(rows)

    return {"rows": total_rows, "skipped": skipped}


def sync_prod_market_sentiment(
    conn: sqlite3.Connection,
    client: FuyaoClient,
    trade_date: str | None = None,
) -> dict:
    """同步全市场涨停统计与封板率情绪温度计。"""
    params = {"date": _normalize_date(trade_date).isoformat()} if trade_date else {}
    try:
        data = client.get("/api/a-share/special-data/limit-up-statistics", params=params)
    except FuyaoApiError as exc:
        if exc.code in (3001, 3002):
            return {"rows": 0, "trade_date": None, "skipped": True}
        raise

    raw_date = data.get("trade_date") or params.get("date")
    if not raw_date:
        return {"rows": 0, "trade_date": None, "skipped": False}
    t_date = str(raw_date).strip()[:10]
    seal_rate = _to_float_or_none(data.get("seal_rate"))
    limit_up_count = _to_int_or_none(data.get("limit_up_stock_count"))
    open_count = _to_int_or_none(data.get("open_stock_count"))
    touched_count = _to_int_or_none(data.get("touched_limit_up_stock_count"))

    board_nums = [
        _to_int_or_none(b.get("board_num"))
        for b in (data.get("exact_boards") or [])
        if isinstance(b, dict) and b.get("board_num") is not None
    ]
    valid_board_nums = [n for n in board_nums if n is not None]
    max_board = max(valid_board_nums) if valid_board_nums else None

    raw_json = json.dumps(data, ensure_ascii=False)
    now = now_local()
    conn.execute(
        """
        INSERT INTO fuyao_market_sentiment (
            trade_date, seal_rate, limit_up_count, open_count,
            touched_count, max_consecutive_board, raw_json, fetched_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(trade_date) DO UPDATE SET
            seal_rate=excluded.seal_rate,
            limit_up_count=excluded.limit_up_count,
            open_count=excluded.open_count,
            touched_count=excluded.touched_count,
            max_consecutive_board=excluded.max_consecutive_board,
            raw_json=excluded.raw_json,
            fetched_at=excluded.fetched_at
        """,
        (t_date, seal_rate, limit_up_count, open_count, touched_count, max_board, raw_json, now),
    )
    return {
        "rows": 1,
        "trade_date": t_date,
        "seal_rate": seal_rate,
        "limit_up_count": limit_up_count,
        "max_consecutive_board": max_board,
    }


def sync_prod_special_signals(
    conn: sqlite3.Connection,
    client: FuyaoClient,
    codes: Sequence[str],
    latest_trade_date: str | None = None,
) -> dict:
    """同步个股异动归因、同花顺热股排名趋势与龙虎榜机构明细。"""
    thscodes = list(dict.fromkeys(to_thscode(c) for c in codes))
    if latest_trade_date:
        end_d = _normalize_date(latest_trade_date)
    else:
        max_row = conn.execute("SELECT MAX(trade_date) FROM fuyao_daily_quote").fetchone()
        end_d = _normalize_date(max_row[0]) if (max_row and max_row[0]) else datetime.now(SHANGHAI_TZ).date()

    end_iso = end_d.isoformat()
    start_iso = (end_d - timedelta(days=14)).isoformat()
    now = now_local()

    known_codes = {
        r[0] for r in conn.execute("SELECT code FROM fuyao_stock_basic").fetchall()
    }

    anomaly_rows = 0
    for batch in chunked(thscodes, 50):
        try:
            data = client.get(
                "/api/a-share/special-data/anomaly-analysis-stock",
                params={"thscodes": ",".join(batch)},
            )
        except FuyaoApiError as exc:
            if exc.code in (3001, 3002):
                continue
            raise
        t_date = ms_to_date(int(data["timestamp"])) if data.get("timestamp") is not None else end_iso
        for item in data.get("item") or []:
            if not isinstance(item, dict) or not item.get("thscode"):
                continue
            code = from_thscode(str(item["thscode"]))
            if code not in known_codes:
                continue
            tag_name = str(item["tag_name"]).strip() if item.get("tag_name") else None
            content = _clean_anomaly_text(item.get("analysis_content"))
            kw_list = item.get("keyword_list")
            keywords_json = json.dumps(kw_list, ensure_ascii=False) if isinstance(kw_list, list) else None
            conn.execute(
                """
                INSERT INTO fuyao_stock_anomaly (
                    code, trade_date, tag_name, analysis_content, keywords_json, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(code, trade_date) DO UPDATE SET
                    tag_name=excluded.tag_name,
                    analysis_content=excluded.analysis_content,
                    keywords_json=excluded.keywords_json,
                    fetched_at=excluded.fetched_at
                """,
                (code, t_date, tag_name, content, keywords_json, now),
            )
            anomaly_rows += 1

    hot_rows = 0
    lhb_rows = 0
    for ths in thscodes:
        code = from_thscode(ths)
        if code not in known_codes:
            continue

        try:
            h_data = client.get(
                "/api/a-share/special-data/hot-stock-rank-trend",
                params={"thscode": ths, "start_date": start_iso, "end_date": end_iso},
            )
            batch_hot = []
            for item in h_data.get("item") or []:
                if not isinstance(item, dict):
                    continue
                d_str = str(item.get("date") or "").strip()[:10]
                if not d_str and item.get("date_ms") is not None:
                    d_str = ms_to_date(int(item["date_ms"]))
                rank_val = _to_int_or_none(item.get("rank"))
                if not d_str or rank_val is None:
                    continue
                batch_hot.append((code, d_str, rank_val, now))
            if batch_hot:
                conn.executemany(
                    """
                    INSERT INTO fuyao_hot_rank (code, trade_date, rank, fetched_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(code, trade_date) DO UPDATE SET
                        rank=excluded.rank,
                        fetched_at=excluded.fetched_at
                    """,
                    batch_hot,
                )
                hot_rows += len(batch_hot)
        except FuyaoApiError as exc:
            if exc.code not in (3001, 3002):
                raise

        try:
            l_data = client.get(
                "/api/a-share/special-data/dragon-tiger-stock-institution",
                params={"thscode": ths, "date": end_iso},
            )
            l_date = str(l_data.get("trade_date") or end_iso).strip()[:10]
            for item in l_data.get("item") or []:
                if not isinstance(item, dict):
                    continue
                raw_range = item.get("range_days")
                if raw_range is None:
                    raw_range = item.get("range")
                range_days = _to_int_or_none(raw_range)
                if range_days is None:
                    range_days = 1
                conn.execute(
                    """
                    INSERT INTO fuyao_dragon_tiger (
                        code, trade_date, range_days,
                        org_buy_value, org_sell_value, org_net_value,
                        org_buy_num, org_sell_num, org_net_rate,
                        raw_json, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(code, trade_date, range_days) DO UPDATE SET
                        org_buy_value=excluded.org_buy_value,
                        org_sell_value=excluded.org_sell_value,
                        org_net_value=excluded.org_net_value,
                        org_buy_num=excluded.org_buy_num,
                        org_sell_num=excluded.org_sell_num,
                        org_net_rate=excluded.org_net_rate,
                        raw_json=excluded.raw_json,
                        fetched_at=excluded.fetched_at
                    """,
                    (
                        code,
                        l_date,
                        range_days,
                        _to_float_or_none(item.get("org_buy_value")),
                        _to_float_or_none(item.get("org_sell_value")),
                        _to_float_or_none(item.get("org_net_value")),
                        _to_int_or_none(item.get("org_buy_num")),
                        _to_int_or_none(item.get("org_sell_num")),
                        _to_float_or_none(item.get("org_net_rate")),
                        json.dumps(item, ensure_ascii=False),
                        now,
                    ),
                )
                lhb_rows += 1
        except FuyaoApiError as exc:
            if exc.code not in (3001, 3002):
                raise

    return {"anomalies": anomaly_rows, "hot_ranks": hot_rows, "dragon_tiger": lhb_rows}


def sync_prod_filtered_news(
    conn: sqlite3.Connection,
    client: FuyaoClient,
    codes: Sequence[str],
    *,
    size: int = 20,
) -> dict:
    """同步严格去噪的个股资讯（仅保留标题直指股票名称或 6 位代码的条目）。"""
    thscodes = list(dict.fromkeys(to_thscode(c) for c in codes))
    req_size = max(1, min(100, int(size)))
    now = now_local()
    saved = 0
    filtered_out = 0

    for ths in thscodes:
        code = from_thscode(ths)
        basic = conn.execute("SELECT name FROM fuyao_stock_basic WHERE code=?", (code,)).fetchone()
        if basic is None:
            continue
        stock_name = str(basic["name"] or "").strip()
        try:
            data = client.get(
                "/api/news/stock/timeline-list",
                params={"thscode": ths, "offset": "first", "size": req_size},
            )
        except FuyaoApiError as exc:
            if exc.code in (3001, 3002):
                continue
            raise

        for item in data.get("items") or []:
            if not isinstance(item, dict):
                continue
            title = _strip_html(item.get("title"))
            if not title:
                continue
            if not ((stock_name and stock_name in title) or (code in title)):
                filtered_out += 1
                continue
            summary = _strip_html(item.get("summary")) or None
            pub_ms = item.get("publish_time_ms")
            pub_time = ms_to_datetime(int(pub_ms)) if pub_ms is not None else None
            source = str(item.get("source")).strip() if item.get("source") else None
            raw_url = str(item.get("jump_url") or "").strip()
            url = raw_url or f"fuyao://news/{code}/{item.get('id') or title}"
            cur = conn.execute(
                """
                INSERT INTO fuyao_stock_news (
                    url, code, title, summary, publish_time, source, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(url) DO NOTHING
                """,
                (url, code, title, summary, pub_time, source, now),
            )
            saved += cur.rowcount

    return {"saved": saved, "filtered_out": filtered_out}


def _extract_notice_interpretation(detail: dict) -> tuple[str | None, str | None, str | None]:
    """从 /api/news/notice/detail 响应中提取 (notice_type, report_period, interpretation_text)。"""
    if not isinstance(detail, dict):
        return None, None, None
    report_period = detail.get("report_period")
    notice_type: str | None = None
    parts: list[str] = []

    summary = detail.get("summary")
    if isinstance(summary, dict):
        notice_type = summary.get("notice_type")
        for item in summary.get("items") or []:
            if not isinstance(item, dict):
                continue
            title = _strip_html(item.get("title"))
            content = _strip_html(item.get("content"))
            if title and content:
                parts.append(f"【{title}】{content}")
            elif content:
                parts.append(content)
            elif title:
                parts.append(title)

    monthly = detail.get("monthly_report_interpretation")
    if not parts and isinstance(monthly, dict):
        notice_type = notice_type or monthly.get("notice_type")
        summary_text = _strip_html(monthly.get("summary_html"))
        if summary_text:
            parts.append(summary_text)
        for finding in monthly.get("findings") or []:
            if not isinstance(finding, dict):
                continue
            f_title = _strip_html(finding.get("title"))
            block_texts = []
            for block in finding.get("blocks") or []:
                if not isinstance(block, dict):
                    continue
                sub = _strip_html(block.get("sub_title"))
                body = _strip_html(block.get("content_html"))
                if sub and body:
                    block_texts.append(f"{sub}：{body}")
                elif body:
                    block_texts.append(body)
            if f_title and block_texts:
                parts.append(f"【{f_title}】{' '.join(block_texts)}")
            elif block_texts:
                parts.append(" ".join(block_texts))

    interpretation = "；".join(parts).strip() if parts else None
    if interpretation and len(interpretation) > 800:
        interpretation = interpretation[:797].rstrip() + "..."
    return notice_type, report_period, interpretation


def sync_prod_basic_and_boards(
    conn: sqlite3.Connection,
    client: FuyaoClient,
    codes: Sequence[str],
) -> dict:
    """同步标的基础信息（名称、上市日）与同花顺行业/概念板块，返回发现的行业指数列表。"""
    thscodes = list(dict.fromkeys(to_thscode(c) for c in codes))
    now = now_local()

    for ths in thscodes:
        code = from_thscode(ths)
        data = client.get("/api/meta/tickers/search", params={"q": code, "limit": 5})
        items = data.get("item") or data.get("items") or []
        match = None
        for item in items:
            if isinstance(item, dict) and str(item.get("ticker", "")).strip() == code:
                match = item
                break
        if match is None:
            continue
        name = str(match.get("name") or code).strip()
        raw_list_date = match.get("list_date")
        list_date = str(raw_list_date).strip()[:10] if raw_list_date else None
        conn.execute(
            """
            INSERT INTO fuyao_stock_basic (code, thscode, name, market, list_date, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                thscode=excluded.thscode,
                name=excluded.name,
                market=excluded.market,
                list_date=COALESCE(excluded.list_date, fuyao_stock_basic.list_date),
                updated_at=excluded.updated_at
            """,
            (code, ths, name, _market_label(code), list_date, now),
        )

    boards_written = 0
    discovered_industries: dict[str, str] = {}

    for batch in chunked(thscodes, 100):
        data = client.get(
            "/api/a-share-index/constituents/ths-index-list-by-stock",
            params={"thscode": ",".join(batch)},
        )
        for group in data.get("item") or []:
            if not isinstance(group, dict) or not group.get("thscode"):
                continue
            code = from_thscode(str(group["thscode"]))
            index_list = group.get("index_list") or []
            rows = []
            ind_code = ind_name = None
            for idx in index_list:
                if not isinstance(idx, dict):
                    continue
                b_code = idx.get("thscode")
                b_name = idx.get("name")
                b_type = idx.get("type")
                if not b_code or not b_name:
                    continue
                rows.append((code, str(b_code), str(b_name), str(b_type) if b_type else None, now))
                if b_type == "industry" and ind_code is None:
                    ind_code = str(b_code)
                    ind_name = str(b_name)
                    discovered_industries[ind_code] = ind_name
            if rows:
                conn.executemany(
                    """
                    INSERT INTO fuyao_stock_board (code, board_code, board_name, board_type, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(code, board_code) DO UPDATE SET
                        board_name=excluded.board_name,
                        board_type=excluded.board_type,
                        updated_at=excluded.updated_at
                    """,
                    rows,
                )
                boards_written += len(rows)
            if ind_code and ind_name:
                conn.execute(
                    """
                    UPDATE fuyao_stock_basic
                    SET industry_code=?, industry_name=?, updated_at=?
                    WHERE code=?
                    """,
                    (ind_code, ind_name, now, code),
                )

    return {
        "codes": len(thscodes),
        "boards": boards_written,
        "industry_indices": list(discovered_industries.items()),
    }


def sync_prod_daily_quotes(
    conn: sqlite3.Connection,
    client: FuyaoClient,
    codes: Sequence[str],
    start_date: str,
    end_date: str,
) -> dict:
    """拉取固定前复权（forward）日线行情，写入 fuyao_daily_quote。"""
    start_d = _normalize_date(start_date)
    end_d = _normalize_date(end_date)
    if end_d < start_d:
        raise ValueError("结束日期不能早于起始日期")

    start_iso = start_d.isoformat()
    end_iso = end_d.isoformat()
    context_start_iso = (start_d - timedelta(days=45)).isoformat()
    start_ms = date_to_ms(context_start_iso, end_of_day=False)
    end_ms = date_to_ms(end_iso, end_of_day=True)

    thscodes = list(dict.fromkeys(to_thscode(c) for c in codes))
    now = now_local()
    total_rows = 0

    for batch in chunked(thscodes, 10):
        data = client.get(
            "/api/a-share/prices/historical-batch",
            params={
                "thscodes": ",".join(batch),
                "interval": "1d",
                "start": start_ms,
                "end": end_ms,
                "adjust": "forward",
            },
        )
        returned = {
            str(g["thscode"]).upper(): g.get("item") or []
            for g in (data.get("item") or [])
            if isinstance(g, dict) and g.get("thscode")
        }

        for ths in batch:
            code = from_thscode(ths)
            bars = returned.get(ths) or []
            sorted_bars = sorted(bars, key=lambda b: b.get("date_ms") or 0)
            rows = []
            prev_close: float | None = None
            for bar in sorted_bars:
                d_ms = bar.get("date_ms")
                if d_ms is None:
                    continue
                t_date = ms_to_date(int(d_ms))
                open_p = _to_float_or_none(bar.get("open_price"))
                close_p = _to_float_or_none(bar.get("close_price"))
                high_p = _to_float_or_none(bar.get("high_price"))
                low_p = _to_float_or_none(bar.get("low_price"))
                vol_shares = _to_float_or_none(bar.get("volume"))
                vol_lots = round(vol_shares / 100.0, 2) if vol_shares is not None else None
                amt_yuan = _to_float_or_none(bar.get("turnover"))

                if prev_close is not None and prev_close > 0 and close_p is not None:
                    change = round(close_p - prev_close, 4)
                    pct_change = round((close_p - prev_close) / prev_close * 100.0, 2)
                    amplitude = (
                        round((high_p - low_p) / prev_close * 100.0, 2)
                        if (high_p is not None and low_p is not None)
                        else None
                    )
                else:
                    change = pct_change = amplitude = None

                if start_iso <= t_date <= end_iso:
                    rows.append((
                        code, t_date, open_p, close_p, high_p, low_p,
                        vol_shares, vol_lots, amt_yuan, change, pct_change, amplitude,
                        "forward", now,
                    ))
                if close_p is not None:
                    prev_close = close_p

            if rows:
                conn.executemany(
                    """
                    INSERT INTO fuyao_daily_quote (
                        code, trade_date, open, close, high, low,
                        volume_shares, volume_lots, amount_yuan,
                        change, pct_change, amplitude, adjust, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(code, trade_date) DO UPDATE SET
                        open=excluded.open, close=excluded.close, high=excluded.high, low=excluded.low,
                        volume_shares=excluded.volume_shares, volume_lots=excluded.volume_lots,
                        amount_yuan=excluded.amount_yuan, change=excluded.change,
                        pct_change=excluded.pct_change, amplitude=excluded.amplitude,
                        adjust=excluded.adjust, fetched_at=excluded.fetched_at
                    """,
                    rows,
                )
                total_rows += len(rows)

    return {"rows": total_rows}


def sync_prod_index_quotes(
    conn: sqlite3.Connection,
    client: FuyaoClient,
    indices: Sequence[tuple[str, str]],
    start_date: str,
    end_date: str,
) -> dict:
    """批量拉取市场基准与同花顺行业指数日线行情，写入 fuyao_index_quote。"""
    unique: dict[str, str] = {}
    for ths, name in indices:
        cleaned = str(ths).strip().upper()
        if cleaned and cleaned not in unique:
            unique[cleaned] = str(name).strip() or cleaned

    if not unique:
        return {"rows": 0, "indices": 0}

    start_d = _normalize_date(start_date)
    end_d = _normalize_date(end_date)
    start_iso = start_d.isoformat()
    end_iso = end_d.isoformat()
    context_start_iso = (start_d - timedelta(days=45)).isoformat()
    start_ms = date_to_ms(context_start_iso, end_of_day=False)
    end_ms = date_to_ms(end_iso, end_of_day=True)

    now = now_local()
    total_rows = 0
    synced_indices = 0
    skipped: list[str] = []

    for batch in chunked(list(unique.keys()), 10):
        try:
            data = client.get(
                "/api/a-share-index/prices/historical-batch",
                params={
                    "thscodes": ",".join(batch),
                    "interval": "1d",
                    "start": start_ms,
                    "end": end_ms,
                },
            )
        except FuyaoApiError as exc:
            if exc.code in (3001, 3002, 3004):
                skipped.extend(batch)
                continue
            raise

        returned = {
            str(g["thscode"]).upper(): g.get("item") or []
            for g in (data.get("item") or [])
            if isinstance(g, dict) and g.get("thscode")
        }

        for ths in batch:
            bars = returned.get(ths) or []
            if not bars:
                skipped.append(ths)
                continue
            sorted_bars = sorted(bars, key=lambda b: b.get("date_ms") or 0)
            rows = []
            prev_close: float | None = None
            idx_name = unique[ths]
            for bar in sorted_bars:
                d_ms = bar.get("date_ms")
                if d_ms is None:
                    continue
                t_date = ms_to_date(int(d_ms))
                open_p = _to_float_or_none(bar.get("open_price"))
                close_p = _to_float_or_none(bar.get("close_price"))
                high_p = _to_float_or_none(bar.get("high_price"))
                low_p = _to_float_or_none(bar.get("low_price"))
                vol = _to_float_or_none(bar.get("volume"))
                amt = _to_float_or_none(bar.get("turnover"))
                pct = (
                    round((close_p - prev_close) / prev_close * 100.0, 2)
                    if (prev_close is not None and prev_close > 0 and close_p is not None)
                    else None
                )
                if start_iso <= t_date <= end_iso:
                    rows.append((ths, idx_name, t_date, open_p, close_p, high_p, low_p, vol, amt, pct, now))
                if close_p is not None:
                    prev_close = close_p

            if rows:
                conn.executemany(
                    """
                    INSERT INTO fuyao_index_quote (
                        thscode, index_name, trade_date, open, close, high, low,
                        volume, amount_yuan, pct_change, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(thscode, trade_date) DO UPDATE SET
                        index_name=excluded.index_name,
                        open=excluded.open, close=excluded.close, high=excluded.high, low=excluded.low,
                        volume=excluded.volume, amount_yuan=excluded.amount_yuan,
                        pct_change=excluded.pct_change, fetched_at=excluded.fetched_at
                    """,
                    rows,
                )
                total_rows += len(rows)
                synced_indices += 1

    return {"rows": total_rows, "indices": synced_indices, "skipped": skipped}


def sync_prod_valuations(
    conn: sqlite3.Connection,
    client: FuyaoClient,
    codes: Sequence[str],
) -> dict:
    """同步全部 5 项权威估值快照（PE-TTM/PE-MRQ/PB-MRQ/PS-TTM/PCF-TTM）。"""
    thscodes = list(dict.fromkeys(to_thscode(c) for c in codes))
    now = now_local()
    val_map: dict[str, dict] = {}
    price_map: dict[str, dict] = {}
    val_ts = price_ts = None

    for batch in chunked(thscodes, 100):
        v_data = client.get("/api/a-share/valuations/snapshot", params={"thscodes": ",".join(batch)})
        if v_data.get("timestamp") is not None:
            val_ts = int(v_data["timestamp"])
        for item in v_data.get("item") or []:
            if isinstance(item, dict) and item.get("thscode"):
                val_map[str(item["thscode"]).upper()] = item

        p_data = client.get("/api/a-share/prices/snapshot", params={"thscodes": ",".join(batch)})
        if p_data.get("timestamp") is not None:
            price_ts = int(p_data["timestamp"])
        for item in p_data.get("item") or []:
            if isinstance(item, dict) and item.get("thscode"):
                price_map[str(item["thscode"]).upper()] = item

    ref_ts = price_ts or val_ts
    written = 0
    if ref_ts is None:
        return {"rows": 0}

    trade_date = ms_to_date(ref_ts)
    quote_time = ms_to_compact_time(ref_ts)

    for ths in thscodes:
        v = val_map.get(ths)
        if not v:
            continue
        code = from_thscode(ths)
        p = price_map.get(ths) or {}
        conn.execute(
            """
            INSERT INTO fuyao_valuation_snapshot (
                code, trade_date, quote_time, close,
                pe_ttm, pe_mrq, pb_mrq, ps_ttm, pcf_ttm, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(code, trade_date) DO UPDATE SET
                quote_time=excluded.quote_time,
                close=COALESCE(excluded.close, fuyao_valuation_snapshot.close),
                pe_ttm=excluded.pe_ttm,
                pe_mrq=excluded.pe_mrq,
                pb_mrq=excluded.pb_mrq,
                ps_ttm=excluded.ps_ttm,
                pcf_ttm=excluded.pcf_ttm,
                fetched_at=excluded.fetched_at
            """,
            (
                code,
                trade_date,
                quote_time,
                _to_float_or_none(p.get("last_price")),
                _to_float_or_none(v.get("pe_ttm")),
                _to_float_or_none(v.get("pe_mrq")),
                _to_float_or_none(v.get("pb_mrq")),
                _to_float_or_none(v.get("ps_ttm")),
                _to_float_or_none(v.get("pcf_ttm")),
                now,
            ),
        )
        written += 1

    return {"rows": written, "trade_date": trade_date}


def sync_prod_financials(
    conn: sqlite3.Connection,
    client: FuyaoClient,
    codes: Sequence[str],
    *,
    limit: int = 4,
) -> dict:
    """合并同步三大官方报表（利润表/资产负债表/现金流量表）及官方财务指标。"""
    thscodes = list(dict.fromkeys(to_thscode(c) for c in codes))
    req_limit = max(1, min(20, int(limit)))
    now = now_local()

    merged: dict[tuple[str, str], dict] = {}

    def _entry(code: str, report_date: str) -> dict:
        key = (code, report_date)
        if key not in merged:
            merged[key] = {
                "code": code,
                "report_date": report_date,
                "disclosure_date": None,
                "fiscal_year": None,
                "fiscal_period": None,
                "operating_income": None,
                "operating_costs": None,
                "rd_expenses": None,
                "operating_profit": None,
                "net_profit": None,
                "parent_net_profit": None,
                "basic_eps": None,
                "assets_total": None,
                "total_current_assets": None,
                "cash": None,
                "accounts_receivable": None,
                "total_debt": None,
                "holder_equity_total": None,
                "act_cash_flow_net": None,
                "invest_cash_flow_net": None,
                "financing_cash_flow_net": None,
                "capex_cash": None,
                "dividends_paid_cash": None,
                "roe_weighted": None,
                "gross_margin": None,
                "net_margin": None,
                "debt_ratio": None,
                "revenue_yoy": None,
                "net_profit_yoy": None,
                "current_ratio": None,
            }
        return merged[key]

    def _apply_common(rec: dict, stmt: dict, period_end_ms: int) -> None:
        if stmt.get("fiscal_year") is not None and rec["fiscal_year"] is None:
            rec["fiscal_year"] = int(stmt["fiscal_year"])
        if stmt.get("fiscal_period") and rec["fiscal_period"] is None:
            rec["fiscal_period"] = str(stmt["fiscal_period"])
        r_ms = stmt.get("report_date_ms")
        if r_ms is not None and int(r_ms) >= int(period_end_ms) and rec["disclosure_date"] is None:
            rec["disclosure_date"] = ms_to_date(int(r_ms))

    for batch in chunked(thscodes, 10):
        params = {"thscodes": ",".join(batch), "period": "quarterly", "limit": req_limit}

        inc = client.get("/api/a-share/financials/income-statements-batch", params=params)
        for group in inc.get("item") or []:
            if not isinstance(group, dict) or not group.get("thscode"):
                continue
            code = from_thscode(str(group["thscode"]))
            for stmt in group.get("item") or []:
                p_ms = stmt.get("period_end_ms") or stmt.get("report_date_ms")
                if p_ms is None:
                    continue
                rec = _entry(code, ms_to_date(int(p_ms)))
                _apply_common(rec, stmt, int(p_ms))
                rec["operating_income"] = _to_float_or_none(stmt.get("operating_income"))
                rec["operating_costs"] = _to_float_or_none(stmt.get("operating_costs"))
                rec["rd_expenses"] = _to_float_or_none(stmt.get("research_and_development_expenses"))
                rec["operating_profit"] = _to_float_or_none(stmt.get("operating_profit"))
                rec["net_profit"] = _to_float_or_none(stmt.get("net_profit"))
                rec["parent_net_profit"] = _to_float_or_none(stmt.get("parent_holder_net_profit"))
                rec["basic_eps"] = _to_float_or_none(stmt.get("basic_eps"))

        bal = client.get("/api/a-share/financials/balance-sheets-batch", params=params)
        for group in bal.get("item") or []:
            if not isinstance(group, dict) or not group.get("thscode"):
                continue
            code = from_thscode(str(group["thscode"]))
            for stmt in group.get("item") or []:
                p_ms = stmt.get("period_end_ms") or stmt.get("report_date_ms")
                if p_ms is None:
                    continue
                rec = _entry(code, ms_to_date(int(p_ms)))
                _apply_common(rec, stmt, int(p_ms))
                rec["assets_total"] = _to_float_or_none(stmt.get("assets_total"))
                rec["total_current_assets"] = _to_float_or_none(stmt.get("total_current_assets"))
                rec["cash"] = _to_float_or_none(stmt.get("cash"))
                rec["accounts_receivable"] = _to_float_or_none(stmt.get("accounts_receivable"))
                rec["total_debt"] = _to_float_or_none(stmt.get("total_debt"))
                rec["holder_equity_total"] = _to_float_or_none(stmt.get("holder_equity_total"))

        cf = client.get("/api/a-share/financials/cash-flow-statements-batch", params=params)
        for group in cf.get("item") or []:
            if not isinstance(group, dict) or not group.get("thscode"):
                continue
            code = from_thscode(str(group["thscode"]))
            for stmt in group.get("item") or []:
                p_ms = stmt.get("period_end_ms") or stmt.get("report_date_ms")
                if p_ms is None:
                    continue
                rec = _entry(code, ms_to_date(int(p_ms)))
                _apply_common(rec, stmt, int(p_ms))
                rec["act_cash_flow_net"] = _to_float_or_none(stmt.get("act_cash_flow_net"))
                rec["invest_cash_flow_net"] = _to_float_or_none(stmt.get("invest_cash_flow_net"))
                rec["financing_cash_flow_net"] = _to_float_or_none(stmt.get("financing_cash_flow_net"))
                rec["capex_cash"] = _to_float_or_none(stmt.get("pay_fixed_assets_etc_cash"))
                rec["dividends_paid_cash"] = _to_float_or_none(stmt.get("pay_dividends_profits_interest_cash"))

    indicator_errors = 0
    for (code, report_date), rec in merged.items():
        fuyao_period = report_date_to_fuyao_period(report_date)
        if fuyao_period is not None:
            try:
                ind_data = client.get(
                    "/api/a-share/financials/indicators",
                    params={"thscode": to_thscode(code), "report": fuyao_period},
                )
                ind_map = _extract_indicator_map(ind_data)
                rec["roe_weighted"] = ind_map.get("index_weighted_avg_roe")
                rec["gross_margin"] = ind_map.get("sale_gross_margin")
                rec["net_margin"] = ind_map.get("sale_net_interest_ratio")
                rec["debt_ratio"] = ind_map.get("assets_debt_ratio")
                rev_yoy = ind_map.get("calculate_operating_income_yoy_growth_ratio")
                if rev_yoy is None:
                    rev_yoy = ind_map.get("operating_income_yoy_growth_ratio")
                rec["revenue_yoy"] = rev_yoy

                np_yoy = ind_map.get("calculate_parent_holder_net_profit_yoy_growth_ratio")
                if np_yoy is None:
                    np_yoy = ind_map.get("net_profit_yoy_growth_ratio")
                rec["net_profit_yoy"] = np_yoy
                rec["current_ratio"] = ind_map.get("current_ratio")
            except FuyaoApiError as exc:
                if exc.code in (3001, 3002, 5002, 5003):
                    indicator_errors += 1
                else:
                    raise

        conn.execute(
            """
            INSERT INTO fuyao_financial_statement (
                code, report_date, disclosure_date, fiscal_year, fiscal_period,
                operating_income, operating_costs, rd_expenses, operating_profit,
                net_profit, parent_net_profit, basic_eps,
                assets_total, total_current_assets, cash, accounts_receivable,
                total_debt, holder_equity_total,
                act_cash_flow_net, invest_cash_flow_net, financing_cash_flow_net,
                capex_cash, dividends_paid_cash,
                roe_weighted, gross_margin, net_margin, debt_ratio,
                revenue_yoy, net_profit_yoy, current_ratio, fetched_at
            ) VALUES (
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?,
                ?, ?, ?,
                ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?
            )
            ON CONFLICT(code, report_date) DO UPDATE SET
                disclosure_date=COALESCE(excluded.disclosure_date, fuyao_financial_statement.disclosure_date),
                fiscal_year=COALESCE(excluded.fiscal_year, fuyao_financial_statement.fiscal_year),
                fiscal_period=COALESCE(excluded.fiscal_period, fuyao_financial_statement.fiscal_period),
                operating_income=COALESCE(excluded.operating_income, fuyao_financial_statement.operating_income),
                operating_costs=COALESCE(excluded.operating_costs, fuyao_financial_statement.operating_costs),
                rd_expenses=COALESCE(excluded.rd_expenses, fuyao_financial_statement.rd_expenses),
                operating_profit=COALESCE(excluded.operating_profit, fuyao_financial_statement.operating_profit),
                net_profit=COALESCE(excluded.net_profit, fuyao_financial_statement.net_profit),
                parent_net_profit=COALESCE(excluded.parent_net_profit, fuyao_financial_statement.parent_net_profit),
                basic_eps=COALESCE(excluded.basic_eps, fuyao_financial_statement.basic_eps),
                assets_total=COALESCE(excluded.assets_total, fuyao_financial_statement.assets_total),
                total_current_assets=COALESCE(excluded.total_current_assets, fuyao_financial_statement.total_current_assets),
                cash=COALESCE(excluded.cash, fuyao_financial_statement.cash),
                accounts_receivable=COALESCE(excluded.accounts_receivable, fuyao_financial_statement.accounts_receivable),
                total_debt=COALESCE(excluded.total_debt, fuyao_financial_statement.total_debt),
                holder_equity_total=COALESCE(excluded.holder_equity_total, fuyao_financial_statement.holder_equity_total),
                act_cash_flow_net=COALESCE(excluded.act_cash_flow_net, fuyao_financial_statement.act_cash_flow_net),
                invest_cash_flow_net=COALESCE(excluded.invest_cash_flow_net, fuyao_financial_statement.invest_cash_flow_net),
                financing_cash_flow_net=COALESCE(excluded.financing_cash_flow_net, fuyao_financial_statement.financing_cash_flow_net),
                capex_cash=COALESCE(excluded.capex_cash, fuyao_financial_statement.capex_cash),
                dividends_paid_cash=COALESCE(excluded.dividends_paid_cash, fuyao_financial_statement.dividends_paid_cash),
                roe_weighted=COALESCE(excluded.roe_weighted, fuyao_financial_statement.roe_weighted),
                gross_margin=COALESCE(excluded.gross_margin, fuyao_financial_statement.gross_margin),
                net_margin=COALESCE(excluded.net_margin, fuyao_financial_statement.net_margin),
                debt_ratio=COALESCE(excluded.debt_ratio, fuyao_financial_statement.debt_ratio),
                revenue_yoy=COALESCE(excluded.revenue_yoy, fuyao_financial_statement.revenue_yoy),
                net_profit_yoy=COALESCE(excluded.net_profit_yoy, fuyao_financial_statement.net_profit_yoy),
                current_ratio=COALESCE(excluded.current_ratio, fuyao_financial_statement.current_ratio),
                fetched_at=excluded.fetched_at
            """,
            (
                rec["code"], rec["report_date"], rec["disclosure_date"], rec["fiscal_year"], rec["fiscal_period"],
                rec["operating_income"], rec["operating_costs"], rec["rd_expenses"], rec["operating_profit"],
                rec["net_profit"], rec["parent_net_profit"], rec["basic_eps"],
                rec["assets_total"], rec["total_current_assets"], rec["cash"], rec["accounts_receivable"],
                rec["total_debt"], rec["holder_equity_total"],
                rec["act_cash_flow_net"], rec["invest_cash_flow_net"], rec["financing_cash_flow_net"],
                rec["capex_cash"], rec["dividends_paid_cash"],
                rec["roe_weighted"], rec["gross_margin"], rec["net_margin"], rec["debt_ratio"],
                rec["revenue_yoy"], rec["net_profit_yoy"], rec["current_ratio"], now,
            ),
        )

    return {"rows": len(merged), "indicator_errors": indicator_errors}


def sync_prod_notices(
    conn: sqlite3.Connection,
    client: FuyaoClient,
    codes: Sequence[str],
    *,
    limit: int = 8,
    detail_limit: int = 8,
) -> dict:
    """分三路同步官方公告（业绩 eq-f1001、重大事项 eq-f1002、全部 all），按 seq 去重并优先解读重要公告。"""
    thscodes = list(dict.fromkeys(to_thscode(c) for c in codes))
    now = now_local()
    saved = 0
    interpreted = 0
    all_limit = min(6, max(1, int(limit)))

    for ths in thscodes:
        code = from_thscode(ths)
        ordered_items: list[dict] = []
        seen_seqs: set[str] = set()

        for classify, pass_limit in (("eq-f1001", 4), ("eq-f1002", 4), ("all", all_limit)):
            try:
                data = client.get(
                    "/api/news/notice/list",
                    params={
                        "thscode": ths,
                        "ctime": "0",
                        "limit": min(100, pass_limit),
                        "classify": classify,
                    },
                )
            except FuyaoApiError as exc:
                if exc.code in (3001, 3002):
                    continue
                raise

            for item in data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                seq = str(item.get("seq") or "").strip()
                title = str(item.get("title") or "").strip()
                if not seq or not title or seq in seen_seqs:
                    continue
                seen_seqs.add(seq)
                ordered_items.append(item)

        detail_fetched = 0

        for item in ordered_items:
            seq = str(item.get("seq") or "").strip()
            title = str(item.get("title") or "").strip()
            n_date = str(item.get("date")).strip()[:10] if item.get("date") else None
            pc_url = item.get("pc_url")

            existing = conn.execute(
                "SELECT notice_type, report_period, interpretation_text FROM fuyao_notice WHERE seq=?",
                (seq,),
            ).fetchone()
            notice_type = existing["notice_type"] if existing else None
            report_period = existing["report_period"] if existing else None
            interpretation = existing["interpretation_text"] if existing else None

            if interpretation is None and detail_fetched < detail_limit:
                detail_fetched += 1
                try:
                    detail = client.get("/api/news/notice/detail", params={"seq": seq})
                    n_type, r_period, interp = _extract_notice_interpretation(detail)
                    notice_type = n_type or notice_type
                    report_period = r_period or report_period
                    interpretation = interp
                    if interpretation:
                        interpreted += 1
                except FuyaoApiError as exc:
                    if exc.code not in (3001, 3002, 5002, 5003):
                        raise

            conn.execute(
                """
                INSERT INTO fuyao_notice (
                    seq, code, title, notice_date, notice_type,
                    report_period, interpretation_text, pc_url, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(seq) DO UPDATE SET
                    title=excluded.title,
                    notice_date=COALESCE(excluded.notice_date, fuyao_notice.notice_date),
                    notice_type=COALESCE(excluded.notice_type, fuyao_notice.notice_type),
                    report_period=COALESCE(excluded.report_period, fuyao_notice.report_period),
                    interpretation_text=COALESCE(excluded.interpretation_text, fuyao_notice.interpretation_text),
                    pc_url=COALESCE(excluded.pc_url, fuyao_notice.pc_url),
                    fetched_at=excluded.fetched_at
                """,
                (seq, code, title, n_date, notice_type, report_period, interpretation, pc_url, now),
            )
            saved += 1

    return {"notices": saved, "interpreted": interpreted}


def _is_finite_pos(v: float | None) -> bool:
    return v is not None and math.isfinite(v) and v > 0


def _is_finite_nonneg(v: float | None) -> bool:
    return v is not None and math.isfinite(v) and v >= 0


def validate_prod_snapshot(
    conn: sqlite3.Connection,
    codes: Sequence[str],
    benchmarks: Sequence[tuple[str, str]] = DEFAULT_BENCHMARKS,
) -> dict:
    """生产发布前强校验门禁（Fail-Closed）。任何 errors 非空即阻断发布。"""
    plain_codes = list(dict.fromkeys(from_thscode(c) for c in codes))
    errors: list[str] = []
    warnings: list[str] = []
    per_stock: dict[str, dict] = {}
    stock_latest_dates: dict[str, str] = {}

    if not plain_codes:
        errors.append("监控股票池为空")

    for code in plain_codes:
        info: dict[str, object] = {}
        basic = conn.execute(
            "SELECT code, thscode, name, industry_code, industry_name, list_date FROM fuyao_stock_basic WHERE code=?",
            (code,),
        ).fetchone()
        if basic is None or not basic["name"] or not basic["thscode"]:
            errors.append(f"{code}: 缺少有效基础档案（fuyao_stock_basic）")
            per_stock[code] = {"status": "missing_basic"}
            continue
        info["name"] = basic["name"]
        info["industry_code"] = basic["industry_code"]
        info["industry_name"] = basic["industry_name"]

        quotes = conn.execute(
            """
            SELECT trade_date, open, close, high, low, volume_shares, amount_yuan, adjust
            FROM fuyao_daily_quote
            WHERE code=?
            ORDER BY trade_date ASC
            """,
            (code,),
        ).fetchall()
        if not quotes:
            errors.append(f"{code}({basic['name']}): 缺少日线行情")
            per_stock[code] = info
            continue

        adjusts = {q["adjust"] for q in quotes}
        if adjusts != {"forward"}:
            errors.append(f"{code}: 日线复权口径不单一（{sorted(adjusts)}）")

        bad_ohlc = 0
        for q in quotes:
            o, c, h, l = q["open"], q["close"], q["high"], q["low"]
            if not (_is_finite_pos(o) and _is_finite_pos(c) and _is_finite_pos(h) and _is_finite_pos(l)):
                bad_ohlc += 1
            elif l > h or l > o or l > c or h < o or h < c:
                bad_ohlc += 1
            elif not (_is_finite_nonneg(q["volume_shares"]) and _is_finite_nonneg(q["amount_yuan"])):
                bad_ohlc += 1
        if bad_ohlc:
            errors.append(f"{code}({basic['name']}): 存在 {bad_ohlc} 条异常 OHLC/量额记录")

        latest_q_date = quotes[-1]["trade_date"]
        stock_latest_dates[code] = latest_q_date
        info["quote_days"] = len(quotes)
        info["latest_quote_date"] = latest_q_date

        fin_rows = conn.execute(
            "SELECT report_date, disclosure_date, operating_income, parent_net_profit, act_cash_flow_net "
            "FROM fuyao_financial_statement WHERE code=? ORDER BY report_date DESC",
            (code,),
        ).fetchall()
        if not fin_rows:
            errors.append(f"{code}({basic['name']}): 缺少官方财务报表记录")
        else:
            info["financial_periods"] = len(fin_rows)
            info["latest_report_date"] = fin_rows[0]["report_date"]
            for fr in fin_rows:
                if fr["disclosure_date"] and fr["disclosure_date"] < fr["report_date"]:
                    errors.append(
                        f"{code}: 财报披露日({fr['disclosure_date']})早于报告期末({fr['report_date']})"
                    )
                for field in ("operating_income", "parent_net_profit", "act_cash_flow_net"):
                    val = fr[field]
                    if val is not None and not math.isfinite(val):
                        errors.append(f"{code}: 财报字段 {field} 存在非法非有限数值")

        notice_cnt = conn.execute(
            "SELECT COUNT(*), SUM(CASE WHEN interpretation_text IS NOT NULL THEN 1 ELSE 0 END) "
            "FROM fuyao_notice WHERE code=?",
            (code,),
        ).fetchone()
        info["notices"] = notice_cnt[0]
        info["notices_interpreted"] = notice_cnt[1] or 0
        if notice_cnt[0] == 0:
            warnings.append(f"{code}({basic['name']}): 未获取到近期官方公告")
        elif info["notices_interpreted"] == 0:
            warnings.append(f"{code}({basic['name']}): 暂无含结构化解读的官方公告")

        per_stock[code] = info

    latest_trade_date = max(stock_latest_dates.values()) if stock_latest_dates else None

    if latest_trade_date:
        for code, d in stock_latest_dates.items():
            if d != latest_trade_date:
                errors.append(
                    f"{code}: 最新行情日期({d})与监控池最新交易日({latest_trade_date})不一致（疑似缺数或停牌）"
                )

        # 估值快照日期必须对齐最新交易日
        for code in plain_codes:
            snap = conn.execute(
                "SELECT trade_date, pe_ttm, pb_mrq FROM fuyao_valuation_snapshot "
                "WHERE code=? ORDER BY trade_date DESC LIMIT 1",
                (code,),
            ).fetchone()
            if snap is None:
                errors.append(f"{code}: 缺少估值快照")
            elif snap["trade_date"] != latest_trade_date:
                errors.append(
                    f"{code}: 估值快照日期({snap['trade_date']})与最新交易日({latest_trade_date})不对齐"
                )
            else:
                if snap["pe_ttm"] is None or snap["pb_mrq"] is None:
                    warnings.append(f"{code}: 估值快照部分指标为上游空值（已原样保留）")

        # 必选宽基基准校验（沪深300/科创50等）
        for b_code, b_name in benchmarks:
            b_ths = b_code.strip().upper()
            row = conn.execute(
                "SELECT trade_date FROM fuyao_index_quote WHERE thscode=? AND trade_date=?",
                (b_ths, latest_trade_date),
            ).fetchone()
            if row is None:
                errors.append(f"基准指数 {b_name}({b_ths}) 缺少 {latest_trade_date} 日线行情")

        # 同花顺行业指数为 best-effort（缺失记 warning，不阻断宽基）
        for code, info in per_stock.items():
            ind_code = info.get("industry_code")
            if ind_code:
                row = conn.execute(
                    "SELECT trade_date FROM fuyao_index_quote WHERE thscode=? AND trade_date=?",
                    (ind_code, latest_trade_date),
                ).fetchone()
                if row is None:
                    warnings.append(
                        f"{code}: 所属行业指数 {info.get('industry_name')}({ind_code}) 缺少 {latest_trade_date} 行情"
                    )

        # 市场情绪温度计为 best-effort（缺失记 warning，不阻断发布）
        sent_row = conn.execute(
            "SELECT trade_date FROM fuyao_market_sentiment WHERE trade_date=?",
            (latest_trade_date,),
        ).fetchone()
        if sent_row is None:
            warnings.append(f"缺少 {latest_trade_date} 市场情绪温度计（fuyao_market_sentiment）")

    return {
        "passed": len(errors) == 0,
        "latest_trade_date": latest_trade_date,
        "errors": errors,
        "warnings": warnings,
        "per_stock": per_stock,
    }


def _fmt_num(value: float | None, digits: int = 2, suffix: str = "") -> str:
    if value is None:
        return "—"
    return f"{value:.{digits}f}{suffix}"


def _fmt_signed(value: float | None, digits: int = 2, suffix: str = "%") -> str:
    if value is None:
        return "—"
    return f"{value:+.{digits}f}{suffix}"


def _fmt_yi(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value / 1e8:.2f}亿"


def _index_returns(conn: sqlite3.Connection, thscode: str, as_of: str) -> dict | None:
    rows = conn.execute(
        """
        SELECT index_name, trade_date, close, pct_change
        FROM fuyao_index_quote
        WHERE thscode=? AND trade_date <= ?
        ORDER BY trade_date DESC
        LIMIT 65
        """,
        (thscode, as_of),
    ).fetchall()
    if not rows:
        return None
    rows = list(reversed(rows))
    closes = [r["close"] for r in rows if r["close"] is not None]
    latest = rows[-1]
    return {
        "thscode": thscode,
        "name": latest["index_name"],
        "trade_date": latest["trade_date"],
        "close": latest["close"],
        "pct_1d": latest["pct_change"],
        "ret_5d": _calc_return(closes, 5),
        "ret_20d": _calc_return(closes, 20),
        "ret_60d": _calc_return(closes, 60),
    }


def _excess(stock_ret: float | None, bench_ret: float | None) -> float | None:
    if stock_ret is None or bench_ret is None:
        return None
    return stock_ret - bench_ret


def build_prod_brief(
    conn: sqlite3.Connection,
    codes: Sequence[str],
    benchmarks: Sequence[tuple[str, str]],
    gate_report: dict,
) -> tuple[str, dict]:
    """基于洁净生产库构建零噪音 Markdown + JSON 双格式投研底稿。"""
    plain_codes = list(dict.fromkeys(from_thscode(c) for c in codes))
    as_of = gate_report["latest_trade_date"]
    generated_at = now_local()

    bench_stats: dict[str, dict] = {}
    for b_code, _ in benchmarks:
        b_ths = b_code.strip().upper()
        stats = _index_returns(conn, b_ths, as_of)
        if stats:
            bench_stats[b_ths] = stats

    hs300 = bench_stats.get("000300.SH")

    sent_row = conn.execute(
        """
        SELECT trade_date, seal_rate, limit_up_count, open_count,
               touched_count, max_consecutive_board, raw_json
        FROM fuyao_market_sentiment
        WHERE trade_date <= ?
        ORDER BY trade_date DESC
        LIMIT 1
        """,
        (as_of,),
    ).fetchone()
    market_sentiment: dict | None = None
    if sent_row:
        raw_sent = {}
        if sent_row["raw_json"]:
            try:
                raw_sent = json.loads(sent_row["raw_json"])
            except ValueError:
                raw_sent = {}
        exact_boards = [
            {"board_num": b.get("board_num"), "stock_count": b.get("stock_count")}
            for b in (raw_sent.get("exact_boards") or [])
            if isinstance(b, dict) and b.get("board_num") is not None
        ]
        market_sentiment = {
            "trade_date": sent_row["trade_date"],
            "seal_rate": sent_row["seal_rate"],
            "limit_up_count": sent_row["limit_up_count"],
            "open_count": sent_row["open_count"],
            "touched_count": sent_row["touched_count"],
            "max_consecutive_board": sent_row["max_consecutive_board"],
            "exact_boards": exact_boards,
        }

    md: list[str] = [
        "# 生产级盘后投研数据底稿（同花顺扶摇单一权威源）",
        "",
        f"- **数据交易日**：`{as_of}`",
        f"- **生成时间**：`{generated_at}`",
        "- **数据源与口径**：100% 同花顺扶摇官方 API（个股日线统一 `forward` 前复权；原始 `null` 显示为 `—`，绝不补零；已剔除所有历史爬虫与泛市场噪音新闻）",
        f"- **质量门禁**：`PASSED`（覆盖 {len(plain_codes)} 只个股 + {len(bench_stats)} 个宽基基准）",
        "- **明确未提供项**：主力资金流（扶摇外部 API 暂未开放）、总市值/换手率（当前快照接口未返回）；宏观政策与产业现货价（如煤价、DRAM 现货、海外映射）请由 Gemini 联网补充。",
        "",
        "## 一、市场宽基基准对照",
        "",
        "| 指数 | 代码 | 最新收盘 | 当日涨跌 | 5日涨跌 | 20日涨跌 | 60日涨跌 |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for b_code, _ in benchmarks:
        st = bench_stats.get(b_code.strip().upper())
        if not st:
            continue
        md.append(
            f"| {st['name']} | `{st['thscode']}` | {_fmt_num(st['close'])} | "
            f"{_fmt_signed(st['pct_1d'])} | {_fmt_signed(st['ret_5d'])} | "
            f"{_fmt_signed(st['ret_20d'])} | {_fmt_signed(st['ret_60d'])} |"
        )
    md.append("")
    md.append("### 市场情绪温度计")
    if market_sentiment:
        seal_pct = (
            f"{market_sentiment['seal_rate'] * 100.0:.2f}%"
            if market_sentiment["seal_rate"] is not None
            else "—"
        )
        max_b = (
            f"{market_sentiment['max_consecutive_board']}板"
            if market_sentiment["max_consecutive_board"] is not None
            else "—"
        )
        ladder_parts = [
            f"{b['board_num']}板:{b['stock_count']}只"
            for b in sorted(
                market_sentiment["exact_boards"],
                key=lambda x: x.get("board_num") or 0,
                reverse=True,
            )
        ]
        ladder_str = " / ".join(ladder_parts) if ladder_parts else "—"
        lu_str = str(market_sentiment["limit_up_count"]) if market_sentiment["limit_up_count"] is not None else "—"
        op_str = str(market_sentiment["open_count"]) if market_sentiment["open_count"] is not None else "—"
        tc_str = str(market_sentiment["touched_count"]) if market_sentiment["touched_count"] is not None else "—"
        md.append(
            f"- **涨停情绪（`{market_sentiment['trade_date']}`）**：涨停 **{lu_str}** 只｜"
            f"炸板 {op_str} 只｜触及涨停 {tc_str} 只｜封板率 **{seal_pct}**｜"
            f"最高连板 **{max_b}**｜连板梯队：{ladder_str}"
        )
    else:
        md.append("- 涨停情绪：—（暂无市场情绪统计数据）")
    md.append("")
    md.append("## 二、个股权威事实档案")
    md.append("")

    payload_stocks: list[dict] = []

    for code in plain_codes:
        basic = dict(
            conn.execute(
                "SELECT code, thscode, name, market, industry_code, industry_name, list_date "
                "FROM fuyao_stock_basic WHERE code=?",
                (code,),
            ).fetchone()
        )
        concepts = [
            r["board_name"]
            for r in conn.execute(
                "SELECT board_name FROM fuyao_stock_board WHERE code=? AND board_type='cn_concept' ORDER BY board_code LIMIT 8",
                (code,),
            ).fetchall()
        ]
        quotes = conn.execute(
            """
            SELECT trade_date, open, close, high, low, volume_lots, amount_yuan, pct_change, amplitude
            FROM fuyao_daily_quote
            WHERE code=? AND trade_date <= ?
            ORDER BY trade_date DESC
            LIMIT 260
            """,
            (code, as_of),
        ).fetchall()
        quotes = list(reversed(quotes))
        latest_q = quotes[-1]
        latest_close = latest_q["close"]
        closes = [q["close"] for q in quotes if q["close"] is not None]
        r5 = _calc_return(closes, 5)
        r20 = _calc_return(closes, 20)
        r60 = _calc_return(closes, 60)
        r120 = _calc_return(closes, 120)
        r250 = _calc_return(closes, 250)
        mdd20 = _calc_max_drawdown(closes, 20)
        ma20 = _calc_ma(closes, 20)
        ma60 = _calc_ma(closes, 60)
        ma250 = _calc_ma(closes, 250)

        w52_quotes = quotes[-250:]
        w52_highs = [q["high"] for q in w52_quotes if q["high"] is not None]
        w52_lows = [q["low"] for q in w52_quotes if q["low"] is not None]
        high_52w = max(w52_highs) if w52_highs else None
        low_52w = min(w52_lows) if w52_lows else None
        pos_52w_pct = None
        if (
            high_52w is not None
            and low_52w is not None
            and high_52w > low_52w
            and latest_close is not None
        ):
            pos_52w_pct = (latest_close - low_52w) / (high_52w - low_52w) * 100.0

        ind_stats = (
            _index_returns(conn, basic["industry_code"], as_of)
            if basic.get("industry_code")
            else None
        )

        val = dict(
            conn.execute(
                "SELECT trade_date, close, pe_ttm, pe_mrq, pb_mrq, ps_ttm, pcf_ttm "
                "FROM fuyao_valuation_snapshot WHERE code=? AND trade_date <= ? "
                "ORDER BY trade_date DESC LIMIT 1",
                (code, as_of),
            ).fetchone()
        )

        # 近 12 个月除息现金分红与隐含股息率
        as_of_date = _normalize_date(as_of)
        div_start_iso = (as_of_date - timedelta(days=365)).isoformat()
        div_rows = conn.execute(
            """
            SELECT ex_date, dividend_per_share, per_share_bonus
            FROM fuyao_corporate_action
            WHERE code=? AND ex_date > ? AND ex_date <= ?
            ORDER BY ex_date DESC
            """,
            (code, div_start_iso, as_of),
        ).fetchall()
        pos_divs = [
            r for r in div_rows if r["dividend_per_share"] is not None and r["dividend_per_share"] > 0
        ]
        ttm_dps = round(sum(float(r["dividend_per_share"]) for r in pos_divs), 4) if pos_divs else None
        ttm_div_yield = (
            (ttm_dps / latest_close * 100.0)
            if (ttm_dps is not None and latest_close is not None and latest_close > 0)
            else None
        )
        latest_div = dict(pos_divs[0]) if pos_divs else None

        # 全部已同步财报（Markdown 展示最近 6 期，JSON 保留全部）
        fins_all = [
            dict(r)
            for r in conn.execute(
                """
                SELECT report_date, disclosure_date, fiscal_year, fiscal_period,
                       operating_income, rd_expenses, parent_net_profit, basic_eps,
                       cash, accounts_receivable, act_cash_flow_net, capex_cash,
                       dividends_paid_cash,
                       roe_weighted, gross_margin, net_margin, debt_ratio,
                       revenue_yoy, net_profit_yoy, current_ratio
                FROM fuyao_financial_statement
                WHERE code=?
                ORDER BY report_date DESC
                """,
                (code,),
            ).fetchall()
        ]
        fins_md = fins_all[:6]

        # 最多 6 条公告：优先最近 3 条有结构化解读 + 最近 3 条最新公告，去重后按日期倒序
        interp_notices = conn.execute(
            """
            SELECT seq, title, notice_date, notice_type, report_period, interpretation_text, pc_url
            FROM fuyao_notice
            WHERE code=? AND interpretation_text IS NOT NULL
            ORDER BY notice_date DESC, seq DESC
            LIMIT 3
            """,
            (code,),
        ).fetchall()
        recent_notices = conn.execute(
            """
            SELECT seq, title, notice_date, notice_type, report_period, interpretation_text, pc_url
            FROM fuyao_notice
            WHERE code=?
            ORDER BY notice_date DESC, seq DESC
            LIMIT 6
            """,
            (code,),
        ).fetchall()
        notice_by_seq: dict[str, dict] = {}
        for r in interp_notices:
            notice_by_seq[r["seq"]] = dict(r)
        for r in recent_notices[:3]:
            if r["seq"] not in notice_by_seq:
                notice_by_seq[r["seq"]] = dict(r)
        for r in recent_notices:
            if len(notice_by_seq) >= 6:
                break
            if r["seq"] not in notice_by_seq:
                notice_by_seq[r["seq"]] = dict(r)
        notices = sorted(
            notice_by_seq.values(),
            key=lambda x: (x.get("notice_date") or "", x.get("seq") or ""),
            reverse=True,
        )

        # 市场关注与博弈信号（热股排名、异动归因、龙虎榜机构）
        hot_rows = conn.execute(
            """
            SELECT trade_date, rank
            FROM fuyao_hot_rank
            WHERE code=? AND trade_date <= ?
            ORDER BY trade_date DESC
            LIMIT 10
            """,
            (code, as_of),
        ).fetchall()
        hot_signal: dict | None = None
        if hot_rows:
            latest_hot = hot_rows[0]
            ref_idx = 5 if len(hot_rows) >= 6 else (len(hot_rows) - 1 if len(hot_rows) >= 2 else None)
            rank_delta = (hot_rows[ref_idx]["rank"] - latest_hot["rank"]) if ref_idx is not None else None
            hot_signal = {
                "trade_date": latest_hot["trade_date"],
                "rank": latest_hot["rank"],
                "ref_date": hot_rows[ref_idx]["trade_date"] if ref_idx is not None else None,
                "ref_days": ref_idx,
                "rank_delta": rank_delta,
            }

        anom_row = conn.execute(
            """
            SELECT trade_date, tag_name, analysis_content, keywords_json
            FROM fuyao_stock_anomaly
            WHERE code=? AND trade_date=?
            """,
            (code, as_of),
        ).fetchone()
        anomaly_signal: dict | None = None
        if anom_row:
            kws = []
            if anom_row["keywords_json"]:
                try:
                    kws = json.loads(anom_row["keywords_json"])
                except ValueError:
                    kws = []
            anomaly_signal = {
                "trade_date": anom_row["trade_date"],
                "tag_name": anom_row["tag_name"],
                "analysis_content": anom_row["analysis_content"],
                "keywords": kws,
            }

        lhb_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT trade_date, range_days, org_buy_value, org_sell_value,
                       org_net_value, org_buy_num, org_sell_num, org_net_rate
                FROM fuyao_dragon_tiger
                WHERE code=? AND trade_date=?
                ORDER BY range_days ASC
                """,
                (code, as_of),
            ).fetchall()
        ]

        news_items = [
            dict(r)
            for r in conn.execute(
                """
                SELECT url, title, summary, publish_time, source
                FROM fuyao_stock_news
                WHERE code=?
                ORDER BY publish_time DESC, url DESC
                LIMIT 5
                """,
                (code,),
            ).fetchall()
        ]

        md.append(f"### {basic['name']}（`{basic['thscode']}`）")
        ind_label = (
            f"{basic['industry_name']}（`{basic['industry_code']}`）"
            if basic.get("industry_name")
            else "—"
        )
        md.append(
            f"- **基础档案**：上市日 `{basic['list_date'] or '—'}`｜同花顺行业 {ind_label}｜"
            f"核心概念：{' / '.join(concepts) if concepts else '—'}"
        )
        md.append(
            f"- **最新行情（`{latest_q['trade_date']}`）**：收盘 **{_fmt_num(latest_close)}**，"
            f"涨跌幅 **{_fmt_signed(latest_q['pct_change'])}**，振幅 {_fmt_num(latest_q['amplitude'], suffix='%')}，"
            f"成交额 **{_fmt_yi(latest_q['amount_yuan'])}**，成交量 {_fmt_num(latest_q['volume_lots'], 0, '手')}"
        )
        w52_label = f"52周区间({len(w52_quotes)}日)" if len(w52_quotes) < 250 else "52周区间"
        w52_text = (
            f"[{_fmt_num(low_52w)}, {_fmt_num(high_52w)}]"
            + (f"（位置 {pos_52w_pct:.0f}%）" if pos_52w_pct is not None else "")
            if (low_52w is not None and high_52w is not None)
            else "—"
        )
        md.append(
            f"- **区间表现与均线**：5日 {_fmt_signed(r5)}｜20日 {_fmt_signed(r20)}｜60日 {_fmt_signed(r60)}｜"
            f"120日 {_fmt_signed(r120)}｜250日 {_fmt_signed(r250)}｜"
            f"近20日最大回撤 {_fmt_num(mdd20, suffix='%')}｜"
            f"MA20 {_fmt_num(ma20)}｜MA60 {_fmt_num(ma60)}｜MA250 {_fmt_num(ma250)}｜"
            f"{w52_label} {w52_text}"
        )

        rel_parts = []
        if hs300:
            rel_parts.append(
                f"相对沪深300：5日 {_fmt_signed(_excess(r5, hs300['ret_5d']))} / "
                f"20日 {_fmt_signed(_excess(r20, hs300['ret_20d']))} / "
                f"60日 {_fmt_signed(_excess(r60, hs300['ret_60d']))}"
            )
        if ind_stats:
            rel_parts.append(
                f"相对{ind_stats['name']}指数：5日 {_fmt_signed(_excess(r5, ind_stats['ret_5d']))} / "
                f"20日 {_fmt_signed(_excess(r20, ind_stats['ret_20d']))} / "
                f"60日 {_fmt_signed(_excess(r60, ind_stats['ret_60d']))}"
            )
        if rel_parts:
            md.append(f"- **相对基准超额**：{'；'.join(rel_parts)}")

        md.append(
            f"- **权威估值快照（`{val['trade_date']}`）**："
            f"PE-TTM **{_fmt_num(val['pe_ttm'])}**｜PE-MRQ {_fmt_num(val['pe_mrq'])}｜"
            f"PB-MRQ **{_fmt_num(val['pb_mrq'])}**｜PS-TTM {_fmt_num(val['ps_ttm'])}｜PCF-TTM {_fmt_num(val['pcf_ttm'])}"
        )

        if ttm_dps is not None:
            latest_div_str = (
                f"最近 {latest_div['ex_date']} 每股 {latest_div['dividend_per_share']:.3f}元"
                if latest_div
                else "—"
            )
            md.append(
                f"- **股息与分红（近12个月除息口径）**：每股现金分红 **{ttm_dps:.3f}元**｜"
                f"隐含股息率 **{_fmt_num(ttm_div_yield, suffix='%')}**（{len(pos_divs)}次除息，{latest_div_str}）"
            )
        else:
            md.append("- **股息与分红（近12个月除息口径）**：近12个月无现金除息分红记录")

        # 市场关注与博弈信号
        if hot_signal:
            delta = hot_signal["rank_delta"]
            if delta is None:
                hot_text = f"第{hot_signal['rank']}名（`{hot_signal['trade_date']}`）"
            elif delta > 0:
                hot_text = f"第{hot_signal['rank']}名（较{hot_signal['ref_days']}日前上升{delta}位）"
            elif delta < 0:
                hot_text = f"第{hot_signal['rank']}名（较{hot_signal['ref_days']}日前下降{abs(delta)}位）"
            else:
                hot_text = f"第{hot_signal['rank']}名（与{hot_signal['ref_days']}日前持平）"
        else:
            hot_text = "—"

        if anomaly_signal:
            a_tag = f"[{anomaly_signal['tag_name']}] " if anomaly_signal.get("tag_name") else ""
            a_body = anomaly_signal.get("analysis_content") or ""
            if len(a_body) > 260:
                a_body = a_body[:257].rstrip() + "..."
            anom_text = f"{a_tag}{a_body}".strip()
        else:
            anom_text = "当日无异动记录"

        if lhb_rows:
            lhb_parts = []
            for lr in lhb_rows:
                lhb_parts.append(
                    f"{lr['range_days']}日榜 买{_fmt_yi(lr['org_buy_value'])}/"
                    f"卖{_fmt_yi(lr['org_sell_value'])}/净{_fmt_yi(lr['org_net_value'])}"
                    f"（买{lr['org_buy_num'] if lr['org_buy_num'] is not None else '—'}家/"
                    f"卖{lr['org_sell_num'] if lr['org_sell_num'] is not None else '—'}家）"
                )
            lhb_text = "；".join(lhb_parts)
        else:
            lhb_text = "当日未上榜"

        md.append(
            f"- **市场关注与博弈信号**：热股排名 {hot_text}｜当日异动 {anom_text}｜龙虎榜机构 {lhb_text}"
        )

        md.append("")
        md.append(f"**近 {len(fins_md)} 期三大财报核心质量指标**")
        md.append("")
        md.append(
            "| 报告期 | 真实披露日 | 营收(同比) | 归母净利(同比) | 毛利率 | ROE | 研发费用 | 经营现金流 | 净现比 | 资本开支 | 分红支付 | 货币资金 | 应收账款 | 负债率 |"
        )
        md.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for f in fins_md:
            ocf_ratio = None
            if f["act_cash_flow_net"] is not None and f["parent_net_profit"] and f["parent_net_profit"] != 0:
                ocf_ratio = f["act_cash_flow_net"] / f["parent_net_profit"]
            rev_str = f"{_fmt_yi(f['operating_income'])} ({_fmt_signed(f['revenue_yoy'])})"
            np_str = f"{_fmt_yi(f['parent_net_profit'])} ({_fmt_signed(f['net_profit_yoy'])})"
            md.append(
                f"| {f['report_date']} | {f['disclosure_date'] or '—'} | {rev_str} | {np_str} | "
                f"{_fmt_num(f['gross_margin'], suffix='%')} | {_fmt_num(f['roe_weighted'], suffix='%')} | "
                f"{_fmt_yi(f['rd_expenses'])} | {_fmt_yi(f['act_cash_flow_net'])} | "
                f"{_fmt_num(ocf_ratio, suffix='x')} | {_fmt_yi(f['capex_cash'])} | "
                f"{_fmt_yi(f['dividends_paid_cash'])} | "
                f"{_fmt_yi(f['cash'])} | {_fmt_yi(f['accounts_receivable'])} | "
                f"{_fmt_num(f['debt_ratio'], suffix='%')} |"
            )

        md.append("")
        md.append("**近期官方公告与结构化解读（最多 6 条，优先含解读公告）**")
        if notices:
            for n in notices:
                tag = f" / `{n['notice_type']}`" if n.get("notice_type") else ""
                md.append(f"- [{n['notice_date'] or '—'}{tag}] **{n['title']}**")
                if n.get("interpretation_text"):
                    md.append(f"  - 解读：{n['interpretation_text']}")
        else:
            md.append("- 近期无可用官方公告。")

        md.append("")
        md.append("**高相关个股资讯（标题直指本公司，最新 5 条）**")
        if news_items:
            for item in news_items:
                dt_str = (item.get("publish_time") or "—")[:10]
                src_str = item.get("source") or "—"
                md.append(f"- [{dt_str} · {src_str}] **{item['title']}**")
                if item.get("summary"):
                    summ = item["summary"]
                    if len(summ) > 160:
                        summ = summ[:157].rstrip() + "..."
                    md.append(f"  - 摘要：{summ}")
        else:
            md.append("- 近期无标题直指本公司的高相关资讯（已自动过滤泛市场噪音）。")
        md.append("")

        payload_stocks.append({
            "basic": basic,
            "concepts": concepts,
            "latest_quote": dict(latest_q),
            "returns": {
                "ret_5d": r5,
                "ret_20d": r20,
                "ret_60d": r60,
                "ret_120d": r120,
                "ret_250d": r250,
                "max_drawdown_20d": mdd20,
                "ma20": ma20,
                "ma60": ma60,
                "ma250": ma250,
                "high_52w": high_52w,
                "low_52w": low_52w,
                "pos_52w_pct": pos_52w_pct,
                "window_bars": len(w52_quotes),
            },
            "dividends": {
                "ttm_cash_dividend_per_share": ttm_dps,
                "ttm_dividend_yield_pct": ttm_div_yield,
                "ex_count_12m": len(pos_divs),
                "latest": latest_div,
            },
            "signals": {
                "hot_rank": hot_signal,
                "anomaly": anomaly_signal,
                "dragon_tiger": lhb_rows,
            },
            "industry_benchmark": ind_stats,
            "valuation": val,
            "financials": fins_all,
            "notices": notices,
            "news": news_items,
        })

    if gate_report.get("warnings"):
        md.append("## 三、数据告警与边界提示")
        for w in gate_report["warnings"]:
            md.append(f"- {w}")
        md.append("")

    markdown_text = "\n".join(md).rstrip() + "\n"
    json_payload = {
        "schema_version": "fuyao-prod-brief-v1",
        "as_of": as_of,
        "generated_at": generated_at,
        "source": "同花顺扶摇官方 API（单一源）",
        "gate": gate_report,
        "market_sentiment": market_sentiment,
        "benchmarks": bench_stats,
        "stocks": payload_stocks,
    }
    return markdown_text, json_payload


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, path)


def publish_prod_brief(
    conn: sqlite3.Connection,
    codes: Sequence[str],
    benchmarks: Sequence[tuple[str, str]],
    out_dir: Path,
) -> dict:
    """执行强校验门禁；仅当全部硬校验通过时原子发布 Markdown + JSON 简报并记录审计日志。"""
    plain_codes = list(dict.fromkeys(from_thscode(c) for c in codes))
    gate = validate_prod_snapshot(conn, plain_codes, benchmarks)
    run_at = now_local()

    if not gate["passed"]:
        conn.execute(
            """
            INSERT INTO fuyao_sync_run (
                run_at, status, scope_codes_json, gate_passed, gate_report_json, brief_sha256, message
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_at,
                "gate_failed",
                json.dumps(plain_codes, ensure_ascii=False),
                0,
                json.dumps(gate, ensure_ascii=False),
                None,
                "; ".join(gate["errors"][:5]),
            ),
        )
        conn.commit()
        raise QualityGateError(gate)

    markdown_text, json_payload = build_prod_brief(conn, plain_codes, benchmarks, gate)
    brief_sha256 = hashlib.sha256(markdown_text.encode("utf-8")).hexdigest()
    json_payload["brief_sha256"] = brief_sha256

    date_tag = gate["latest_trade_date"].replace("-", "")
    md_path = out_dir / f"stock_analysis_report_{date_tag}.md"
    json_path = out_dir / f"stock_analysis_report_{date_tag}.json"
    _atomic_write_text(md_path, markdown_text)
    _atomic_write_text(json_path, json.dumps(json_payload, ensure_ascii=False, indent=2) + "\n")

    conn.execute(
        """
        INSERT INTO fuyao_sync_run (
            run_at, status, scope_codes_json, gate_passed, gate_report_json, brief_sha256, message
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_at,
            "success",
            json.dumps(plain_codes, ensure_ascii=False),
            1,
            json.dumps(gate, ensure_ascii=False),
            brief_sha256,
            f"published {md_path.name} ({gate['latest_trade_date']})",
        ),
    )
    conn.commit()

    return {
        "status": "success",
        "latest_trade_date": gate["latest_trade_date"],
        "brief_sha256": brief_sha256,
        "md_path": str(md_path),
        "json_path": str(json_path),
        "warnings": gate["warnings"],
    }
