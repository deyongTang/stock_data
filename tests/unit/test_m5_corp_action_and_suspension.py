from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import fuyao_prod_sync
from astock.paper.engine import init_paper_db, run_paper_trading
from astock.sources.fuyao import FuyaoApiError, date_to_ms, ms_to_compact_time
from astock.sources.fuyao_etf import init_etf_db, sync_etf_dividends
from astock.sources.fuyao_prod import (
    init_prod_db,
    publish_prod_brief,
    sync_prod_valuations,
    validate_prod_snapshot,
)


def _seed_prod_stock(
    conn: sqlite3.Connection,
    code: str,
    name: str,
    dates: list[str],
    *,
    last_val_date: str | None = None,
    price: float = 20.0,
) -> None:
    ths = f"{code}.SH"
    conn.execute(
        "INSERT OR REPLACE INTO fuyao_stock_basic (code, thscode, name, market, list_date, updated_at) VALUES (?, ?, ?, 'SH', '2015-01-01', '2026-12-25')",
        (code, ths, name),
    )
    for d in dates:
        conn.execute(
            """
            INSERT OR REPLACE INTO fuyao_daily_quote (
                code, trade_date, open, close, high, low, volume_shares, volume_lots, amount_yuan,
                change, pct_change, amplitude, adjust, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, 1000000, 10000, ?, 0.0, 0.0, 1.0, 'forward', '2026-12-25')
            """,
            (code, d, price, price, price + 0.5, price - 0.5, 1000000 * price),
        )
    v_d = last_val_date or dates[-1]
    conn.execute(
        """
        INSERT OR REPLACE INTO fuyao_valuation_snapshot (
            code, trade_date, quote_time, close, pe_ttm, pe_mrq, pb_mrq, ps_ttm, pcf_ttm, float_market_cap, fetched_at
        ) VALUES (?, ?, '150000', ?, 10.0, 10.0, 1.5, 2.0, 8.0, 1e11, '2026-12-25')
        """,
        (code, v_d, price),
    )
    conn.execute(
        """
        INSERT OR REPLACE INTO fuyao_financial_statement (
            code, report_date, disclosure_date, operating_income, net_profit, parent_net_profit,
            act_cash_flow_net, assets_total, fetched_at
        ) VALUES (?, '2026-09-30', '2026-10-25', 1e10, 1e9, 9e8, 1.2e9, 5e10, '2026-12-25')
        """,
        (code,),
    )


def _seed_prod_index(conn: sqlite3.Connection, thscode: str, name: str, dates: list[str]) -> None:
    for d in dates:
        conn.execute(
            """
            INSERT OR REPLACE INTO fuyao_index_quote (thscode, index_name, trade_date, open, close, high, low, volume, amount_yuan, fetched_at)
            VALUES (?, ?, ?, 4000.0, 4000.0, 4020.0, 3980.0, 1e8, 1e11, '2026-12-25')
            """,
            (thscode, name, d),
        )


class TestM5CorpActionAndSuspension(unittest.TestCase):
    def test_01_stock_dividend_bonus_identity_excel_and_idempotency(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "config"
            cfg_dir.mkdir()
            pool = cfg_dir / "watch_pool.json"
            pool.write_text(json.dumps({"codes": ["601225"]}, ensure_ascii=False), encoding="utf-8")
            paper_cfg = cfg_dir / "paper_accounts.json"
            paper_cfg.write_text(
                json.dumps({
                    "schema_version": 1,
                    "pool_config": str(pool),
                    "default_initial_cash": 100000.0,
                    "fee_rules": {"commission_rate": 0.00025, "min_commission": 5.0, "sell_stamp_duty_rate": 0.0005, "transfer_fee_rate": 0.00001},
                    "risk_limits": {"max_single_weight_pct": 50.0, "enforce_t_plus_1": True, "auto_stop_loss": True},
                    "accounts": [{"account_id": "acct", "display_name": "除权测试", "owner": "d", "track": "A_daily", "asset_type": "stock", "initial_cash": 100000.0, "start_date": "2026-12-23", "enabled": True}],
                    "benchmarks": [{"benchmark_id": "benchmark_equal", "display_name": "基准-等权", "type": "equal_weight_pool", "initial_cash": 100000.0}],
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            mdb = root / "stock.db"
            mc = sqlite3.connect(mdb)
            mc.executescript(
                """
                CREATE TABLE fuyao_stock_basic (code TEXT PRIMARY KEY, name TEXT NOT NULL);
                CREATE TABLE fuyao_daily_quote (
                    code TEXT, trade_date TEXT, open REAL, close REAL, high REAL, low REAL,
                    volume_shares REAL, amount_yuan REAL, change REAL, PRIMARY KEY(code, trade_date)
                );
                CREATE TABLE fuyao_index_quote (thscode TEXT, trade_date TEXT, close REAL, PRIMARY KEY(thscode, trade_date));
                CREATE TABLE fuyao_corporate_action (
                    code TEXT NOT NULL, ex_date TEXT NOT NULL, dividend_per_share REAL, per_share_bonus REAL,
                    fetched_at TEXT NOT NULL, PRIMARY KEY(code, ex_date)
                );
                INSERT INTO fuyao_stock_basic VALUES ('601225', '陕西煤业');
                INSERT INTO fuyao_daily_quote VALUES ('601225', '2026-12-23', 30.0, 30.0, 30.5, 29.5, 1e6, 3e7, 0.0);
                -- Ex-dividend + bonus day: (30 - 2) / 1.2 = 23.3333
                INSERT INTO fuyao_daily_quote VALUES ('601225', '2026-12-24', 23.33, 23.3333, 23.5, 23.0, 1e6, 2.3e7, 0.0);
                INSERT INTO fuyao_corporate_action VALUES ('601225', '2026-12-24', 2.0, 0.2, '2026-12-24');
                """
            )
            mc.commit()
            mc.close()

            ldb = root / "ledger.db"
            out = root / "out"
            run_paper_trading(config_path=paper_cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, as_of="2026-12-23", init_only=True)
            # Seed 1000 shares @ 30.00 -> cash 70000.00, total equity 100000.00
            lc = sqlite3.connect(ldb)
            lc.execute("UPDATE paper_account SET cash=70000.0, initial_positions_cost=30000.0 WHERE account_id='acct'")
            lc.execute("INSERT INTO paper_position VALUES ('acct', '601225', '陕西煤业', 1000, 1000, 30.0, '2026-12-22', '2026-12-23')")
            lc.commit()
            lc.close()

            run_paper_trading(config_path=paper_cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, as_of="2026-12-24")
            # Re-run to verify strict idempotency
            run_paper_trading(config_path=paper_cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, as_of="2026-12-24")

            lc = sqlite3.connect(ldb)
            lc.row_factory = sqlite3.Row
            acc = lc.execute("SELECT cash, initial_cash FROM paper_account WHERE account_id='acct'").fetchone()
            pos = lc.execute("SELECT shares, sellable_shares, avg_cost FROM paper_position WHERE account_id='acct'").fetchone()
            nav = lc.execute("SELECT * FROM paper_daily_nav WHERE account_id='acct' AND trade_date='2026-12-24'").fetchone()
            ca_cnt = lc.execute("SELECT COUNT(*) FROM paper_corp_action_event WHERE account_id='acct'").fetchone()[0]
            sides = [r[0] for r in lc.execute("SELECT side FROM paper_trade WHERE account_id='acct' ORDER BY trade_id").fetchall()]
            lc.close()

            self.assertEqual(ca_cnt, 1)
            self.assertEqual(sides, ["DIVIDEND", "BONUS"])
            self.assertAlmostEqual(acc["cash"], 72000.0, places=2)
            self.assertEqual(pos["shares"], 1200)
            self.assertEqual(pos["sellable_shares"], 1200)
            self.assertAlmostEqual(pos["avg_cost"], 25.0, places=4)
            # Double-entry identity: total_equity - initial_cash == realized_pnl_cum + unrealized_pnl
            self.assertAlmostEqual(nav["total_equity"], 100000.0, delta=0.05)
            lhs = nav["total_equity"] - acc["initial_cash"]
            rhs = nav["realized_pnl_cum"] + nav["unrealized_pnl"]
            self.assertAlmostEqual(lhs, rhs, delta=0.02)
            self.assertEqual(nav["trade_count_cum"], 0)  # dividend/bonus NOT counted as buy/sell trades!

            # Verify Excel live formulas match ledger
            xlsx = out / "accounts" / "acct" / "acct.xlsx"
            wb = load_workbook(xlsx, data_only=False)
            ws_w = wb["我的钱包"]
            ws_t = wb["交易流水"]
            self.assertIn('"BONUS"', ws_w["C9"].value)
            self.assertEqual(ws_w["F5"].value, '=COUNTIF(\'交易流水\'!E2:E5000,"BUY")+COUNTIF(\'交易流水\'!E2:E5000,"SELL")')
            sum_n = sum(float(ws_t.cell(row=r, column=14).value or 0.0) for r in range(2, ws_t.max_row + 1))
            sum_q = sum(float(ws_t.cell(row=r, column=17).value or 0.0) for r in range(2, ws_t.max_row + 1))
            b2 = float(wb["配置与自选"]["B2"].value)
            d2 = float(ws_w["D2"].value)
            self.assertAlmostEqual(round(b2 - d2 + sum_n, 2), 72000.0, places=2)
            self.assertAlmostEqual(round(sum_q, 2), 2000.0, places=2)
            wb.close()

    def test_02_etf_dividend_sync_and_ledger_settlement(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            etf_db = root / "etf.db"
            ec = init_etf_db(etf_db)
            ec.execute("INSERT INTO etf_basic (code, thscode, name, asset_class, t_plus, limit_pct, is_qdii, updated_at) VALUES ('510300', '510300.SH', '沪深300ETF', 'A股', 1, 10.0, 0, '2026-12-25')")
            ec.execute("INSERT INTO etf_daily_quote (code, trade_date, open, close, high, low, volume_shares, amount_yuan, fetched_at) VALUES ('510300', '2026-12-23', 4.0, 4.0, 4.0, 4.0, 1e6, 4e6, '2026-12-23')")
            ec.execute("INSERT INTO etf_daily_quote (code, trade_date, open, close, high, low, volume_shares, amount_yuan, fetched_at) VALUES ('510300', '2026-12-24', 3.95, 3.95, 3.96, 3.94, 1e6, 3.95e6, '2026-12-24')")
            ec.commit()

            class _FakeDivClient:
                def get(self, path, params=None):
                    self.assert_path = path
                    return {"item": [{"ex_dividend_date_ms": date_to_ms("2026-12-24"), "per_ten_cash_after_tax": 0.50}]}

            st = sync_etf_dividends(ec, _FakeDivClient(), [{"code": "510300", "thscode": "510300.SH"}])
            self.assertEqual(st["rows"], 1)
            dps = ec.execute("SELECT dividend_per_share FROM etf_dividend WHERE code='510300'").fetchone()[0]
            self.assertAlmostEqual(dps, 0.05, places=6)
            ec.close()

            cfg_dir = root / "config"
            cfg_dir.mkdir()
            sp = cfg_dir / "watch_pool.json"
            sp.write_text(json.dumps({"codes": ["601225"]}), encoding="utf-8")
            ep = cfg_dir / "etf_pool.json"
            ep.write_text(json.dumps({"etfs": [{"code": "510300", "thscode": "510300.SH", "name": "沪深300ETF", "t_plus": 1, "limit_pct": 10.0, "is_qdii": False}]}), encoding="utf-8")
            pc = cfg_dir / "paper_accounts.json"
            pc.write_text(json.dumps({
                "schema_version": 1, "pool_config": str(sp), "etf_pool_config": str(ep),
                "accounts": [{"account_id": "etf1", "display_name": "ETF", "owner": "d", "track": "C_etf_weekly", "asset_type": "etf", "initial_cash": 100000.0, "start_date": "2026-12-23", "enabled": True}],
                "benchmarks": [],
            }), encoding="utf-8")

            stock_db = root / "stock.db"
            sc = sqlite3.connect(stock_db)
            sc.executescript(
                """
                CREATE TABLE fuyao_stock_basic (code TEXT PRIMARY KEY, name TEXT);
                CREATE TABLE fuyao_daily_quote (code TEXT, trade_date TEXT, open REAL, close REAL, high REAL, low REAL, volume_shares REAL, amount_yuan REAL, change REAL, PRIMARY KEY(code, trade_date));
                CREATE TABLE fuyao_index_quote (thscode TEXT, trade_date TEXT, close REAL, PRIMARY KEY(thscode, trade_date));
                INSERT INTO fuyao_stock_basic VALUES ('601225', '陕西煤业');
                INSERT INTO fuyao_daily_quote VALUES ('601225', '2026-12-23', 10, 10, 10, 10, 1e6, 1e7, 0);
                INSERT INTO fuyao_daily_quote VALUES ('601225', '2026-12-24', 10, 10, 10, 10, 1e6, 1e7, 0);
                """
            )
            sc.commit()
            sc.close()

            ldb = root / "ledger.db"
            out = root / "out"
            run_paper_trading(config_path=pc, market_db_path=stock_db, ledger_db_path=ldb, out_dir=out, etf_market_db_path=etf_db, as_of="2026-12-23", init_only=True)
            lc = sqlite3.connect(ldb)
            lc.execute("UPDATE paper_account SET cash=60000.0, initial_positions_cost=40000.0 WHERE account_id='etf1'")
            lc.execute("INSERT INTO paper_position VALUES ('etf1', '510300', '沪深300ETF', 10000, 10000, 4.0, '2026-12-22', '2026-12-23')")
            lc.commit()
            lc.close()

            run_paper_trading(config_path=pc, market_db_path=stock_db, ledger_db_path=ldb, out_dir=out, etf_market_db_path=etf_db, as_of="2026-12-24")
            lc = sqlite3.connect(ldb)
            self.assertAlmostEqual(lc.execute("SELECT cash FROM paper_account WHERE account_id='etf1'").fetchone()[0], 60500.0, places=2)
            self.assertEqual(lc.execute("SELECT COUNT(*) FROM paper_corp_action_event WHERE account_id='etf1'").fetchone()[0], 1)
            lc.close()

    def test_03_single_stock_suspension_isolation_and_strict_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "prod.db"
            conn = init_prod_db(db)
            dates = ["2026-12-23", "2026-12-24", "2026-12-25"]
            _seed_prod_index(conn, "000300.SH", "沪深300", dates)
            _seed_prod_stock(conn, "601225", "陕西煤业", dates, price=20.0)
            # 600580 suspended on 2026-12-25 (last bar & val on 2026-12-24)
            _seed_prod_stock(conn, "600580", "卧龙电驱", dates[:2], last_val_date="2026-12-24", price=15.0)
            conn.commit()

            benches = [("000300.SH", "沪深300")]
            # 1) 2-stock pool, 1 suspended, benchmark complete -> PASS with suspended_codes=['600580']
            gate = validate_prod_snapshot(conn, ["601225", "600580"], benches, expected_trade_date="2026-12-25")
            self.assertTrue(gate["passed"], f"unexpected errors: {gate['errors']}")
            self.assertEqual(gate["suspended_codes"], ["600580"])

            out_dir = root / "out"
            pub = publish_prod_brief(conn, ["601225", "600580"], benches, out_dir, expected_trade_date="2026-12-25")
            md = Path(pub["md_path"]).read_text(encoding="utf-8")
            js = json.loads(Path(pub["json_path"]).read_text(encoding="utf-8"))
            self.assertIn("【停牌提示】", md)
            self.assertEqual(js["suspended_codes"], ["600580"])
            s_map = {s["basic"]["code"]: s for s in js["stocks"]}
            self.assertTrue(s_map["600580"]["suspended"])
            self.assertFalse(s_map["601225"]["suspended"])

            # 2) Single-stock pool stale -> MUST fail closed!
            gate_single = validate_prod_snapshot(conn, ["600580"], benches, expected_trade_date="2026-12-25")
            self.assertFalse(gate_single["passed"])

            # 3) All stocks stale -> MUST fail closed!
            gate_all_stale = validate_prod_snapshot(conn, ["601225", "600580"], benches, expected_trade_date="2026-12-26")
            self.assertFalse(gate_all_stale["passed"])

            # 4) Benchmark missing on target date -> MUST fail closed!
            conn.execute("DELETE FROM fuyao_index_quote WHERE trade_date='2026-12-25'")
            conn.commit()
            gate_no_bench = validate_prod_snapshot(conn, ["601225", "600580"], benches, expected_trade_date="2026-12-25")
            self.assertFalse(gate_no_bench["passed"])
            conn.close()

    def test_04_online_sync_suspension_isolation_vs_all_missing_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "prod.db"
            conn = init_prod_db(db)
            dates = ["2026-12-23", "2026-12-24"]
            _seed_prod_index(conn, "000300.SH", "沪深300", dates)
            _seed_prod_stock(conn, "601225", "陕西煤业", dates, price=20.0)
            _seed_prod_stock(conn, "600580", "卧龙电驱", dates, price=15.0)
            conn.commit()
            conn.close()

            pool_file = root / "pool.json"
            pool_file.write_text(json.dumps({"codes": ["601225", "600580"], "benchmarks": [{"thscode": "000300.SH", "name": "沪深300"}]}), encoding="utf-8")
            out_dir = root / "out"

            def _mock_quotes(c, cl, codes, *extra, **kw):
                # 601225 fresh on 12-25; 600580 suspended (no 12-25 bar)
                for d in ("2026-12-25",):
                    c.execute("INSERT OR REPLACE INTO fuyao_daily_quote (code, trade_date, open, close, high, low, volume_shares, volume_lots, amount_yuan, change, pct_change, amplitude, adjust, fetched_at) VALUES ('601225', ?, 20, 20.5, 20.6, 19.9, 1e6, 1e4, 2e7, 0.5, 2.5, 3.5, 'forward', '2026-12-25')", (d,))
                return {"rows": 1, "per_code_rows": {"601225": 1, "600580": 0}, "per_code_max_date": {"601225": "2026-12-25", "600580": "2026-12-24"}}

            def _mock_val(c, cl, codes, **kw):
                c.execute("INSERT OR REPLACE INTO fuyao_valuation_snapshot (code, trade_date, quote_time, close, pe_ttm, pe_mrq, pb_mrq, ps_ttm, pcf_ttm, float_market_cap, fetched_at) VALUES ('601225', '2026-12-25', '150000', 20.5, 10, 10, 1.5, 2, 8, 1e11, '2026-12-25')")
                return {"rows": 1, "trade_date": "2026-12-25", "per_code_dates": {"601225": "2026-12-25"}}

            def _mock_idx(c, cl, benches, *extra, **kw):
                c.execute("INSERT OR REPLACE INTO fuyao_index_quote (thscode, index_name, trade_date, open, close, high, low, volume, amount_yuan, fetched_at) VALUES ('000300.SH', '沪深300', '2026-12-25', 4000, 4010, 4020, 3990, 1e8, 1e11, '2026-12-25')")
                return {"rows": 1, "indices": 1, "skipped": [], "per_index_max_date": {"000300.SH": "2026-12-25"}}

            def _noop(*args, **kwargs):
                return {"codes": 2, "stocks": 2, "boards": 0, "industry_indices": [], "rows": 0, "periods": 0, "indicator_errors": 0, "notices": 0, "interpreted": 0, "anomalies": 0, "hot_ranks": 0, "dragon_tiger": 0, "saved": 0, "filtered_out": 0, "skipped": []}

            with (
                mock.patch.object(fuyao_prod_sync, "load_api_key", return_value="fake"),
                mock.patch.object(fuyao_prod_sync, "FuyaoClient", return_value=mock.MagicMock()),
                mock.patch.object(fuyao_prod_sync, "sync_prod_basic_and_boards", side_effect=_noop),
                mock.patch.object(fuyao_prod_sync, "sync_prod_daily_quotes", side_effect=_mock_quotes),
                mock.patch.object(fuyao_prod_sync, "sync_prod_index_quotes", side_effect=_mock_idx),
                mock.patch.object(fuyao_prod_sync, "sync_prod_valuations", side_effect=_mock_val),
                mock.patch.object(fuyao_prod_sync, "sync_prod_corporate_actions", side_effect=_noop),
                mock.patch.object(fuyao_prod_sync, "sync_prod_financials", side_effect=_noop),
                mock.patch.object(fuyao_prod_sync, "sync_prod_notices", side_effect=_noop),
                mock.patch.object(fuyao_prod_sync, "sync_prod_market_sentiment", side_effect=_noop),
                mock.patch.object(fuyao_prod_sync, "sync_prod_special_signals", side_effect=_noop),
                mock.patch.object(fuyao_prod_sync, "sync_prod_filtered_news", side_effect=_noop),
            ):
                rc = fuyao_prod_sync.main(["--pool", str(pool_file), "--db", str(db), "--out-dir", str(out_dir), "--as-of", "2026-12-25", "--no-futu"])
            self.assertEqual(rc, 0)
            latest_manifest = json.loads((out_dir / "latest.json").read_text(encoding="utf-8"))
            self.assertEqual(latest_manifest["as_of"], "2026-12-25")

            # Now simulate ALL stocks missing on 2026-12-26 -> must return non-zero and leave latest.json untouched
            def _mock_empty_q(*args, **kwargs):
                return {"rows": 0, "per_code_rows": {"601225": 0, "600580": 0}, "per_code_max_date": {}}

            def _mock_empty_v(*args, **kwargs):
                return {"rows": 0, "trade_date": None, "per_code_dates": {}}

            with (
                mock.patch.object(fuyao_prod_sync, "load_api_key", return_value="fake"),
                mock.patch.object(fuyao_prod_sync, "FuyaoClient", return_value=mock.MagicMock()),
                mock.patch.object(fuyao_prod_sync, "sync_prod_basic_and_boards", side_effect=_noop),
                mock.patch.object(fuyao_prod_sync, "sync_prod_daily_quotes", side_effect=_mock_empty_q),
                mock.patch.object(fuyao_prod_sync, "sync_prod_index_quotes", side_effect=_mock_idx),
                mock.patch.object(fuyao_prod_sync, "sync_prod_valuations", side_effect=_mock_empty_v),
                mock.patch.object(fuyao_prod_sync, "sync_prod_corporate_actions", side_effect=_noop),
                mock.patch.object(fuyao_prod_sync, "sync_prod_financials", side_effect=_noop),
                mock.patch.object(fuyao_prod_sync, "sync_prod_notices", side_effect=_noop),
                mock.patch.object(fuyao_prod_sync, "sync_prod_market_sentiment", side_effect=_noop),
                mock.patch.object(fuyao_prod_sync, "sync_prod_special_signals", side_effect=_noop),
                mock.patch.object(fuyao_prod_sync, "sync_prod_filtered_news", side_effect=_noop),
            ):
                rc2 = fuyao_prod_sync.main(["--pool", str(pool_file), "--db", str(db), "--out-dir", str(out_dir), "--as-of", "2026-12-26", "--no-futu"])
            self.assertNotEqual(rc2, 0)
            self.assertEqual(json.loads((out_dir / "latest.json").read_text(encoding="utf-8"))["as_of"], "2026-12-25")

    def test_05_non_trading_day_valuation_align_passes_when_prices_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "prod.db"
            conn = init_prod_db(db)
            dates = ["2026-12-23", "2026-12-24", "2026-12-25"]
            _seed_prod_index(conn, "000300.SH", "沪深300", dates)
            _seed_prod_stock(conn, "688825", "长鑫科技", dates, last_val_date="2026-12-24", price=36.98)
            _seed_prod_stock(conn, "601225", "陕西煤业", dates, last_val_date="2026-12-24", price=20.00)
            conn.commit()

            # Simulate weekend 2026-12-26 10:15:00 wall-clock timestamp with 2026-12-25 close prices
            sat_ts = date_to_ms("2026-12-26") + 10 * 3600 * 1000 + 15 * 60 * 1000
            expected_qt = ms_to_compact_time(sat_ts)

            class _WeekendClient:
                def get(self, path, params=None):
                    if path == "/api/a-share/valuations/snapshot":
                        return {
                            "timestamp": sat_ts,
                            "item": [
                                {"thscode": "688825.SH", "pe_ttm": 18.034814, "pe_mrq": 18.0, "pb_mrq": 2.5, "ps_ttm": 4.0, "pcf_ttm": 12.0},
                                {"thscode": "601225.SH", "pe_ttm": 9.8, "pe_mrq": 9.5, "pb_mrq": 1.8, "ps_ttm": 1.2, "pcf_ttm": 7.0},
                            ],
                        }
                    if path == "/api/a-share/prices/snapshot":
                        return {
                            "timestamp": sat_ts,
                            "item": [
                                {"thscode": "688825.SH", "last_price": 36.98},
                                # Within 0.5% tolerance (0.25% diff)
                                {"thscode": "601225.SH", "last_price": 20.05},
                            ],
                        }
                    if path == "/api/a-share/auction/snapshot":
                        return {
                            "timestamp": sat_ts,
                            "item": [
                                {"thscode": "688825.SH", "float_market_cap": 1.2e11},
                                {"thscode": "601225.SH", "float_market_cap": 1.9e11},
                            ],
                        }
                    raise AssertionError(f"unexpected endpoint: {path}")

            stats = sync_prod_valuations(
                conn,
                _WeekendClient(),
                ["688825", "601225"],
                expected_trade_date="2026-12-25",
                allow_non_trading_snap_align=True,
            )
            self.assertEqual(stats["rows"], 2)
            self.assertEqual(stats["trade_date"], "2026-12-25")
            self.assertEqual(stats["per_code_dates"], {"688825": "2026-12-25", "601225": "2026-12-25"})

            row = conn.execute(
                "SELECT trade_date, quote_time, pe_ttm, close FROM fuyao_valuation_snapshot WHERE code='688825' AND trade_date='2026-12-25'"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["quote_time"], expected_qt)
            self.assertAlmostEqual(row["pe_ttm"], 18.034814, places=6)
            sat_cnt = conn.execute("SELECT COUNT(*) FROM fuyao_valuation_snapshot WHERE trade_date='2026-12-26'").fetchone()[0]
            self.assertEqual(sat_cnt, 0)

            gate = validate_prod_snapshot(
                conn, ["688825", "601225"], [("000300.SH", "沪深300")], expected_trade_date="2026-12-25"
            )
            self.assertTrue(gate["passed"], f"unexpected errors: {gate['errors']}")
            conn.close()

            # Verify CLI wiring passes allow_non_trading_snap_align=True only when not as_of and is_trading is False
            pool_file = root / "pool.json"
            pool_file.write_text(json.dumps({"codes": ["688825"], "benchmarks": [{"thscode": "000300.SH", "name": "沪深300"}]}), encoding="utf-8")
            captured: list[tuple[bool, str | None, bool]] = []

            for is_td, extra_args, exp_flag in (
                (False, [], True),
                (True, [], False),
                (False, ["--as-of", "2026-12-25"], False),
            ):
                def _cap_val(c, cl, codes, *, expected_trade_date=None, allow_non_trading_snap_align=False):
                    captured.append((is_td, expected_trade_date, allow_non_trading_snap_align))
                    raise FuyaoApiError("stop after capture")

                with (
                    mock.patch.object(fuyao_prod_sync, "load_api_key", return_value="fake"),
                    mock.patch.object(fuyao_prod_sync, "FuyaoClient", return_value=mock.MagicMock()),
                    mock.patch.object(fuyao_prod_sync, "is_a_share_trading_day", return_value=is_td),
                    mock.patch.object(fuyao_prod_sync, "latest_a_share_trading_day", return_value="2026-12-25"),
                    mock.patch.object(fuyao_prod_sync, "sync_prod_basic_and_boards", return_value={"codes": 1, "boards": 0, "industry_indices": []}),
                    mock.patch.object(fuyao_prod_sync, "sync_prod_daily_quotes", return_value={"rows": 1, "per_code_rows": {"688825": 1}, "per_code_max_date": {"688825": "2026-12-25"}}),
                    mock.patch.object(fuyao_prod_sync, "sync_prod_index_quotes", return_value={"rows": 1, "indices": 1, "skipped": [], "per_index_max_date": {"000300.SH": "2026-12-25"}}),
                    mock.patch.object(fuyao_prod_sync, "sync_prod_valuations", side_effect=_cap_val),
                ):
                    rc = fuyao_prod_sync.main(["--pool", str(pool_file), "--db", str(db), "--out-dir", str(root / "out"), "--no-futu", *extra_args])
                self.assertNotEqual(rc, 0)
                self.assertEqual(captured[-1][2], exp_flag)

    def test_06_non_trading_day_valuation_align_fail_closed_on_mismatch_or_no_comparable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "prod.db"
            conn = init_prod_db(db)
            dates = ["2026-12-24", "2026-12-25"]
            _seed_prod_index(conn, "000300.SH", "沪深300", dates)
            _seed_prod_stock(conn, "688825", "长鑫科技", dates, last_val_date="2026-12-24", price=36.98)
            _seed_prod_stock(conn, "601225", "陕西煤业", dates, last_val_date="2026-12-24", price=20.00)
            conn.commit()
            sat_ts = date_to_ms("2026-12-26") + 10 * 3600 * 1000

            class _MismatchClient:
                def get(self, path, params=None):
                    if path == "/api/a-share/valuations/snapshot":
                        return {"timestamp": sat_ts, "item": [{"thscode": "688825.SH", "pe_ttm": 18.0}, {"thscode": "601225.SH", "pe_ttm": 9.8}]}
                    if path == "/api/a-share/prices/snapshot":
                        return {"timestamp": sat_ts, "item": [{"thscode": "688825.SH", "last_price": 36.98}, {"thscode": "601225.SH", "last_price": 20.20}]}  # +1.0% > 0.5%
                    return {"timestamp": sat_ts, "item": []}

            stats = sync_prod_valuations(
                conn, _MismatchClient(), ["688825", "601225"],
                expected_trade_date="2026-12-25", allow_non_trading_snap_align=True,
            )
            self.assertEqual(stats["trade_date"], "2026-12-26")
            self.assertEqual(stats["per_code_dates"], {"688825": "2026-12-26", "601225": "2026-12-26"})

            # Zero comparable symbols (delete quote for expected_trade_date) -> MUST NOT align
            conn.execute("DELETE FROM fuyao_daily_quote WHERE trade_date='2026-12-25'")
            conn.execute("DELETE FROM fuyao_valuation_snapshot WHERE trade_date='2026-12-26'")
            conn.commit()

            class _MatchClient:
                def get(self, path, params=None):
                    if path == "/api/a-share/valuations/snapshot":
                        return {"timestamp": sat_ts, "item": [{"thscode": "688825.SH", "pe_ttm": 18.0}]}
                    if path == "/api/a-share/prices/snapshot":
                        return {"timestamp": sat_ts, "item": [{"thscode": "688825.SH", "last_price": 36.98}]}
                    return {"timestamp": sat_ts, "item": []}

            stats2 = sync_prod_valuations(
                conn, _MatchClient(), ["688825"],
                expected_trade_date="2026-12-25", allow_non_trading_snap_align=True,
            )
            self.assertEqual(stats2["trade_date"], "2026-12-26")
            conn.close()

    def test_07_non_trading_day_valuation_align_fail_closed_when_flag_false_or_earlier(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "prod.db"
            conn = init_prod_db(db)
            dates = ["2026-12-24", "2026-12-25"]
            _seed_prod_index(conn, "000300.SH", "沪深300", dates)
            _seed_prod_stock(conn, "688825", "长鑫科技", dates, last_val_date="2026-12-24", price=36.98)
            conn.commit()
            sat_ts = date_to_ms("2026-12-26") + 10 * 3600 * 1000
            thu_ts = date_to_ms("2026-12-24") + 15 * 3600 * 1000

            def _make_client(ts):
                class _C:
                    def get(self, path, params=None):
                        if path == "/api/a-share/valuations/snapshot":
                            return {"timestamp": ts, "item": [{"thscode": "688825.SH", "pe_ttm": 18.0}]}
                        if path == "/api/a-share/prices/snapshot":
                            return {"timestamp": ts, "item": [{"thscode": "688825.SH", "last_price": 36.98}]}
                        return {"timestamp": ts, "item": []}
                return _C()

            # 1) allow_non_trading_snap_align=False -> MUST keep raw 2026-12-26
            stats_off = sync_prod_valuations(
                conn, _make_client(sat_ts), ["688825"],
                expected_trade_date="2026-12-25", allow_non_trading_snap_align=False,
            )
            self.assertEqual(stats_off["trade_date"], "2026-12-26")

            # 2) v_date < expected_trade_date -> MUST keep raw 2026-12-24 even when flag=True
            stats_old = sync_prod_valuations(
                conn, _make_client(thu_ts), ["688825"],
                expected_trade_date="2026-12-25", allow_non_trading_snap_align=True,
            )
            self.assertEqual(stats_old["trade_date"], "2026-12-24")
            self.assertIsNone(
                conn.execute("SELECT 1 FROM fuyao_valuation_snapshot WHERE code='688825' AND trade_date='2026-12-25'").fetchone()
            )
            conn.close()


if __name__ == "__main__":
    unittest.main()
