from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astock.paper.engine import run_paper_trading
from astock.paper.excel_book import read_profile_from_excel
from astock.paper.profiles import sync_account_profiles


def _create_market_db(
    db_path: Path,
    *,
    stocks: list[tuple[str, str]],
    bars: list[tuple[str, str, float, float, float, float, float, float]],
    index_bars: list[tuple[str, str, float]] | None = None,
) -> Path:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE fuyao_stock_basic (
            code TEXT PRIMARY KEY,
            name TEXT NOT NULL
        );
        CREATE TABLE fuyao_daily_quote (
            code TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            open REAL,
            close REAL,
            high REAL,
            low REAL,
            volume_shares REAL,
            amount_yuan REAL,
            change REAL,
            PRIMARY KEY (code, trade_date)
        );
        CREATE TABLE fuyao_index_quote (
            thscode TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            close REAL,
            PRIMARY KEY (thscode, trade_date)
        );
        """
    )
    for code, name in stocks:
        conn.execute("INSERT INTO fuyao_stock_basic (code, name) VALUES (?, ?)", (code, name))
    for code, d, o, c, h, l, vol, chg in bars:
        conn.execute(
            """
            INSERT INTO fuyao_daily_quote (code, trade_date, open, close, high, low, volume_shares, amount_yuan, change)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (code, d, o, c, h, l, vol, vol * c, chg),
        )
    for ths, d, c in index_bars or []:
        conn.execute("INSERT INTO fuyao_index_quote (thscode, trade_date, close) VALUES (?, ?, ?)", (ths, d, c))
    conn.commit()
    conn.close()
    return db_path


def _write_configs(base: Path, *, pool_codes: list[str], start_date: str = "2026-12-23") -> Path:
    cfg_dir = base / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    pool_file = cfg_dir / "watch_pool.json"
    pool_file.write_text(
        json.dumps(
            {
                "name": "Excel 测试池",
                "codes": pool_codes,
                "benchmarks": [{"thscode": "000300.SH", "name": "沪深300"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    paper_file = cfg_dir / "paper_accounts.json"
    paper_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "pool_config": str(pool_file),
                "default_initial_cash": 200000.0,
                "fee_rules": {
                    "commission_rate": 0.00025,
                    "min_commission": 5.0,
                    "sell_stamp_duty_rate": 0.0005,
                    "transfer_fee_rate": 0.00001,
                },
                "risk_limits": {
                    "max_single_weight_pct": 40.0,
                    "min_single_weight_pct": 10.0,
                    "max_allowed_single_weight_pct": 50.0,
                    "enforce_t_plus_1": True,
                    "auto_stop_loss": True,
                },
                "watchlist_limits": {
                    "max_personal_codes_per_account": 5,
                    "max_total_pool_codes": 15,
                },
                "accounts": [
                    {
                        "account_id": "deyong_daily",
                        "display_name": "德勇-日线模拟盘",
                        "owner": "deyong",
                        "track": "A_daily",
                        "initial_cash": 200000.0,
                        "start_date": start_date,
                        "enabled": True,
                    },
                ],
                "benchmarks": [
                    {
                        "benchmark_id": "benchmark_equal",
                        "display_name": "基准-监控池等权持有",
                        "type": "equal_weight_pool",
                        "initial_cash": 200000.0,
                    },
                    {
                        "benchmark_id": "benchmark_hs300",
                        "display_name": "基准-沪深300指数",
                        "type": "index",
                        "thscode": "000300.SH",
                        "initial_cash": 200000.0,
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return paper_file


def _put_order(out_dir: Path, account_id: str, filename: str, content: str) -> Path:
    inbox = out_dir / "accounts" / account_id / "orders_inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    p = inbox / filename
    p.write_text(content, encoding="utf-8")
    return p


class TestPaperExcel(unittest.TestCase):
    def test_01_five_sheets_formulas_and_leaderboard_excel(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _write_configs(root, pool_codes=["601225", "002050"])
            mdb = _create_market_db(
                root / "m.db",
                stocks=[("601225", "陕西煤业"), ("002050", "三花智控")],
                bars=[
                    ("601225", "2026-12-23", 10.0, 10.0, 10.1, 9.9, 1e6, 0.0),
                    ("002050", "2026-12-23", 20.0, 20.0, 20.2, 19.8, 1e6, 0.0),
                ],
                index_bars=[("000300.SH", "2026-12-23", 4000.0)],
            )
            ldb = root / "ledger.db"
            out = root / "out"
            gd = root / "gd"
            gd.mkdir()
            ap = root / "active.json"

            sync_account_profiles(
                config_path=cfg, ledger_db_path=ldb, out_dir=out, market_db_path=mdb,
                sync_dir=gd, active_pool_path=ap,
            )
            run_paper_trading(
                config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out,
                sync_dir=gd, active_pool_path=ap,
            )

            acct_dir = gd / "paper_trading" / "accounts" / "deyong_daily"
            xlsx = acct_dir / "deyong_daily.xlsx"
            self.assertTrue(xlsx.is_file())
            self.assertTrue((acct_dir / "portfolio_latest.md").is_file())
            self.assertTrue((acct_dir / "orders_inbox" / "TEMPLATE_ORDER.json").is_file())
            # Clean Google Drive account dir: no duplicate txt or csv
            self.assertFalse((acct_dir / "my_profile.txt").exists())
            self.assertFalse((acct_dir / "trades_ledger.csv").exists())
            self.assertFalse((acct_dir / "nav_history.csv").exists())

            wb = load_workbook(xlsx, data_only=False)
            self.assertEqual(wb.sheetnames, ["配置与自选", "我的钱包", "交易流水", "净值曲线", "最新行情"])

            ws_cfg = wb["配置与自选"]
            self.assertEqual(ws_cfg["A7"].number_format, "@")
            self.assertEqual(ws_cfg["A8"].value, "002050")
            self.assertEqual(ws_cfg["A8"].number_format, "@")

            ws_w = wb["我的钱包"]
            self.assertEqual(ws_w["B2"].value, "='配置与自选'!B2")
            self.assertEqual(ws_w["B3"].value, "=ROUND(B2-D2+SUM('交易流水'!N2:N5000),2)")
            self.assertEqual(ws_w["B4"].value, "=ROUND(SUM(G9:G40),2)")
            self.assertEqual(ws_w["B5"].value, "=ROUND(B3+B4,2)")
            self.assertEqual(ws_w["D3"].value, "=ROUND(B5-B2,2)")
            self.assertEqual(ws_w["D4"].value, "=IF(B2>0,(B5-B2)/B2,0)")
            self.assertEqual(ws_w["D5"].value, "=IF(B5>0,B4/B5,0)")
            self.assertEqual(ws_w["F2"].value, "=ROUND(SUM('交易流水'!M2:M5000),2)")
            self.assertEqual(ws_w["F3"].value, "=ROUND(SUM('交易流水'!Q2:Q5000),2)")
            self.assertEqual(ws_w["F4"].value, "=ROUND(SUM(H9:H40),2)")
            self.assertEqual(ws_w["F5"].value, '=COUNTIF(\'交易流水\'!E2:E5000,"BUY")+COUNTIF(\'交易流水\'!E2:E5000,"SELL")')
            self.assertIn("VLOOKUP(A9,'最新行情'!$A$2:$E$100,2,FALSE)", ws_w["B9"].value)
            self.assertIn("SUMIFS('配置与自选'!$H$7:$H$36,'配置与自选'!$G$7:$G$36,A9)", ws_w["C9"].value)
            self.assertIn("VLOOKUP(A9,'最新行情'!$A$2:$E$100,3,FALSE)", ws_w["F9"].value)
            # Check dropdown DataValidation on 配置与自选!C7:C36 and General format on B3
            self.assertEqual(ws_cfg["B3"].number_format, "General")
            self.assertEqual(ws_cfg["C6"].value, "操作状态(下拉)")
            self.assertEqual(ws_cfg["E6"].value, "备注(选填)")
            self.assertEqual(ws_cfg["G6"].value, "期初持仓代码(6位)")
            dvs = list(ws_cfg.data_validations.dataValidation)
            self.assertEqual(len(dvs), 1)
            self.assertEqual(dvs[0].type, "list")
            self.assertEqual(dvs[0].formula1, '"启用,暂停,只卖不买"')
            self.assertEqual(ws_w["G9"].value, '=IF(A9="","",ROUND(C9*F9,2))')
            self.assertEqual(ws_w["H9"].value, '=IF(A9="","",ROUND((F9-E9)*C9,2))')
            self.assertEqual(ws_w["I9"].value, '=IF(OR(A9="",E9=0,C9=0),"",(F9-E9)/E9)')
            self.assertEqual(ws_w["J9"].value, '=IF(OR(A9="",$B$5=0),"",G9/$B$5)')
            wb.close()

            # Check leaderboard.xlsx has 2 expected sheets
            lb_xlsx = gd / "paper_trading" / "leaderboard.xlsx"
            self.assertTrue(lb_xlsx.is_file())
            wb_lb = load_workbook(lb_xlsx, data_only=True)
            self.assertEqual(wb_lb.sheetnames, ["总排行榜", "每日净值对比"])
            self.assertGreaterEqual(wb_lb["总排行榜"].max_row, 5)
            wb_lb.close()

    def test_02_excel_edit_leading_zero_and_remarks_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _write_configs(root, pool_codes=["601225"])
            mdb = _create_market_db(
                root / "m.db",
                stocks=[("601225", "陕西煤业"), ("002050", "三花智控"), ("300750", "宁德时代")],
                bars=[("601225", "2026-12-23", 10.0, 10.0, 10.0, 10.0, 1e6, 0.0)],
            )
            ldb = root / "ledger.db"
            out = root / "out"
            gd = root / "gd"
            gd.mkdir()
            ap = root / "active.json"

            sync_account_profiles(
                config_path=cfg, ledger_db_path=ldb, out_dir=out, market_db_path=mdb,
                sync_dir=gd, active_pool_path=ap,
            )

            # Simulate user editing Excel in Google Drive:
            # - change initial cash to 300000, weight cap to 30
            # - type integer 2050 (Excel dropped leading zeros!) + remark
            # - add 300750 + remark
            gd_xlsx = gd / "paper_trading" / "accounts" / "deyong_daily" / "deyong_daily.xlsx"
            wb = load_workbook(gd_xlsx)
            ws_cfg = wb["配置与自选"]
            ws_cfg["B2"] = 300000
            ws_cfg["B3"] = 30
            ws_cfg["E7"] = "煤炭底仓"
            ws_cfg["A8"] = 2050  # integer without leading zeros!
            ws_cfg["C8"] = "启用"
            ws_cfg["E8"] = "机器人核心"
            ws_cfg["A9"] = "300750"
            ws_cfg["C9"] = "启用"
            ws_cfg["E9"] = "电池龙头"
            wb.save(gd_xlsx)
            wb.close()

            parsed = read_profile_from_excel(gd_xlsx, {"initial_cash": 200000.0, "max_single_weight_pct": 40.0})
            self.assertEqual(parsed["watchlist"], ["601225", "002050", "300750"])

            res = sync_account_profiles(
                config_path=cfg, ledger_db_path=ldb, out_dir=out, market_db_path=mdb,
                sync_dir=gd, active_pool_path=ap,
            )
            self.assertEqual(res["account_profiles"]["deyong_daily"]["initial_cash"], 300000.0)
            self.assertEqual(res["account_profiles"]["deyong_daily"]["max_single_weight_pct"], 30.0)
            self.assertEqual(res["merged_codes"], ["601225", "002050", "300750"])

            # Verify remarks preserved after re-export!
            wb2 = load_workbook(gd_xlsx, data_only=True)
            ws2 = wb2["配置与自选"]
            self.assertEqual(ws2["A8"].value, "002050")
            self.assertEqual(ws2["E7"].value, "煤炭底仓")
            self.assertEqual(ws2["E8"].value, "机器人核心")
            self.assertEqual(ws2["E9"].value, "电池龙头")
            wb2.close()

    def test_03_wallet_arithmetic_matches_ledger_exact_to_cent_and_tamper_rebuilt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _write_configs(root, pool_codes=["601225", "002050"], start_date="2026-12-23")
            mdb = _create_market_db(
                root / "m.db",
                stocks=[("601225", "陕西煤业"), ("002050", "三花智控")],
                bars=[
                    ("601225", "2026-12-23", 10.0, 10.0, 10.2, 9.8, 1e6, 0.0),
                    ("601225", "2026-12-24", 10.0, 10.0, 10.2, 9.8, 1e6, 0.0),
                    ("601225", "2026-12-25", 12.0, 12.5, 12.6, 11.9, 1e6, 2.5),
                    ("002050", "2026-12-23", 20.0, 20.0, 20.2, 19.8, 1e6, 0.0),
                    ("002050", "2026-12-24", 20.0, 20.5, 20.6, 19.9, 1e6, 0.5),
                    ("002050", "2026-12-25", 20.5, 21.0, 21.2, 20.4, 1e6, 0.5),
                ],
                index_bars=[
                    ("000300.SH", "2026-12-23", 4000.0),
                    ("000300.SH", "2026-12-24", 4020.0),
                    ("000300.SH", "2026-12-25", 4080.0),
                ],
            )
            ldb = root / "ledger.db"
            out = root / "out"
            ap = root / "active.json"

            # Seed initial holding 002050:500:18.0 -> init_pos_cost = 9000.0
            sync_account_profiles(config_path=cfg, ledger_db_path=ldb, out_dir=out, market_db_path=mdb, active_pool_path=ap)
            xlsx = out / "accounts" / "deyong_daily" / "deyong_daily.xlsx"
            wb_init = load_workbook(xlsx)
            ws_i = wb_init["配置与自选"]
            ws_i["G7"] = "002050"
            ws_i["H7"] = 500
            ws_i["I7"] = 18.0
            wb_init.save(xlsx)
            wb_init.close()
            sync_account_profiles(config_path=cfg, ledger_db_path=ldb, out_dir=out, market_db_path=mdb, active_pool_path=ap)

            # Day 2 (12-24): BUY 1000 601225 @ 10.00 with thesis/stop/tp; Day 3 (12-25): SELL 400 601225 @ 12.00
            _put_order(out, "deyong_daily", "20261223.json", json.dumps({"as_of": "2026-12-23", "decisions": [{"code": "601225", "action": "买入建仓", "requested_shares": 1000, "stop_loss_price": 9.2, "take_profit_price": 13.5, "thesis": "高股息防御底仓"}]}))
            _put_order(out, "deyong_daily", "20261224.json", json.dumps({"as_of": "2026-12-24", "decisions": [{"code": "601225", "action": "逢高减仓", "requested_shares": 400, "thesis": "兑现部分波段"}]}))
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, active_pool_path=ap)

            # Tamper with Excel initial cash and delete trade rows -> next run must restore authoritative DB values
            wb_tamper = load_workbook(xlsx)
            wb_tamper["配置与自选"]["B2"] = 9999999
            wb_tamper["交易流水"].delete_rows(2, 5)
            wb_tamper.save(xlsx)
            wb_tamper.close()

            res_re = sync_account_profiles(config_path=cfg, ledger_db_path=ldb, out_dir=out, market_db_path=mdb, active_pool_path=ap)
            self.assertTrue(any("已锁定" in w for w in res_re["account_profiles"]["deyong_daily"]["warnings"]))
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, active_pool_path=ap)

            # Evaluate the Excel formula math directly in Python and assert cent-exact match with SQLite ledger
            conn = sqlite3.connect(ldb)
            conn.row_factory = sqlite3.Row
            acc_db = conn.execute("SELECT initial_cash, cash, initial_positions_cost FROM paper_account WHERE account_id='deyong_daily'").fetchone()
            nav_db = conn.execute("SELECT cash, market_value, total_equity, total_fees_cum, realized_pnl_cum FROM paper_daily_nav WHERE account_id='deyong_daily' ORDER BY trade_date DESC LIMIT 1").fetchone()
            conn.close()

            wb_chk = load_workbook(xlsx, data_only=True)
            ws_cfg_chk = wb_chk["配置与自选"]
            ws_w_chk = wb_chk["我的钱包"]
            ws_t_chk = wb_chk["交易流水"]
            ws_q_chk = wb_chk["最新行情"]

            self.assertAlmostEqual(float(ws_cfg_chk["B2"].value), 200000.0, places=2)
            self.assertEqual(ws_cfg_chk["D2"].value, "已锁定(已有成交)")

            sum_m_fees = sum(float(ws_t_chk.cell(row=r, column=13).value or 0.0) for r in range(2, ws_t_chk.max_row + 1))
            sum_n_cash = sum(float(ws_t_chk.cell(row=r, column=14).value or 0.0) for r in range(2, ws_t_chk.max_row + 1))
            sum_q_rpnl = sum(float(ws_t_chk.cell(row=r, column=17).value or 0.0) for r in range(2, ws_t_chk.max_row + 1))
            b2 = float(ws_cfg_chk["B2"].value)
            d2 = float(ws_w_chk["D2"].value)
            formula_cash = round(b2 - d2 + sum_n_cash, 2)

            self.assertAlmostEqual(d2, float(acc_db["initial_positions_cost"]), places=2)
            self.assertAlmostEqual(formula_cash, float(acc_db["cash"]), places=2)
            self.assertAlmostEqual(formula_cash, float(nav_db["cash"]), places=2)
            self.assertAlmostEqual(round(sum_m_fees, 2), float(nav_db["total_fees_cum"]), places=2)
            self.assertAlmostEqual(round(sum_q_rpnl, 2), float(nav_db["realized_pnl_cum"]), places=2)

            # Verify VLOOKUP prices + SUMIFS share counts produce exact market_value & total_equity
            q_map = {str(ws_q_chk.cell(row=r, column=1).value): float(ws_q_chk.cell(row=r, column=3).value) for r in range(2, ws_q_chk.max_row + 1)}
            init_map: dict[str, int] = {}
            for r in range(7, 37):
                pc = ws_cfg_chk.cell(row=r, column=7).value
                ps = ws_cfg_chk.cell(row=r, column=8).value
                if pc and ps:
                    init_map[str(pc)] = init_map.get(str(pc), 0) + int(ps)
            mv_calc = 0.0
            for r in range(9, 41):
                code = ws_w_chk.cell(row=r, column=1).value
                if not code:
                    continue
                code_s = str(code)
                buys = sum(int(ws_t_chk.cell(row=tr, column=7).value or 0) for tr in range(2, ws_t_chk.max_row + 1) if str(ws_t_chk.cell(row=tr, column=3).value) == code_s and ws_t_chk.cell(row=tr, column=5).value == "BUY")
                sells = sum(int(ws_t_chk.cell(row=tr, column=7).value or 0) for tr in range(2, ws_t_chk.max_row + 1) if str(ws_t_chk.cell(row=tr, column=3).value) == code_s and ws_t_chk.cell(row=tr, column=5).value == "SELL")
                sh_calc = init_map.get(code_s, 0) + buys - sells
                mv_calc += round(sh_calc * q_map[code_s], 2)

            self.assertAlmostEqual(round(mv_calc, 2), float(nav_db["market_value"]), places=2)
            self.assertAlmostEqual(round(formula_cash + mv_calc, 2), float(nav_db["total_equity"]), places=2)
            wb_chk.close()

            # Check portfolio_latest.md memory card columns
            port_md = (out / "accounts" / "deyong_daily" / "portfolio_latest.md").read_text(encoding="utf-8")
            for kw in ("最近买入日", "参考止损", "参考止盈", "入场/持有逻辑", "9.20", "13.50", "高股息防御底仓", "判断逻辑", "兑现部分波段"):
                self.assertIn(kw, port_md)

    def test_04_dropdown_pause_sell_only_and_legacy_4col_compat(self):
        from openpyxl import Workbook

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Backward compatibility with legacy 4-column Excel layout (C6=跟踪状态(自动), D=备注, F:H=期初持仓)
            legacy_xlsx = root / "legacy.xlsx"
            lwb = Workbook()
            lws = lwb.active
            lws.title = "配置与自选"
            lws["B2"] = 150000
            lws["B3"] = 35
            lws["C6"] = "跟踪状态(自动)"
            lws["A7"] = "601225"
            lws["D7"] = "旧备注"
            lws["F7"] = 2050
            lws["G7"] = 200
            lws["H7"] = 20.0
            lwb.save(legacy_xlsx)
            lwb.close()
            lp = read_profile_from_excel(legacy_xlsx, {"initial_cash": 200000.0, "max_single_weight_pct": 40.0})
            self.assertEqual(lp["initial_cash"], 150000.0)
            self.assertEqual(lp["watchlist"], ["601225"])
            self.assertEqual(lp["remarks"]["601225"], "旧备注")
            self.assertEqual(lp["watchlist_entries"][0]["user_status"], "启用")
            self.assertEqual(lp["initial_positions"], [{"code": "002050", "shares": 200, "cost": 20.0}])

            # 2. Full lifecycle: 暂停 (keeps row/remark, skips quota, held goes holding_only, blocks BUY) & 只卖不买 (blocks BUY, allows SELL)
            cfg = _write_configs(root, pool_codes=["601225"], start_date="2026-12-23")
            mdb = _create_market_db(
                root / "m.db",
                stocks=[("601225", "陕西煤业"), ("002050", "三花智控"), ("300750", "宁德时代"), ("600580", "卧龙电驱")],
                bars=[
                    ("601225", "2026-12-23", 10.0, 10.0, 10.2, 9.8, 1e6, 0.0),
                    ("601225", "2026-12-24", 10.0, 10.5, 10.6, 9.9, 1e6, 0.5),
                    ("601225", "2026-12-25", 10.5, 10.6, 10.7, 10.4, 1e6, 0.1),
                    ("002050", "2026-12-23", 20.0, 20.0, 20.2, 19.8, 1e6, 0.0),
                    ("002050", "2026-12-24", 20.0, 21.0, 21.2, 19.9, 1e6, 1.0),
                    ("002050", "2026-12-25", 21.0, 21.5, 21.6, 20.9, 1e6, 0.5),
                    ("300750", "2026-12-23", 100.0, 100.0, 101.0, 99.0, 1e6, 0.0),
                    ("300750", "2026-12-24", 100.0, 101.0, 102.0, 99.5, 1e6, 1.0),
                    ("300750", "2026-12-25", 101.0, 102.0, 103.0, 100.0, 1e6, 1.0),
                ],
            )
            ldb = root / "ledger.db"
            out = root / "out"
            ap = root / "active.json"

            sync_account_profiles(config_path=cfg, ledger_db_path=ldb, out_dir=out, market_db_path=mdb, active_pool_path=ap)
            xlsx = out / "accounts" / "deyong_daily" / "deyong_daily.xlsx"
            wb = load_workbook(xlsx)
            ws = wb["配置与自选"]
            # 601225 (base pool): set to 只卖不买
            ws["C7"] = "只卖不买"
            ws["E7"] = "仅持仓择机卖出"
            # 002050 (initial holding): set to 暂停 (must stay in Excel & enter holding_only!)
            ws["A8"] = "002050"
            ws["C8"] = "暂停"
            ws["E8"] = "暂不新增关注"
            # 300750 (personal enabled)
            ws["A9"] = "300750"
            ws["C9"] = "启用"
            ws["E9"] = "主力跟踪"
            # Seed initial positions for both 601225 and 002050
            ws["G7"] = "601225"
            ws["H7"] = 500
            ws["I7"] = 10.0
            ws["G8"] = "002050"
            ws["H8"] = 200
            ws["I8"] = 20.0
            wb.save(xlsx)
            wb.close()

            res = sync_account_profiles(config_path=cfg, ledger_db_path=ldb, out_dir=out, market_db_path=mdb, active_pool_path=ap)
            prof = res["account_profiles"]["deyong_daily"]
            self.assertEqual(prof["paused_codes"], ["002050"])
            self.assertEqual(prof["sell_only_codes"], ["601225"])
            # 暂停 does not count against personal 5-code quota (only 300750 counts -> 1)
            self.assertEqual(prof["personal_extra_count"], 1)
            self.assertIn("002050", res["holding_only_codes"])

            # Verify 暂停 row & remark preserved in re-exported Excel
            wb2 = load_workbook(xlsx, data_only=True)
            ws2 = wb2["配置与自选"]
            self.assertEqual(ws2["A8"].value, "002050")
            self.assertEqual(ws2["C8"].value, "暂停")
            self.assertEqual(ws2["E8"].value, "暂不新增关注")
            self.assertEqual(ws2["C7"].value, "只卖不买")
            wb2.close()

            # Day 2 (12-24): try BUY on both 601225 (只卖不买) & 002050 (暂停) -> blocked; Day 3 (12-25): SELL 601225 -> allowed
            _put_order(out, "deyong_daily", "20261223.json", json.dumps({
                "as_of": "2026-12-23",
                "decisions": [
                    {"code": "601225", "action": "买入建仓", "requested_shares": 100},
                    {"code": "002050", "action": "买入建仓", "requested_shares": 100},
                ],
            }))
            _put_order(out, "deyong_daily", "20261224.json", json.dumps({
                "as_of": "2026-12-24",
                "decisions": [{"code": "601225", "action": "逢高减仓", "requested_shares": 200}],
            }))
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, active_pool_path=ap)

            conn = sqlite3.connect(ldb)
            statuses = {r[0]: r[1] for r in conn.execute("SELECT code, status FROM paper_order_event WHERE as_of='2026-12-23'").fetchall()}
            self.assertEqual(statuses["601225"], "rejected_sell_only")
            self.assertEqual(statuses["002050"], "rejected_paused_in_watchlist")
            sell_status = conn.execute("SELECT status FROM paper_order_event WHERE as_of='2026-12-24' AND code='601225'").fetchone()[0]
            self.assertEqual(sell_status, "filled")
            conn.close()

            # Verify portfolio_latest.md LLM block includes 禁买约束 & 启用自选股明细
            port_md = (out / "accounts" / "deyong_daily" / "portfolio_latest.md").read_text(encoding="utf-8")
            self.assertIn("启用自选股（仅针对以下标的决策）：300750 宁德时代", port_md)
            self.assertIn("禁买约束（仅许持有/卖出）", port_md)
            self.assertIn("601225(只卖不买)", port_md)
            self.assertIn("002050(已暂停)", port_md)


if __name__ == "__main__":
    unittest.main()
