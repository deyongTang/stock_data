from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import paper_trade
import watchlist
from astock.paper.engine import init_paper_db, run_paper_trading
from astock.paper.profiles import (
    PROFILE_FILENAME,
    WATCHLIST_MD_FILENAME,
    parse_profile_text,
    sync_account_profiles,
)


def _create_market_db(
    db_path: Path,
    *,
    stocks: list[tuple[str, str]] | None = None,
    bars: list[tuple[str, str, float, float, float, float, float, float]] | None = None,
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
    for code, name in stocks or [("601225", "陕西煤业"), ("688825", "长鑫科技")]:
        conn.execute("INSERT INTO fuyao_stock_basic (code, name) VALUES (?, ?)", (code, name))
    for code, d, o, c, h, l, vol, chg in bars or []:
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


def _write_configs(
    base: Path,
    *,
    pool_codes: list[str] | None = None,
    accounts: list[dict] | None = None,
    max_personal: int = 5,
    max_total: int = 15,
    start_date: str = "2026-12-23",
) -> tuple[Path, Path]:
    cfg_dir = base / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    pool_file = cfg_dir / "watch_pool.json"
    pool_file.write_text(
        json.dumps(
            {
                "name": "测试基础池",
                "codes": pool_codes or ["601225", "688825"],
                "benchmarks": [{"thscode": "000300.SH", "name": "沪深300"}],
                "ah_pairs": {"688981": "HK.00981"},
                "overseas_peers": [{"symbol": "US.MU", "name": "美光科技", "role": "存储"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    paper_file = cfg_dir / "paper_accounts.json"
    accts = accounts or [
        {
            "account_id": "deyong_daily",
            "display_name": "德勇",
            "owner": "deyong",
            "track": "A_daily",
            "initial_cash": 200000.0,
            "start_date": start_date,
            "enabled": True,
        },
        {
            "account_id": "partner_daily",
            "display_name": "伙伴",
            "owner": "partner",
            "track": "A_daily",
            "initial_cash": 200000.0,
            "start_date": start_date,
            "enabled": True,
        },
    ]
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
                    "max_personal_codes_per_account": max_personal,
                    "max_total_pool_codes": max_total,
                },
                "accounts": accts,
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
    return paper_file, pool_file


def _put_order(out_dir: Path, account_id: str, filename: str, content: str) -> Path:
    inbox = out_dir / "accounts" / account_id / "orders_inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    p = inbox / filename
    p.write_text(content, encoding="utf-8")
    return p


class TestPaperProfiles(unittest.TestCase):
    def test_01_default_profile_created_and_never_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, _ = _write_configs(root, pool_codes=["601225", "688825"])
            mdb = _create_market_db(root / "m.db", bars=[("601225", "2026-12-23", 10.0, 10.0, 10.0, 10.0, 1e6, 0.0)])
            ldb = root / "ledger.db"
            out = root / "out"
            gd = root / "gd"
            gd.mkdir()

            sync_account_profiles(
                config_path=cfg, ledger_db_path=ldb, out_dir=out, market_db_path=mdb, sync_dir=gd,
                active_pool_path=root / "active_pool.json",
            )
            gd_xlsx = gd / "paper_trading" / "accounts" / "partner_daily" / "partner_daily.xlsx"
            gd_prof = gd / "paper_trading" / "accounts" / "partner_daily" / PROFILE_FILENAME
            local_prof = out / "accounts" / "partner_daily" / PROFILE_FILENAME
            self.assertTrue(gd_xlsx.is_file())
            self.assertFalse(gd_prof.exists())  # Google Drive 账户目录保持清爽，不重复放 my_profile.txt
            self.assertTrue(local_prof.is_file())
            self.assertIn("initial_cash = 200000", local_prof.read_text(encoding="utf-8"))
            self.assertTrue((gd / WATCHLIST_MD_FILENAME).is_file())
            self.assertTrue((out / WATCHLIST_MD_FILENAME).is_file())

            # Legacy my_profile.txt fallback preserved when no .xlsx exists
            custom = "initial_cash = 300000\nmax_single_weight_pct = 30\nwatchlist = 601225, 688825\ninitial_positions =\n"
            gd_xlsx.unlink()
            (out / "accounts" / "partner_daily" / "partner_daily.xlsx").unlink()
            gd_prof.write_text(custom, encoding="utf-8")

            sync_account_profiles(
                config_path=cfg, ledger_db_path=ldb, out_dir=out, market_db_path=mdb, sync_dir=gd,
                active_pool_path=root / "active_pool.json",
            )
            self.assertEqual(gd_prof.read_text(encoding="utf-8"), custom)
            self.assertEqual(local_prof.read_text(encoding="utf-8"), custom)

    def test_02_parse_profile_clamping_dedup_and_invalid_tokens(self):
        defaults = {
            "initial_cash": 200000.0,
            "max_single_weight_pct": 40.0,
            "min_single_weight_pct": 10.0,
            "max_allowed_single_weight_pct": 50.0,
            "base_codes": ["601225"],
        }
        p_hi = parse_profile_text(
            """
            # comment line
            initial_cash = 500000 # trailing comment
            max_single_weight_pct = 80
            watchlist = 601225, 601225.SH；INVALID 300750
            initial_positions = 601225:1000:25.5, bad_item, 688825:-5:10
            """,
            defaults,
        )
        self.assertEqual(p_hi["initial_cash"], 500000.0)
        self.assertEqual(p_hi["max_single_weight_pct"], 50.0)
        self.assertEqual(p_hi["watchlist"], ["601225", "300750"])
        self.assertEqual(p_hi["initial_positions"], [{"code": "601225", "shares": 1000, "cost": 25.5}])
        self.assertTrue(any("钳制为 50%" in w for w in p_hi["warnings"]))
        self.assertTrue(any("INVALID" in w for w in p_hi["warnings"]))

        p_lo = parse_profile_text("initial_cash = -10\nmax_single_weight_pct = 3\n", defaults)
        self.assertEqual(p_lo["initial_cash"], 200000.0)
        self.assertEqual(p_lo["max_single_weight_pct"], 10.0)
        self.assertTrue(any("钳制为 10%" in w for w in p_lo["warnings"]))

    def test_03_initial_positions_import_overspend_reject_and_post_trade_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, _ = _write_configs(root, pool_codes=["601225", "688825"], start_date="2026-12-23")
            mdb = _create_market_db(
                root / "m.db",
                stocks=[("601225", "陕西煤业"), ("688825", "长鑫科技")],
                bars=[
                    ("601225", "2026-12-23", 10.0, 10.0, 10.2, 9.8, 1e6, 0.0),
                    ("601225", "2026-12-24", 10.0, 10.5, 10.6, 10.0, 1e6, 0.5),
                    ("688825", "2026-12-23", 20.0, 20.0, 20.2, 19.8, 1e6, 0.0),
                    ("688825", "2026-12-24", 20.0, 20.5, 20.6, 20.0, 1e6, 0.5),
                ],
            )
            ldb = root / "ledger.db"
            out = root / "out"
            ap = root / "active.json"

            # Valid initial position for deyong; overspend position for partner
            p1 = out / "accounts" / "deyong_daily" / PROFILE_FILENAME
            p1.parent.mkdir(parents=True, exist_ok=True)
            p1.write_text(
                "initial_cash = 100000\nmax_single_weight_pct = 25\nwatchlist = 601225, 688825\ninitial_positions = 601225:1000:20\n",
                encoding="utf-8",
            )
            p2 = out / "accounts" / "partner_daily" / PROFILE_FILENAME
            p2.parent.mkdir(parents=True, exist_ok=True)
            p2.write_text(
                "initial_cash = 10000\nmax_single_weight_pct = 40\nwatchlist = 601225, 688825\ninitial_positions = 601225:1000:20\n",
                encoding="utf-8",
            )

            res = sync_account_profiles(
                config_path=cfg, ledger_db_path=ldb, out_dir=out, market_db_path=mdb, active_pool_path=ap,
            )
            self.assertTrue(any("超过初始本金" in w for w in res["account_profiles"]["partner_daily"]["warnings"]))

            conn = sqlite3.connect(ldb)
            conn.row_factory = sqlite3.Row
            d_acc = conn.execute("SELECT initial_cash, cash, max_single_weight_pct FROM paper_account WHERE account_id='deyong_daily'").fetchone()
            self.assertAlmostEqual(d_acc["initial_cash"], 100000.0)
            self.assertAlmostEqual(d_acc["cash"], 80000.0)
            self.assertAlmostEqual(d_acc["max_single_weight_pct"], 25.0)
            d_pos = conn.execute("SELECT shares, sellable_shares, avg_cost FROM paper_position WHERE account_id='deyong_daily'").fetchone()
            self.assertEqual(d_pos["shares"], 1000)
            self.assertEqual(d_pos["sellable_shares"], 1000)
            self.assertAlmostEqual(d_pos["avg_cost"], 20.0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM paper_position WHERE account_id='partner_daily'").fetchone()[0], 0)
            conn.close()

            # Execute a trade on deyong_daily (2026-12-23 -> 2026-12-24)
            _put_order(out, "deyong_daily", "20261223.json", json.dumps({"as_of": "2026-12-23", "decisions": [{"code": "688825", "action": "买入建仓", "requested_shares": 200}]}))
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, active_pool_path=ap)

            # Now mutate legacy my_profile.txt (remove generated .xlsx to test legacy fallback) -> must be LOCKED and ignored
            (out / "accounts" / "deyong_daily" / "deyong_daily.xlsx").unlink(missing_ok=True)
            p1.write_text(
                "initial_cash = 999999\nmax_single_weight_pct = 35\nwatchlist = 601225, 688825\ninitial_positions = 601225:5000:10\n",
                encoding="utf-8",
            )
            res2 = sync_account_profiles(
                config_path=cfg, ledger_db_path=ldb, out_dir=out, market_db_path=mdb, active_pool_path=ap,
            )
            self.assertTrue(res2["account_profiles"]["deyong_daily"]["locked"])
            self.assertTrue(any("已锁定" in w for w in res2["account_profiles"]["deyong_daily"]["warnings"]))
            conn = sqlite3.connect(ldb)
            conn.row_factory = sqlite3.Row
            d_after = conn.execute("SELECT initial_cash, max_single_weight_pct FROM paper_account WHERE account_id='deyong_daily'").fetchone()
            self.assertAlmostEqual(d_after["initial_cash"], 100000.0)
            self.assertAlmostEqual(d_after["max_single_weight_pct"], 35.0)  # weight limit still updates cleanly
            conn.close()

    def test_04_quota_limits_and_online_code_verifier(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, _ = _write_configs(
                root,
                pool_codes=["601225", "688825"],
                max_personal=5,
                max_total=8,
                accounts=[
                    {"account_id": "a1", "display_name": "A1", "owner": "a1", "track": "A_daily", "initial_cash": 100000.0, "start_date": "2026-12-23", "enabled": True},
                    {"account_id": "a2", "display_name": "A2", "owner": "a2", "track": "A_daily", "initial_cash": 100000.0, "start_date": "2026-12-23", "enabled": True},
                ],
            )
            mdb = _create_market_db(root / "m.db", stocks=[("601225", "陕西煤业"), ("688825", "长鑫科技")])
            ldb = root / "ledger.db"
            out = root / "out"
            ap = root / "active.json"

            # a1 tries 1 fake code + 6 real extra codes (max_personal=5 -> 6th truncated)
            pa1 = out / "accounts" / "a1" / PROFILE_FILENAME
            pa1.parent.mkdir(parents=True, exist_ok=True)
            pa1.write_text(
                "watchlist = 601225, 999999, 300001, 300002, 300003, 300004, 300005, 300006\n",
                encoding="utf-8",
            )
            # a2 tries 3 more extra codes (total pool cap=8, base=2 + a1=5 => only 1 slot left)
            pa2 = out / "accounts" / "a2" / PROFILE_FILENAME
            pa2.parent.mkdir(parents=True, exist_ok=True)
            pa2.write_text("watchlist = 601225, 300010, 300011, 300012\n", encoding="utf-8")

            def _fake_verifier(code: str):
                if code == "999999":
                    return None
                return {"code": code, "name": f"测试股{code}"}

            res = sync_account_profiles(
                config_path=cfg, ledger_db_path=ldb, out_dir=out, market_db_path=mdb,
                active_pool_path=ap, verify_online=True, code_verifier=_fake_verifier,
            )
            self.assertEqual(len(res["merged_codes"]), 8)
            self.assertNotIn("999999", res["merged_codes"])
            self.assertNotIn("300006", res["merged_codes"])
            self.assertIn("300010", res["merged_codes"])
            self.assertNotIn("300011", res["merged_codes"])
            self.assertTrue(any("999999" in w for w in res["account_profiles"]["a1"]["warnings"]))
            self.assertTrue(any("超出上限(5 只)" in w for w in res["account_profiles"]["a1"]["warnings"]))
            self.assertTrue(any("全系统动态池已达上限(8 只)" in w for w in res["account_profiles"]["a2"]["warnings"]))

    def test_05_holding_only_blocks_buy_allows_sell_and_exits_after_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, _ = _write_configs(
                root,
                pool_codes=["601225"],
                accounts=[{"account_id": "acct", "display_name": "测试", "owner": "t", "track": "A_daily", "initial_cash": 100000.0, "start_date": "2026-12-23", "enabled": True}],
            )
            mdb = _create_market_db(
                root / "m.db",
                stocks=[("601225", "陕西煤业"), ("300750", "宁德时代")],
                bars=[
                    ("601225", "2026-12-23", 10.0, 10.0, 10.2, 9.8, 1e6, 0.0),
                    ("601225", "2026-12-24", 10.0, 10.1, 10.3, 9.9, 1e6, 0.1),
                    ("601225", "2026-12-25", 10.1, 10.2, 10.3, 10.0, 1e6, 0.1),
                    ("300750", "2026-12-23", 100.0, 100.0, 101.0, 99.0, 1e6, 0.0),
                    ("300750", "2026-12-24", 100.0, 102.0, 103.0, 99.5, 1e6, 2.0),
                    ("300750", "2026-12-25", 102.0, 103.0, 104.0, 101.0, 1e6, 1.0),
                ],
            )
            ldb = root / "ledger.db"
            out = root / "out"
            ap = root / "active.json"

            # Seed holding of 300750, but remove 300750 from watchlist -> holding_only
            init_paper_db(ldb).close()
            c = sqlite3.connect(ldb)
            c.execute("INSERT INTO paper_account (account_id, display_name, owner, track, initial_cash, start_date, enabled, cash, created_at, updated_at) VALUES ('acct','测试','t','A_daily',100000,'2026-12-23',1,80000,'2026-12-23','2026-12-23')")
            c.execute("INSERT INTO paper_position VALUES ('acct', '300750', '宁德时代', 200, 200, 100.0, '2026-12-22', '2026-12-23')")
            c.commit()
            c.close()

            res1 = sync_account_profiles(config_path=cfg, ledger_db_path=ldb, out_dir=out, market_db_path=mdb, active_pool_path=ap)
            self.assertEqual(res1["holding_only_codes"], ["300750"])
            self.assertIn("300750", res1["final_codes"])
            self.assertIn("仅持仓待清仓", (out / WATCHLIST_MD_FILENAME).read_text(encoding="utf-8"))

            # Day 2 (12-24): try BUY 300750 -> rejected_holding_only
            _put_order(out, "acct", "20261223.json", json.dumps({"as_of": "2026-12-23", "decisions": [{"code": "300750", "action": "买入建仓", "requested_shares": 100}]}))
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, active_pool_path=ap, as_of="2026-12-24")
            c = sqlite3.connect(ldb)
            self.assertEqual(c.execute("SELECT status FROM paper_order_event WHERE code='300750'").fetchone()[0], "rejected_holding_only")
            c.close()

            # Day 3 (12-25): SELL 300750 -> allowed & closes position
            _put_order(out, "acct", "20261224.json", json.dumps({"as_of": "2026-12-24", "decisions": [{"code": "300750", "action": "清仓止损"}]}))
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, active_pool_path=ap, as_of="2026-12-25")

            # After close, sync_profiles removes 300750 automatically
            res2 = sync_account_profiles(config_path=cfg, ledger_db_path=ldb, out_dir=out, market_db_path=mdb, active_pool_path=ap)
            self.assertEqual(res2["holding_only_codes"], [])
            self.assertNotIn("300750", res2["final_codes"])

    def test_06_chained_equal_weight_benchmark_preserves_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, _ = _write_configs(
                root,
                pool_codes=["601225"],
                start_date="2026-12-23",
                accounts=[{"account_id": "acct", "display_name": "测试", "owner": "t", "track": "A_daily", "initial_cash": 100000.0, "start_date": "2026-12-23", "enabled": True}],
            )
            mdb = _create_market_db(
                root / "m.db",
                stocks=[("601225", "陕西煤业"), ("300750", "宁德时代")],
                bars=[
                    ("601225", "2026-12-23", 10.0, 10.0, 10.0, 10.0, 1e6, 0.0),
                    ("601225", "2026-12-24", 10.0, 11.0, 11.0, 10.0, 1e6, 1.0),  # +10%
                    ("601225", "2026-12-25", 11.0, 11.0, 11.0, 11.0, 1e6, 0.0),  # 0%
                    ("300750", "2026-12-23", 100.0, 100.0, 100.0, 100.0, 1e6, 0.0),
                    ("300750", "2026-12-24", 100.0, 100.0, 100.0, 100.0, 1e6, 0.0),
                    ("300750", "2026-12-25", 100.0, 120.0, 120.0, 100.0, 1e6, 20.0),  # +20%
                ],
            )
            ldb = root / "ledger.db"
            out = root / "out"
            ap = root / "active.json"

            # Settle up to 12-24 with only 601225: 12-23 nav=1.0, 12-24 nav=1.10 (+10%)
            sync_account_profiles(config_path=cfg, ledger_db_path=ldb, out_dir=out, market_db_path=mdb, active_pool_path=ap)
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, active_pool_path=ap, as_of="2026-12-24")

            # Now partner adds 300750 on 12-25 via legacy my_profile.txt (unlink .xlsx to hit fallback) -> 12-23 & 12-24 MUST remain untouched!
            (out / "accounts" / "acct" / "acct.xlsx").unlink(missing_ok=True)
            prof = out / "accounts" / "acct" / PROFILE_FILENAME
            prof.write_text("watchlist = 601225, 300750\n", encoding="utf-8")
            sync_account_profiles(config_path=cfg, ledger_db_path=ldb, out_dir=out, market_db_path=mdb, active_pool_path=ap)
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, active_pool_path=ap, as_of="2026-12-25")

            c = sqlite3.connect(ldb)
            c.row_factory = sqlite3.Row
            rows = {r["trade_date"]: dict(r) for r in c.execute("SELECT * FROM paper_benchmark_nav WHERE benchmark_id='benchmark_equal'").fetchall()}
            c.close()
            self.assertAlmostEqual(rows["2026-12-23"]["nav"], 1.0, places=6)
            self.assertAlmostEqual(rows["2026-12-24"]["nav"], 1.1, places=6)
            # 12-25 avg return = (0% + 20%) / 2 = +10% => nav = 1.1 * 1.1 = 1.21
            self.assertAlmostEqual(rows["2026-12-25"]["nav"], 1.21, places=6)
            self.assertAlmostEqual(rows["2026-12-25"]["daily_return_pct"], 10.0, places=4)

    def test_07_watchlist_cli_and_paper_trade_sync_profiles_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, pool = _write_configs(root, pool_codes=["601225"])
            mdb = _create_market_db(root / "m.db", stocks=[("601225", "陕西煤业"), ("300750", "宁德时代")])
            ldb = root / "ledger.db"
            out = root / "out"
            ap = root / "active.json"

            # paper_trade.py --sync-profiles CLI
            rc_sync = paper_trade.main([
                "--config", str(cfg), "--ledger-db", str(ldb), "--market-db", str(mdb),
                "--out-dir", str(out), "--active-pool", str(ap), "--no-sync", "--sync-profiles",
            ])
            self.assertEqual(rc_sync, 0)
            self.assertTrue(ap.is_file())

            # watchlist.py add / list / remove
            self.assertEqual(watchlist.main(["--pool", str(pool), "--active-pool", str(ap), "--paper-config", str(cfg), "--ledger-db", str(ldb), "--market-db", str(mdb), "--out-dir", str(out), "--no-sync", "add", "300750", "--sync"]), 0)
            self.assertIn("300750", json.loads(pool.read_text(encoding="utf-8"))["codes"])
            self.assertEqual(watchlist.main(["--pool", str(pool), "--active-pool", str(ap), "--paper-config", str(cfg), "--ledger-db", str(ldb), "--no-sync", "list"]), 0)
            # Seed holding for 300750 and remove -> should still succeed with warning and put into holding_only after --sync
            c = sqlite3.connect(ldb)
            c.execute("INSERT INTO paper_position VALUES ('deyong_daily', '300750', '宁德时代', 100, 100, 100.0, '2026-12-23', '2026-12-23')")
            c.commit()
            c.close()
            self.assertEqual(watchlist.main(["--pool", str(pool), "--active-pool", str(ap), "--paper-config", str(cfg), "--ledger-db", str(ldb), "--market-db", str(mdb), "--out-dir", str(out), "--no-sync", "remove", "300750", "--sync"]), 0)
            self.assertNotIn("300750", json.loads(pool.read_text(encoding="utf-8"))["codes"])
            self.assertIn("300750", json.loads(ap.read_text(encoding="utf-8"))["holding_only_codes"])


if __name__ == "__main__":
    unittest.main()
