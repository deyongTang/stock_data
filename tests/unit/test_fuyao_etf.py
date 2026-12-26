from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astock.delivery.prod_delivery import load_verified_latest_release, sync_etf_release_to_gdrive_dir
from astock.paper.engine import run_paper_trading
from astock.paper.profiles import sync_account_profiles
from astock.sources.fuyao import date_to_ms
from astock.sources.fuyao_etf import (
    EtfQualityGateError,
    build_etf_brief,
    init_etf_db,
    publish_etf_brief,
    sync_and_publish_etf_staging,
    validate_etf_snapshot,
)


def _gen_trading_days(n: int, end: date = date(2026, 12, 25)) -> list[str]:
    out: list[str] = []
    cur = end
    while len(out) < n:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur -= timedelta(days=1)
    out.reverse()
    return out


class _FakeEtfClient:
    def __init__(self, etfs: list[dict], dates: list[str], *, corrupt_ohlc_code: str | None = None):
        self.etfs = {e["thscode"]: e for e in etfs}
        self.dates = dates
        self.corrupt_ohlc_code = corrupt_ohlc_code

    def get(self, path: str, params: dict | None = None):
        params = params or {}
        if path == "/api/fund/profile/detail":
            ths = params["thscode"]
            e = self.etfs[ths]
            return {
                "fund_name": e["name"],
                "estab_date": "2018-01-01",
                "mgmt_name": "测试基金公司",
                "manager_name": "张三",
                "fund_scale": 5.2e10,
                "unit_nav": 1.0,
            }
        if path == "/api/fund/market/historical-batch":
            req_list = [s.strip() for s in params["thscodes"].split(",") if s.strip()]
            groups = []
            for ths in req_list:
                code = ths.split(".")[0]
                items = []
                for idx, d in enumerate(self.dates):
                    base = 1.0 + idx * 0.002 + (0.01 if (idx % 3 == 0) else -0.005)
                    if code == "513100":
                        base = 1.2033  # +20.33% premium vs nav=1.0000
                    elif code == "518880":
                        base = 5.0 + idx * 0.005 + (0.02 if (idx % 4 == 0) else -0.01)
                    elif code == "511090":
                        base = 1.10 + idx * 0.0005
                    o = base
                    c = base * 1.002
                    h = base * 1.008
                    l = base * 0.995
                    if self.corrupt_ohlc_code == code and idx == len(self.dates) - 1:
                        l = h + 1.0  # inverted OHLC
                    items.append({
                        "date_ms": date_to_ms(d),
                        "open_price": round(o, 4),
                        "high_price": round(h, 4),
                        "low_price": round(l, 4),
                        "close_price": round(c, 4),
                        "volume": 1e7,
                        "turnover": 2e8,
                    })
                groups.append({"thscode": ths, "item": items})
            return {"item": groups}
        if path == "/api/fund/performance/nav":
            ths = params["thscode"]
            code = ths.split(".")[0]
            if code == "513100":
                un = 1.0000
            elif code == "518880":
                un = 5.0 + (len(self.dates) - 1) * 0.005
            elif code == "511090":
                un = 1.10 + (len(self.dates) - 1) * 0.0005
            else:
                un = 1.0 + (len(self.dates) - 1) * 0.002
            return {"item": [{"nav_date": self.dates[-1], "unit_nav": round(un, 4), "adj_nav": round(un * 1.1, 4)}]}
        if path == "/api/fund/performance/indicators-historical":
            ths = params["thscode"]
            code = ths.split(".")[0]
            pe5 = None if code in ("518880", "511090", "513100") else 42.5
            return {"item": [{"date_ms": date_to_ms(self.dates[-1]), "rsi_pct": 58.3, "donchian_channel": 0.65, "track_index_pe_ttm_five_year_percentile": pe5}]}
        if path == "/api/fund/performance/returns":
            return {"return_week": 1.2, "return_month": 3.4, "return_tmonth": 5.6, "return_hyear": 8.9, "return_year": 12.3, "return_nowyear": 11.1}
        if path == "/api/fund/performance/drawdowns":
            return {"month": -1.5, "tmonth": -3.2, "year": -8.1, "nowyear": -7.5, "now": -2.0}
        if path == "/api/fund/portfolio/holdings":
            ths = params["thscode"]
            code = ths.split(".")[0]
            if code in ("518880", "511090"):
                return {"item": []}
            return {
                "stock_ratio_pct": 95.2,
                "main_industry": "信息技术",
                "item": [
                    {"ticker": "600519", "stock_name": "贵州茅台", "hold_ratio": 5.2},
                    {"ticker": "300750", "stock_name": "宁德时代", "hold_ratio": 4.1},
                ],
            }
        if path == "/api/fund/corporate-actions/dividends":
            ths = params["thscode"]
            if ths == "510300.SH":
                return {"item": [{"ex_dividend_date_ms": date_to_ms(self.dates[-1]), "per_ten_cash_after_tax": 0.50}]}
            return {"item": []}
        raise AssertionError(f"unexpected endpoint: {path}")


class TestFuyaoEtf(unittest.TestCase):
    def test_01_etf_sync_staging_gate_brief_and_drive_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            etfs = [
                {"code": "510300", "thscode": "510300.SH", "name": "沪深300ETF", "asset_class": "A股大盘", "t_plus": 1, "limit_pct": 10.0, "is_qdii": False},
                {"code": "513100", "thscode": "513100.SH", "name": "纳指ETF", "asset_class": "美股科技", "t_plus": 0, "limit_pct": 10.0, "is_qdii": True},
                {"code": "518880", "thscode": "518880.SH", "name": "黄金ETF", "asset_class": "大宗商品", "t_plus": 0, "limit_pct": 10.0, "is_qdii": False},
                {"code": "511090", "thscode": "511090.SH", "name": "30年国债ETF", "asset_class": "利率债", "t_plus": 0, "limit_pct": 10.0, "is_qdii": False},
            ]
            pool_file = root / "etf_pool.json"
            pool_file.write_text(
                json.dumps({"name": "测试ETF池", "etfs": etfs, "balanced_benchmark_weights": {"510300": 0.5, "518880": 0.25, "511090": 0.25}}, ensure_ascii=False),
                encoding="utf-8",
            )
            dates = _gen_trading_days(130, date(2026, 12, 25))
            db_path = root / "fuyao_etf.db"
            out_dir = root / "reports_etf"
            gd_dir = root / "gdrive"
            gd_dir.mkdir()

            client = _FakeEtfClient(etfs, dates)
            pub = sync_and_publish_etf_staging(
                client=client, pool_path=pool_file, db_path=db_path, out_dir=out_dir,
                expected_trade_date=dates[-1],
            )
            self.assertEqual(pub["status"], "success")
            self.assertTrue((out_dir / "latest.json").is_file())
            md_text = Path(pub["md_path"]).read_text(encoding="utf-8")
            js_data = json.loads(Path(pub["json_path"]).read_text(encoding="utf-8"))

            # Verify QDII high premium (>20%) alert
            self.assertIn("严禁追高(高溢价)", md_text)
            nasdaq = [e for e in js_data["etfs"] if e["code"] == "513100"][0]
            self.assertGreater(nasdaq["premium_pct"], 20.0)
            self.assertIsNone(nasdaq["track_pe_5y_pct"])  # missing PE preserved as None, never 0!

            # Verify non-zero risk parity weights sum to 100.00%
            rp = js_data["risk_parity_weights_pct"]
            valid_rp = [v for v in rp.values() if v is not None]
            self.assertGreater(len(valid_rp), 0)
            self.assertAlmostEqual(sum(valid_rp), 100.0, places=2)
            # Verify gold/bond have no stock holdings note
            self.assertIn("无股票重仓", md_text)
            self.assertIn("多头趋势", md_text)

            # Verify Google Drive ETF cold/hot archive layout
            rel = load_verified_latest_release(out_dir)
            state_path = root / "delivery_state.json"
            gd_res = sync_etf_release_to_gdrive_dir(rel, gd_dir, state_path=state_path)
            self.assertEqual(gd_res["status"], "synced")
            self.assertTrue((gd_dir / "etf_allocation_report_latest.md").is_file())
            self.assertTrue((gd_dir / "archive" / "etf" / "2026-12" / "etf_allocation_report_20261225.md").is_file())
            self.assertFalse((gd_dir / "etf_allocation_report_20261225.md").exists())
            # Dedup works
            gd_res2 = sync_etf_release_to_gdrive_dir(rel, gd_dir, state_path=state_path)
            self.assertEqual(gd_res2["status"], "skipped_duplicate")

            # Verify staging rollback when OHLC inverted -> production DB & latest.json untouched
            orig_latest = (out_dir / "latest.json").read_text(encoding="utf-8")
            bad_client = _FakeEtfClient(etfs, dates, corrupt_ohlc_code="510300")
            with self.assertRaises(EtfQualityGateError):
                sync_and_publish_etf_staging(
                    client=bad_client, pool_path=pool_file, db_path=db_path, out_dir=out_dir,
                    expected_trade_date=dates[-1],
                )
            self.assertEqual((out_dir / "latest.json").read_text(encoding="utf-8"), orig_latest)
            conn = sqlite3.connect(db_path)
            fail_cnt = conn.execute("SELECT COUNT(*) FROM etf_sync_run WHERE status='gate_failed'").fetchone()[0]
            self.assertEqual(fail_cnt, 1)
            conn.close()

    def test_02_etf_paper_trading_fees_t0_t1_limits_weekly_and_balanced_benchmark(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "config"
            cfg_dir.mkdir(parents=True)
            stock_pool = cfg_dir / "watch_pool.json"
            stock_pool.write_text(json.dumps({"codes": ["601225"]}, ensure_ascii=False), encoding="utf-8")
            etf_pool = cfg_dir / "etf_pool.json"
            etf_pool.write_text(
                json.dumps(
                    {
                        "name": "测试ETF池",
                        "etfs": [
                            {"code": "510300", "thscode": "510300.SH", "name": "沪深300ETF", "asset_class": "A股", "t_plus": 1, "limit_pct": 10.0, "is_qdii": False},
                            {"code": "588000", "thscode": "588000.SH", "name": "科创50ETF", "asset_class": "科创", "t_plus": 1, "limit_pct": 20.0, "is_qdii": False},
                            {"code": "518880", "thscode": "518880.SH", "name": "黄金ETF", "asset_class": "黄金", "t_plus": 0, "limit_pct": 10.0, "is_qdii": False},
                            {"code": "511090", "thscode": "511090.SH", "name": "30年国债ETF", "asset_class": "债", "t_plus": 0, "limit_pct": 10.0, "is_qdii": False},
                        ],
                        "balanced_benchmark_weights": {"510300": 0.50, "518880": 0.25, "511090": 0.25},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            paper_cfg = cfg_dir / "paper_accounts.json"
            paper_cfg.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "pool_config": str(stock_pool),
                        "etf_pool_config": str(etf_pool),
                        "default_initial_cash": 200000.0,
                        "fee_rules": {"commission_rate": 0.00025, "min_commission": 5.0, "sell_stamp_duty_rate": 0.0005, "transfer_fee_rate": 0.00001},
                        "etf_fee_rules": {"commission_rate": 0.00025, "min_commission": 5.0, "sell_stamp_duty_rate": 0.0, "transfer_fee_rate": 0.0},
                        "risk_limits": {"max_single_weight_pct": 40.0, "min_single_weight_pct": 10.0, "max_allowed_single_weight_pct": 50.0, "enforce_t_plus_1": True, "auto_stop_loss": True},
                        "watchlist_limits": {"max_personal_codes_per_account": 5, "max_total_pool_codes": 15},
                        "accounts": [
                            {"account_id": "deyong_daily", "display_name": "德勇个股", "owner": "d", "track": "A_daily", "asset_type": "stock", "initial_cash": 200000.0, "start_date": "2026-12-22", "enabled": True},
                            {"account_id": "deyong_etf_weekly", "display_name": "德勇ETF", "owner": "d", "track": "C_etf_weekly", "asset_type": "etf", "max_single_weight_pct": 50.0, "initial_cash": 200000.0, "start_date": "2026-12-22", "enabled": True},
                        ],
                        "benchmarks": [
                            {"benchmark_id": "benchmark_equal", "display_name": "基准-等权", "type": "equal_weight_pool", "initial_cash": 200000.0},
                            {"benchmark_id": "benchmark_etf_balanced", "display_name": "基准-全天候ETF", "type": "etf_weighted", "initial_cash": 200000.0},
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # Minimal stock DB
            stock_db = root / "stock.db"
            sc = sqlite3.connect(stock_db)
            sc.executescript(
                """
                CREATE TABLE fuyao_stock_basic (code TEXT PRIMARY KEY, name TEXT NOT NULL);
                CREATE TABLE fuyao_daily_quote (code TEXT, trade_date TEXT, open REAL, close REAL, high REAL, low REAL, volume_shares REAL, amount_yuan REAL, change REAL, PRIMARY KEY(code, trade_date));
                CREATE TABLE fuyao_index_quote (thscode TEXT, trade_date TEXT, close REAL, PRIMARY KEY(thscode, trade_date));
                INSERT INTO fuyao_stock_basic VALUES ('601225', '陕西煤业');
                INSERT INTO fuyao_daily_quote VALUES ('601225', '2026-12-22', 10, 10, 10, 10, 1e6, 1e7, 0);
                INSERT INTO fuyao_daily_quote VALUES ('601225', '2026-12-23', 10, 10, 10, 10, 1e6, 1e7, 0);
                INSERT INTO fuyao_daily_quote VALUES ('601225', '2026-12-24', 10, 10, 10, 10, 1e6, 1e7, 0);
                INSERT INTO fuyao_daily_quote VALUES ('601225', '2026-12-25', 10, 10, 10, 10, 1e6, 1e7, 0);
                """
            )
            sc.commit()
            sc.close()

            # ETF DB
            etf_db = root / "etf.db"
            ec = init_etf_db(etf_db)
            ec.executemany(
                "INSERT INTO etf_basic (code, thscode, name, asset_class, t_plus, limit_pct, is_qdii, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, '2026-12-25')",
                [
                    ("510300", "510300.SH", "沪深300ETF", "A股", 1, 10.0, 0),
                    ("588000", "588000.SH", "科创50ETF", "科创", 1, 20.0, 0),
                    ("518880", "518880.SH", "黄金ETF", "黄金", 0, 10.0, 0),
                    ("511090", "511090.SH", "30年国债ETF", "债", 0, 10.0, 0),
                ],
            )
            bars = [
                # 510300: +10% on 12-23 (balanced = 0.5*1.10 + 0.25*1.04 + 0.25*1.00 = 1.06)
                ("510300", "2026-12-22", 4.0, 4.0, 4.0, 4.0, 1e6, 4e6),
                ("510300", "2026-12-23", 4.0, 4.4, 4.4, 4.0, 1e6, 4.4e6),
                ("510300", "2026-12-24", 4.4, 4.4, 4.4, 4.4, 1e6, 4.4e6),
                ("510300", "2026-12-25", 4.4, 4.4, 4.4, 4.4, 1e6, 4.4e6),
                # 588000: 20% limit_up check (+15% is NOT locked on 20% ETF; buy 100 shares lot allowed!)
                ("588000", "2026-12-22", 1.0, 1.0, 1.0, 1.0, 1e6, 1e6),
                ("588000", "2026-12-23", 1.15, 1.15, 1.15, 1.15, 1e6, 1.15e6),  # +15% locked bar would fail on 10%, passes on 20%!
                ("588000", "2026-12-24", 1.20, 1.20, 1.20, 1.20, 1e6, 1.2e6),
                ("588000", "2026-12-25", 1.18, 1.16, 1.19, 1.15, 1e6, 1.16e6),
                # 518880 (T+0): +4% on 12-23
                ("518880", "2026-12-22", 5.0, 5.0, 5.0, 5.0, 1e6, 5e6),
                ("518880", "2026-12-23", 5.0, 5.2, 5.2, 5.0, 1e6, 5.2e6),
                ("518880", "2026-12-24", 5.2, 5.2, 5.2, 5.2, 1e6, 5.2e6),
                ("518880", "2026-12-25", 5.2, 5.2, 5.2, 5.2, 1e6, 5.2e6),
                # 511090 (T+0): flat
                ("511090", "2026-12-22", 1.0, 1.0, 1.0, 1.0, 1e6, 1e6),
                ("511090", "2026-12-23", 1.0, 1.0, 1.0, 1.0, 1e6, 1e6),
                ("511090", "2026-12-24", 1.0, 1.0, 1.0, 1.0, 1e6, 1e6),
                ("511090", "2026-12-25", 1.0, 1.0, 1.0, 1.0, 1e6, 1e6),
            ]
            ec.executemany(
                "INSERT INTO etf_daily_quote (code, trade_date, open, close, high, low, volume_shares, amount_yuan, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '2026-12-25')",
                bars,
            )
            ec.commit()
            ec.close()

            ldb = root / "ledger.db"
            out = root / "out"
            ap = root / "active_stock_pool.json"
            stock_db_bytes_before = stock_db.read_bytes()
            etf_db_bytes_before = etf_db.read_bytes()

            sync_account_profiles(
                config_path=paper_cfg, ledger_db_path=ldb, out_dir=out,
                market_db_path=stock_db, etf_market_db_path=etf_db, active_pool_path=ap,
            )
            # ETF codes must NEVER pollute stock active_watch_pool.json!
            ap_data = json.loads(ap.read_text(encoding="utf-8"))
            self.assertEqual(ap_data["codes"], ["601225"])

            # Put ETF order batch on 12-22:
            # - 588000 BUY 100 (allowed even though +15% & 588* code!)
            # - 518880 BUY 1000 (T+0 -> sellable_shares immediately == 1000 on 12-23!)
            # - 510300 BUY limit <= 3.90 (never hit on 12-23/24 -> stays pending under C_etf_weekly!)
            inbox = out / "accounts" / "deyong_etf_weekly" / "orders_inbox"
            inbox.mkdir(parents=True, exist_ok=True)
            (inbox / "20261222.json").write_text(
                json.dumps({
                    "as_of": "2026-12-22",
                    "track": "C_etf_weekly",
                    "decisions": [
                        {"code": "588000", "action": "买入建仓", "requested_shares": 100},
                        {"code": "518880", "action": "买入建仓", "requested_shares": 1000},
                        {"code": "510300", "action": "买入建仓", "trigger_price_high": 3.90, "requested_shares": 1000},
                    ],
                }),
                encoding="utf-8",
            )
            # Settle 12-23 first and inspect T+0 vs T+1 sellable_shares immediately!
            run_paper_trading(
                config_path=paper_cfg, market_db_path=stock_db, ledger_db_path=ldb,
                out_dir=out, active_pool_path=ap, etf_market_db_path=etf_db, as_of="2026-12-23",
            )
            c = sqlite3.connect(ldb)
            c.row_factory = sqlite3.Row
            pos_map = {r["code"]: dict(r) for r in c.execute("SELECT * FROM paper_position WHERE account_id='deyong_etf_weekly'").fetchall()}
            self.assertEqual(pos_map["588000"]["shares"], 100)
            self.assertEqual(pos_map["588000"]["sellable_shares"], 0)  # T+1 locked!
            self.assertEqual(pos_map["518880"]["shares"], 1000)
            self.assertEqual(pos_map["518880"]["sellable_shares"], 1000)  # T+0 immediately sellable!
            # 510300 still pending inside 5-day C_etf_weekly window
            self.assertEqual(
                c.execute("SELECT status FROM paper_order_event WHERE account_id='deyong_etf_weekly' AND code='510300'").fetchone()[0],
                "pending",
            )
            # Verify balanced benchmark 50/25/25 math on 12-23: 0.5*1.10 + 0.25*1.04 + 0.25*1.00 = 1.06
            b_nav = c.execute("SELECT nav FROM paper_benchmark_nav WHERE benchmark_id='benchmark_etf_balanced' AND trade_date='2026-12-23'").fetchone()[0]
            self.assertAlmostEqual(float(b_nav), 1.06, places=6)
            c.close()

            # Sell 518880 on 12-24 -> verify 0 stamp duty & 0 transfer fee!
            (inbox / "20261223.json").write_text(
                json.dumps({"as_of": "2026-12-23", "track": "C_etf_weekly", "decisions": [{"code": "518880", "action": "清仓止损"}]}),
                encoding="utf-8",
            )
            run_paper_trading(
                config_path=paper_cfg, market_db_path=stock_db, ledger_db_path=ldb,
                out_dir=out, active_pool_path=ap, etf_market_db_path=etf_db, as_of="2026-12-24",
            )
            c = sqlite3.connect(ldb)
            c.row_factory = sqlite3.Row
            sell_tr = c.execute("SELECT stamp_duty, transfer_fee, commission FROM paper_trade WHERE account_id='deyong_etf_weekly' AND side='SELL'").fetchone()
            self.assertEqual(sell_tr["stamp_duty"], 0.0)
            self.assertEqual(sell_tr["transfer_fee"], 0.0)
            self.assertEqual(sell_tr["commission"], 5.0)
            c.close()

            # Verify ETF 5-Sheet Excel workbook & leaderboard include benchmark_etf_balanced
            etf_xlsx = out / "accounts" / "deyong_etf_weekly" / "deyong_etf_weekly.xlsx"
            self.assertTrue(etf_xlsx.is_file())
            wb = load_workbook(etf_xlsx, data_only=False)
            self.assertEqual(wb.sheetnames, ["配置与自选", "我的钱包", "交易流水", "净值曲线", "最新行情"])
            self.assertEqual(wb["配置与自选"]["B3"].value, 50.0)
            # ETF 最新行情 must NOT include stock code 601225 and must use 3-decimal format 0.000
            q_ws = wb["最新行情"]
            q_codes = [str(q_ws.cell(row=r, column=1).value) for r in range(2, q_ws.max_row + 1)]
            self.assertNotIn("601225", q_codes)
            self.assertEqual(q_ws["C2"].number_format, "0.000")
            self.assertEqual(wb["我的钱包"]["F9"].number_format, "0.000")
            wb.close()
            lb_text = (out / "leaderboard.md").read_text(encoding="utf-8")
            self.assertIn("基准-全天候ETF", lb_text)
            self.assertIn("个股：T+1、万5卖出印花税；ETF：免印花税、100份整倍、按品种区分T+0/T+1", lb_text)

            # Verify both market DBs stayed strictly read-only byte-for-byte
            self.assertEqual(stock_db.read_bytes(), stock_db_bytes_before)
            self.assertEqual(etf_db.read_bytes(), etf_db_bytes_before)


if __name__ == "__main__":
    unittest.main()
