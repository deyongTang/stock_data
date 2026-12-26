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
import uuid
from datetime import date, datetime, timedelta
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


def _parse_calendar_dates(data: dict) -> list[str]:
    """严格校验交易日历响应并返回 YYYYMMDD 字符串列表；遇非法项直接抛 FuyaoApiError。"""
    if not isinstance(data, dict) or not isinstance(data.get("item"), list):
        raise FuyaoApiError("交易日历接口返回缺少合法 item 列表")
    parsed: list[str] = []
    for item in data["item"]:
        if not isinstance(item, dict):
            raise FuyaoApiError("交易日历返回包含非法日期项")
        raw_d = item.get("date")
        if raw_d is None:
            raise FuyaoApiError("交易日历返回包含非法日期项")
        s_d = str(raw_d).strip()
        if len(s_d) != 8 or not s_d.isdigit():
            raise FuyaoApiError(f"交易日历返回包含非法日期项：{raw_d!r}")
        _normalize_date(s_d)
        parsed.append(s_d)
    return parsed


def is_a_share_trading_day(client: FuyaoClient, target_date: str | date) -> bool:
    """查询扶摇官方交易日历接口，判断目标日期是否为 A 股交易日（结构异常时 fail-closed 抛错）。"""
    norm_d = target_date if isinstance(target_date, date) else _normalize_date(target_date)
    ymd = norm_d.strftime("%Y%m%d")
    data = client.get(
        "/api/a-share/calendar/trading-days",
        params={"start_date": ymd, "end_date": ymd},
    )
    dates = set(_parse_calendar_dates(data))
    return ymd in dates


def latest_a_share_trading_day(client: FuyaoClient, target_date: str | date) -> str:
    """查询截至 target_date 近 20 个自然日内最新的 A 股交易日（返回 YYYY-MM-DD）。"""
    norm_d = target_date if isinstance(target_date, date) else _normalize_date(target_date)
    start_ymd = (norm_d - timedelta(days=20)).strftime("%Y%m%d")
    end_ymd = norm_d.strftime("%Y%m%d")
    data = client.get(
        "/api/a-share/calendar/trading-days",
        params={"start_date": start_ymd, "end_date": end_ymd},
    )
    valid_dates = [_normalize_date(s_d).isoformat() for s_d in _parse_calendar_dates(data)]
    if not valid_dates:
        raise FuyaoApiError(f"交易日历区间 {start_ymd}–{end_ymd} 未返回任何有效交易日")
    return max(valid_dates)


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, col_type: str) -> None:
    """无损幂等添加缺失列，支持平滑升级既有洁净生产库。"""
    existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")


def _ensure_stock_news_composite_pk(conn: sqlite3.Connection) -> None:
    """无损将旧版 fuyao_stock_news 单列主键 (url) 迁移至复合主键 (code, url)。"""
    cols = conn.execute("PRAGMA table_info(fuyao_stock_news)").fetchall()
    if not cols:
        return
    pk_cols = {r[1] for r in cols if int(r[5] or 0) > 0}
    if pk_cols != {"url"}:
        return
    before_cnt = conn.execute("SELECT COUNT(*) FROM fuyao_stock_news").fetchone()[0]
    with conn:
        conn.execute("DROP TABLE IF EXISTS fuyao_stock_news_v2")
        conn.execute(
            """
            CREATE TABLE fuyao_stock_news_v2 (
                url          TEXT NOT NULL,
                code         TEXT NOT NULL,
                title        TEXT NOT NULL,
                summary      TEXT,
                publish_time TEXT,
                source       TEXT,
                fetched_at   TEXT NOT NULL,
                PRIMARY KEY (code, url),
                FOREIGN KEY (code) REFERENCES fuyao_stock_basic(code)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO fuyao_stock_news_v2 (
                url, code, title, summary, publish_time, source, fetched_at
            )
            SELECT
                CASE
                    WHEN url IS NULL OR trim(url) = ''
                        THEN 'fuyao://migrated-null-url/' || code || '/' || rowid
                    ELSE url
                END,
                code, title, summary, publish_time, source, fetched_at
            FROM fuyao_stock_news
            """
        )
        after_cnt = conn.execute("SELECT COUNT(*) FROM fuyao_stock_news_v2").fetchone()[0]
        if after_cnt != before_cnt:
            raise RuntimeError(
                f"fuyao_stock_news 主键迁移校验失败：迁移前 {before_cnt} 行，迁移后 {after_cnt} 行"
            )
        conn.execute("DROP TABLE fuyao_stock_news")
        conn.execute("ALTER TABLE fuyao_stock_news_v2 RENAME TO fuyao_stock_news")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_fuyao_stock_news_code_time "
            "ON fuyao_stock_news(code, publish_time DESC)"
        )


def init_prod_db(db_path: Path, schema_path: Path | None = None) -> sqlite3.Connection:
    """初始化并返回启用外键与 WAL 的洁净生产库连接。"""
    schema_file = schema_path or default_prod_schema_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(schema_file.read_text(encoding="utf-8"))
    _ensure_column(conn, "fuyao_valuation_snapshot", "float_market_cap", "REAL")
    _ensure_column(conn, "fuyao_financial_statement", "roe_deduct_weighted", "REAL")
    _ensure_column(conn, "fuyao_sync_run", "started_at", "TEXT")
    _ensure_column(conn, "fuyao_sync_run", "finished_at", "TEXT")
    _ensure_column(conn, "fuyao_sync_run", "duration_ms", "INTEGER")
    _ensure_column(conn, "fuyao_sync_run", "expected_trade_date", "TEXT")
    _ensure_stock_news_composite_pk(conn)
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
    per_code_rows: dict[str, int] = {from_thscode(t): 0 for t in thscodes}
    per_code_max_date: dict[str, str | None] = {from_thscode(t): None for t in thscodes}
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
                ON CONFLICT(code, url) DO NOTHING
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
                board_codes = [r[1] for r in rows]
                placeholders = ",".join("?" for _ in board_codes)
                conn.execute(
                    f"DELETE FROM fuyao_stock_board WHERE code=? AND board_code NOT IN ({placeholders})",
                    (code, *board_codes),
                )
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
    per_code_rows: dict[str, int] = {from_thscode(t): 0 for t in thscodes}
    per_code_max_date: dict[str, str | None] = {from_thscode(t): None for t in thscodes}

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
            # 合并库内既有收盘价与本次返回收盘价，避免当批漏返回中间交易日时把两日涨幅算作单日涨幅
            existing_closes = {
                r["trade_date"]: r["close"]
                for r in conn.execute(
                    "SELECT trade_date, close FROM fuyao_daily_quote WHERE code=?",
                    (code,),
                ).fetchall()
                if r["close"] is not None
            }
            merged_closes = dict(existing_closes)
            parsed_bars = []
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
                if close_p is not None:
                    merged_closes[t_date] = close_p
                parsed_bars.append((t_date, open_p, close_p, high_p, low_p, vol_shares, vol_lots, amt_yuan))

            all_dates_sorted = sorted(merged_closes.keys())
            prev_close_by_date: dict[str, float | None] = {}
            for i_d, d_key in enumerate(all_dates_sorted):
                prev_close_by_date[d_key] = merged_closes[all_dates_sorted[i_d - 1]] if i_d > 0 else None

            rows = []
            for t_date, open_p, close_p, high_p, low_p, vol_shares, vol_lots, amt_yuan in parsed_bars:
                prev_close = prev_close_by_date.get(t_date)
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
                per_code_rows[code] = len(rows)
                per_code_max_date[code] = max(r[1] for r in rows)

    return {
        "rows": total_rows,
        "per_code_rows": per_code_rows,
        "per_code_max_date": per_code_max_date,
    }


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
        return {"rows": 0, "indices": 0, "skipped": [], "per_index_max_date": {}}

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
    per_index_max_date: dict[str, str] = {}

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
                per_index_max_date[ths] = max(r[2] for r in rows)

    return {
        "rows": total_rows,
        "indices": synced_indices,
        "skipped": skipped,
        "per_index_max_date": per_index_max_date,
    }


def sync_prod_valuations(
    conn: sqlite3.Connection,
    client: FuyaoClient,
    codes: Sequence[str],
    *,
    expected_trade_date: str | None = None,
    allow_non_trading_snap_align: bool = False,
) -> dict:
    """逐批同步全部 5 项权威估值快照（PE-TTM/PE-MRQ/PB-MRQ/PS-TTM/PCF-TTM）与竞价流通市值，严格隔离时间戳。"""
    thscodes = list(dict.fromkeys(to_thscode(c) for c in codes))
    exp_date = _normalize_date(expected_trade_date).isoformat() if expected_trade_date else None
    now = now_local()
    written = 0
    auction_date_mismatch = 0
    synced_dates: set[str] = set()
    per_code_dates: dict[str, str] = {}

    for batch in chunked(thscodes, 100):
        v_data = client.get("/api/a-share/valuations/snapshot", params={"thscodes": ",".join(batch)})
        v_items = [
            item for item in (v_data.get("item") or [])
            if isinstance(item, dict) and item.get("thscode")
        ]
        if not v_items:
            continue
        raw_v_ts = v_data.get("timestamp")
        if raw_v_ts is None:
            raise FuyaoApiError("估值快照返回非空 item 但缺少有效 timestamp")
        try:
            v_ts = int(raw_v_ts)
        except (TypeError, ValueError) as exc:
            raise FuyaoApiError(f"估值快照 timestamp 非法：{raw_v_ts!r}") from exc
        v_date = ms_to_date(v_ts)
        v_quote_time = ms_to_compact_time(v_ts)
        val_map = {str(item["thscode"]).upper(): item for item in v_items}

        p_data = client.get("/api/a-share/prices/snapshot", params={"thscodes": ",".join(batch)})
        p_items = [
            item for item in (p_data.get("item") or [])
            if isinstance(item, dict) and item.get("thscode")
        ]
        price_map: dict[str, dict] = {}
        if p_items:
            raw_p_ts = p_data.get("timestamp")
            if raw_p_ts is None:
                raise FuyaoApiError("价格快照返回非空 item 但缺少有效 timestamp")
            try:
                p_date = ms_to_date(int(raw_p_ts))
            except (TypeError, ValueError) as exc:
                raise FuyaoApiError(f"价格快照 timestamp 非法：{raw_p_ts!r}") from exc
            if p_date != v_date:
                raise FuyaoApiError(
                    f"估值快照日期({v_date})与价格快照日期({p_date})不一致，拒绝混写"
                )
            price_map = {str(item["thscode"]).upper(): item for item in p_items}

        auction_map: dict[str, dict] = {}
        try:
            a_data = client.get(
                "/api/a-share/auction/snapshot",
                params={"thscodes": ",".join(batch), "stage": "final"},
            )
            a_items = [
                item for item in (a_data.get("item") or [])
                if isinstance(item, dict) and item.get("thscode")
            ]
            if a_items:
                raw_a_ts = a_data.get("timestamp")
                if raw_a_ts is None:
                    auction_date_mismatch += 1
                else:
                    try:
                        a_date = ms_to_date(int(raw_a_ts))
                    except (TypeError, ValueError):
                        auction_date_mismatch += 1
                    else:
                        if a_date != v_date:
                            auction_date_mismatch += 1
                        else:
                            auction_map = {str(item["thscode"]).upper(): item for item in a_items}
        except FuyaoApiError as exc:
            if exc.code not in (3001, 3002, 3004):
                raise

        # 仅在明确确认非交易日且外层墙钟晚于最近已收盘交易日时，强校验价格一致(<=0.5%)后才对齐落库日期
        save_date = v_date
        if allow_non_trading_snap_align and exp_date and v_date > exp_date:
            comparable = 0
            all_match = True
            for ths in batch:
                if ths not in val_map:
                    continue
                p = price_map.get(ths) or {}
                last_px = _to_float_or_none(p.get("last_price"))
                if not _is_finite_pos(last_px):
                    continue
                code = from_thscode(ths)
                q_row = conn.execute(
                    "SELECT close FROM fuyao_daily_quote WHERE code=? AND trade_date=?",
                    (code, exp_date),
                ).fetchone()
                q_close = _to_float_or_none(q_row[0]) if q_row else None
                if not _is_finite_pos(q_close):
                    continue
                comparable += 1
                if abs(last_px - q_close) / q_close > 0.005:
                    all_match = False
                    break
            if comparable >= 1 and all_match:
                save_date = exp_date

        for ths in batch:
            v = val_map.get(ths)
            if not v:
                continue
            code = from_thscode(ths)
            p = price_map.get(ths) or {}
            a = auction_map.get(ths) or {}
            conn.execute(
                """
                INSERT INTO fuyao_valuation_snapshot (
                    code, trade_date, quote_time, close,
                    pe_ttm, pe_mrq, pb_mrq, ps_ttm, pcf_ttm, float_market_cap, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code, trade_date) DO UPDATE SET
                    quote_time=excluded.quote_time,
                    close=excluded.close,
                    pe_ttm=excluded.pe_ttm,
                    pe_mrq=excluded.pe_mrq,
                    pb_mrq=excluded.pb_mrq,
                    ps_ttm=excluded.ps_ttm,
                    pcf_ttm=excluded.pcf_ttm,
                    float_market_cap=excluded.float_market_cap,
                    fetched_at=excluded.fetched_at
                """,
                (
                    code,
                    save_date,
                    v_quote_time,
                    _to_float_or_none(p.get("last_price")),
                    _to_float_or_none(v.get("pe_ttm")),
                    _to_float_or_none(v.get("pe_mrq")),
                    _to_float_or_none(v.get("pb_mrq")),
                    _to_float_or_none(v.get("ps_ttm")),
                    _to_float_or_none(v.get("pcf_ttm")),
                    _to_float_or_none(a.get("float_market_cap")),
                    now,
                ),
            )
            written += 1
            synced_dates.add(save_date)
            per_code_dates[code] = save_date

    trade_date_out = max(synced_dates) if synced_dates else None
    return {
        "rows": written,
        "trade_date": trade_date_out,
        "auction_date_mismatch": auction_date_mismatch,
        "per_code_dates": per_code_dates,
    }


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
                "roe_deduct_weighted": None,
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
        if r_ms is not None and int(r_ms) >= int(period_end_ms):
            d_iso = ms_to_date(int(r_ms))
            if rec["disclosure_date"] is None or d_iso > rec["disclosure_date"]:
                rec["disclosure_date"] = d_iso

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
                # 扶摇上游在 Q1(03-31)/Q3(09-30) 会静默沿用上一半年度/年度扣非 ROE，仅半年报与年报可信
                if report_date.endswith(("-06-30", "-12-31")):
                    rec["roe_deduct_weighted"] = ind_map.get("index_deduct_weighted_avg_roe")
                else:
                    rec["roe_deduct_weighted"] = None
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
                roe_weighted, roe_deduct_weighted, gross_margin, net_margin, debt_ratio,
                revenue_yoy, net_profit_yoy, current_ratio, fetched_at
            ) VALUES (
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?,
                ?, ?, ?,
                ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?
            )
            ON CONFLICT(code, report_date) DO UPDATE SET
                disclosure_date=CASE
                    WHEN excluded.disclosure_date IS NULL THEN fuyao_financial_statement.disclosure_date
                    WHEN fuyao_financial_statement.disclosure_date IS NULL THEN excluded.disclosure_date
                    WHEN excluded.disclosure_date > fuyao_financial_statement.disclosure_date THEN excluded.disclosure_date
                    ELSE fuyao_financial_statement.disclosure_date
                END,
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
                roe_deduct_weighted=CASE
                    WHEN excluded.report_date LIKE '%-06-30' OR excluded.report_date LIKE '%-12-31'
                        THEN COALESCE(excluded.roe_deduct_weighted, fuyao_financial_statement.roe_deduct_weighted)
                    ELSE NULL
                END,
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
                rec["roe_weighted"], rec["roe_deduct_weighted"], rec["gross_margin"], rec["net_margin"], rec["debt_ratio"],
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
    *,
    expected_trade_date: str | None = None,
    as_of: str | None = None,
) -> dict:
    """生产发布前强校验门禁（Fail-Closed）。任何 errors 非空即阻断发布。"""
    plain_codes = list(dict.fromkeys(from_thscode(c) for c in codes))
    errors: list[str] = []
    warnings: list[str] = []
    per_stock: dict[str, dict] = {}
    stock_latest_dates: dict[str, str] = {}

    norm_expected = _normalize_date(expected_trade_date).isoformat() if expected_trade_date else None
    norm_as_of = _normalize_date(as_of).isoformat() if as_of else None
    cutoff = norm_as_of or norm_expected

    if not plain_codes:
        errors.append("监控股票池为空")
    if not benchmarks:
        errors.append("缺少必选宽基基准配置（benchmarks 不能为空）")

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

        if cutoff:
            quotes = conn.execute(
                """
                SELECT trade_date, open, close, high, low, volume_shares, amount_yuan, adjust
                FROM fuyao_daily_quote
                WHERE code=? AND trade_date <= ?
                ORDER BY trade_date ASC
                """,
                (code, cutoff),
            ).fetchall()
        else:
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
        info["latest_volume_shares"] = quotes[-1]["volume_shares"]
        info["bad_ohlc"] = bad_ohlc
        info["suspended"] = False
        per_stock[code] = info

    latest_trade_date = max(stock_latest_dates.values()) if stock_latest_dates else None
    if cutoff and latest_trade_date and latest_trade_date != cutoff:
        errors.append(
            f"监控池最新行情日期({latest_trade_date})与指定截止日({cutoff})不一致，拒绝跨日混用截面"
        )
    # 唯一生效截止日：门禁与正文严格统一使用 latest_trade_date（若有）
    eff_as_of = latest_trade_date or cutoff

    # 基于 eff_as_of 硬过滤校验财报与公告（严防未来信息与未知披露日前视泄漏）
    for code in plain_codes:
        info = per_stock.get(code)
        if not info or info.get("status") == "missing_basic":
            continue
        name = info.get("name", code)

        if eff_as_of:
            null_disc_cnt = conn.execute(
                """
                SELECT COUNT(*) FROM fuyao_financial_statement
                WHERE code=? AND report_date <= ? AND disclosure_date IS NULL
                """,
                (code, eff_as_of),
            ).fetchone()[0]
            if null_disc_cnt:
                warnings.append(
                    f"{code}({name}): 存在 {null_disc_cnt} 期未知披露日(disclosure_date IS NULL)财报，已按无前视原则隔离"
                )
            fin_rows = conn.execute(
                """
                SELECT report_date, disclosure_date, operating_income, parent_net_profit, act_cash_flow_net, assets_total
                FROM fuyao_financial_statement
                WHERE code=? AND report_date <= ? AND disclosure_date IS NOT NULL AND disclosure_date <= ?
                ORDER BY report_date DESC
                """,
                (code, eff_as_of, eff_as_of),
            ).fetchall()
        else:
            fin_rows = conn.execute(
                "SELECT report_date, disclosure_date, operating_income, parent_net_profit, act_cash_flow_net, assets_total "
                "FROM fuyao_financial_statement WHERE code=? AND disclosure_date IS NOT NULL ORDER BY report_date DESC",
                (code,),
            ).fetchall()

        if not fin_rows:
            errors.append(f"{code}({name}): 缺少官方财务报表记录")
        else:
            info["financial_periods"] = len(fin_rows)
            info["latest_report_date"] = fin_rows[0]["report_date"]
            last_idx = len(fin_rows) - 1
            for idx, fr in enumerate(fin_rows):
                if fr["disclosure_date"] is None:
                    warnings.append(f"{code}({name}): 财报期 {fr['report_date']} 缺少披露日（disclosure_date）")
                elif fr["disclosure_date"] < fr["report_date"]:
                    errors.append(
                        f"{code}: 财报披露日({fr['disclosure_date']})早于报告期末({fr['report_date']})"
                    )
                vals_core = (fr["operating_income"], fr["parent_net_profit"], fr["act_cash_flow_net"])
                assets_total = fr["assets_total"]
                if all(v is None for v in vals_core):
                    if idx == 0 or idx < last_idx or not _is_finite_pos(assets_total):
                        errors.append(f"{code}({name}): 财报期 {fr['report_date']} 核心财务字段全为空")
                    else:
                        warnings.append(
                            f"{code}({name}): 历史财报期 {fr['report_date']} 仅含资产负债表数据（利润/现金流为空，疑似招股尾部期）"
                        )
                for field in ("operating_income", "parent_net_profit", "act_cash_flow_net", "assets_total"):
                    val = fr[field]
                    if val is not None and not math.isfinite(val):
                        errors.append(f"{code}: 财报字段 {field} 存在非法非有限数值")

        if eff_as_of:
            notice_cnt = conn.execute(
                """
                SELECT COUNT(*), SUM(CASE WHEN interpretation_text IS NOT NULL THEN 1 ELSE 0 END)
                FROM fuyao_notice
                WHERE code=? AND notice_date IS NOT NULL AND notice_date <= ?
                """,
                (code, eff_as_of),
            ).fetchone()
        else:
            notice_cnt = conn.execute(
                "SELECT COUNT(*), SUM(CASE WHEN interpretation_text IS NOT NULL THEN 1 ELSE 0 END) "
                "FROM fuyao_notice WHERE code=?",
                (code,),
            ).fetchone()
        info["notices"] = notice_cnt[0]
        info["notices_interpreted"] = notice_cnt[1] or 0
        if notice_cnt[0] == 0:
            warnings.append(f"{code}({name}): 未获取到近期官方公告")
        elif info["notices_interpreted"] == 0:
            warnings.append(f"{code}({name}): 暂无含结构化解读的官方公告")

    suspended_codes: list[str] = []
    if latest_trade_date:
        if norm_expected and latest_trade_date != norm_expected:
            errors.append(
                f"监控池最新交易日({latest_trade_date})未达到目标交易日({norm_expected})（疑似上游停更或抓取为空）"
            )

        # 先校验宽基基准指数在 latest_trade_date 均完整有效（作为判断是否单股停牌的核心锚点）
        bench_errors_before = len(errors)
        all_benchmarks_fresh = True
        for b_code, b_name in benchmarks:
            b_ths = b_code.strip().upper()
            b_row = conn.execute(
                "SELECT close FROM fuyao_index_quote WHERE thscode=? AND trade_date=?",
                (b_ths, latest_trade_date),
            ).fetchone()
            if b_row is None or not _is_finite_pos(b_row["close"]):
                all_benchmarks_fresh = False
                break

        # 判断是否有至少 1 只健康标的拥有新鲜日线(volume>0) + 当日估值快照
        healthy_fresh_codes: set[str] = set()
        for code in plain_codes:
            info = per_stock.get(code) or {}
            if info.get("latest_quote_date") != latest_trade_date:
                continue
            lv = info.get("latest_volume_shares")
            if lv is None or not _is_finite_pos(lv):
                continue
            if info.get("bad_ohlc", 0) != 0:
                continue
            snap_chk = conn.execute(
                "SELECT trade_date FROM fuyao_valuation_snapshot WHERE code=? AND trade_date=?",
                (code, latest_trade_date),
            ).fetchone()
            if snap_chk is not None:
                healthy_fresh_codes.add(code)

        # 仅在多股池 + 基准全齐 + 至少 1 只健康标的 + 目标日已达到 时允许单股停牌隔离
        can_isolate_suspension = (
            len(plain_codes) >= 2
            and all_benchmarks_fresh
            and len(healthy_fresh_codes) >= 1
            and (not norm_expected or latest_trade_date == norm_expected)
        )

        for code, d in stock_latest_dates.items():
            info = per_stock.get(code) or {}
            lv = info.get("latest_volume_shares")
            is_zero_vol = (lv is not None and math.isfinite(float(lv)) and float(lv) == 0.0)
            is_stale = (d != latest_trade_date)
            # 若估值快照日期严格晚于最新日线日期，属于跨源日期错位脏数据，绝不误放行为停牌
            snap_dt_row = conn.execute(
                "SELECT MAX(trade_date) FROM fuyao_valuation_snapshot WHERE code=? AND trade_date <= ?",
                (code, cutoff or latest_trade_date),
            ).fetchone()
            snap_dt = str(snap_dt_row[0]) if (snap_dt_row and snap_dt_row[0]) else None
            snap_not_ahead = (snap_dt is None or snap_dt <= d)
            if (
                (is_stale or is_zero_vol)
                and can_isolate_suspension
                and snap_not_ahead
                and info.get("bad_ohlc", 0) == 0
                and info.get("quote_days", 0) >= 1
                and info.get("financial_periods", 0) >= 1
            ):
                info["suspended"] = True
                suspended_codes.append(code)
                warnings.append(
                    f"{code}({info.get('name', code)}): 目标日({latest_trade_date})疑似停牌（最近成交日 {d}），已按单股停牌隔离机制放行其余健康标的"
                )
            elif is_stale:
                errors.append(
                    f"{code}: 最新行情日期({d})与监控池最新交易日({latest_trade_date})不一致（疑似缺数或停牌）"
                )

        # 估值快照日期必须对齐最新交易日（停牌隔离股豁免日期对齐报错，但仍检查既有快照字段有限性）
        for code in plain_codes:
            is_susp = bool((per_stock.get(code) or {}).get("suspended"))
            if cutoff:
                snap = conn.execute(
                    """
                    SELECT trade_date, close, pe_ttm, pe_mrq, pb_mrq, ps_ttm, pcf_ttm, float_market_cap
                    FROM fuyao_valuation_snapshot
                    WHERE code=? AND trade_date <= ?
                    ORDER BY trade_date DESC LIMIT 1
                    """,
                    (code, cutoff),
                ).fetchone()
            else:
                snap = conn.execute(
                    """
                    SELECT trade_date, close, pe_ttm, pe_mrq, pb_mrq, ps_ttm, pcf_ttm, float_market_cap
                    FROM fuyao_valuation_snapshot
                    WHERE code=?
                    ORDER BY trade_date DESC LIMIT 1
                    """,
                    (code,),
                ).fetchone()
            if snap is None:
                if not is_susp:
                    errors.append(f"{code}: 缺少估值快照")
            elif snap["trade_date"] != latest_trade_date and not is_susp:
                errors.append(
                    f"{code}: 估值快照日期({snap['trade_date']})与最新交易日({latest_trade_date})不对齐"
                )
            else:
                for v_field in ("close", "pe_ttm", "pe_mrq", "pb_mrq", "ps_ttm", "pcf_ttm", "float_market_cap"):
                    v_val = snap[v_field]
                    if v_val is not None and not math.isfinite(v_val):
                        errors.append(f"{code}: 估值快照字段 {v_field} 存在非法非有限数值")
                if snap["pe_ttm"] is None or snap["pb_mrq"] is None:
                    warnings.append(f"{code}: 估值快照部分指标为上游空值（已原样保留）")

        # 必选宽基基准校验（沪深300/科创50等，含最近 260 日历史收盘与完整 OHLC 检查）
        for b_code, b_name in benchmarks:
            b_ths = b_code.strip().upper()
            hist_rows = conn.execute(
                """
                SELECT trade_date, open, close, high, low
                FROM fuyao_index_quote
                WHERE thscode=? AND trade_date <= ?
                ORDER BY trade_date DESC
                LIMIT 260
                """,
                (b_ths, latest_trade_date),
            ).fetchall()
            latest_row = hist_rows[0] if (hist_rows and hist_rows[0]["trade_date"] == latest_trade_date) else None
            if latest_row is None:
                errors.append(f"基准指数 {b_name}({b_ths}) 缺少 {latest_trade_date} 日线行情")
            else:
                bc, bo, bh, bl = latest_row["close"], latest_row["open"], latest_row["high"], latest_row["low"]
                if not _is_finite_pos(bc):
                    errors.append(f"基准指数 {b_name}({b_ths}) 在 {latest_trade_date} 收盘价异常（{bc!r}）")
                elif any(x is not None and not _is_finite_pos(x) for x in (bo, bh, bl)):
                    errors.append(f"基准指数 {b_name}({b_ths}) 在 {latest_trade_date} 存在非正/非有限 OHLC 值")
                elif bh is not None and bl is not None and (
                    bl > bh or bl > bc or bc > bh or (bo is not None and (bo < bl or bo > bh))
                ):
                    errors.append(f"基准指数 {b_name}({b_ths}) 在 {latest_trade_date} 存在异常 OHLC 关系")
            for hr in hist_rows[1:]:
                if not _is_finite_pos(hr["close"]):
                    errors.append(
                        f"基准指数 {b_name}({b_ths}) 历史行情 {hr['trade_date']} 收盘价异常（{hr['close']!r}）"
                    )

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
        "expected_trade_date": norm_expected,
        "as_of": eff_as_of,
        "suspended_codes": suspended_codes,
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


def _fmt_money(value: float | None) -> str:
    if value is None:
        return "—"
    if abs(value) >= 1e8:
        return f"{value / 1e8:+.2f}亿"
    return f"{value / 1e4:+.1f}万"


def _index_returns(conn: sqlite3.Connection, thscode: str, as_of: str) -> dict | None:
    rows = conn.execute(
        """
        SELECT index_name, trade_date, close, pct_change
        FROM fuyao_index_quote
        WHERE thscode=? AND trade_date <= ?
        ORDER BY trade_date DESC
        LIMIT 260
        """,
        (thscode, as_of),
    ).fetchall()
    if not rows:
        return None
    rows = list(reversed(rows))
    # 严禁过滤掉 close 非法行后再按下标滑窗取 lag，保持完整交易日序列对齐
    close_by_date = {r["trade_date"]: r["close"] for r in rows if _is_finite_pos(r["close"])}
    latest = rows[-1]
    latest_close = latest["close"] if _is_finite_pos(latest["close"]) else None
    ret_vals: dict[str, float | None] = {}
    ret_dates: dict[str, tuple[str, str]] = {}
    for lag in (5, 20, 60, 120, 250):
        k = str(lag)
        if len(rows) > lag:
            base_r = rows[-(lag + 1)]
            end_r = rows[-1]
            if _is_finite_pos(base_r["close"]) and _is_finite_pos(end_r["close"]):
                ret_vals[k] = (end_r["close"] / base_r["close"] - 1.0) * 100.0
                ret_dates[k] = (base_r["trade_date"], end_r["trade_date"])
            else:
                ret_vals[k] = None
        else:
            ret_vals[k] = None
    return {
        "thscode": thscode,
        "name": latest["index_name"],
        "trade_date": latest["trade_date"],
        "close": latest_close,
        "pct_1d": latest["pct_change"],
        "ret_5d": ret_vals["5"],
        "ret_20d": ret_vals["20"],
        "ret_60d": ret_vals["60"],
        "ret_120d": ret_vals["120"],
        "ret_250d": ret_vals["250"],
        "ret_dates": ret_dates,
        "dates": [r["trade_date"] for r in rows],
        "close_by_date": close_by_date,
    }


def _aligned_excess(
    stock_close_by_date: dict[str, float],
    stock_end_date: str,
    bench_stats: dict | None,
    window: int,
) -> float | None:
    """严格按基准交易日区间 (start_d, end_d) 计算对齐超额收益；缺口或滞后返回 None。"""
    if not bench_stats or bench_stats.get("trade_date") != stock_end_date:
        return None
    span = (bench_stats.get("ret_dates") or {}).get(str(window))
    if not span:
        return None
    start_d, end_d = span
    if end_d != stock_end_date:
        return None
    s_start = stock_close_by_date.get(start_d)
    s_end = stock_close_by_date.get(end_d)
    bench_ret = bench_stats.get(f"ret_{window}d")
    if s_start is None or s_end is None or s_start <= 0 or s_end <= 0 or bench_ret is None:
        return None
    stock_ret = (s_end / s_start - 1.0) * 100.0
    return stock_ret - bench_ret


def _excess(stock_ret: float | None, bench_ret: float | None) -> float | None:
    if stock_ret is None or bench_ret is None:
        return None
    return stock_ret - bench_ret


def _sample_std_pct(values: list[float]) -> float | None:
    if len(values) < 2:
        return None
    mean = sum(values) / float(len(values))
    var = sum((x - mean) ** 2 for x in values) / float(len(values) - 1)
    return math.sqrt(var) * 100.0


def _pearson_aligned(
    rets_a: dict[str, float],
    rets_b: dict[str, float],
    window: int,
) -> float | None:
    common_dates = sorted(set(rets_a.keys()) & set(rets_b.keys()))[-window:]
    if len(common_dates) < 10:
        return None
    xs = [rets_a[d] for d in common_dates]
    ys = [rets_b[d] for d in common_dates]
    mx = sum(xs) / float(len(xs))
    my = sum(ys) / float(len(ys))
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den_x = sum((x - mx) ** 2 for x in xs)
    den_y = sum((y - my) ** 2 for y in ys)
    if den_x <= 0.0 or den_y <= 0.0:
        return None
    r = num / math.sqrt(den_x * den_y)
    return max(-1.0, min(1.0, r))


def _compute_portfolio_risk(
    conn: sqlite3.Connection,
    plain_codes: Sequence[str],
    code_names: dict[str, str],
    as_of: str,
    *,
    ref_dates: Sequence[str] | None = None,
) -> dict:
    """计算监控池日收益率波动率（20/60日，ddof=1）与两两皮尔逊相关系数矩阵。"""
    returns_by_code: dict[str, dict[str, float]] = {}
    volatility: dict[str, dict[str, float | None]] = {}
    prev_td_map: dict[str, str] | None = None
    if ref_dates and len(ref_dates) >= 2:
        prev_td_map = {ref_dates[i]: ref_dates[i - 1] for i in range(1, len(ref_dates))}

    for code in plain_codes:
        rows = conn.execute(
            """
            SELECT trade_date, close
            FROM fuyao_daily_quote
            WHERE code=? AND trade_date <= ?
            ORDER BY trade_date DESC
            LIMIT 70
            """,
            (code, as_of),
        ).fetchall()
        rows = list(reversed(rows))
        close_map = {r["trade_date"]: r["close"] for r in rows if _is_finite_pos(r["close"])}
        ret_map: dict[str, float] = {}
        if prev_td_map is not None:
            for r in rows:
                d = r["trade_date"]
                c = close_map.get(d)
                prev_d = prev_td_map.get(d)
                prev_c = close_map.get(prev_d) if prev_d else None
                if c is not None and prev_c is not None and prev_c > 0:
                    ret_map[d] = (c - prev_c) / prev_c
        else:
            prev_close: float | None = None
            for r in rows:
                c = r["close"]
                if prev_close is not None and prev_close > 0 and c is not None:
                    ret_map[r["trade_date"]] = (c - prev_close) / prev_close
                if c is not None:
                    prev_close = c
        returns_by_code[code] = ret_map
        ret_vals = [ret_map[d] for d in sorted(ret_map.keys())]
        n_ret = len(ret_vals)
        vol_20 = _sample_std_pct(ret_vals[-20:]) if n_ret >= 20 else None
        vol_60 = _sample_std_pct(ret_vals[-60:]) if n_ret >= 60 else None
        volatility[code] = {
            "vol_20d_pct": round(vol_20, 4) if vol_20 is not None else None,
            "vol_60d_pct": round(vol_60, 4) if vol_60 is not None else None,
            "vol_20d_samples": min(n_ret, 20),
            "vol_60d_samples": min(n_ret, 60),
            "return_samples": n_ret,
        }

    corr_20d: dict[str, dict[str, float | None]] = {}
    corr_60d: dict[str, dict[str, float | None]] = {}
    high_corr_pairs: list[dict] = []

    for i, c1 in enumerate(plain_codes):
        corr_20d[c1] = {}
        corr_60d[c1] = {}
        for j, c2 in enumerate(plain_codes):
            if c1 == c2:
                r20 = 1.0 if len(returns_by_code[c1]) >= 10 else None
                r60 = 1.0 if len(returns_by_code[c1]) >= 10 else None
            else:
                raw20 = _pearson_aligned(returns_by_code[c1], returns_by_code[c2], 20)
                raw60 = _pearson_aligned(returns_by_code[c1], returns_by_code[c2], 60)
                r20 = round(raw20, 4) if raw20 is not None else None
                r60 = round(raw60, 4) if raw60 is not None else None
                if i < j and raw20 is not None and raw20 >= 0.70:
                    high_corr_pairs.append({
                        "code_a": c1,
                        "name_a": code_names.get(c1, c1),
                        "code_b": c2,
                        "name_b": code_names.get(c2, c2),
                        "corr_20d": round(raw20, 4),
                    })
            corr_20d[c1][c2] = r20
            corr_60d[c1][c2] = r60

    return {
        "volatility": volatility,
        "corr_20d": corr_20d,
        "corr_60d": corr_60d,
        "high_corr_pairs": high_corr_pairs,
    }


def _compute_quarterly_financials(fins_all: list[dict]) -> tuple[list[dict], str | None]:
    """从累计报表按确定性相减拆出最多 4 个最近单季数据及归母占比下降提示。"""
    q_map = {"03-31": 1, "06-30": 2, "09-30": 3, "12-31": 4}
    by_yr_q: dict[tuple[int, int], dict] = {}
    for f in fins_all:
        rd = f.get("report_date") or ""
        if len(rd) != 10:
            continue
        q_num = q_map.get(rd[5:])
        if q_num is None:
            continue
        try:
            yr = int(rd[:4])
        except ValueError:
            continue
        by_yr_q[(yr, q_num)] = f

    core_fields = ("operating_income", "net_profit", "parent_net_profit", "act_cash_flow_net", "capex_cash")
    singles: dict[tuple[int, int], dict] = {}
    for (yr, q_num), rec in by_yr_q.items():
        vals: dict[str, float | None] = {}
        if q_num == 1:
            for fld in core_fields:
                vals[fld] = rec.get(fld)
        else:
            prev_cum = by_yr_q.get((yr, q_num - 1))
            for fld in core_fields:
                curr_v = rec.get(fld)
                prev_v = prev_cum.get(fld) if prev_cum is not None else None
                if curr_v is not None and prev_v is not None:
                    vals[fld] = curr_v - prev_v
                else:
                    vals[fld] = None

        if not any(vals[fld] is not None for fld in core_fields):
            continue

        np_v = vals["net_profit"]
        pnp_v = vals["parent_net_profit"]
        ocf_v = vals["act_cash_flow_net"]
        capex_v = vals["capex_cash"]
        minority = (np_v - pnp_v) if (np_v is not None and pnp_v is not None) else None
        parent_ratio = (pnp_v / np_v * 100.0) if (pnp_v is not None and np_v is not None and np_v > 0) else None
        fcf = (ocf_v - capex_v) if (ocf_v is not None and capex_v is not None) else None

        singles[(yr, q_num)] = {
            "fiscal_year": yr,
            "quarter": q_num,
            "label": f"{yr}Q{q_num}",
            "operating_income": vals["operating_income"],
            "net_profit": np_v,
            "parent_net_profit": pnp_v,
            "minority_net_profit": minority,
            "parent_ratio_pct": round(parent_ratio, 2) if parent_ratio is not None else None,
            "act_cash_flow_net": ocf_v,
            "capex_cash": capex_v,
            "fcf_balance": fcf,
            "rev_qoq_pct": None,
            "merged_np_qoq_pct": None,
            "parent_np_qoq_pct": None,
        }

    def _qoq(curr_v: float | None, prev_v: float | None) -> float | None:
        if curr_v is None or prev_v is None or prev_v <= 0:
            return None
        return round((curr_v / prev_v - 1.0) * 100.0, 2)

    for (yr, q_num), qrec in singles.items():
        prev_key = (yr - 1, 4) if q_num == 1 else (yr, q_num - 1)
        prev_q = singles.get(prev_key)
        if prev_q:
            qrec["rev_qoq_pct"] = _qoq(qrec["operating_income"], prev_q["operating_income"])
            qrec["merged_np_qoq_pct"] = _qoq(qrec["net_profit"], prev_q["net_profit"])
            qrec["parent_np_qoq_pct"] = _qoq(qrec["parent_net_profit"], prev_q["parent_net_profit"])

    ordered_keys = sorted(singles.keys(), reverse=True)[:4]
    quarterly_list = [singles[k] for k in ordered_keys]

    attribution_alert: str | None = None
    if len(quarterly_list) >= 2:
        curr_q, prev_q = quarterly_list[0], quarterly_list[1]
        expected_prev = (
            (curr_q["fiscal_year"] - 1, 4)
            if curr_q["quarter"] == 1
            else (curr_q["fiscal_year"], curr_q["quarter"] - 1)
        )
        if (prev_q["fiscal_year"], prev_q["quarter"]) == expected_prev:
            if (
                curr_q["net_profit"] is not None
                and prev_q["net_profit"] is not None
                and curr_q["parent_net_profit"] is not None
                and prev_q["parent_net_profit"] is not None
                and curr_q["parent_ratio_pct"] is not None
                and prev_q["parent_ratio_pct"] is not None
            ):
                merged_inc = curr_q["net_profit"] - prev_q["net_profit"]
                parent_inc = curr_q["parent_net_profit"] - prev_q["parent_net_profit"]
                if merged_inc > 0 and (prev_q["parent_ratio_pct"] - curr_q["parent_ratio_pct"]) > 5.0:
                    inc_ratio = parent_inc / merged_inc * 100.0
                    attribution_alert = (
                        f"> **利润归属提示**：{curr_q['label']} 归母占比由 "
                        f"{prev_q['parent_ratio_pct']:.2f}% 降至 {curr_q['parent_ratio_pct']:.2f}%，"
                        f"单季新增合并净利中归母占比 {inc_ratio:.2f}%。"
                    )

    return quarterly_list, attribution_alert


def build_prod_brief(
    conn: sqlite3.Connection,
    codes: Sequence[str],
    benchmarks: Sequence[tuple[str, str]],
    gate_report: dict,
    *,
    ah_pairs: dict[str, str] | None = None,
    overseas_peers: Sequence[dict] | None = None,
    use_futu: bool = True,
) -> tuple[str, dict]:
    """基于洁净生产库构建零噪音机构级 Markdown + JSON 双格式投研底稿（自动识别 v2 / v3）。"""
    from astock.sources.futu_enrich import load_futu_context

    plain_codes = list(dict.fromkeys(from_thscode(c) for c in codes))
    as_of = gate_report["latest_trade_date"]
    generated_at = now_local()

    code_names: dict[str, str] = {}
    a_prices_map: dict[str, float] = {}
    for code in plain_codes:
        nrow = conn.execute("SELECT name FROM fuyao_stock_basic WHERE code=?", (code,)).fetchone()
        code_names[code] = nrow["name"] if (nrow and nrow["name"]) else code
        qrow = conn.execute(
            "SELECT close FROM fuyao_daily_quote WHERE code=? AND trade_date <= ? ORDER BY trade_date DESC LIMIT 1",
            (code, as_of),
        ).fetchone()
        if qrow and qrow["close"] is not None:
            a_prices_map[code] = float(qrow["close"])

    bench_stats: dict[str, dict] = {}
    for b_code, _ in benchmarks:
        b_ths = b_code.strip().upper()
        stats = _index_returns(conn, b_ths, as_of)
        if stats:
            bench_stats[b_ths] = stats

    hs300 = bench_stats.get("000300.SH")
    ref_dates: list[str] = []
    for b_st in bench_stats.values():
        b_dates = b_st.get("dates") or []
        if b_dates and b_dates[-1] == as_of and len(b_dates) > len(ref_dates):
            ref_dates = list(b_dates)
    expected_prev_td: str | None = ref_dates[-2] if (len(ref_dates) >= 2 and ref_dates[-1] == as_of) else None

    expected_prev_dates: dict[str, str] = {}
    trading_dates_by_code: dict[str, list[str]] = {}
    for code in plain_codes:
        if expected_prev_td:
            expected_prev_dates[code] = expected_prev_td
        if ref_dates and len(ref_dates) >= 20:
            trading_dates_by_code[code] = ref_dates[-20:]
        else:
            q_ds = [
                r["trade_date"]
                for r in conn.execute(
                    "SELECT trade_date FROM fuyao_daily_quote WHERE code=? AND trade_date <= ? ORDER BY trade_date DESC LIMIT 20",
                    (code, as_of),
                ).fetchall()
            ]
            if q_ds:
                trading_dates_by_code[code] = list(reversed(q_ds))

    if use_futu:
        futu_ctx = load_futu_context(
            conn,
            plain_codes,
            as_of,
            ah_pairs=ah_pairs,
            overseas_peers=overseas_peers,
            a_prices=a_prices_map,
            expected_prev_dates=expected_prev_dates,
            trading_dates_by_code=trading_dates_by_code,
        )
    else:
        futu_ctx = {
            "has_data": False,
            "stocks": {},
            "cross_market": {"fx": {}, "overseas_peers": []},
        }
    is_v3 = bool(futu_ctx.get("has_data"))
    stale_warnings: list[str] = []

    portfolio_risk = _compute_portfolio_risk(conn, plain_codes, code_names, as_of, ref_dates=ref_dates)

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

    if is_v3:
        title_line = "# 生产级盘后投研数据底稿 v3（同花顺扶摇主源 + 富途 OpenAPI 增量补充）"
        source_line = (
            "- **数据源与口径**：A 股行情/复权/财报/公告/估值倍数仍 100% 以同花顺扶摇为准；"
            "富途仅补充原生总股本/流通股本/换手率、主力资金流、筹码分布、分析师一致预期、港股 A+H 与南向资金、海外同行及汇率；"
            "富途 A 股股息字段已禁用，绝不覆盖扶摇（原始 `null` 显示为 `—`，绝不补零）"
        )
        missing_line = (
            "- **明确未提供项**：扣非归母净利润绝对额（已提供官方扣非加权ROE对照）、"
            "限售股解禁日历（已提供原生流通股本占比提示）、"
            "北向个股日频资金流（交易所自 2024 年停止日频披露）均暂未提供；"
            "宏观政策、产业现货价及解禁明细请由强模型联网核验补充。"
        )
    else:
        title_line = "# 生产级盘后投研数据底稿 v2（同花顺扶摇单一权威源）"
        source_line = "- **数据源与口径**：100% 同花顺扶摇官方 API（个股日线统一 `forward` 前复权；原始 `null` 显示为 `—`，绝不补零；已剔除所有历史爬虫与泛市场噪音新闻）"
        missing_line = "- **明确未提供项**：主力资金流、扣非归母净利润绝对额（已提供官方扣非加权ROE对照）、限售股解禁日历（已提供原生流通市值与估算流通占比）均暂未由扶摇外部 API 提供；宏观政策、产业现货价及解禁明细请由强模型联网核验补充。"

    delta_insert_idx = 0
    md: list[str] = [
        title_line,
        "",
        f"- **数据交易日**：`{as_of}`",
        f"- **生成时间**：`{generated_at}`",
        source_line,
        f"- **质量门禁**：`PASSED`（覆盖 {len(plain_codes)} 只个股 + {len(bench_stats)} 个宽基基准）",
        missing_line,
        "",
    ]
    delta_insert_idx = len(md)
    md.extend([
        "## 一、市场宽基基准对照",
        "",
        "| 指数 | 代码 | 最新收盘 | 当日涨跌 | 5日涨跌 | 20日涨跌 | 60日涨跌 |",
        "|---|---|---:|---:|---:|---:|---:|",
    ])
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

    if is_v3:
        cross = futu_ctx.get("cross_market") or {}
        fx_info = cross.get("fx") or {}
        peers = cross.get("overseas_peers") or []
        if fx_info or peers:
            md.append("")
            md.append("### 跨市场海外映射与汇率快照（富途原生）")
            md.append("注：美股与汇率在晚间同步时可能处于盘中/连续报价，数据为拉取时点快照。")
            if fx_info:
                fx_parts = []
                for k, v in fx_info.items():
                    if v.get("last_price") is None:
                        continue
                    stale_tag = "(滞后)" if v.get("is_fresh") is False else ""
                    if v.get("is_fresh") is False:
                        stale_warnings.append(f"汇率 {v['symbol']} 滞后（数据日 {v['trade_date']}，期望 {as_of}）")
                    fx_parts.append(f"`{v['symbol']}` **{v['last_price']:.5f}**（`{v['trade_date']}`{stale_tag}）")
                if fx_parts:
                    md.append(f"- **参考汇率**：{'｜'.join(fx_parts)}")
            if peers:
                md.append("")
                md.append(
                    "| 标的 | 代码 | 映射角色 | 报价日期 | 最新价 | 当日涨跌 | 5日涨跌 | 20日涨跌 | 60日涨跌 | PE-TTM | 分析师均值目标价(空间) | 覆盖人数 |"
                )
                md.append("|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|")
                for p in peers:
                    p_date_str = str(p.get("trade_date") or "—")
                    if p.get("is_fresh") is False:
                        p_date_str = f"{p_date_str}(滞后)"
                        stale_warnings.append(f"海外同行 {p['name']}({p['symbol']}) 报价滞后（数据日 {p.get('trade_date')}，期望 {as_of}）")
                    cons = p.get("consensus") or {}
                    if cons.get("average_target") is not None:
                        tp_str = f"{cons['average_target']:.2f} ({_fmt_signed(cons.get('upside_pct'))})"
                    else:
                        tp_str = "—"
                    cov_str = (
                        str(cons["num_of_target_analysts"])
                        if cons.get("num_of_target_analysts") is not None
                        else (str(cons["total"]) if cons.get("total") is not None else "—")
                    )
                    md.append(
                        f"| {p['name']} | `{p['symbol']}` | {p.get('role') or '—'} | {p_date_str} | "
                        f"{_fmt_num(p.get('last_price'))} | {_fmt_signed(p.get('pct_1d'))} | "
                        f"{_fmt_signed(p.get('pct_5d'))} | {_fmt_signed(p.get('pct_20d'))} | "
                        f"{_fmt_signed(p.get('pct_60d'))} | {_fmt_num(p.get('pe_ttm_ratio'))} | "
                        f"{tp_str} | {cov_str} |"
                    )

    md.append("")
    md.append("## 二、监控池组合风险与相关性矩阵")
    md.append("")
    vol_header = "| 标的 | 代码 | 近20日日波动率 | 近60日日波动率 |"
    md.append(vol_header)
    md.append("|---|---|---:|---:|")
    for c in plain_codes:
        v_info = portfolio_risk["volatility"].get(c, {})
        md.append(
            f"| {code_names.get(c, c)} | `{c}` | "
            f"{_fmt_num(v_info.get('vol_20d_pct'), suffix='%')} | "
            f"{_fmt_num(v_info.get('vol_60d_pct'), suffix='%')} |"
        )
    if len(plain_codes) >= 2:
        md.append("")
        md.append("**两两皮尔逊相关系数矩阵（近20日 / 近60日，对齐交易日样本 ≥ 10）**")
        md.append("")
        col_names = [f"{code_names.get(c, c)}({c})" for c in plain_codes]
        md.append("| 标的 | " + " | ".join(col_names) + " |")
        md.append("|---|" + "|".join("---:" for _ in plain_codes) + "|")
        for c1 in plain_codes:
            cells = []
            for c2 in plain_codes:
                r20 = portfolio_risk["corr_20d"][c1][c2]
                r60 = portfolio_risk["corr_60d"][c1][c2]
                cells.append(f"{_fmt_num(r20)} / {_fmt_num(r60)}")
            md.append(f"| {code_names.get(c1, c1)}({c1}) | " + " | ".join(cells) + " |")
        for pair in portfolio_risk["high_corr_pairs"]:
            md.append("")
            md.append(
                f"**高相关警告**：{pair['name_a']} 与 {pair['name_b']} 近20日相关系数 "
                f"**{pair['corr_20d']:.2f}**，实质同源风险敞口，仓位应合并管理。"
            )
    md.append("")
    md.append("## 三、个股权威事实档案")
    md.append("")

    payload_stocks: list[dict] = []
    daily_delta_items: list[dict] = []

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
        latest_q = dict(quotes[-1])
        latest_q_date = latest_q["trade_date"]
        latest_close = latest_q["close"]
        closes = [q["close"] for q in quotes if q["close"] is not None]
        stock_close_by_date = {q["trade_date"]: q["close"] for q in quotes if q["close"] is not None}
        quote_by_date = {q["trade_date"]: q for q in quotes}

        # 严格对齐真实上一交易日重算日涨幅/振幅/成交额变动（绝不把缺日后的两日涨幅冒充单日涨幅）
        prev_q_aligned = None
        if expected_prev_td is not None:
            prev_q_aligned = quote_by_date.get(expected_prev_td)
            if prev_q_aligned and _is_finite_pos(prev_q_aligned["close"]) and _is_finite_pos(latest_close):
                pc = prev_q_aligned["close"]
                latest_q["pct_change"] = round((latest_close - pc) / pc * 100.0, 2)
                latest_q["amplitude"] = (
                    round((latest_q["high"] - latest_q["low"]) / pc * 100.0, 2)
                    if (latest_q["high"] is not None and latest_q["low"] is not None)
                    else None
                )
            else:
                latest_q["pct_change"] = None
                latest_q["amplitude"] = None
        elif len(quotes) >= 2:
            prev_q_aligned = quotes[-2]
            pc = prev_q_aligned["close"]
            if _is_finite_pos(pc) and _is_finite_pos(latest_close):
                latest_q["pct_change"] = round((latest_close - pc) / pc * 100.0, 2)
                latest_q["amplitude"] = (
                    round((latest_q["high"] - latest_q["low"]) / pc * 100.0, 2)
                    if (latest_q["high"] is not None and latest_q["low"] is not None)
                    else None
                )

        # 收益窗口优先按主宽基交易日历对齐；若宽基历史不足则回退个股自身窗口
        def _aligned_stock_ret(lag: int) -> float | None:
            ref_bench = hs300 if (hs300 and (hs300.get("ret_dates") or {}).get(str(lag))) else None
            if ref_bench is None:
                for b_st in bench_stats.values():
                    if b_st.get("trade_date") == latest_q_date and (b_st.get("ret_dates") or {}).get(str(lag)):
                        ref_bench = b_st
                        break
            if ref_bench and ref_bench.get("trade_date") == latest_q_date:
                start_d, end_d = ref_bench["ret_dates"][str(lag)]
                s_start = stock_close_by_date.get(start_d)
                s_end = stock_close_by_date.get(end_d)
                if s_start is None or s_end is None or s_start <= 0 or s_end <= 0:
                    return None
                return (s_end / s_start - 1.0) * 100.0
            return _calc_return(closes, lag)

        r5 = _aligned_stock_ret(5)
        r20 = _aligned_stock_ret(20)
        r60 = _aligned_stock_ret(60)
        r120 = _aligned_stock_ret(120)
        r250 = _aligned_stock_ret(250)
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
                "SELECT trade_date, close, pe_ttm, pe_mrq, pb_mrq, ps_ttm, pcf_ttm, float_market_cap "
                "FROM fuyao_valuation_snapshot WHERE code=? AND trade_date <= ? "
                "ORDER BY trade_date DESC LIMIT 1",
                (code, as_of),
            ).fetchone()
        )

        # 全部已同步财报（硬过滤 report_date 与非空 disclosure_date <= as_of，杜绝前视泄漏）
        fins_all = [
            dict(r)
            for r in conn.execute(
                """
                SELECT report_date, disclosure_date, fiscal_year, fiscal_period,
                       operating_income, rd_expenses, net_profit, parent_net_profit, basic_eps,
                       cash, accounts_receivable, act_cash_flow_net, capex_cash,
                       dividends_paid_cash,
                       roe_weighted, roe_deduct_weighted, gross_margin, net_margin, debt_ratio,
                       revenue_yoy, net_profit_yoy, current_ratio
                FROM fuyao_financial_statement
                WHERE code=? AND report_date <= ? AND disclosure_date IS NOT NULL AND disclosure_date <= ?
                ORDER BY report_date DESC
                """,
                (code, as_of, as_of),
            ).fetchall()
        ]
        fins_by_date = {f["report_date"]: f for f in fins_all}

        # 滚动 4 季归母净利润 & 流通市值派生指标
        float_mcap = val.get("float_market_cap")
        amt_yuan = latest_q["amount_yuan"]
        turnover_est_pct = (
            (amt_yuan / float_mcap * 100.0)
            if (amt_yuan is not None and amt_yuan > 0 and float_mcap is not None and float_mcap > 0)
            else None
        )
        ttm_parent_np: float | None = None
        if fins_all:
            latest_f = fins_all[0]
            lrd = latest_f["report_date"]
            if lrd.endswith("-12-31"):
                ttm_parent_np = latest_f["parent_net_profit"]
            elif len(lrd) == 10:
                yr_l = int(lrd[:4])
                mmdd = lrd[5:]
                p_curr = latest_f["parent_net_profit"]
                y_prev = (fins_by_date.get(f"{yr_l - 1}-12-31") or {}).get("parent_net_profit")
                p_prev = (fins_by_date.get(f"{yr_l - 1}-{mmdd}") or {}).get("parent_net_profit")
                if p_curr is not None and y_prev is not None and p_prev is not None:
                    ttm_parent_np = p_curr + y_prev - p_prev

        implied_total_mcap_a = (
            (ttm_parent_np * val["pe_ttm"])
            if (ttm_parent_np is not None and ttm_parent_np > 0 and val.get("pe_ttm") is not None and val["pe_ttm"] > 0)
            else None
        )
        implied_float_ratio_pct = (
            (float_mcap / implied_total_mcap_a * 100.0)
            if (float_mcap is not None and implied_total_mcap_a is not None and implied_total_mcap_a > 0)
            else None
        )
        val["turnover_est_pct"] = round(turnover_est_pct, 4) if turnover_est_pct is not None else None
        val["implied_total_mcap_a"] = implied_total_mcap_a
        val["implied_float_ratio_pct"] = (
            round(implied_float_ratio_pct, 2) if implied_float_ratio_pct is not None else None
        )

        # 财报派生字段（少数股东损益、归母占比、合并净现比、自由现金流、上年亏损纠偏、比较期披露日标注）
        as_of_date = _normalize_date(as_of)
        for f in fins_all:
            if not f["report_date"].endswith(("-06-30", "-12-31")):
                f["roe_deduct_weighted"] = None
            np_v = f.get("net_profit")
            pnp_v = f.get("parent_net_profit")
            ocf_v = f.get("act_cash_flow_net")
            capex_v = f.get("capex_cash")

            f["minority_net_profit"] = (
                (np_v - pnp_v) if (np_v is not None and pnp_v is not None) else None
            )
            f["parent_net_profit_ratio_pct"] = (
                round(pnp_v / np_v * 100.0, 2)
                if (pnp_v is not None and np_v is not None and np_v > 0)
                else None
            )
            f["ocf_to_merged_np"] = (
                round(ocf_v / np_v, 4)
                if (ocf_v is not None and np_v is not None and np_v > 0)
                else None
            )
            f["fcf_balance"] = (
                (ocf_v - capex_v) if (ocf_v is not None and capex_v is not None) else None
            )

            rd = f["report_date"]
            prev_y = fins_by_date.get(f"{int(rd[:4]) - 1}{rd[4:]}") if len(rd) == 10 else None
            if prev_y and prev_y.get("parent_net_profit") is not None and prev_y["parent_net_profit"] <= 0:
                if pnp_v is not None and pnp_v > 0:
                    f["net_profit_yoy_display"] = "扭亏为盈"
                elif pnp_v is not None:
                    f["net_profit_yoy_display"] = "上年亏损/不适用"
                else:
                    f["net_profit_yoy_display"] = "—"
            else:
                f["net_profit_yoy_display"] = _fmt_signed(f.get("net_profit_yoy"))

            disc = f.get("disclosure_date")
            if disc:
                days_diff = (_normalize_date(disc) - _normalize_date(rd)).days
                if days_diff > 180:
                    if basic.get("list_date") and rd < basic["list_date"]:
                        f["disclosure_date_kind"] = "pre_ipo"
                        f["disclosure_date_display"] = f"招股期({disc})"
                    else:
                        f["disclosure_date_kind"] = "comparative"
                        f["disclosure_date_display"] = f"比较期({disc})"
                else:
                    f["disclosure_date_kind"] = "original"
                    f["disclosure_date_display"] = disc
            else:
                f["disclosure_date_kind"] = None
                f["disclosure_date_display"] = "—"

        fins_md = fins_all[:6]
        quarterly_financials, attribution_alert = _compute_quarterly_financials(fins_all)

        # 全部历史现金除息分红（用于 TTM + 近 3 年度汇总 + 上一财年分红率）
        all_pos_divs = conn.execute(
            """
            SELECT ex_date, dividend_per_share, per_share_bonus
            FROM fuyao_corporate_action
            WHERE code=? AND ex_date <= ? AND dividend_per_share IS NOT NULL AND dividend_per_share > 0
            ORDER BY ex_date DESC
            """,
            (code, as_of),
        ).fetchall()
        div_start_iso = (as_of_date - timedelta(days=365)).isoformat()
        pos_divs = [r for r in all_pos_divs if r["ex_date"] > div_start_iso]
        ttm_dps = round(sum(float(r["dividend_per_share"]) for r in pos_divs), 4) if pos_divs else None
        ttm_div_yield = (
            (ttm_dps / latest_close * 100.0)
            if (ttm_dps is not None and latest_close is not None and latest_close > 0)
            else None
        )
        latest_div = dict(pos_divs[0]) if pos_divs else None

        by_year: dict[str, list[float]] = {}
        for r in all_pos_divs:
            yr_str = r["ex_date"][:4]
            by_year.setdefault(yr_str, []).append(float(r["dividend_per_share"]))
        annual_history = [
            {
                "year": yr_str,
                "total_dps": round(sum(vals), 4),
                "count": len(vals),
                "partial": yr_str == as_of[:4],
            }
            for yr_str, vals in sorted(by_year.items(), key=lambda kv: kv[0], reverse=True)[:3]
        ]

        last_fiscal_year_payout: dict | None = None
        for f in fins_all:
            if f["report_date"].endswith("-12-31") and f.get("basic_eps") is not None and f["basic_eps"] > 0:
                fy = int(f["report_date"][:4])
                fy_start = f"{fy}-07-01"
                fy_end = f"{fy + 1}-06-30"
                fy_dps = sum(
                    float(r["dividend_per_share"])
                    for r in all_pos_divs
                    if fy_start <= r["ex_date"] <= fy_end
                )
                if fy_dps > 0:
                    last_fiscal_year_payout = {
                        "fiscal_year": fy,
                        "dps": round(fy_dps, 4),
                        "basic_eps": f["basic_eps"],
                        "payout_ratio_pct": round(fy_dps / f["basic_eps"] * 100.0, 2),
                    }
                break

        # 最多 6 条公告（硬过滤 notice_date <= as_of）：优先最近 3 条有结构化解读 + 最近 3 条最新公告
        interp_notices = conn.execute(
            """
            SELECT seq, title, notice_date, notice_type, report_period, interpretation_text, pc_url
            FROM fuyao_notice
            WHERE code=? AND notice_date IS NOT NULL AND notice_date <= ? AND interpretation_text IS NOT NULL
            ORDER BY notice_date DESC, seq DESC
            LIMIT 3
            """,
            (code, as_of),
        ).fetchall()
        recent_notices = conn.execute(
            """
            SELECT seq, title, notice_date, notice_type, report_period, interpretation_text, pc_url
            FROM fuyao_notice
            WHERE code=? AND notice_date IS NOT NULL AND notice_date <= ?
            ORDER BY notice_date DESC, seq DESC
            LIMIT 6
            """,
            (code, as_of),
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
                WHERE code=? AND publish_time IS NOT NULL AND substr(publish_time, 1, 10) <= ?
                ORDER BY publish_time DESC, url DESC
                LIMIT 5
                """,
                (code, as_of),
            ).fetchall()
        ]

        is_suspended = bool(((gate_report.get("per_stock") or {}).get(code) or {}).get("suspended"))
        md.append(f"### {basic['name']}（`{basic['thscode']}`）")
        if is_suspended:
            md.append(f"> ⚠️ 【停牌提示】该标的今日停牌，沿用最近成交日 `{latest_q['trade_date']}` 收盘价，模拟盘自动禁买禁卖。")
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
                f"相对沪深300：5日 {_fmt_signed(_aligned_excess(stock_close_by_date, latest_q_date, hs300, 5))} / "
                f"20日 {_fmt_signed(_aligned_excess(stock_close_by_date, latest_q_date, hs300, 20))} / "
                f"60日 {_fmt_signed(_aligned_excess(stock_close_by_date, latest_q_date, hs300, 60))}"
            )
        if ind_stats:
            rel_parts.append(
                f"相对{ind_stats['name']}指数：5日 {_fmt_signed(_aligned_excess(stock_close_by_date, latest_q_date, ind_stats, 5))} / "
                f"20日 {_fmt_signed(_aligned_excess(stock_close_by_date, latest_q_date, ind_stats, 20))} / "
                f"60日 {_fmt_signed(_aligned_excess(stock_close_by_date, latest_q_date, ind_stats, 60))}"
            )
        if rel_parts:
            md.append(f"- **相对基准超额**：{'；'.join(rel_parts)}")

        stock_futu = (futu_ctx.get("stocks") or {}).get(code) if is_v3 else None
        fu_snap = (stock_futu or {}).get("snapshot") if stock_futu else None
        fu_cf = (stock_futu or {}).get("capital_flow") if stock_futu else None
        fu_chip = (stock_futu or {}).get("chip") if stock_futu else None
        fu_cons = (stock_futu or {}).get("consensus") if stock_futu else None
        fu_ah = (stock_futu or {}).get("ah_pair") if stock_futu else None

        # A+H 联合 PE-TTM（使用扶摇 ttm_parent_np 计算，避免跨模块循环耦合）
        if fu_ah and fu_ah.get("ah_total_mcap_cny") is not None and ttm_parent_np is not None and ttm_parent_np > 0:
            fu_ah["ah_pe_ttm"] = round(fu_ah["ah_total_mcap_cny"] / ttm_parent_np, 2)

        cap_parts = []
        used_float_ratio: float | None = None
        if fu_snap and (fu_snap.get("issued_shares") or fu_snap.get("outstanding_shares") or fu_snap.get("circular_market_val") or fu_snap.get("total_market_val") or fu_snap.get("turnover_rate")):
            if fu_snap.get("circular_market_val") is not None:
                cap_parts.append(f"流通市值 **{_fmt_yi(fu_snap['circular_market_val'])}**（富途原生）")
            elif float_mcap is not None:
                cap_parts.append(f"流通市值 **{_fmt_yi(float_mcap)}**")
            if fu_snap.get("total_market_val") is not None:
                cap_parts.append(f"总市值 **{_fmt_yi(fu_snap['total_market_val'])}**（富途原生）")
            if fu_snap.get("turnover_rate") is not None:
                cap_parts.append(f"日换手率 **{fu_snap['turnover_rate']:.2f}%**（富途原生）")
            elif turnover_est_pct is not None:
                cap_parts.append(f"推算日换手率 **{turnover_est_pct:.2f}%**")
            if fu_snap.get("float_ratio_pct") is not None:
                used_float_ratio = fu_snap["float_ratio_pct"]
                cap_parts.append(f"流通股本占比 **{used_float_ratio:.2f}%**（富途原生）")
            elif implied_total_mcap_a is not None:
                used_float_ratio = implied_float_ratio_pct
                cap_parts.append(
                    f"估算A股口径总市值 {_fmt_yi(implied_total_mcap_a)}"
                    + (
                        f"/流通占比 **{implied_float_ratio_pct:.2f}%**"
                        if implied_float_ratio_pct is not None
                        else ""
                    )
                    + "（基于PE-TTM×滚动归母估算，A+H股需区分港股）"
                )
        else:
            if float_mcap is not None:
                cap_parts.append(f"流通市值 **{_fmt_yi(float_mcap)}**")
            if turnover_est_pct is not None:
                cap_parts.append(f"推算日换手率 **{turnover_est_pct:.2f}%**")
            if implied_total_mcap_a is not None:
                used_float_ratio = implied_float_ratio_pct
                cap_parts.append(
                    f"估算A股口径总市值 {_fmt_yi(implied_total_mcap_a)}"
                    + (
                        f"/流通占比 **{implied_float_ratio_pct:.2f}%**"
                        if implied_float_ratio_pct is not None
                        else ""
                    )
                    + "（基于PE-TTM×滚动归母估算，A+H股需区分港股）"
                )
        cap_suffix = ("｜" + "｜".join(cap_parts)) if cap_parts else ""
        low_float_note = (
            "｜**低流通盘提示**：流通占比偏低，请核查限售股解禁日历"
            if (used_float_ratio is not None and used_float_ratio < 20.0)
            else ""
        )
        ah_cap_note = (
            "｜A+H 差异请以下方 A+H 联合口径为准"
            if (fu_ah and fu_ah.get("ah_total_mcap_cny") is not None)
            else ""
        )
        snap_stale_note = ""
        if fu_snap and fu_snap.get("is_fresh") is False:
            snap_stale_note = f"｜（富途快照缓存滞后，数据日 {fu_snap.get('trade_date')}）"
            stale_warnings.append(f"{code}({basic['name']}): 富途快照滞后（数据日 {fu_snap.get('trade_date')}，期望 {as_of}）")
        md.append(
            f"- **权威估值快照（`{val['trade_date']}`）**："
            f"PE-TTM **{_fmt_num(val['pe_ttm'])}**｜PE-MRQ {_fmt_num(val['pe_mrq'])}｜"
            f"PB-MRQ **{_fmt_num(val['pb_mrq'])}**｜PS-TTM {_fmt_num(val['ps_ttm'])}｜PCF-TTM {_fmt_num(val['pcf_ttm'])}"
            f"{cap_suffix}{low_float_note}{ah_cap_note}{snap_stale_note}"
        )

        if fu_ah:
            hk_snap = fu_ah.get("hk_snapshot") or {}
            ah_parts = []
            ah_stale = fu_ah.get("is_fresh") is False
            if ah_stale:
                reasons = "、".join(fu_ah.get("stale_reasons") or ["数据滞后"])
                ah_parts.append(f"**数据滞后，已暂停计算 A/H 溢价与联合估值**（{reasons}）")
                stale_warnings.append(f"{code}({basic['name']}): A+H 跨市场对照滞后（{reasons}）")
            if hk_snap.get("last_price") is not None:
                hk_dt = f"`{hk_snap['trade_date']}`" if hk_snap.get("trade_date") else ""
                hk_px_str = f"`{fu_ah['hk_symbol']}` **{hk_snap['last_price']:.2f} HKD**{(' ' + hk_dt) if hk_dt else ''}"
                if not ah_stale and fu_ah.get("hk_price_cny") is not None and fu_ah.get("fx_hkdcnh") is not None:
                    hk_px_str += f"（折合 **{fu_ah['hk_price_cny']:.2f} CNY**，汇率 {fu_ah['fx_hkdcnh']:.5f}）"
                ah_parts.append(hk_px_str)
            if not ah_stale and fu_ah.get("ah_premium_pct") is not None:
                ah_parts.append(f"A/H 溢价率 **{fu_ah['ah_premium_pct']:+.2f}%**")
            if not ah_stale and fu_ah.get("ah_total_mcap_cny") is not None:
                ah_mcap_str = f"A+H 联合总市值 **{_fmt_yi(fu_ah['ah_total_mcap_cny'])} CNY**"
                if fu_ah.get("ah_pe_ttm") is not None:
                    ah_mcap_str += f" / 联合 PE-TTM **{fu_ah['ah_pe_ttm']:.2f}**"
                ah_parts.append(ah_mcap_str)
            sc = fu_ah.get("stock_connect")
            if sc:
                sc_seg = []
                for lbl, k_amt, k_rk in (("日", "day_amount", "day_rank"), ("周", "week_amount", "week_rank"), ("月", "month_amount", "month_rank"), ("季", "quarter_amount", "quarter_rank")):
                    if sc.get(k_amt) is not None:
                        rk_s = f"(第{sc[k_rk]}名)" if sc.get(k_rk) is not None else ""
                        sc_seg.append(f"{lbl}{_fmt_money(sc[k_amt])}{rk_s}")
                if sc_seg:
                    ah_parts.append(
                        f"南向净流入：{' / '.join(sc_seg)}（富途通道统计，非当日十大活跃榜，可能滞后1交易日）"
                    )
            hk_cons = fu_ah.get("hk_consensus")
            if hk_cons and hk_cons.get("average_target") is not None:
                hk_cov = hk_cons.get("num_of_target_analysts") or hk_cons.get("total")
                ah_parts.append(
                    f"港股一致目标价 **{hk_cons['average_target']:.2f} HKD**"
                    f"（区间 {_fmt_num(hk_cons.get('lowest_target'))}–{_fmt_num(hk_cons.get('highest_target'))}，"
                    f"{hk_cov if hk_cov is not None else '—'}人）"
                )
            if ah_parts:
                md.append(f"- **A+H 双市场与南向资金对照（富途原生）**：{'｜'.join(ah_parts)}")

        if fu_cf or fu_chip:
            fc_parts = []
            if fu_cf and fu_cf.get("day_1"):
                d1 = fu_cf["day_1"]
                cf_stale = ""
                if fu_cf.get("is_fresh") is False:
                    cf_stale = f"（缓存滞后，数据日 {d1['trade_date']}）"
                    stale_warnings.append(f"{code}({basic['name']}): 富途资金流滞后（数据日 {d1['trade_date']}，期望 {as_of}）")
                deal_pct = (
                    f"（主力成交占比 {d1['main_deal_ratio'] * 100.0:.2f}%）"
                    if d1.get("main_deal_ratio") is not None
                    else ""
                )
                fc_parts.append(
                    f"主力净流入(`{d1['trade_date']}`){cf_stale}：1日 **{_fmt_money(d1.get('main_in_flow'))}**{deal_pct} / "
                    f"{fu_cf['days_5']}日 {_fmt_money(fu_cf.get('sum_5d_main_in_flow'))} / "
                    f"{fu_cf['days_20']}日 {_fmt_money(fu_cf.get('sum_20d_main_in_flow'))}"
                )
                fc_parts.append(
                    f"分档(当日)：特大{_fmt_money(d1.get('super_in_flow'))} / "
                    f"大单{_fmt_money(d1.get('big_in_flow'))} / "
                    f"中单{_fmt_money(d1.get('mid_in_flow'))} / "
                    f"小单{_fmt_money(d1.get('sml_in_flow'))}"
                )
            if fu_chip:
                chip_stale = ""
                if fu_chip.get("is_fresh") is False:
                    chip_stale = f"（缓存滞后，数据日 {fu_chip['trade_date']}）"
                    stale_warnings.append(f"{code}({basic['name']}): 富途筹码分布滞后（数据日 {fu_chip['trade_date']}，期望 {as_of}）")
                chip_segs = [
                    f"均价 {_fmt_num(fu_chip.get('avg_cost'))}",
                    f"获利盘均价 {_fmt_num(fu_chip.get('low_avg_cost'))}/套牢盘均价 {_fmt_num(fu_chip.get('high_avg_cost'))}",
                    f"获利比例 **{_fmt_num(fu_chip.get('profit_ratio'), suffix='%')}**",
                ]
                if fu_chip.get("seventy_begin") is not None and fu_chip.get("seventy_end") is not None:
                    chip_segs.append(f"70%区间 [{fu_chip['seventy_begin']:.2f}, {fu_chip['seventy_end']:.2f}]")
                if fu_chip.get("ninety_begin") is not None and fu_chip.get("ninety_end") is not None:
                    chip_segs.append(f"90%区间 [{fu_chip['ninety_begin']:.2f}, {fu_chip['ninety_end']:.2f}]")
                if fu_chip.get("interval_overlap") is not None:
                    chip_segs.append(f"重合度 {fu_chip['interval_overlap']:.2f}%")
                fc_parts.append(f"筹码分布(`{fu_chip['trade_date']}`){chip_stale}：{' / '.join(chip_segs)}")
            md.append(f"- **资金流与筹码分布（富途原生）**：{'｜'.join(fc_parts)}")

        if fu_cons:
            cons_parts = []
            if fu_cons.get("rating") is not None:
                cons_parts.append(f"综合评级 **{fu_cons['rating']}/5**")
            if fu_cons.get("total") is not None:
                dist = []
                for lbl, k in (("强买", "strong_buy"), ("买入", "buy"), ("持有", "hold"), ("跑输", "underperform"), ("卖出", "sell")):
                    if fu_cons.get(k) is not None and fu_cons[k] > 0:
                        dist.append(f"{lbl}{fu_cons[k]:.0f}%")
                dist_s = f"（{'/'.join(dist)}）" if dist else ""
                cons_parts.append(f"评级覆盖 {fu_cons['total']}家{dist_s}")
            if fu_cons.get("average_target") is not None:
                cons_parts.append(
                    f"目标价均值 **{fu_cons['average_target']:.2f}**"
                    f"（隐含空间 **{_fmt_signed(fu_cons.get('upside_pct'))}**，"
                    f"区间 {_fmt_num(fu_cons.get('lowest_target'))}–{_fmt_num(fu_cons.get('highest_target'))}，"
                    f"{fu_cons['num_of_target_analysts'] if fu_cons.get('num_of_target_analysts') is not None else '—'}人）"
                )
            if fu_cons.get("update_time_str"):
                cons_parts.append(f"更新 `{fu_cons['update_time_str']}`")
            if cons_parts:
                md.append(f"- **卖方分析师一致预期（富途原生）**：{'｜'.join(cons_parts)}")

        div_lines = []
        if ttm_dps is not None:
            latest_div_str = (
                f"最近 {latest_div['ex_date']} 每股 {latest_div['dividend_per_share']:.3f}元"
                if latest_div
                else "—"
            )
            div_lines.append(
                f"每股现金分红 **{ttm_dps:.3f}元**｜隐含股息率 **{_fmt_num(ttm_div_yield, suffix='%')}**"
                f"（{len(pos_divs)}次除息，{latest_div_str}）"
            )
        else:
            div_lines.append("近12个月无现金除息分红记录")
        if annual_history:
            hist_str = "｜".join(
                f"{h['year']}年" + (f"(截至{as_of})" if h["partial"] else "") + f": {h['total_dps']:.3f}元({h['count']}次)"
                for h in annual_history
            )
            div_lines.append(f"历年除息：{hist_str}")
        if last_fiscal_year_payout:
            p = last_fiscal_year_payout
            div_lines.append(
                f"上一财年({p['fiscal_year']})估算分红率 **{p['payout_ratio_pct']:.1f}%**"
                "（口径提醒：近12个月除息口径通常未含本财年尚未公告的年度分红）"
            )
        md.append(f"- **股息与分红（近12个月除息口径）**：{'；'.join(div_lines)}")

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
            "| 报告期 | 真实披露日 | 营收(同比) | 合并净利 | 归母净利(同比) | 归母占比 | 毛利率 | ROE | 扣非ROE | 研发费用 | 经营现金流 | 合并净现比 | 资本开支 | 自由现金流 | 分红及付息支付 | 货币资金 | 应收账款 | 负债率 |"
        )
        md.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for f in fins_md:
            rev_str = f"{_fmt_yi(f['operating_income'])} ({_fmt_signed(f['revenue_yoy'])})"
            np_str = f"{_fmt_yi(f['parent_net_profit'])} ({f['net_profit_yoy_display']})"
            md.append(
                f"| {f['report_date']} | {f['disclosure_date_display']} | {rev_str} | "
                f"{_fmt_yi(f['net_profit'])} | {np_str} | "
                f"{_fmt_num(f['parent_net_profit_ratio_pct'], suffix='%')} | "
                f"{_fmt_num(f['gross_margin'], suffix='%')} | {_fmt_num(f['roe_weighted'], suffix='%')} | "
                f"{_fmt_num(f['roe_deduct_weighted'], suffix='%')} | "
                f"{_fmt_yi(f['rd_expenses'])} | {_fmt_yi(f['act_cash_flow_net'])} | "
                f"{_fmt_num(f['ocf_to_merged_np'], suffix='x')} | {_fmt_yi(f['capex_cash'])} | "
                f"{_fmt_yi(f['fcf_balance'])} | {_fmt_yi(f['dividends_paid_cash'])} | "
                f"{_fmt_yi(f['cash'])} | {_fmt_yi(f['accounts_receivable'])} | "
                f"{_fmt_num(f['debt_ratio'], suffix='%')} |"
            )
        md.append("")
        md.append(
            "注：标注为“比较期/招股期”的日期系后续定期报告比较列时间，非原首次披露日；"
            "“分红及付息支付”为现金流量表“分配股利、利润或偿付利息支付的现金”，计算股息率请以上方每股现金除息为准；"
            "自由现金流 = 经营现金流净额 − 购建长期资产付现；"
            "扣非ROE仅在半年报(06-30)/年报(12-31)披露，扶摇在Q1/Q3静默沿用上期值，本底稿已拦截置为—。"
        )

        if quarterly_financials:
            md.append("")
            md.append("**单季度财务拆分表（近 4 个可算单季，确定性相减）**")
            md.append("")
            md.append(
                "| 单季 | 营收(环比) | 合并净利(环比) | 归母净利(环比) | 少数股东损益 | 归母占比 | 经营现金流 | 资本开支 | 自由现金流 |"
            )
            md.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
            for q in quarterly_financials:
                md.append(
                    f"| {q['label']} | {_fmt_yi(q['operating_income'])} ({_fmt_signed(q['rev_qoq_pct'])}) | "
                    f"{_fmt_yi(q['net_profit'])} ({_fmt_signed(q['merged_np_qoq_pct'])}) | "
                    f"{_fmt_yi(q['parent_net_profit'])} ({_fmt_signed(q['parent_np_qoq_pct'])}) | "
                    f"{_fmt_yi(q['minority_net_profit'])} | "
                    f"{_fmt_num(q['parent_ratio_pct'], suffix='%')} | "
                    f"{_fmt_yi(q['act_cash_flow_net'])} | {_fmt_yi(q['capex_cash'])} | "
                    f"{_fmt_yi(q['fcf_balance'])} |"
                )
            if attribution_alert:
                md.append("")
                md.append(attribution_alert)

        md.append("")
        md.append("**近期官方公告与结构化解读（最多 6 条，优先含解读公告）**")
        if notices:
            for n in notices:
                tag = f" / `{n['notice_type']}`" if n.get("notice_type") else ""
                md.append(f"- [{n['notice_date'] or '—'}{tag}] **{n['title']}**")
                if n.get("interpretation_text"):
                    md.append(
                        f"  - 上游官方摘要（历史时点，价格与估值以当日快照及一手报价为准）：{n['interpretation_text']}"
                    )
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

        vol_info = portfolio_risk["volatility"].get(code, {})
        stock_payload = {
            "basic": basic,
            "suspended": is_suspended,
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
                "vol_20d_pct": vol_info.get("vol_20d_pct"),
                "vol_60d_pct": vol_info.get("vol_60d_pct"),
            },
            "dividends": {
                "ttm_cash_dividend_per_share": ttm_dps,
                "ttm_dividend_yield_pct": ttm_div_yield,
                "ex_count_12m": len(pos_divs),
                "latest": latest_div,
                "annual_history": annual_history,
                "last_fiscal_year_payout": last_fiscal_year_payout,
            },
            "signals": {
                "hot_rank": hot_signal,
                "anomaly": anomaly_signal,
                "dragon_tiger": lhb_rows,
            },
            "industry_benchmark": ind_stats,
            "valuation": val,
            "financials": fins_all,
            "quarterly_financials": quarterly_financials,
            "notices": notices,
            "news": news_items,
        }
        if is_v3:
            stock_payload["futu_enrichment"] = stock_futu
            prev_td = prev_q_aligned["trade_date"] if prev_q_aligned else (expected_prev_td or None)
            prev_amt = prev_q_aligned["amount_yuan"] if prev_q_aligned else None
            curr_amt = latest_q["amount_yuan"]
            amt_chg_pct = (
                round((curr_amt / prev_amt - 1.0) * 100.0, 2)
                if (curr_amt is not None and curr_amt > 0 and prev_amt is not None and prev_amt > 0)
                else None
            )
            if prev_td:
                new_notices_cnt = conn.execute(
                    "SELECT COUNT(*) FROM fuyao_notice WHERE code=? AND notice_date > ? AND notice_date <= ?",
                    (code, prev_td, as_of),
                ).fetchone()[0]
            else:
                new_notices_cnt = conn.execute(
                    "SELECT COUNT(*) FROM fuyao_notice WHERE code=? AND notice_date = ?",
                    (code, as_of),
                ).fetchone()[0]
            new_news_cnt = conn.execute(
                "SELECT COUNT(*) FROM fuyao_stock_news WHERE code=? AND substr(publish_time, 1, 10) = ?",
                (code, as_of),
            ).fetchone()[0]
            cf_is_fresh = bool(fu_cf and fu_cf.get("is_fresh"))
            chip_is_fresh = bool(fu_chip and fu_chip.get("is_fresh"))
            main_1d = (fu_cf.get("day_1") or {}).get("main_in_flow") if cf_is_fresh else None
            main_5d = fu_cf.get("sum_5d_main_in_flow") if cf_is_fresh else None
            pr_val = fu_chip.get("profit_ratio") if chip_is_fresh else None
            pr_delta = fu_chip.get("profit_ratio_delta_pct") if chip_is_fresh else None
            pct_chg = latest_q["pct_change"]

            event_tags: list[str] = []
            if is_suspended:
                event_tags.append("停牌")
            if pct_chg is not None and abs(pct_chg) >= 4.0:
                event_tags.append("大幅波动")
            if new_notices_cnt > 0:
                event_tags.append("新官方公告")
            if anomaly_signal is not None:
                event_tags.append("盘面异动")
            if len(lhb_rows) > 0:
                event_tags.append("龙虎榜")
            if main_1d is not None and abs(main_1d) >= 1e8:
                event_tags.append("主力资金≥1亿")
            if pos_52w_pct is not None and (pos_52w_pct <= 5.0 or pos_52w_pct >= 95.0):
                event_tags.append("52周极值区")

            daily_delta_items.append({
                "code": code,
                "name": basic["name"],
                "prev_trade_date": prev_td,
                "close": latest_close,
                "pct_change": pct_chg,
                "amount_yuan": curr_amt,
                "amount_change_pct": amt_chg_pct,
                "main_in_flow_1d": main_1d,
                "main_in_flow_5d": main_5d,
                "profit_ratio": pr_val,
                "profit_ratio_delta_pct": pr_delta,
                "new_notices_cnt": int(new_notices_cnt),
                "new_news_cnt": int(new_news_cnt),
                "event_tags": event_tags,
            })
        payload_stocks.append(stock_payload)

    daily_delta_payload: dict | None = None
    if is_v3:
        prev_dates = [it["prev_trade_date"] for it in daily_delta_items if it.get("prev_trade_date")]
        overall_prev_date = max(prev_dates) if prev_dates else None
        heading_period = f"`{as_of}` vs `{overall_prev_date}`" if overall_prev_date else f"`{as_of}`"
        delta_lines: list[str] = [
            f"## 〇、今日边际变化速览（{heading_period}）",
            "",
            "| 标的 | 收盘(日涨跌) | 成交额(较前日) | 当日主力净流入 | 5日主力净流入 | 筹码获利比例(较前日) | 新增公告/资讯 | 边际事件标签 |",
            "|---|---:|---:|---:|---:|---:|---:|---|",
        ]
        focus_parts: list[str] = []
        for it in daily_delta_items:
            close_s = f"{_fmt_num(it['close'])} ({_fmt_signed(it['pct_change'])})"
            amt_s = (
                f"{_fmt_yi(it['amount_yuan'])} ({_fmt_signed(it['amount_change_pct'])})"
                if it["amount_yuan"] is not None
                else "—"
            )
            if it["profit_ratio"] is not None:
                pr_s = f"{it['profit_ratio']:.2f}%"
                if it["profit_ratio_delta_pct"] is not None:
                    pr_s += f" ({it['profit_ratio_delta_pct']:+.2f}pp)"
            else:
                pr_s = "—"
            tags_s = " / ".join(it["event_tags"]) if it["event_tags"] else "常规波动"
            if it["event_tags"]:
                focus_parts.append(f"{it['name']}({'/'.join(it['event_tags'])})")
            delta_lines.append(
                f"| {it['name']}(`{it['code']}`) | {close_s} | {amt_s} | "
                f"{_fmt_money(it['main_in_flow_1d'])} | {_fmt_money(it['main_in_flow_5d'])} | "
                f"{pr_s} | {it['new_notices_cnt']} / {it['new_news_cnt']} | {tags_s} |"
            )
        delta_lines.append("")
        if focus_parts:
            delta_lines.append(f"**重点关注**：{'；'.join(focus_parts)}。")
        else:
            delta_lines.append("今日监控池无显著单日事件触发（常规波动）；A 线如无赔率边际变化，允许输出「持有/观望不动」。")
        delta_lines.append("")
        md[delta_insert_idx:delta_insert_idx] = delta_lines
        daily_delta_payload = {
            "as_of": as_of,
            "prev_trade_date": overall_prev_date,
            "items": daily_delta_items,
        }

    all_warnings = list(gate_report.get("warnings") or [])
    for sw in stale_warnings:
        if sw not in all_warnings:
            all_warnings.append(sw)

    if all_warnings:
        md.append("## 四、数据告警与边界提示")
        for w in all_warnings:
            md.append(f"- {w}")
        md.append("")

    markdown_text = "\n".join(md).rstrip() + "\n"
    if is_v3:
        json_payload = {
            "schema_version": "fuyao-futu-prod-brief-v3",
            "as_of": as_of,
            "generated_at": generated_at,
            "source": "同花顺扶摇官方 API（主源）+ 富途 OpenAPI（增量补充）",
            "gate": gate_report,
            "suspended_codes": list(gate_report.get("suspended_codes") or []),
            "daily_delta": daily_delta_payload,
            "market_sentiment": market_sentiment,
            "cross_market": futu_ctx.get("cross_market"),
            "portfolio_risk": portfolio_risk,
            "benchmarks": bench_stats,
            "stocks": payload_stocks,
        }
    else:
        json_payload = {
            "schema_version": "fuyao-prod-brief-v2",
            "as_of": as_of,
            "generated_at": generated_at,
            "source": "同花顺扶摇官方 API（单一源）",
            "gate": gate_report,
            "suspended_codes": list(gate_report.get("suspended_codes") or []),
            "market_sentiment": market_sentiment,
            "portfolio_risk": portfolio_risk,
            "benchmarks": bench_stats,
            "stocks": payload_stocks,
        }
    return markdown_text, json_payload


def _atomic_write_text(path: Path, content: str) -> bytes:
    """以固定 LF UTF-8 字节原子写入文件，并返回实际落盘字节以确保 SHA-256 跨平台一致。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = content.replace("\r\n", "\n").encode("utf-8")
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp_path.write_bytes(raw)
    os.replace(tmp_path, path)
    return raw


def record_sync_failure(
    conn: sqlite3.Connection,
    *,
    codes: Sequence[str],
    status: str,
    message: str,
    started_at: str | None = None,
    duration_ms: int | None = None,
    expected_trade_date: str | None = None,
) -> None:
    """在非门禁异常（限流、鉴权、网络、配置等）时写入 fuyao_sync_run 失败审计记录。"""
    plain_codes = []
    for c in codes:
        try:
            plain_codes.append(from_thscode(c))
        except Exception:
            plain_codes.append(str(c))
    finished_at = now_local()
    conn.execute(
        """
        INSERT INTO fuyao_sync_run (
            run_at, started_at, finished_at, duration_ms, expected_trade_date,
            status, scope_codes_json, gate_passed, gate_report_json, brief_sha256, message
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            finished_at,
            started_at or finished_at,
            finished_at,
            duration_ms,
            expected_trade_date,
            status,
            json.dumps(plain_codes, ensure_ascii=False),
            0,
            json.dumps({"passed": False, "errors": [message]}, ensure_ascii=False),
            None,
            message[:500],
        ),
    )
    conn.commit()


def publish_prod_brief(
    conn: sqlite3.Connection,
    codes: Sequence[str],
    benchmarks: Sequence[tuple[str, str]],
    out_dir: Path,
    *,
    ah_pairs: dict[str, str] | None = None,
    overseas_peers: Sequence[dict] | None = None,
    expected_trade_date: str | None = None,
    as_of: str | None = None,
    use_futu: bool = True,
    started_at: str | None = None,
    duration_ms: int | None = None,
    update_latest: bool = True,
    allow_latest_rollback: bool = False,
) -> dict:
    """执行强校验门禁；通过后写入不可变 releases/<run_id>/ 版本目录，校验双文件 SHA-256 后再原子切换 latest.json。"""
    plain_codes = list(dict.fromkeys(from_thscode(c) for c in codes))
    gate = validate_prod_snapshot(
        conn,
        plain_codes,
        benchmarks,
        expected_trade_date=expected_trade_date,
        as_of=as_of,
    )
    run_at = now_local()
    eff_started_at = started_at or run_at
    eff_expected = gate.get("expected_trade_date")

    if not gate["passed"]:
        conn.execute(
            """
            INSERT INTO fuyao_sync_run (
                run_at, started_at, finished_at, duration_ms, expected_trade_date,
                status, scope_codes_json, gate_passed, gate_report_json, brief_sha256, message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_at,
                eff_started_at,
                run_at,
                duration_ms,
                eff_expected,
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

    markdown_text, json_payload = build_prod_brief(
        conn,
        plain_codes,
        benchmarks,
        gate,
        ah_pairs=ah_pairs,
        overseas_peers=overseas_peers,
        use_futu=use_futu,
    )
    md_bytes = markdown_text.replace("\r\n", "\n").encode("utf-8")
    brief_sha256 = hashlib.sha256(md_bytes).hexdigest()
    json_payload["brief_sha256"] = brief_sha256
    json_text = json.dumps(json_payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    json_bytes = json_text.replace("\r\n", "\n").encode("utf-8")
    json_sha256 = hashlib.sha256(json_bytes).hexdigest()

    date_tag = gate["latest_trade_date"].replace("-", "")
    run_id = f"{date_tag}_{datetime.now(SHANGHAI_TZ).strftime('%H%M%S')}_{uuid.uuid4().hex[:8]}"
    md_name = f"stock_analysis_report_{date_tag}.md"
    json_name = f"stock_analysis_report_{date_tag}.json"
    release_dir = out_dir / "releases" / run_id
    release_md = release_dir / md_name
    release_json = release_dir / json_name
    manifest_path = out_dir / "latest.json"

    # 第一步：写入不可变版本目录并立即读回验签，全程绝不触碰旧 latest.json 或顶层报告
    _atomic_write_text(release_md, markdown_text)
    _atomic_write_text(release_json, json_text)
    if hashlib.sha256(release_md.read_bytes()).hexdigest() != brief_sha256:
        raise OSError(f"不可变报告摘要回读校验失败：{release_md}")
    if hashlib.sha256(release_json.read_bytes()).hexdigest() != json_sha256:
        raise OSError(f"不可变 JSON 摘要回读校验失败：{release_json}")

    # 第二步：判定是否允许推进 latest.json（严防历史回放倒拨）
    should_update_latest = bool(update_latest)
    if should_update_latest and manifest_path.is_file() and not allow_latest_rollback:
        try:
            old_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            old_as_of = str(old_manifest.get("as_of") or "").strip()
            if old_as_of and old_as_of > gate["latest_trade_date"]:
                should_update_latest = False
        except (OSError, ValueError, TypeError):
            pass

    # 第三步：记录审计日志
    cur = conn.execute(
        """
        INSERT INTO fuyao_sync_run (
            run_at, started_at, finished_at, duration_ms, expected_trade_date,
            status, scope_codes_json, gate_passed, gate_report_json, brief_sha256, message
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_at,
            eff_started_at,
            run_at,
            duration_ms,
            eff_expected,
            "success",
            json.dumps(plain_codes, ensure_ascii=False),
            1,
            json.dumps(gate, ensure_ascii=False),
            brief_sha256,
            f"published {run_id}/{md_name} ({gate['latest_trade_date']})",
        ),
    )
    sync_run_rowid = cur.lastrowid
    conn.commit()

    # 第四步：原子切换唯一指针 latest.json（失败时回写审计状态 publish_failed）
    if should_update_latest:
        manifest = {
            "schema_version": json_payload["schema_version"],
            "run_id": run_id,
            "as_of": gate["latest_trade_date"],
            "generated_at": json_payload["generated_at"],
            "codes": plain_codes,
            "md_file": f"releases/{run_id}/{md_name}",
            "json_file": f"releases/{run_id}/{json_name}",
            "md_sha256": brief_sha256,
            "json_sha256": json_sha256,
        }
        try:
            _atomic_write_text(
                manifest_path,
                json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
            )
        except Exception as exc:
            try:
                conn.execute(
                    "UPDATE fuyao_sync_run SET status='publish_failed', message=? WHERE run_id=?",
                    (f"latest.json 切换失败 ({run_id}): {exc}"[:500], sync_run_rowid),
                )
                conn.commit()
            except Exception:
                pass
            raise

        # 第五步：切换成功后再刷新顶层便捷副本（仅供人工查看；MCP 严格读 latest.json 指向的不可变版本）
        _atomic_write_text(out_dir / md_name, markdown_text)
        _atomic_write_text(out_dir / json_name, json_text)
        out_md_path = out_dir / md_name
        out_json_path = out_dir / json_name
    else:
        out_md_path = release_md
        out_json_path = release_json

    return {
        "status": "success",
        "run_id": run_id,
        "latest_trade_date": gate["latest_trade_date"],
        "brief_sha256": brief_sha256,
        "json_sha256": json_sha256,
        "md_path": str(out_md_path),
        "json_path": str(out_json_path),
        "release_md_path": str(release_md),
        "release_json_path": str(release_json),
        "manifest_path": str(manifest_path),
        "latest_updated": should_update_latest,
        "warnings": gate["warnings"],
    }
