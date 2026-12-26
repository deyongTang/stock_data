"""多账户模拟盘 Excel（.xlsx）工作簿读写与活公式报表生成模块（基于 openpyxl）。

每个账户生成独立 `<account_id>.xlsx`（5 个 Sheet）：
  1. 配置与自选（唯一可编辑 Sheet，浅黄底色标出可填区，保留用户备注）
  2. 我的钱包（100% 通用 Excel / Google Sheets 活公式动态统计「交易流水」+「最新行情」）
  3. 交易流水（列序严格对齐「我的钱包」公式引用）
  4. 净值曲线（含同期沪深300与等权基准净值，便于直接画折线图）
  5. 最新行情（供 VLOOKUP 实时估值）

另生成 `leaderboard.xlsx` 总排行榜工作簿（`总排行榜` + `每日净值对比`）。
"""

from __future__ import annotations

import math
import os
import sqlite3
from pathlib import Path
from typing import Any, Sequence

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from .engine import _normalize_code

_VALID_USER_STATUSES = ("启用", "暂停", "只卖不买")

# 统一视觉样式
_FILL_TITLE = PatternFill("solid", fgColor="1F4E78")
_FILL_HEADER = PatternFill("solid", fgColor="2F5597")
_FILL_SUBHEADER = PatternFill("solid", fgColor="D9E1F2")
_FILL_EDIT = PatternFill("solid", fgColor="FFF2CC")  # 浅黄：唯一可编辑区
_FILL_LOCKED = PatternFill("solid", fgColor="EDEDED")
_FILL_ZEBRA = PatternFill("solid", fgColor="F7F9FC")
_FILL_WARN = PatternFill("solid", fgColor="FCE4D6")
_FILL_OK = PatternFill("solid", fgColor="E2EFDA")

_FONT_TITLE = Font(name="Calibri", size=12, bold=True, color="FFFFFF")
_FONT_HEADER = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
_FONT_LABEL = Font(name="Calibri", size=10, bold=True, color="1F4E78")
_FONT_BODY = Font(name="Calibri", size=10, color="000000")
_FONT_MUTED = Font(name="Calibri", size=9, color="595959")

_THIN = Side(border_style="thin", color="BFBFBF")
_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)

_ALIGN_LEFT = Alignment(horizontal="left", vertical="center", wrap_text=True)
_ALIGN_CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
_ALIGN_RIGHT = Alignment(horizontal="right", vertical="center")

_FMT_MONEY = '¥#,##0.00'
_FMT_PRICE = '0.000'
_FMT_PRICE2 = '0.00'
_FMT_INT = '#,##0'
_FMT_PCT = '0.00%'
_FMT_NAV = '0.0000'
_FMT_TEXT = '@'


def _atomic_save_workbook(wb: Workbook, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.stem}.tmp.{os.getpid()}.xlsx")
    wb.save(tmp)
    os.replace(tmp, path)


def _normalize_excel_code(val: Any) -> str | None:
    """兼容 Excel 自动吞掉前导零的纯数字股票代码（如 2050 -> '002050'）。"""
    if val is None:
        return None
    if isinstance(val, bool):
        raise ValueError(f"非法股票代码布尔值：{val!r}")
    if isinstance(val, int):
        s = str(val)
        if 0 < len(s) <= 6 and val >= 0:
            s = s.zfill(6)
        return _normalize_code(s)
    if isinstance(val, float):
        if not math.isfinite(val) or int(val) != val or val < 0:
            raise ValueError(f"非法股票代码数值：{val!r}")
        s = str(int(val)).zfill(6)
        return _normalize_code(s)
    s = str(val).strip()
    if not s:
        return None
    if s.isdigit() and len(s) < 6:
        s = s.zfill(6)
    return _normalize_code(s)


def read_profile_from_excel(xlsx_path: Path, defaults: dict[str, Any]) -> dict[str, Any]:
    """从 `<account_id>.xlsx` 的「配置与自选」Sheet 稳健读取配置与用户备注。"""
    def_cash = float(defaults.get("initial_cash", 200000.0))
    def_weight = float(defaults.get("max_single_weight_pct", 40.0))
    min_weight = float(defaults.get("min_single_weight_pct", 10.0))
    max_weight = float(defaults.get("max_allowed_single_weight_pct", 50.0))
    def_watchlist = [str(c).strip() for c in (defaults.get("base_codes") or []) if str(c).strip()]

    warnings: list[str] = []
    remarks: dict[str, str] = {}
    wb = load_workbook(xlsx_path, data_only=True, read_only=True)
    try:
        if "配置与自选" not in wb.sheetnames:
            warnings.append("工作簿缺少「配置与自选」Sheet，已回退默认配置")
            return {
                "initial_cash": def_cash,
                "initial_cash_explicit": False,
                "max_single_weight_pct": def_weight,
                "watchlist": list(def_watchlist),
                "watchlist_entries": [{"code": c, "user_status": "启用", "remark": ""} for c in def_watchlist],
                "initial_positions": [],
                "initial_positions_explicit": False,
                "remarks": remarks,
                "warnings": warnings,
            }
        ws = wb["配置与自选"]
        is_v2_layout = "操作状态" in str(ws["C6"].value or "")

        # B2: initial_cash
        raw_cash = ws["B2"].value
        initial_cash = def_cash
        initial_cash_explicit = False
        if raw_cash is not None and str(raw_cash).strip() != "":
            initial_cash_explicit = True
            try:
                c_val = float(str(raw_cash).replace(",", "").replace("¥", "").replace("￥", "").strip())
                if not math.isfinite(c_val) or c_val <= 0:
                    raise ValueError("必须为正有限数")
                initial_cash = round(c_val, 2)
            except ValueError:
                warnings.append(f"Excel B2 初始本金非法（{raw_cash!r}），已回退默认值 {def_cash:,.0f}")
                initial_cash = def_cash
                initial_cash_explicit = False

        # B3: max_single_weight_pct
        raw_w = ws["B3"].value
        max_single_weight_pct = def_weight
        if raw_w is not None and str(raw_w).strip() != "":
            try:
                w_str = str(raw_w).replace("%", "").strip()
                w_val = float(w_str)
                # 兼容用户在单元格里误设百分比格式输入 0.40 表示 40%
                if not math.isfinite(w_val):
                    raise ValueError("必须为有限数")
                if 0 < w_val < 1:
                    w_val *= 100.0
                if w_val < min_weight:
                    warnings.append(
                        f"Excel B3 单股上限={w_val:g}% 低于下限 {min_weight:g}%，已钳制为 {min_weight:g}%"
                    )
                    w_val = min_weight
                elif w_val > max_weight:
                    warnings.append(
                        f"Excel B3 单股上限={w_val:g}% 高于上限 {max_weight:g}%，已钳制为 {max_weight:g}%"
                    )
                    w_val = max_weight
                max_single_weight_pct = round(w_val, 2)
            except ValueError:
                warnings.append(f"Excel B3 单股上限非法（{raw_w!r}），已回退默认值 {def_weight:g}%")
                max_single_weight_pct = def_weight

        # Rows 7..100: 新版 A=code, C=user_status, E=remark, G/H/I=initial_positions; 旧版 A=code, D=remark, F/G/H=initial_positions
        watchlist_entries: list[dict[str, str]] = []
        seen_entry_idx: dict[str, int] = {}
        pos_map: dict[str, dict[str, Any]] = {}
        initial_positions_explicit = False

        max_c = 10 if is_v2_layout else 9
        for row in ws.iter_rows(min_row=7, max_row=100, min_col=1, max_col=max_c, values_only=True):
            raw_code = row[0] if len(row) > 0 else None
            if is_v2_layout:
                raw_ustatus = row[2] if len(row) > 2 else None
                raw_remark = row[4] if len(row) > 4 else None
                raw_pcode = row[6] if len(row) > 6 else None
                raw_psh = row[7] if len(row) > 7 else None
                raw_pcost = row[8] if len(row) > 8 else None
            else:
                raw_ustatus = None
                raw_remark = row[3] if len(row) > 3 else None
                raw_pcode = row[5] if len(row) > 5 else None
                raw_psh = row[6] if len(row) > 6 else None
                raw_pcost = row[7] if len(row) > 7 else None

            if raw_code is not None and str(raw_code).strip() != "":
                try:
                    norm = _normalize_excel_code(raw_code)
                    if norm:
                        ustatus = str(raw_ustatus).strip() if (raw_ustatus is not None and str(raw_ustatus).strip()) else "启用"
                        if ustatus not in _VALID_USER_STATUSES:
                            warnings.append(f"Excel 自选股 {norm} 操作状态非法（{ustatus!r}），已回退为「启用」")
                            ustatus = "启用"
                        rem_s = str(raw_remark).strip() if (raw_remark is not None and str(raw_remark).strip()) else ""
                        if norm in seen_entry_idx:
                            idx_e = seen_entry_idx[norm]
                            watchlist_entries[idx_e]["user_status"] = ustatus
                            if rem_s:
                                watchlist_entries[idx_e]["remark"] = rem_s
                                remarks[norm] = rem_s
                        else:
                            seen_entry_idx[norm] = len(watchlist_entries)
                            watchlist_entries.append({"code": norm, "user_status": ustatus, "remark": rem_s})
                            if rem_s:
                                remarks[norm] = rem_s
                except ValueError:
                    warnings.append(f"Excel 自选股包含非法代码 {raw_code!r}，已跳过")

            if any(x is not None and str(x).strip() != "" for x in (raw_pcode, raw_psh, raw_pcost)):
                initial_positions_explicit = True
                try:
                    pcode = _normalize_excel_code(raw_pcode)
                    if not pcode:
                        raise ValueError("缺少代码")
                    sh_f = float(str(raw_psh).replace(",", "").strip())
                    if not math.isfinite(sh_f) or sh_f <= 0 or int(sh_f) != sh_f:
                        raise ValueError("股数必须为正整数")
                    cost_f = float(str(raw_pcost).replace(",", "").replace("¥", "").strip())
                    if not math.isfinite(cost_f) or cost_f <= 0:
                        raise ValueError("成本价必须为正有限数")
                    if pcode in pos_map:
                        warnings.append(f"Excel 期初持仓重复标的 {pcode}，以后者为准")
                    pos_map[pcode] = {"code": pcode, "shares": int(sh_f), "cost": round(cost_f, 4)}
                except (TypeError, ValueError) as exc:
                    warnings.append(f"Excel 期初持仓行非法（{raw_pcode!r}:{raw_psh!r}:{raw_pcost!r}，{exc}），已跳过")

        if not watchlist_entries:
            watchlist_entries = [{"code": c, "user_status": "启用", "remark": ""} for c in def_watchlist]

        watchlist = [e["code"] for e in watchlist_entries if e["user_status"] == "启用"]

        return {
            "initial_cash": initial_cash,
            "initial_cash_explicit": initial_cash_explicit,
            "max_single_weight_pct": max_single_weight_pct,
            "watchlist": watchlist,
            "watchlist_entries": watchlist_entries,
            "initial_positions": list(pos_map.values()),
            "initial_positions_explicit": initial_positions_explicit,
            "remarks": remarks,
            "warnings": warnings,
        }
    finally:
        wb.close()


def _extract_existing_remarks(xlsx_path: Path | None) -> dict[str, str]:
    if xlsx_path is None or not xlsx_path.is_file():
        return {}
    try:
        wb = load_workbook(xlsx_path, data_only=True, read_only=True)
        try:
            if "配置与自选" not in wb.sheetnames:
                return {}
            ws = wb["配置与自选"]
            is_v2_layout = "操作状态" in str(ws["C6"].value or "")
            out: dict[str, str] = {}
            max_c = 5 if is_v2_layout else 4
            rem_idx = 4 if is_v2_layout else 3
            for row in ws.iter_rows(min_row=7, max_row=100, min_col=1, max_col=max_c, values_only=True):
                raw_code = row[0] if len(row) > 0 else None
                raw_remark = row[rem_idx] if len(row) > rem_idx else None
                if raw_code is None or raw_remark is None:
                    continue
                rem = str(raw_remark).strip()
                if not rem:
                    continue
                try:
                    code = _normalize_excel_code(raw_code)
                    if code:
                        out[code] = rem
                except ValueError:
                    continue
            return out
        finally:
            wb.close()
    except Exception:
        return {}


def _auto_fit_widths(ws, widths: dict[int, float]) -> None:
    for col_idx, w in widths.items():
        ws.column_dimensions[get_column_letter(col_idx)].width = w


def export_account_excel(
    *,
    conn: sqlite3.Connection,
    account: dict[str, Any],
    cfg: dict[str, Any],
    market: dict[str, Any],
    target_date: str,
    xlsx_path: Path,
    base_codes: Sequence[str] | None = None,
    holding_only_codes: set[str] | None = None,
    remarks: dict[str, str] | None = None,
    watchlist_entries: list[dict[str, Any]] | None = None,
    initial_positions_override: list[dict[str, Any]] | None = None,
    profile_warnings: list[str] | None = None,
) -> Path:
    """生成单个账户 5-Sheet Excel 工作簿（原子写入，活公式统计，下拉操作状态，防丢失前导零）。"""
    import json

    aid = account["account_id"]
    base_set = set(base_codes or cfg["pool_codes"])
    holding_only_set = set(holding_only_codes or ())

    acc_row = conn.execute(
        """
        SELECT initial_cash, cash, max_single_weight_pct, watchlist_json,
               watchlist_meta_json, profile_warnings_json, initial_positions_cost
        FROM paper_account WHERE account_id=?
        """,
        (aid,),
    ).fetchone()
    init_cash = float(acc_row["initial_cash"]) if acc_row else float(account["initial_cash"])
    eff_max_wt = (
        float(acc_row["max_single_weight_pct"])
        if (acc_row and acc_row["max_single_weight_pct"] is not None)
        else float(cfg["risk_limits"]["max_single_weight_pct"])
    )
    init_pos_cost = float(acc_row["initial_positions_cost"] or 0.0) if (acc_row and "initial_positions_cost" in acc_row.keys()) else 0.0

    # 读取有效自选股
    eff_wl: list[str] = list(cfg["pool_codes"])
    if acc_row and acc_row["watchlist_json"]:
        try:
            parsed_wl = json.loads(acc_row["watchlist_json"])
            if isinstance(parsed_wl, list) and parsed_wl:
                eff_wl = [str(c) for c in parsed_wl]
        except ValueError:
            pass

    # 读取包含「暂停/只卖不买」行的完整元数据
    eff_entries: list[dict[str, Any]] = []
    if watchlist_entries is not None:
        eff_entries = [dict(e) for e in watchlist_entries]
    elif acc_row and "watchlist_meta_json" in acc_row.keys() and acc_row["watchlist_meta_json"]:
        try:
            parsed_meta = json.loads(acc_row["watchlist_meta_json"])
            if isinstance(parsed_meta, list) and parsed_meta:
                eff_entries = [dict(e) for e in parsed_meta if isinstance(e, dict) and e.get("code")]
        except ValueError:
            pass
    if not eff_entries:
        eff_entries = [
            {
                "code": c,
                "user_status": "启用",
                "sys_status": "仅持仓待清仓" if c in holding_only_set else ("基础池" if c in base_set else "个人自选"),
                "remark": "",
            }
            for c in eff_wl
        ]

    # 读取告警
    warnings: list[str] = list(profile_warnings or [])
    if not warnings and acc_row and acc_row["profile_warnings_json"]:
        import json

        try:
            parsed_pw = json.loads(acc_row["profile_warnings_json"])
            if isinstance(parsed_pw, list):
                warnings = [str(w) for w in parsed_pw]
        except ValueError:
            pass

    trade_cnt = conn.execute("SELECT COUNT(*) FROM paper_trade WHERE account_id=?", (aid,)).fetchone()[0]
    settled_cnt = conn.execute(
        "SELECT COUNT(*) FROM paper_order_batch WHERE account_id=? AND status='settled'", (aid,)
    ).fetchone()[0]
    is_locked = (int(trade_cnt) > 0) or (int(settled_cnt) > 0)

    # 保留用户此前手填备注
    eff_remarks = dict(_extract_existing_remarks(xlsx_path))
    if remarks:
        eff_remarks.update(remarks)

    positions = conn.execute(
        "SELECT code, name, shares, sellable_shares, avg_cost FROM paper_position WHERE account_id=? AND shares > 0 ORDER BY code",
        (aid,),
    ).fetchall()

    # 若未传期初持仓清单且账本有期初持仓成本（无成交且有持仓），反推回填「配置与自选」F:I 列保证 SUMIFS 精确对齐
    eff_init_pos: list[dict[str, Any]] = list(initial_positions_override or [])
    if not eff_init_pos and init_pos_cost > 0 and not is_locked and positions:
        eff_init_pos = [
            {"code": str(p["code"]), "shares": int(p["shares"]), "cost": float(p["avg_cost"])}
            for p in positions
        ]
    elif not eff_init_pos and init_pos_cost > 0 and is_locked:
        # 已有成交且存在期初持仓：用现有持仓 + 已发生交易反推期初持仓股数，保证活公式分毫不差
        bought_sold: dict[str, int] = {}
        for tr in conn.execute(
            "SELECT code, side, shares FROM paper_trade WHERE account_id=?", (aid,)
        ).fetchall():
            delta = int(tr["shares"]) if tr["side"] == "BUY" else -int(tr["shares"])
            bought_sold[str(tr["code"])] = bought_sold.get(str(tr["code"]), 0) + delta
        cur_sh_map = {str(p["code"]): int(p["shares"]) for p in positions}
        all_codes = sorted(set(cur_sh_map) | set(bought_sold))
        for c in all_codes:
            init_sh = cur_sh_map.get(c, 0) - bought_sold.get(c, 0)
            if init_sh > 0:
                eff_init_pos.append({"code": c, "shares": init_sh, "cost": 0.0})

    wb = Workbook()

    # ------------------------------------------------------------------
    # Sheet 1: 配置与自选（A:E 自选+下拉操作状态，F 空列隔开，G:J 期初持仓）
    # ------------------------------------------------------------------
    ws_cfg = wb.active
    ws_cfg.title = "配置与自选"
    ws_cfg.merge_cells("A1:J1")
    t1 = ws_cfg["A1"]
    t1.value = "模拟盘账户配置与自选股（仅编辑浅黄色单元格，保存后下个交易日 19:00 自动生效；大变更请联系管理员）"
    t1.fill = _FILL_TITLE
    t1.font = _FONT_TITLE
    t1.alignment = _ALIGN_LEFT
    ws_cfg.row_dimensions[1].height = 24

    ws_cfg["A2"] = "初始本金（元）"
    ws_cfg["A2"].font = _FONT_LABEL
    ws_cfg["A2"].fill = _FILL_SUBHEADER
    ws_cfg["B2"] = round(init_cash, 2)
    ws_cfg["B2"].number_format = _FMT_MONEY
    ws_cfg["B2"].fill = _FILL_LOCKED if is_locked else _FILL_EDIT
    ws_cfg["C2"] = "本金锁定状态"
    ws_cfg["C2"].font = _FONT_LABEL
    ws_cfg["C2"].fill = _FILL_SUBHEADER
    ws_cfg["D2"] = "已锁定(已有成交)" if is_locked else "未锁定(期初可调)"
    ws_cfg["D2"].fill = _FILL_LOCKED if is_locked else _FILL_OK

    ws_cfg["A3"] = "单股仓位上限（%）"
    ws_cfg["A3"].font = _FONT_LABEL
    ws_cfg["A3"].fill = _FILL_SUBHEADER
    ws_cfg["B3"] = round(eff_max_wt, 2)
    ws_cfg["B3"].number_format = 'General'
    ws_cfg["B3"].fill = _FILL_EDIT
    ws_cfg["C3"] = "账户ID"
    ws_cfg["C3"].font = _FONT_LABEL
    ws_cfg["C3"].fill = _FILL_SUBHEADER
    ws_cfg["D3"] = aid
    ws_cfg["D3"].fill = _FILL_LOCKED

    ws_cfg["A4"] = "系统校验状态"
    ws_cfg["A4"].font = _FONT_LABEL
    ws_cfg["A4"].fill = _FILL_SUBHEADER
    ws_cfg.merge_cells("B4:J4")
    ws_cfg["B4"] = "；".join(warnings) if warnings else "正常"
    ws_cfg["B4"].fill = _FILL_WARN if warnings else _FILL_OK
    ws_cfg["B4"].alignment = _ALIGN_LEFT
    ws_cfg.row_dimensions[4].height = 22 if not warnings else 34

    for r in (2, 3, 4):
        for c in range(1, 11):
            cell = ws_cfg.cell(row=r, column=c)
            cell.border = _BORDER
            if cell.font == Font() or not cell.font.name:
                cell.font = _FONT_BODY

    left_headers = [
        (1, "股票代码(6位)"),
        (2, "股票名称(自动)"),
        (3, "操作状态(下拉)"),
        (4, "系统状态(自动)"),
        (5, "备注(选填)"),
    ]
    right_headers = [
        (7, "期初持仓代码(6位)"),
        (8, "期初股数"),
        (9, "期初成本价"),
        (10, "导入状态(自动)"),
    ]
    for col_i, title in left_headers + right_headers:
        hc = ws_cfg.cell(row=6, column=col_i, value=title)
        hc.fill = _FILL_HEADER
        hc.font = _FONT_HEADER
        hc.alignment = _ALIGN_CENTER
        hc.border = _BORDER
    ws_cfg.row_dimensions[6].height = 22

    cfg_last_row = max(36, 6 + len(eff_entries) + 10, 6 + len(eff_init_pos) + 10)
    names = market.get("names") or {}
    for idx in range(cfg_last_row - 6):
        r = 7 + idx
        # Left: watchlist + dropdown user_status + sys_status + remark
        c_code = ws_cfg.cell(row=r, column=1)
        c_name = ws_cfg.cell(row=r, column=2)
        c_ustat = ws_cfg.cell(row=r, column=3)
        c_sstat = ws_cfg.cell(row=r, column=4)
        c_rem = ws_cfg.cell(row=r, column=5)
        c_code.number_format = _FMT_TEXT
        c_code.fill = _FILL_EDIT
        c_ustat.fill = _FILL_EDIT
        c_ustat.alignment = _ALIGN_CENTER
        c_rem.fill = _FILL_EDIT
        if idx < len(eff_entries):
            ent = eff_entries[idx]
            code = str(ent["code"])
            u_stat = str(ent.get("user_status") or "启用").strip()
            s_stat = str(ent.get("sys_status") or "").strip()
            if not s_stat:
                if u_stat == "暂停":
                    s_stat = "已暂停"
                elif u_stat == "只卖不买":
                    s_stat = "只卖不买"
                elif code in holding_only_set:
                    s_stat = "仅持仓待清仓"
                elif code in base_set:
                    s_stat = "基础池"
                else:
                    s_stat = "个人自选"
            rem_val = str(ent.get("remark") or eff_remarks.get(code, "")).strip()
            c_code.value = code
            c_name.value = names.get(code, code)
            c_ustat.value = u_stat
            c_sstat.value = s_stat
            if rem_val:
                c_rem.value = rem_val
        for cell in (c_code, c_name, c_ustat, c_sstat, c_rem):
            cell.border = _BORDER
            cell.font = _FONT_BODY

        # Right: initial positions (G:J)
        p_code = ws_cfg.cell(row=r, column=7)
        p_sh = ws_cfg.cell(row=r, column=8)
        p_cost = ws_cfg.cell(row=r, column=9)
        p_stat = ws_cfg.cell(row=r, column=10)
        p_code.number_format = _FMT_TEXT
        p_sh.number_format = _FMT_INT
        p_cost.number_format = _FMT_PRICE
        pos_fill = _FILL_LOCKED if is_locked else _FILL_EDIT
        for cell in (p_code, p_sh, p_cost):
            cell.fill = pos_fill
        if idx < len(eff_init_pos):
            ip = eff_init_pos[idx]
            p_code.value = str(ip["code"])
            p_sh.value = int(ip["shares"])
            p_cost.value = round(float(ip["cost"]), 4)
            p_stat.value = "已锁定" if is_locked else "已导入"
        for cell in (p_code, p_sh, p_cost, p_stat):
            cell.border = _BORDER
            cell.font = _FONT_BODY

    dv_status = DataValidation(type="list", formula1='"启用,暂停,只卖不买"', allow_blank=True)
    ws_cfg.add_data_validation(dv_status)
    dv_status.add(f"C7:C{cfg_last_row}")

    ws_cfg.freeze_panes = "A7"
    _auto_fit_widths(ws_cfg, {1: 15, 2: 14, 3: 14, 4: 16, 5: 22, 6: 3, 7: 18, 8: 12, 9: 13, 10: 14})

    # ------------------------------------------------------------------
    # Sheet 2: 我的钱包（100% 通用 Excel / Google Sheets 活公式）
    # ------------------------------------------------------------------
    ws_w = wb.create_sheet("我的钱包")
    ws_w.merge_cells("A1:J1")
    tw = ws_w["A1"]
    tw.value = "我的钱包（由「交易流水」+「最新行情」公式实时动态统计，请勿手工修改公式）"
    tw.fill = _FILL_TITLE
    tw.font = _FONT_TITLE
    tw.alignment = _ALIGN_LEFT
    ws_w.row_dimensions[1].height = 24

    summary_cells = [
        ("A2", "初始本金", "B2", "='配置与自选'!B2", _FMT_MONEY),
        ("A3", "可用现金", "B3", "=ROUND(B2-D2+SUM('交易流水'!N2:N5000),2)", _FMT_MONEY),
        ("A4", "持仓市值", "B4", "=ROUND(SUM(G9:G40),2)", _FMT_MONEY),
        ("A5", "总资产", "B5", "=ROUND(B3+B4,2)", _FMT_MONEY),
        ("C2", "期初持仓占用成本", "D2", round(init_pos_cost, 2), _FMT_MONEY),
        ("C3", "累计盈亏（元）", "D3", "=ROUND(B5-B2,2)", _FMT_MONEY),
        ("C4", "累计收益率", "D4", "=IF(B2>0,(B5-B2)/B2,0)", _FMT_PCT),
        ("C5", "当前仓位", "D5", "=IF(B5>0,B4/B5,0)", _FMT_PCT),
        ("E2", "累计税费", "F2", "=ROUND(SUM('交易流水'!M2:M5000),2)", _FMT_MONEY),
        ("E3", "累计已实现盈亏", "F3", "=ROUND(SUM('交易流水'!Q2:Q5000),2)", _FMT_MONEY),
        ("E4", "持仓浮动盈亏", "F4", "=ROUND(SUM(H9:H40),2)", _FMT_MONEY),
        ("E5", "成交笔数", "F5", '=COUNTIF(\'交易流水\'!E2:E5000,"BUY")+COUNTIF(\'交易流水\'!E2:E5000,"SELL")', _FMT_INT),
    ]
    for lbl_ref, lbl_txt, val_ref, val_expr, num_fmt in summary_cells:
        lc = ws_w[lbl_ref]
        lc.value = lbl_txt
        lc.fill = _FILL_SUBHEADER
        lc.font = _FONT_LABEL
        lc.border = _BORDER
        vc = ws_w[val_ref]
        vc.value = val_expr
        vc.number_format = num_fmt
        vc.font = Font(name="Calibri", size=10, bold=(val_ref in ("B5", "D4")))
        vc.alignment = _ALIGN_RIGHT
        vc.border = _BORDER

    ws_w["G2"] = "最新结算日"
    ws_w["G2"].fill = _FILL_SUBHEADER
    ws_w["G2"].font = _FONT_LABEL
    ws_w["G2"].border = _BORDER
    ws_w["H2"] = target_date
    ws_w["H2"].border = _BORDER
    ws_w["G3"] = "单股上限"
    ws_w["G3"].fill = _FILL_SUBHEADER
    ws_w["G3"].font = _FONT_LABEL
    ws_w["G3"].border = _BORDER
    ws_w["H3"] = eff_max_wt / 100.0
    ws_w["H3"].number_format = _FMT_PCT
    ws_w["H3"].border = _BORDER

    wallet_headers = [
        "股票代码", "股票名称", "当前股数", "可卖股数(T+1)", "含费持仓均价",
        "最新收盘价", "持仓市值", "浮动盈亏（元）", "盈亏率", "仓位占比",
    ]
    for ci, h in enumerate(wallet_headers, start=1):
        hc = ws_w.cell(row=8, column=ci, value=h)
        hc.fill = _FILL_HEADER
        hc.font = _FONT_HEADER
        hc.alignment = _ALIGN_CENTER
        hc.border = _BORDER
    ws_w.row_dimensions[8].height = 22

    for idx in range(32):  # rows 9..40
        r = 9 + idx
        fill = _FILL_ZEBRA if idx % 2 == 1 else None
        ca = ws_w.cell(row=r, column=1)
        ca.number_format = _FMT_TEXT
        if idx < len(positions):
            p = positions[idx]
            ca.value = str(p["code"])
            ws_w.cell(row=r, column=4, value=int(p["sellable_shares"])).number_format = _FMT_INT
            ws_w.cell(row=r, column=5, value=round(float(p["avg_cost"]), 4)).number_format = _FMT_PRICE
        ws_w.cell(row=r, column=2, value=f'=IF(A{r}="","",IFERROR(VLOOKUP(A{r},\'最新行情\'!$A$2:$E$100,2,FALSE),A{r}))')
        cc = ws_w.cell(
            row=r, column=3,
            value=(
                f'=IF(A{r}="","",SUMIFS(\'配置与自选\'!$H$7:$H$36,\'配置与自选\'!$G$7:$G$36,A{r})'
                f'+SUMIFS(\'交易流水\'!$G$2:$G$5000,\'交易流水\'!$C$2:$C$5000,A{r},\'交易流水\'!$E$2:$E$5000,"BUY")'
                f'+SUMIFS(\'交易流水\'!$G$2:$G$5000,\'交易流水\'!$C$2:$C$5000,A{r},\'交易流水\'!$E$2:$E$5000,"BONUS")'
                f'-SUMIFS(\'交易流水\'!$G$2:$G$5000,\'交易流水\'!$C$2:$C$5000,A{r},\'交易流水\'!$E$2:$E$5000,"SELL"))'
            ),
        )
        cc.number_format = _FMT_INT
        price_fmt = _FMT_PRICE if (account.get("asset_type") == "etf") else _FMT_PRICE2
        ws_w.cell(row=r, column=6, value=f'=IF(A{r}="","",IFERROR(VLOOKUP(A{r},\'最新行情\'!$A$2:$E$100,3,FALSE),E{r}))').number_format = price_fmt
        ws_w.cell(row=r, column=7, value=f'=IF(A{r}="","",ROUND(C{r}*F{r},2))').number_format = _FMT_MONEY
        ws_w.cell(row=r, column=8, value=f'=IF(A{r}="","",ROUND((F{r}-E{r})*C{r},2))').number_format = _FMT_MONEY
        ws_w.cell(row=r, column=9, value=f'=IF(OR(A{r}="",E{r}=0,C{r}=0),"",(F{r}-E{r})/E{r})').number_format = _FMT_PCT
        ws_w.cell(row=r, column=10, value=f'=IF(OR(A{r}="",$B$5=0),"",G{r}/$B$5)').number_format = _FMT_PCT
        for ci in range(1, 11):
            cell = ws_w.cell(row=r, column=ci)
            cell.border = _BORDER
            cell.font = _FONT_BODY
            if fill is not None:
                cell.fill = fill

    ws_w.freeze_panes = "A9"
    _auto_fit_widths(ws_w, {1: 12, 2: 14, 3: 11, 4: 13, 5: 13, 6: 12, 7: 15, 8: 15, 9: 11, 10: 11})

    # ------------------------------------------------------------------
    # Sheet 3: 交易流水（列序严格对齐 我的钱包 公式引用！）
    # ------------------------------------------------------------------
    ws_t = wb.create_sheet("交易流水")
    trade_headers = [
        ("trade_date", "成交日期", None),
        ("as_of", "指令日", None),
        ("code", "股票代码", _FMT_TEXT),
        ("name", "股票名称", None),
        ("side", "方向", None),
        ("action", "动作", None),
        ("shares", "成交股数", _FMT_INT),
        ("price", "成交价", _FMT_PRICE),
        ("gross_amount", "成交金额", _FMT_MONEY),
        ("commission", "佣金", _FMT_MONEY),
        ("stamp_duty", "印花税", _FMT_MONEY),
        ("transfer_fee", "过户费", _FMT_MONEY),
        ("total_fee", "总税费", _FMT_MONEY),
        ("net_cash_delta", "现金净变动", _FMT_MONEY),
        ("avg_cost_before", "交易前均价", _FMT_PRICE),
        ("avg_cost_after", "交易后均价", _FMT_PRICE),
        ("realized_pnl", "已实现盈亏", _FMT_MONEY),
        ("thesis", "决策逻辑", None),
    ]
    for ci, (_, h_label, _) in enumerate(trade_headers, start=1):
        hc = ws_t.cell(row=1, column=ci, value=h_label)
        hc.fill = _FILL_HEADER
        hc.font = _FONT_HEADER
        hc.alignment = _ALIGN_CENTER
        hc.border = _BORDER
    ws_t.row_dimensions[1].height = 22

    t_sql = ", ".join(k for k, _, _ in trade_headers)
    t_rows = conn.execute(
        f"SELECT {t_sql} FROM paper_trade WHERE account_id=? ORDER BY trade_date ASC, trade_id ASC",
        (aid,),
    ).fetchall()
    for r_idx, tr in enumerate(t_rows, start=2):
        for ci, (key, _, fmt) in enumerate(trade_headers, start=1):
            val = tr[key]
            if key == "code" and val is not None:
                val = str(val)
            cell = ws_t.cell(row=r_idx, column=ci, value=val)
            cell.border = _BORDER
            cell.font = _FONT_BODY
            if fmt:
                cell.number_format = fmt
    ws_t.freeze_panes = "A2"
    _auto_fit_widths(ws_t, {
        1: 12, 2: 12, 3: 10, 4: 12, 5: 8, 6: 12, 7: 10, 8: 10, 9: 14,
        10: 10, 11: 10, 12: 10, 13: 11, 14: 14, 15: 12, 16: 12, 17: 13, 18: 28,
    })

    # ------------------------------------------------------------------
    # Sheet 4: 净值曲线
    # ------------------------------------------------------------------
    ws_n = wb.create_sheet("净值曲线")
    nav_headers = [
        "交易日", "可用现金", "持仓市值", "总资产", "净值",
        "日涨跌%", "累计收益%", "最大回撤%", "仓位%",
        "累计已实现盈亏", "浮动盈亏", "累计税费", "累计成交笔数",
        "同期沪深300净值", "同期等权基准净值",
    ]
    for ci, h in enumerate(nav_headers, start=1):
        hc = ws_n.cell(row=1, column=ci, value=h)
        hc.fill = _FILL_HEADER
        hc.font = _FONT_HEADER
        hc.alignment = _ALIGN_CENTER
        hc.border = _BORDER
    ws_n.row_dimensions[1].height = 22

    hs_map = {
        str(r["trade_date"]): float(r["nav"])
        for r in conn.execute(
            "SELECT trade_date, nav FROM paper_benchmark_nav WHERE benchmark_id='benchmark_hs300'"
        ).fetchall()
    }
    eq_map = {
        str(r["trade_date"]): float(r["nav"])
        for r in conn.execute(
            "SELECT trade_date, nav FROM paper_benchmark_nav WHERE benchmark_id='benchmark_equal'"
        ).fetchall()
    }
    n_rows = conn.execute(
        """
        SELECT trade_date, cash, market_value, total_equity, nav,
               daily_return_pct, cum_return_pct, max_drawdown_pct, position_ratio_pct,
               realized_pnl_cum, unrealized_pnl, total_fees_cum, trade_count_cum
        FROM paper_daily_nav WHERE account_id=? ORDER BY trade_date ASC
        """,
        (aid,),
    ).fetchall()
    for r_idx, nr in enumerate(n_rows, start=2):
        d = str(nr["trade_date"])
        vals = [
            (d, None),
            (nr["cash"], _FMT_MONEY),
            (nr["market_value"], _FMT_MONEY),
            (nr["total_equity"], _FMT_MONEY),
            (nr["nav"], _FMT_NAV),
            (float(nr["daily_return_pct"]) / 100.0, _FMT_PCT),
            (float(nr["cum_return_pct"]) / 100.0, _FMT_PCT),
            (float(nr["max_drawdown_pct"]) / 100.0, _FMT_PCT),
            (float(nr["position_ratio_pct"]) / 100.0, _FMT_PCT),
            (nr["realized_pnl_cum"], _FMT_MONEY),
            (nr["unrealized_pnl"], _FMT_MONEY),
            (nr["total_fees_cum"], _FMT_MONEY),
            (nr["trade_count_cum"], _FMT_INT),
            (hs_map.get(d), _FMT_NAV),
            (eq_map.get(d), _FMT_NAV),
        ]
        for ci, (val, fmt) in enumerate(vals, start=1):
            cell = ws_n.cell(row=r_idx, column=ci, value=val)
            cell.border = _BORDER
            cell.font = _FONT_BODY
            if fmt and val is not None:
                cell.number_format = fmt
    ws_n.freeze_panes = "A2"
    _auto_fit_widths(ws_n, {i: 14 for i in range(1, 16)})

    # ------------------------------------------------------------------
    # Sheet 5: 最新行情（供 VLOOKUP 引用：A=代码 B=名称 C=收盘 D=日涨跌% E=日期）
    # ------------------------------------------------------------------
    ws_q = wb.create_sheet("最新行情")
    q_headers = ["股票代码", "股票名称", "最新收盘价", "日涨跌幅%", "行情日期"]
    for ci, h in enumerate(q_headers, start=1):
        hc = ws_q.cell(row=1, column=ci, value=h)
        hc.fill = _FILL_HEADER
        hc.font = _FONT_HEADER
        hc.alignment = _ALIGN_CENTER
        hc.border = _BORDER
    ws_q.row_dimensions[1].height = 22

    held_codes = [str(p["code"]) for p in positions]
    is_etf_acct = account.get("asset_type") == "etf"
    if is_etf_acct:
        etf_pool_list = list(cfg.get("etf_pool_codes") or [])
        quote_codes = list(dict.fromkeys([*etf_pool_list, *eff_wl, *held_codes]))
    else:
        quote_codes = list(dict.fromkeys([*eff_wl, *held_codes, *cfg["pool_codes"]]))
    q_price_fmt = _FMT_PRICE if is_etf_acct else _FMT_PRICE2
    quotes = market.get("quotes") or {}
    closes_by_code = market.get("closes_by_code") or {}
    trading_dates = market.get("trading_dates") or []

    q_row_idx = 2
    for code in quote_codes:
        c_dates = sorted(closes_by_code.get(code, {}).keys())
        last_d = c_dates[-1] if c_dates else target_date
        last_px = closes_by_code.get(code, {}).get(last_d)
        prev_px = closes_by_code.get(code, {}).get(c_dates[-2]) if len(c_dates) >= 2 else None
        pct: float | None = None
        if last_px is not None and prev_px is not None and prev_px > 0:
            pct = (last_px - prev_px) / prev_px
        else:
            bar = quotes.get((code, last_d))
            if bar and bar.get("change") is not None and last_px is not None:
                pc = last_px - float(bar["change"])
                if pc > 0:
                    pct = float(bar["change"]) / pc

        c_a = ws_q.cell(row=q_row_idx, column=1, value=str(code))
        c_a.number_format = _FMT_TEXT
        c_b = ws_q.cell(row=q_row_idx, column=2, value=names.get(code, code))
        c_c = ws_q.cell(row=q_row_idx, column=3, value=round(float(last_px), 4) if last_px is not None else None)
        if last_px is not None:
            c_c.number_format = q_price_fmt
        c_d = ws_q.cell(row=q_row_idx, column=4, value=round(pct, 6) if pct is not None else None)
        if pct is not None:
            c_d.number_format = _FMT_PCT
        c_e = ws_q.cell(row=q_row_idx, column=5, value=last_d if trading_dates else target_date)
        for cell in (c_a, c_b, c_c, c_d, c_e):
            cell.border = _BORDER
            cell.font = _FONT_BODY
        q_row_idx += 1

    ws_q.freeze_panes = "A2"
    _auto_fit_widths(ws_q, {1: 12, 2: 14, 3: 13, 4: 12, 5: 13})

    _atomic_save_workbook(wb, xlsx_path)
    return xlsx_path


def export_leaderboard_excel(
    *,
    conn: sqlite3.Connection,
    cfg: dict[str, Any],
    target_date: str,
    xlsx_path: Path,
) -> Path:
    """生成 `leaderboard.xlsx` 总排行榜工作簿（`总排行榜` + `每日净值对比`）。"""
    enabled_accounts = [a for a in cfg["accounts"] if a["enabled"]]
    bench_latest: dict[str, sqlite3.Row] = {}
    for b in cfg["benchmarks"]:
        bid = b["benchmark_id"]
        row = conn.execute(
            "SELECT * FROM paper_benchmark_nav WHERE benchmark_id=? ORDER BY trade_date DESC LIMIT 1",
            (bid,),
        ).fetchone()
        if row:
            bench_latest[bid] = row

    hs300_cum = float(bench_latest["benchmark_hs300"]["cum_return_pct"]) if "benchmark_hs300" in bench_latest else None
    eq_cum = float(bench_latest["benchmark_equal"]["cum_return_pct"]) if "benchmark_equal" in bench_latest else None

    wb = Workbook()
    ws = wb.active
    ws.title = "总排行榜"
    ws.merge_cells("A1:O1")
    t1 = ws["A1"]
    t1.value = f"多账户 A 股模拟盘总排行榜（最新结算日：{target_date}）"
    t1.fill = _FILL_TITLE
    t1.font = _FONT_TITLE
    t1.alignment = _ALIGN_LEFT
    ws.row_dimensions[1].height = 24

    headers = [
        "排名", "账户 / 基准", "赛道", "最新日期", "初始资金", "最新总资产", "净值",
        "累计收益%", "相对沪深300%", "相对等权%", "最大回撤%", "当前仓位%",
        "成交笔数", "平仓胜率", "累计税费",
    ]
    for ci, h in enumerate(headers, start=1):
        hc = ws.cell(row=2, column=ci, value=h)
        hc.fill = _FILL_HEADER
        hc.font = _FONT_HEADER
        hc.alignment = _ALIGN_CENTER
        hc.border = _BORDER

    records: list[tuple[float, list[tuple[Any, str | None]]]] = []
    for acc in enabled_accounts:
        aid = acc["account_id"]
        nav = conn.execute(
            "SELECT * FROM paper_daily_nav WHERE account_id=? ORDER BY trade_date DESC LIMIT 1", (aid,)
        ).fetchone()
        s_rows = conn.execute(
            "SELECT realized_pnl FROM paper_trade WHERE account_id=? AND side='SELL'", (aid,)
        ).fetchall()
        wr_s = (
            f"{sum(1 for r in s_rows if float(r['realized_pnl'] or 0.0) > 0) / len(s_rows) * 100.0:.1f}%"
            if s_rows else "—"
        )
        if nav:
            cum = float(nav["cum_return_pct"])
            ex_hs = (cum - hs300_cum) / 100.0 if hs300_cum is not None else None
            ex_eq = (cum - eq_cum) / 100.0 if eq_cum is not None else None
            records.append((cum, [
                (f"{acc['display_name']} ({aid})", None),
                (acc["track"], None),
                (str(nav["trade_date"]), None),
                (float(acc["initial_cash"]), _FMT_MONEY),
                (float(nav["total_equity"]), _FMT_MONEY),
                (float(nav["nav"]), _FMT_NAV),
                (cum / 100.0, _FMT_PCT),
                (ex_hs, _FMT_PCT),
                (ex_eq, _FMT_PCT),
                (float(nav["max_drawdown_pct"]) / 100.0, _FMT_PCT),
                (float(nav["position_ratio_pct"]) / 100.0, _FMT_PCT),
                (int(nav["trade_count_cum"]), _FMT_INT),
                (wr_s, None),
                (float(nav["total_fees_cum"]), _FMT_MONEY),
            ]))
        else:
            records.append((0.0, [
                (f"{acc['display_name']} ({aid})", None),
                (acc["track"], None),
                ("—", None),
                (float(acc["initial_cash"]), _FMT_MONEY),
                (float(acc["initial_cash"]), _FMT_MONEY),
                (1.0, _FMT_NAV),
                (0.0, _FMT_PCT),
                (None, _FMT_PCT),
                (None, _FMT_PCT),
                (0.0, _FMT_PCT),
                (0.0, _FMT_PCT),
                (0, _FMT_INT),
                ("—", None),
                (0.0, _FMT_MONEY),
            ]))

    for b in cfg["benchmarks"]:
        bid = b["benchmark_id"]
        row = bench_latest.get(bid)
        if not row:
            continue
        cum = float(row["cum_return_pct"])
        ex_hs = (cum - hs300_cum) / 100.0 if hs300_cum is not None else None
        ex_eq = (cum - eq_cum) / 100.0 if eq_cum is not None else None
        records.append((cum, [
            (f"{b['display_name']} ({bid})", None),
            ("基准", None),
            (str(row["trade_date"]), None),
            (float(b["initial_cash"]), _FMT_MONEY),
            (float(row["nav"]) * float(b["initial_cash"]), _FMT_MONEY),
            (float(row["nav"]), _FMT_NAV),
            (cum / 100.0, _FMT_PCT),
            (ex_hs, _FMT_PCT),
            (ex_eq, _FMT_PCT),
            (float(row["max_drawdown_pct"]) / 100.0, _FMT_PCT),
            (None, _FMT_PCT),
            (None, _FMT_INT),
            ("—", None),
            (0.0, _FMT_MONEY),
        ]))

    records.sort(key=lambda x: x[0], reverse=True)
    for rank, (_, cols) in enumerate(records, start=1):
        r = rank + 2
        c_rk = ws.cell(row=r, column=1, value=rank)
        c_rk.alignment = _ALIGN_CENTER
        c_rk.border = _BORDER
        for ci, (val, fmt) in enumerate(cols, start=2):
            cell = ws.cell(row=r, column=ci, value=val)
            cell.border = _BORDER
            cell.font = _FONT_BODY
            if fmt and val is not None:
                cell.number_format = fmt
    ws.freeze_panes = "A3"
    _auto_fit_widths(ws, {
        1: 6, 2: 28, 3: 10, 4: 12, 5: 14, 6: 15, 7: 10,
        8: 11, 9: 13, 10: 11, 11: 11, 12: 11, 13: 10, 14: 10, 15: 12,
    })

    # Sheet 2: 每日净值对比宽表
    ws_cmp = wb.create_sheet("每日净值对比")
    entity_cols: list[tuple[str, str]] = [
        (a["account_id"], f"{a['display_name']}({a['account_id']})") for a in enabled_accounts
    ] + [
        (b["benchmark_id"], b["display_name"]) for b in cfg["benchmarks"]
    ]
    ws_cmp.cell(row=1, column=1, value="交易日").fill = _FILL_HEADER
    ws_cmp.cell(row=1, column=1).font = _FONT_HEADER
    ws_cmp.cell(row=1, column=1).border = _BORDER
    for ci, (_, label) in enumerate(entity_cols, start=2):
        hc = ws_cmp.cell(row=1, column=ci, value=label)
        hc.fill = _FILL_HEADER
        hc.font = _FONT_HEADER
        hc.alignment = _ALIGN_CENTER
        hc.border = _BORDER

    nav_matrix: dict[str, dict[str, float]] = {}
    for r in conn.execute("SELECT trade_date, account_id, nav FROM paper_daily_nav ORDER BY trade_date ASC").fetchall():
        nav_matrix.setdefault(str(r["trade_date"]), {})[str(r["account_id"])] = float(r["nav"])
    for r in conn.execute("SELECT trade_date, benchmark_id, nav FROM paper_benchmark_nav ORDER BY trade_date ASC").fetchall():
        nav_matrix.setdefault(str(r["trade_date"]), {})[str(r["benchmark_id"])] = float(r["nav"])

    for r_idx, d in enumerate(sorted(nav_matrix.keys()), start=2):
        ws_cmp.cell(row=r_idx, column=1, value=d).border = _BORDER
        row_map = nav_matrix[d]
        for ci, (eid, _) in enumerate(entity_cols, start=2):
            val = row_map.get(eid)
            cell = ws_cmp.cell(row=r_idx, column=ci, value=val)
            cell.border = _BORDER
            cell.font = _FONT_BODY
            if val is not None:
                cell.number_format = _FMT_NAV
    ws_cmp.freeze_panes = "A2"
    widths = {1: 12}
    for ci in range(2, len(entity_cols) + 2):
        widths[ci] = 18
    _auto_fit_widths(ws_cmp, widths)

    _atomic_save_workbook(wb, xlsx_path)
    return xlsx_path
