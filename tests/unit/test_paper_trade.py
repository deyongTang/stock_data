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
from astock.paper.engine import (
    PaperError,
    parse_order_document,
    run_paper_trading,
    submit_order_file,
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
    start_date: str = "2026-12-24",
    initial_cash: float = 200000.0,
    accounts: list[dict] | None = None,
    auto_stop_loss: bool = True,
    max_single_weight_pct: float = 40.0,
) -> Path:
    cfg_dir = base / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    pool_file = cfg_dir / "watch_pool.json"
    pool_file.write_text(
        json.dumps({"codes": pool_codes or ["601225", "688825", "688981"]}, ensure_ascii=False),
        encoding="utf-8",
    )
    paper_file = cfg_dir / "paper_accounts.json"
    accts = accounts or [
        {
            "account_id": "deyong_daily",
            "display_name": "德勇-日线模拟盘",
            "owner": "deyong",
            "track": "A_daily",
            "initial_cash": initial_cash,
            "start_date": start_date,
            "enabled": True,
        },
        {
            "account_id": "partner_daily",
            "display_name": "伙伴-日线模拟盘",
            "owner": "partner",
            "track": "A_daily",
            "initial_cash": initial_cash,
            "start_date": start_date,
            "enabled": True,
        },
    ]
    paper_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "pool_config": str(pool_file),
                "default_initial_cash": initial_cash,
                "fee_rules": {
                    "commission_rate": 0.00025,
                    "min_commission": 5.0,
                    "sell_stamp_duty_rate": 0.0005,
                    "transfer_fee_rate": 0.00001,
                },
                "risk_limits": {
                    "max_single_weight_pct": max_single_weight_pct,
                    "enforce_t_plus_1": True,
                    "auto_stop_loss": auto_stop_loss,
                },
                "accounts": accts,
                "benchmarks": [
                    {
                        "benchmark_id": "benchmark_equal",
                        "display_name": "基准-监控池等权持有",
                        "type": "equal_weight_pool",
                        "initial_cash": initial_cash,
                    },
                    {
                        "benchmark_id": "benchmark_hs300",
                        "display_name": "基准-沪深300指数",
                        "type": "index",
                        "thscode": "000300.SH",
                        "initial_cash": initial_cash,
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


def _read_ledger(ledger_db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(ledger_db)
    conn.row_factory = sqlite3.Row
    return conn


class TestPaperTrade(unittest.TestCase):
    def test_01_init_anchor_and_benchmarks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _write_configs(root, pool_codes=["601225", "688825"], start_date="2026-12-24")
            mdb = _create_market_db(
                root / "market.db",
                bars=[
                    ("601225", "2026-12-24", 20.0, 20.0, 20.5, 19.8, 1e6, 0.0),
                    ("688825", "2026-12-24", 10.0, 10.0, 10.2, 9.9, 1e6, 0.0),
                    ("601225", "2026-12-25", 20.0, 22.0, 22.0, 20.0, 1e6, 2.0),  # +10%
                    ("688825", "2026-12-25", 10.0, 12.0, 12.0, 10.0, 1e6, 2.0),  # +20%
                ],
                index_bars=[("000300.SH", "2026-12-24", 4000.0), ("000300.SH", "2026-12-25", 4200.0)],  # +5%
            )
            ldb = root / "ledger.db"
            out = root / "out"

            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, init_only=True)
            conn = _read_ledger(ldb)
            nav_init = conn.execute("SELECT nav, total_equity FROM paper_daily_nav WHERE account_id='deyong_daily' AND trade_date='2026-12-24'").fetchone()
            self.assertEqual(nav_init["nav"], 1.0)
            self.assertEqual(nav_init["total_equity"], 200000.0)
            # Equal weight on 12-25: mean(1.10, 1.20) = 1.15
            eq_b = conn.execute("SELECT nav, cum_return_pct FROM paper_benchmark_nav WHERE benchmark_id='benchmark_equal' AND trade_date='2026-12-25'").fetchone()
            self.assertAlmostEqual(eq_b["nav"], 1.15, places=6)
            self.assertAlmostEqual(eq_b["cum_return_pct"], 15.0, places=3)
            hs_b = conn.execute("SELECT nav, cum_return_pct FROM paper_benchmark_nav WHERE benchmark_id='benchmark_hs300' AND trade_date='2026-12-25'").fetchone()
            self.assertAlmostEqual(hs_b["nav"], 1.05, places=6)
            conn.close()

    def test_02_parse_json_md_fence_and_reject_invalid(self):
        md_doc = (
            "先说分析\n```json\n{\"foo\": 1}\n```\n"
            "最终决策：\n```json\n"
            "{\"as_of\":\"2026-12-24\",\"track\":\"A_daily\",\"model\":\"gemini\","
            "\"decisions\":[{\"code\":\"601225.SH\",\"action\":\"买入建仓\",\"trigger_price_low\":19.5,\"trigger_price_high\":20.0,\"target_weight_pct\":20}]}\n"
            "```\n"
        )
        parsed = parse_order_document(md_doc, suffix=".md", watch_pool_codes=["601225"])
        self.assertEqual(parsed["as_of"], "2026-12-24")
        self.assertEqual(parsed["decisions"][0]["code"], "601225")
        self.assertFalse(parsed["decisions"][0]["out_of_pool"])

        with self.assertRaises(ValueError):
            parse_order_document('{"as_of":"2026-12-24","decisions":[{"code":"601225","action":"买入建仓","trigger_price_low":NaN}]}')
        with self.assertRaises(ValueError):
            parse_order_document('{"as_of":"2026-12-24","decisions":[{"code":"601225","action":"买入建仓","trigger_price_low":22,"trigger_price_high":20}]}')
        with self.assertRaises(ValueError):
            parse_order_document('{"as_of":"2026-02-30","decisions":[]}')

    def test_03_out_of_pool_code_rejected_per_item(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _write_configs(root, pool_codes=["601225"], start_date="2026-12-24")
            mdb = _create_market_db(
                root / "market.db",
                stocks=[("601225", "陕西煤业")],
                bars=[
                    ("601225", "2026-12-24", 20.0, 20.0, 20.5, 19.5, 1e6, 0.0),
                    ("601225", "2026-12-25", 20.0, 20.5, 20.6, 19.8, 1e6, 0.5),
                ],
            )
            ldb = root / "ledger.db"
            out = root / "out"
            _put_order(
                out, "deyong_daily", "20261224.json",
                json.dumps({
                    "as_of": "2026-12-24",
                    "decisions": [
                        {"code": "999999", "action": "买入建仓", "target_weight_pct": 10},
                        {"code": "601225", "action": "买入建仓", "target_weight_pct": 10},
                    ],
                }),
            )
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out)
            conn = _read_ledger(ldb)
            evs = {r["code"]: r["status"] for r in conn.execute("SELECT code, status FROM paper_order_event WHERE account_id='deyong_daily'").fetchall()}
            self.assertEqual(evs["999999"], "rejected_out_of_pool")
            self.assertEqual(evs["601225"], "filled")
            conn.close()

    def test_04_no_lookahead_expired_late_and_immutable_settled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _write_configs(root, pool_codes=["601225"], start_date="2026-12-22")
            mdb = _create_market_db(
                root / "market.db",
                stocks=[("601225", "陕西煤业")],
                bars=[
                    ("601225", "2026-12-22", 20.0, 20.0, 20.2, 19.8, 1e6, 0.0),
                    ("601225", "2026-12-23", 20.0, 20.5, 20.6, 19.9, 1e6, 0.5),
                    ("601225", "2026-12-24", 20.5, 21.0, 21.1, 20.4, 1e6, 0.5),
                ],
            )
            ldb = root / "ledger.db"
            out = root / "out"
            # as_of=12-24 must stay pending on 12-24 (no lookahead!)
            _put_order(out, "deyong_daily", "20261224.json", json.dumps({"as_of": "2026-12-24", "decisions": [{"code": "601225", "action": "买入建仓", "target_weight_pct": 10}]}))
            # as_of=12-22 -> executed on 12-23
            _put_order(out, "deyong_daily", "20261222.json", json.dumps({"as_of": "2026-12-22", "decisions": [{"code": "601225", "action": "买入建仓", "target_weight_pct": 10}]}))

            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out)
            conn = _read_ledger(ldb)
            statuses = {r["as_of"]: r["status"] for r in conn.execute("SELECT as_of, status FROM paper_order_batch WHERE account_id='deyong_daily'").fetchall()}
            self.assertEqual(statuses["2026-12-22"], "settled")
            self.assertEqual(statuses["2026-12-24"], "pending")
            conn.close()

            # Mutate already-settled 12-22 file & submit late 12-21 file -> both blocked
            _put_order(out, "deyong_daily", "20261222_tamper.json", json.dumps({"as_of": "2026-12-22", "decisions": [{"code": "601225", "action": "清仓止损"}]}))
            _put_order(out, "deyong_daily", "20261221_late.json", json.dumps({"as_of": "2026-12-21", "decisions": [{"code": "601225", "action": "买入建仓", "target_weight_pct": 10}]}))
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out)
            conn = _read_ledger(ldb)
            errs = [r["error_code"] for r in conn.execute("SELECT error_code FROM paper_inbox_error WHERE account_id='deyong_daily'").fetchall()]
            self.assertIn("ignored_already_settled", errs)
            late_st = conn.execute("SELECT status FROM paper_order_batch WHERE account_id='deyong_daily' AND as_of='2026-12-21'").fetchone()[0]
            self.assertEqual(late_st, "rejected_late")
            conn.close()

    def test_05_expired_missed_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _write_configs(root, pool_codes=["601225"], start_date="2026-12-24")
            mdb = _create_market_db(
                root / "market.db",
                stocks=[("601225", "陕西煤业")],
                bars=[
                    ("601225", "2026-12-24", 20.0, 20.0, 20.2, 19.8, 1e6, 0.0),
                    ("601225", "2026-12-25", 20.0, 20.5, 20.6, 19.9, 1e6, 0.5),
                ],
            )
            ldb = root / "ledger.db"
            out = root / "out"
            # Anchor at 12-24 first, then submit 12-22? No, anchor at 12-23, put 12-23, settle 12-25 after skipping 12-24.
            cfg2 = _write_configs(root / "c2", pool_codes=["601225"], start_date="2026-12-22")
            mdb2 = _create_market_db(
                root / "m2.db",
                stocks=[("601225", "陕西煤业")],
                bars=[
                    ("601225", "2026-12-22", 20.0, 20.0, 20.2, 19.8, 1e6, 0.0),
                    ("601225", "2026-12-23", 20.0, 20.2, 20.3, 19.9, 1e6, 0.2),
                    ("601225", "2026-12-24", 20.2, 20.4, 20.5, 20.0, 1e6, 0.2),
                    ("601225", "2026-12-25", 20.4, 20.6, 20.7, 20.2, 1e6, 0.2),
                ],
            )
            ldb2 = root / "l2.db"
            out2 = root / "o2"
            run_paper_trading(config_path=cfg2, market_db_path=mdb2, ledger_db_path=ldb2, out_dir=out2, as_of="2026-12-23")
            # Insert a pending batch directly for 12-23 and settle 12-24 -> then pending 12-22 cannot trigger on 12-24
            conn = _read_ledger(ldb2)
            conn.execute(
                "INSERT INTO paper_order_batch (account_id, as_of, track, source_file, file_sha256, status, ingested_at) "
                "VALUES ('deyong_daily', '2026-12-22', 'A_daily', 'x.json', 'sha1', 'pending', '2026-12-23')"
            )
            bid = conn.execute("SELECT batch_id FROM paper_order_batch WHERE as_of='2026-12-22'").fetchone()[0]
            conn.execute(
                "INSERT INTO paper_order_event (batch_id, account_id, as_of, code, action, status, created_at) "
                "VALUES (?, 'deyong_daily', '2026-12-22', '601225', '买入建仓', 'pending', '2026-12-23')",
                (bid,),
            )
            conn.commit()
            conn.close()

            run_paper_trading(config_path=cfg2, market_db_path=mdb2, ledger_db_path=ldb2, out_dir=out2, as_of="2026-12-24")
            conn = _read_ledger(ldb2)
            st = conn.execute("SELECT status FROM paper_order_batch WHERE batch_id=?", (bid,)).fetchone()[0]
            self.assertEqual(st, "expired")
            conn.close()

    def test_06_limit_buy_ohlc_three_branches(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _write_configs(
                root,
                pool_codes=["601225", "688825", "688981"],
                start_date="2026-12-24",
                accounts=[{"account_id": "acct", "display_name": "测试", "owner": "t", "track": "A_daily", "initial_cash": 200000.0, "start_date": "2026-12-24", "enabled": True}],
            )
            mdb = _create_market_db(
                root / "market.db",
                stocks=[("601225", "陕西煤业"), ("688825", "长鑫科技"), ("688981", "中芯国际")],
                bars=[
                    ("601225", "2026-12-24", 20.0, 20.0, 20.2, 19.8, 1e6, 0.0),
                    ("688825", "2026-12-24", 20.0, 20.0, 20.2, 19.8, 1e6, 0.0),
                    ("688981", "2026-12-24", 20.0, 20.0, 20.2, 19.8, 1e6, 0.0),
                    # 601225: open 19.2 <= limit 19.5 -> fill at OPEN 19.2
                    ("601225", "2026-12-25", 19.2, 19.8, 20.0, 19.0, 1e6, -0.2),
                    # 688825: open 20.0 > limit 19.5, low 19.4 <= 19.5 -> fill at LIMIT 19.5
                    ("688825", "2026-12-25", 20.0, 20.1, 20.2, 19.4, 1e6, 0.1),
                    # 688981: low 19.8 > limit 19.5 -> unfilled
                    ("688981", "2026-12-25", 20.0, 20.3, 20.5, 19.8, 1e6, 0.3),
                ],
            )
            ldb = root / "ledger.db"
            out = root / "out"
            _put_order(
                out, "acct", "20261224.json",
                json.dumps({
                    "as_of": "2026-12-24",
                    "decisions": [
                        {"code": "601225", "action": "买入建仓", "trigger_price_low": 19.0, "trigger_price_high": 19.5, "target_weight_pct": 20},
                        {"code": "688825", "action": "买入建仓", "trigger_price_low": 19.0, "trigger_price_high": 19.5, "target_weight_pct": 20},
                        {"code": "688981", "action": "买入建仓", "trigger_price_low": 19.0, "trigger_price_high": 19.5, "target_weight_pct": 20},
                    ],
                }),
            )
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out)
            conn = _read_ledger(ldb)
            evs = {r["code"]: dict(r) for r in conn.execute("SELECT * FROM paper_order_event").fetchall()}
            self.assertEqual(evs["601225"]["status"], "filled")
            self.assertAlmostEqual(evs["601225"]["fill_price"], 19.2)
            self.assertEqual(evs["688825"]["status"], "filled")
            self.assertAlmostEqual(evs["688825"]["fill_price"], 19.5)
            self.assertEqual(evs["688981"]["status"], "unfilled_price_not_reached")
            conn.close()

    def test_07_limit_up_limit_down_and_suspended(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _write_configs(
                root,
                pool_codes=["601225", "600580", "002050"],
                start_date="2026-12-24",
                accounts=[{"account_id": "acct", "display_name": "测试", "owner": "t", "track": "A_daily", "initial_cash": 200000.0, "start_date": "2026-12-24", "enabled": True}],
            )
            mdb = _create_market_db(
                root / "market.db",
                stocks=[("601225", "陕西煤业"), ("600580", "卧龙电驱"), ("002050", "三花智控")],
                bars=[
                    ("601225", "2026-12-24", 10.0, 10.0, 10.1, 9.9, 1e6, 0.0),
                    ("600580", "2026-12-24", 10.0, 10.0, 10.1, 9.9, 1e6, 0.0),
                    ("002050", "2026-12-24", 10.0, 10.0, 10.1, 9.9, 1e6, 0.0),
                    # 601225 one-word limit up (+10% = 11.00)
                    ("601225", "2026-12-25", 11.0, 11.0, 11.0, 11.0, 5e5, 1.0),
                    # 600580 one-word limit down (-10% = 9.00)
                    ("600580", "2026-12-25", 9.0, 9.0, 9.0, 9.0, 5e5, -1.0),
                    # 002050 suspended (volume 0)
                    ("002050", "2026-12-25", 10.0, 10.0, 10.0, 10.0, 0.0, 0.0),
                ],
            )
            ldb = root / "ledger.db"
            out = root / "out"
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, init_only=True)
            # Pre-seed sellable positions for 600580 and 002050
            conn = _read_ledger(ldb)
            conn.execute("INSERT INTO paper_position VALUES ('acct', '600580', '卧龙电驱', 1000, 1000, 10.0, '2026-12-23', '2026-12-24')")
            conn.execute("INSERT INTO paper_position VALUES ('acct', '002050', '三花智控', 1000, 1000, 10.0, '2026-12-23', '2026-12-24')")
            conn.commit()
            conn.close()

            _put_order(
                out, "acct", "20261224.json",
                json.dumps({
                    "as_of": "2026-12-24",
                    "decisions": [
                        {"code": "601225", "action": "买入建仓", "target_weight_pct": 20},
                        {"code": "600580", "action": "清仓止损"},
                        {"code": "002050", "action": "清仓止损"},
                    ],
                }),
            )
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out)
            conn = _read_ledger(ldb)
            evs = {r["code"]: r["status"] for r in conn.execute("SELECT code, status FROM paper_order_event").fetchall()}
            self.assertEqual(evs["601225"], "limit_up_locked")
            self.assertEqual(evs["600580"], "limit_down_locked")
            self.assertEqual(evs["002050"], "suspended")
            # Suspended stock kept valued at 10.00 -> MV = 1000*9 + 1000*10 = 19000
            mv = conn.execute("SELECT market_value FROM paper_daily_nav WHERE trade_date='2026-12-25'").fetchone()[0]
            self.assertAlmostEqual(mv, 19000.0, places=2)
            conn.close()

    def test_08_strict_t_plus_1_and_next_day_unlock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _write_configs(
                root, pool_codes=["601225"], start_date="2026-12-23",
                accounts=[{"account_id": "acct", "display_name": "测试", "owner": "t", "track": "A_daily", "initial_cash": 100000.0, "start_date": "2026-12-23", "enabled": True}],
            )
            mdb = _create_market_db(
                root / "market.db",
                stocks=[("601225", "陕西煤业")],
                bars=[
                    ("601225", "2026-12-23", 10.0, 10.0, 10.1, 9.9, 1e6, 0.0),
                    ("601225", "2026-12-24", 10.0, 10.2, 10.3, 9.9, 1e6, 0.2),
                    ("601225", "2026-12-25", 10.3, 10.5, 10.6, 10.2, 1e6, 0.3),
                ],
            )
            ldb = root / "ledger.db"
            out = root / "out"
            _put_order(out, "acct", "20261223.json", json.dumps({"as_of": "2026-12-23", "decisions": [{"code": "601225", "action": "买入建仓", "requested_shares": 1000}]}))
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, as_of="2026-12-24")
            conn = _read_ledger(ldb)
            pos = conn.execute("SELECT shares, sellable_shares FROM paper_position WHERE code='601225'").fetchone()
            self.assertEqual((pos["shares"], pos["sellable_shares"]), (1000, 0))
            conn.close()

            # On 12-25, pre-open T+1 unlock unlocks all 1000 shares for sell
            _put_order(out, "acct", "20261224.json", json.dumps({"as_of": "2026-12-24", "decisions": [{"code": "601225", "action": "清仓止损"}]}))
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, as_of="2026-12-25")
            conn = _read_ledger(ldb)
            self.assertIsNone(conn.execute("SELECT 1 FROM paper_position WHERE code='601225'").fetchone())
            conn.close()

    def test_09_lot_sizes_weight_cap_and_no_negative_cash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _write_configs(
                root, pool_codes=["601225", "688825"], start_date="2026-12-24", initial_cash=10000.0,
                max_single_weight_pct=40.0,
                accounts=[{"account_id": "acct", "display_name": "测试", "owner": "t", "track": "A_daily", "initial_cash": 10000.0, "start_date": "2026-12-24", "enabled": True}],
            )
            mdb = _create_market_db(
                root / "market.db",
                stocks=[("601225", "陕西煤业"), ("688825", "长鑫科技")],
                bars=[
                    ("601225", "2026-12-24", 10.0, 10.0, 10.0, 10.0, 1e6, 0.0),
                    ("688825", "2026-12-24", 10.0, 10.0, 10.0, 10.0, 1e6, 0.0),
                    ("601225", "2026-12-25", 10.0, 10.0, 10.0, 10.0, 1e6, 0.0),
                    ("688825", "2026-12-25", 10.0, 10.0, 10.0, 10.0, 1e6, 0.0),
                ],
            )
            ldb = root / "ledger.db"
            out = root / "out"
            _put_order(
                out, "acct", "20261224.json",
                json.dumps({
                    "as_of": "2026-12-24",
                    "decisions": [
                        # 688xxx requesting 150 shares (<200 min lot) -> rejected_below_min_lot
                        {"code": "688825", "action": "买入建仓", "requested_shares": 150},
                        # 601225 target_weight 90% capped at 40% = ¥4000 -> 400 shares
                        {"code": "601225", "action": "买入建仓", "target_weight_pct": 90},
                    ],
                }),
            )
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out)
            conn = _read_ledger(ldb)
            evs = {r["code"]: dict(r) for r in conn.execute("SELECT * FROM paper_order_event").fetchall()}
            self.assertEqual(evs["688825"]["status"], "rejected_below_min_lot")
            self.assertEqual(evs["601225"]["fill_shares"], 400)
            cash = conn.execute("SELECT cash FROM paper_account WHERE account_id='acct'").fetchone()[0]
            self.assertGreaterEqual(cash, 0.0)
            conn.close()

            # Test insufficient cash adjustment prevents negative cash
            cfg2 = _write_configs(
                root / "c2", pool_codes=["601225"], start_date="2026-12-24", initial_cash=1002.0,
                accounts=[{"account_id": "a2", "display_name": "小资金", "owner": "t", "track": "A_daily", "initial_cash": 1002.0, "start_date": "2026-12-24", "enabled": True}],
            )
            ldb2 = root / "l2.db"
            out2 = root / "o2"
            _put_order(out2, "a2", "20261224.json", json.dumps({"as_of": "2026-12-24", "decisions": [{"code": "601225", "action": "买入建仓", "requested_shares": 100}]}))
            run_paper_trading(config_path=cfg2, market_db_path=mdb, ledger_db_path=ldb2, out_dir=out2)
            c2 = _read_ledger(ldb2)
            # 100*10 + min_comm 5.0 + transfer 0.01 = 1005.01 > 1002.0 -> rejected_insufficient_cash
            self.assertEqual(c2.execute("SELECT status FROM paper_order_event").fetchone()[0], "rejected_insufficient_cash")
            self.assertEqual(c2.execute("SELECT cash FROM paper_account WHERE account_id='a2'").fetchone()[0], 1002.0)
            c2.close()

    def test_10_sell_modes_and_auto_stop_loss(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _write_configs(
                root, pool_codes=["601225", "600580", "002050"], start_date="2026-12-24",
                accounts=[{"account_id": "acct", "display_name": "测试", "owner": "t", "track": "A_daily", "initial_cash": 200000.0, "start_date": "2026-12-24", "enabled": True}],
            )
            mdb = _create_market_db(
                root / "market.db",
                stocks=[("601225", "陕西煤业"), ("600580", "卧龙电驱"), ("002050", "三花智控")],
                bars=[
                    ("601225", "2026-12-24", 10.0, 10.0, 10.0, 10.0, 1e6, 0.0),
                    ("600580", "2026-12-24", 10.0, 10.0, 10.0, 10.0, 1e6, 0.0),
                    ("002050", "2026-12-24", 10.0, 10.0, 10.0, 10.0, 1e6, 0.0),
                    # 601225 open 10.8 >= limit 10.5 -> fill at open 10.8
                    ("601225", "2026-12-25", 10.8, 10.7, 10.9, 10.5, 1e6, 0.7),
                    # 600580 open 10.0 > stop 9.5, low 9.4 <= 9.5 -> fill at stop 9.5
                    ("600580", "2026-12-25", 10.0, 9.6, 10.1, 9.4, 1e6, -0.4),
                    # 002050 auto stop-loss triggered during 持有不动 (open 9.2 <= stop 9.5 -> fill at open 9.2)
                    ("002050", "2026-12-25", 9.2, 9.3, 9.4, 9.1, 1e6, -0.7),
                ],
            )
            ldb = root / "ledger.db"
            out = root / "out"
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, init_only=True)
            conn = _read_ledger(ldb)
            for c in ("601225", "600580", "002050"):
                conn.execute("INSERT INTO paper_position VALUES ('acct', ?, ?, 1000, 1000, 10.0, '2026-12-23', '2026-12-24')", (c, c))
            conn.commit()
            conn.close()

            _put_order(
                out, "acct", "20261224.json",
                json.dumps({
                    "as_of": "2026-12-24",
                    "decisions": [
                        {"code": "601225", "action": "逢高减仓", "trigger_price_low": 10.5, "requested_shares": 500},
                        {"code": "600580", "action": "清仓止损", "stop_loss_price": 9.5},
                        {"code": "002050", "action": "持有不动", "stop_loss_price": 9.5},
                    ],
                }),
            )
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out)
            conn = _read_ledger(ldb)
            evs = {r["code"]: dict(r) for r in conn.execute("SELECT * FROM paper_order_event").fetchall()}
            self.assertAlmostEqual(evs["601225"]["fill_price"], 10.8)
            self.assertEqual(evs["601225"]["fill_shares"], 500)
            self.assertAlmostEqual(evs["600580"]["fill_price"], 9.5)
            self.assertEqual(evs["600580"]["fill_shares"], 1000)
            self.assertEqual(evs["002050"]["status"], "auto_stopped")
            self.assertAlmostEqual(evs["002050"]["fill_price"], 9.2)
            tr_002050 = conn.execute("SELECT action FROM paper_trade WHERE code='002050'").fetchone()[0]
            self.assertEqual(tr_002050, "自动止损")
            conn.close()

    def test_11_exact_fees_avg_cost_and_realized_pnl(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _write_configs(
                root, pool_codes=["601225"], start_date="2026-12-23",
                accounts=[{"account_id": "acct", "display_name": "费用校验", "owner": "t", "track": "A_daily", "initial_cash": 200000.0, "start_date": "2026-12-23", "enabled": True}],
            )
            mdb = _create_market_db(
                root / "market.db",
                stocks=[("601225", "陕西煤业")],
                bars=[
                    ("601225", "2026-12-23", 10.0, 10.0, 10.0, 10.0, 1e6, 0.0),
                    ("601225", "2026-12-24", 10.0, 10.0, 10.0, 10.0, 1e6, 0.0),
                    ("601225", "2026-12-25", 12.0, 12.0, 12.0, 12.0, 1e6, 2.0),
                ],
            )
            ldb = root / "ledger.db"
            out = root / "out"
            # Buy 1000 @ 10.00 -> gross 10000, comm max(5, 2.5)=5.00, transfer 0.10, total 5.10, avg_cost 10.0051
            _put_order(out, "acct", "20261223.json", json.dumps({"as_of": "2026-12-23", "decisions": [{"code": "601225", "action": "买入建仓", "requested_shares": 1000}]}))
            # Sell 1000 @ 12.00 -> gross 12000, comm max(5, 3.0)=5.00, stamp 6.00, transfer 0.12, total 11.12
            _put_order(out, "acct", "20261224.json", json.dumps({"as_of": "2026-12-24", "decisions": [{"code": "601225", "action": "清仓止损"}]}))
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out)
            conn = _read_ledger(ldb)
            trades = conn.execute("SELECT * FROM paper_trade ORDER BY trade_id").fetchall()
            self.assertAlmostEqual(trades[0]["commission"], 5.00)
            self.assertAlmostEqual(trades[0]["stamp_duty"], 0.00)
            self.assertAlmostEqual(trades[0]["transfer_fee"], 0.10)
            self.assertAlmostEqual(trades[0]["total_fee"], 5.10)
            self.assertAlmostEqual(trades[0]["avg_cost_after"], 10.0051, places=4)

            self.assertAlmostEqual(trades[1]["commission"], 5.00)
            self.assertAlmostEqual(trades[1]["stamp_duty"], 6.00)
            self.assertAlmostEqual(trades[1]["transfer_fee"], 0.12)
            self.assertAlmostEqual(trades[1]["total_fee"], 11.12)
            expected_realized = round((12.0 - 10.0051) * 1000 - 11.12, 2)
            self.assertAlmostEqual(trades[1]["realized_pnl"], expected_realized, places=2)
            conn.close()

    def test_12_multi_account_isolation_dirty_json_and_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _write_configs(root, pool_codes=["601225"], start_date="2026-12-24")
            mdb = _create_market_db(
                root / "market.db",
                stocks=[("601225", "陕西煤业")],
                bars=[
                    ("601225", "2026-12-24", 20.0, 20.0, 20.0, 20.0, 1e6, 0.0),
                    ("601225", "2026-12-25", 20.0, 21.0, 21.0, 20.0, 1e6, 1.0),
                ],
            )
            ldb = root / "ledger.db"
            out = root / "out"
            _put_order(out, "deyong_daily", "20261224.json", json.dumps({"as_of": "2026-12-24", "decisions": [{"code": "601225", "action": "买入建仓", "requested_shares": 100}]}))
            # Partner has dirty JSON + conflicting files for same as_of
            _put_order(out, "partner_daily", "broken.json", "{not valid json")
            _put_order(out, "partner_daily", "20261224_a.json", json.dumps({"as_of": "2026-12-24", "decisions": [{"code": "601225", "action": "买入建仓", "requested_shares": 100}]}))
            _put_order(out, "partner_daily", "20261224_b.json", json.dumps({"as_of": "2026-12-24", "decisions": [{"code": "601225", "action": "观望不动"}]}))

            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out)
            conn = _read_ledger(ldb)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM paper_trade WHERE account_id='deyong_daily'").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM paper_trade WHERE account_id='partner_daily'").fetchone()[0], 0)
            p_errs = {r["error_code"] for r in conn.execute("SELECT error_code FROM paper_inbox_error WHERE account_id='partner_daily'").fetchall()}
            self.assertIn("parse_error", p_errs)
            self.assertIn("conflicting_orders", p_errs)
            conn.close()
            partner_md = (out / "accounts" / "partner_daily" / "portfolio_latest.md").read_text(encoding="utf-8")
            self.assertIn("收件箱解析告警", partner_md)

    def test_13_multiday_catchup_idempotent_and_dry_run_and_expected_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _write_configs(
                root, pool_codes=["601225"], start_date="2026-12-22",
                accounts=[{"account_id": "acct", "display_name": "测试", "owner": "t", "track": "A_daily", "initial_cash": 100000.0, "start_date": "2026-12-22", "enabled": True}],
            )
            mdb = _create_market_db(
                root / "market.db",
                stocks=[("601225", "陕西煤业")],
                bars=[
                    ("601225", "2026-12-22", 10.0, 10.0, 10.0, 10.0, 1e6, 0.0),
                    ("601225", "2026-12-23", 10.0, 10.5, 10.6, 10.0, 1e6, 0.5),
                    ("601225", "2026-12-24", 10.5, 11.0, 11.0, 10.5, 1e6, 0.5),
                    ("601225", "2026-12-25", 11.0, 11.2, 11.3, 10.9, 1e6, 0.2),
                ],
            )
            ldb = root / "ledger.db"
            out = root / "out"
            _put_order(out, "acct", "20261222.json", json.dumps({"as_of": "2026-12-22", "decisions": [{"code": "601225", "action": "买入建仓", "requested_shares": 1000}]}))

            # expected-date mismatch skips gracefully
            skip_res = run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, expected_date="2026-12-26")
            self.assertEqual(skip_res["status"], "skipped_non_trading_day")
            self.assertFalse(ldb.exists())

            # dry-run does NOT create or mutate ledger DB
            dry_res = run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, dry_run=True)
            self.assertEqual(dry_res["status"], "dry_run")
            self.assertFalse(ldb.exists())

            # Catch up 3 days at once
            r1 = run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out)
            self.assertEqual(r1["settled_dates"], ["2026-12-23", "2026-12-24", "2026-12-25"])

            # Idempotent re-run settles 0 days and adds 0 trades
            r2 = run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out)
            self.assertEqual(r2["settled_dates"], [])
            conn = _read_ledger(ldb)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM paper_trade").fetchone()[0], 1)
            conn.close()

    def test_14_exporter_gdrive_mirror_non_destructive_and_submit_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _write_configs(root, pool_codes=["601225"], start_date="2026-12-24")
            mdb = _create_market_db(
                root / "market.db",
                stocks=[("601225", "陕西煤业")],
                bars=[
                    ("601225", "2026-12-24", 20.0, 20.0, 20.0, 20.0, 1e6, 0.0),
                    ("601225", "2026-12-25", 20.0, 21.0, 21.0, 20.0, 1e6, 1.0),
                ],
                index_bars=[("000300.SH", "2026-12-24", 4000.0), ("000300.SH", "2026-12-25", 4040.0)],
            )
            ldb = root / "ledger.db"
            out = root / "out"
            gd_dir = root / "gdrive"
            gd_dir.mkdir()
            # Unmounted parent must fail closed
            with self.assertRaises(PaperError):
                run_paper_trading(
                    config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out,
                    sync_dir=root / "missing_mount" / "gd",
                )

            # User file inside Google Drive orders_inbox/ must NEVER be deleted
            user_file = gd_dir / "paper_trading" / "accounts" / "deyong_daily" / "orders_inbox" / "20261224.json"
            user_file.parent.mkdir(parents=True, exist_ok=True)
            user_payload = json.dumps({"as_of": "2026-12-24", "decisions": [{"code": "601225", "action": "买入建仓", "requested_shares": 100}]})
            user_file.write_text(user_payload, encoding="utf-8")

            # Also test CLI --submit & --status
            sample_order = root / "sample.md"
            sample_order.write_text(
                "```json\n" + json.dumps({"as_of": "2026-12-25", "decisions": [{"code": "601225", "action": "持有不动"}]}) + "\n```",
                encoding="utf-8",
            )
            rc_sub = paper_trade.main([
                "--config", str(cfg), "--out-dir", str(out), "--sync-dir", str(gd_dir),
                "--submit", "--account", "partner_daily", "--file", str(sample_order),
            ])
            self.assertEqual(rc_sub, 0)

            res = run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, sync_dir=gd_dir)
            self.assertEqual(res["status"], "success")
            self.assertTrue(user_file.is_file())
            self.assertEqual(user_file.read_text(encoding="utf-8"), user_payload)
            # UTF-8-SIG BOM check on CSVs
            for csv_p in (out / "leaderboard.csv", out / "accounts" / "deyong_daily" / "trades_ledger.csv"):
                self.assertTrue(csv_p.read_bytes().startswith(b"\xef\xbb\xbf"))
            # Copy-paste LLM block present & structured directory hint present
            port_md = (out / "accounts" / "deyong_daily" / "portfolio_latest.md").read_text(encoding="utf-8")
            self.assertIn("下单投递目录", port_md)
            self.assertIn("paper_trading/accounts/deyong_daily/orders_inbox/", port_md)
            self.assertIn("可直接粘贴给大模型的当前持仓块", port_md)
            self.assertIn("601225 陕西煤业 100 股", port_md)
            # Structured subdirs: paper_trading/ and prompts/ (all 10 prompt files synced)
            self.assertTrue((gd_dir / "paper_trading" / "leaderboard.md").is_file())
            self.assertTrue((gd_dir / "paper_trading" / "leaderboard.csv").is_file())
            self.assertEqual(len(res["export"]["prompts_synced"]), 10)
            for fname in (
                "SKILL.md",
                "SKILL_ETF.md",
                "etf_allocation_prompt.md",
                "weekly_review_prompt.md",
                "PROMPT_模拟盘通用提示词.md",
                "PARTNER_GUIDE.md",
                "SCHEDULED_TASKS.md",
                "stock_analysis_daily_prompt.md",
                "stock_analysis_weekly_prompt.md",
                "stock_analysis_prompt.md",
            ):
                self.assertTrue((gd_dir / "prompts" / fname).is_file(), f"missing prompt {fname}")
            self.assertFalse((gd_dir / "PROMPT_模拟盘通用提示词.md").exists())
            self.assertFalse((gd_dir / "leaderboard.md").exists())

            # CLI --status succeeds
            rc_st = paper_trade.main(["--config", str(cfg), "--ledger-db", str(ldb), "--no-sync", "--status"])
            self.assertEqual(rc_st, 0)

    def test_15_ignore_template_and_hidden_files_and_market_db_readonly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _write_configs(root, pool_codes=["601225"], start_date="2026-12-24")
            mdb = _create_market_db(
                root / "market.db",
                stocks=[("601225", "陕西煤业")],
                bars=[
                    ("601225", "2026-12-24", 20.0, 20.0, 20.0, 20.0, 1e6, 0.0),
                    ("601225", "2026-12-25", 20.0, 21.0, 21.0, 20.0, 1e6, 1.0),
                ],
            )
            mdb_before = mdb.read_bytes()
            ldb = root / "ledger.db"
            out = root / "out"
            _put_order(out, "deyong_daily", "TEMPLATE_20261224.json", "{broken template")
            _put_order(out, "deyong_daily", "README.md", "notes")
            _put_order(out, "deyong_daily", ".hidden.json", "{broken hidden")
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out)
            conn = _read_ledger(ldb)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM paper_inbox_error").fetchone()[0], 0)
            conn.close()
            self.assertEqual(mdb.read_bytes(), mdb_before)

    def test_16_account_id_path_traversal_rejected_and_b_weekly_track(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_cfg = _write_configs(
                root,
                accounts=[{"account_id": "../evil", "display_name": "Evil", "owner": "x", "track": "A_daily", "initial_cash": 100000.0, "start_date": "2026-12-24"}],
            )
            mdb = _create_market_db(root / "market.db", bars=[("601225", "2026-12-24", 10.0, 10.0, 10.0, 10.0, 1e6, 0.0)])
            with self.assertRaises(PaperError):
                run_paper_trading(config_path=bad_cfg, market_db_path=mdb, ledger_db_path=root / "l.db", out_dir=root / "o")

            # B_weekly order remains active across 3 trading days and fills on day 3
            wk_cfg = _write_configs(
                root / "wk", pool_codes=["601225"], start_date="2026-12-22",
                accounts=[{"account_id": "wk", "display_name": "周线", "owner": "d", "track": "B_weekly", "initial_cash": 100000.0, "start_date": "2026-12-22", "enabled": True}],
            )
            mdb2 = _create_market_db(
                root / "m2.db",
                stocks=[("601225", "陕西煤业")],
                bars=[
                    ("601225", "2026-12-22", 10.0, 10.0, 10.0, 10.0, 1e6, 0.0),
                    ("601225", "2026-12-23", 10.2, 10.2, 10.3, 10.1, 1e6, 0.2),
                    ("601225", "2026-12-24", 10.2, 10.3, 10.4, 10.1, 1e6, 0.1),
                    ("601225", "2026-12-25", 10.0, 9.8, 10.1, 9.5, 1e6, -0.5),
                ],
            )
            out2 = root / "o2"
            ldb2 = root / "l2.db"
            _put_order(
                out2, "wk", "20261222.json",
                json.dumps({"as_of": "2026-12-22", "track": "B_weekly", "decisions": [{"code": "601225", "action": "买入建仓", "trigger_price_high": 9.8, "requested_shares": 1000}]}),
            )
            run_paper_trading(config_path=wk_cfg, market_db_path=mdb2, ledger_db_path=ldb2, out_dir=out2)
            c2 = _read_ledger(ldb2)
            ev = c2.execute("SELECT status, exec_date, fill_price FROM paper_order_event WHERE account_id='wk'").fetchone()
            self.assertEqual(ev["status"], "filled")
            self.assertEqual(ev["exec_date"], "2026-12-25")
            self.assertAlmostEqual(ev["fill_price"], 9.8)
            c2.close()

    def test_17_review_fixes_template_missing_sizing_hs300_equity_dup_code_and_weekly_stop(self):
        # 1. Duplicate code in same decisions list rejected
        with self.assertRaises(ValueError) as ctx:
            parse_order_document(
                json.dumps({
                    "as_of": "2026-12-24",
                    "decisions": [
                        {"code": "601225", "action": "买入建仓", "target_weight_pct": 10},
                        {"code": "601225.SH", "action": "观望不动"},
                    ],
                }),
                watch_pool_codes=["601225"],
            )
        self.assertIn("重复标的", str(ctx.exception))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _write_configs(
                root,
                pool_codes=["601225"],
                start_date="2026-12-23",
                initial_cash=200000.0,
                accounts=[
                    {"account_id": "a_d", "display_name": "日线", "owner": "d", "track": "A_daily", "initial_cash": 200000.0, "start_date": "2026-12-23", "enabled": True},
                    {"account_id": "b_w", "display_name": "周线", "owner": "w", "track": "B_weekly", "initial_cash": 200000.0, "start_date": "2026-12-23", "enabled": True},
                ],
            )
            mdb = _create_market_db(
                root / "market.db",
                stocks=[("601225", "陕西煤业")],
                bars=[
                    ("601225", "2026-12-23", 10.0, 10.0, 10.2, 9.8, 1e6, 0.0),
                    ("601225", "2026-12-24", 10.0, 10.1, 10.3, 9.9, 1e6, 0.1),
                    ("601225", "2026-12-25", 10.0, 9.6, 10.1, 9.4, 1e6, -0.5),
                ],
                index_bars=[
                    ("000300.SH", "2026-12-23", 4000.0),
                    ("000300.SH", "2026-12-24", 4040.0),  # +1%
                    ("000300.SH", "2026-12-25", 4200.0),  # +5% -> 210000.00
                ],
            )
            ldb = root / "ledger.db"
            out = root / "out"

            # 2. Missing sizing buy order -> rejected_missing_sizing (0 trades)
            _put_order(
                out, "a_d", "20261223.json",
                json.dumps({"as_of": "2026-12-23", "decisions": [{"code": "601225", "action": "买入建仓"}]}),
            )
            # Pre-seed position for B_weekly stop-loss carry-over across 12-24 (untriggered) -> 12-25 (triggered)
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, as_of="2026-12-23", init_only=True)
            c_seed = _read_ledger(ldb)
            c_seed.execute("INSERT INTO paper_position VALUES ('b_w', '601225', '陕西煤业', 1000, 1000, 10.0, '2026-12-22', '2026-12-23')")
            c_seed.commit()
            c_seed.close()
            _put_order(
                out, "b_w", "20261223.json",
                json.dumps({"as_of": "2026-12-23", "track": "B_weekly", "decisions": [{"code": "601225", "action": "清仓止损", "stop_loss_price": 9.5}]}),
            )

            # Settle 12-24 first, then 12-25 -> verify single fixed TEMPLATE_ORDER.json (no daily accumulation)
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, as_of="2026-12-24")
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, as_of="2026-12-25")

            tpls = [p.name for p in (out / "accounts" / "a_d" / "orders_inbox").glob("TEMPLATE_*")]
            self.assertEqual(tpls, ["TEMPLATE_ORDER.json"])

            conn = _read_ledger(ldb)
            ev_ad = conn.execute("SELECT status, fill_shares FROM paper_order_event WHERE account_id='a_d'").fetchone()
            self.assertEqual(ev_ad["status"], "rejected_missing_sizing")
            self.assertEqual(ev_ad["fill_shares"], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM paper_trade WHERE account_id='a_d'").fetchone()[0], 0)

            ev_bw = conn.execute("SELECT status, exec_date, fill_price FROM paper_order_event WHERE account_id='b_w'").fetchone()
            self.assertEqual(ev_bw["status"], "filled")
            self.assertEqual(ev_bw["exec_date"], "2026-12-25")
            self.assertAlmostEqual(ev_bw["fill_price"], 9.5)
            conn.close()

            # 3. Verify leaderboard.csv benchmark_hs300 total_equity equals round(nav * initial_cash, 2)
            import csv
            with (out / "leaderboard.csv").open("r", encoding="utf-8-sig", newline="") as fh:
                rows = list(csv.DictReader(fh))
            hs_last = [r for r in rows if r["entity_id"] == "benchmark_hs300" and r["trade_date"] == "2026-12-25"][0]
            self.assertAlmostEqual(float(hs_last["total_equity"]), 210000.0, places=2)

    def test_18_gdoc_gsheet_guard_isolated_per_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mdb = _create_market_db(
                root / "market.db",
                stocks=[("601225", "陕西煤业")],
                bars=[
                    ("601225", "2026-12-24", 20.0, 20.0, 20.0, 20.0, 1e6, 0.0),
                    ("601225", "2026-12-25", 20.0, 21.0, 21.0, 20.0, 1e6, 1.0),
                ],
            )
            cfg = _write_configs(
                root / "ok",
                pool_codes=["601225"],
                start_date="2026-12-24",
                accounts=[
                    {"account_id": "deyong_daily", "display_name": "德勇", "owner": "d", "track": "A_daily", "initial_cash": 100000.0, "start_date": "2026-12-24", "enabled": True},
                    {"account_id": "partner_daily", "display_name": "伙伴", "owner": "p", "track": "A_daily", "initial_cash": 100000.0, "start_date": "2026-12-24", "enabled": True},
                ],
            )
            out = root / "out"
            ldb = root / "ledger.db"
            gd = root / "gd"
            gd.mkdir()
            _put_order(
                out, "deyong_daily", "20261224.json",
                json.dumps({"as_of": "2026-12-24", "decisions": [{"code": "601225", "action": "买入建仓", "requested_shares": 100}]}),
            )
            _put_order(gd / "paper_trading", "partner_daily", "20261224.gdoc", '{"doc_id":"fake"}')
            _put_order(gd / "paper_trading", "partner_daily", "20261224_sheet.gsheet", '{"doc_id":"fake"}')

            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, sync_dir=gd)
            conn = _read_ledger(ldb)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM paper_trade WHERE account_id='deyong_daily'").fetchone()[0], 1)
            err_rows = conn.execute("SELECT error_code, error_message FROM paper_inbox_error WHERE account_id='partner_daily'").fetchall()
            self.assertEqual(len(err_rows), 2)
            self.assertTrue(all(r["error_code"] == "unsupported_gdoc" for r in err_rows))
            self.assertTrue(all(".gdoc/.gsheet" in r["error_message"] for r in err_rows))
            conn.close()
            self.assertTrue((gd / "paper_trading" / "accounts" / "deyong_daily" / "orders_inbox" / "TEMPLATE_ORDER.json").is_file())
            partner_md = (gd / "paper_trading" / "accounts" / "partner_daily" / "portfolio_latest.md").read_text(encoding="utf-8")
            self.assertIn("paper_trading/accounts/partner_daily/orders_inbox/", partner_md)
            self.assertIn("unsupported_gdoc", partner_md)

    def test_19_weekly_etf_carryover_hold_stoploss_supersede_and_inprogress_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "config"
            cfg_dir.mkdir(parents=True)
            stock_pool = cfg_dir / "watch_pool.json"
            stock_pool.write_text(json.dumps({"codes": ["601225", "688825", "688981"]}, ensure_ascii=False), encoding="utf-8")
            etf_pool = cfg_dir / "etf_pool.json"
            etf_pool.write_text(
                json.dumps(
                    {
                        "name": "测试ETF池",
                        "etfs": [
                            {"code": "510300", "thscode": "510300.SH", "name": "沪深300ETF", "asset_class": "A股", "t_plus": 1, "limit_pct": 10.0, "is_qdii": False},
                            {"code": "518880", "thscode": "518880.SH", "name": "黄金ETF", "asset_class": "黄金", "t_plus": 0, "limit_pct": 10.0, "is_qdii": False},
                            {"code": "511090", "thscode": "511090.SH", "name": "30年国债ETF", "asset_class": "债", "t_plus": 0, "limit_pct": 10.0, "is_qdii": False},
                        ],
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
                        "risk_limits": {"max_single_weight_pct": 50.0, "enforce_t_plus_1": True, "auto_stop_loss": True},
                        "accounts": [
                            {"account_id": "bw_hold", "display_name": "周线持有止损", "owner": "d", "track": "B_weekly", "asset_type": "stock", "initial_cash": 200000.0, "start_date": "2026-12-21", "enabled": True},
                            {"account_id": "bw_sup", "display_name": "周线替代", "owner": "d", "track": "B_weekly", "asset_type": "stock", "initial_cash": 200000.0, "start_date": "2026-12-21", "enabled": True},
                            {"account_id": "bw_sup_part", "display_name": "周线部分成交替代", "owner": "d", "track": "B_weekly", "asset_type": "stock", "initial_cash": 200000.0, "start_date": "2026-12-21", "enabled": True},
                            {"account_id": "bw_guard", "display_name": "周线防篡改", "owner": "d", "track": "B_weekly", "asset_type": "stock", "initial_cash": 200000.0, "start_date": "2026-12-21", "enabled": True},
                            {"account_id": "ce_carry", "display_name": "ETF续挂", "owner": "d", "track": "C_etf_weekly", "asset_type": "etf", "initial_cash": 200000.0, "start_date": "2026-12-21", "enabled": True},
                            {"account_id": "ce_hold", "display_name": "ETF持有止损", "owner": "d", "track": "C_etf_weekly", "asset_type": "etf", "initial_cash": 200000.0, "start_date": "2026-12-21", "enabled": True},
                        ],
                        "benchmarks": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # 6 trading days: Day 0 (12-21) .. Day 5 (12-28)
            stock_mdb = _create_market_db(
                root / "stock.db",
                stocks=[("601225", "陕西煤业"), ("688825", "长鑫科技"), ("688981", "中芯国际")],
                bars=[
                    # 601225: Day 1-2 above 9.50; Day 3 low=9.40 breaches 9.50 stop!
                    ("601225", "2026-12-21", 10.0, 10.0, 10.1, 9.9, 1e6, 0.0),
                    ("601225", "2026-12-22", 10.0, 9.9, 10.1, 9.8, 1e6, -0.1),
                    ("601225", "2026-12-23", 9.9, 9.8, 10.0, 9.6, 1e6, -0.1),
                    ("601225", "2026-12-24", 9.7, 9.6, 9.8, 9.4, 1e6, -0.2),
                    ("601225", "2026-12-25", 9.6, 9.7, 9.8, 9.55, 1e6, 0.1),
                    ("601225", "2026-12-28", 9.7, 9.8, 9.9, 9.6, 1e6, 0.1),
                    # 688825: never breaches 18.00 across 5 days; Day 2 low=18.80 hits limit buy <=19.00
                    ("688825", "2026-12-21", 20.0, 20.0, 20.2, 19.8, 1e6, 0.0),
                    ("688825", "2026-12-22", 20.0, 19.8, 20.1, 19.5, 1e6, -0.2),
                    ("688825", "2026-12-23", 19.8, 19.3, 19.9, 18.8, 1e6, -0.5),
                    ("688825", "2026-12-24", 19.3, 19.2, 19.5, 19.0, 1e6, -0.1),
                    ("688825", "2026-12-25", 19.2, 19.3, 19.6, 19.1, 1e6, 0.1),
                    ("688825", "2026-12-28", 19.3, 19.5, 19.7, 19.2, 1e6, 0.2),
                    # 688981: Day 1-2 above 48.0; Day 3 low=47.5 hits Week 1 limit buy <=48.0 (must NOT fill after supersede!)
                    ("688981", "2026-12-21", 50.0, 50.0, 50.5, 49.5, 1e6, 0.0),
                    ("688981", "2026-12-22", 50.0, 49.8, 50.2, 49.2, 1e6, -0.2),
                    ("688981", "2026-12-23", 49.8, 49.5, 50.0, 49.0, 1e6, -0.3),
                    ("688981", "2026-12-24", 49.0, 48.2, 49.2, 47.5, 1e6, -1.3),
                    ("688981", "2026-12-25", 48.2, 48.5, 48.8, 48.0, 1e6, 0.3),
                    ("688981", "2026-12-28", 48.5, 48.8, 49.0, 48.2, 1e6, 0.3),
                ],
            )

            etf_db = root / "etf.db"
            ec = sqlite3.connect(etf_db)
            ec.executescript(
                """
                CREATE TABLE etf_basic (
                    code TEXT PRIMARY KEY,
                    thscode TEXT,
                    name TEXT NOT NULL,
                    asset_class TEXT,
                    t_plus INTEGER DEFAULT 1,
                    limit_pct REAL DEFAULT 10.0,
                    is_qdii INTEGER DEFAULT 0,
                    updated_at TEXT
                );
                CREATE TABLE etf_daily_quote (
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
                """
            )
            ec.executemany(
                "INSERT INTO etf_basic (code, thscode, name, asset_class, t_plus, limit_pct, is_qdii, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, '2026-12-28')",
                [
                    ("510300", "510300.SH", "沪深300ETF", "A股", 1, 10.0, 0),
                    ("518880", "518880.SH", "黄金ETF", "黄金", 0, 10.0, 0),
                    ("511090", "511090.SH", "30年国债ETF", "债", 0, 10.0, 0),
                ],
            )
            ec.executemany(
                "INSERT INTO etf_daily_quote (code, trade_date, open, close, high, low, volume_shares, amount_yuan, change) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    # 510300: limit buy <= 3.95 stays pending Day 1 & Day 2, fills Day 3 (low=3.90)
                    ("510300", "2026-12-21", 4.05, 4.05, 4.08, 4.02, 1e6, 4.05e6, 0.0),
                    ("510300", "2026-12-22", 4.04, 4.03, 4.06, 4.00, 1e6, 4.03e6, -0.02),
                    ("510300", "2026-12-23", 4.02, 4.00, 4.04, 3.98, 1e6, 4.00e6, -0.03),
                    ("510300", "2026-12-24", 4.00, 3.92, 4.01, 3.90, 1e6, 3.92e6, -0.08),
                    ("510300", "2026-12-25", 3.93, 3.96, 3.98, 3.91, 1e6, 3.96e6, 0.04),
                    ("510300", "2026-12-28", 3.96, 3.99, 4.00, 3.94, 1e6, 3.99e6, 0.03),
                    # 518880: hold stop_loss=4.85 -> Day 1-2 above, Day 3 low=4.80 triggers auto_stopped
                    ("518880", "2026-12-21", 5.00, 5.00, 5.02, 4.98, 1e6, 5.0e6, 0.0),
                    ("518880", "2026-12-22", 4.98, 4.96, 5.00, 4.92, 1e6, 4.96e6, -0.04),
                    ("518880", "2026-12-23", 4.96, 4.92, 4.97, 4.88, 1e6, 4.92e6, -0.04),
                    ("518880", "2026-12-24", 4.90, 4.82, 4.92, 4.80, 1e6, 4.82e6, -0.10),
                    ("518880", "2026-12-25", 4.83, 4.85, 4.86, 4.81, 1e6, 4.85e6, 0.03),
                    ("518880", "2026-12-28", 4.85, 4.88, 4.90, 4.84, 1e6, 4.88e6, 0.03),
                    # 511090: hold stop_loss=0.95 -> never breached across all 5 days
                    ("511090", "2026-12-21", 1.00, 1.00, 1.01, 0.99, 1e6, 1.0e6, 0.0),
                    ("511090", "2026-12-22", 1.00, 0.99, 1.01, 0.98, 1e6, 0.99e6, -0.01),
                    ("511090", "2026-12-23", 0.99, 0.98, 1.00, 0.97, 1e6, 0.98e6, -0.01),
                    ("511090", "2026-12-24", 0.98, 0.97, 0.99, 0.96, 1e6, 0.97e6, -0.01),
                    ("511090", "2026-12-25", 0.97, 0.98, 0.99, 0.96, 1e6, 0.98e6, 0.01),
                    ("511090", "2026-12-28", 0.98, 0.99, 1.00, 0.97, 1e6, 0.99e6, 0.01),
                ],
            )
            ec.commit()
            ec.close()

            ldb = root / "ledger.db"
            out = root / "out"

            # Anchor on Day 0 (2026-12-21) and pre-seed initial positions for hold stop-loss tests
            run_paper_trading(
                config_path=paper_cfg, market_db_path=stock_mdb, ledger_db_path=ldb,
                out_dir=out, etf_market_db_path=etf_db, as_of="2026-12-21", init_only=True,
            )
            c_seed = _read_ledger(ldb)
            c_seed.executemany(
                "INSERT INTO paper_position VALUES (?, ?, ?, ?, ?, ?, '2026-12-18', '2026-12-21')",
                [
                    ("bw_hold", "601225", "陕西煤业", 1000, 1000, 10.0),
                    ("bw_hold", "688825", "长鑫科技", 1000, 1000, 20.0),
                    ("bw_sup", "601225", "陕西煤业", 1000, 1000, 10.0),
                    ("bw_sup_part", "601225", "陕西煤业", 1000, 1000, 10.0),
                    ("ce_hold", "518880", "黄金ETF", 1000, 1000, 5.0),
                    ("ce_hold", "511090", "30年国债ETF", 1000, 1000, 1.0),
                ],
            )
            c_seed.commit()
            c_seed.close()

            # Submit initial Day 0 batches
            _put_order(
                out, "ce_carry", "20261221.json",
                json.dumps({"as_of": "2026-12-21", "track": "C_etf_weekly", "decisions": [{"code": "510300", "action": "买入建仓", "trigger_price_high": 3.95, "requested_shares": 1000}]}),
            )
            _put_order(
                out, "bw_hold", "20261221.json",
                json.dumps({
                    "as_of": "2026-12-21",
                    "track": "B_weekly",
                    "decisions": [
                        {"code": "601225", "action": "持有不动", "stop_loss_price": 9.50},
                        {"code": "688825", "action": "持有不动", "stop_loss_price": 18.00},
                    ],
                }),
            )
            _put_order(
                out, "ce_hold", "20261221.json",
                json.dumps({
                    "as_of": "2026-12-21",
                    "track": "C_etf_weekly",
                    "decisions": [
                        {"code": "518880", "action": "持有不动", "stop_loss_price": 4.85},
                        {"code": "511090", "action": "持有不动", "stop_loss_price": 0.95},
                    ],
                }),
            )
            _put_order(
                out, "bw_sup", "20261221.json",
                json.dumps({
                    "as_of": "2026-12-21",
                    "track": "B_weekly",
                    "decisions": [
                        {"code": "601225", "action": "持有不动", "stop_loss_price": 9.50},
                        {"code": "688981", "action": "买入建仓", "trigger_price_high": 48.0, "requested_shares": 200},
                    ],
                }),
            )
            _put_order(
                out, "bw_sup_part", "20261221.json",
                json.dumps({
                    "as_of": "2026-12-21",
                    "track": "B_weekly",
                    "decisions": [
                        {"code": "601225", "action": "持有不动", "stop_loss_price": 9.50},
                        {"code": "688825", "action": "买入建仓", "order_type": "market", "requested_shares": 200},
                        {"code": "688981", "action": "买入建仓", "trigger_price_high": 48.0, "requested_shares": 200},
                    ],
                }),
            )

            # Bug 3 pre-execution check: write bw_guard Day 0 inbox, then overwrite before Day 1 settlement
            _put_order(
                out, "bw_guard", "20261221.json",
                json.dumps({
                    "as_of": "2026-12-21",
                    "track": "B_weekly",
                    "decisions": [{"code": "601225", "action": "买入建仓", "order_type": "market", "requested_shares": 100}],
                }),
            )
            run_paper_trading(
                config_path=paper_cfg, market_db_path=stock_mdb, ledger_db_path=ldb,
                out_dir=out, etf_market_db_path=etf_db, as_of="2026-12-21",
            )
            # Modify bw_guard Day 0 file BEFORE Day 1 settlement -> must cleanly update pending batch
            _put_order(
                out, "bw_guard", "20261221.json",
                json.dumps({
                    "as_of": "2026-12-21",
                    "track": "B_weekly",
                    "decisions": [
                        {"code": "601225", "action": "买入建仓", "order_type": "market", "requested_shares": 200},
                        {"code": "688825", "action": "买入建仓", "trigger_price_high": 19.0, "requested_shares": 200},
                    ],
                }),
            )

            # --- Day 1 (2026-12-22) ---
            run_paper_trading(
                config_path=paper_cfg, market_db_path=stock_mdb, ledger_db_path=ldb,
                out_dir=out, etf_market_db_path=etf_db, as_of="2026-12-22",
            )
            c = _read_ledger(ldb)
            self.assertEqual(c.execute("SELECT status FROM paper_order_batch WHERE account_id='ce_carry' AND as_of='2026-12-21'").fetchone()[0], "pending")
            self.assertEqual(c.execute("SELECT status FROM paper_order_event WHERE account_id='ce_carry' AND code='510300'").fetchone()[0], "pending")
            self.assertEqual(c.execute("SELECT status FROM paper_order_batch WHERE account_id='bw_hold' AND as_of='2026-12-21'").fetchone()[0], "pending")
            self.assertEqual(
                {r["code"]: r["status"] for r in c.execute("SELECT code, status FROM paper_order_event WHERE account_id='bw_hold'").fetchall()},
                {"601225": "pending", "688825": "pending"},
            )
            self.assertEqual(c.execute("SELECT status FROM paper_order_batch WHERE account_id='ce_hold' AND as_of='2026-12-21'").fetchone()[0], "pending")
            self.assertEqual(
                {r["code"]: r["status"] for r in c.execute("SELECT code, status FROM paper_order_event WHERE account_id='ce_hold'").fetchall()},
                {"518880": "pending", "511090": "pending"},
            )
            # bw_guard updated before Day 1 -> 601225 filled 200 shares on Day 1, 688825 still pending, batch pending
            self.assertEqual(c.execute("SELECT message FROM paper_order_batch WHERE account_id='bw_guard' AND as_of='2026-12-21'").fetchone()[0], "updated_pending")
            self.assertEqual(c.execute("SELECT status FROM paper_order_batch WHERE account_id='bw_guard' AND as_of='2026-12-21'").fetchone()[0], "pending")
            self.assertEqual(
                {r["code"]: (r["status"], r["fill_shares"]) for r in c.execute("SELECT code, status, fill_shares FROM paper_order_event WHERE account_id='bw_guard'").fetchall()},
                {"601225": ("filled", 200), "688825": ("pending", 0)},
            )
            c.close()

            # Before Day 2: tamper with bw_guard 20261221.json (new SHA) -> must be rejected as ignored_in_progress_batch!
            _put_order(
                out, "bw_guard", "20261221.json",
                json.dumps({
                    "as_of": "2026-12-21",
                    "track": "B_weekly",
                    "decisions": [
                        {"code": "601225", "action": "买入建仓", "order_type": "market", "requested_shares": 500},
                        {"code": "688825", "action": "买入建仓", "trigger_price_high": 19.0, "requested_shares": 400},
                    ],
                }),
            )

            # --- Day 2 (2026-12-23) ---
            run_paper_trading(
                config_path=paper_cfg, market_db_path=stock_mdb, ledger_db_path=ldb,
                out_dir=out, etf_market_db_path=etf_db, as_of="2026-12-23",
            )
            c = _read_ledger(ldb)
            self.assertEqual(c.execute("SELECT status FROM paper_order_batch WHERE account_id='ce_carry' AND as_of='2026-12-21'").fetchone()[0], "pending")
            self.assertEqual(c.execute("SELECT status FROM paper_order_event WHERE account_id='ce_carry' AND code='510300'").fetchone()[0], "pending")
            self.assertEqual(
                {r["code"]: r["status"] for r in c.execute("SELECT code, status FROM paper_order_event WHERE account_id='bw_hold'").fetchall()},
                {"601225": "pending", "688825": "pending"},
            )
            self.assertEqual(
                {r["code"]: r["status"] for r in c.execute("SELECT code, status FROM paper_order_event WHERE account_id='ce_hold'").fetchall()},
                {"518880": "pending", "511090": "pending"},
            )
            # Bug 3 assertions on Day 2: ignored_in_progress_batch recorded, 601225 traded only ONCE, 688825 fills 200 shares, batch settles
            err_g = c.execute("SELECT error_code, error_message FROM paper_inbox_error WHERE account_id='bw_guard'").fetchall()
            self.assertEqual(len(err_g), 1)
            self.assertEqual(err_g[0]["error_code"], "ignored_in_progress_batch")
            self.assertEqual(c.execute("SELECT COUNT(*) FROM paper_trade WHERE account_id='bw_guard' AND code='601225'").fetchone()[0], 1)
            ev_688825 = c.execute("SELECT status, exec_date, fill_shares FROM paper_order_event WHERE account_id='bw_guard' AND code='688825'").fetchone()
            self.assertEqual((ev_688825["status"], ev_688825["exec_date"], ev_688825["fill_shares"]), ("filled", "2026-12-23", 200))
            self.assertEqual(c.execute("SELECT status FROM paper_order_batch WHERE account_id='bw_guard' AND as_of='2026-12-21'").fetchone()[0], "settled")
            c.close()

            # Submit Week 2 (as_of Day 2 = 2026-12-23) for bw_sup and bw_sup_part before Day 3 settlement
            _put_order(
                out, "bw_sup", "20261223.json",
                json.dumps({
                    "as_of": "2026-12-23",
                    "track": "B_weekly",
                    "decisions": [{"code": "688825", "action": "买入建仓", "order_type": "market", "requested_shares": 200}],
                }),
            )
            _put_order(
                out, "bw_sup_part", "20261223.json",
                json.dumps({
                    "as_of": "2026-12-23",
                    "track": "B_weekly",
                    "decisions": [{"code": "688981", "action": "观望不动"}],
                }),
            )

            # --- Day 3 (2026-12-24) ---
            run_paper_trading(
                config_path=paper_cfg, market_db_path=stock_mdb, ledger_db_path=ldb,
                out_dir=out, etf_market_db_path=etf_db, as_of="2026-12-24",
            )
            c = _read_ledger(ldb)
            # Bug 1: ce_carry fills on Day 3 and batch becomes settled
            ce_ev = c.execute("SELECT status, exec_date, fill_price FROM paper_order_event WHERE account_id='ce_carry' AND code='510300'").fetchone()
            self.assertEqual((ce_ev["status"], ce_ev["exec_date"]), ("filled", "2026-12-24"))
            self.assertAlmostEqual(ce_ev["fill_price"], 3.95)
            ce_b = c.execute("SELECT status, settled_date FROM paper_order_batch WHERE account_id='ce_carry' AND as_of='2026-12-21'").fetchone()
            self.assertEqual((ce_b["status"], ce_b["settled_date"]), ("settled", "2026-12-24"))

            # Bug 2 (B_weekly): 601225 auto_stopped on Day 3, 688825 still pending, batch still pending
            bw_evs = {r["code"]: dict(r) for r in c.execute("SELECT * FROM paper_order_event WHERE account_id='bw_hold'").fetchall()}
            self.assertEqual(bw_evs["601225"]["status"], "auto_stopped")
            self.assertEqual(bw_evs["601225"]["exec_date"], "2026-12-24")
            self.assertAlmostEqual(bw_evs["601225"]["fill_price"], 9.50)
            self.assertEqual(bw_evs["688825"]["status"], "pending")
            self.assertEqual(c.execute("SELECT status FROM paper_order_batch WHERE account_id='bw_hold' AND as_of='2026-12-21'").fetchone()[0], "pending")
            self.assertEqual(c.execute("SELECT COUNT(*) FROM paper_trade WHERE account_id='bw_hold' AND code='601225' AND side='SELL'").fetchone()[0], 1)

            # Bug 2 (C_etf_weekly): 518880 auto_stopped on Day 3, 511090 still pending, batch still pending
            ce_h_evs = {r["code"]: dict(r) for r in c.execute("SELECT * FROM paper_order_event WHERE account_id='ce_hold'").fetchall()}
            self.assertEqual(ce_h_evs["518880"]["status"], "auto_stopped")
            self.assertEqual(ce_h_evs["518880"]["exec_date"], "2026-12-24")
            self.assertAlmostEqual(ce_h_evs["518880"]["fill_price"], 4.85)
            self.assertEqual(ce_h_evs["511090"]["status"], "pending")
            self.assertEqual(c.execute("SELECT status FROM paper_order_batch WHERE account_id='ce_hold' AND as_of='2026-12-21'").fetchone()[0], "pending")

            # Bug 2 (Superseding): bw_sup Week 1 superseded on Day 3 -> hold=no_action, buy=expired, batch=expired; Week 2 fills!
            w1_evs = {r["code"]: dict(r) for r in c.execute("SELECT * FROM paper_order_event WHERE account_id='bw_sup' AND as_of='2026-12-21'").fetchall()}
            self.assertEqual((w1_evs["601225"]["status"], w1_evs["601225"]["exec_date"]), ("no_action", "2026-12-24"))
            self.assertEqual((w1_evs["688981"]["status"], w1_evs["688981"]["exec_date"]), ("expired", "2026-12-24"))
            w1_b = c.execute("SELECT status, message FROM paper_order_batch WHERE account_id='bw_sup' AND as_of='2026-12-21'").fetchone()
            self.assertEqual(w1_b["status"], "expired")
            self.assertIn("被新周批次 2026-12-23 替代", w1_b["message"])
            self.assertEqual(c.execute("SELECT COUNT(*) FROM paper_trade WHERE account_id='bw_sup' AND code='688981'").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM paper_trade WHERE account_id='bw_sup' AND code='601225'").fetchone()[0], 0)
            w2_ev = c.execute("SELECT status, exec_date, fill_shares FROM paper_order_event WHERE account_id='bw_sup' AND as_of='2026-12-23'").fetchone()
            self.assertEqual((w2_ev["status"], w2_ev["exec_date"], w2_ev["fill_shares"]), ("filled", "2026-12-24", 200))
            self.assertEqual(c.execute("SELECT status FROM paper_order_batch WHERE account_id='bw_sup' AND as_of='2026-12-23'").fetchone()[0], "settled")

            # Bug 2 (Superseding with prior fill): bw_sup_part Week 1 had 688825 filled -> Week 1 batch status='settled', hold='no_action', buy='expired'
            w1p_evs = {r["code"]: dict(r) for r in c.execute("SELECT * FROM paper_order_event WHERE account_id='bw_sup_part' AND as_of='2026-12-21'").fetchall()}
            self.assertEqual(w1p_evs["688825"]["status"], "filled")
            self.assertEqual(w1p_evs["601225"]["status"], "no_action")
            self.assertEqual(w1p_evs["688981"]["status"], "expired")
            self.assertEqual(c.execute("SELECT status FROM paper_order_batch WHERE account_id='bw_sup_part' AND as_of='2026-12-21'").fetchone()[0], "settled")
            c.close()

            # --- Day 4 (2026-12-25) ---
            run_paper_trading(
                config_path=paper_cfg, market_db_path=stock_mdb, ledger_db_path=ldb,
                out_dir=out, etf_market_db_path=etf_db, as_of="2026-12-25",
            )
            c = _read_ledger(ldb)
            self.assertEqual(c.execute("SELECT status FROM paper_order_event WHERE account_id='bw_hold' AND code='688825'").fetchone()[0], "pending")
            self.assertEqual(c.execute("SELECT status FROM paper_order_batch WHERE account_id='bw_hold' AND as_of='2026-12-21'").fetchone()[0], "pending")
            self.assertEqual(c.execute("SELECT status FROM paper_order_event WHERE account_id='ce_hold' AND code='511090'").fetchone()[0], "pending")
            self.assertEqual(c.execute("SELECT status FROM paper_order_batch WHERE account_id='ce_hold' AND as_of='2026-12-21'").fetchone()[0], "pending")
            c.close()

            # --- Day 5 (2026-12-28) ---
            run_paper_trading(
                config_path=paper_cfg, market_db_path=stock_mdb, ledger_db_path=ldb,
                out_dir=out, etf_market_db_path=etf_db, as_of="2026-12-28",
            )
            c = _read_ledger(ldb)
            bw_d5 = c.execute("SELECT status, exec_date FROM paper_order_event WHERE account_id='bw_hold' AND code='688825'").fetchone()
            self.assertEqual((bw_d5["status"], bw_d5["exec_date"]), ("no_action", "2026-12-28"))
            self.assertEqual(c.execute("SELECT status, settled_date FROM paper_order_batch WHERE account_id='bw_hold' AND as_of='2026-12-21'").fetchone()[:], ("settled", "2026-12-28"))

            ce_d5 = c.execute("SELECT status, exec_date FROM paper_order_event WHERE account_id='ce_hold' AND code='511090'").fetchone()
            self.assertEqual((ce_d5["status"], ce_d5["exec_date"]), ("no_action", "2026-12-28"))
            self.assertEqual(c.execute("SELECT status, settled_date FROM paper_order_batch WHERE account_id='ce_hold' AND as_of='2026-12-21'").fetchone()[:], ("settled", "2026-12-28"))
            c.close()

    def test_20_account_id_mismatch_guard_and_template_field(self):
        # 1. parse_order_document: missing account_id -> None; valid -> stripped; invalid -> ValueError
        base_doc = {"as_of": "2026-12-24", "decisions": [{"code": "601225", "action": "观望不动"}]}
        self.assertIsNone(parse_order_document(json.dumps(base_doc))["account_id"])
        valid_doc = dict(base_doc, account_id="  deyong_daily  ")
        self.assertEqual(parse_order_document(json.dumps(valid_doc))["account_id"], "deyong_daily")
        with self.assertRaises(ValueError):
            parse_order_document(json.dumps(dict(base_doc, account_id=123)))
        with self.assertRaises(ValueError):
            parse_order_document(json.dumps(dict(base_doc, account_id="../evil")))

        # 2. Inbox ingest mismatch guard + matching account still settles + submit_order_file guard + template field
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _write_configs(root)
            mdb = _create_market_db(
                root / "market.db",
                stocks=[("601225", "陕西煤业")],
                bars=[
                    ("601225", "2026-12-24", 20.0, 20.0, 20.2, 19.8, 1e6, 0.0),
                    ("601225", "2026-12-25", 20.0, 20.5, 20.6, 19.9, 1e6, 0.5),
                ],
            )
            ldb = root / "ledger.db"
            out = root / "out"
            run_paper_trading(
                config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, as_of="2026-12-24", init_only=True
            )

            # Template contains account_id for each account
            tpl_daily = json.loads(
                (out / "accounts" / "deyong_daily" / "orders_inbox" / "TEMPLATE_ORDER.json").read_text(encoding="utf-8")
            )
            self.assertEqual(tpl_daily.get("account_id"), "deyong_daily")
            self.assertEqual(next(iter(tpl_daily.keys())), "account_id")

            # Drop mismatched account_id order into deyong_daily/orders_inbox/
            _put_order(
                out,
                "deyong_daily",
                "order_20261224.json",
                json.dumps(
                    {
                        "account_id": "deyong_weekly",
                        "as_of": "2026-12-24",
                        "decisions": [{"code": "601225", "action": "买入建仓", "order_type": "market", "requested_shares": 100}],
                    }
                ),
            )
            # Drop matching account_id order into partner_daily/orders_inbox/
            _put_order(
                out,
                "partner_daily",
                "order_20261224.json",
                json.dumps(
                    {
                        "account_id": "partner_daily",
                        "as_of": "2026-12-24",
                        "decisions": [{"code": "601225", "action": "买入建仓", "order_type": "market", "requested_shares": 100}],
                    }
                ),
            )

            # submit_order_file must raise PaperError on mismatch
            bad_file = root / "bad_order.json"
            bad_file.write_text(
                json.dumps(
                    {
                        "account_id": "partner_daily",
                        "as_of": "2026-12-24",
                        "decisions": [{"code": "601225", "action": "观望不动"}],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(PaperError):
                submit_order_file(config_path=cfg, account_id="deyong_daily", order_file=bad_file, out_dir=out)

            run_paper_trading(
                config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, as_of="2026-12-25"
            )
            conn = _read_ledger(ldb)
            try:
                errs = conn.execute(
                    "SELECT error_code, error_message FROM paper_inbox_error WHERE account_id='deyong_daily'"
                ).fetchall()
                self.assertEqual(len(errs), 1)
                self.assertEqual(errs[0]["error_code"], "account_id_mismatch")
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM paper_order_batch WHERE account_id='deyong_daily'").fetchone()[0],
                    0,
                )
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM paper_trade WHERE account_id='deyong_daily'").fetchone()[0],
                    0,
                )
                # Matching account settles normally
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM paper_trade WHERE account_id='partner_daily'").fetchone()[0],
                    1,
                )
            finally:
                conn.close()

    def test_21_astra_p0_p1_remediation(self):
        import hashlib
        import os
        from datetime import datetime, timedelta, timezone

        sh_tz = timezone(timedelta(hours=8))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 6 trading days: Day0=12-21 .. Day5=12-28
            dates = ["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25", "2026-12-28"]
            bars = [
                # 601225: Day1 (12-22) limit-down locked at 9.00 (prev_close=10.0), Day2 (12-23) opens 8.80 (< stop 9.50)
                ("601225", "2026-12-21", 10.0, 10.0, 10.1, 9.9, 1e6, 0.0),
                ("601225", "2026-12-22", 9.0, 9.0, 9.0, 9.0, 1e5, -1.0),
                ("601225", "2026-12-23", 8.8, 8.7, 9.1, 8.6, 1e6, -0.3),
                ("601225", "2026-12-24", 8.7, 8.8, 8.9, 8.6, 1e6, 0.1),
                ("601225", "2026-12-25", 8.8, 8.9, 9.0, 8.7, 1e6, 0.1),
                ("601225", "2026-12-28", 8.9, 9.0, 9.1, 8.8, 1e6, 0.1),
                # 600580: steady 10.0, then missing bar on 12-28 (for P1-07 stale_marks fallback to 12.0 close on 12-25, NOT avg_cost 10.0)
                ("600580", "2026-12-21", 10.0, 10.0, 10.1, 9.9, 1e6, 0.0),
                ("600580", "2026-12-22", 10.0, 10.5, 10.6, 9.9, 1e6, 0.5),
                ("600580", "2026-12-23", 10.5, 11.0, 11.2, 10.4, 1e6, 0.5),
                ("600580", "2026-12-24", 11.0, 11.5, 11.6, 10.9, 1e6, 0.5),
                ("600580", "2026-12-25", 11.5, 12.0, 12.1, 11.4, 1e6, 0.5),
                # 600036: steady 20.0 (for P1-06 weight cap + watchlist whitelist + P2-03 Day 5 expiry)
                ("600036", "2026-12-21", 20.0, 20.0, 20.2, 19.8, 1e6, 0.0),
                ("600036", "2026-12-22", 20.0, 20.0, 20.2, 19.8, 1e6, 0.0),
                ("600036", "2026-12-23", 20.0, 20.0, 20.2, 19.8, 1e6, 0.0),
                ("600036", "2026-12-24", 20.0, 20.0, 20.2, 19.8, 1e6, 0.0),
                ("600036", "2026-12-25", 20.0, 20.0, 20.2, 19.8, 1e6, 0.0),
                ("600036", "2026-12-28", 20.0, 20.0, 20.2, 19.8, 1e6, 0.0),
            ]
            mdb = _create_market_db(
                root / "m.db",
                stocks=[("601225", "陕西煤业"), ("600580", "卧龙电驱"), ("600036", "招商银行")],
                bars=bars,
                index_bars=[("000300.SH", d, 4000.0) for d in dates],
            )
            cfg = _write_configs(
                root / "cfg",
                pool_codes=["601225", "600580", "600036"],
                start_date="2026-12-21",
                max_single_weight_pct=40.0,
                accounts=[
                    {"account_id": "a_ok", "display_name": "正常户", "owner": "d", "track": "A_daily", "initial_cash": 100000.0, "start_date": "2026-12-21", "enabled": True},
                    {"account_id": "a_wait", "display_name": "待同步户", "owner": "d", "track": "A_daily", "initial_cash": 100000.0, "start_date": "2026-12-21", "enabled": True},
                    {"account_id": "a_sha", "display_name": "摘要篡改户", "owner": "d", "track": "A_daily", "initial_cash": 100000.0, "start_date": "2026-12-21", "enabled": True},
                    {"account_id": "a_wl", "display_name": "白名单户", "owner": "d", "track": "A_daily", "initial_cash": 100000.0, "start_date": "2026-12-21", "enabled": True},
                    {"account_id": "b_hold", "display_name": "周持有跌停户", "owner": "d", "track": "B_weekly", "asset_type": "stock", "initial_cash": 100000.0, "start_date": "2026-12-21", "enabled": True},
                    {"account_id": "b_sell", "display_name": "周止损跌停户", "owner": "d", "track": "B_weekly", "asset_type": "stock", "initial_cash": 100000.0, "start_date": "2026-12-21", "enabled": True},
                    {"account_id": "b_exp", "display_name": "周五日到期户", "owner": "d", "track": "B_weekly", "asset_type": "stock", "initial_cash": 100000.0, "start_date": "2026-12-21", "enabled": True},
                ],
            )
            # Enable order cutoff gate for P0-02 testing
            raw_cfg = json.loads(cfg.read_text(encoding="utf-8"))
            raw_cfg["risk_limits"]["enforce_order_cutoff"] = True
            raw_cfg["risk_limits"]["order_cutoff_time"] = "09:25"
            cfg.write_text(json.dumps(raw_cfg, ensure_ascii=False), encoding="utf-8")

            ldb = root / "ledger.db"
            out = root / "out"
            gd = root / "gd"
            gd.mkdir()

            # P0-04: submit_order_file rejects track_mismatch
            bad_track = root / "bad_track.json"
            bad_track.write_text(json.dumps({"account_id": "a_ok", "track": "B_weekly", "as_of": "2026-12-21", "decisions": []}), encoding="utf-8")
            with self.assertRaises(PaperError):
                submit_order_file(config_path=cfg, account_id="a_ok", order_file=bad_track, out_dir=out)

            # Anchor all accounts on 2026-12-21
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, sync_dir=gd, as_of="2026-12-21", init_only=True)

            # Seed positions & watchlist_json for a_wl
            c_seed = sqlite3.connect(ldb)
            c_seed.executemany(
                "INSERT INTO paper_position VALUES (?, ?, ?, ?, ?, ?, '2026-12-18', '2026-12-21')",
                [
                    ("b_hold", "601225", "陕西煤业", 1000, 1000, 10.0),
                    ("b_sell", "601225", "陕西煤业", 1000, 1000, 10.0),
                    ("a_ok", "600580", "卧龙电驱", 1000, 1000, 10.0),
                ],
            )
            c_seed.execute(
                "UPDATE paper_account SET watchlist_json=? WHERE account_id='a_wl'",
                (json.dumps(["600036"]),),
            )
            c_seed.commit()
            c_seed.close()

            late_ts = datetime(2026, 12, 22, 18, 0, 0, tzinfo=sh_tz).timestamp()

            # 1) a_ok: valid cloud receipt (2026-12-21 21:15) overrides late local mtime (12-22 18:00),
            #    and requested_shares=4000 (80k = 80%) clamped to 40% cap (2000 shares = 40k)!
            ok_body = json.dumps({
                "account_id": "a_ok", "track": "A_daily", "as_of": "2026-12-21",
                "decisions": [{"code": "600036", "action": "买入建仓", "order_type": "market", "requested_shares": 4000}],
            })
            ok_path = _put_order(out, "a_ok", "20261221.json", ok_body)
            os.utime(ok_path, (late_ts, late_ts))
            ok_sha = hashlib.sha256(ok_body.encode("utf-8")).hexdigest()
            (out / "accounts" / "a_ok" / "cloud_receipts.json").write_text(
                json.dumps({"schema_version": 1, "account_id": "a_ok", "receipts": {
                    "2026-12-21": {"as_of": "2026-12-21", "file_sha256": ok_sha, "received_at": "2026-12-21 21:15:00"},
                }}),
                encoding="utf-8",
            )

            # 2) a_wait: cloud_receipts.json lists 2026-12-21, but file has NOT synced locally -> waiting_for_sync (ONLY pauses a_wait!)
            wait_dir = out / "accounts" / "a_wait"
            wait_dir.mkdir(parents=True, exist_ok=True)
            (wait_dir / "cloud_receipts.json").write_text(
                json.dumps({"schema_version": 1, "account_id": "a_wait", "receipts": {
                    "2026-12-21": {"as_of": "2026-12-21", "file_sha256": "deadbeef", "received_at": "2026-12-21 21:15:00"},
                }}),
                encoding="utf-8",
            )

            # 3) a_sha: SHA mismatch recorded as receipt_sha_mismatch + track_mismatch recorded in inbox errors
            sha_body = json.dumps({"account_id": "a_sha", "track": "A_daily", "as_of": "2026-12-21", "decisions": []})
            _put_order(out, "a_sha", "20261221.json", sha_body)
            (out / "accounts" / "a_sha" / "cloud_receipts.json").write_text(
                json.dumps({"schema_version": 1, "account_id": "a_sha", "receipts": {
                    "2026-12-21": {"as_of": "2026-12-21", "file_sha256": "000000000000", "received_at": "2026-12-21 21:15:00"},
                }}),
                encoding="utf-8",
            )
            _put_order(out, "a_sha", "20261222.json", json.dumps({"account_id": "a_sha", "track": "B_weekly", "as_of": "2026-12-22", "decisions": []}))

            # 4) a_wl: 601225 not in watchlist_json -> rejected_not_in_account_watchlist
            wl_body = json.dumps({
                "account_id": "a_wl", "track": "A_daily", "as_of": "2026-12-21",
                "decisions": [{"code": "601225", "action": "买入建仓", "order_type": "market", "requested_shares": 100}],
            })
            wl_path = _put_order(out, "a_wl", "20261221.json", wl_body)
            early_ts = datetime(2026, 12, 21, 21, 15, 0, tzinfo=sh_tz).timestamp()
            os.utime(wl_path, (early_ts, early_ts))

            # 5) b_hold: Day1 (12-22) limit-down locked; Day2 (12-23) opens 8.80 (< stop 9.50) -> MUST auto_stopped on Day2!
            #    Also send an EMPTY new weekly batch on 12-22 (must NOT supersede b_hold's 12-21 stop-loss protection!)
            bh1 = _put_order(out, "b_hold", "20261221.json", json.dumps({
                "account_id": "b_hold", "track": "B_weekly", "as_of": "2026-12-21",
                "decisions": [{"code": "601225", "action": "持有不动", "stop_loss_price": 9.50}],
            }))
            os.utime(bh1, (early_ts, early_ts))
            bh_empty = _put_order(out, "b_hold", "20261222.json", json.dumps({
                "account_id": "b_hold", "track": "B_weekly", "as_of": "2026-12-22",
                "decisions": [],
            }))
            ts_22 = datetime(2026, 12, 22, 21, 15, 0, tzinfo=sh_tz).timestamp()
            os.utime(bh_empty, (ts_22, ts_22))

            # 6) b_sell: weekly 清仓止损 <= 9.50 kept pending on Day1 limit-down, fills on Day2 open at 8.80!
            bs1 = _put_order(out, "b_sell", "20261221.json", json.dumps({
                "account_id": "b_sell", "track": "B_weekly", "as_of": "2026-12-21",
                "decisions": [{"code": "601225", "action": "清仓止损", "stop_loss_price": 9.50}],
            }))
            os.utime(bs1, (early_ts, early_ts))

            # 7) b_exp: weekly limit buy <= 18.0 on 600036 (always 20.0) expires cleanly on Day 5 close (2026-12-28)!
            be1 = _put_order(out, "b_exp", "20261221.json", json.dumps({
                "account_id": "b_exp", "track": "B_weekly", "as_of": "2026-12-21",
                "decisions": [{"code": "600036", "action": "买入建仓", "trigger_price_high": 18.0, "requested_shares": 100}],
            }))
            os.utime(be1, (early_ts, early_ts))

            # Run through Day 5 (2026-12-28)
            res = run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, sync_dir=gd, as_of="2026-12-28")

            # P0-01: release_manifest.json written to both out_dir and gd/paper_trading
            m_local = out / "release_manifest.json"
            m_drive = gd / "paper_trading" / "release_manifest.json"
            self.assertTrue(m_local.is_file())
            self.assertTrue(m_drive.is_file())
            manifest = json.loads(m_local.read_text(encoding="utf-8"))
            self.assertEqual(manifest["trade_date"], "2026-12-28")
            self.assertIn("release_id", manifest)
            self.assertIn("prompts_sha256", manifest)
            self.assertIn("a_ok", manifest["accounts"])

            # P0-06: a_wait paused with waiting_for_sync, while a_ok settled all 5 days
            self.assertEqual(res["accounts"]["a_wait"]["settled_days"], 0)
            self.assertEqual(res["accounts"]["a_wait"]["waiting_for_sync"], ["2026-12-21"])
            self.assertEqual(res["accounts"]["a_ok"]["settled_days"], 5)

            # P1-07: a_ok stale_marks recorded for 600580 on 2026-12-28 referencing 2026-12-25 (close=12.0, NOT avg_cost=10.0)
            stale = res["accounts"]["a_ok"].get("stale_marks") or []
            self.assertTrue(any(s["trade_date"] == "2026-12-28" and s["code"] == "600580" and s["ref_date"] == "2026-12-25" for s in stale))

            conn = _read_ledger(ldb)
            try:
                # P0-02 + P1-06: a_ok filled via cloud receipt override; pre_open_equity=110,000 -> 40% cap = 44,000 = 2200 shares
                a_ok_tr = conn.execute("SELECT shares, price FROM paper_trade WHERE account_id='a_ok' AND code='600036'").fetchone()
                self.assertIsNotNone(a_ok_tr)
                self.assertEqual(a_ok_tr["shares"], 2200)

                err_codes = {r["error_code"] for r in conn.execute("SELECT error_code FROM paper_inbox_error WHERE account_id='a_sha'").fetchall()}
                self.assertIn("receipt_sha_mismatch", err_codes)
                self.assertIn("track_mismatch", err_codes)

                # P1-06: a_wl rejected_not_in_account_watchlist
                wl_ev = conn.execute("SELECT status FROM paper_order_event WHERE account_id='a_wl' AND code='601225'").fetchone()
                self.assertEqual(wl_ev["status"], "rejected_not_in_account_watchlist")

                # P0-05 + P1-05: b_hold auto_stopped on Day2 (2026-12-23) at open 8.80 even after D1 limit-down + empty 12-22 batch
                bh_ev = conn.execute("SELECT status, exec_date, fill_price FROM paper_order_event WHERE account_id='b_hold' AND code='601225'").fetchone()
                self.assertEqual(bh_ev["status"], "auto_stopped")
                self.assertEqual(bh_ev["exec_date"], "2026-12-23")
                self.assertAlmostEqual(float(bh_ev["fill_price"]), 8.8, places=2)

                # P0-05: b_sell kept pending on D1 limit-down and filled on D2 open 8.80
                bs_ev = conn.execute("SELECT status, exec_date, fill_price FROM paper_order_event WHERE account_id='b_sell' AND code='601225'").fetchone()
                self.assertEqual(bs_ev["status"], "filled")
                self.assertEqual(bs_ev["exec_date"], "2026-12-23")
                self.assertAlmostEqual(float(bs_ev["fill_price"]), 8.8, places=2)

                # P2-03: b_exp expired on Day 5 close (2026-12-28)
                be_batch = conn.execute("SELECT status, settled_date FROM paper_order_batch WHERE account_id='b_exp'").fetchone()
                self.assertEqual(be_batch["status"], "expired")
                self.assertEqual(be_batch["settled_date"], "2026-12-28")
                be_ev = conn.execute("SELECT status FROM paper_order_event WHERE account_id='b_exp'").fetchone()
                self.assertEqual(be_ev["status"], "expired")

                # P1-07: a_ok market_value on 2026-12-28 uses 600580 close=12.0 (12,000) + 600036 close=20.0 (44,000) = 56,000
                nav_28 = conn.execute("SELECT market_value FROM paper_daily_nav WHERE account_id='a_ok' AND trade_date='2026-12-28'").fetchone()
                self.assertAlmostEqual(float(nav_28["market_value"]), 56000.0, places=2)
            finally:
                conn.close()

            # P0-02: missing submitted_at MUST be rejected as rejected_after_cutoff under enforce_order_cutoff=True
            from astock.paper.engine import _load_market_snapshot, _open_market_readonly, _settle_account_day, init_paper_db

            ldb_miss = root / "miss_ledger.db"
            mc = init_paper_db(ldb_miss)
            try:
                for aid, trk in (("miss_a", "A_daily"), ("miss_b", "B_weekly")):
                    mc.execute(
                        "INSERT INTO paper_account (account_id, display_name, owner, track, initial_cash, start_date, enabled, cash, created_at, updated_at) "
                        "VALUES (?, ?, 'd', ?, 100000, '2026-12-21', 1, 100000, '2026-12-21', '2026-12-21')",
                        (aid, aid, trk),
                    )
                    mc.execute(
                        "INSERT INTO paper_order_batch (account_id, as_of, track, source_file, file_sha256, submitted_at, status, ingested_at) "
                        "VALUES (?, '2026-12-21', ?, 'm.json', 'sha_m', '', 'pending', '2026-12-22')",
                        (aid, trk),
                    )
                mc.commit()
                mconn = _open_market_readonly(mdb)
                try:
                    msnap = _load_market_snapshot(mconn, ["601225"], ["000300.SH"])
                finally:
                    mconn.close()
                rl = {"max_single_weight_pct": 40.0, "enforce_t_plus_1": True, "auto_stop_loss": True, "enforce_order_cutoff": True, "order_cutoff_time": "09:25"}
                fr = {"commission_rate": 0.00025, "min_commission": 5.0, "sell_stamp_duty_rate": 0.0005, "transfer_fee_rate": 0.00001}
                for aid, trk in (("miss_a", "A_daily"), ("miss_b", "B_weekly")):
                    _settle_account_day(mc, {"account_id": aid, "track": trk}, "2026-12-22", "2026-12-21", dates, msnap, fr, rl)
                    st = mc.execute("SELECT status FROM paper_order_batch WHERE account_id=?", (aid,)).fetchone()[0]
                    self.assertEqual(st, "rejected_after_cutoff")
            finally:
                mc.close()


if __name__ == "__main__":
    unittest.main()
