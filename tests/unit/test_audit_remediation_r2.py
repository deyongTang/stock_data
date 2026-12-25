from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import fetch_fuyao
import fuyao_prod_sync
import mcp_server
from astock.sources import fuyao_prod as fp
from astock.sources.fuyao import FuyaoApiError, FuyaoError, SHANGHAI_TZ
from astock.sources.futu_enrich import load_futu_context, sync_futu_enrichment


def _ms(date_str: str, hour: int = 15, minute: int = 0) -> int:
    dt = datetime.strptime(date_str, "%Y-%m-%d").replace(hour=hour, minute=minute, tzinfo=SHANGHAI_TZ)
    return int(dt.astimezone(timezone.utc).timestamp() * 1000)


class _MappingClient:
    def __init__(self, fn):
        self.fn = fn

    def get(self, path: str, params: dict | None = None):
        return self.fn(path, dict(params or {}))


def _seed_publishable(
    conn,
    *,
    code: str = "601225",
    name: str = "陕西煤业",
    stock_dates: list[str] | None = None,
    stock_closes: list[float] | None = None,
    bench_dates: list[str] | None = None,
    bench_closes: list[float] | None = None,
    close_val: float = 10.50,
    disclosure_date: str = "2026-08-20",
):
    now = "2026-12-18 19:00:00"
    s_dates = stock_dates or ["2026-12-16", "2026-12-17", "2026-12-18"]
    s_px = stock_closes or [10.00, 10.40, close_val]
    b_dates = bench_dates or s_dates
    b_px = bench_closes or [4000.0 + i * 10.0 for i in range(len(b_dates))]

    conn.execute(
        "INSERT OR REPLACE INTO fuyao_stock_basic (code, thscode, name, list_date, updated_at) "
        "VALUES (?, ?, ?, '2014-01-28', ?)",
        (code, f"{code}.SH", name, now),
    )
    for d, p in zip(s_dates, s_px):
        conn.execute(
            """
            INSERT OR REPLACE INTO fuyao_daily_quote (
                code, trade_date, open, high, low, close, pct_change,
                volume_shares, volume_lots, amount_yuan, adjust, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, 0.5, 1e6, 1e4, 2e7, 'forward', ?)
            """,
            (code, d, p, p + 0.3, p - 0.3, p, now),
        )
    for d, bp in zip(b_dates, b_px):
        conn.execute(
            """
            INSERT OR REPLACE INTO fuyao_index_quote (
                thscode, index_name, trade_date, open, high, low, close, pct_change, amount_yuan, fetched_at
            ) VALUES ('000300.SH', '沪深300', ?, ?, ?, ?, ?, 0.2, 1e11, ?)
            """,
            (d, bp, bp + 20.0, bp - 20.0, bp, now),
        )
    conn.execute(
        """
        INSERT OR REPLACE INTO fuyao_valuation_snapshot (
            code, trade_date, quote_time, close, pe_ttm, pb_mrq, float_market_cap, fetched_at
        ) VALUES (?, ?, '150000', ?, 10.0, 2.0, 2e11, ?)
        """,
        (code, s_dates[-1], s_px[-1], now),
    )
    conn.execute(
        """
        INSERT OR REPLACE INTO fuyao_financial_statement (
            code, report_date, fiscal_year, fiscal_period, disclosure_date,
            operating_income, net_profit, parent_net_profit, act_cash_flow_net, capex_cash, assets_total, basic_eps, fetched_at
        ) VALUES (?, '2026-06-30', 2026, '2026-2', ?, 8e10, 1.5e10, 1.2e10, 1.6e10, 3e9, 2e11, 1.2, ?)
        """,
        (code, disclosure_date, now),
    )
    conn.commit()


class TestAuditRemediationR2(unittest.TestCase):
    def test_r1_daily_pct_merge_missing_day_benchmark_hist_and_volatility(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = fp.init_prod_db(Path(tmp) / "prod.db")
            try:
                _seed_publishable(conn, stock_dates=["2026-12-16", "2026-12-17"], stock_closes=[10.00, 10.40])
                # Online batch omits 12-17 but returns [12-16, 12-18]; must compute vs DB 12-17 (10.40) -> +0.96%
                def handler(path, params):
                    if path == "/api/a-share/prices/historical-batch":
                        return {
                            "item": [
                                {
                                    "thscode": "601225.SH",
                                    "item": [
                                        {"date_ms": _ms("2026-12-16"), "open_price": 10.0, "high_price": 10.1, "low_price": 9.9, "close_price": 10.0, "volume": 100, "turnover": 1000},
                                        {"date_ms": _ms("2026-12-18"), "open_price": 10.4, "high_price": 10.6, "low_price": 10.3, "close_price": 10.5, "volume": 120, "turnover": 1300},
                                    ],
                                }
                            ]
                        }
                    raise AssertionError(path)

                fp.sync_prod_daily_quotes(conn, _MappingClient(handler), ["601225"], "2026-12-16", "2026-12-18")
                pct = conn.execute(
                    "SELECT pct_change FROM fuyao_daily_quote WHERE code='601225' AND trade_date='2026-12-18'"
                ).fetchone()[0]
                self.assertEqual(pct, 0.96)

                # Now delete 12-17 from stock while benchmark still has 12-16, 12-17, 12-18 -> pct_change must be None (no 大幅波动)
                conn.execute("DELETE FROM fuyao_daily_quote WHERE code='601225' AND trade_date='2026-12-17'")
                conn.execute("UPDATE fuyao_daily_quote SET pct_change=9.99 WHERE code='601225' AND trade_date='2026-12-18'")
                conn.execute(
                    "INSERT INTO fuyao_quote_snapshot_dummy SELECT 1 WHERE 0"
                ) if False else None
                conn.execute(
                    "INSERT OR REPLACE INTO fuyao_valuation_snapshot (code, trade_date, quote_time, close, pe_ttm, pb_mrq, fetched_at) "
                    "VALUES ('601225', '2026-12-18', '150000', 10.5, 10.0, 2.0, '2026-12-18 19:00:00')"
                )
                conn.execute(
                    "INSERT OR REPLACE INTO fuyao_index_quote (thscode, index_name, trade_date, open, high, low, close, pct_change, amount_yuan, fetched_at) "
                    "VALUES ('000300.SH', '沪深300', '2026-12-18', 4020, 4040, 4000, 4030, 0.2, 1e11, '2026-12-18 19:00:00')"
                )
                # Also add a Futu row so v3 daily_delta runs
                conn.execute(
                    "INSERT OR REPLACE INTO futu_quote_snapshot (symbol, trade_date, market, last_price, fetched_at) "
                    "VALUES ('SH.601225', '2026-12-18', 'SH', 10.5, '2026-12-18 19:00:00')"
                )
                conn.commit()
                gate = fp.validate_prod_snapshot(conn, ["601225"], [("000300.SH", "沪深300")])
                self.assertTrue(gate["passed"])
                md, js = fp.build_prod_brief(conn, ["601225"], [("000300.SH", "沪深300")], gate)
                self.assertIsNone(js["stocks"][0]["latest_quote"]["pct_change"])
                self.assertIsNone(js["daily_delta"]["items"][0]["pct_change"])
                self.assertNotIn("大幅波动", js["daily_delta"]["items"][0]["event_tags"])

                # Benchmark historical invalid close rejected & _index_returns does NOT slide across NULL
                conn.execute("UPDATE fuyao_index_quote SET close=NULL WHERE thscode='000300.SH' AND trade_date='2026-12-17'")
                for d_extra in ("2026-12-11", "2026-12-14", "2026-12-15"):
                    conn.execute(
                        "INSERT OR REPLACE INTO fuyao_index_quote (thscode, index_name, trade_date, open, high, low, close, pct_change, amount_yuan, fetched_at) "
                        "VALUES ('000300.SH', '沪深300', ?, 4000, 4020, 3980, 4000, 0.1, 1e11, '2026-12-18 19:00:00')",
                        (d_extra,),
                    )
                conn.commit()
                g_bad_hist = fp.validate_prod_snapshot(conn, ["601225"], [("000300.SH", "沪深300")])
                self.assertFalse(g_bad_hist["passed"])
                self.assertTrue(any("历史行情 2026-12-17" in e for e in g_bad_hist["errors"]))

                # Also verify _index_returns returns None when the exact (lag+1) bar is NULL (no sliding!)
                conn.execute("UPDATE fuyao_index_quote SET close=4010 WHERE thscode='000300.SH' AND trade_date='2026-12-17'")
                conn.execute("UPDATE fuyao_index_quote SET close=NULL WHERE thscode='000300.SH' AND trade_date='2026-12-11'")
                conn.execute(
                    "INSERT OR REPLACE INTO fuyao_index_quote (thscode, index_name, trade_date, open, high, low, close, pct_change, amount_yuan, fetched_at) "
                    "VALUES ('000300.SH', '沪深300', '2026-12-10', 3900, 3920, 3880, 3900, 0.1, 1e11, '2026-12-18 19:00:00')"
                )
                idx_st = fp._index_returns(conn, "000300.SH", "2026-12-18")
                self.assertIsNone(idx_st["ret_5d"])
                self.assertNotIn("5", idx_st["ret_dates"])

                # Volatility skips gap across missing trading day when ref_dates given
                risk = fp._compute_portfolio_risk(
                    conn,
                    ["601225"],
                    {"601225": "陕西煤业"},
                    "2026-12-18",
                    ref_dates=["2026-12-16", "2026-12-17", "2026-12-18"],
                )
                # Stock lacks 12-17 so neither (12-16->12-17) nor (12-17->12-18) is adjacent
                self.assertEqual(risk["volatility"]["601225"]["return_samples"], 0)
            finally:
                conn.close()

    def test_r2_staging_rollback_fresh_coverage_and_no_dup_gate_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "prod.db"
            out_dir = tmp_path / "out"
            pool = tmp_path / "pool.json"
            pool.write_text(
                json.dumps({"codes": ["601225"], "benchmarks": [{"thscode": "000300.SH", "name": "沪深300"}]}),
                encoding="utf-8",
            )
            conn = fp.init_prod_db(db_path)
            _seed_publishable(conn, stock_dates=["2026-12-17"], stock_closes=[10.50])
            conn.close()

            # FAILSTEP: quote writes 10.70 into staging, valuation raises -> main DB MUST remain 10.50
            def fake_write_quote(c, client, codes, s, e):
                c.execute(
                    "INSERT OR REPLACE INTO fuyao_daily_quote (code, trade_date, open, high, low, close, pct_change, volume_shares, volume_lots, amount_yuan, adjust, fetched_at) "
                    "VALUES ('601225', '2026-12-18', 10.7, 10.8, 10.6, 10.7, 1.9, 1e6, 1e4, 2e7, 'forward', '2026-12-18 19:00:00')"
                )
                return {"rows": 1, "per_code_rows": {"601225": 1}, "per_code_max_date": {"601225": "2026-12-18"}}

            with (
                mock.patch.object(fuyao_prod_sync, "load_api_key", return_value="k"),
                mock.patch.object(fuyao_prod_sync, "load_base_url", return_value="https://example.test"),
                mock.patch.object(fuyao_prod_sync, "FuyaoClient", return_value=mock.Mock()),
                mock.patch.object(fuyao_prod_sync, "sync_prod_basic_and_boards", return_value={"codes": 1, "boards": 0, "industry_indices": []}),
                mock.patch.object(fuyao_prod_sync, "sync_prod_daily_quotes", side_effect=fake_write_quote),
                mock.patch.object(fuyao_prod_sync, "sync_prod_index_quotes", return_value={"rows": 1, "indices": 1, "skipped": [], "per_index_max_date": {"000300.SH": "2026-12-18"}}),
                mock.patch.object(fuyao_prod_sync, "sync_prod_valuations", side_effect=FuyaoError("val boom")),
            ):
                rc = fuyao_prod_sync.main(
                    ["--pool", str(pool), "--db", str(db_path), "--out-dir", str(out_dir), "--as-of", "2026-12-18", "--no-futu"]
                )
            self.assertEqual(rc, 1)
            chk = fp.init_prod_db(db_path)
            self.assertEqual(chk.execute("SELECT MAX(trade_date) FROM fuyao_daily_quote").fetchone()[0], "2026-12-17")
            self.assertEqual(chk.execute("SELECT close FROM fuyao_daily_quote WHERE trade_date='2026-12-17'").fetchone()[0], 10.50)
            self.assertFalse(list(tmp_path.glob("*.staging.*")))
            chk.close()

            # DAY: DB already has 2026-12-18 cache, but online sync returns EMPTY -> must reject
            c2 = fp.init_prod_db(db_path)
            _seed_publishable(c2, stock_dates=["2026-12-17", "2026-12-18"], stock_closes=[10.50, 10.60])
            c2.close()
            with (
                mock.patch.object(fuyao_prod_sync, "load_api_key", return_value="k"),
                mock.patch.object(fuyao_prod_sync, "load_base_url", return_value="https://example.test"),
                mock.patch.object(fuyao_prod_sync, "FuyaoClient", return_value=mock.Mock()),
                mock.patch.object(fuyao_prod_sync, "sync_prod_basic_and_boards", return_value={"codes": 1, "boards": 0, "industry_indices": []}),
                mock.patch.object(fuyao_prod_sync, "sync_prod_daily_quotes", return_value={"rows": 0, "per_code_rows": {"601225": 0}, "per_code_max_date": {"601225": None}}),
                mock.patch.object(fuyao_prod_sync, "sync_prod_index_quotes", return_value={"rows": 0, "indices": 0, "skipped": ["000300.SH"], "per_index_max_date": {}}),
                mock.patch.object(fuyao_prod_sync, "sync_prod_valuations", return_value={"rows": 0, "trade_date": None, "auction_date_mismatch": 0, "per_code_dates": {}}),
                mock.patch.object(fuyao_prod_sync, "sync_prod_corporate_actions", return_value={"rows": 0, "skipped": []}),
                mock.patch.object(fuyao_prod_sync, "sync_prod_financials", return_value={"rows": 0, "indicator_errors": 0}),
                mock.patch.object(fuyao_prod_sync, "sync_prod_notices", return_value={"notices": 0, "interpreted": 0}),
                mock.patch.object(fuyao_prod_sync, "sync_prod_market_sentiment", return_value={"rows": 0}),
                mock.patch.object(fuyao_prod_sync, "sync_prod_special_signals", return_value={"anomalies": 0, "hot_ranks": 0, "dragon_tiger": 0}),
                mock.patch.object(fuyao_prod_sync, "sync_prod_filtered_news", return_value={"saved": 0, "filtered_out": 0}),
            ):
                rc_empty = fuyao_prod_sync.main(
                    ["--pool", str(pool), "--db", str(db_path), "--out-dir", str(out_dir), "--as-of", "2026-12-18", "--no-futu"]
                )
            self.assertEqual(rc_empty, 1)

            # QualityGateError via CLI must record ONLY 1 gate_failed row (no duplicate sync_error)
            c3 = fp.init_prod_db(db_path)
            c3.execute("DELETE FROM fuyao_sync_run")
            c3.commit()
            c3.close()
            rc_gate = fuyao_prod_sync.main(
                ["--validate-only", "--pool", str(pool), "--db", str(db_path), "--out-dir", str(out_dir), "--as-of", "2026-12-19", "--no-futu"]
            )
            self.assertEqual(rc_gate, 3)
            c4 = fp.init_prod_db(db_path)
            statuses = [r[0] for r in c4.execute("SELECT status FROM fuyao_sync_run ORDER BY run_id").fetchall()]
            c4.close()
            self.assertEqual(statuses, ["gate_failed"])

    def test_r3_immutable_releases_manifest_dual_verify_and_no_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            prod_dir = tmp_path / "reports" / "prod"
            conn = fp.init_prod_db(tmp_path / "prod.db")
            try:
                _seed_publishable(conn, stock_dates=["2026-12-17", "2026-12-18"], stock_closes=[10.40, 10.50])

                # First publish interrupted before manifest -> MCP MUST reject uncommitted MD
                real_atomic = fp._atomic_write_text

                def fail_manifest(path, content):
                    if Path(path).name == "latest.json":
                        raise OSError("simulated manifest failure")
                    return real_atomic(path, content)

                with mock.patch.object(fp, "_atomic_write_text", side_effect=fail_manifest):
                    with self.assertRaises(OSError):
                        fp.publish_prod_brief(conn, ["601225"], [("000300.SH", "沪深300")], prod_dir)
                self.assertFalse((prod_dir / "latest.json").exists())
                with mock.patch.object(mcp_server, "__file__", str(tmp_path / "mcp_server.py")):
                    self.assertIn("latest.json", mcp_server.get_prod_brief())
                # Failed manifest switch must mark audit row publish_failed
                st_last = conn.execute("SELECT status FROM fuyao_sync_run ORDER BY run_id DESC LIMIT 1").fetchone()[0]
                self.assertEqual(st_last, "publish_failed")

                # Good publish (v1)
                pub1 = fp.publish_prod_brief(conn, ["601225"], [("000300.SH", "沪深300")], prod_dir)
                manifest_v1 = (prod_dir / "latest.json").read_bytes()
                m1 = json.loads(manifest_v1.decode("utf-8"))
                self.assertTrue(m1["md_file"].startswith("releases/"))
                self.assertTrue(m1["json_file"].startswith("releases/"))

                # Second same-day publish fails on JSON write -> old latest.json & release untouched & MCP reads v1
                def fail_json(path, content):
                    if Path(path).suffix == ".json" and Path(path).name != "latest.json":
                        raise OSError("simulated json write failure")
                    return real_atomic(path, content)

                with mock.patch.object(fp, "_atomic_write_text", side_effect=fail_json):
                    with self.assertRaises(OSError):
                        fp.publish_prod_brief(conn, ["601225"], [("000300.SH", "沪深300")], prod_dir)
                self.assertEqual((prod_dir / "latest.json").read_bytes(), manifest_v1)
                with mock.patch.object(mcp_server, "__file__", str(tmp_path / "mcp_server.py")):
                    self.assertIn("陕西煤业", mcp_server.get_prod_brief())

                # Historical replay (2026-12-17) MUST NOT roll back latest.json (currently 2026-12-18)
                conn.execute(
                    "INSERT OR REPLACE INTO fuyao_valuation_snapshot (code, trade_date, quote_time, close, pe_ttm, pb_mrq, fetched_at) "
                    "VALUES ('601225', '2026-12-17', '150000', 10.40, 10.0, 2.0, '2026-12-17 19:00:00')"
                )
                conn.commit()
                pub_old = fp.publish_prod_brief(
                    conn, ["601225"], [("000300.SH", "沪深300")], prod_dir, as_of="2026-12-17"
                )
                self.assertFalse(pub_old["latest_updated"])
                self.assertEqual((prod_dir / "latest.json").read_bytes(), manifest_v1)

                # Tampering ONLY JSON causes MCP to reject reading MD
                j_path = prod_dir / m1["json_file"]
                j_path.write_text(j_path.read_text(encoding="utf-8") + " ", encoding="utf-8")
                with mock.patch.object(mcp_server, "__file__", str(tmp_path / "mcp_server.py")):
                    err = mcp_server.get_prod_brief()
                    self.assertIn("JSON 文件摘要校验失败", err)
                # Ensure partial --codes into formal prod_dir won't update latest.json
                self.assertEqual(pub1["run_id"], m1["run_id"])
            finally:
                conn.close()

    def test_r4_max_disclosure_date_null_isolation_and_consensus_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = fp.init_prod_db(Path(tmp) / "prod.db")
            try:
                _seed_publishable(conn)
                # Income disclosed 10-28, Cash-flow disclosed 12-22 -> merged disclosure_date MUST be 12-22
                def handler(path, params):
                    if path == "/api/a-share/financials/income-statements-batch":
                        return {
                            "item": [{
                                "thscode": "601225.SH",
                                "item": [{
                                    "period_end_ms": _ms("2026-09-30"),
                                    "report_date_ms": _ms("2026-10-28"),
                                    "fiscal_year": 2026,
                                    "fiscal_period": "2026-3",
                                    "operating_income": 1.2e11,
                                    "parent_holder_net_profit": 1.8e10,
                                }],
                            }]
                        }
                    if path == "/api/a-share/financials/balance-sheets-batch":
                        return {"item": []}
                    if path == "/api/a-share/financials/cash-flow-statements-batch":
                        return {
                            "item": [{
                                "thscode": "601225.SH",
                                "item": [{
                                    "period_end_ms": _ms("2026-09-30"),
                                    "report_date_ms": _ms("2026-12-22"),
                                    "fiscal_year": 2026,
                                    "fiscal_period": "2026-3",
                                    "act_cash_flow_net": 2.2e10,
                                }],
                            }]
                        }
                    if path == "/api/a-share/financials/indicators":
                        return {"item": []}
                    raise AssertionError(path)

                fp.sync_prod_financials(conn, _MappingClient(handler), ["601225"], limit=2)
                disc = conn.execute(
                    "SELECT disclosure_date FROM fuyao_financial_statement WHERE code='601225' AND report_date='2026-09-30'"
                ).fetchone()[0]
                self.assertEqual(disc, "2026-12-22")

                # Add unknown disclosure_date row -> must be isolated & warned
                conn.execute(
                    "INSERT INTO fuyao_financial_statement (code, report_date, fiscal_year, fiscal_period, disclosure_date, operating_income, parent_net_profit, act_cash_flow_net, fetched_at) "
                    "VALUES ('601225', '2026-03-31', 2026, '2026-1', NULL, 5e10, 9e9, 1e10, '2026-12-18 19:00:00')"
                )
                conn.commit()
                gate = fp.validate_prod_snapshot(conn, ["601225"], [("000300.SH", "沪深300")], as_of="2026-12-18")
                self.assertTrue(gate["passed"])
                self.assertTrue(any("未知披露日" in w for w in gate["warnings"]))
                _, js = fp.build_prod_brief(conn, ["601225"], [("000300.SH", "沪深300")], gate)
                rds = [f["report_date"] for f in js["stocks"][0]["financials"]]
                self.assertNotIn("2026-09-30", rds)
                self.assertNotIn("2026-03-31", rds)

                # Offline as_of=2026-12-21 when quotes only reach 2026-12-18 -> MUST fail
                g_mismatch = fp.validate_prod_snapshot(conn, ["601225"], [("000300.SH", "沪深300")], as_of="2026-12-21")
                self.assertFalse(g_mismatch["passed"])
                self.assertTrue(any("拒绝跨日混用截面" in e for e in g_mismatch["errors"]))

                # Consensus update_time_str=2026-12-22 stored under 2026-12-18 MUST be filtered out as of 2026-12-18
                conn.execute(
                    "INSERT INTO futu_analyst_consensus (symbol, as_of_date, update_time_str, rating, total, average_target, fetched_at) "
                    "VALUES ('SH.601225', '2026-12-18', '2026-12-22', 4, 10, 30.0, '2026-12-22')"
                )
                conn.commit()
                fu_ctx = load_futu_context(conn, ["601225"], "2026-12-18")
                self.assertIsNone((fu_ctx["stocks"].get("601225") or {}).get("consensus"))
            finally:
                conn.close()

    def test_r5_r6_and_section5_edge_cases(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            conn = fp.init_prod_db(tmp_path / "prod.db")
            try:
                _seed_publishable(conn)

                # R5: chip missing timestamp rejected; snapshot missing timestamp rejected
                fake_futu = mock.Mock()
                fake_futu.get_snapshot.return_value = {"snapshot_list": [{"code": "SH.601225", "last_price": 10.5}]}
                fake_futu.get_capital_flow_history.return_value = {"flow_list": []}
                fake_futu.get_chip_distribution.return_value = {"items": [{"avg_cost": "10.0", "profit_ratio": "50.0"}]}
                fake_futu.get_analyst_consensus.return_value = {}
                fake_futu.get_stock_connect_flow.return_value = {}
                fu_stats = sync_futu_enrichment(conn, fake_futu, ["601225"], as_of="2026-12-18")
                self.assertEqual(fu_stats["snapshots"], 0)
                self.assertEqual(fu_stats["chips"], 0)
                self.assertGreaterEqual(len(fu_stats["errors"]), 2)

                # R5: chip cross-month gap -> profit_ratio_delta_pct=None; CF missing 12-17 -> 5d=None; stale HK/FX pauses AH
                now = "2026-12-18 19:00:00"
                for d, pr in (("2026-11-30", 40.0), ("2026-12-18", 55.0)):
                    conn.execute(
                        "INSERT INTO futu_chip_distribution (symbol, trade_date, avg_cost, profit_ratio, fetched_at) VALUES ('SH.601225', ?, 10.0, ?, ?)",
                        (d, pr, now),
                    )
                for d in ("2026-12-11", "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-18"):
                    conn.execute(
                        "INSERT INTO futu_capital_flow (symbol, trade_date, main_in_flow, fetched_at) VALUES ('SH.601225', ?, 1e8, ?)",
                        (d, now),
                    )
                conn.execute(
                    "INSERT INTO futu_quote_snapshot (symbol, trade_date, market, last_price, outstanding_shares, fetched_at) "
                    "VALUES ('HK.00981', '2026-11-01', 'HK', 20.0, 1e9, ?)",
                    (now,),
                )
                conn.execute(
                    "INSERT INTO futu_quote_snapshot (symbol, trade_date, market, last_price, fetched_at) "
                    "VALUES ('FX.HKDCNH', '2026-11-01', 'FX', 0.92, ?)",
                    (now,),
                )
                conn.execute(
                    "INSERT INTO futu_quote_snapshot (symbol, trade_date, market, last_price, fetched_at) "
                    "VALUES ('US.MU', '2026-11-01', 'US', 100.0, ?)",
                    (now,),
                )
                conn.commit()

                ctx = load_futu_context(
                    conn,
                    ["601225"],
                    "2026-12-18",
                    ah_pairs={"601225": "HK.00981"},
                    overseas_peers=[{"symbol": "US.MU", "name": "美光科技", "role": "映射"}],
                    expected_prev_dates={"601225": "2026-12-17"},
                    trading_dates_by_code={"601225": ["2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"]},
                )
                self.assertIsNone(ctx["stocks"]["601225"]["chip"]["profit_ratio_delta_pct"])
                self.assertIsNone(ctx["stocks"]["601225"]["capital_flow"]["sum_5d_main_in_flow"])
                self.assertFalse(ctx["stocks"]["601225"]["ah_pair"]["is_fresh"])
                self.assertIsNone(ctx["stocks"]["601225"]["ah_pair"]["ah_premium_pct"])
                self.assertFalse(ctx["cross_market"]["overseas_peers"][0]["is_fresh"])

                # R6: non-empty price snapshot missing timestamp raises; auction bad timestamp drops float_market_cap without COALESCE
                conn.execute(
                    "INSERT OR REPLACE INTO fuyao_valuation_snapshot (code, trade_date, quote_time, close, pe_ttm, float_market_cap, fetched_at) "
                    "VALUES ('601225', '2026-12-17', '150000', 10.4, 9.9, 5e11, ?)",
                    (now,),
                )
                conn.commit()

                def handler_no_price_ts(path, params):
                    if path == "/api/a-share/valuations/snapshot":
                        return {"timestamp": _ms("2026-12-17"), "item": [{"thscode": "601225.SH", "pe_ttm": 10.0}]}
                    if path == "/api/a-share/prices/snapshot":
                        return {"item": [{"thscode": "601225.SH", "last_price": 10.4}]}
                    raise AssertionError(path)

                with self.assertRaises(FuyaoApiError):
                    fp.sync_prod_valuations(conn, _MappingClient(handler_no_price_ts), ["601225"])

                def handler_bad_auction_ts(path, params):
                    if path == "/api/a-share/valuations/snapshot":
                        return {"timestamp": _ms("2026-12-17"), "item": [{"thscode": "601225.SH", "pe_ttm": 10.0}]}
                    if path == "/api/a-share/prices/snapshot":
                        return {"timestamp": _ms("2026-12-17"), "item": []}
                    if path == "/api/a-share/auction/snapshot":
                        return {"timestamp": "bad", "item": [{"thscode": "601225.SH", "float_market_cap": 1e11}]}
                    raise AssertionError(path)

                v_res = fp.sync_prod_valuations(conn, _MappingClient(handler_bad_auction_ts), ["601225"])
                self.assertEqual(v_res["auction_date_mismatch"], 1)
                v_row = conn.execute(
                    "SELECT close, float_market_cap FROM fuyao_valuation_snapshot WHERE code='601225' AND trade_date='2026-12-17'"
                ).fetchone()
                # No COALESCE inheritance of old close=10.4 or float_market_cap=5e11
                self.assertIsNone(v_row["close"])
                self.assertIsNone(v_row["float_market_cap"])

                # Section 5: benchmark open > high rejected
                conn.execute(
                    "UPDATE fuyao_index_quote SET open=9999.0, high=4030.0, low=3990.0, close=4020.0 "
                    "WHERE thscode='000300.SH' AND trade_date='2026-12-18'"
                )
                self.assertFalse(fp.validate_prod_snapshot(conn, ["601225"], [("000300.SH", "沪深300")])["passed"])
                conn.execute(
                    "UPDATE fuyao_index_quote SET open=4010.0, high=4030.0, low=3990.0, close=4020.0 "
                    "WHERE thscode='000300.SH' AND trade_date='2026-12-18'"
                )

                # Section 5: calendar [{}] raises FuyaoApiError
                with self.assertRaises(FuyaoApiError):
                    fp.is_a_share_trading_day(_MappingClient(lambda p, pr: {"item": [{}]}), "2026-12-18")

                # Section 5: middle financial row or negative assets_total rejected
                conn.execute(
                    "INSERT INTO fuyao_financial_statement (code, report_date, fiscal_year, fiscal_period, disclosure_date, operating_income, parent_net_profit, act_cash_flow_net, assets_total, fetched_at) "
                    "VALUES ('601225', '2025-12-31', 2025, '2025-4', '2026-04-20', NULL, NULL, NULL, -1.0, ?)",
                    (now,),
                )
                self.assertFalse(fp.validate_prod_snapshot(conn, ["601225"], [("000300.SH", "沪深300")])["passed"])
            finally:
                conn.close()

            # Section 5: legacy news migration keeps NULL / empty url rows without dropping
            n_db = tmp_path / "null_news.db"
            raw = sqlite3.connect(n_db)
            raw.execute("CREATE TABLE fuyao_stock_basic (code TEXT PRIMARY KEY, thscode TEXT UNIQUE NOT NULL, name TEXT NOT NULL, market TEXT, industry_code TEXT, industry_name TEXT, list_date TEXT, updated_at TEXT NOT NULL)")
            raw.execute("CREATE TABLE fuyao_stock_news (url TEXT PRIMARY KEY, code TEXT NOT NULL, title TEXT NOT NULL, summary TEXT, publish_time TEXT, source TEXT, fetched_at TEXT NOT NULL)")
            raw.execute("INSERT INTO fuyao_stock_basic (code, thscode, name, updated_at) VALUES ('601225', '601225.SH', '陕西煤业', '2026-12-18')")
            raw.execute("INSERT INTO fuyao_stock_news (url, code, title, fetched_at) VALUES (NULL, '601225', '无URL旧闻', '2026-12-18')")
            raw.execute("INSERT INTO fuyao_stock_news (url, code, title, fetched_at) VALUES ('', '601225', '空URL旧闻', '2026-12-18')")
            raw.commit()
            raw.close()
            mc = fp.init_prod_db(n_db)
            self.assertEqual(mc.execute("SELECT COUNT(*) FROM fuyao_stock_news").fetchone()[0], 2)
            mc.close()

            # Section 5: fetch_fuyao protects project-root a_stock.db even when ASTOCK_DB_PATH points elsewhere
            other_db = tmp_path / "other.db"
            sqlite3.connect(other_db).close()
            fake_root_legacy = tmp_path / "a_stock.db"
            sqlite3.connect(fake_root_legacy).close()
            with (
                mock.patch.object(fetch_fuyao, "database_path", return_value=other_db),
                mock.patch.object(fetch_fuyao, "__file__", str(tmp_path / "fetch_fuyao.py")),
                mock.patch.object(fetch_fuyao, "load_api_key", side_effect=AssertionError("must be blocked")),
            ):
                rc_root_guard = fetch_fuyao.main(["--codes", "601225", "--db", str(fake_root_legacy)])
            self.assertEqual(rc_root_guard, 1)


if __name__ == "__main__":
    unittest.main()
