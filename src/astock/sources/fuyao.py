"""同花顺扶摇金融数据 API（https://fuyao.aicubes.cn）适配器。

设计约定：
- Base URL 默认 ``https://fuyao.aicubes.cn``，鉴权请求头为 ``X-api-key``；
- 凭证优先从显式参数读取，其次环境变量 ``HITHINK_FINANCE_API_KEY``，最后本地 ``.env``；
- 任何异常或日志消息均不得包含 API Key；
- 严格区分 HTTP 429 / ``code=4001`` 的 ``rate_limited``（可退避重试）与 ``daily_limited``（立即停止，禁止重试）；
- 上游 ``null`` 原样保留为 ``None``，绝不静默补零；
- 单位换算：扶摇 ``volume`` 为股，入 ``daily_quote.volume`` 换算为手（``/ 100``）；扶摇 ``turnover`` 为元，入 ``daily_quote.amount``；
- 血缘隔离：写入 ``daily_quote_lineage`` 明确标明 ``同花顺扶摇 <adjust>``，不覆盖原有 ``daily_quote.turnover``（换手率百分比）；
- 不调用暂未对外开放的 ``/api/a-share/capital-flow/*`` 接口；
- 所有同步函数接收已打开的 ``sqlite3.Connection``，绝不嵌套调用 ``get_conn()``。
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Sequence

import requests

from astock.financial.observations import FACTOR_FIELDS, now_local, observe_financial_values, upsert_disclosure

DEFAULT_BASE_URL = "https://fuyao.aicubes.cn"
SHANGHAI_TZ = timezone(timedelta(hours=8))

_THSCODE_RE = re.compile(r"^\d{6}\.(SH|SZ|BJ)$")
_PLAIN_CODE_RE = re.compile(r"^\d{6}$")

_ADJUST_MAP = {
    "forward": "qfq",
    "backward": "hfq",
    "none": "none",
}


class FuyaoError(RuntimeError):
    """扶摇 API 基础异常。"""


class FuyaoAuthError(FuyaoError):
    """缺失、无效或无权访问的 API Key（code=2001/2003）。"""


class FuyaoRateLimitError(FuyaoError):
    """秒级限流（rate_limited）。"""


class FuyaoDailyLimitError(FuyaoError):
    """当日额度用尽（daily_limited），禁止自动重试。"""


class FuyaoApiError(FuyaoError):
    """非认证、非限流的业务或协议异常。"""

    def __init__(self, message: str, *, code: int | None = None, request_id: str | None = None):
        super().__init__(message)
        self.code = code
        self.request_id = request_id


def _project_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].strip()
        if key:
            values[key] = value
    return values


def load_api_key(explicit: str | None = None, env_path: Path | None = None) -> str:
    """按「显式参数 -> 环境变量 -> 本地 .env」顺序加载 HITHINK_FINANCE_API_KEY。"""
    if explicit is not None and explicit.strip():
        return explicit.strip()

    from_env = os.environ.get("HITHINK_FINANCE_API_KEY", "").strip()
    if from_env:
        return from_env

    target_env = env_path if env_path is not None else _project_root() / ".env"
    parsed = _parse_env_file(target_env)
    from_file = parsed.get("HITHINK_FINANCE_API_KEY", "").strip()
    if from_file:
        return from_file

    raise FuyaoAuthError(
        "未配置 HITHINK_FINANCE_API_KEY；请在 stock_data/.env 中设置或通过环境变量传入"
    )


def load_base_url(explicit: str | None = None, env_path: Path | None = None) -> str:
    """读取可选的 HITHINK_FINANCE_BASE_URL，默认返回官方地址。"""
    if explicit is not None and explicit.strip():
        return explicit.strip().rstrip("/")
    from_env = os.environ.get("HITHINK_FINANCE_BASE_URL", "").strip()
    if from_env:
        return from_env.rstrip("/")
    target_env = env_path if env_path is not None else _project_root() / ".env"
    from_file = _parse_env_file(target_env).get("HITHINK_FINANCE_BASE_URL", "").strip()
    if from_file:
        return from_file.rstrip("/")
    return DEFAULT_BASE_URL


def to_thscode(code: str) -> str:
    """将 6 位代码或带后缀代码标准化为完整 thscode（如 600519.SH）。"""
    if not isinstance(code, str):
        raise ValueError(f"股票代码必须是字符串：{code!r}")
    normalized = code.strip().upper()
    if _THSCODE_RE.match(normalized):
        return normalized
    if not _PLAIN_CODE_RE.match(normalized):
        raise ValueError(f"非法股票代码格式：{code!r}")
    if normalized.startswith(("60", "68", "90")):
        return f"{normalized}.SH"
    if normalized.startswith(("00", "20", "30")):
        return f"{normalized}.SZ"
    if normalized.startswith(("4", "8", "92")):
        return f"{normalized}.BJ"
    raise ValueError(f"无法识别交易所后缀：{code!r}")


def from_thscode(thscode: str) -> str:
    """返回 thscode 的 6 位纯数字代码。"""
    return to_thscode(thscode).split(".", 1)[0]


def _normalize_date(value: str) -> date:
    text = value.strip()
    if len(text) == 8 and text.isdigit():
        return datetime.strptime(text, "%Y%m%d").date()
    return date.fromisoformat(text)


def date_to_ms(value: str, *, end_of_day: bool = False) -> int:
    """按 Asia/Shanghai 将 YYYY-MM-DD 或 YYYYMMDD 转为毫秒级 Unix 时间戳。"""
    d = _normalize_date(value)
    if end_of_day:
        dt = datetime(d.year, d.month, d.day, 23, 59, 59, 999000, tzinfo=SHANGHAI_TZ)
    else:
        dt = datetime(d.year, d.month, d.day, 0, 0, 0, 0, tzinfo=SHANGHAI_TZ)
    return int(dt.timestamp() * 1000)


def ms_to_date(ms: int) -> str:
    """毫秒级 Unix 时间戳 -> Asia/Shanghai YYYY-MM-DD。"""
    return datetime.fromtimestamp(ms / 1000.0, tz=SHANGHAI_TZ).date().isoformat()


def ms_to_datetime(ms: int) -> str:
    """毫秒级 Unix 时间戳 -> Asia/Shanghai YYYY-MM-DD HH:MM:SS。"""
    return datetime.fromtimestamp(ms / 1000.0, tz=SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")


def ms_to_compact_time(ms: int) -> str:
    """毫秒级 Unix 时间戳 -> Asia/Shanghai YYYYMMDDHHMMSS。"""
    return datetime.fromtimestamp(ms / 1000.0, tz=SHANGHAI_TZ).strftime("%Y%m%d%H%M%S")


def report_date_to_fuyao_period(report_date: str) -> str | None:
    """YYYY-MM-DD 报告期末 -> 扶摇财务指标 report 参数（YYYY-1..4）。"""
    try:
        parsed = _normalize_date(report_date)
    except ValueError:
        return None
    mapping = {(3, 31): 1, (6, 30): 2, (9, 30): 3, (12, 31): 4}
    quarter = mapping.get((parsed.month, parsed.day))
    if quarter is None:
        return None
    return f"{parsed.year}-{quarter}"


def chunked(items: Sequence[str], size: int) -> Iterable[list[str]]:
    if size <= 0:
        raise ValueError("size 必须大于 0")
    for idx in range(0, len(items), size):
        yield list(items[idx : idx + size])


def _market_label(code: str) -> str:
    if code.startswith(("60", "68", "90")):
        return "上交所"
    if code.startswith(("00", "20", "30")):
        return "深交所"
    if code.startswith(("4", "8", "92")):
        return "北交所"
    return "未知"


def _to_float_or_none(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _log_fetch_conn(conn: sqlite3.Connection, task_name: str, code: str | None, status: str, message: str) -> None:
    conn.execute(
        "INSERT INTO fetch_log (task_name, code, status, message) VALUES (?, ?, ?, ?)",
        (task_name, code, status, message),
    )


class FuyaoClient:
    """扶摇 REST API 轻量客户端（支持限流退避与安全错误分类）。"""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 20.0,
        session=None,
        sleep_fn: Callable[[float], None] = time.sleep,
        max_retries: int = 3,
    ) -> None:
        cleaned_key = (api_key or "").strip()
        if not cleaned_key:
            raise FuyaoAuthError("API Key 不能为空")
        self._api_key = cleaned_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._session = session if session is not None else requests.Session()
        self._sleep = sleep_fn
        self.max_retries = max(0, int(max_retries))

    def get(self, path: str, params: dict | None = None) -> dict:
        """发送 GET 请求并解包 ApiResponse 信封，返回 data 字典。"""
        url = f"{self.base_url}{path}"
        headers = {
            "X-api-key": self._api_key,
            "Accept": "application/json",
        }
        transient_limit = min(2, self.max_retries)
        rate_attempts = 0
        transient_attempts = 0

        while True:
            try:
                response = self._session.get(url, params=params, headers=headers, timeout=self.timeout)
            except (requests.Timeout, requests.ConnectionError) as exc:
                if transient_attempts < transient_limit:
                    transient_attempts += 1
                    self._sleep(min(8.0, float(2 ** (transient_attempts - 1))))
                    continue
                raise FuyaoApiError(f"扶摇网络请求失败（{path}）：{type(exc).__name__}") from exc

            status_code = getattr(response, "status_code", None)
            try:
                payload = response.json()
            except ValueError as exc:
                if status_code == 429:
                    if rate_attempts < self.max_retries:
                        rate_attempts += 1
                        self._sleep(min(8.0, float(2 ** (rate_attempts - 1))))
                        continue
                    raise FuyaoRateLimitError(f"扶摇 API 触发 HTTP 429 限流（{path}）") from exc
                raise FuyaoApiError(
                    f"扶摇响应非合法 JSON（HTTP {status_code}, {path}）"
                ) from exc

            if not isinstance(payload, dict):
                raise FuyaoApiError(f"扶摇响应顶层结构异常（{path}）")

            code = payload.get("code")
            message = str(payload.get("message") or "")
            request_id = payload.get("request_id")

            # 限流处理（HTTP 429 或业务码 4001）
            if status_code == 429 or code == 4001:
                if "daily_limited" in message.lower():
                    raise FuyaoDailyLimitError(
                        f"扶摇 API 当日额度已用尽（daily_limited, request_id={request_id}），请停止重试明日再试"
                    )
                if rate_attempts < self.max_retries:
                    rate_attempts += 1
                    self._sleep(min(8.0, float(2 ** (rate_attempts - 1))))
                    continue
                raise FuyaoRateLimitError(
                    f"扶摇 API 请求频率受限（{message or 'rate_limited'}, request_id={request_id}）"
                )

            if code in (2001, 2003):
                raise FuyaoAuthError(
                    f"扶摇 API 鉴权或权限失败（code={code}, message={message}, request_id={request_id}）"
                )

            if code in (5002, 5003):
                if transient_attempts < transient_limit:
                    transient_attempts += 1
                    self._sleep(min(8.0, float(2 ** (transient_attempts - 1))))
                    continue
                raise FuyaoApiError(
                    f"扶摇上游暂不可用（code={code}, message={message}, request_id={request_id}）",
                    code=code,
                    request_id=request_id,
                )

            if status_code != 200 or code != 0:
                raise FuyaoApiError(
                    f"扶摇接口返回错误（HTTP {status_code}, code={code}, message={message}, request_id={request_id}）",
                    code=code,
                    request_id=request_id,
                )

            data = payload.get("data")
            if data is None:
                return {}
            if not isinstance(data, dict):
                raise FuyaoApiError(
                    f"扶摇接口响应 data 结构异常（期望 dict，实际 {type(data).__name__}）",
                    code=code,
                    request_id=request_id,
                )
            return data

    def preflight(self) -> dict:
        """最小连通性与 API Key 校验。"""
        return self.get("/api/meta/tickers/search", params={"q": "600519", "limit": 1})


def ensure_stock_basic(conn: sqlite3.Connection, client: FuyaoClient, codes: Sequence[str]) -> int:
    """补齐 stock_basic 中缺失的标的记录，并回填缺失的 list_date，不覆盖已有名称/行业。"""
    plain_codes = [from_thscode(c) for c in codes]
    if not plain_codes:
        return 0
    placeholders = ",".join("?" for _ in plain_codes)
    rows = conn.execute(
        f"SELECT code, list_date FROM stock_basic WHERE code IN ({placeholders})",
        plain_codes,
    ).fetchall()
    existing = {row[0]: row[1] for row in rows}
    targets = [
        c for c in dict.fromkeys(plain_codes)
        if c not in existing or not (existing[c] and str(existing[c]).strip())
    ]
    if not targets:
        return 0

    now = now_local()
    updated = 0
    for code in targets:
        data = client.get("/api/meta/tickers/search", params={"q": code, "limit": 5})
        items = data.get("item") or data.get("items") or []
        match = None
        for item in items:
            if isinstance(item, dict) and str(item.get("ticker", "")).strip() == code:
                match = item
                break
        if match is None:
            continue
        raw_list_date = match.get("list_date")
        list_date = str(raw_list_date).strip()[:10] if raw_list_date else None
        if code not in existing:
            name = str(match.get("name") or code).strip()
            cur = conn.execute(
                """
                INSERT INTO stock_basic (code, name, market, industry, list_date, total_share, float_share, update_time)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code) DO NOTHING
                """,
                (code, name, _market_label(code), None, list_date, None, None, now),
            )
            updated += cur.rowcount
        elif list_date:
            cur = conn.execute(
                """
                UPDATE stock_basic
                SET list_date=?, update_time=?
                WHERE code=? AND (list_date IS NULL OR trim(list_date) = '')
                """,
                (list_date, now, code),
            )
            updated += cur.rowcount
    return updated


def sync_daily_quotes(
    conn: sqlite3.Connection,
    client: FuyaoClient,
    codes: Sequence[str],
    start_date: str,
    end_date: str,
    *,
    adjust: str = "forward",
) -> dict:
    """批量拉取 A 股历史日 K（每批最多 10 只），写入 daily_quote 与 daily_quote_lineage。"""
    if adjust not in _ADJUST_MAP:
        raise ValueError(f"不支持的复权方式：{adjust!r}")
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
    ensure_stock_basic(conn, client, thscodes)

    price_adjustment = _ADJUST_MAP[adjust]
    source_label = f"同花顺扶摇 {adjust}"
    now = now_local()

    total_rows = 0
    per_code: dict[str, int] = {}

    for batch in chunked(thscodes, 10):
        data = client.get(
            "/api/a-share/prices/historical-batch",
            params={
                "thscodes": ",".join(batch),
                "interval": "1d",
                "start": start_ms,
                "end": end_ms,
                "adjust": adjust,
            },
        )
        returned_groups = {}
        for group in data.get("item") or []:
            if isinstance(group, dict) and group.get("thscode"):
                returned_groups[str(group["thscode"]).upper()] = group.get("item") or []

        for ths in batch:
            code = from_thscode(ths)
            bars = returned_groups.get(ths)
            if bars is None:
                _log_fetch_conn(conn, "daily_quote_fuyao", code, "failed", f"响应中缺少 {ths}")
                per_code[code] = 0
                continue
            if not bars:
                _log_fetch_conn(conn, "daily_quote_fuyao", code, "success", "0 rows")
                per_code[code] = 0
                continue

            sorted_bars = sorted(bars, key=lambda item: item.get("date_ms") or 0)
            quote_rows = []
            lineage_rows = []
            prev_close: float | None = None
            prev_date: str | None = None

            for bar in sorted_bars:
                date_ms = bar.get("date_ms")
                if date_ms is None:
                    continue
                trade_date = ms_to_date(int(date_ms))
                open_p = _to_float_or_none(bar.get("open_price"))
                close_p = _to_float_or_none(bar.get("close_price"))
                high_p = _to_float_or_none(bar.get("high_price"))
                low_p = _to_float_or_none(bar.get("low_price"))
                raw_vol = _to_float_or_none(bar.get("volume"))
                # 扶摇 volume 为股，daily_quote.volume 约定为手
                volume_lots = round(raw_vol / 100.0, 2) if raw_vol is not None else None
                # 扶摇 turnover 为元，对应 daily_quote.amount
                amount_yuan = _to_float_or_none(bar.get("turnover"))

                if prev_close is not None and prev_close > 0 and close_p is not None:
                    change = round(close_p - prev_close, 4)
                    pct_change = round((close_p - prev_close) / prev_close * 100.0, 2)
                    amplitude = (
                        round((high_p - low_p) / prev_close * 100.0, 2)
                        if (high_p is not None and low_p is not None)
                        else None
                    )
                    derived_status = "derived_from_prior_close"
                else:
                    change = None
                    pct_change = None
                    amplitude = None
                    derived_status = "missing_prior_close"

                if start_iso <= trade_date <= end_iso:
                    quote_rows.append((
                        code, trade_date, open_p, close_p, high_p, low_p,
                        volume_lots, amount_yuan, amplitude, pct_change, change, None,
                    ))
                    lineage_rows.append((
                        code,
                        trade_date,
                        source_label,
                        price_adjustment,
                        now,
                        source_label,
                        prev_date,
                        derived_status,
                        now,
                        "同花顺扶摇 amount_only" if amount_yuan is not None else None,
                        now if amount_yuan is not None else None,
                    ))

                if close_p is not None:
                    prev_close = close_p
                    prev_date = trade_date

            if quote_rows:
                conn.executemany(
                    """
                    INSERT INTO daily_quote (
                        code, trade_date, open, close, high, low,
                        volume, amount, amplitude, pct_change, change, turnover
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(code, trade_date) DO UPDATE SET
                        open=excluded.open,
                        close=excluded.close,
                        high=excluded.high,
                        low=excluded.low,
                        volume=excluded.volume,
                        amount=COALESCE(excluded.amount, daily_quote.amount),
                        amplitude=excluded.amplitude,
                        pct_change=excluded.pct_change,
                        change=excluded.change
                    """,
                    quote_rows,
                )
                conn.executemany(
                    """
                    INSERT INTO daily_quote_lineage (
                        code, trade_date, ohlcv_source, price_adjustment, ohlcv_fetched_at,
                        derived_source, previous_trade_date, derived_status, derived_fetched_at,
                        amount_turnover_source, amount_turnover_fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(code, trade_date) DO UPDATE SET
                        ohlcv_source=excluded.ohlcv_source,
                        price_adjustment=excluded.price_adjustment,
                        ohlcv_fetched_at=excluded.ohlcv_fetched_at,
                        derived_source=excluded.derived_source,
                        previous_trade_date=excluded.previous_trade_date,
                        derived_status=excluded.derived_status,
                        derived_fetched_at=excluded.derived_fetched_at,
                        amount_turnover_source=COALESCE(excluded.amount_turnover_source, daily_quote_lineage.amount_turnover_source),
                        amount_turnover_fetched_at=COALESCE(excluded.amount_turnover_fetched_at, daily_quote_lineage.amount_turnover_fetched_at)
                    """,
                    lineage_rows,
                )
            total_rows += len(quote_rows)
            per_code[code] = len(quote_rows)
            _log_fetch_conn(conn, "daily_quote_fuyao", code, "success", f"{len(quote_rows)} rows")

    return {"rows": total_rows, "codes": per_code, "source": source_label}


def sync_valuations(conn: sqlite3.Connection, client: FuyaoClient, codes: Sequence[str]) -> dict:
    """批量拉取估值快照（PE/PB/PS/PCF）与价格快照，写入 market_snapshot。"""
    thscodes = list(dict.fromkeys(to_thscode(c) for c in codes))
    ensure_stock_basic(conn, client, thscodes)

    source_label = "同花顺扶摇估值快照"
    val_map: dict[str, dict] = {}
    val_ts_ms: int | None = None
    price_map: dict[str, dict] = {}
    price_ts_ms: int | None = None

    for batch in chunked(thscodes, 100):
        val_data = client.get(
            "/api/a-share/valuations/snapshot",
            params={"thscodes": ",".join(batch)},
        )
        if val_data.get("timestamp") is not None:
            val_ts_ms = int(val_data["timestamp"])
        for item in val_data.get("item") or []:
            if isinstance(item, dict) and item.get("thscode"):
                val_map[str(item["thscode"]).upper()] = item

        price_data = client.get(
            "/api/a-share/prices/snapshot",
            params={"thscodes": ",".join(batch)},
        )
        if price_data.get("timestamp") is not None:
            price_ts_ms = int(price_data["timestamp"])
        for item in price_data.get("item") or []:
            if isinstance(item, dict) and item.get("thscode"):
                price_map[str(item["thscode"]).upper()] = item

    ref_ts = price_ts_ms or val_ts_ms
    written = 0
    details: dict[str, dict] = {}

    for ths in thscodes:
        v = val_map.get(ths)
        if not v:
            continue
        code = from_thscode(ths)
        p = price_map.get(ths) or {}
        if ref_ts is None:
            continue
        trade_date = ms_to_date(ref_ts)
        quote_time = ms_to_compact_time(ref_ts)
        close_price = _to_float_or_none(p.get("last_price"))
        pe_ttm = _to_float_or_none(v.get("pe_ttm"))
        pb = _to_float_or_none(v.get("pb_mrq"))

        conn.execute(
            """
            INSERT INTO market_snapshot (
                code, trade_date, quote_time, close, pe_ttm, pb,
                total_market_cap, float_market_cap, turnover, source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(code, trade_date, source) DO UPDATE SET
                quote_time=excluded.quote_time,
                close=COALESCE(excluded.close, market_snapshot.close),
                pe_ttm=excluded.pe_ttm,
                pb=excluded.pb,
                fetched_at=datetime('now', 'localtime')
            """,
            (code, trade_date, quote_time, close_price, pe_ttm, pb, None, None, None, source_label),
        )
        written += 1
        details[code] = {
            "trade_date": trade_date,
            "close": close_price,
            "pe_ttm": pe_ttm,
            "pe_mrq": _to_float_or_none(v.get("pe_mrq")),
            "pb_mrq": pb,
            "ps_ttm": _to_float_or_none(v.get("ps_ttm")),
            "pcf_ttm": _to_float_or_none(v.get("pcf_ttm")),
        }

    _log_fetch_conn(conn, "valuation_fuyao", "POOL", "success", f"{written} rows")
    return {"rows": written, "details": details, "source": source_label}


def _extract_indicator_map(indicator_data: dict) -> dict[str, float | None]:
    flat: dict[str, float | None] = {}
    for ability in indicator_data.get("abilities") or []:
        if not isinstance(ability, dict):
            continue
        for item in ability.get("indicators") or []:
            if isinstance(item, dict) and item.get("index_id"):
                flat[str(item["index_id"])] = _to_float_or_none(item.get("value"))
    return flat


def sync_financials(
    conn: sqlite3.Connection,
    client: FuyaoClient,
    codes: Sequence[str],
    *,
    limit: int = 4,
) -> dict:
    """批量拉取利润表并补充财务指标，写入 financial_indicator 与 financial_observation。"""
    thscodes = list(dict.fromkeys(to_thscode(c) for c in codes))
    ensure_stock_basic(conn, client, thscodes)

    observed_at = now_local()
    source_label = "同花顺扶摇财报+指标"
    total_rows = 0
    indicator_errors = 0

    for batch in chunked(thscodes, 10):
        data = client.get(
            "/api/a-share/financials/income-statements-batch",
            params={
                "thscodes": ",".join(batch),
                "period": "quarterly",
                "limit": max(1, min(20, int(limit))),
            },
        )
        for group in data.get("item") or []:
            if not isinstance(group, dict) or not group.get("thscode"):
                continue
            ths = str(group["thscode"]).upper()
            code = from_thscode(ths)
            statements = group.get("item") or []
            for stmt in statements:
                period_end_ms = stmt.get("period_end_ms") or stmt.get("report_date_ms")
                if period_end_ms is None:
                    continue
                report_date = ms_to_date(int(period_end_ms))
                raw_report_date_ms = stmt.get("report_date_ms")
                if raw_report_date_ms is not None and int(raw_report_date_ms) >= int(period_end_ms):
                    actual_disclosure_date = ms_to_date(int(raw_report_date_ms))
                    upsert_disclosure(
                        conn,
                        code=code,
                        report_date=report_date,
                        disclosure_date=actual_disclosure_date,
                        date_quality="actual",
                        date_source="同花顺扶摇财报",
                        observed_at=observed_at,
                    )
                revenue = _to_float_or_none(stmt.get("operating_income"))
                net_profit = _to_float_or_none(stmt.get("parent_holder_net_profit"))
                if net_profit is None:
                    net_profit = _to_float_or_none(stmt.get("net_profit"))
                eps = _to_float_or_none(stmt.get("basic_eps"))

                roe = debt_ratio = gross_margin = None
                fuyao_period = report_date_to_fuyao_period(report_date)
                if fuyao_period is not None:
                    try:
                        ind_data = client.get(
                            "/api/a-share/financials/indicators",
                            params={"thscode": ths, "report": fuyao_period},
                        )
                        ind_map = _extract_indicator_map(ind_data)
                        roe = ind_map.get("index_weighted_avg_roe")
                        debt_ratio = ind_map.get("assets_debt_ratio")
                        gross_margin = ind_map.get("sale_gross_margin")
                    except FuyaoApiError as exc:
                        if exc.code in (3002, 5002, 5003):
                            indicator_errors += 1
                        else:
                            raise

                row = (code, report_date, revenue, net_profit, eps, roe, debt_ratio, gross_margin)
                conn.execute(
                    """
                    INSERT INTO financial_indicator (
                        code, report_date, revenue, net_profit, eps, roe, debt_ratio, gross_margin
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(code, report_date) DO UPDATE SET
                        revenue=COALESCE(excluded.revenue, financial_indicator.revenue),
                        net_profit=COALESCE(excluded.net_profit, financial_indicator.net_profit),
                        eps=COALESCE(excluded.eps, financial_indicator.eps),
                        roe=COALESCE(excluded.roe, financial_indicator.roe),
                        debt_ratio=COALESCE(excluded.debt_ratio, financial_indicator.debt_ratio),
                        gross_margin=COALESCE(excluded.gross_margin, financial_indicator.gross_margin)
                    """,
                    row,
                )
                observe_financial_values(
                    conn,
                    code=code,
                    report_date=report_date,
                    values=dict(zip(FACTOR_FIELDS, row[2:])),
                    data_source=source_label,
                    observed_at=observed_at,
                )
                total_rows += 1
            _log_fetch_conn(conn, "financial_fuyao", code, "success", f"{len(statements)} periods")

    return {"rows": total_rows, "indicator_errors": indicator_errors, "source": source_label}


def sync_boards(conn: sqlite3.Connection, client: FuyaoClient, codes: Sequence[str]) -> dict:
    """批量拉取同花顺行业/概念板块归属，写入 stock_concept 并更新 stock_basic.industry。"""
    thscodes = list(dict.fromkeys(to_thscode(c) for c in codes))
    ensure_stock_basic(conn, client, thscodes)

    total_concepts = 0
    industries_updated = 0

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
            concept_rows = []
            industry_name = None
            for idx in index_list:
                if not isinstance(idx, dict):
                    continue
                b_code = idx.get("thscode")
                b_name = idx.get("name")
                b_type = idx.get("type")
                if not b_name:
                    continue
                concept_rows.append((code, b_code, b_name, "同花顺扶摇板块"))
                if b_type == "industry" and industry_name is None:
                    industry_name = str(b_name)
            if concept_rows:
                conn.executemany(
                    """
                    INSERT INTO stock_concept (code, concept_code, concept_name, source)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(code, concept_code) DO UPDATE SET
                        concept_name=excluded.concept_name,
                        source=excluded.source,
                        fetched_at=datetime('now', 'localtime')
                    """,
                    concept_rows,
                )
                total_concepts += len(concept_rows)
            if industry_name:
                conn.execute(
                    "UPDATE stock_basic SET industry=?, update_time=? WHERE code=?",
                    (industry_name, now_local(), code),
                )
                industries_updated += 1

    _log_fetch_conn(
        conn, "stock_boards_fuyao", "POOL", "success", f"{total_concepts} concepts, {industries_updated} industries"
    )
    return {"concepts": total_concepts, "industries": industries_updated}


def sync_news_and_notices(
    conn: sqlite3.Connection,
    client: FuyaoClient,
    codes: Sequence[str],
    *,
    news_size: int = 10,
    notice_limit: int = 10,
) -> dict:
    """拉取个股分时新闻与公告列表，按 URL 去重写入 stock_news。"""
    thscodes = list(dict.fromkeys(to_thscode(c) for c in codes))
    ensure_stock_basic(conn, client, thscodes)

    inserted_news = 0
    inserted_notices = 0

    for ths in thscodes:
        code = from_thscode(ths)
        if news_size > 0:
            try:
                news_data = client.get(
                    "/api/news/stock/timeline-list",
                    params={"thscode": ths, "offset": "first", "size": min(100, int(news_size))},
                )
            except FuyaoApiError as exc:
                if exc.code in (3001, 3002):
                    _log_fetch_conn(conn, "news_fuyao", code, "skipped", f"code={exc.code}: {exc}")
                    news_data = {}
                else:
                    raise
            for item in news_data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                title = item.get("title")
                if not title:
                    continue
                pub_ms = item.get("publish_time_ms")
                pub_time = ms_to_datetime(int(pub_ms)) if pub_ms is not None else None
                item_id = item.get("id") or title
                url = item.get("jump_url") or f"fuyao://news/{code}/{item_id}"
                cur = conn.execute(
                    """
                    INSERT INTO stock_news (code, title, content, publish_time, source, url)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(url) DO NOTHING
                    """,
                    (code, title, item.get("summary"), pub_time, item.get("source") or "同花顺新闻", url),
                )
                inserted_news += cur.rowcount

        if notice_limit > 0:
            try:
                notice_data = client.get(
                    "/api/news/notice/list",
                    params={"thscode": ths, "ctime": "0", "limit": min(100, int(notice_limit)), "classify": "all"},
                )
            except FuyaoApiError as exc:
                if exc.code in (3001, 3002):
                    _log_fetch_conn(conn, "notices_fuyao", code, "skipped", f"code={exc.code}: {exc}")
                    notice_data = {}
                else:
                    raise
            for item in notice_data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                title = item.get("title")
                if not title:
                    continue
                n_date = item.get("date")
                pub_time = f"{n_date} 00:00:00" if n_date else None
                seq = item.get("seq") or item.get("guid") or title
                url = item.get("pc_url") or f"fuyao://notice/{code}/{seq}"
                cur = conn.execute(
                    """
                    INSERT INTO stock_news (code, title, content, publish_time, source, url)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(url) DO NOTHING
                    """,
                    (code, title, None, pub_time, "同花顺公告", url),
                )
                inserted_notices += cur.rowcount

        _log_fetch_conn(conn, "news_notices_fuyao", code, "success", f"news={news_size}, notices={notice_limit}")

    return {"news_inserted": inserted_news, "notices_inserted": inserted_notices}


def _fmt_num(value: float | None, digits: int = 2, suffix: str = "") -> str:
    if value is None:
        return "—"
    return f"{value:.{digits}f}{suffix}"


def _fmt_yi(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value / 1e8:.2f}亿"


def _calc_return(closes: list[float], lag: int) -> float | None:
    if len(closes) <= lag:
        return None
    base = closes[-(lag + 1)]
    if not base:
        return None
    return (closes[-1] / base - 1.0) * 100.0


def _calc_max_drawdown(closes: list[float], window: int = 20) -> float | None:
    subset = closes[-window:] if len(closes) >= window else closes
    if len(subset) < 2:
        return None
    peak = subset[0]
    max_dd = 0.0
    for price in subset:
        if price > peak:
            peak = price
        if peak > 0:
            dd = (price / peak - 1.0) * 100.0
            if dd < max_dd:
                max_dd = dd
    return max_dd


def _calc_ma(closes: list[float], window: int) -> float | None:
    if len(closes) < window:
        return None
    return sum(closes[-window:]) / float(window)


def _calc_deviation(price: float | None, ma: float | None) -> float | None:
    if price is None or ma is None or ma == 0:
        return None
    return (price / ma - 1.0) * 100.0


def _calc_amount_ratio(amounts: list[float | None], window: int = 20) -> float | None:
    if not amounts or amounts[-1] is None:
        return None
    prior = [a for a in amounts[-(window + 1):-1] if a is not None and a > 0]
    if len(prior) < 5:
        return None
    avg_prior = sum(prior) / float(len(prior))
    if avg_prior <= 0:
        return None
    return amounts[-1] / avg_prior


def export_gemini_brief(
    conn: sqlite3.Connection,
    codes: Sequence[str],
    *,
    as_of: str | None = None,
    output_path: Path | None = None,
) -> str:
    """从本地 SQLite 生成供 Gemini 盘后分析直接读取的精简 Markdown 数据简报。"""
    plain_codes = list(dict.fromkeys(from_thscode(c) for c in codes))
    cutoff = _normalize_date(as_of).isoformat() if as_of else None

    lines = [
        "# 盘后个股数据简报（供 Gemini 分析参考）",
        "",
        f"- 生成时间：{now_local()}",
        f"- 数据截止：{cutoff or '库内最新交易日'}",
        f"- 覆盖股票数：{len(plain_codes)}",
        "- 口径说明：缺失字段统一显示为 `—`（不得当成 0）；扶摇对外 API 暂未开放主力资金流接口，相关字段不自动补抓。",
        "",
    ]

    for code in plain_codes:
        basic = conn.execute(
            "SELECT code, name, market, industry FROM stock_basic WHERE code=?",
            (code,),
        ).fetchone()
        name = basic[1] if basic else code
        industry = (basic[3] if basic and basic[3] else "—")

        raw_concepts = [
            r[0]
            for r in conn.execute(
                """
                SELECT concept_name
                FROM stock_concept
                WHERE code=?
                ORDER BY CASE WHEN source='同花顺扶摇板块' THEN 0 ELSE 1 END, id
                """,
                (code,),
            ).fetchall()
            if r[0]
        ]
        concepts = list(dict.fromkeys(raw_concepts))[:8]

        if cutoff:
            quotes = conn.execute(
                """
                SELECT q.trade_date, q.open, q.close, q.high, q.low, q.volume, q.amount, q.pct_change,
                       l.ohlcv_source, l.price_adjustment
                FROM daily_quote q
                LEFT JOIN daily_quote_lineage l ON l.code = q.code AND l.trade_date = q.trade_date
                WHERE q.code=? AND q.trade_date <= ?
                ORDER BY q.trade_date DESC
                LIMIT 65
                """,
                (code, cutoff),
            ).fetchall()
        else:
            quotes = conn.execute(
                """
                SELECT q.trade_date, q.open, q.close, q.high, q.low, q.volume, q.amount, q.pct_change,
                       l.ohlcv_source, l.price_adjustment
                FROM daily_quote q
                LEFT JOIN daily_quote_lineage l ON l.code = q.code AND l.trade_date = q.trade_date
                WHERE q.code=?
                ORDER BY q.trade_date DESC
                LIMIT 65
                """,
                (code,),
            ).fetchall()

        quotes = list(reversed(quotes))
        lines.append(f"## {name}（`{code}`）")
        lines.append(f"- 行业：{industry}｜关联板块：{' / '.join(concepts) if concepts else '—'}")

        missing_notes = ["资金流（扶摇外部 API 暂未开放）"]

        if quotes:
            latest = quotes[-1]
            window60 = quotes[-60:]
            sources = list(dict.fromkeys(q[8] for q in window60 if q[8]))
            if len(sources) > 1:
                lines.append(
                    f"- 口径提醒：近60日行情混用多个来源（{'、'.join(sources)}），区间涨跌幅/量能可能受跨源复权或单位差异影响，建议用 `fetch_fuyao.py` 补齐统一口径。"
                )

            closes = [q[2] for q in quotes if q[2] is not None]
            amounts = [q[6] for q in quotes]
            latest_close = latest[2]
            r5 = _calc_return(closes, 5)
            r20 = _calc_return(closes, 20)
            r60 = _calc_return(closes, 60)
            mdd20 = _calc_max_drawdown(closes, 20)
            ma5 = _calc_ma(closes, 5)
            ma20 = _calc_ma(closes, 20)
            ma60 = _calc_ma(closes, 60)
            dev20 = _calc_deviation(latest_close, ma20)
            dev60 = _calc_deviation(latest_close, ma60)
            amt_ratio = _calc_amount_ratio(amounts, 20)

            recent20 = quotes[-20:]
            lows20 = [q[4] for q in recent20 if q[4] is not None]
            highs20 = [q[3] for q in recent20 if q[3] is not None]
            range_text = "—"
            if lows20 and highs20 and latest_close is not None:
                lo20, hi20 = min(lows20), max(highs20)
                if hi20 > lo20:
                    pos_pct = (latest_close - lo20) / (hi20 - lo20) * 100.0
                    range_text = f"[{lo20:.2f}, {hi20:.2f}]（当前位于 {pos_pct:.0f}%）"
                else:
                    range_text = f"[{lo20:.2f}, {hi20:.2f}]"

            src = latest[8] or "未知来源"
            adj = latest[9] or "未知复权"
            lines.append(
                f"- 最新行情（{latest[0]}，`{src}` / `{adj}`）：收盘 **{_fmt_num(latest_close)}**，"
                f"涨跌幅 **{_fmt_num(latest[7], suffix='%')}**，成交量 {_fmt_num(latest[5], 0, '手')}，"
                f"成交额 {_fmt_yi(latest[6])}"
            )
            lines.append(
                f"- 区间走势：5日 {_fmt_num(r5, suffix='%')}｜20日 {_fmt_num(r20, suffix='%')}｜"
                f"60日 {_fmt_num(r60, suffix='%')}｜近20日最大回撤 {_fmt_num(mdd20, suffix='%')}"
            )
            lines.append(
                f"- 均线与位置：MA5 {_fmt_num(ma5)}｜MA20 {_fmt_num(ma20)}（乖离 {_fmt_num(dev20, suffix='%')}）｜"
                f"MA60 {_fmt_num(ma60)}（乖离 {_fmt_num(dev60, suffix='%')}）｜"
                f"量能比(对比20日均额) {_fmt_num(amt_ratio, suffix='x')}｜20日区间 {range_text}"
            )
        else:
            missing_notes.append("日线行情")
            lines.append("- 最新行情：—")

        if cutoff:
            snap = conn.execute(
                """
                SELECT trade_date, pe_ttm, pb, source
                FROM market_snapshot
                WHERE code=? AND trade_date <= ?
                ORDER BY trade_date DESC, fetched_at DESC, id DESC
                LIMIT 1
                """,
                (code, cutoff),
            ).fetchone()
        else:
            snap = conn.execute(
                """
                SELECT trade_date, pe_ttm, pb, source
                FROM market_snapshot
                WHERE code=?
                ORDER BY trade_date DESC, fetched_at DESC, id DESC
                LIMIT 1
                """,
                (code,),
            ).fetchone()

        if snap:
            lines.append(
                f"- 估值快照（{snap[0]}，`{snap[3]}`）：PE-TTM {_fmt_num(snap[1])}｜PB {_fmt_num(snap[2])}"
            )
        else:
            missing_notes.append("估值快照")
            lines.append("- 估值快照：—")

        fin_rows = conn.execute(
            """
            SELECT report_date, revenue, net_profit, eps, roe, gross_margin, debt_ratio
            FROM financial_indicator
            WHERE code=?
            ORDER BY report_date DESC
            LIMIT 4
            """,
            (code,),
        ).fetchall()
        if fin_rows:
            fin = fin_rows[0]
            lines.append(
                f"- 最新财报（{fin[0]}）：营收 {_fmt_yi(fin[1])}｜归母净利 {_fmt_yi(fin[2])}｜"
                f"EPS {_fmt_num(fin[3])}｜ROE {_fmt_num(fin[4], suffix='%')}｜"
                f"毛利率 {_fmt_num(fin[5], suffix='%')}｜负债率 {_fmt_num(fin[6], suffix='%')}"
            )
            if len(fin_rows) > 1:
                trend_parts = [
                    f"{r[0]} 营收{_fmt_yi(r[1])}/净利{_fmt_yi(r[2])}/毛利率{_fmt_num(r[5], suffix='%')}"
                    for r in fin_rows
                ]
                lines.append(f"- 近{len(fin_rows)}期趋势：{' → '.join(trend_parts)}")
        else:
            missing_notes.append("财务指标")
            lines.append("- 最新财报：—")

        notice_rows = conn.execute(
            """
            SELECT publish_time, source, title
            FROM stock_news
            WHERE code=? AND source='同花顺公告'
            ORDER BY publish_time DESC, id DESC
            LIMIT 5
            """,
            (code,),
        ).fetchall()
        news_rows = conn.execute(
            """
            SELECT publish_time, source, title
            FROM stock_news
            WHERE code=? AND COALESCE(source, '') != '同花顺公告'
            ORDER BY publish_time DESC, id DESC
            LIMIT 5
            """,
            (code,),
        ).fetchall()

        if notice_rows:
            lines.append("- 近期公告（最新5条）：")
            for n in notice_rows:
                dt_text = (n[0] or "—")[:10]
                lines.append(f"  - [{dt_text} · {n[1] or '—'}] {n[2]}")
        else:
            missing_notes.append("近期公告")
            lines.append("- 近期公告：—")

        if news_rows:
            lines.append("- 近期新闻（最新5条）：")
            for n in news_rows:
                dt_text = (n[0] or "—")[:10]
                lines.append(f"  - [{dt_text} · {n[1] or '—'}] {n[2]}")
        else:
            missing_notes.append("近期新闻")
            lines.append("- 近期新闻：—")

        lines.append(f"- 缺失提示：{'、'.join(missing_notes)}")
        lines.append("")

    content = "\n".join(lines).rstrip() + "\n"
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(content, encoding="utf-8")
    return content
