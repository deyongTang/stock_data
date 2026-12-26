"""伙伴自助账户档案（my_profile.txt）解析、动态并集监控池与持仓清仓保护模块。"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Callable, Sequence

from .engine import (
    PaperError,
    _anchor_account_nav,
    _normalize_code,
    _now_local,
    _open_market_readonly,
    _project_root,
    _sync_accounts_to_db,
    init_paper_db,
    load_paper_config,
)

PROFILE_FILENAME = "my_profile.txt"
WATCHLIST_MD_FILENAME = "watchlist.md"
_SPLIT_RE = re.compile(r"[,;，；\s]+")


def default_active_pool_path() -> Path:
    return _project_root() / "var" / "active_watch_pool.json"


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _strip_comment(line: str) -> str:
    return line.split("#", 1)[0].strip()


def _format_cash(val: float) -> str:
    if abs(val - round(val)) < 1e-6:
        return str(int(round(val)))
    return f"{val:.2f}"


def render_default_profile(
    *,
    initial_cash: float,
    max_single_weight_pct: float,
    base_codes: Sequence[str],
    min_single_weight_pct: float = 10.0,
    max_allowed_single_weight_pct: float = 50.0,
    max_personal_codes: int = 5,
    max_total_codes: int = 15,
) -> str:
    """生成清晰易懂的默认 my_profile.txt 模板（仅缺失时创建，绝不覆盖）。"""
    codes_str = ", ".join(base_codes)
    w_str = _format_cash(max_single_weight_pct)
    lo_s = _format_cash(min_single_weight_pct)
    hi_s = _format_cash(max_allowed_single_weight_pct)
    return (
        "# 模拟盘账户自助配置（伙伴仅修改本文件；下个交易日 19:00 自动生效）\n"
        "# 涉及变更交易规则、重置本金或超额加股等大变更，请联系管理员。\n"
        "\n"
        "# 1. 初始本金（元；仅在账户尚无任何成交记录时生效，开始交易后锁定）\n"
        f"initial_cash = {_format_cash(initial_cash)}\n"
        "\n"
        f"# 2. 单股最大仓位上限（%，允许范围 {lo_s}~{hi_s}，默认 {w_str}）\n"
        f"max_single_weight_pct = {w_str}\n"
        "\n"
        f"# 3. 我的自选股列表（6位A股代码，英文逗号分隔；每人最多在基础池外额外添加 {max_personal_codes} 只，全系统上限 {max_total_codes} 只）\n"
        f"watchlist = {codes_str}\n"
        "\n"
        "# 4. 期初已有持仓（可选，仅账户尚无任何成交记录时生效；格式：代码:股数:成本价，逗号分隔，空仓留空）\n"
        "# 示例：initial_positions = 601225:1000:28.50, 688825:500:36.80\n"
        "initial_positions = \n"
    )


def parse_profile_text(text: str, defaults: dict[str, Any]) -> dict[str, Any]:
    """健壮解析 my_profile.txt，任何非法值均记录 warning 并安全回退，绝不崩溃。"""
    def_cash = float(defaults.get("initial_cash", 200000.0))
    def_weight = float(defaults.get("max_single_weight_pct", 40.0))
    min_weight = float(defaults.get("min_single_weight_pct", 10.0))
    max_weight = float(defaults.get("max_allowed_single_weight_pct", 50.0))
    def_watchlist = [str(c).strip() for c in (defaults.get("base_codes") or []) if str(c).strip()]

    kv: dict[str, str] = {}
    warnings: list[str] = []

    for lineno, raw_line in enumerate((text or "").replace("\r\n", "\n").splitlines(), start=1):
        cleaned = _strip_comment(raw_line)
        if not cleaned:
            continue
        if "=" not in cleaned:
            warnings.append(f"my_profile.txt 第 {lineno} 行缺少 '='，已忽略：{cleaned[:40]}")
            continue
        k, v = cleaned.split("=", 1)
        kv[k.strip().lower()] = v.strip()

    # 1. initial_cash
    initial_cash = def_cash
    initial_cash_explicit = False
    raw_cash = kv.get("initial_cash")
    if raw_cash:
        initial_cash_explicit = True
        try:
            c_val = float(raw_cash.replace(",", "").replace("，", ""))
            if not math.isfinite(c_val) or c_val <= 0:
                raise ValueError("必须为正有限数")
            initial_cash = round(c_val, 2)
        except ValueError:
            warnings.append(f"initial_cash 非法（{raw_cash!r}），已回退默认值 {def_cash:,.0f}")
            initial_cash = def_cash
            initial_cash_explicit = False

    # 2. max_single_weight_pct
    max_single_weight_pct = def_weight
    raw_w = kv.get("max_single_weight_pct")
    if raw_w:
        try:
            w_val = float(raw_w.replace("%", "").strip())
            if not math.isfinite(w_val):
                raise ValueError("必须为有限数")
            if w_val < min_weight:
                warnings.append(
                    f"max_single_weight_pct={w_val:g}% 低于下限 {min_weight:g}%，已钳制为 {min_weight:g}%"
                )
                w_val = min_weight
            elif w_val > max_weight:
                warnings.append(
                    f"max_single_weight_pct={w_val:g}% 高于上限 {max_weight:g}%，已钳制为 {max_weight:g}%"
                )
                w_val = max_weight
            max_single_weight_pct = round(w_val, 2)
        except ValueError:
            warnings.append(f"max_single_weight_pct 非法（{raw_w!r}），已回退默认值 {def_weight:g}%")
            max_single_weight_pct = def_weight

    # 3. watchlist
    watchlist: list[str] = []
    if "watchlist" in kv:
        raw_wl = kv["watchlist"]
        seen_wl: set[str] = set()
        for tok in _SPLIT_RE.split(raw_wl):
            tok = tok.strip()
            if not tok:
                continue
            try:
                norm = _normalize_code(tok)
            except ValueError:
                warnings.append(f"watchlist 包含非法股票代码 {tok!r}，已跳过")
                continue
            if norm not in seen_wl:
                seen_wl.add(norm)
                watchlist.append(norm)
    else:
        watchlist = list(def_watchlist)

    # 4. initial_positions (CODE:SHARES:COST)
    initial_positions: list[dict[str, Any]] = []
    initial_positions_explicit = False
    raw_pos = kv.get("initial_positions", "")
    if raw_pos.strip():
        initial_positions_explicit = True
        pos_map: dict[str, dict[str, Any]] = {}
        for tok in _SPLIT_RE.split(raw_pos):
            tok = tok.strip()
            if not tok:
                continue
            parts = tok.replace("：", ":").split(":")
            if len(parts) != 3:
                warnings.append(f"initial_positions 条目格式非法（{tok!r}，应为 代码:股数:成本价），已跳过")
                continue
            raw_c, raw_sh, raw_cost = (p.strip() for p in parts)
            try:
                code = _normalize_code(raw_c)
                sh_f = float(raw_sh)
                if not math.isfinite(sh_f) or sh_f <= 0 or int(sh_f) != sh_f:
                    raise ValueError("股数必须为正整数")
                shares = int(sh_f)
                cost = float(raw_cost)
                if not math.isfinite(cost) or cost <= 0:
                    raise ValueError("成本价必须为正有限数")
            except ValueError as exc:
                warnings.append(f"initial_positions 条目非法（{tok!r}：{exc}），已跳过")
                continue
            if code in pos_map:
                warnings.append(f"initial_positions 存在重复标的 {code}，以后者为准")
            pos_map[code] = {"code": code, "shares": shares, "cost": round(cost, 4)}
        initial_positions = list(pos_map.values())

    return {
        "initial_cash": initial_cash,
        "initial_cash_explicit": initial_cash_explicit,
        "max_single_weight_pct": max_single_weight_pct,
        "watchlist": watchlist,
        "initial_positions": initial_positions,
        "initial_positions_explicit": initial_positions_explicit,
        "warnings": warnings,
    }


def _make_default_fuyao_verifier() -> Callable[[str], dict[str, Any] | None]:
    """懒加载 FuyaoClient，按 /api/meta/tickers/search 校验 6 位 A 股代码是否存在。"""
    from astock.sources.fuyao import FuyaoClient, load_api_key, load_base_url, to_thscode

    api_key = load_api_key()
    base_url = load_base_url()
    client = FuyaoClient(api_key=api_key, base_url=base_url)

    def _verify(code: str) -> dict[str, Any] | None:
        data = client.get("/api/meta/tickers/search", params={"q": code, "limit": 5})
        items = data.get("item") or data.get("items") or []
        for item in items:
            if isinstance(item, dict) and str(item.get("ticker", "")).strip() == code:
                name = str(item.get("name") or code).strip()
                return {"code": code, "name": name, "thscode": to_thscode(code)}
        return None

    return _verify


def _render_watchlist_md(
    *,
    generated_at: str,
    base_codes: Sequence[str],
    merged_codes: Sequence[str],
    holding_only_codes: Sequence[str],
    names: dict[str, str],
    code_sources: dict[str, list[str]],
    holding_counts: dict[str, int],
    max_personal_codes: int,
    max_total_codes: int,
    account_profiles: dict[str, dict[str, Any]],
) -> str:
    md = [
        "# 动态监控池汇总清单（自动生成）",
        "",
        f"- **更新时间**：`{generated_at}`",
        f"- **基础池股票数**：{len(base_codes)}｜**活跃观察池股票数**：{len(merged_codes)} / {max_total_codes}（每人额外上限 {max_personal_codes} 只）｜**仅持仓待清仓**：{len(holding_only_codes)}",
        "- **说明**：伙伴仅需编辑各自目录下的 `<账户>.xlsx（配置与自选 Sheet）`；下个交易日 19:00 自动合并拉数并出报告。移出自选但仍有持仓的标的会自动转入「仅持仓待清仓」保护，禁止新开仓但继续更新行情直到清仓。",
        "",
        "| 代码 | 名称 | 来源 | 状态 | 持仓账户数 |",
        "|---|---|---|---|---:|",
    ]
    holding_only_set = set(holding_only_codes)
    ordered = list(merged_codes) + [c for c in holding_only_codes if c not in merged_codes]
    for code in ordered:
        name = names.get(code, code)
        srcs = ", ".join(code_sources.get(code) or []) or "—"
        status = "仅持仓待清仓" if code in holding_only_set else "正常跟踪"
        h_cnt = int(holding_counts.get(code, 0))
        md.append(f"| `{code}` | {name} | {srcs} | {status} | {h_cnt} |")

    md.extend([
        "",
        "## 各账户自助配置摘要",
        "",
        "| 账户 | 生效本金 | 单股上限 | 有效自选股数 | 额外新增数 | 暂停 / 只卖不买 | 锁定状态 | 告警 |",
        "|---|---:|---:|---:|---:|---:|---|---|",
    ])
    for aid, info in account_profiles.items():
        lock_s = "已锁定(已有成交)" if info["locked"] else "未锁定(期初可调)"
        warn_s = f"{len(info['warnings'])} 条" if info["warnings"] else "无"
        p_cnt = len(info.get("paused_codes") or [])
        s_cnt = len(info.get("sell_only_codes") or [])
        md.append(
            f"| `{aid}` | ¥{info['initial_cash']:,.2f} | {info['max_single_weight_pct']:g}% | "
            f"{len(info['effective_watchlist'])} | {info['personal_extra_count']} / {max_personal_codes} | "
            f"{p_cnt} / {s_cnt} | {lock_s} | {warn_s} |"
        )

    any_warn = [(aid, info["warnings"]) for aid, info in account_profiles.items() if info["warnings"]]
    if any_warn:
        md.extend(["", "## 配置解析告警", ""])
        for aid, ws in any_warn:
            for w in ws:
                md.append(f"- `{aid}`：{w}")

    return "\n".join(md) + "\n"


def _load_basic_names(market_db_path: Path | None) -> tuple[dict[str, str], list[str], dict[str, Any]]:
    empty_market: dict[str, Any] = {"names": {}, "trading_dates": [], "quotes": {}, "closes_by_code": {}}
    if market_db_path is None or not market_db_path.is_file():
        return {}, [], empty_market
    conn = _open_market_readonly(market_db_path)
    try:
        names: dict[str, str] = {}
        try:
            for r in conn.execute("SELECT code, name FROM fuyao_stock_basic").fetchall():
                if r["code"]:
                    names[str(r["code"]).strip()] = str(r["name"] or r["code"]).strip()
        except sqlite3.OperationalError:
            pass
        quotes: dict[tuple[str, str], dict[str, Any]] = {}
        closes_by_code: dict[str, dict[str, float]] = {}
        dates_set: set[str] = set()
        try:
            rows = conn.execute(
                """
                SELECT code, trade_date, open, close, high, low, volume_shares, amount_yuan, change
                FROM fuyao_daily_quote WHERE close > 0 ORDER BY trade_date ASC
                """
            ).fetchall()
            for r in rows:
                c = str(r["code"]).strip()
                d = str(r["trade_date"])
                dates_set.add(d)
                quotes[(c, d)] = dict(r)
                closes_by_code.setdefault(c, {})[d] = float(r["close"])
        except sqlite3.OperationalError:
            pass
        trading_dates = sorted(dates_set)
        return names, trading_dates, {
            "names": names,
            "trading_dates": trading_dates,
            "quotes": quotes,
            "closes_by_code": closes_by_code,
        }
    finally:
        conn.close()


def _load_etf_basic_snap(etf_market_db_path: Path | None, etf_codes: Sequence[str]) -> tuple[dict[str, str], list[str], dict[str, Any]]:
    empty_market: dict[str, Any] = {"names": {}, "trading_dates": [], "quotes": {}, "closes_by_code": {}}
    if etf_market_db_path is None or not etf_market_db_path.is_file() or not etf_codes:
        return {}, [], empty_market
    conn = _open_market_readonly(etf_market_db_path)
    try:
        names: dict[str, str] = {}
        try:
            for r in conn.execute("SELECT code, name FROM etf_basic").fetchall():
                if r["code"]:
                    names[str(r["code"]).strip()] = str(r["name"] or r["code"]).strip()
        except sqlite3.OperationalError:
            pass
        quotes: dict[tuple[str, str], dict[str, Any]] = {}
        closes_by_code: dict[str, dict[str, float]] = {}
        dates_set: set[str] = set()
        try:
            ph = ",".join("?" for _ in etf_codes)
            rows = conn.execute(
                f"""
                SELECT code, trade_date, open, close, high, low, volume_shares, amount_yuan, change
                FROM etf_daily_quote WHERE code IN ({ph}) AND close > 0 ORDER BY trade_date ASC
                """,
                tuple(etf_codes),
            ).fetchall()
            for r in rows:
                c = str(r["code"]).strip()
                d = str(r["trade_date"])
                dates_set.add(d)
                quotes[(c, d)] = dict(r)
                closes_by_code.setdefault(c, {})[d] = float(r["close"])
        except sqlite3.OperationalError:
            pass
        t_dates = sorted(dates_set)
        return names, t_dates, {
            "names": names,
            "trading_dates": t_dates,
            "quotes": quotes,
            "closes_by_code": closes_by_code,
        }
    finally:
        conn.close()


def sync_account_profiles(
    *,
    config_path: Path,
    ledger_db_path: Path,
    out_dir: Path,
    market_db_path: Path | None = None,
    etf_market_db_path: Path | None = None,
    sync_dir: Path | None = None,
    active_pool_path: Path | None = None,
    verify_online: bool = False,
    code_verifier: Callable[[str], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """同步各账户 my_profile.txt，执行本金/持仓锁定、额度熔断、验码、清仓保护并生成动态总池与 watchlist.md。"""
    cfg = load_paper_config(config_path)
    pool_file = Path(cfg["pool_path"])
    pool_raw = json.loads(pool_file.read_text(encoding="utf-8"))
    base_codes = list(cfg["pool_codes"])
    base_set = set(base_codes)

    risk_limits = cfg["risk_limits"]
    wl_limits = cfg["watchlist_limits"]
    min_w = float(risk_limits["min_single_weight_pct"])
    max_w = float(risk_limits["max_allowed_single_weight_pct"])
    def_w = float(risk_limits["max_single_weight_pct"])
    max_personal = int(wl_limits["max_personal_codes_per_account"])
    max_total = int(wl_limits["max_total_pool_codes"])

    gd_root: Path | None = None
    if sync_dir is not None:
        sd = Path(sync_dir).expanduser()
        if not sd.is_dir() and not sd.parent.is_dir():
            raise PaperError(f"Google Drive 同步目录未挂载或父目录不存在：{sd}")
        sd.mkdir(exist_ok=True)
        gd_root = sd

    known_names, trading_dates, market_snap = _load_basic_names(market_db_path)
    etf_pool_codes = list(cfg.get("etf_pool_codes") or [])
    eff_etf_db = etf_market_db_path if etf_market_db_path is not None else (_project_root() / "var" / "fuyao_etf.db")
    etf_names, etf_trading_dates, etf_market_snap = _load_etf_basic_snap(eff_etf_db, etf_pool_codes)
    for ec, em in (cfg.get("etf_meta_by_code") or {}).items():
        etf_names.setdefault(ec, str(em.get("name") or ec))
    etf_market_snap["names"] = {**etf_names, **(etf_market_snap.get("names") or {})}
    from .excel_book import export_account_excel, export_leaderboard_excel, read_profile_from_excel

    ledger_conn = init_paper_db(ledger_db_path)
    verifier_fn: Callable[[str], dict[str, Any] | None] | None = code_verifier
    verifier_init_failed: str | None = None
    verify_cache: dict[str, dict[str, Any] | None] = {}

    def _check_code_exists(code: str) -> tuple[bool, str]:
        nonlocal verifier_fn, verifier_init_failed
        if code in known_names:
            return True, known_names[code]
        if not verify_online and code_verifier is None:
            return True, known_names.get(code, code)
        if code in verify_cache:
            hit = verify_cache[code]
            return (True, hit["name"]) if hit else (False, "")
        if verifier_fn is None:
            if verifier_init_failed is not None:
                return False, ""
            try:
                verifier_fn = _make_default_fuyao_verifier()
            except Exception as exc:
                verifier_init_failed = str(exc)
                return False, ""
        try:
            res = verifier_fn(code)
        except Exception:
            verify_cache[code] = None
            return False, ""
        if isinstance(res, dict) and res.get("code"):
            name = str(res.get("name") or code).strip()
            verify_cache[code] = {"code": code, "name": name}
            known_names[code] = name
            return True, name
        verify_cache[code] = None
        return False, ""

    now = _now_local()
    try:
        _sync_accounts_to_db(ledger_conn, cfg)
        enabled_accounts = [a for a in cfg["accounts"] if a["enabled"]]

        # 第一遍：按优先级读取各账户配置（云盘 .xlsx > 本地 .xlsx > 云盘 my_profile.txt > 本地 my_profile.txt > 默认）
        parsed_by_aid: dict[str, dict[str, Any]] = {}
        locked_by_aid: dict[str, bool] = {}
        eff_cash_by_aid: dict[str, float] = {}
        remarks_by_aid: dict[str, dict[str, str]] = {}
        init_pos_applied_by_aid: dict[str, list[dict[str, Any]] | None] = {}

        for acc in enabled_accounts:
            aid = acc["account_id"]
            is_etf_acct = acc.get("asset_type") == "etf"
            acct_base_codes = etf_pool_codes if is_etf_acct else base_codes
            acct_def_w = (
                float(acc["max_single_weight_pct"])
                if acc.get("max_single_weight_pct") is not None
                else def_w
            )
            defaults_map = {
                "initial_cash": float(acc["initial_cash"]),
                "max_single_weight_pct": acct_def_w,
                "min_single_weight_pct": min_w,
                "max_allowed_single_weight_pct": max_w,
                "base_codes": acct_base_codes,
            }
            local_xlsx = out_dir / "accounts" / aid / f"{aid}.xlsx"
            gd_xlsx = (gd_root / "paper_trading" / "accounts" / aid / f"{aid}.xlsx") if gd_root else None
            local_profile = out_dir / "accounts" / aid / PROFILE_FILENAME
            gd_profile = (gd_root / "paper_trading" / "accounts" / aid / PROFILE_FILENAME) if gd_root else None

            if gd_xlsx is not None and gd_xlsx.is_file():
                parsed = read_profile_from_excel(gd_xlsx, defaults_map)
            elif local_xlsx.is_file():
                parsed = read_profile_from_excel(local_xlsx, defaults_map)
            elif gd_profile is not None and gd_profile.is_file():
                profile_text = gd_profile.read_text(encoding="utf-8")
                if not local_profile.is_file() or local_profile.read_text(encoding="utf-8") != profile_text:
                    _atomic_write_text(local_profile, profile_text)
                parsed = parse_profile_text(profile_text, defaults_map)
            elif local_profile.is_file():
                profile_text = local_profile.read_text(encoding="utf-8")
                parsed = parse_profile_text(profile_text, defaults_map)
            else:
                profile_text = render_default_profile(
                    initial_cash=float(acc["initial_cash"]),
                    max_single_weight_pct=acct_def_w,
                    base_codes=acct_base_codes,
                    min_single_weight_pct=min_w,
                    max_allowed_single_weight_pct=max_w,
                    max_personal_codes=max_personal,
                    max_total_codes=max_total,
                )
                _atomic_write_text(local_profile, profile_text)
                parsed = parse_profile_text(profile_text, defaults_map)

            remarks_by_aid[aid] = dict(parsed.get("remarks") or {})
            init_pos_applied_by_aid[aid] = None

            trade_cnt = ledger_conn.execute(
                "SELECT COUNT(*) FROM paper_trade WHERE account_id=?", (aid,)
            ).fetchone()[0]
            settled_cnt = ledger_conn.execute(
                "SELECT COUNT(*) FROM paper_order_batch WHERE account_id=? AND status='settled'", (aid,)
            ).fetchone()[0]
            acc_row = ledger_conn.execute(
                "SELECT initial_cash, cash FROM paper_account WHERE account_id=?", (aid,)
            ).fetchone()
            db_init_cash = float(acc_row["initial_cash"])
            is_locked = (int(trade_cnt) > 0) or (int(settled_cnt) > 0)
            locked_by_aid[aid] = is_locked

            if is_locked:
                if (
                    abs(parsed["initial_cash"] - db_init_cash) > 1e-6
                    or parsed["initial_positions_explicit"]
                ):
                    parsed["warnings"].append("账户已开始交易，本金/期初持仓已锁定，大变更请联系管理员")
                eff_cash_by_aid[aid] = db_init_cash
            else:
                new_init_cash = parsed["initial_cash"]
                pos_list = parsed["initial_positions"]
                if pos_list:
                    pos_cost_sum = round(sum(p["shares"] * p["cost"] for p in pos_list), 2)
                    if new_init_cash - pos_cost_sum < -1e-6:
                        parsed["warnings"].append(
                            f"期初持仓总成本(¥{pos_cost_sum:,.2f})超过初始本金(¥{new_init_cash:,.2f})，已拒绝导入期初持仓"
                        )
                        eff_cash_by_aid[aid] = db_init_cash
                    else:
                        new_cash = round(new_init_cash - pos_cost_sum, 2)
                        with ledger_conn:
                            ledger_conn.execute(
                                """
                                UPDATE paper_account
                                SET initial_cash=?, cash=?, initial_positions_cost=?, updated_at=?
                                WHERE account_id=?
                                """,
                                (new_init_cash, new_cash, pos_cost_sum, now, aid),
                            )
                            ledger_conn.execute("DELETE FROM paper_position WHERE account_id=?", (aid,))
                            for p in pos_list:
                                code = p["code"]
                                name = known_names.get(code, code)
                                ledger_conn.execute(
                                    """
                                    INSERT INTO paper_position (
                                        account_id, code, name, shares, sellable_shares, avg_cost, last_buy_date, updated_at
                                    ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?)
                                    """,
                                    (aid, code, name, p["shares"], p["shares"], p["cost"], now),
                                )
                            nav_rows = ledger_conn.execute(
                                "SELECT trade_date FROM paper_daily_nav WHERE account_id=? ORDER BY trade_date ASC",
                                (aid,),
                            ).fetchall()
                            if len(nav_rows) == 1:
                                ratio = (pos_cost_sum / new_init_cash * 100.0) if new_init_cash > 0 else 0.0
                                ledger_conn.execute(
                                    """
                                    UPDATE paper_daily_nav
                                    SET cash=?, market_value=?, total_equity=?, nav=1.0,
                                        daily_return_pct=0.0, cum_return_pct=0.0, max_drawdown_pct=0.0,
                                        position_ratio_pct=?
                                    WHERE account_id=? AND trade_date=?
                                    """,
                                    (new_cash, pos_cost_sum, new_init_cash, round(ratio, 2), aid, nav_rows[0]["trade_date"]),
                                )
                        init_pos_applied_by_aid[aid] = list(pos_list)
                        eff_cash_by_aid[aid] = new_init_cash
                else:
                    pos_cnt = ledger_conn.execute(
                        "SELECT COUNT(*) FROM paper_position WHERE account_id=?", (aid,)
                    ).fetchone()[0]
                    if int(pos_cnt) == 0 and abs(new_init_cash - db_init_cash) > 1e-6:
                        with ledger_conn:
                            ledger_conn.execute(
                                """
                                UPDATE paper_account
                                SET initial_cash=?, cash=?, initial_positions_cost=0.0, updated_at=?
                                WHERE account_id=?
                                """,
                                (new_init_cash, new_init_cash, now, aid),
                            )
                            nav_rows = ledger_conn.execute(
                                "SELECT trade_date FROM paper_daily_nav WHERE account_id=? ORDER BY trade_date ASC",
                                (aid,),
                            ).fetchall()
                            if len(nav_rows) == 1:
                                ledger_conn.execute(
                                    """
                                    UPDATE paper_daily_nav
                                    SET cash=?, market_value=0.0, total_equity=?, nav=1.0,
                                        daily_return_pct=0.0, cum_return_pct=0.0, max_drawdown_pct=0.0,
                                        position_ratio_pct=0.0
                                    WHERE account_id=? AND trade_date=?
                                    """,
                                    (new_init_cash, new_init_cash, aid, nav_rows[0]["trade_date"]),
                                )
                        eff_cash_by_aid[aid] = new_init_cash
                    else:
                        eff_cash_by_aid[aid] = db_init_cash

            # 确保账户已有锚点（ETF 使用 ETF 交易日，个股使用个股交易日）
            acct_tdates = etf_trading_dates if is_etf_acct else trading_dates
            if acct_tdates:
                anchor_acc = dict(acc)
                anchor_acc["initial_cash"] = eff_cash_by_aid[aid]
                _anchor_account_nav(ledger_conn, anchor_acc, acct_tdates)

            parsed_by_aid[aid] = parsed

        # 第二遍：合并动态并集观察池（基础池优先 + 个人 5 只上限 + 全系统 15 只上限 + 在线验码）
        merged_codes: list[str] = list(base_codes)
        merged_set: set[str] = set(base_codes)
        code_sources: dict[str, list[str]] = {c: ["基础池"] for c in base_codes}
        account_profiles: dict[str, dict[str, Any]] = {}
        meta_entries_by_aid: dict[str, list[dict[str, Any]]] = {}

        for acc in enabled_accounts:
            aid = acc["account_id"]
            is_etf_acct = acc.get("asset_type") == "etf"
            parsed = parsed_by_aid[aid]
            raw_entries = parsed.get("watchlist_entries")
            if not raw_entries:
                raw_entries = [
                    {"code": c, "user_status": "启用", "remark": remarks_by_aid.get(aid, {}).get(c, "")}
                    for c in parsed["watchlist"]
                ]

            if is_etf_acct:
                # ETF 账户使用独立 config/etf_pool.json，绝不污染个股 var/active_watch_pool.json
                etf_base_set = set(etf_pool_codes)
                effective_wl = []
                paused_codes = []
                sell_only_codes = []
                meta_entries = []
                for ent in raw_entries:
                    ec = str(ent["code"])
                    u_stat = str(ent.get("user_status") or "启用").strip()
                    rem_s = str(ent.get("remark") or "").strip()
                    if u_stat == "暂停":
                        paused_codes.append(ec)
                        meta_entries.append({"code": ec, "user_status": u_stat, "sys_status": "已暂停", "remark": rem_s})
                    elif u_stat == "只卖不买":
                        sell_only_codes.append(ec)
                        meta_entries.append({"code": ec, "user_status": u_stat, "sys_status": "只卖不买(ETF池)" if ec in etf_base_set else "只卖不买(非ETF池)", "remark": rem_s})
                    elif ec in etf_base_set:
                        effective_wl.append(ec)
                        meta_entries.append({"code": ec, "user_status": u_stat, "sys_status": "ETF配置池", "remark": rem_s})
                    else:
                        parsed["warnings"].append(f"ETF 账户忽略非 ETF 配置池代码 {ec}")
                        meta_entries.append({"code": ec, "user_status": u_stat, "sys_status": "非ETF池未生效", "remark": rem_s})
                meta_entries_by_aid[aid] = meta_entries
                with ledger_conn:
                    ledger_conn.execute(
                        """
                        UPDATE paper_account
                        SET max_single_weight_pct=?, watchlist_json=?, watchlist_meta_json=?,
                            profile_warnings_json=?, updated_at=?
                        WHERE account_id=?
                        """,
                        (
                            parsed["max_single_weight_pct"],
                            json.dumps(effective_wl, ensure_ascii=False),
                            json.dumps(meta_entries, ensure_ascii=False),
                            json.dumps(parsed["warnings"], ensure_ascii=False),
                            now,
                            aid,
                        ),
                    )
                account_profiles[aid] = {
                    "display_name": acc["display_name"],
                    "asset_type": "etf",
                    "initial_cash": eff_cash_by_aid[aid],
                    "max_single_weight_pct": parsed["max_single_weight_pct"],
                    "effective_watchlist": effective_wl,
                    "paused_codes": paused_codes,
                    "sell_only_codes": sell_only_codes,
                    "personal_extra_count": 0,
                    "locked": locked_by_aid[aid],
                    "warnings": list(parsed["warnings"]),
                }
                continue

            acct_held_codes = {
                str(r["code"])
                for r in ledger_conn.execute(
                    "SELECT code FROM paper_position WHERE account_id=? AND shares > 0", (aid,)
                ).fetchall()
            }
            for ip in (init_pos_applied_by_aid.get(aid) or []):
                acct_held_codes.add(str(ip["code"]))

            personal_extra_count = 0
            effective_wl: list[str] = []
            paused_codes: list[str] = []
            sell_only_codes: list[str] = []
            meta_entries: list[dict[str, Any]] = []

            for ent in raw_entries:
                code = str(ent["code"])
                u_stat = str(ent.get("user_status") or "启用").strip()
                rem_s = str(ent.get("remark") or "").strip()

                if u_stat == "暂停":
                    paused_codes.append(code)
                    sys_stat = "已暂停(持仓跟踪)" if code in acct_held_codes else "已暂停"
                    meta_entries.append({
                        "code": code,
                        "user_status": u_stat,
                        "sys_status": sys_stat,
                        "remark": rem_s,
                    })
                    continue

                if u_stat == "只卖不买":
                    sell_only_codes.append(code)
                    if code in base_set:
                        sys_stat = "只卖不买(基础池)"
                    elif code in acct_held_codes:
                        sys_stat = "只卖不买(仅持仓)"
                    else:
                        sys_stat = "只卖不买(无持仓)"
                    meta_entries.append({
                        "code": code,
                        "user_status": u_stat,
                        "sys_status": sys_stat,
                        "remark": rem_s,
                    })
                    continue

                # user_status == "启用"
                if code in base_set:
                    effective_wl.append(code)
                    meta_entries.append({"code": code, "user_status": u_stat, "sys_status": "基础池", "remark": rem_s})
                    continue
                if personal_extra_count >= max_personal:
                    parsed["warnings"].append(
                        f"个人额外新增股票超出上限({max_personal} 只)，已截断忽略 {code}"
                    )
                    meta_entries.append({"code": code, "user_status": u_stat, "sys_status": "超额未生效", "remark": rem_s})
                    continue
                if code in merged_set:
                    personal_extra_count += 1
                    effective_wl.append(code)
                    if aid not in code_sources.setdefault(code, []):
                        code_sources[code].append(aid)
                    meta_entries.append({"code": code, "user_status": u_stat, "sys_status": "个人自选", "remark": rem_s})
                    continue
                if len(merged_codes) >= max_total:
                    parsed["warnings"].append(
                        f"全系统动态池已达上限({max_total} 只)，无法纳入 {code}"
                    )
                    meta_entries.append({"code": code, "user_status": u_stat, "sys_status": "超额未生效", "remark": rem_s})
                    continue
                ok, _name = _check_code_exists(code)
                if not ok:
                    detail = f"（验码服务不可用：{verifier_init_failed}）" if verifier_init_failed else "（扶摇未查到该 A 股代码）"
                    parsed["warnings"].append(f"自选股 {code} 未通过在线校验{detail}，已跳过")
                    meta_entries.append({"code": code, "user_status": u_stat, "sys_status": "校验失败", "remark": rem_s})
                    continue
                merged_codes.append(code)
                merged_set.add(code)
                code_sources[code] = [aid]
                personal_extra_count += 1
                effective_wl.append(code)
                meta_entries.append({"code": code, "user_status": u_stat, "sys_status": "个人自选", "remark": rem_s})

            meta_entries_by_aid[aid] = meta_entries

            # 写入账户配置快照（单股仓位上限与暂停/只卖不买元数据实时生效）
            with ledger_conn:
                ledger_conn.execute(
                    """
                    UPDATE paper_account
                    SET max_single_weight_pct=?, watchlist_json=?, watchlist_meta_json=?,
                        profile_warnings_json=?, updated_at=?
                    WHERE account_id=?
                    """,
                    (
                        parsed["max_single_weight_pct"],
                        json.dumps(effective_wl, ensure_ascii=False),
                        json.dumps(meta_entries, ensure_ascii=False),
                        json.dumps(parsed["warnings"], ensure_ascii=False),
                        now,
                        aid,
                    ),
                )

            account_profiles[aid] = {
                "display_name": acc["display_name"],
                "initial_cash": eff_cash_by_aid[aid],
                "max_single_weight_pct": parsed["max_single_weight_pct"],
                "effective_watchlist": effective_wl,
                "paused_codes": paused_codes,
                "sell_only_codes": sell_only_codes,
                "personal_extra_count": personal_extra_count,
                "locked": locked_by_aid[aid],
                "warnings": list(parsed["warnings"]),
            }

        # 第三遍：仅对个股账户计算持仓清仓保护（holding_only_codes），绝不混入 ETF 代码！
        holding_counts: dict[str, int] = {}
        stock_enabled_ids = [a["account_id"] for a in enabled_accounts if a.get("asset_type") != "etf"]
        if stock_enabled_ids:
            ph = ",".join("?" for _ in stock_enabled_ids)
            h_rows = ledger_conn.execute(
                f"SELECT code, COUNT(DISTINCT account_id) AS cnt FROM paper_position WHERE account_id IN ({ph}) AND shares > 0 GROUP BY code",
                tuple(stock_enabled_ids),
            ).fetchall()
            for r in h_rows:
                holding_counts[str(r["code"])] = int(r["cnt"])

        holding_only_codes = sorted(c for c, cnt in holding_counts.items() if cnt > 0 and c not in merged_set)
        for c in holding_only_codes:
            code_sources.setdefault(c, []).append("仅持仓待清仓")

        final_codes = list(merged_codes) + [c for c in holding_only_codes if c not in merged_set]

        active_pool_obj: dict[str, Any] = {
            "name": str(pool_raw.get("name") or "生产级 Gemini 投研监控池（动态并集）"),
            "purpose": str(pool_raw.get("purpose") or "单一权威源同步与多账户动态自选并集"),
            "codes": final_codes,
            "active_codes": merged_codes,
            "base_codes": base_codes,
            "holding_only_codes": holding_only_codes,
            "benchmarks": pool_raw.get("benchmarks") or [],
            "ah_pairs": pool_raw.get("ah_pairs") or {},
            "overseas_peers": pool_raw.get("overseas_peers") or [],
            "code_sources": code_sources,
            "account_profiles": account_profiles,
            "generated_at": now,
        }

        out_pool = active_pool_path or default_active_pool_path()
        _atomic_write_text(out_pool, json.dumps(active_pool_obj, ensure_ascii=False, indent=2) + "\n")

        wl_md = _render_watchlist_md(
            generated_at=now,
            base_codes=base_codes,
            merged_codes=merged_codes,
            holding_only_codes=holding_only_codes,
            names=known_names,
            code_sources=code_sources,
            holding_counts=holding_counts,
            max_personal_codes=max_personal,
            max_total_codes=max_total,
            account_profiles=account_profiles,
        )
        _atomic_write_text(out_dir / WATCHLIST_MD_FILENAME, wl_md)
        if gd_root is not None:
            _atomic_write_text(gd_root / WATCHLIST_MD_FILENAME, wl_md)

        # 生成/刷新各账户 5-Sheet Excel 工作簿与总排行榜 Excel（Google Drive 目录保持极致清爽）
        excel_target_date = trading_dates[-1] if trading_dates else now[:10]
        holding_only_set = set(holding_only_codes)
        for acc in enabled_accounts:
            aid = acc["account_id"]
            is_etf_acct = acc.get("asset_type") == "etf"
            acct_mkt = etf_market_snap if is_etf_acct else market_snap
            acct_base = etf_pool_codes if is_etf_acct else base_codes
            acct_ho = set() if is_etf_acct else holding_only_set
            acct_td = etf_trading_dates[-1] if (is_etf_acct and etf_trading_dates) else excel_target_date
            local_xlsx = out_dir / "accounts" / aid / f"{aid}.xlsx"
            export_account_excel(
                conn=ledger_conn,
                account=acc,
                cfg=cfg,
                market=acct_mkt,
                target_date=acct_td,
                xlsx_path=local_xlsx,
                base_codes=acct_base,
                holding_only_codes=acct_ho,
                remarks=remarks_by_aid.get(aid),
                watchlist_entries=meta_entries_by_aid.get(aid),
                initial_positions_override=init_pos_applied_by_aid.get(aid),
                profile_warnings=account_profiles[aid]["warnings"],
            )
            if gd_root is not None:
                gd_xlsx = gd_root / "paper_trading" / "accounts" / aid / f"{aid}.xlsx"
                export_account_excel(
                    conn=ledger_conn,
                    account=acc,
                    cfg=cfg,
                    market=acct_mkt,
                    target_date=acct_td,
                    xlsx_path=gd_xlsx,
                    base_codes=acct_base,
                    holding_only_codes=acct_ho,
                    remarks=remarks_by_aid.get(aid),
                    watchlist_entries=meta_entries_by_aid.get(aid),
                    initial_positions_override=init_pos_applied_by_aid.get(aid),
                    profile_warnings=account_profiles[aid]["warnings"],
                )

        export_leaderboard_excel(
            conn=ledger_conn,
            cfg=cfg,
            target_date=excel_target_date,
            xlsx_path=out_dir / "leaderboard.xlsx",
        )
        if gd_root is not None:
            export_leaderboard_excel(
                conn=ledger_conn,
                cfg=cfg,
                target_date=excel_target_date,
                xlsx_path=gd_root / "paper_trading" / "leaderboard.xlsx",
            )

        return {
            "status": "ok",
            "generated_at": now,
            "active_pool_path": str(out_pool),
            "base_codes": base_codes,
            "merged_codes": merged_codes,
            "holding_only_codes": holding_only_codes,
            "final_codes": final_codes,
            "account_profiles": account_profiles,
        }
    finally:
        ledger_conn.close()
