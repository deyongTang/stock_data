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
            # Structured subdirs: paper_trading/ and prompts/ (all 9 prompt files synced)
            self.assertTrue((gd_dir / "paper_trading" / "leaderboard.md").is_file())
            self.assertTrue((gd_dir / "paper_trading" / "leaderboard.csv").is_file())
            self.assertEqual(len(res["export"]["prompts_synced"]), 9)
            for fname in (
                "SKILL.md",
                "SKILL_ETF.md",
                "etf_allocation_prompt.md",
                "weekly_review_prompt.md",
                "PROMPT_模拟盘通用提示词.md",
                "PARTNER_GUIDE.md",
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


if __name__ == "__main__":
    unittest.main()
