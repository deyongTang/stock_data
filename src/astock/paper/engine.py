"""多账户 A 股客观模拟盘核心引擎（纯 Python 标准库）。

铁律保证：
1. 行情权威库（`var/fuyao_prod.db`）强制 `mode=ro` + `PRAGMA query_only=ON` 只读访问；
2. 账本库（`var/paper_ledger.db`）物理隔离，按交易日严格升序逐日事务提交，幂等可补账；
3. 严防未来函数：`as_of = T` 指令仅在下一个交易日（`A_daily`）或后续 5 个交易日窗口（`B_weekly`）生效；
4. 严格 A 股制度：T+1 锁定、科创板 200 股起步 step=1 / 主板 100 股整倍、涨跌停一字板与停牌拒单、
   佣金万 2.5（最低 ¥5）+ 过户费十万分之 1 + 卖出印花税万 5，绝不允许现金透支为负；
5. 单账户收件箱脏文件故障隔离，绝不中断其他账户结算；绝不删除或覆盖收件箱内用户/伙伴文件。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

SHANGHAI_TZ = timezone(timedelta(hours=8))

VALID_ACTIONS: frozenset[str] = frozenset({
    "买入建仓",
    "逢低加仓",
    "持有不动",
    "逢高减仓",
    "清仓止损",
    "观望不动",
})
BUY_ACTIONS: frozenset[str] = frozenset({"买入建仓", "逢低加仓"})
SELL_ACTIONS: frozenset[str] = frozenset({"逢高减仓", "清仓止损"})
_VALID_EXTS: frozenset[str] = frozenset({".json", ".md", ".txt"})
_ACCOUNT_ID_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
_CODE_6_RE = re.compile(r"^\d{6}$")
_CODE_SUFFIX_RE = re.compile(r"^(\d{6})\.(SH|SZ|BJ)$", re.IGNORECASE)
_JSON_FENCE_RE = re.compile(r"```[ \t]*json[ \t]*\r?\n(.*?)```", re.IGNORECASE | re.DOTALL)


class PaperError(RuntimeError):
    """模拟盘配置、行情读取或账本结算异常。"""


def _project_root() -> Path:
    return Path(__file__).resolve().parents[3]


def default_paper_config_path() -> Path:
    return _project_root() / "config" / "paper_accounts.json"


def default_paper_schema_path() -> Path:
    return _project_root() / "schema_paper.sql"


def default_paper_ledger_path() -> Path:
    return _project_root() / "var" / "paper_ledger.db"


def default_paper_out_dir() -> Path:
    return _project_root() / "reports" / "paper"


def _now_local() -> str:
    return datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _validate_iso_date(value: Any, field_name: str = "date") -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} 必须是 YYYY-MM-DD 字符串")
    s = value.strip()
    if len(s) != 10:
        raise ValueError(f"{field_name} 格式非法：{value!r}（需 YYYY-MM-DD）")
    try:
        parsed = datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"{field_name} 非合法日历日：{value!r}") from exc
    if parsed.isoformat() != s:
        raise ValueError(f"{field_name} 格式非法：{value!r}")
    return s


def _normalize_code(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"股票代码必须是字符串：{raw!r}")
    s = raw.strip().upper()
    if _CODE_6_RE.match(s):
        return s
    m = _CODE_SUFFIX_RE.match(s)
    if m:
        return m.group(1)
    raise ValueError(f"非法股票代码：{raw!r}")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"JSON 包含非法非有限常量：{token}")


def _to_finite_float(val: Any, field_name: str) -> float | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        raise ValueError(f"{field_name} 不能为布尔值")
    try:
        num = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 非合法数值：{val!r}") from exc
    if not math.isfinite(num):
        raise ValueError(f"{field_name} 必须为有限数值：{val!r}")
    return num


def _to_pos_int(val: Any, field_name: str) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        raise ValueError(f"{field_name} 不能为布尔值")
    try:
        num = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 非合法整数：{val!r}") from exc
    if not math.isfinite(num) or num < 0 or int(num) != num:
        raise ValueError(f"{field_name} 必须为非负整数：{val!r}")
    return int(num)


def load_paper_config(config_path: str | Path | None = None) -> dict[str, Any]:
    """读取并严格校验模拟盘配置及关联监控池。"""
    cfg_file = Path(config_path) if config_path is not None else default_paper_config_path()
    if not cfg_file.is_file():
        raise PaperError(f"模拟盘配置文件不存在：{cfg_file}")
    try:
        raw = json.loads(cfg_file.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
    except (OSError, ValueError) as exc:
        raise PaperError(f"读取模拟盘配置失败：{exc}") from exc

    if not isinstance(raw, dict):
        raise PaperError("模拟盘配置根节点必须为 JSON 对象")

    pool_rel = str(raw.get("pool_config") or "config/watch_pool.json").strip()
    pool_file = Path(pool_rel)
    if not pool_file.is_absolute():
        candidate = cfg_file.resolve().parent.parent / pool_rel
        pool_file = candidate if candidate.is_file() else (_project_root() / pool_rel)
    if not pool_file.is_file():
        raise PaperError(f"监控池配置文件不存在：{pool_file}")

    try:
        pool_raw = json.loads(pool_file.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
    except (OSError, ValueError) as exc:
        raise PaperError(f"读取监控池配置失败：{exc}") from exc

    watch_codes = []
    for c in pool_raw.get("codes") or []:
        norm = _normalize_code(str(c))
        if norm not in watch_codes:
            watch_codes.append(norm)
    if not watch_codes:
        raise PaperError("监控池 codes 不能为空")

    fee_raw = raw.get("fee_rules") or {}
    fee_rules = {
        "commission_rate": float(fee_raw.get("commission_rate", 0.00025)),
        "min_commission": float(fee_raw.get("min_commission", 5.0)),
        "sell_stamp_duty_rate": float(fee_raw.get("sell_stamp_duty_rate", 0.0005)),
        "transfer_fee_rate": float(fee_raw.get("transfer_fee_rate", 0.00001)),
    }

    etf_fee_raw = raw.get("etf_fee_rules") or {}
    etf_fee_rules = {
        "commission_rate": float(etf_fee_raw.get("commission_rate", 0.00025)),
        "min_commission": float(etf_fee_raw.get("min_commission", 5.0)),
        "sell_stamp_duty_rate": float(etf_fee_raw.get("sell_stamp_duty_rate", 0.0)),
        "transfer_fee_rate": float(etf_fee_raw.get("transfer_fee_rate", 0.0)),
    }

    etf_pool_codes: list[str] = []
    etf_meta_by_code: dict[str, dict[str, Any]] = {}
    balanced_benchmark_weights: dict[str, float] = {}
    etf_pool_path_str: str | None = None
    etf_pool_rel = str(raw.get("etf_pool_config") or "").strip()
    if etf_pool_rel:
        etf_pool_file = Path(etf_pool_rel)
        if not etf_pool_file.is_absolute():
            cand_etf = cfg_file.resolve().parent.parent / etf_pool_rel
            etf_pool_file = cand_etf if cand_etf.is_file() else (_project_root() / etf_pool_rel)
        if etf_pool_file.is_file():
            etf_pool_path_str = str(etf_pool_file)
            etf_raw = json.loads(etf_pool_file.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
            for item in etf_raw.get("etfs") or []:
                if not isinstance(item, dict) or not item.get("code"):
                    continue
                ec = _normalize_code(str(item["code"]))
                if ec not in etf_meta_by_code:
                    etf_pool_codes.append(ec)
                    etf_meta_by_code[ec] = {
                        "code": ec,
                        "name": str(item.get("name") or ec).strip(),
                        "asset_class": str(item.get("asset_class") or "").strip(),
                        "t_plus": int(item.get("t_plus", 1)),
                        "limit_pct": float(item.get("limit_pct", 10.0)),
                        "is_qdii": bool(item.get("is_qdii", False)),
                    }
            for k, v in (etf_raw.get("balanced_benchmark_weights") or {}).items():
                balanced_benchmark_weights[_normalize_code(str(k))] = float(v)

    risk_raw = raw.get("risk_limits") or {}
    cutoff_raw = str(risk_raw.get("order_cutoff_time") or "09:25").strip()
    if len(cutoff_raw) != 5 or cutoff_raw[2] != ":" or not (cutoff_raw[:2].isdigit() and cutoff_raw[3:].isdigit()):
        raise PaperError(f"非法 order_cutoff_time：{cutoff_raw!r}（需 HH:MM）")
    hh_i, mm_i = int(cutoff_raw[:2]), int(cutoff_raw[3:])
    if not (0 <= hh_i <= 23 and 0 <= mm_i <= 59):
        raise PaperError(f"非法 order_cutoff_time：{cutoff_raw!r}（需 00:00~23:59）")
    risk_limits = {
        "max_single_weight_pct": float(risk_raw.get("max_single_weight_pct", 40.0)),
        "min_single_weight_pct": float(risk_raw.get("min_single_weight_pct", 10.0)),
        "max_allowed_single_weight_pct": float(risk_raw.get("max_allowed_single_weight_pct", 50.0)),
        "enforce_t_plus_1": bool(risk_raw.get("enforce_t_plus_1", True)),
        "auto_stop_loss": bool(risk_raw.get("auto_stop_loss", True)),
        "enforce_order_cutoff": bool(risk_raw.get("enforce_order_cutoff", False)),
        "order_cutoff_time": cutoff_raw,
    }

    wl_raw = raw.get("watchlist_limits") or {}
    watchlist_limits = {
        "max_personal_codes_per_account": int(wl_raw.get("max_personal_codes_per_account", 5)),
        "max_total_pool_codes": int(wl_raw.get("max_total_pool_codes", 15)),
    }

    default_cash = float(raw.get("default_initial_cash", 200000.0))
    accounts: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for acc in raw.get("accounts") or []:
        if not isinstance(acc, dict):
            raise PaperError("accounts 元素必须为对象")
        aid = str(acc.get("account_id") or "").strip()
        if not _ACCOUNT_ID_RE.match(aid):
            raise PaperError(f"非法 account_id：{aid!r}（仅允许字母/数字/下划线/连字符）")
        if aid in seen_ids:
            raise PaperError(f"重复的 account_id：{aid}")
        seen_ids.add(aid)
        start_date = _validate_iso_date(acc.get("start_date"), f"accounts[{aid}].start_date")
        initial_cash = float(acc.get("initial_cash", default_cash))
        if not math.isfinite(initial_cash) or initial_cash <= 0:
            raise PaperError(f"账户 {aid} initial_cash 必须为正有限数")
        acct_max_w = (
            float(acc["max_single_weight_pct"])
            if acc.get("max_single_weight_pct") is not None
            else None
        )
        accounts.append({
            "account_id": aid,
            "display_name": str(acc.get("display_name") or aid).strip(),
            "owner": str(acc.get("owner") or aid).strip(),
            "track": str(acc.get("track") or "A_daily").strip(),
            "asset_type": str(acc.get("asset_type") or "stock").strip().lower(),
            "max_single_weight_pct": acct_max_w,
            "initial_cash": initial_cash,
            "start_date": start_date,
            "enabled": bool(acc.get("enabled", True)),
            "description": str(acc.get("description") or "").strip(),
        })

    benchmarks: list[dict[str, Any]] = []
    seen_b: set[str] = set()
    for b in raw.get("benchmarks") or []:
        if not isinstance(b, dict):
            continue
        bid = str(b.get("benchmark_id") or "").strip()
        if not bid or bid in seen_b:
            continue
        seen_b.add(bid)
        benchmarks.append({
            "benchmark_id": bid,
            "display_name": str(b.get("display_name") or bid).strip(),
            "type": str(b.get("type") or "").strip(),
            "thscode": str(b.get("thscode") or "").strip().upper() or None,
            "initial_cash": float(b.get("initial_cash", default_cash)),
        })

    return {
        "schema_version": int(raw.get("schema_version", 1)),
        "pool_path": str(pool_file),
        "pool_codes": watch_codes,
        "etf_pool_path": etf_pool_path_str,
        "etf_pool_codes": etf_pool_codes,
        "etf_meta_by_code": etf_meta_by_code,
        "balanced_benchmark_weights": balanced_benchmark_weights,
        "fee_rules": fee_rules,
        "etf_fee_rules": etf_fee_rules,
        "risk_limits": risk_limits,
        "watchlist_limits": watchlist_limits,
        "accounts": accounts,
        "benchmarks": benchmarks,
    }


def _open_market_readonly(market_db: Path) -> sqlite3.Connection:
    resolved = market_db.resolve()
    if not resolved.is_file():
        raise PaperError(f"行情权威库不存在：{resolved}")
    conn = sqlite3.connect(f"file:{resolved}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, col_type: str) -> None:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")


def init_paper_db(db_path: Path, schema_path: Path | None = None) -> sqlite3.Connection:
    """初始化并返回独立模拟盘账本连接（WAL + 外键约束，含无损向后兼容列迁移）。"""
    schema_file = schema_path or default_paper_schema_path()
    if not schema_file.is_file():
        raise PaperError(f"模拟盘 schema 文件不存在：{schema_file}")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(schema_file.read_text(encoding="utf-8"))
    _ensure_column(conn, "paper_account", "max_single_weight_pct", "REAL")
    _ensure_column(conn, "paper_account", "watchlist_json", "TEXT")
    _ensure_column(conn, "paper_account", "watchlist_meta_json", "TEXT")
    _ensure_column(conn, "paper_account", "profile_warnings_json", "TEXT")
    _ensure_column(conn, "paper_account", "initial_positions_cost", "REAL DEFAULT 0.0")
    _ensure_column(conn, "paper_order_batch", "submitted_at", "TEXT")
    _ensure_column(conn, "paper_order_batch", "prompt_version", "TEXT")
    return conn


def _sync_accounts_to_db(conn: sqlite3.Connection, cfg: dict[str, Any]) -> None:
    now = _now_local()
    with conn:
        for acc in cfg["accounts"]:
            existing = conn.execute(
                "SELECT account_id FROM paper_account WHERE account_id=?",
                (acc["account_id"],),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO paper_account (
                        account_id, display_name, owner, track,
                        initial_cash, start_date, enabled, cash, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        acc["account_id"],
                        acc["display_name"],
                        acc["owner"],
                        acc["track"],
                        acc["initial_cash"],
                        acc["start_date"],
                        1 if acc["enabled"] else 0,
                        acc["initial_cash"],
                        now,
                        now,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE paper_account
                    SET display_name=?, owner=?, track=?, enabled=?, updated_at=?
                    WHERE account_id=?
                    """,
                    (
                        acc["display_name"],
                        acc["owner"],
                        acc["track"],
                        1 if acc["enabled"] else 0,
                        now,
                        acc["account_id"],
                    ),
                )


def _should_skip_inbox_file(path: Path) -> bool:
    name = path.name
    if not path.is_file():
        return True
    if name.startswith("."):
        return True
    upper = name.upper()
    if upper.startswith(("TEMPLATE_", "README", "EXAMPLE", "RECEIPTS_", "CLOUD_RECEIPT")):
        return True
    if path.suffix.lower() not in _VALID_EXTS:
        return True
    return False


def _load_cloud_receipts(account_dirs: Sequence[Path]) -> dict[str, dict[str, Any]]:
    """读取可选的 cloud_receipts.json（按 as_of 索引），绑定云端收单时间戳与摘要。"""
    merged: dict[str, dict[str, Any]] = {}
    for acc_dir in account_dirs:
        rpath = acc_dir / "cloud_receipts.json"
        if not rpath.is_file():
            continue
        try:
            raw = json.loads(rpath.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        items = raw.get("receipts") if isinstance(raw, dict) and isinstance(raw.get("receipts"), dict) else raw
        if not isinstance(items, dict):
            continue
        for k, v in items.items():
            if not isinstance(v, dict):
                continue
            as_of_key = str(v.get("as_of") or k).strip()
            if not as_of_key:
                continue
            prev = merged.get(as_of_key)
            if prev is None or str(v.get("received_at") or "") < str(prev.get("received_at") or "9999"):
                merged[as_of_key] = dict(v, as_of=as_of_key)
    return merged


def parse_order_document(
    content: str,
    *,
    suffix: str = ".json",
    watch_pool_codes: Sequence[str] | None = None,
) -> dict[str, Any]:
    """解析并严格校验纯 JSON 或含 ```json 代码块的 Markdown/TXT 挂单文件。"""
    if not isinstance(content, str) or not content.strip():
        raise ValueError("挂单文件内容为空")

    data: Any = None
    ext = suffix.lower()
    if ext == ".json":
        data = json.loads(content, parse_constant=_reject_json_constant)
    else:
        matches = _JSON_FENCE_RE.findall(content)
        last_err: Exception | None = None
        for block in reversed(matches):
            try:
                parsed = json.loads(block.strip(), parse_constant=_reject_json_constant)
                if isinstance(parsed, dict) and "decisions" in parsed:
                    data = parsed
                    break
            except Exception as exc:
                last_err = exc
        if data is None:
            stripped = content.strip()
            if stripped.startswith("{"):
                data = json.loads(stripped, parse_constant=_reject_json_constant)
            else:
                detail = f"（{last_err}）" if last_err else ""
                raise ValueError(f"未找到含 decisions 字段的有效 ```json 代码块{detail}")

    if not isinstance(data, dict):
        raise ValueError("挂单 JSON 根节点必须为对象")

    if not data.get("as_of"):
        raise ValueError("缺少必填字段 as_of")
    as_of = _validate_iso_date(data["as_of"], "as_of")

    decisions_raw = data.get("decisions")
    if not isinstance(decisions_raw, list):
        raise ValueError("decisions 必须为列表")

    pool_set = {str(c).strip() for c in (watch_pool_codes or ())} if watch_pool_codes is not None else None
    seen_codes: set[str] = set()
    decisions: list[dict[str, Any]] = []
    for idx, item in enumerate(decisions_raw):
        if not isinstance(item, dict):
            raise ValueError(f"decisions[{idx}] 必须为对象")
        code = _normalize_code(item.get("code"))
        if code in seen_codes:
            raise ValueError(f"decisions 中存在重复标的：{code}")
        seen_codes.add(code)
        action = str(item.get("action") or "").strip()
        if action not in VALID_ACTIONS:
            raise ValueError(f"decisions[{idx}] ({code}) 非法 action：{action!r}")

        t_low = _to_finite_float(item.get("trigger_price_low"), f"decisions[{idx}].trigger_price_low")
        t_high = _to_finite_float(item.get("trigger_price_high"), f"decisions[{idx}].trigger_price_high")
        tp = _to_finite_float(item.get("take_profit_price"), f"decisions[{idx}].take_profit_price")
        sl = _to_finite_float(item.get("stop_loss_price"), f"decisions[{idx}].stop_loss_price")
        weight = _to_finite_float(item.get("target_weight_pct"), f"decisions[{idx}].target_weight_pct")
        req_shares = _to_pos_int(
            item.get("requested_shares") if item.get("requested_shares") is not None else item.get("shares"),
            f"decisions[{idx}].requested_shares",
        )

        if t_low is not None and t_low <= 0:
            raise ValueError(f"decisions[{idx}] ({code}) trigger_price_low 必须为正数")
        if t_high is not None and t_high <= 0:
            raise ValueError(f"decisions[{idx}] ({code}) trigger_price_high 必须为正数")
        if t_low is not None and t_high is not None and t_low > t_high:
            raise ValueError(f"decisions[{idx}] ({code}) trigger_price_low({t_low}) > trigger_price_high({t_high})")
        if tp is not None and tp <= 0:
            raise ValueError(f"decisions[{idx}] ({code}) take_profit_price 必须为正数")
        if sl is not None and sl <= 0:
            raise ValueError(f"decisions[{idx}] ({code}) stop_loss_price 必须为正数")
        if weight is not None and (weight < 0.0 or weight > 100.0):
            raise ValueError(f"decisions[{idx}] ({code}) target_weight_pct 必须在 [0, 100] 区间内")

        raw_ot = item.get("order_type")
        order_type = str(raw_ot).strip().lower() if raw_ot else None
        out_of_pool = (pool_set is not None) and (code not in pool_set)

        decisions.append({
            "code": code,
            "name": str(item.get("name") or "").strip() or None,
            "action": action,
            "order_type": order_type,
            "trigger_price_low": t_low,
            "trigger_price_high": t_high,
            "take_profit_price": tp,
            "stop_loss_price": sl,
            "target_weight_pct": weight,
            "requested_shares": req_shares,
            "thesis": str(item.get("thesis") or "").strip() or None,
            "out_of_pool": out_of_pool,
        })

    raw_aid = data.get("account_id")
    if raw_aid is not None:
        if not isinstance(raw_aid, str):
            raise ValueError("account_id 必须为字符串")
        doc_aid = raw_aid.strip() or None
        if doc_aid is not None and not _ACCOUNT_ID_RE.match(doc_aid):
            raise ValueError(f"非法 account_id：{doc_aid!r}")
    else:
        doc_aid = None

    return {
        "account_id": doc_aid,
        "as_of": as_of,
        "track": str(data.get("track") or "").strip() or None,
        "model": str(data.get("model") or "").strip() or None,
        "prompt_version": str(data.get("prompt_version") or "").strip() or None,
        "decisions": decisions,
    }


def _record_inbox_error(
    conn: sqlite3.Connection,
    account_id: str,
    source_file: str,
    file_sha256: str,
    error_code: str,
    error_message: str,
) -> None:
    conn.execute(
        """
        INSERT OR IGNORE INTO paper_inbox_error (
            account_id, source_file, file_sha256, error_code, error_message, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (account_id, source_file, file_sha256, error_code, error_message[:500], _now_local()),
    )


def _insert_order_events(
    conn: sqlite3.Connection,
    batch_id: int,
    account_id: str,
    as_of: str,
    decisions: list[dict[str, Any]],
    *,
    default_status: str = "pending",
    default_reason: str | None = None,
) -> None:
    now = _now_local()
    for d in decisions:
        status = default_status
        reason = default_reason
        if default_status == "pending" and d.get("out_of_pool"):
            status = "rejected_out_of_pool"
            reason = "标的不在 watch_pool.json 监控池内"
        conn.execute(
            """
            INSERT INTO paper_order_event (
                batch_id, account_id, as_of, exec_date, code, name, action, order_type,
                trigger_price_low, trigger_price_high, take_profit_price, stop_loss_price,
                target_weight_pct, requested_shares, status, reason, thesis, created_at
            ) VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                batch_id,
                account_id,
                as_of,
                d["code"],
                d.get("name"),
                d["action"],
                d.get("order_type"),
                d.get("trigger_price_low"),
                d.get("trigger_price_high"),
                d.get("take_profit_price"),
                d.get("stop_loss_price"),
                d.get("target_weight_pct"),
                d.get("requested_shares"),
                status,
                reason,
                d.get("thesis"),
                now,
            ),
        )


def _get_last_settled_date(conn: sqlite3.Connection, account_id: str) -> str | None:
    row = conn.execute(
        "SELECT MAX(trade_date) FROM paper_daily_nav WHERE account_id=?",
        (account_id,),
    ).fetchone()
    return row[0] if (row and row[0]) else None


def _ingest_account_inbox(
    conn: sqlite3.Connection,
    account: dict[str, Any],
    inbox_dirs: list[Path],
    watch_pool_codes: Sequence[str],
    *,
    cloud_receipts: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """扫描单个账户的本地+云盘收件箱，隔离坏文件/冲突文件，不触碰源目录任何文件。"""
    aid = account["account_id"]
    acct_track = account["track"]
    stats: dict[str, Any] = {
        "ingested": 0,
        "updated": 0,
        "errors": 0,
        "ignored_settled": 0,
        "rejected_late": 0,
        "missing_synced_asofs": [],
    }
    candidates_by_asof: dict[str, dict[str, dict[str, Any]]] = {}

    for inbox in inbox_dirs:
        if not inbox.is_dir():
            continue
        for fpath in sorted(inbox.iterdir(), key=lambda p: p.name):
            if fpath.is_file() and not fpath.name.startswith(".") and fpath.suffix.lower() in (".gdoc", ".gsheet"):
                sha_gd = hashlib.sha256(f"{fpath.name}:{fpath.stat().st_size}".encode("utf-8")).hexdigest()
                with conn:
                    _record_inbox_error(
                        conn,
                        aid,
                        fpath.name,
                        sha_gd,
                        "unsupported_gdoc",
                        "检测到 Google 文档快捷方式（.gdoc/.gsheet），本地脚本无法读取其正文；请改存为 .md / .txt / .json 纯文本文件上传",
                    )
                stats["errors"] += 1
                continue
            if _should_skip_inbox_file(fpath):
                continue
            try:
                raw_bytes = fpath.read_bytes()
            except OSError as exc:
                sha_err = hashlib.sha256(str(fpath).encode("utf-8")).hexdigest()
                with conn:
                    _record_inbox_error(conn, aid, fpath.name, sha_err, "read_error", str(exc))
                stats["errors"] += 1
                continue

            file_sha = hashlib.sha256(raw_bytes).hexdigest()
            try:
                text = raw_bytes.decode("utf-8")
                parsed = parse_order_document(text, suffix=fpath.suffix, watch_pool_codes=watch_pool_codes)
            except Exception as exc:
                with conn:
                    _record_inbox_error(conn, aid, fpath.name, file_sha, "parse_error", str(exc))
                stats["errors"] += 1
                continue

            doc_aid = parsed.get("account_id")
            if doc_aid is not None and doc_aid != aid:
                with conn:
                    _record_inbox_error(
                        conn,
                        aid,
                        fpath.name,
                        file_sha,
                        "account_id_mismatch",
                        f"指令 JSON 声明的 account_id={doc_aid!r} 与目标账户目录 {aid!r} 不一致，已拒收防串户",
                    )
                stats["errors"] += 1
                continue

            doc_track = parsed.get("track")
            if doc_track is not None and doc_track != acct_track:
                with conn:
                    _record_inbox_error(
                        conn,
                        aid,
                        fpath.name,
                        file_sha,
                        "track_mismatch",
                        f"指令声明赛道 {doc_track!r} 与账户配置赛道 {acct_track!r} 不一致，已拒收",
                    )
                stats["errors"] += 1
                continue

            submitted_at = datetime.fromtimestamp(fpath.stat().st_mtime, tz=SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
            receipt = (cloud_receipts or {}).get(parsed["as_of"])
            if receipt is not None:
                r_sha = str(receipt.get("file_sha256") or "").strip().lower()
                if r_sha and r_sha != file_sha.lower():
                    with conn:
                        _record_inbox_error(
                            conn,
                            aid,
                            fpath.name,
                            file_sha,
                            "receipt_sha_mismatch",
                            f"文件摘要与云端收据不一致（expected={r_sha[:12]}, got={file_sha[:12]}），已拒收",
                        )
                    stats["errors"] += 1
                    continue
                r_time = str(receipt.get("received_at") or "").strip()
                if len(r_time) >= 19:
                    submitted_at = r_time[:19]

            bucket = candidates_by_asof.setdefault(parsed["as_of"], {})
            if file_sha not in bucket:
                bucket[file_sha] = {
                    "source_file": fpath.name,
                    "file_sha256": file_sha,
                    "submitted_at": submitted_at,
                    "parsed": parsed,
                }

    last_settled = _get_last_settled_date(conn, aid)
    now = _now_local()

    # 检测云端已出具收据但本地尚未同步到的订单日期，交由调用方暂停推进 NAV（防永久漏结算）
    missing_synced: list[str] = []
    for r_asof in sorted((cloud_receipts or {}).keys()):
        if r_asof in candidates_by_asof:
            continue
        exists_db = conn.execute(
            "SELECT 1 FROM paper_order_batch WHERE account_id=? AND as_of=?",
            (aid, r_asof),
        ).fetchone()
        if exists_db is not None:
            continue
        if last_settled is None or r_asof >= last_settled:
            missing_synced.append(r_asof)
    stats["missing_synced_asofs"] = missing_synced

    for as_of, sha_map in sorted(candidates_by_asof.items()):
        existing = conn.execute(
            "SELECT batch_id, status, file_sha256 FROM paper_order_batch WHERE account_id=? AND as_of=?",
            (aid, as_of),
        ).fetchone()

        # 已结算的历史批次严格不可篡改
        if existing is not None and existing["status"] == "settled":
            for sha, cand in sha_map.items():
                if sha != existing["file_sha256"]:
                    with conn:
                        _record_inbox_error(
                            conn,
                            aid,
                            cand["source_file"],
                            sha,
                            "ignored_already_settled",
                            f"批次 {as_of} 已结算，拒绝覆盖历史指令",
                        )
                    stats["ignored_settled"] += 1
            continue

        # 同个 as_of 出现多个不同内容的有效文件 -> 记冲突告警，跳过该批次不猜测
        if len(sha_map) > 1:
            names = ", ".join(sorted(c["source_file"] for c in sha_map.values()))
            with conn:
                for sha, cand in sha_map.items():
                    _record_inbox_error(
                        conn,
                        aid,
                        cand["source_file"],
                        sha,
                        "conflicting_orders",
                        f"同一 as_of={as_of} 存在多个内容冲突文件：{names}",
                    )
            stats["errors"] += 1
            continue

        cand = next(iter(sha_map.values()))
        parsed = cand["parsed"]
        file_sha = cand["file_sha256"]
        source_file = cand["source_file"]
        submitted_at = cand["submitted_at"]
        prompt_ver = parsed.get("prompt_version")

        # 迟到补录防护（早于账户已结算最新日，禁止事后补录未来函数单）
        if existing is None and last_settled is not None and as_of < last_settled:
            with conn:
                cur = conn.execute(
                    """
                    INSERT INTO paper_order_batch (
                        account_id, as_of, track, model, prompt_version, source_file, file_sha256,
                        submitted_at, status, message, ingested_at, settled_date
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'rejected_late', ?, ?, NULL)
                    """,
                    (
                        aid,
                        as_of,
                        acct_track,
                        parsed.get("model"),
                        prompt_ver,
                        source_file,
                        file_sha,
                        submitted_at,
                        f"指令日 {as_of} 早于账户最新结算日 {last_settled}，拒绝事后补录",
                        now,
                    ),
                )
                _insert_order_events(
                    conn,
                    cur.lastrowid,
                    aid,
                    as_of,
                    parsed["decisions"],
                    default_status="rejected_late",
                    default_reason=f"指令日 {as_of} 早于最新结算日 {last_settled}",
                )
            stats["rejected_late"] += 1
            continue

        if existing is not None:
            if existing["file_sha256"] == file_sha:
                continue
            if existing["status"] == "pending":
                touched_ev = conn.execute(
                    """
                    SELECT 1 FROM paper_order_event
                    WHERE batch_id=? AND (status != 'pending' OR exec_date IS NOT NULL)
                    LIMIT 1
                    """,
                    (existing["batch_id"],),
                ).fetchone()
                has_trade = conn.execute(
                    """
                    SELECT 1 FROM paper_trade t
                    JOIN paper_order_event e ON t.event_id = e.event_id
                    WHERE e.batch_id=?
                    LIMIT 1
                    """,
                    (existing["batch_id"],),
                ).fetchone()
                if touched_ev is not None or has_trade is not None:
                    with conn:
                        _record_inbox_error(
                            conn,
                            aid,
                            source_file,
                            file_sha,
                            "ignored_in_progress_batch",
                            f"批次 {as_of} 已进入撮合/存在执行记录，拒绝覆写以防重复成交与盘后篡改",
                        )
                    stats["ignored_settled"] += 1
                    continue
                with conn:
                    conn.execute("DELETE FROM paper_order_event WHERE batch_id=?", (existing["batch_id"],))
                    conn.execute(
                        """
                        UPDATE paper_order_batch
                        SET track=?, model=?, prompt_version=?, source_file=?, file_sha256=?,
                            submitted_at=?, message=?, ingested_at=?
                        WHERE batch_id=?
                        """,
                        (
                            acct_track,
                            parsed.get("model"),
                            prompt_ver,
                            source_file,
                            file_sha,
                            submitted_at,
                            "updated_pending",
                            now,
                            existing["batch_id"],
                        ),
                    )
                    _insert_order_events(conn, existing["batch_id"], aid, as_of, parsed["decisions"])
                stats["updated"] += 1
            continue

        with conn:
            cur = conn.execute(
                """
                INSERT INTO paper_order_batch (
                    account_id, as_of, track, model, prompt_version, source_file, file_sha256,
                    submitted_at, status, message, ingested_at, settled_date
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL, ?, NULL)
                """,
                (
                    aid,
                    as_of,
                    acct_track,
                    parsed.get("model"),
                    prompt_ver,
                    source_file,
                    file_sha,
                    submitted_at,
                    now,
                ),
            )
            _insert_order_events(conn, cur.lastrowid, aid, as_of, parsed["decisions"])
        stats["ingested"] += 1

    return stats


def _is_weekly_track(track: str | None) -> bool:
    return (track or "") in ("B_weekly", "C_etf_weekly")


def _lot_rules(code: str, *, is_etf: bool = False) -> tuple[int, int]:
    """返回 (最小买入股数/份数, 步长)：ETF 统一 100/100（含 588000）；科创板个股 200/1；其余 A 股 100/100。"""
    if is_etf:
        return 100, 100
    if code.startswith("688"):
        return 200, 1
    return 100, 100


def _round_down_buy_lot(shares: int, min_lot: int, step: int) -> int:
    if shares < min_lot:
        return 0
    return min_lot + ((shares - min_lot) // step) * step


def _round_down_step(shares: int, step: int) -> int:
    if shares <= 0:
        return 0
    return (shares // step) * step


def _limit_ratio(code: str, name: str, *, etf_limit_pct: float | None = None) -> float:
    if etf_limit_pct is not None:
        return float(etf_limit_pct) / 100.0
    if "ST" in (name or "").upper():
        return 0.05
    if code.startswith(("688", "300", "301")):
        return 0.20
    if code.startswith(("8", "43", "92")):
        return 0.30
    return 0.10


def _price_limits(
    prev_close: float, code: str, name: str, *, etf_limit_pct: float | None = None
) -> tuple[float, float]:
    ratio = _limit_ratio(code, name, etf_limit_pct=etf_limit_pct)
    digits = 3 if etf_limit_pct is not None else 2
    return round(prev_close * (1.0 + ratio), digits), round(prev_close * (1.0 - ratio), digits)


def _calc_buy_fees(gross: float, fee_rules: dict[str, float]) -> tuple[float, float, float, float]:
    comm = max(fee_rules["min_commission"], round(gross * fee_rules["commission_rate"], 2))
    stamp = 0.0
    transfer = round(gross * fee_rules["transfer_fee_rate"], 2)
    total = round(comm + stamp + transfer, 2)
    return comm, stamp, transfer, total


def _calc_sell_fees(gross: float, fee_rules: dict[str, float]) -> tuple[float, float, float, float]:
    comm = max(fee_rules["min_commission"], round(gross * fee_rules["commission_rate"], 2))
    stamp = round(gross * fee_rules["sell_stamp_duty_rate"], 2)
    transfer = round(gross * fee_rules["transfer_fee_rate"], 2)
    total = round(comm + stamp + transfer, 2)
    return comm, stamp, transfer, total


def _load_market_snapshot(
    market_conn: sqlite3.Connection,
    pool_codes: Sequence[str],
    index_codes: Sequence[str],
    target_date: str | None = None,
) -> dict[str, Any]:
    names: dict[str, str] = {}
    for code in pool_codes:
        row = market_conn.execute("SELECT name FROM fuyao_stock_basic WHERE code=?", (code,)).fetchone()
        names[code] = str(row["name"]) if (row and row["name"]) else code

    quotes: dict[tuple[str, str], dict[str, Any]] = {}
    all_dates_set: set[str] = set()
    placeholders = ",".join("?" for _ in pool_codes)
    if target_date:
        q_rows = market_conn.execute(
            f"""
            SELECT code, trade_date, open, close, high, low, volume_shares, amount_yuan, change
            FROM fuyao_daily_quote
            WHERE code IN ({placeholders}) AND trade_date <= ?
              AND open > 0 AND high > 0 AND low > 0 AND close > 0
            ORDER BY trade_date ASC
            """,
            (*pool_codes, target_date),
        ).fetchall()
    else:
        q_rows = market_conn.execute(
            f"""
            SELECT code, trade_date, open, close, high, low, volume_shares, amount_yuan, change
            FROM fuyao_daily_quote
            WHERE code IN ({placeholders})
              AND open > 0 AND high > 0 AND low > 0 AND close > 0
            ORDER BY trade_date ASC
            """,
            tuple(pool_codes),
        ).fetchall()

    for r in q_rows:
        d = r["trade_date"]
        c = r["code"]
        all_dates_set.add(d)
        quotes[(c, d)] = dict(r)

    index_closes: dict[tuple[str, str], float] = {}
    for ths in index_codes:
        if target_date:
            i_rows = market_conn.execute(
                """
                SELECT trade_date, close FROM fuyao_index_quote
                WHERE thscode=? AND trade_date <= ? AND close > 0
                ORDER BY trade_date ASC
                """,
                (ths, target_date),
            ).fetchall()
        else:
            i_rows = market_conn.execute(
                """
                SELECT trade_date, close FROM fuyao_index_quote
                WHERE thscode=? AND close > 0
                ORDER BY trade_date ASC
                """,
                (ths,),
            ).fetchall()
        for r in i_rows:
            index_closes[(ths, r["trade_date"])] = float(r["close"])

    trading_dates = sorted(all_dates_set)
    # 预计算每只股票截至任意交易日的最近有效收盘价，方便停牌估值与 prev_close 获取
    closes_by_code: dict[str, dict[str, float]] = {c: {} for c in pool_codes}
    for c in pool_codes:
        last_px: float | None = None
        for d in trading_dates:
            bar = quotes.get((c, d))
            if bar is not None:
                last_px = float(bar["close"])
            if last_px is not None:
                closes_by_code[c][d] = last_px

    corp_actions: dict[tuple[str, str], dict[str, float]] = {}
    try:
        ca_rows = market_conn.execute(
            f"""
            SELECT code, ex_date, dividend_per_share, per_share_bonus
            FROM fuyao_corporate_action
            WHERE code IN ({placeholders})
            """,
            tuple(pool_codes),
        ).fetchall()
        for r in ca_rows:
            dps = float(r["dividend_per_share"] or 0.0)
            bonus = float(r["per_share_bonus"] or 0.0)
            if dps > 0 or bonus > 0:
                corp_actions[(str(r["code"]), str(r["ex_date"]))] = {
                    "dividend_per_share": max(0.0, dps),
                    "per_share_bonus": max(0.0, bonus),
                }
    except sqlite3.OperationalError:
        pass

    return {
        "names": names,
        "trading_dates": trading_dates,
        "quotes": quotes,
        "closes_by_code": closes_by_code,
        "index_closes": index_closes,
        "corp_actions": corp_actions,
    }


def _load_active_pool_meta(
    active_pool_path: Path | None,
    fallback_codes: Sequence[str],
) -> dict[str, Any]:
    if active_pool_path is not None and active_pool_path.is_file():
        raw = json.loads(active_pool_path.read_text(encoding="utf-8"))
        codes = [_normalize_code(str(c)) for c in (raw.get("codes") or [])]
        base_codes = [_normalize_code(str(c)) for c in (raw.get("base_codes") or fallback_codes)]
        holding_only = {_normalize_code(str(c)) for c in (raw.get("holding_only_codes") or [])}
        active_codes_raw = raw.get("active_codes")
        if active_codes_raw:
            active_equal_codes = [_normalize_code(str(c)) for c in active_codes_raw if _normalize_code(str(c)) not in holding_only]
        else:
            active_equal_codes = [c for c in codes if c not in holding_only]
        if not codes:
            codes = list(fallback_codes)
        if not active_equal_codes:
            active_equal_codes = list(base_codes)
        return {
            "codes": codes,
            "base_codes": base_codes,
            "active_equal_codes": active_equal_codes,
            "holding_only_codes": holding_only,
            "account_profiles": raw.get("account_profiles") or {},
            "source_path": str(active_pool_path),
        }
    fb = list(fallback_codes)
    return {
        "codes": fb,
        "base_codes": fb,
        "active_equal_codes": fb,
        "holding_only_codes": set(),
        "account_profiles": {},
        "source_path": None,
    }


def _load_etf_market_snapshot(
    etf_conn: sqlite3.Connection,
    etf_codes: Sequence[str],
    target_date: str | None = None,
) -> dict[str, Any]:
    names: dict[str, str] = {}
    etf_meta: dict[str, dict[str, Any]] = {}
    if not etf_codes:
        return {"names": names, "trading_dates": [], "quotes": {}, "closes_by_code": {}, "index_closes": {}, "etf_meta": etf_meta}

    for code in etf_codes:
        row = etf_conn.execute(
            "SELECT code, name, t_plus, limit_pct, asset_class, is_qdii FROM etf_basic WHERE code=?",
            (code,),
        ).fetchone()
        if row:
            names[code] = str(row["name"] or code)
            etf_meta[code] = {
                "code": code,
                "name": names[code],
                "t_plus": int(row["t_plus"] if row["t_plus"] is not None else 1),
                "limit_pct": float(row["limit_pct"] if row["limit_pct"] is not None else 10.0),
                "asset_class": str(row["asset_class"] or ""),
                "is_qdii": bool(row["is_qdii"]),
            }
        else:
            names[code] = code

    quotes: dict[tuple[str, str], dict[str, Any]] = {}
    all_dates_set: set[str] = set()
    ph = ",".join("?" for _ in etf_codes)
    if target_date:
        q_rows = etf_conn.execute(
            f"""
            SELECT code, trade_date, open, close, high, low, volume_shares, amount_yuan, change
            FROM etf_daily_quote
            WHERE code IN ({ph}) AND trade_date <= ?
              AND open > 0 AND high > 0 AND low > 0 AND close > 0
            ORDER BY trade_date ASC
            """,
            (*etf_codes, target_date),
        ).fetchall()
    else:
        q_rows = etf_conn.execute(
            f"""
            SELECT code, trade_date, open, close, high, low, volume_shares, amount_yuan, change
            FROM etf_daily_quote
            WHERE code IN ({ph})
              AND open > 0 AND high > 0 AND low > 0 AND close > 0
            ORDER BY trade_date ASC
            """,
            tuple(etf_codes),
        ).fetchall()
    for r in q_rows:
        d = str(r["trade_date"])
        c = str(r["code"])
        all_dates_set.add(d)
        quotes[(c, d)] = dict(r)

    trading_dates = sorted(all_dates_set)
    closes_by_code: dict[str, dict[str, float]] = {c: {} for c in etf_codes}
    for c in etf_codes:
        last_px: float | None = None
        for d in trading_dates:
            bar = quotes.get((c, d))
            if bar is not None:
                last_px = float(bar["close"])
            if last_px is not None:
                closes_by_code[c][d] = last_px

    corp_actions: dict[tuple[str, str], dict[str, float]] = {}
    try:
        ca_rows = etf_conn.execute(
            f"""
            SELECT code, ex_date, dividend_per_share
            FROM etf_dividend
            WHERE code IN ({ph})
            """,
            tuple(etf_codes),
        ).fetchall()
        for r in ca_rows:
            dps = float(r["dividend_per_share"] or 0.0)
            if dps > 0:
                corp_actions[(str(r["code"]), str(r["ex_date"]))] = {
                    "dividend_per_share": dps,
                    "per_share_bonus": 0.0,
                }
    except sqlite3.OperationalError:
        pass

    return {
        "names": names,
        "trading_dates": trading_dates,
        "quotes": quotes,
        "closes_by_code": closes_by_code,
        "index_closes": {},
        "etf_meta": etf_meta,
        "corp_actions": corp_actions,
    }


def _update_benchmarks(
    conn: sqlite3.Connection,
    cfg: dict[str, Any],
    market: dict[str, Any],
    target_date: str,
    *,
    active_equal_codes: Sequence[str] | None = None,
    etf_market: dict[str, Any] | None = None,
) -> None:
    enabled_accounts = [a for a in cfg["accounts"] if a["enabled"]]
    if not enabled_accounts or not market["trading_dates"]:
        return
    earliest_start = min(a["start_date"] for a in enabled_accounts)
    trading_dates = [d for d in market["trading_dates"] if earliest_start <= d <= target_date]
    if not trading_dates:
        return
    base_date = trading_dates[0]
    pool_codes = list(active_equal_codes) if active_equal_codes else list(cfg["pool_codes"])

    with conn:
        for b in cfg["benchmarks"]:
            bid = b["benchmark_id"]
            b_name = b["display_name"]
            b_type = b["type"]
            if b_type == "equal_weight_pool":
                existing_rows = conn.execute(
                    "SELECT trade_date, nav, max_drawdown_pct FROM paper_benchmark_nav WHERE benchmark_id=? ORDER BY trade_date ASC",
                    (bid,),
                ).fetchall()
                if existing_rows:
                    prev_date = str(existing_rows[-1]["trade_date"])
                    prev_nav = float(existing_rows[-1]["nav"])
                    peak_nav = max(float(r["nav"]) for r in existing_rows)
                    max_dd = min(float(r["max_drawdown_pct"]) for r in existing_rows)
                    new_dates = [d for d in trading_dates if d > prev_date]
                else:
                    prev_date = base_date
                    prev_nav = 1.0
                    peak_nav = 1.0
                    max_dd = 0.0
                    conn.execute(
                        """
                        INSERT INTO paper_benchmark_nav (
                            benchmark_id, trade_date, display_name, bench_type,
                            close_value, nav, daily_return_pct, cum_return_pct, max_drawdown_pct
                        ) VALUES (?, ?, ?, ?, ?, 1.0, 0.0, 0.0, 0.0)
                        ON CONFLICT(benchmark_id, trade_date) DO NOTHING
                        """,
                        (bid, base_date, b_name, b_type, round(float(b["initial_cash"]), 2)),
                    )
                    new_dates = [d for d in trading_dates if d > base_date]

                for d in new_dates:
                    ratios: list[float] = []
                    for c in pool_codes:
                        px_prev = market["closes_by_code"].get(c, {}).get(prev_date)
                        px_cur = market["closes_by_code"].get(c, {}).get(d)
                        if px_prev is not None and px_prev > 0 and px_cur is not None and px_cur > 0:
                            ratios.append(px_cur / px_prev)
                    day_ratio = (sum(ratios) / float(len(ratios))) if ratios else 1.0
                    nav = prev_nav * day_ratio
                    daily_ret = (day_ratio - 1.0) * 100.0
                    cum_ret = (nav - 1.0) * 100.0
                    peak_nav = max(peak_nav, nav)
                    dd = (nav / peak_nav - 1.0) * 100.0 if peak_nav > 0 else 0.0
                    max_dd = min(max_dd, dd)
                    conn.execute(
                        """
                        INSERT INTO paper_benchmark_nav (
                            benchmark_id, trade_date, display_name, bench_type,
                            close_value, nav, daily_return_pct, cum_return_pct, max_drawdown_pct
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(benchmark_id, trade_date) DO NOTHING
                        """,
                        (bid, d, b_name, b_type, round(nav * b["initial_cash"], 2), round(nav, 6), round(daily_ret, 4), round(cum_ret, 4), round(max_dd, 4)),
                    )
                    prev_date = d
                    prev_nav = nav
            elif b_type == "etf_weighted" and etf_market and etf_market.get("trading_dates"):
                weights = cfg.get("balanced_benchmark_weights") or {}
                if not weights:
                    continue
                etf_dates = [d for d in etf_market["trading_dates"] if earliest_start <= d <= target_date]
                if not etf_dates:
                    continue
                e_base_date = etf_dates[0]
                existing_rows = conn.execute(
                    "SELECT trade_date, nav, max_drawdown_pct FROM paper_benchmark_nav WHERE benchmark_id=? ORDER BY trade_date ASC",
                    (bid,),
                ).fetchall()
                if existing_rows:
                    prev_date = str(existing_rows[-1]["trade_date"])
                    prev_nav = float(existing_rows[-1]["nav"])
                    peak_nav = max(float(r["nav"]) for r in existing_rows)
                    max_dd = min(float(r["max_drawdown_pct"]) for r in existing_rows)
                    new_dates = [d for d in etf_dates if d > prev_date]
                else:
                    prev_date = e_base_date
                    prev_nav = 1.0
                    peak_nav = 1.0
                    max_dd = 0.0
                    conn.execute(
                        """
                        INSERT INTO paper_benchmark_nav (
                            benchmark_id, trade_date, display_name, bench_type,
                            close_value, nav, daily_return_pct, cum_return_pct, max_drawdown_pct
                        ) VALUES (?, ?, ?, ?, ?, 1.0, 0.0, 0.0, 0.0)
                        ON CONFLICT(benchmark_id, trade_date) DO NOTHING
                        """,
                        (bid, e_base_date, b_name, b_type, round(float(b["initial_cash"]), 2)),
                    )
                    new_dates = [d for d in etf_dates if d > e_base_date]

                for d in new_dates:
                    w_sum = 0.0
                    r_sum = 0.0
                    for c, w in weights.items():
                        px_prev = etf_market["closes_by_code"].get(c, {}).get(prev_date)
                        px_cur = etf_market["closes_by_code"].get(c, {}).get(d)
                        if px_prev is not None and px_prev > 0 and px_cur is not None and px_cur > 0 and w > 0:
                            r_sum += w * (px_cur / px_prev)
                            w_sum += w
                    day_ratio = (r_sum / w_sum) if w_sum > 0 else 1.0
                    nav = prev_nav * day_ratio
                    daily_ret = (day_ratio - 1.0) * 100.0
                    cum_ret = (nav - 1.0) * 100.0
                    peak_nav = max(peak_nav, nav)
                    dd = (nav / peak_nav - 1.0) * 100.0 if peak_nav > 0 else 0.0
                    max_dd = min(max_dd, dd)
                    conn.execute(
                        """
                        INSERT INTO paper_benchmark_nav (
                            benchmark_id, trade_date, display_name, bench_type,
                            close_value, nav, daily_return_pct, cum_return_pct, max_drawdown_pct
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(benchmark_id, trade_date) DO NOTHING
                        """,
                        (bid, d, b_name, b_type, round(nav * b["initial_cash"], 2), round(nav, 6), round(daily_ret, 4), round(cum_ret, 4), round(max_dd, 4)),
                    )
                    prev_date = d
                    prev_nav = nav
            elif b_type == "index" and b.get("thscode"):
                ths = b["thscode"]
                base_close = market["index_closes"].get((ths, base_date))
                if base_close is None or base_close <= 0:
                    continue
                prev_nav = 1.0
                peak_nav = 1.0
                max_dd = 0.0
                last_close = base_close
                for idx, d in enumerate(trading_dates):
                    cur_close = market["index_closes"].get((ths, d))
                    if cur_close is not None and cur_close > 0:
                        last_close = cur_close
                    nav = last_close / base_close
                    if idx == 0:
                        nav = 1.0
                    daily_ret = (nav / prev_nav - 1.0) * 100.0 if (idx > 0 and prev_nav > 0) else 0.0
                    cum_ret = (nav - 1.0) * 100.0
                    peak_nav = max(peak_nav, nav)
                    dd = (nav / peak_nav - 1.0) * 100.0 if peak_nav > 0 else 0.0
                    max_dd = min(max_dd, dd)
                    conn.execute(
                        """
                        INSERT INTO paper_benchmark_nav (
                            benchmark_id, trade_date, display_name, bench_type,
                            close_value, nav, daily_return_pct, cum_return_pct, max_drawdown_pct
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(benchmark_id, trade_date) DO UPDATE SET
                            display_name=excluded.display_name,
                            close_value=excluded.close_value,
                            nav=excluded.nav,
                            daily_return_pct=excluded.daily_return_pct,
                            cum_return_pct=excluded.cum_return_pct,
                            max_drawdown_pct=excluded.max_drawdown_pct
                        """,
                        (bid, d, b_name, b_type, round(last_close, 4), round(nav, 6), round(daily_ret, 4), round(cum_ret, 4), round(max_dd, 4)),
                    )
                    prev_nav = nav
            elif b_type == "etf_weighted" and etf_market and etf_market.get("trading_dates"):
                weights = cfg.get("balanced_benchmark_weights") or {}
                if not weights:
                    continue
                etf_dates = [d for d in etf_market["trading_dates"] if earliest_start <= d <= target_date]
                if not etf_dates:
                    continue
                e_base_date = etf_dates[0]
                existing_rows = conn.execute(
                    "SELECT trade_date, nav, max_drawdown_pct FROM paper_benchmark_nav WHERE benchmark_id=? ORDER BY trade_date ASC",
                    (bid,),
                ).fetchall()
                if existing_rows:
                    prev_date = str(existing_rows[-1]["trade_date"])
                    prev_nav = float(existing_rows[-1]["nav"])
                    peak_nav = max(float(r["nav"]) for r in existing_rows)
                    max_dd = min(float(r["max_drawdown_pct"]) for r in existing_rows)
                    new_dates = [d for d in etf_dates if d > prev_date]
                else:
                    prev_date = e_base_date
                    prev_nav = 1.0
                    peak_nav = 1.0
                    max_dd = 0.0
                    conn.execute(
                        """
                        INSERT INTO paper_benchmark_nav (
                            benchmark_id, trade_date, display_name, bench_type,
                            close_value, nav, daily_return_pct, cum_return_pct, max_drawdown_pct
                        ) VALUES (?, ?, ?, ?, ?, 1.0, 0.0, 0.0, 0.0)
                        ON CONFLICT(benchmark_id, trade_date) DO NOTHING
                        """,
                        (bid, e_base_date, b_name, b_type, round(float(b["initial_cash"]), 2)),
                    )
                    new_dates = [d for d in etf_dates if d > e_base_date]

                for d in new_dates:
                    w_sum = 0.0
                    r_sum = 0.0
                    for c, w in weights.items():
                        px_prev = etf_market["closes_by_code"].get(c, {}).get(prev_date)
                        px_cur = etf_market["closes_by_code"].get(c, {}).get(d)
                        if px_prev is not None and px_prev > 0 and px_cur is not None and px_cur > 0 and w > 0:
                            r_sum += w * (px_cur / px_prev)
                            w_sum += w
                    day_ratio = (r_sum / w_sum) if w_sum > 0 else 1.0
                    nav = prev_nav * day_ratio
                    daily_ret = (day_ratio - 1.0) * 100.0
                    cum_ret = (nav - 1.0) * 100.0
                    peak_nav = max(peak_nav, nav)
                    dd = (nav / peak_nav - 1.0) * 100.0 if peak_nav > 0 else 0.0
                    max_dd = min(max_dd, dd)
                    conn.execute(
                        """
                        INSERT INTO paper_benchmark_nav (
                            benchmark_id, trade_date, display_name, bench_type,
                            close_value, nav, daily_return_pct, cum_return_pct, max_drawdown_pct
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(benchmark_id, trade_date) DO NOTHING
                        """,
                        (bid, d, b_name, b_type, round(nav * b["initial_cash"], 2), round(nav, 6), round(daily_ret, 4), round(cum_ret, 4), round(max_dd, 4)),
                    )
                    prev_date = d
                    prev_nav = nav


def _settle_account_day(
    conn: sqlite3.Connection,
    account: dict[str, Any],
    trade_date: str,
    prev_trade_date: str | None,
    trading_dates: list[str],
    market: dict[str, Any],
    fee_rules: dict[str, float],
    risk_limits: dict[str, Any],
    *,
    holding_only_codes: set[str] | None = None,
    paused_codes: set[str] | None = None,
    sell_only_codes: set[str] | None = None,
    enabled_codes: set[str] | None = None,
    account_max_weight_pct: float | None = None,
    is_etf: bool = False,
    etf_meta_by_code: dict[str, dict[str, Any]] | None = None,
    ignore_cutoff: bool = False,
) -> dict[str, Any]:
    """在单事务内完成某账户在单个交易日 D 的 T+1 解锁、撮合、账本更新与净值快照。"""
    aid = account["account_id"]
    acct_track = account["track"]
    limit_tol = 0.001 if is_etf else 0.01
    now = _now_local()
    enforce_t1 = bool(risk_limits["enforce_t_plus_1"])
    auto_stop = bool(risk_limits["auto_stop_loss"])
    max_weight_pct = (
        float(account_max_weight_pct)
        if account_max_weight_pct is not None
        else float(risk_limits["max_single_weight_pct"])
    )
    holding_only_set = set(holding_only_codes or ())
    paused_set = set(paused_codes or ())
    sell_only_set = set(sell_only_codes or ())
    etf_meta = etf_meta_by_code or {}
    names = market["names"]
    quotes = market["quotes"]
    closes_by_code = market["closes_by_code"]
    td_index = {d: i for i, d in enumerate(trading_dates)}
    cur_idx = td_index[trade_date]

    trades_done = 0
    expired_batches = 0

    with conn:
        # 1. 盘前 T+1 解锁（所有持仓均为 < trade_date 买入）
        conn.execute(
            "UPDATE paper_position SET sellable_shares = shares, updated_at = ? WHERE account_id = ?",
            (now, aid),
        )

        acc_row = conn.execute("SELECT cash, initial_cash FROM paper_account WHERE account_id=?", (aid,)).fetchone()
        cash = float(acc_row["cash"])
        initial_cash = float(acc_row["initial_cash"])

        pos_rows = conn.execute(
            "SELECT code, name, shares, sellable_shares, avg_cost, last_buy_date FROM paper_position WHERE account_id=?",
            (aid,),
        ).fetchall()
        positions: dict[str, dict[str, Any]] = {r["code"]: dict(r) for r in pos_rows}

        # 1b. 盘前除权除息 / 现金分红与送转股入账（严格幂等，严守复式记账恒等式）
        corp_actions = market.get("corp_actions") or {}
        for c in sorted(positions.keys()):
            pos = positions[c]
            sh_before = int(pos["shares"])
            if sh_before <= 0:
                continue
            ca = corp_actions.get((c, trade_date))
            if not ca:
                continue
            dps = float(ca.get("dividend_per_share") or 0.0)
            per_bonus = float(ca.get("per_share_bonus") or 0.0)
            if dps <= 0 and per_bonus <= 0:
                continue
            already = conn.execute(
                "SELECT 1 FROM paper_corp_action_event WHERE account_id=? AND code=? AND ex_date=?",
                (aid, c, trade_date),
            ).fetchone()
            if already is not None:
                continue

            stock_name = names.get(c) or pos["name"] or c
            old_avg = float(pos["avg_cost"])
            old_sellable = int(pos["sellable_shares"])
            cash_div = round(sh_before * dps, 2) if dps > 0 else 0.0
            bonus_sh = int(math.floor(sh_before * per_bonus)) if per_bonus > 0 else 0
            new_sh = sh_before + bonus_sh
            new_sellable = old_sellable + bonus_sh
            # 送转股按股数摊薄总成本；现金分红记入 realized_pnl，严禁再从 avg_cost 扣除以免双重计入！
            new_avg = (sh_before * old_avg / float(new_sh)) if (bonus_sh > 0 and new_sh > 0) else old_avg

            if cash_div > 0:
                cash = round(cash + cash_div, 2)
                conn.execute(
                    """
                    INSERT INTO paper_trade (
                        event_id, account_id, trade_date, as_of, code, name, side, action,
                        shares, price, gross_amount, commission, stamp_duty, transfer_fee, total_fee,
                        net_cash_delta, avg_cost_before, avg_cost_after, realized_pnl, thesis, created_at
                    ) VALUES (NULL, ?, ?, ?, ?, ?, 'DIVIDEND', '除息分红', 0, ?, ?, 0.0, 0.0, 0.0, 0.0, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        aid, trade_date, trade_date, c, stock_name,
                        round(dps, 4), cash_div, cash_div,
                        round(old_avg, 6), round(old_avg, 6), cash_div,
                        f"除息日 {trade_date} 派现 ¥{dps:.4f}/股", now,
                    ),
                )
            if bonus_sh > 0:
                conn.execute(
                    """
                    INSERT INTO paper_trade (
                        event_id, account_id, trade_date, as_of, code, name, side, action,
                        shares, price, gross_amount, commission, stamp_duty, transfer_fee, total_fee,
                        net_cash_delta, avg_cost_before, avg_cost_after, realized_pnl, thesis, created_at
                    ) VALUES (NULL, ?, ?, ?, ?, ?, 'BONUS', '送转股', ?, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, ?, ?, 0.0, ?, ?)
                    """,
                    (
                        aid, trade_date, trade_date, c, stock_name,
                        bonus_sh, round(old_avg, 6), round(new_avg, 6),
                        f"除权日 {trade_date} 每股送转 {per_bonus:.4f} 股", now,
                    ),
                )
                pos["shares"] = new_sh
                pos["sellable_shares"] = new_sellable
                pos["avg_cost"] = new_avg
                conn.execute(
                    "UPDATE paper_position SET shares=?, sellable_shares=?, avg_cost=?, updated_at=? WHERE account_id=? AND code=?",
                    (new_sh, new_sellable, round(new_avg, 6), now, aid, c),
                )

            conn.execute(
                """
                INSERT INTO paper_corp_action_event (
                    account_id, ex_date, code, name, shares_before,
                    dividend_per_share, per_share_bonus, cash_dividend_yuan, bonus_shares,
                    avg_cost_before, avg_cost_after, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    aid, trade_date, c, stock_name, sh_before,
                    dps, per_bonus, cash_div, bonus_sh,
                    round(old_avg, 6), round(new_avg, 6), now,
                ),
            )

        # 计算盘前 prev_close 与总资产
        def _get_prev_close(c: str) -> float | None:
            if prev_trade_date:
                px = closes_by_code.get(c, {}).get(prev_trade_date)
                if px is not None and px > 0:
                    return px
            bar = quotes.get((c, trade_date))
            if bar and bar.get("change") is not None:
                pc = float(bar["close"]) - float(bar["change"])
                if pc > 0:
                    return pc
            pos = positions.get(c)
            if pos and pos["avg_cost"] > 0:
                return float(pos["avg_cost"])
            return None

        pre_open_mv = 0.0
        for c, pos in positions.items():
            if pos["shares"] > 0:
                pc = _get_prev_close(c)
                if pc is not None:
                    pre_open_mv += pos["shares"] * pc
        pre_open_equity = cash + pre_open_mv

        # 2. 筛选当日生效待执行批次 & 盘前截单门禁 & 清理过期批次（严防未来函数）
        pending_batches = conn.execute(
            "SELECT batch_id, as_of, track, submitted_at FROM paper_order_batch WHERE account_id=? AND status='pending' ORDER BY as_of ASC",
            (aid,),
        ).fetchall()

        enforce_cutoff = bool(risk_limits.get("enforce_order_cutoff", False)) and (not ignore_cutoff)
        cutoff_hhmm = str(risk_limits.get("order_cutoff_time") or "09:25")
        cutoff_str = f"{trade_date} {cutoff_hhmm}:00"

        def _finalize_weekly_batch(
            b_id: int,
            *,
            batch_msg: str,
            hold_reason: str,
            other_reason: str,
        ) -> None:
            nonlocal expired_batches
            conn.execute(
                "UPDATE paper_order_event SET status='no_action', exec_date=?, reason=? "
                "WHERE batch_id=? AND status='pending' AND action='持有不动'",
                (trade_date, hold_reason, b_id),
            )
            conn.execute(
                "UPDATE paper_order_event SET status='expired', exec_date=?, reason=? "
                "WHERE batch_id=? AND status='pending' AND action!='持有不动'",
                (trade_date, other_reason, b_id),
            )
            has_exec = conn.execute(
                "SELECT 1 FROM paper_order_event WHERE batch_id=? AND status IN ('filled', 'auto_stopped') LIMIT 1",
                (b_id,),
            ).fetchone()
            if has_exec is not None:
                conn.execute(
                    "UPDATE paper_order_batch SET status='settled', settled_date=?, message=? WHERE batch_id=?",
                    (trade_date, batch_msg, b_id),
                )
            else:
                conn.execute(
                    "UPDATE paper_order_batch SET status='expired', settled_date=?, message=? WHERE batch_id=?",
                    (trade_date, batch_msg, b_id),
                )
                expired_batches += 1

        active_batch_ids: list[int] = []
        ev_track_map: dict[int, str] = {}
        batch_age_map: dict[int, int] = {}
        eligible_weekly: list[tuple[int, str, str, int]] = []
        for pb in pending_batches:
            b_id = pb["batch_id"]
            b_asof = pb["as_of"]
            track = acct_track
            sub_at = str(pb["submitted_at"] or "").strip()
            if b_asof >= trade_date:
                # 当日或未来盘后指令绝不能在当日撮合
                continue
            if _is_weekly_track(track):
                # 寻找 <= b_asof 的最近交易日索引
                ref_idx = max((i for d, i in td_index.items() if d <= b_asof), default=-1)
                age = (cur_idx - ref_idx) if ref_idx >= 0 else -1
                if ref_idx >= 0 and 1 <= age <= 5:
                    if enforce_cutoff and not sub_at:
                        reason_c = "缺少有效提交时间(submitted_at)，开启截单门禁时拒收"
                        conn.execute(
                            "UPDATE paper_order_batch SET status='rejected_after_cutoff', message=?, settled_date=? WHERE batch_id=?",
                            (reason_c, trade_date, b_id),
                        )
                        conn.execute(
                            "UPDATE paper_order_event SET status='rejected_after_cutoff', exec_date=?, reason=? WHERE batch_id=? AND status='pending'",
                            (trade_date, reason_c, b_id),
                        )
                        expired_batches += 1
                        continue
                    if enforce_cutoff and sub_at > cutoff_str:
                        # 周频指令晚于当日盘前截单线：当日不撮合，顺延至下一交易日
                        continue
                    eligible_weekly.append((b_id, b_asof, track, age))
                else:
                    _finalize_weekly_batch(
                        b_id,
                        batch_msg=f"超过 5 个交易日窗口，于 {trade_date} 过期",
                        hold_reason="每周持有止损观察窗口已结束，未触发止损",
                        other_reason="超过每周指令有效窗口",
                    )
            else:
                # A_daily：仅 as_of == prev_trade_date 生效
                if prev_trade_date is not None and b_asof == prev_trade_date:
                    if enforce_cutoff and (not sub_at or sub_at > cutoff_str):
                        reason_c = (
                            "缺少有效提交时间(submitted_at)，开启截单门禁时拒收"
                            if not sub_at
                            else f"文件提交时间({sub_at})晚于执行日盘前截单线({cutoff_str})，严防盘后偷看行情"
                        )
                        conn.execute(
                            "UPDATE paper_order_batch SET status='rejected_after_cutoff', message=?, settled_date=? WHERE batch_id=?",
                            (reason_c, trade_date, b_id),
                        )
                        conn.execute(
                            "UPDATE paper_order_event SET status='rejected_after_cutoff', exec_date=?, reason=? WHERE batch_id=? AND status='pending'",
                            (trade_date, reason_c, b_id),
                        )
                        expired_batches += 1
                        continue
                    active_batch_ids.append(b_id)
                    ev_track_map[b_id] = "A_daily"
                else:
                    conn.execute(
                        "UPDATE paper_order_batch SET status='expired', message=?, settled_date=? WHERE batch_id=?",
                        (f"错失次日窗口（执行日 {trade_date}，前一日 {prev_trade_date}）", trade_date, b_id),
                    )
                    conn.execute(
                        "UPDATE paper_order_event SET status='expired', exec_date=?, reason=? WHERE batch_id=? AND status='pending'",
                        (trade_date, "错失次日生效窗口", b_id),
                    )
                    expired_batches += 1

        if eligible_weekly:
            # 过滤掉空批次（0 条 pending 事件），严禁空新周批次隐式撤销仍在生效的旧周止损保护
            non_empty_weekly: list[tuple[int, str, str, int]] = []
            for item in eligible_weekly:
                cand_id = item[0]
                pend_cnt = conn.execute(
                    "SELECT COUNT(*) FROM paper_order_event WHERE batch_id=? AND status='pending'",
                    (cand_id,),
                ).fetchone()[0]
                if pend_cnt == 0:
                    conn.execute(
                        "UPDATE paper_order_batch SET status='settled', settled_date=?, message=? WHERE batch_id=?",
                        (trade_date, "空指令批次，不替代有效旧周批次保护", cand_id),
                    )
                else:
                    non_empty_weekly.append(item)
            if non_empty_weekly:
                # pending_batches 已按 as_of ASC 排序；同一交易日仅保留最新有效非空周批次
                newest_id, newest_asof, newest_track, newest_age = non_empty_weekly[-1]
                for old_id, _old_asof, _old_track, _old_age in non_empty_weekly[:-1]:
                    _finalize_weekly_batch(
                        old_id,
                        batch_msg=f"被新周批次 {newest_asof} 替代",
                        hold_reason=f"被新周批次 {newest_asof} 替代，持有观察窗口自然结束",
                        other_reason=f"被新周批次 {newest_asof} 替代而过期",
                    )
                active_batch_ids.append(newest_id)
                ev_track_map[newest_id] = newest_track
                batch_age_map[newest_id] = newest_age

        pending_events: list[dict[str, Any]] = []
        if active_batch_ids:
            ph = ",".join("?" for _ in active_batch_ids)
            ev_rows = conn.execute(
                f"SELECT * FROM paper_order_event WHERE batch_id IN ({ph}) AND status='pending' ORDER BY event_id ASC",
                tuple(active_batch_ids),
            ).fetchall()
            pending_events = [dict(r) for r in ev_rows]

        # 辅助：执行一笔卖出并更新账本
        def _exec_sell(
            ev: dict[str, Any],
            code: str,
            action_label: str,
            fill_price: float,
            fill_shares: int,
            status_label: str = "filled",
            reason_text: str | None = None,
        ) -> None:
            nonlocal cash, trades_done
            pos = positions[code]
            old_shares = int(pos["shares"])
            old_sellable = int(pos["sellable_shares"])
            old_avg = float(pos["avg_cost"])
            gross = round(fill_price * fill_shares, 2)
            comm, stamp, transfer, total_fee = _calc_sell_fees(gross, fee_rules)
            net_delta = round(gross - total_fee, 2)
            realized = round((fill_price - old_avg) * fill_shares - total_fee, 2)

            cash = round(cash + net_delta, 2)
            new_shares = old_shares - fill_shares
            new_sellable = max(0, old_sellable - fill_shares)
            new_avg = old_avg if new_shares > 0 else 0.0
            if new_shares > 0:
                pos["shares"] = new_shares
                pos["sellable_shares"] = new_sellable
                conn.execute(
                    "UPDATE paper_position SET shares=?, sellable_shares=?, updated_at=? WHERE account_id=? AND code=?",
                    (new_shares, new_sellable, now, aid, code),
                )
            else:
                del positions[code]
                conn.execute("DELETE FROM paper_position WHERE account_id=? AND code=?", (aid, code))

            stock_name = names.get(code) or pos["name"] or code
            conn.execute(
                """
                UPDATE paper_order_event
                SET exec_date=?, name=?, status=?, reason=?, fill_price=?, fill_shares=?,
                    gross_amount=?, commission=?, stamp_duty=?, transfer_fee=?, total_fee=?,
                    net_cash_delta=?, realized_pnl=?
                WHERE event_id=?
                """,
                (
                    trade_date, stock_name, status_label, reason_text,
                    round(fill_price, 4), fill_shares, gross, comm, stamp, transfer, total_fee,
                    net_delta, realized, ev["event_id"],
                ),
            )
            conn.execute(
                """
                INSERT INTO paper_trade (
                    event_id, account_id, trade_date, as_of, code, name, side, action,
                    shares, price, gross_amount, commission, stamp_duty, transfer_fee, total_fee,
                    net_cash_delta, avg_cost_before, avg_cost_after, realized_pnl, thesis, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'SELL', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ev["event_id"], aid, trade_date, ev["as_of"], code, stock_name, action_label,
                    fill_shares, round(fill_price, 4), gross, comm, stamp, transfer, total_fee,
                    net_delta, round(old_avg, 4), round(new_avg, 4), realized, ev.get("thesis"), now,
                ),
            )
            trades_done += 1

        def _mark_event(ev_id: int, status: str, reason: str | None, code: str) -> None:
            conn.execute(
                "UPDATE paper_order_event SET exec_date=?, name=COALESCE(name, ?), status=?, reason=? WHERE event_id=?",
                (trade_date, names.get(code, code), status, reason, ev_id),
            )

        # 3. 阶段一：先执行全部卖出与持有不动自动止损（释放可用现金）
        sell_events = sorted(
            [e for e in pending_events if e["action"] in SELL_ACTIONS],
            key=lambda e: (e["code"], e["event_id"]),
        )
        hold_events = [e for e in pending_events if e["action"] in ("持有不动", "观望不动")]
        buy_events = sorted(
            [e for e in pending_events if e["action"] in BUY_ACTIONS],
            key=lambda e: (-(e["target_weight_pct"] or 0.0), e["code"], e["event_id"]),
        )

        sold_codes_by_explicit: set[str] = set()

        for ev in sell_events:
            code = ev["code"]
            name = names.get(code, ev.get("name") or code)
            pos = positions.get(code)
            if not pos or int(pos["shares"]) <= 0:
                _mark_event(ev["event_id"], "skipped_no_position", "当前无持仓", code)
                continue
            sellable = int(pos["sellable_shares"]) if enforce_t1 else int(pos["shares"])
            if sellable <= 0:
                _mark_event(ev["event_id"], "rejected_t_plus_1", "T+1 锁定，当日无可卖股数", code)
                continue

            bar = quotes.get((code, trade_date))
            ev_track = ev_track_map.get(ev["batch_id"]) or acct_track
            ev_age = batch_age_map.get(ev["batch_id"], 5)
            action = ev["action"]
            if bar is None or bar["volume_shares"] is None or bar["volume_shares"] <= 0:
                if _is_weekly_track(ev_track) and action == "清仓止损" and ev_age < 5:
                    _mark_event(ev["event_id"], "pending", f"{trade_date} 停牌或无成交量，周频止损待续挂", code)
                else:
                    _mark_event(ev["event_id"], "suspended", "当日停牌或无成交量", code)
                continue
            prev_close = _get_prev_close(code)
            if prev_close is None or prev_close <= 0:
                _mark_event(ev["event_id"], "rejected_no_prev_close", "缺少前收盘价", code)
                continue
            _, limit_down = _price_limits(
                prev_close, code, name,
                etf_limit_pct=(float(etf_meta[code]["limit_pct"]) if (is_etf and code in etf_meta) else None),
            )
            o_p, h_p, l_p = float(bar["open"]), float(bar["high"]), float(bar["low"])
            if o_p <= limit_down + limit_tol and h_p <= limit_down + limit_tol:
                if _is_weekly_track(ev_track) and action == "清仓止损" and ev_age < 5:
                    _mark_event(ev["event_id"], "pending", f"{trade_date} 一字跌停封死（跌停价 {limit_down:.2f}），周频止损待续挂", code)
                else:
                    _mark_event(ev["event_id"], "limit_down_locked", f"一字跌停封死（跌停价 {limit_down:.2f}）", code)
                continue

            fill_price: float | None = None
            ot = (ev.get("order_type") or "").lower()
            if action == "清仓止损":
                t_low = ev.get("trigger_price_low")
                t_high = ev.get("trigger_price_high")
                sl_p = ev.get("stop_loss_price")
                if ot == "market" or (t_low is None and t_high is None and sl_p is None):
                    fill_price = o_p
                else:
                    stop_p = t_high if t_high is not None else (sl_p if sl_p is not None else t_low)
                    if o_p <= stop_p:
                        fill_price = o_p
                    elif l_p <= stop_p:
                        fill_price = float(stop_p)
                    else:
                        if _is_weekly_track(ev_track):
                            _mark_event(ev["event_id"], "pending", f"{trade_date} 最低价 {l_p:.2f} 未触及止损价 {stop_p:.2f}，待续挂", code)
                        else:
                            _mark_event(ev["event_id"], "unfilled_stop_not_triggered", f"最低价 {l_p:.2f} 未触及止损价 {stop_p:.2f}", code)
                        continue
                fill_shares = sellable
            else:
                # 逢高减仓
                t_low = ev.get("trigger_price_low")
                t_high = ev.get("trigger_price_high")
                tp_p = ev.get("take_profit_price")
                if ot == "market":
                    fill_price = o_p
                else:
                    limit_p = t_low if t_low is not None else (tp_p if tp_p is not None else t_high)
                    if limit_p is None:
                        fill_price = o_p
                    elif o_p >= limit_p:
                        fill_price = o_p
                    elif h_p >= limit_p:
                        fill_price = float(limit_p)
                    else:
                        if _is_weekly_track(ev_track_map.get(ev["batch_id"]) or account["track"]):
                            _mark_event(ev["event_id"], "pending", f"{trade_date} 最高价 {h_p:.2f} 未达减仓价 {limit_p:.2f}，待续挂", code)
                        else:
                            _mark_event(ev["event_id"], "unfilled_price_not_reached", f"最高价 {h_p:.2f} 未达减仓价 {limit_p:.2f}", code)
                        continue

                _, step = _lot_rules(code, is_etf=is_etf)
                req_sh = ev.get("requested_shares")
                tw = ev.get("target_weight_pct")
                if req_sh is not None:
                    fill_shares = min(int(req_sh), sellable)
                elif tw is not None and tw == 0.0:
                    fill_shares = sellable
                elif tw is not None and tw > 0.0:
                    cur_val = int(pos["shares"]) * fill_price
                    target_val = pre_open_equity * (float(tw) / 100.0)
                    excess_val = cur_val - target_val
                    if excess_val <= 0:
                        _mark_event(ev["event_id"], "skipped_already_below_target", "当前仓位已低于目标权重", code)
                        continue
                    desired = int(excess_val // fill_price)
                    fill_shares = min(_round_down_step(desired, step), sellable)
                    if fill_shares <= 0:
                        _mark_event(ev["event_id"], "skipped_below_lot_step", "需减仓股数不足一手", code)
                        continue
                else:
                    half = _round_down_step(sellable // 2, step)
                    fill_shares = half if half > 0 else sellable

            if fill_shares <= 0:
                _mark_event(ev["event_id"], "skipped_zero_shares", "可卖股数为 0", code)
                continue
            _exec_sell(ev, code, action, fill_price, fill_shares, "filled", None)
            sold_codes_by_explicit.add(code)

        # 持有不动自动止损保护 & 观望/持有事件落态
        for ev in hold_events:
            code = ev["code"]
            name = names.get(code, ev.get("name") or code)
            pos = positions.get(code)
            sl_p = ev.get("stop_loss_price")
            if (
                ev["action"] == "持有不动"
                and auto_stop
                and code not in sold_codes_by_explicit
                and pos is not None
                and int(pos["shares"]) > 0
                and sl_p is not None
                and sl_p > 0
            ):
                sellable = int(pos["sellable_shares"]) if enforce_t1 else int(pos["shares"])
                prev_close = _get_prev_close(code)
                ref_close = closes_by_code.get(code, {}).get(ev["as_of"])
                if ref_close is None or ref_close <= 0:
                    ref_close = prev_close
                ev_track = ev_track_map.get(ev["batch_id"]) or acct_track
                ev_age = batch_age_map.get(ev["batch_id"], 5)
                bar = quotes.get((code, trade_date))
                locked_down_hit = False
                if (
                    sellable > 0
                    and prev_close is not None
                    and ref_close is not None
                    and sl_p < ref_close
                    and bar is not None
                    and bar["volume_shares"] is not None
                    and bar["volume_shares"] > 0
                ):
                    _, limit_down = _price_limits(
                        prev_close, code, name,
                        etf_limit_pct=(float(etf_meta[code]["limit_pct"]) if (is_etf and code in etf_meta) else None),
                    )
                    o_p, h_p, l_p = float(bar["open"]), float(bar["high"]), float(bar["low"])
                    is_locked_down = o_p <= limit_down + limit_tol and h_p <= limit_down + limit_tol
                    if is_locked_down and l_p <= sl_p:
                        locked_down_hit = True
                    elif (not is_locked_down) and l_p <= sl_p:
                        stop_fill = o_p if o_p <= sl_p else float(sl_p)
                        _exec_sell(
                            ev,
                            code,
                            "自动止损",
                            stop_fill,
                            sellable,
                            "auto_stopped",
                            f"持有期间跌破止损线 {sl_p:.2f}，自动止损保护成交",
                        )
                        continue
                if _is_weekly_track(ev_track) and ev_age < 5:
                    _mark_event(ev["event_id"], "pending", f"{trade_date} 持有观察中，止损保护 {sl_p:.2f} 持续生效", code)
                    continue
                if locked_down_hit:
                    _mark_event(ev["event_id"], "limit_down_locked", f"跌破止损线 {sl_p:.2f} 但一字跌停封死无法成交", code)
                    continue
            _mark_event(ev["event_id"], "no_action", "按指令保持不动", code)

        # 4. 阶段二：再执行全部买入（受暂停/只卖不买/仅持仓保护/涨停/停牌/手数/单股上限/可用现金约束，绝不透支）
        for ev in buy_events:
            code = ev["code"]
            name = names.get(code, ev.get("name") or code)
            if code in paused_set:
                _mark_event(
                    ev["event_id"],
                    "rejected_paused_in_watchlist",
                    "该标的在自选股中设为「暂停」，禁止新开仓/加仓",
                    code,
                )
                continue
            if code in sell_only_set:
                _mark_event(
                    ev["event_id"],
                    "rejected_sell_only",
                    "该标的在自选股中设为「只卖不买」，禁止新开仓/加仓",
                    code,
                )
                continue
            if code in holding_only_set:
                _mark_event(
                    ev["event_id"],
                    "rejected_holding_only",
                    "该标的已移出自选观察池（仅持仓跟踪，禁止新开仓买入）",
                    code,
                )
                continue
            if enabled_codes is not None and code not in enabled_codes:
                _mark_event(
                    ev["event_id"],
                    "rejected_not_in_account_watchlist",
                    "该标的不在当前账户自选股白名单中，禁止跨户买入",
                    code,
                )
                continue
            bar = quotes.get((code, trade_date))
            if bar is None or bar["volume_shares"] is None or bar["volume_shares"] <= 0:
                _mark_event(ev["event_id"], "suspended", "当日停牌或无成交量", code)
                continue
            prev_close = _get_prev_close(code)
            if prev_close is None or prev_close <= 0:
                _mark_event(ev["event_id"], "rejected_no_prev_close", "缺少前收盘价", code)
                continue
            limit_up, _ = _price_limits(
                prev_close, code, name,
                etf_limit_pct=(float(etf_meta[code]["limit_pct"]) if (is_etf and code in etf_meta) else None),
            )
            o_p, l_p = float(bar["open"]), float(bar["low"])
            if o_p >= limit_up - limit_tol and l_p >= limit_up - limit_tol:
                _mark_event(ev["event_id"], "limit_up_locked", f"一字涨停封死（涨停价 {limit_up:.2f}）", code)
                continue

            ot = (ev.get("order_type") or "").lower()
            t_low = ev.get("trigger_price_low")
            t_high = ev.get("trigger_price_high")
            if ot == "market" or (t_low is None and t_high is None):
                fill_price = o_p
            else:
                limit_p = t_high if t_high is not None else t_low
                if o_p <= limit_p:
                    fill_price = o_p
                elif l_p <= limit_p:
                    fill_price = float(limit_p)
                else:
                    if _is_weekly_track(ev_track_map.get(ev["batch_id"]) or acct_track):
                        _mark_event(ev["event_id"], "pending", f"{trade_date} 最低价 {l_p:.2f} 未触及限价 {limit_p:.2f}，待续挂", code)
                    else:
                        _mark_event(ev["event_id"], "unfilled_price_not_reached", f"最低价 {l_p:.2f} 未触及限价 {limit_p:.2f}", code)
                    continue

            min_lot, step = _lot_rules(code, is_etf=is_etf)
            pos = positions.get(code)
            cur_shares = int(pos["shares"]) if pos else 0
            req_sh = ev.get("requested_shares")
            tw = ev.get("target_weight_pct")

            if req_sh is not None:
                desired_shares = _round_down_buy_lot(int(req_sh), min_lot, step)
                if desired_shares < min_lot:
                    _mark_event(ev["event_id"], "rejected_below_min_lot", f"委托股数 {req_sh} 低于最小买入单位 {min_lot}", code)
                    continue
                min_gross = round(fill_price * min_lot, 2)
                _, _, _, min_fee = _calc_buy_fees(min_gross, fee_rules)
                if min_gross + min_fee > cash + 1e-9:
                    _mark_event(ev["event_id"], "rejected_insufficient_cash", f"可用现金 ¥{cash:.2f} 不足以买入最小单位 {min_lot} 股", code)
                    continue
                max_target_val = pre_open_equity * (max_weight_pct / 100.0)
                cur_val_at_fill = cur_shares * fill_price
                max_add_shares = _round_down_buy_lot(
                    int(max(0.0, max_target_val - cur_val_at_fill) // fill_price),
                    min_lot,
                    step,
                )
                if max_add_shares < min_lot:
                    _mark_event(
                        ev["event_id"],
                        "rejected_weight_cap",
                        f"按成交价 {fill_price:.2f} 计算已达单股上限 {max_weight_pct:.1f}%",
                        code,
                    )
                    continue
                desired_shares = min(desired_shares, max_add_shares)
            else:
                if tw is None or float(tw) <= 0.0:
                    _mark_event(
                        ev["event_id"],
                        "rejected_missing_sizing",
                        "缺少有效 target_weight_pct 或 requested_shares，拒绝静默建仓",
                        code,
                    )
                    continue
                eff_weight = min(float(tw), max_weight_pct)
                target_val = pre_open_equity * (eff_weight / 100.0)
                cur_val = cur_shares * prev_close
                budget = target_val - cur_val
                if budget <= 0:
                    _mark_event(ev["event_id"], "skipped_already_at_target", f"当前持仓已达或超过目标权重 {eff_weight:.1f}%", code)
                    continue
                raw_shares = int(budget // fill_price)
                desired_shares = _round_down_buy_lot(raw_shares, min_lot, step)
                if desired_shares < min_lot:
                    _mark_event(ev["event_id"], "rejected_below_min_lot", f"预算对应股数 {raw_shares} 低于最小买入单位 {min_lot}", code)
                    continue

            # 资金不足时按 lot_step 向下调整，严禁透支负现金
            fill_shares = desired_shares
            final_cost: tuple[float, float, float, float, float] | None = None
            while fill_shares >= min_lot:
                gross = round(fill_price * fill_shares, 2)
                comm, stamp, transfer, total_fee = _calc_buy_fees(gross, fee_rules)
                if gross + total_fee <= cash + 1e-9:
                    final_cost = (gross, comm, stamp, transfer, total_fee)
                    break
                fill_shares -= step

            if final_cost is None or fill_shares < min_lot:
                _mark_event(ev["event_id"], "rejected_insufficient_cash", f"可用现金 ¥{cash:.2f} 不足以买入最小单位 {min_lot} 股", code)
                continue

            gross, comm, stamp, transfer, total_fee = final_cost
            net_delta = -round(gross + total_fee, 2)
            cash = round(cash + net_delta, 2)

            old_avg = float(pos["avg_cost"]) if pos else 0.0
            old_sellable = int(pos["sellable_shares"]) if pos else 0
            new_shares = cur_shares + fill_shares
            new_avg = (cur_shares * old_avg + gross + total_fee) / float(new_shares)
            # ETF 按品种区分 T+0 vs T+1；个股严格 T+1
            is_t0_etf = is_etf and (int((etf_meta.get(code) or {}).get("t_plus", 1)) == 0)
            new_sellable = (old_sellable + fill_shares) if (is_t0_etf or not enforce_t1) else old_sellable

            if pos:
                pos["shares"] = new_shares
                pos["sellable_shares"] = new_sellable
                pos["avg_cost"] = new_avg
                pos["last_buy_date"] = trade_date
                conn.execute(
                    """
                    UPDATE paper_position
                    SET name=?, shares=?, sellable_shares=?, avg_cost=?, last_buy_date=?, updated_at=?
                    WHERE account_id=? AND code=?
                    """,
                    (name, new_shares, new_sellable, round(new_avg, 6), trade_date, now, aid, code),
                )
            else:
                positions[code] = {
                    "code": code,
                    "name": name,
                    "shares": new_shares,
                    "sellable_shares": new_sellable,
                    "avg_cost": new_avg,
                    "last_buy_date": trade_date,
                }
                conn.execute(
                    """
                    INSERT INTO paper_position (
                        account_id, code, name, shares, sellable_shares, avg_cost, last_buy_date, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (aid, code, name, new_shares, new_sellable, round(new_avg, 6), trade_date, now),
                )

            conn.execute(
                """
                UPDATE paper_order_event
                SET exec_date=?, name=?, status='filled', reason=NULL, fill_price=?, fill_shares=?,
                    gross_amount=?, commission=?, stamp_duty=?, transfer_fee=?, total_fee=?,
                    net_cash_delta=?, realized_pnl=0.0
                WHERE event_id=?
                """,
                (
                    trade_date, name, round(fill_price, 4), fill_shares,
                    gross, comm, stamp, transfer, total_fee, net_delta, ev["event_id"],
                ),
            )
            conn.execute(
                """
                INSERT INTO paper_trade (
                    event_id, account_id, trade_date, as_of, code, name, side, action,
                    shares, price, gross_amount, commission, stamp_duty, transfer_fee, total_fee,
                    net_cash_delta, avg_cost_before, avg_cost_after, realized_pnl, thesis, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'BUY', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?)
                """,
                (
                    ev["event_id"], aid, trade_date, ev["as_of"], code, name, ev["action"],
                    fill_shares, round(fill_price, 4), gross, comm, stamp, transfer, total_fee,
                    net_delta, round(old_avg, 4), round(new_avg, 4), ev.get("thesis"), now,
                ),
            )
            trades_done += 1

        # 标记当日已执行批次为 settled（周频轨道 B_weekly / C_etf_weekly 若仍有 pending 续挂事件且未满 5 日则保留待续撮合）
        for b_id in active_batch_ids:
            if _is_weekly_track(ev_track_map.get(b_id)):
                rem = conn.execute(
                    "SELECT COUNT(*) FROM paper_order_event WHERE batch_id=? AND status='pending'",
                    (b_id,),
                ).fetchone()[0]
                if rem > 0:
                    if batch_age_map.get(b_id, 0) >= 5:
                        _finalize_weekly_batch(
                            b_id,
                            batch_msg=f"第 5 个交易日收盘，于 {trade_date} 正常到期",
                            hold_reason="每周持有止损观察窗口已结束，未触发止损",
                            other_reason="每周 5 个交易日窗口到期未成交",
                        )
                    continue
            conn.execute(
                "UPDATE paper_order_batch SET status='settled', settled_date=?, message=? WHERE batch_id=?",
                (trade_date, f"已于 {trade_date} 客观结算", b_id),
            )

        # 5. 盘后市值重估与指标落库
        conn.execute(
            "UPDATE paper_account SET cash=?, updated_at=? WHERE account_id=?",
            (round(cash, 2), now, aid),
        )
        market_value = 0.0
        unrealized = 0.0
        stale_marks: list[tuple[str, str]] = []
        for c, pos in positions.items():
            sh = int(pos["shares"])
            if sh <= 0:
                continue
            c_series = closes_by_code.get(c, {})
            raw_bar = quotes.get((c, trade_date))
            raw_close = float(raw_bar["close"]) if (raw_bar is not None and raw_bar.get("close") is not None) else None
            if raw_close is not None and raw_close > 0:
                mark_px = raw_close
            else:
                prior_q_dates = [
                    d for d in trading_dates
                    if d < trade_date and (c, d) in quotes and quotes[(c, d)].get("close") is not None and float(quotes[(c, d)]["close"]) > 0
                ]
                if prior_q_dates:
                    last_d = prior_q_dates[-1]
                    mark_px = float(quotes[(c, last_d)]["close"])
                    stale_marks.append((c, last_d))
                else:
                    prior_dates = [d for d, px in c_series.items() if d < trade_date and px is not None and px > 0]
                    if prior_dates:
                        last_d = max(prior_dates)
                        mark_px = float(c_series[last_d])
                        stale_marks.append((c, last_d))
                    else:
                        mark_px = float(pos["avg_cost"])
                        stale_marks.append((c, "avg_cost"))
            mv = sh * mark_px
            market_value += mv
            unrealized += (mark_px - float(pos["avg_cost"])) * sh

        market_value = round(market_value, 2)
        total_equity = round(cash + market_value, 2)
        nav = total_equity / initial_cash

        prev_nav_row = conn.execute(
            "SELECT nav, max_drawdown_pct FROM paper_daily_nav WHERE account_id=? AND trade_date < ? ORDER BY trade_date DESC LIMIT 1",
            (aid, trade_date),
        ).fetchone()
        prev_nav = float(prev_nav_row["nav"]) if prev_nav_row else 1.0
        prev_mdd = float(prev_nav_row["max_drawdown_pct"]) if prev_nav_row else 0.0
        peak_row = conn.execute(
            "SELECT MAX(nav) FROM paper_daily_nav WHERE account_id=? AND trade_date < ?",
            (aid, trade_date),
        ).fetchone()
        peak_nav = max(float(peak_row[0]) if (peak_row and peak_row[0] is not None) else 1.0, nav)

        daily_ret = (nav / prev_nav - 1.0) * 100.0 if prev_nav > 0 else 0.0
        cum_ret = (nav - 1.0) * 100.0
        dd = (nav / peak_nav - 1.0) * 100.0 if peak_nav > 0 else 0.0
        max_dd = min(prev_mdd, dd)
        pos_ratio = (market_value / total_equity * 100.0) if total_equity > 0 else 0.0

        agg = conn.execute(
            """
            SELECT COALESCE(SUM(realized_pnl), 0.0),
                   COALESCE(SUM(total_fee), 0.0),
                   SUM(CASE WHEN side IN ('BUY', 'SELL') THEN 1 ELSE 0 END)
            FROM paper_trade WHERE account_id=?
            """,
            (aid,),
        ).fetchone()
        trade_cnt_real = int(agg[2] or 0)

        conn.execute(
            """
            INSERT INTO paper_daily_nav (
                account_id, trade_date, cash, market_value, total_equity, nav,
                daily_return_pct, cum_return_pct, max_drawdown_pct, position_ratio_pct,
                realized_pnl_cum, unrealized_pnl, total_fees_cum, trade_count_cum
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                aid, trade_date, round(cash, 2), market_value, total_equity, round(nav, 6),
                round(daily_ret, 4), round(cum_ret, 4), round(max_dd, 4), round(pos_ratio, 4),
                round(float(agg[0]), 2), round(unrealized, 2), round(float(agg[1]), 2), trade_cnt_real,
            ),
        )

    return {
        "trade_date": trade_date,
        "trades": trades_done,
        "expired_batches": expired_batches,
        "total_equity": total_equity,
        "nav": round(nav, 6),
        "stale_marks": stale_marks,
    }


def _anchor_account_nav(
    conn: sqlite3.Connection,
    account: dict[str, Any],
    trading_dates: list[str],
) -> str | None:
    """若账户尚无净值记录，则在 >= start_date 的首个交易日写入初始锚点 NAV=1.0。"""
    aid = account["account_id"]
    existing = _get_last_settled_date(conn, aid)
    if existing is not None:
        return existing
    eligible = [d for d in trading_dates if d >= account["start_date"]]
    if not eligible:
        return None
    anchor_date = eligible[0]
    init_cash = float(account["initial_cash"])
    with conn:
        conn.execute(
            """
            INSERT INTO paper_daily_nav (
                account_id, trade_date, cash, market_value, total_equity, nav,
                daily_return_pct, cum_return_pct, max_drawdown_pct, position_ratio_pct,
                realized_pnl_cum, unrealized_pnl, total_fees_cum, trade_count_cum
            ) VALUES (?, ?, ?, 0.0, ?, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0)
            """,
            (aid, anchor_date, init_cash, init_cash),
        )
    return anchor_date


def run_paper_trading(
    *,
    config_path: Path,
    market_db_path: Path,
    ledger_db_path: Path,
    out_dir: Path,
    sync_dir: Path | None = None,
    active_pool_path: Path | None = None,
    etf_market_db_path: Path | None = None,
    as_of: str | None = None,
    expected_date: str | None = None,
    init_only: bool = False,
    dry_run: bool = False,
    export_reports: bool = True,
    ignore_cutoff: bool = False,
) -> dict[str, Any]:
    """执行完整多账户模拟盘闭环：校验行情 -> 收件箱扫描 -> 逐日结算 -> 基准对齐 -> 导出与同步。"""
    cfg = load_paper_config(config_path)
    pool_meta = _load_active_pool_meta(active_pool_path, cfg["pool_codes"])
    active_codes = pool_meta["codes"]
    holding_only_set: set[str] = pool_meta["holding_only_codes"]
    if sync_dir is not None and not dry_run:
        sd = Path(sync_dir).expanduser()
        if not sd.is_dir() and not sd.parent.is_dir():
            raise PaperError(f"Google Drive 同步目录未挂载或父目录不存在：{sd}")
    index_codes = [b["thscode"] for b in cfg["benchmarks"] if b.get("type") == "index" and b.get("thscode")]

    market_conn = _open_market_readonly(market_db_path)
    try:
        as_of_norm = _validate_iso_date(as_of, "--as-of") if as_of else None
        market = _load_market_snapshot(market_conn, active_codes, index_codes, target_date=as_of_norm)
    finally:
        market_conn.close()

    # 仅在存在启用 ETF 账户或 etf_weighted 基准且库存在时只读加载独立 ETF 库（保证零破坏兼容既有单测）
    etf_codes = list(cfg.get("etf_pool_codes") or [])
    has_etf_consumer = any(a["enabled"] and a.get("asset_type") == "etf" for a in cfg["accounts"]) or any(
        b.get("type") == "etf_weighted" for b in cfg["benchmarks"]
    )
    eff_etf_db = etf_market_db_path if etf_market_db_path is not None else (_project_root() / "var" / "fuyao_etf.db")
    etf_market: dict[str, Any] | None = None
    if has_etf_consumer and etf_codes and eff_etf_db.is_file():
        etf_conn = _open_market_readonly(eff_etf_db)
        try:
            etf_market = _load_etf_market_snapshot(etf_conn, etf_codes, target_date=as_of_norm)
        finally:
            etf_conn.close()

    if not market["trading_dates"]:
        raise PaperError(f"只读行情库 {market_db_path} 中无监控池有效日线行情")

    latest_market_date = market["trading_dates"][-1]
    if expected_date:
        exp_norm = _validate_iso_date(expected_date, "--expected-date")
        if latest_market_date != exp_norm:
            return {
                "status": "skipped_non_trading_day",
                "latest_market_date": latest_market_date,
                "expected_date": exp_norm,
                "settled_dates": [],
                "accounts": {},
            }

    target_date = as_of_norm or latest_market_date

    # dry_run 模式在内存副本上演练，绝不污染真实账本库
    if dry_run:
        ledger_conn = sqlite3.connect(":memory:")
        ledger_conn.row_factory = sqlite3.Row
        ledger_conn.execute("PRAGMA foreign_keys=ON")
        if ledger_db_path.is_file():
            src_conn = sqlite3.connect(f"file:{ledger_db_path.resolve()}?mode=ro", uri=True)
            try:
                src_conn.backup(ledger_conn)
            finally:
                src_conn.close()
        ledger_conn.executescript(default_paper_schema_path().read_text(encoding="utf-8"))
    else:
        ledger_conn = init_paper_db(ledger_db_path)

    try:
        _sync_accounts_to_db(ledger_conn, cfg)
        enabled_accounts = [a for a in cfg["accounts"] if a["enabled"]]
        account_summaries: dict[str, Any] = {}
        all_settled_dates: list[str] = []

        for acc in enabled_accounts:
            aid = acc["account_id"]
            is_etf_acct = acc.get("asset_type") == "etf"
            if is_etf_acct:
                if etf_market is None or not etf_market.get("trading_dates"):
                    account_summaries[aid] = {
                        "anchored_at": None,
                        "settled_days": 0,
                        "trades": 0,
                        "inbox": {},
                        "skipped": "etf_market_db_unavailable",
                    }
                    continue
                acct_market = etf_market
                acct_pool_codes = etf_codes
                acct_fees = cfg["etf_fee_rules"]
                acct_etf_meta = etf_market.get("etf_meta") or cfg.get("etf_meta_by_code") or {}
            else:
                acct_market = market
                acct_pool_codes = active_codes
                acct_fees = cfg["fee_rules"]
                acct_etf_meta = {}

            anchor = _anchor_account_nav(ledger_conn, acc, acct_market["trading_dates"])
            inbox_dirs = [out_dir / "accounts" / aid / "orders_inbox"]
            if sync_dir is not None:
                inbox_dirs.append(Path(sync_dir).expanduser() / "paper_trading" / "accounts" / aid / "orders_inbox")

            if init_only:
                account_summaries[aid] = {"anchored_at": anchor, "settled_days": 0, "trades": 0, "inbox": {}}
                continue

            cloud_receipts = _load_cloud_receipts([d.parent for d in inbox_dirs])
            inbox_stats = _ingest_account_inbox(
                ledger_conn,
                acc,
                inbox_dirs,
                acct_pool_codes,
                cloud_receipts=cloud_receipts,
            )
            acct_db_row = ledger_conn.execute(
                "SELECT max_single_weight_pct, watchlist_json, watchlist_meta_json FROM paper_account WHERE account_id=?",
                (aid,),
            ).fetchone()
            default_acct_w = (
                float(acc["max_single_weight_pct"])
                if acc.get("max_single_weight_pct") is not None
                else float(cfg["risk_limits"]["max_single_weight_pct"])
            )
            acct_max_w = (
                float(acct_db_row["max_single_weight_pct"])
                if (acct_db_row and acct_db_row["max_single_weight_pct"] is not None)
                else default_acct_w
            )
            acct_enabled_codes: set[str] | None = None
            if (not is_etf_acct) and acct_db_row and acct_db_row["watchlist_json"]:
                try:
                    raw_wl = json.loads(acct_db_row["watchlist_json"])
                    if isinstance(raw_wl, list) and len(raw_wl) > 0:
                        acct_enabled_codes = {_normalize_code(str(c)) for c in raw_wl if c}
                except ValueError:
                    pass
            ap_info = (pool_meta.get("account_profiles") or {}).get(aid) or {}
            acct_paused: set[str] = {_normalize_code(str(c)) for c in (ap_info.get("paused_codes") or [])}
            acct_sell_only: set[str] = {_normalize_code(str(c)) for c in (ap_info.get("sell_only_codes") or [])}
            if acct_db_row and acct_db_row["watchlist_meta_json"]:
                try:
                    raw_meta = json.loads(acct_db_row["watchlist_meta_json"])
                    if isinstance(raw_meta, list):
                        for ent in raw_meta:
                            if not isinstance(ent, dict) or not ent.get("code"):
                                continue
                            mc = _normalize_code(str(ent["code"]))
                            us = str(ent.get("user_status") or "启用").strip()
                            if us == "暂停":
                                acct_paused.add(mc)
                            elif us == "只卖不买":
                                acct_sell_only.add(mc)
                except ValueError:
                    pass
            acct_holding_only = set() if is_etf_acct else holding_only_set
            last_settled = _get_last_settled_date(ledger_conn, aid)
            settled_days = 0
            total_trades = 0
            waiting_for_sync: list[str] = []
            stale_marks_all: list[dict[str, str]] = []
            missing_sync = inbox_stats.get("missing_synced_asofs") or []
            if last_settled is not None:
                unsettled = [d for d in acct_market["trading_dates"] if last_settled < d <= target_date]
                td_pos = {d: i for i, d in enumerate(acct_market["trading_dates"])}
                for d in unsettled:
                    idx = td_pos[d]
                    prev_td = acct_market["trading_dates"][idx - 1] if idx > 0 else None
                    if missing_sync:
                        if (not _is_weekly_track(acc["track"]) and prev_td in missing_sync) or (
                            _is_weekly_track(acc["track"]) and any(m < d for m in missing_sync)
                        ):
                            waiting_for_sync = list(missing_sync)
                            break
                    day_res = _settle_account_day(
                        ledger_conn,
                        acc,
                        d,
                        prev_td,
                        acct_market["trading_dates"],
                        acct_market,
                        acct_fees,
                        cfg["risk_limits"],
                        holding_only_codes=acct_holding_only,
                        paused_codes=acct_paused,
                        sell_only_codes=acct_sell_only,
                        enabled_codes=acct_enabled_codes,
                        account_max_weight_pct=acct_max_w,
                        is_etf=is_etf_acct,
                        etf_meta_by_code=acct_etf_meta,
                        ignore_cutoff=ignore_cutoff,
                    )
                    settled_days += 1
                    total_trades += day_res["trades"]
                    for sc, sref in day_res.get("stale_marks") or []:
                        stale_marks_all.append({"trade_date": d, "code": sc, "ref_date": sref})
                    if d not in all_settled_dates:
                        all_settled_dates.append(d)

            summary_item: dict[str, Any] = {
                "anchored_at": anchor,
                "settled_days": settled_days,
                "trades": total_trades,
                "inbox": inbox_stats,
            }
            if waiting_for_sync:
                summary_item["waiting_for_sync"] = waiting_for_sync
            if stale_marks_all:
                summary_item["stale_marks"] = stale_marks_all
            account_summaries[aid] = summary_item

        _update_benchmarks(
            ledger_conn,
            cfg,
            market,
            target_date,
            active_equal_codes=pool_meta["active_equal_codes"],
            etf_market=etf_market,
        )

        if not dry_run:
            with ledger_conn:
                ledger_conn.execute(
                    """
                    INSERT INTO paper_settle_run (
                        run_at, target_date, settled_dates_json, status, summary_json, message
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _now_local(),
                        target_date,
                        json.dumps(sorted(all_settled_dates), ensure_ascii=False),
                        "init" if init_only else "success",
                        json.dumps(account_summaries, ensure_ascii=False),
                        f"accounts={len(enabled_accounts)}, settled_dates={len(all_settled_dates)}",
                    ),
                )

        export_result = None
        if export_reports and not dry_run:
            from .exporter import export_paper_reports

            export_result = export_paper_reports(
                ledger_conn,
                cfg,
                market,
                target_date,
                out_dir,
                sync_dir=sync_dir,
                active_pool_meta=pool_meta,
                etf_market=etf_market,
            )

        return {
            "status": "dry_run" if dry_run else ("init" if init_only else "success"),
            "target_date": target_date,
            "latest_market_date": latest_market_date,
            "settled_dates": sorted(all_settled_dates),
            "accounts": account_summaries,
            "export": export_result,
        }
    finally:
        ledger_conn.close()


def submit_order_file(
    *,
    config_path: Path,
    account_id: str,
    order_file: Path,
    out_dir: Path,
    sync_dir: Path | None = None,
) -> dict[str, Any]:
    """校验并将挂单文件非破坏性拷入指定账户 orders_inbox/（绝不覆盖不同内容旧文件）。"""
    cfg = load_paper_config(config_path)
    acct_map = {a["account_id"]: a for a in cfg["accounts"]}
    if account_id not in acct_map:
        raise PaperError(f"未知账户：{account_id}")
    if not order_file.is_file():
        raise PaperError(f"挂单文件不存在：{order_file}")

    raw_bytes = order_file.read_bytes()
    parsed = parse_order_document(
        raw_bytes.decode("utf-8"),
        suffix=order_file.suffix,
        watch_pool_codes=cfg["pool_codes"],
    )
    if parsed.get("account_id") and parsed["account_id"] != account_id:
        raise PaperError(
            f"指令文件声明的 account_id={parsed['account_id']!r} 与目标账户 {account_id!r} 不一致"
        )
    if parsed.get("track") and parsed["track"] != acct_map[account_id]["track"]:
        raise PaperError(
            f"指令文件声明的 track={parsed['track']!r} 与目标账户轨道 {acct_map[account_id]['track']!r} 不一致"
        )
    sha = hashlib.sha256(raw_bytes).hexdigest()
    date_tag = parsed["as_of"].replace("-", "")
    ext = order_file.suffix.lower() if order_file.suffix.lower() in _VALID_EXTS else ".json"
    dest_name = f"{date_tag}{ext}"

    destinations = [out_dir / "accounts" / account_id / "orders_inbox"]
    if sync_dir is not None:
        gd_root = Path(sync_dir).expanduser()
        if not gd_root.is_dir() and not gd_root.parent.is_dir():
            raise PaperError(f"Google Drive 目录未挂载：{gd_root}")
        destinations.append(gd_root / "paper_trading" / "accounts" / account_id / "orders_inbox")

    written: list[str] = []
    for inbox in destinations:
        inbox.mkdir(parents=True, exist_ok=True)
        target = inbox / dest_name
        if target.exists():
            if hashlib.sha256(target.read_bytes()).hexdigest() == sha:
                written.append(str(target))
                continue
            target = inbox / f"{date_tag}_{sha[:8]}{ext}"
        tmp = target.with_name(f".{target.name}.tmp.{os.getpid()}")
        tmp.write_bytes(raw_bytes)
        os.replace(tmp, target)
        written.append(str(target))

    return {
        "account_id": account_id,
        "as_of": parsed["as_of"],
        "decisions": len(parsed["decisions"]),
        "file_sha256": sha,
        "written": written,
    }


def get_paper_status(
    *,
    config_path: Path,
    ledger_db_path: Path,
) -> dict[str, Any]:
    """返回各启用账户与基准最新净值状态摘要。"""
    cfg = load_paper_config(config_path)
    if not ledger_db_path.is_file():
        return {"initialized": False, "accounts": [], "benchmarks": []}
    conn = sqlite3.connect(f"file:{ledger_db_path.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    try:
        acc_list = []
        for acc in cfg["accounts"]:
            if not acc["enabled"]:
                continue
            aid = acc["account_id"]
            nav = conn.execute(
                "SELECT * FROM paper_daily_nav WHERE account_id=? ORDER BY trade_date DESC LIMIT 1",
                (aid,),
            ).fetchone()
            pending_cnt = conn.execute(
                "SELECT COUNT(*) FROM paper_order_batch WHERE account_id=? AND status='pending'",
                (aid,),
            ).fetchone()[0]
            err_cnt = conn.execute(
                "SELECT COUNT(*) FROM paper_inbox_error WHERE account_id=?",
                (aid,),
            ).fetchone()[0]
            acc_list.append({
                "account_id": aid,
                "display_name": acc["display_name"],
                "track": acc["track"],
                "latest_date": nav["trade_date"] if nav else None,
                "total_equity": nav["total_equity"] if nav else acc["initial_cash"],
                "nav": nav["nav"] if nav else 1.0,
                "cum_return_pct": nav["cum_return_pct"] if nav else 0.0,
                "max_drawdown_pct": nav["max_drawdown_pct"] if nav else 0.0,
                "pending_batches": int(pending_cnt),
                "inbox_errors": int(err_cnt),
            })

        bench_list = []
        for b in cfg["benchmarks"]:
            row = conn.execute(
                "SELECT * FROM paper_benchmark_nav WHERE benchmark_id=? ORDER BY trade_date DESC LIMIT 1",
                (b["benchmark_id"],),
            ).fetchone()
            if row:
                bench_list.append(dict(row))

        return {"initialized": True, "accounts": acc_list, "benchmarks": bench_list}
    finally:
        conn.close()
