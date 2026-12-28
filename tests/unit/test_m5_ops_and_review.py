from __future__ import annotations

import gzip
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astock.delivery.prod_delivery import (
    DeliveryError,
    check_key_expiry,
    send_alert_email,
)
from astock.paper.backup import backup_ledger_db
from astock.paper.engine import PaperError, SHANGHAI_TZ, init_paper_db, run_paper_trading
from astock.paper.reviewer import generate_review_report


def _set_mtime_sh(path: Path, dt_str: str) -> None:
    dt = datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=SHANGHAI_TZ)
    ts = dt.timestamp()
    os.utime(path, (ts, ts))


def _create_market_db(
    db_path: Path,
    stocks: list[tuple[str, str]],
    bars: list[tuple[str, str, float, float, float, float, float, float]],
    index_bars: list[tuple[str, str, float]] | None = None,
) -> Path:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE fuyao_stock_basic (code TEXT PRIMARY KEY, name TEXT NOT NULL);
        CREATE TABLE fuyao_daily_quote (
            code TEXT, trade_date TEXT, open REAL, close REAL, high REAL, low REAL,
            volume_shares REAL, amount_yuan REAL, change REAL, PRIMARY KEY(code, trade_date)
        );
        CREATE TABLE fuyao_index_quote (thscode TEXT, trade_date TEXT, close REAL, PRIMARY KEY(thscode, trade_date));
        """
    )
    for c, n in stocks:
        conn.execute("INSERT INTO fuyao_stock_basic VALUES (?, ?)", (c, n))
    for c, d, o, cl, h, l, v, chg in bars:
        conn.execute("INSERT INTO fuyao_daily_quote VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (c, d, o, cl, h, l, v, v * cl, chg))
    for ths, d, cl in index_bars or []:
        conn.execute("INSERT INTO fuyao_index_quote VALUES (?, ?, ?)", (ths, d, cl))
    conn.commit()
    conn.close()
    return db_path


def _write_cfg(base: Path, *, pool_codes: list[str], enforce_cutoff: bool = True, cutoff_time: str = "09:25", accounts: list[dict] | None = None) -> Path:
    cfg_dir = base / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    pool = cfg_dir / "watch_pool.json"
    pool.write_text(json.dumps({"codes": pool_codes}, ensure_ascii=False), encoding="utf-8")
    paper_cfg = cfg_dir / "paper_accounts.json"
    accts = accounts or [
        {"account_id": "a_daily", "display_name": "日线测试", "owner": "d", "track": "A_daily", "asset_type": "stock", "initial_cash": 200000.0, "start_date": "2026-12-14", "enabled": True},
        {"account_id": "b_weekly", "display_name": "周线测试", "owner": "d", "track": "B_weekly", "asset_type": "stock", "initial_cash": 200000.0, "start_date": "2026-12-14", "enabled": True},
    ]
    paper_cfg.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "pool_config": str(pool),
                "default_initial_cash": 200000.0,
                "fee_rules": {"commission_rate": 0.00025, "min_commission": 5.0, "sell_stamp_duty_rate": 0.0005, "transfer_fee_rate": 0.00001},
                "risk_limits": {
                    "max_single_weight_pct": 40.0,
                    "enforce_t_plus_1": True,
                    "auto_stop_loss": True,
                    "enforce_order_cutoff": enforce_cutoff,
                    "order_cutoff_time": cutoff_time,
                },
                "accounts": accts,
                "benchmarks": [
                    {"benchmark_id": "benchmark_equal", "display_name": "基准-等权", "type": "equal_weight_pool", "initial_cash": 200000.0},
                    {"benchmark_id": "benchmark_hs300", "display_name": "基准-沪深300", "type": "index", "thscode": "000300.SH", "initial_cash": 200000.0},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return paper_cfg


class _FakeSmtp:
    def __init__(self, host, port, use_ssl, *, fail_msg: str | None = None):
        self.fail_msg = fail_msg
        self.sent = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def starttls(self, context=None):
        pass

    def login(self, user, password):
        if self.fail_msg:
            raise RuntimeError(self.fail_msg)

    def send_message(self, msg):
        self.sent.append(msg)


class TestM5OpsAndReview(unittest.TestCase):
    def test_01_order_cutoff_gate_daily_weekly_and_ignore_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _write_cfg(root, pool_codes=["601225"], enforce_cutoff=True, cutoff_time="09:25")
            mdb = _create_market_db(
                root / "m.db",
                [("601225", "陕西煤业")],
                [
                    ("601225", "2026-12-14", 10.0, 10.0, 10.0, 10.0, 1e6, 0.0),
                    ("601225", "2026-12-15", 10.0, 10.5, 10.6, 9.9, 1e6, 0.5),
                    ("601225", "2026-12-16", 10.5, 10.8, 10.9, 10.4, 1e6, 0.3),
                    ("601225", "2026-12-17", 10.8, 11.0, 11.1, 10.7, 1e6, 0.2),
                ],
            )
            ldb = root / "ledger.db"
            out = root / "out"

            # a_daily: 09:24 (PASS) on 12-15; 09:26 (REJECTED) on 12-16; 15:35 (overridden via ignore_cutoff) on 12-17
            a_in = out / "accounts" / "a_daily" / "orders_inbox"
            a_in.mkdir(parents=True, exist_ok=True)
            f1 = a_in / "20261214.json"
            f1.write_text(json.dumps({"as_of": "2026-12-14", "model": "gpt-6", "prompt_version": "v1.0", "decisions": [{"code": "601225", "action": "买入建仓", "requested_shares": 100}]}), encoding="utf-8")
            _set_mtime_sh(f1, "2026-12-15 09:24:00")

            f2 = a_in / "20261215.json"
            f2.write_text(json.dumps({"as_of": "2026-12-15", "decisions": [{"code": "601225", "action": "逢高减仓", "requested_shares": 100}]}), encoding="utf-8")
            _set_mtime_sh(f2, "2026-12-16 09:26:00")

            # b_weekly: submitted 2026-12-15 15:35:00 -> skipped on 12-15, filled on 12-16!
            b_in = out / "accounts" / "b_weekly" / "orders_inbox"
            b_in.mkdir(parents=True, exist_ok=True)
            fb = b_in / "20261214.json"
            fb.write_text(json.dumps({"as_of": "2026-12-14", "track": "B_weekly", "decisions": [{"code": "601225", "action": "买入建仓", "requested_shares": 200}]}), encoding="utf-8")
            _set_mtime_sh(fb, "2026-12-15 15:35:00")

            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, as_of="2026-12-16")

            c = sqlite3.connect(ldb)
            c.row_factory = sqlite3.Row
            a_st = {r["as_of"]: r["status"] for r in c.execute("SELECT as_of, status FROM paper_order_batch WHERE account_id='a_daily'").fetchall()}
            self.assertEqual(a_st["2026-12-14"], "settled")
            self.assertEqual(a_st["2026-12-15"], "rejected_after_cutoff")
            pv = c.execute("SELECT prompt_version FROM paper_order_batch WHERE account_id='a_daily' AND as_of='2026-12-14'").fetchone()[0]
            self.assertEqual(pv, "v1.0")

            b_ev = c.execute("SELECT status, exec_date FROM paper_order_event WHERE account_id='b_weekly'").fetchone()
            self.assertEqual(b_ev["status"], "filled")
            self.assertEqual(b_ev["exec_date"], "2026-12-16")  # deferred past 12-15!
            c.close()

            # Test ignore_cutoff override on late A_daily order
            f3 = a_in / "20261216.json"
            f3.write_text(json.dumps({"as_of": "2026-12-16", "decisions": [{"code": "601225", "action": "清仓止损"}]}), encoding="utf-8")
            _set_mtime_sh(f3, "2026-12-17 15:35:00")
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, as_of="2026-12-17", ignore_cutoff=True)
            c = sqlite3.connect(ldb)
            self.assertEqual(c.execute("SELECT status FROM paper_order_batch WHERE account_id='a_daily' AND as_of='2026-12-16'").fetchone()[0], "settled")
            c.close()

    def test_02_review_engine_t5_attribution_friday_only_and_prompt_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _write_cfg(
                root,
                pool_codes=["601225", "688825", "002050", "600580"],
                enforce_cutoff=False,
                accounts=[{"account_id": "acct", "display_name": "测试复盘", "owner": "d", "track": "A_daily", "asset_type": "stock", "initial_cash": 200000.0, "start_date": "2026-12-07", "enabled": True}],
            )
            dates = [
                "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11",
                "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18",
            ]
            # 601225: stop-loss saved (sell 10 on 12-09 -> T+5=8.0, -20%)
            # 688825: stop-loss washed out (sell 10 on 12-09 -> T+5=12.0, +20%)
            # 002050: missed limit buy (limit 9.5 on 12-09, bar low 10.0 -> T+5=11.0, +15.79%)
            # 600580: no_action dodged drop (close 10.0 on 12-09 -> T+5=8.5, -15%)
            bars = []
            for d in dates:
                if d <= "2026-12-09":
                    bars.extend([
                        ("601225", d, 10.0, 10.0, 10.2, 9.8, 1e6, 0.0),
                        ("688825", d, 10.0, 10.0, 10.2, 9.8, 1e6, 0.0),
                        ("002050", d, 10.0, 10.0, 10.2, 9.9, 1e6, 0.0),
                        ("600580", d, 10.0, 10.0, 10.2, 9.8, 1e6, 0.0),
                    ])
                else:
                    bars.extend([
                        ("601225", d, 8.0, 8.0, 8.2, 7.9, 1e6, 0.0),
                        ("688825", d, 12.0, 12.0, 12.2, 11.8, 1e6, 0.0),
                        ("002050", d, 11.0, 11.0, 11.2, 10.8, 1e6, 0.0),
                        ("600580", d, 8.5, 8.5, 8.6, 8.4, 1e6, 0.0),
                    ])
            mdb = _create_market_db(
                root / "m.db",
                [("601225", "陕西煤业"), ("688825", "长鑫科技"), ("002050", "三花智控"), ("600580", "卧龙电驱")],
                bars,
                [("000300.SH", d, 4000.0) for d in dates],
            )
            ldb = root / "ledger.db"
            out = root / "out"
            gd = root / "gd"
            gd.mkdir()

            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, as_of="2026-12-08", init_only=True)
            c = sqlite3.connect(ldb)
            c.execute("INSERT INTO paper_position VALUES ('acct', '601225', '陕西煤业', 500, 500, 12.0, '2026-12-07', '2026-12-08')")
            c.execute("INSERT INTO paper_position VALUES ('acct', '688825', '长鑫科技', 500, 500, 8.0, '2026-12-07', '2026-12-08')")
            c.commit()
            c.close()

            inbox = out / "accounts" / "acct" / "orders_inbox"
            inbox.mkdir(parents=True, exist_ok=True)
            (inbox / "20261208.json").write_text(
                json.dumps({
                    "as_of": "2026-12-08",
                    "model": "gemini-2.5-pro",
                    "prompt_version": "SKILL-v2",
                    "decisions": [
                        {"code": "601225", "action": "清仓止损", "thesis": "跌破支撑"},
                        {"code": "688825", "action": "逢高减仓", "requested_shares": 500, "thesis": "兑现利润"},
                        {"code": "002050", "action": "买入建仓", "trigger_price_high": 9.5, "requested_shares": 100, "thesis": "低吸"},
                        {"code": "600580", "action": "观望不动", "thesis": "等待企稳"},
                    ],
                }),
                encoding="utf-8",
            )
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, as_of="2026-12-18")

            # Non-Friday skip check (2026-12-16 is Wednesday)
            skip_r = generate_review_report(
                config_path=cfg, ledger_db_path=ldb, market_db_path=mdb, out_dir=out,
                as_of="2026-12-16", friday_only=True,
            )
            self.assertEqual(skip_r["status"], "skipped_not_friday")

            # Friday full review (2026-12-18)
            rev = generate_review_report(
                config_path=cfg, ledger_db_path=ldb, market_db_path=mdb, out_dir=out,
                sync_dir=gd, as_of="2026-12-18", friday_only=True,
            )
            self.assertEqual(rev["status"], "ok")
            md = Path(rev["local_path"]).read_text(encoding="utf-8")
            self.assertTrue((gd / "paper_trading" / "reviews" / "weekly_review_latest.md").is_file())
            self.assertIn("止损/止盈有效 ✅", md)
            self.assertIn("疑似卖飞/被洗出 ⚠️", md)
            self.assertIn("挂价保守踏空 ⚠️", md)
            self.assertIn("不动躲跌 ✅", md)
            self.assertIn("gemini-2.5-pro", md)
            self.assertIn("SKILL-v2", md)
            self.assertIn("50.00%", md)  # 1 win / 2 closed = 50%

    def test_03_alert_email_key_expiry_and_dedup(self):
        self.assertEqual(check_key_expiry("2026-12-20", today=date(2026, 12, 10))["status"], "ok")
        self.assertEqual(check_key_expiry("2026-12-15", today=date(2026, 12, 10))["status"], "warning")
        self.assertEqual(check_key_expiry("2026-12-09", today=date(2026, 12, 10))["status"], "expired")

        with tempfile.TemporaryDirectory() as tmp:
            st_path = Path(tmp) / "state.json"
            smtp_cfg = {
                "smtp_host": "smtp.example.com",
                "smtp_port": 465,
                "smtp_use_ssl": True,
                "smtp_user": "bot@example.com",
                "smtp_password": "MY_SUPER_SECRET_PWD",
                "alert_to": ["admin@example.com"],
            }
            created = []

            def factory(h, p, s):
                fs = _FakeSmtp(h, p, s)
                created.append(fs)
                return fs

            r1 = send_alert_email("[告警] test", "body with MY_SUPER_SECRET_PWD", smtp_cfg, dedup_key="k1", state_path=st_path, smtp_factory=factory)
            self.assertEqual(r1["status"], "sent")
            self.assertNotIn("MY_SUPER_SECRET_PWD", str(created[0].sent[0]))
            self.assertIn("[REDACTED]", str(created[0].sent[0]))
            # Same-day dedup
            r2 = send_alert_email("[告警] test", "body", smtp_cfg, dedup_key="k1", state_path=st_path, smtp_factory=factory)
            self.assertEqual(r2["status"], "skipped_duplicate")

            # Secret redacted on SMTP failure
            def fail_factory(h, p, s):
                return _FakeSmtp(h, p, s, fail_msg="auth failed MY_SUPER_SECRET_PWD")

            with self.assertRaises(DeliveryError) as ctx:
                send_alert_email("[告警] test", "body", smtp_cfg, state_path=st_path, smtp_factory=fail_factory)
            self.assertNotIn("MY_SUPER_SECRET_PWD", str(ctx.exception))

    def test_04_ledger_hot_backup_rotation_and_shared_dir_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ldb = root / "paper_ledger.db"
            c = init_paper_db(ldb)
            c.execute("INSERT INTO paper_account (account_id, display_name, owner, track, initial_cash, start_date, enabled, cash, created_at, updated_at) VALUES ('a1','A','d','A_daily',200000,'2026-12-25',1,200000,'2026-12-25','2026-12-25')")
            c.commit()
            c.close()

            gd = root / "shared_drive"
            gd.mkdir()
            # MUST reject backup dir inside shared Google Drive dir!
            with self.assertRaises(PaperError):
                backup_ledger_db(ldb, backup_dir=gd / "backups", sync_dir=gd)

            bk_dir = root / "private_backups"
            for d in ("2026-12-01", "2026-12-02", "2026-12-03"):
                backup_ledger_db(ldb, backup_dir=bk_dir, keep_days=2, sync_dir=gd, target_date=d)

            left = sorted(p.name for p in bk_dir.glob("paper_ledger_*.db.gz"))
            self.assertEqual(left, ["paper_ledger_20261202.db.gz", "paper_ledger_20261203.db.gz"])

            # Verify backup decompresses into a valid SQLite DB with intact data
            restored = root / "restored.db"
            restored.write_bytes(gzip.decompress((bk_dir / "paper_ledger_20261203.db.gz").read_bytes()))
            rc = sqlite3.connect(restored)
            self.assertEqual(rc.execute("SELECT account_id FROM paper_account").fetchone()[0], "a1")
            rc.close()

    def test_05_review_point_in_time_and_immature_t5(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _write_cfg(
                root / "cfg",
                pool_codes=["601225", "688825", "002050", "600580"],
                enforce_cutoff=False,
                accounts=[{"account_id": "acct", "display_name": "测试复盘", "owner": "d", "track": "A_daily", "asset_type": "stock", "initial_cash": 200000.0, "start_date": "2026-12-07", "enabled": True}],
            )
            dates = [
                "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11",
                "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18",
            ]
            bars = []
            for d in dates:
                if d <= "2026-12-09":
                    bars.extend([
                        ("601225", d, 10.0, 10.0, 10.2, 9.8, 1e6, 0.0),
                        ("688825", d, 10.0, 10.0, 10.2, 9.8, 1e6, 0.0),
                        ("002050", d, 10.0, 10.0, 10.2, 9.9, 1e6, 0.0),
                        ("600580", d, 10.0, 10.0, 10.2, 9.8, 1e6, 0.0),
                    ])
                elif d <= "2026-12-11":
                    # Still < T+5 from 12-09
                    bars.extend([
                        ("601225", d, 11.0, 11.0, 11.2, 10.8, 1e6, 0.0),
                        ("688825", d, 9.0, 9.0, 9.2, 8.8, 1e6, 0.0),
                        ("002050", d, 10.5, 10.5, 10.6, 10.4, 1e6, 0.0),
                        ("600580", d, 9.0, 9.0, 9.2, 8.8, 1e6, 0.0),
                    ])
                else:
                    # Future prices after 2026-12-11 (must NOT leak into 2026-12-11 review!)
                    bars.extend([
                        ("601225", d, 99.0, 99.0, 100.0, 98.0, 1e6, 0.0),
                        ("688825", d, 1.0, 1.0, 1.1, 0.9, 1e6, 0.0),
                        ("002050", d, 50.0, 50.0, 51.0, 49.0, 1e6, 0.0),
                        ("600580", d, 2.0, 2.0, 2.1, 1.9, 1e6, 0.0),
                    ])
            mdb = _create_market_db(
                root / "m.db",
                [("601225", "陕西煤业"), ("688825", "长鑫科技"), ("002050", "三花智控"), ("600580", "卧龙电驱")],
                bars,
                [("000300.SH", d, 4000.0) for d in dates],
            )
            ldb = root / "ledger.db"
            out = root / "out"
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, as_of="2026-12-08", init_only=True)
            c = sqlite3.connect(ldb)
            c.execute("INSERT INTO paper_position VALUES ('acct', '601225', '陕西煤业', 500, 500, 10.0, '2026-12-07', '2026-12-08')")
            c.commit()
            c.close()

            inbox = out / "accounts" / "acct" / "orders_inbox"
            inbox.mkdir(parents=True, exist_ok=True)
            (inbox / "20261208.json").write_text(
                json.dumps({
                    "as_of": "2026-12-08",
                    "model": "gemini-2.5-pro",
                    "prompt_version": "SKILL-v2",
                    "decisions": [
                        {"code": "601225", "action": "持有不动", "thesis": "继续持有"},
                        {"code": "600580", "action": "观望不动", "thesis": "空仓观望"},
                    ],
                }),
                encoding="utf-8",
            )
            # Also seed an expired weekly buy event + a future trade on 2026-12-15 that must NOT appear on 2026-12-11
            (inbox / "20261214.json").write_text(
                json.dumps({
                    "as_of": "2026-12-14",
                    "model": "future-model",
                    "prompt_version": "FUTURE-v9",
                    "decisions": [
                        {"code": "688825", "action": "买入建仓", "requested_shares": 200, "thesis": "未来成交"},
                    ],
                }),
                encoding="utf-8",
            )
            run_paper_trading(config_path=cfg, market_db_path=mdb, ledger_db_path=ldb, out_dir=out, as_of="2026-12-18")

            c2 = sqlite3.connect(ldb)
            c2.execute(
                "INSERT INTO paper_order_batch (account_id, as_of, track, source_file, file_sha256, submitted_at, status, model, prompt_version, ingested_at, settled_date) "
                "VALUES ('acct', '2026-12-07', 'B_weekly', 'w.json', 'sha_w', '2026-12-07 21:00:00', 'expired', 'gemini-2.5-pro', 'SKILL-v2', '2026-12-09', '2026-12-09')"
            )
            bid = c2.execute("SELECT last_insert_rowid()").fetchone()[0]
            c2.execute(
                "INSERT INTO paper_order_event (batch_id, account_id, as_of, exec_date, code, name, action, trigger_price_high, status, thesis, created_at) "
                "VALUES (?, 'acct', '2026-12-07', '2026-12-09', '002050', '三花智控', '买入建仓', 9.5, 'expired', '周频过期踏空', '2026-12-09 19:00:00')",
                (bid,),
            )
            c2.commit()
            c2.close()

            # 1) Historical cutoff on Friday 2026-12-11 (T+2 only, immature T+5!)
            rev_early = generate_review_report(
                config_path=cfg, ledger_db_path=ldb, market_db_path=mdb, out_dir=out,
                as_of="2026-12-11", friday_only=True,
            )
            self.assertEqual(rev_early["status"], "ok")
            md_early = Path(rev_early["local_path"]).read_text(encoding="utf-8")
            self.assertIn("窗口超额(沪深300)", md_early)
            self.assertIn("观察中（未满T+5）", md_early)
            self.assertNotIn("FUTURE-v9", md_early)
            self.assertNotIn("future-model", md_early)
            self.assertNotIn("99.0", md_early)

            # 2) Full Friday 2026-12-18 review: T+5 matured -> distinguish 持有不动 vs 观望不动 & include expired buy
            rev_full = generate_review_report(
                config_path=cfg, ledger_db_path=ldb, market_db_path=mdb, out_dir=out,
                as_of="2026-12-18", friday_only=True,
            )
            self.assertEqual(rev_full["status"], "ok")
            md_full = Path(rev_full["local_path"]).read_text(encoding="utf-8")
            self.assertIn("持有盈利 ✅", md_full)
            self.assertIn("不动躲跌 ✅", md_full)
            self.assertIn("002050", md_full)
            self.assertIn("挂价保守踏空 ⚠️", md_full)
            self.assertIn("FUTURE-v9", md_full)


if __name__ == "__main__":
    unittest.main()
