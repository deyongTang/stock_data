from __future__ import annotations

import hashlib
import json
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

import fuyao_prod_sync
import mcp_server
from astock.sources import fuyao_prod as fp
from astock.sources.fuyao import FuyaoApiError, FuyaoClient, SHANGHAI_TZ
from astock.sources.futu_enrich import load_futu_context


def _date_to_ms(date_str: str, hour: int = 15, minute: int = 0) -> int:
    dt = datetime.strptime(date_str, "%Y-%m-%d").replace(hour=hour, minute=minute, tzinfo=SHANGHAI_TZ)
    return int(dt.astimezone(timezone.utc).timestamp() * 1000)


class _DummyResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.headers = {}
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        return self._payload


class _DummySession:
    def __init__(self, responses: list[_DummyResponse]):
        self._responses = list(responses)
        self.calls: list[tuple[str, dict | None]] = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, params))
        if not self._responses:
            raise AssertionError(f"unexpected extra GET: {url} {params}")
        return self._responses.pop(0)


class _MappingFuyaoClient:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, dict | None]] = []

    def get(self, path: str, params: dict | None = None):
        self.calls.append((path, dict(params or {})))
        return self.handler(path, dict(params or {}))


def _seed_minimal_clean_db(
    conn,
    *,
    code: str = "601225",
    name: str = "陕西煤业",
    trade_dates: list[str] | None = None,
    closes: list[float] | None = None,
    bench_dates: list[str] | None = None,
    bench_closes: list[float] | None = None,
    with_valuation: bool = True,
    with_financial: bool = True,
    disclosure_date: str | None = "2026-08-20",
):
    now = "2026-12-18 19:00:00"
    dates = trade_dates or ["2026-12-17", "2026-12-18"]
    pxs = closes or [20.0, 21.0]
    b_dates = bench_dates or dates
    b_pxs = bench_closes or [4000.0 + idx * 10.0 for idx in range(len(b_dates))]

    conn.execute(
        """
        INSERT OR REPLACE INTO fuyao_stock_basic (code, thscode, name, list_date, updated_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (code, f"{code}.SH", name, "2014-01-28", now),
    )
    for d, p in zip(dates, pxs):
        conn.execute(
            """
            INSERT OR REPLACE INTO fuyao_daily_quote (
                code, trade_date, open, high, low, close,
                pct_change, volume_shares, volume_lots, amount_yuan, adjust, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'forward', ?)
            """,
            (code, d, p, p + 0.5, p - 0.5, p, 1.0, 1_000_000.0, 10_000.0, 20_000_000.0, now),
        )
    for d, bp in zip(b_dates, b_pxs):
        conn.execute(
            """
            INSERT OR REPLACE INTO fuyao_index_quote (
                thscode, index_name, trade_date, open, high, low, close, pct_change, amount_yuan, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("000300.SH", "沪深300", d, bp, bp + 5.0, bp - 5.0, bp, 0.25, 1e11, now),
        )
    if with_valuation:
        latest_d = dates[-1]
        conn.execute(
            """
            INSERT OR REPLACE INTO fuyao_valuation_snapshot (
                code, trade_date, quote_time, close, pe_ttm, pe_mrq, pb_mrq, ps_ttm, pcf_ttm,
                float_market_cap, fetched_at
            ) VALUES (?, ?, '150000', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (code, latest_d, pxs[-1], 10.5, 10.2, 2.1, 1.8, 6.4, 2.0e11, now),
        )
    if with_financial:
        conn.execute(
            """
            INSERT OR REPLACE INTO fuyao_financial_statement (
                code, report_date, fiscal_year, fiscal_period, disclosure_date,
                operating_income, net_profit, parent_net_profit,
                act_cash_flow_net, capex_cash, basic_eps, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                code,
                "2026-06-30",
                2026,
                "2026-2",
                disclosure_date,
                8.0e10,
                1.5e10,
                1.2e10,
                1.6e10,
                3.0e9,
                1.2,
                now,
            ),
        )
    conn.commit()


class TestAuditRemediationP0(unittest.TestCase):
    def test_p0_01_fuyao_client_rejects_non_dict_data_and_trading_calendar_schema(self):
        session = _DummySession([_DummyResponse(200, {"code": 0, "msg": "ok", "data": ["unexpected"]})])
        client = FuyaoClient("dummy-key", session=session)
        with self.assertRaises(FuyaoApiError) as ctx:
            client.get("/api/a-share/calendar/trading-days")
        self.assertIn("data 结构异常", str(ctx.exception))

        bad_cal_empty = _MappingFuyaoClient(lambda path, params: {})
        with self.assertRaises(FuyaoApiError):
            fp.is_a_share_trading_day(bad_cal_empty, "2026-12-18")

        bad_cal_type = _MappingFuyaoClient(lambda path, params: {"item": "not-a-list"})
        with self.assertRaises(FuyaoApiError):
            fp.is_a_share_trading_day(bad_cal_type, "2026-12-18")

        good_cal = _MappingFuyaoClient(
            lambda path, params: {"item": [{"date": "20261217"}, {"date": "20261218"}]}
        )
        self.assertEqual(fp.latest_a_share_trading_day(good_cal, "2026-12-19"), "2026-12-18")

        empty_cal = _MappingFuyaoClient(lambda path, params: {"item": []})
        with self.assertRaises(FuyaoApiError):
            fp.latest_a_share_trading_day(empty_cal, "2026-12-19")

    def test_p0_01_whole_pool_stale_blocked_and_check_rejects_empty_preflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "prod.db"
            out_dir = tmp_path / "out"
            out_dir.mkdir(parents=True)
            conn = fp.init_prod_db(db_path)
            try:
                _seed_minimal_clean_db(conn, trade_dates=["2026-12-16", "2026-12-17"], closes=[20.0, 20.5])
                first = fp.publish_prod_brief(
                    conn, ["601225"], [("000300.SH", "沪深300")], out_dir, expected_trade_date="2026-12-17"
                )
                md_before = Path(first["md_path"]).read_bytes()
                manifest_before = Path(first["manifest_path"]).read_bytes()

                with self.assertRaises(fp.QualityGateError) as ctx:
                    fp.publish_prod_brief(
                        conn,
                        ["601225"],
                        [("000300.SH", "沪深300")],
                        out_dir,
                        expected_trade_date="2026-12-18",
                    )
                self.assertTrue(any("未达到目标交易日" in e for e in ctx.exception.report["errors"]))
                self.assertEqual(Path(first["md_path"]).read_bytes(), md_before)
                self.assertEqual(Path(first["manifest_path"]).read_bytes(), manifest_before)
            finally:
                conn.close()

        fake_client = mock.Mock()
        fake_client.preflight.return_value = {"item": []}
        with (
            mock.patch.object(fuyao_prod_sync, "load_api_key", return_value="k"),
            mock.patch.object(fuyao_prod_sync, "load_base_url", return_value="https://example.test"),
            mock.patch.object(fuyao_prod_sync, "FuyaoClient", return_value=fake_client),
        ):
            rc = fuyao_prod_sync.main(["--check"])
        self.assertEqual(rc, 1)

    def test_p0_01_sync_prod_daily_quotes_returns_per_code_stats(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = fp.init_prod_db(Path(tmp) / "prod.db")
            try:
                def handler(path, params):
                    if path == "/api/a-share/prices/historical-batch":
                        return {
                            "item": [
                                {
                                    "thscode": "601225.SH",
                                    "item": [
                                        {"date_ms": _date_to_ms("2026-12-17"), "open_price": 10, "high_price": 11, "low_price": 9, "close_price": 10.5, "volume": 100, "turnover": 1000},
                                        {"date_ms": _date_to_ms("2026-12-18"), "open_price": 10.5, "high_price": 11.2, "low_price": 10, "close_price": 11.0, "volume": 120, "turnover": 1300},
                                    ],
                                }
                            ]
                        }
                    raise AssertionError(path)

                conn.execute(
                    "INSERT INTO fuyao_stock_basic (code, thscode, name, list_date, updated_at) VALUES (?, ?, ?, ?, ?)",
                    ("601225", "601225.SH", "陕西煤业", "2014-01-28", "2026-12-18 19:00:00"),
                )
                stats = fp.sync_prod_daily_quotes(conn, _MappingFuyaoClient(handler), ["601225"], "2026-12-01", "2026-12-18")
                self.assertEqual(stats["rows"], 2)
                self.assertEqual(stats["per_code_rows"]["601225"], 2)
                self.assertEqual(stats["per_code_max_date"]["601225"], "2026-12-18")
            finally:
                conn.close()

    def test_p0_02_no_lookahead_leak_for_as_of_cutoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            conn = fp.init_prod_db(tmp_path / "prod.db")
            try:
                _seed_minimal_clean_db(
                    conn,
                    trade_dates=["2026-12-17", "2026-12-18", "2026-12-19"],
                    closes=[20.0, 21.0, 99.0],
                )
                now = "2026-12-20 10:00:00"
                # Seed valuation on 2026-12-18 (as_of) and overwrite 2026-12-19 with future value
                conn.execute(
                    """
                    INSERT OR REPLACE INTO fuyao_valuation_snapshot (
                        code, trade_date, quote_time, close, pe_ttm, fetched_at
                    ) VALUES (?, ?, '150000', ?, ?, ?)
                    """,
                    ("601225", "2026-12-18", 21.0, 10.5, now),
                )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO fuyao_valuation_snapshot (
                        code, trade_date, quote_time, close, pe_ttm, fetched_at
                    ) VALUES (?, ?, '150000', ?, ?, ?)
                    """,
                    ("601225", "2026-12-19", 99.0, 50.0, now),
                )
                # Future-disclosed financial statement (report_date <= as_of, disclosure_date > as_of)
                conn.execute(
                    """
                    INSERT INTO fuyao_financial_statement (
                        code, report_date, fiscal_year, fiscal_period, disclosure_date,
                        operating_income, net_profit, parent_net_profit,
                        act_cash_flow_net, capex_cash, basic_eps, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    ("601225", "2026-09-30", 2026, "2026-3", "2026-12-20", 1.2e11, 2.5e10, 2.0e10, 2.2e10, 4.0e9, 2.0, now),
                )
                # Notice on as_of and future notice
                conn.execute(
                    """
                    INSERT INTO fuyao_notice (
                        seq, code, notice_date, title, interpretation_text, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    ("n1", "601225", "2026-12-18", "历史可见公告", "可见解读", now),
                )
                conn.execute(
                    """
                    INSERT INTO fuyao_notice (
                        seq, code, notice_date, title, interpretation_text, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    ("n2", "601225", "2026-12-20", "未来泄露公告", "不应出现解读", now),
                )
                # News on as_of and future news
                conn.execute(
                    """
                    INSERT INTO fuyao_stock_news (
                        url, code, title, publish_time, source, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    ("https://example.test/1", "601225", "陕西煤业历史新闻", "2026-12-18 14:00:00", "测试", now),
                )
                conn.execute(
                    """
                    INSERT INTO fuyao_stock_news (
                        url, code, title, publish_time, source, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    ("https://example.test/2", "601225", "陕西煤业未来泄露新闻", "2026-12-20 09:00:00", "测试", now),
                )
                conn.commit()

                pub = fp.publish_prod_brief(
                    conn, ["601225"], [("000300.SH", "沪深300")], tmp_path / "out", as_of="2026-12-18"
                )
                md = Path(pub["md_path"]).read_text(encoding="utf-8")
                js = json.loads(Path(pub["json_path"]).read_text(encoding="utf-8"))

                self.assertEqual(pub["latest_trade_date"], "2026-12-18")
                self.assertEqual(js["stocks"][0]["latest_quote"]["close"], 21.0)
                self.assertNotIn("2026-09-30", [f["report_date"] for f in js["stocks"][0]["financials"]])
                self.assertNotIn("未来泄露公告", md)
                self.assertNotIn("不应出现解读", md)
                self.assertNotIn("未来泄露新闻", md)
                self.assertIn("历史可见公告", md)
                self.assertIn("陕西煤业历史新闻", md)
            finally:
                conn.close()

    def test_p0_03_sync_prod_valuations_timestamp_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = fp.init_prod_db(Path(tmp) / "prod.db")
            try:
                _seed_minimal_clean_db(conn, with_valuation=False)

                # Case A: valuation 2026-12-17 + EMPTY price snapshot stamped 2026-12-18 -> keep 2026-12-17
                def handler_empty_price(path, params):
                    if path == "/api/a-share/valuations/snapshot":
                        return {
                            "timestamp": _date_to_ms("2026-12-17"),
                            "item": [{"thscode": "601225.SH", "pe_ttm": 10.1, "pb_mrq": 2.0}],
                        }
                    if path == "/api/a-share/prices/snapshot":
                        return {"timestamp": _date_to_ms("2026-12-18"), "item": []}
                    if path == "/api/a-share/auction/snapshot":
                        return {
                            "timestamp": _date_to_ms("2026-12-18"),
                            "item": [{"thscode": "601225.SH", "float_market_cap": 1.5e11}],
                        }
                    raise AssertionError(path)

                stats = fp.sync_prod_valuations(conn, _MappingFuyaoClient(handler_empty_price), ["601225"])
                self.assertEqual(stats["trade_date"], "2026-12-17")
                self.assertEqual(stats["auction_date_mismatch"], 1)
                row = conn.execute(
                    "SELECT trade_date, close, float_market_cap FROM fuyao_valuation_snapshot WHERE code='601225'"
                ).fetchone()
                self.assertEqual(row["trade_date"], "2026-12-17")
                self.assertIsNone(row["close"])
                self.assertIsNone(row["float_market_cap"])

                # Case B: non-empty cross-day price snapshot -> raise FuyaoApiError
                def handler_cross_day_price(path, params):
                    if path == "/api/a-share/valuations/snapshot":
                        return {
                            "timestamp": _date_to_ms("2026-12-17"),
                            "item": [{"thscode": "601225.SH", "pe_ttm": 10.1}],
                        }
                    if path == "/api/a-share/prices/snapshot":
                        return {
                            "timestamp": _date_to_ms("2026-12-18"),
                            "item": [{"thscode": "601225.SH", "last_price": 22.0}],
                        }
                    raise AssertionError(path)

                with self.assertRaises(FuyaoApiError):
                    fp.sync_prod_valuations(conn, _MappingFuyaoClient(handler_cross_day_price), ["601225"])

                # Case C: missing valuation timestamp when item non-empty -> raise FuyaoApiError
                def handler_missing_ts(path, params):
                    if path == "/api/a-share/valuations/snapshot":
                        return {"item": [{"thscode": "601225.SH", "pe_ttm": 10.1}]}
                    raise AssertionError(path)

                with self.assertRaises(FuyaoApiError):
                    fp.sync_prod_valuations(conn, _MappingFuyaoClient(handler_missing_ts), ["601225"])
            finally:
                conn.close()

    def test_p0_04_benchmarks_ohlc_core_financials_and_non_finite_valuation(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # Empty benchmarks rejected in _load_watch_pool
            for bad_b in ([], [{}]):
                pool = tmp_path / "pool.json"
                pool.write_text(json.dumps({"codes": ["601225"], "benchmarks": bad_b}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    fuyao_prod_sync._load_watch_pool(None, pool)

            conn = fp.init_prod_db(tmp_path / "prod.db")
            try:
                _seed_minimal_clean_db(conn, disclosure_date=None)
                # Empty benchmarks rejected by gate
                g_empty = fp.validate_prod_snapshot(conn, ["601225"], [])
                self.assertFalse(g_empty["passed"])
                self.assertTrue(any("benchmarks" in e for e in g_empty["errors"]))

                # Seed a valid disclosed period alongside the NULL disclosure_date row (R4 isolates unknown row)
                conn.execute(
                    """
                    INSERT INTO fuyao_financial_statement (
                        code, report_date, fiscal_year, fiscal_period, disclosure_date,
                        operating_income, net_profit, parent_net_profit, act_cash_flow_net, capex_cash, basic_eps, fetched_at
                    ) VALUES ('601225', '2026-03-31', 2026, '2026-1', '2026-04-28', 4e10, 8e9, 6e9, 8e9, 1e9, 0.6, '2026-12-18 19:00:00')
                    """
                )
                # Unknown disclosure_date row is isolated and emits warning
                g_warn = fp.validate_prod_snapshot(conn, ["601225"], [("000300.SH", "沪深300")])
                self.assertTrue(g_warn["passed"])
                self.assertTrue(any("未知披露日" in w or "disclosure_date" in w for w in g_warn["warnings"]))
                conn.execute("UPDATE fuyao_financial_statement SET disclosure_date='2026-08-20' WHERE code='601225' AND report_date='2026-06-30'")
                conn.execute("DELETE FROM fuyao_financial_statement WHERE code='601225' AND report_date='2026-03-31'")

                # Invalid benchmark close = -1
                conn.execute("UPDATE fuyao_index_quote SET close=-1.0 WHERE trade_date='2026-12-18'")
                g_bench = fp.validate_prod_snapshot(conn, ["601225"], [("000300.SH", "沪深300")])
                self.assertFalse(g_bench["passed"])
                conn.execute("UPDATE fuyao_index_quote SET close=4010.0, low=4020.0, high=4000.0 WHERE trade_date='2026-12-18'")
                g_ohlc = fp.validate_prod_snapshot(conn, ["601225"], [("000300.SH", "沪深300")])
                self.assertFalse(g_ohlc["passed"])
                conn.execute("UPDATE fuyao_index_quote SET close=4010.0, low=4005.0, high=4015.0 WHERE trade_date='2026-12-18'")

                # Latest-period 3-null core financial row rejected (even if assets_total is present)
                conn.execute(
                    """
                    UPDATE fuyao_financial_statement
                    SET operating_income=NULL, parent_net_profit=NULL, act_cash_flow_net=NULL, assets_total=1.0e11
                    WHERE code='601225'
                    """
                )
                g_fin = fp.validate_prod_snapshot(conn, ["601225"], [("000300.SH", "沪深300")])
                self.assertFalse(g_fin["passed"])
                self.assertTrue(any("核心财务字段全为空" in e for e in g_fin["errors"]))
                conn.execute(
                    """
                    UPDATE fuyao_financial_statement
                    SET operating_income=8e10, parent_net_profit=1.2e10, act_cash_flow_net=1.6e10
                    WHERE code='601225'
                    """
                )

                # Historical trailing row: 4-null pure empty shell rejected
                conn.execute(
                    """
                    INSERT INTO fuyao_financial_statement (
                        code, report_date, fiscal_year, fiscal_period, disclosure_date,
                        operating_income, parent_net_profit, act_cash_flow_net, assets_total, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, ?)
                    """,
                    ("601225", "2023-12-31", 2023, "2023-4", "2024-04-20", "2026-12-18 19:00:00"),
                )
                g_old_empty = fp.validate_prod_snapshot(conn, ["601225"], [("000300.SH", "沪深300")])
                self.assertFalse(g_old_empty["passed"])
                self.assertTrue(any("2023-12-31" in e and "核心财务字段全为空" in e for e in g_old_empty["errors"]))

                # Historical trailing row with assets_total only (e.g. IPO tail balance sheet) passes with warning
                conn.execute(
                    "UPDATE fuyao_financial_statement SET assets_total=1.92e11 WHERE code='601225' AND report_date='2023-12-31'"
                )
                g_old_bs = fp.validate_prod_snapshot(conn, ["601225"], [("000300.SH", "沪深300")])
                self.assertTrue(g_old_bs["passed"])
                self.assertTrue(
                    any("2023-12-31" in w and "仅含资产负债表数据" in w for w in g_old_bs["warnings"])
                )

                # Non-finite assets_total on historical row rejected
                conn.execute(
                    "UPDATE fuyao_financial_statement SET assets_total=? WHERE code='601225' AND report_date='2023-12-31'",
                    (float("inf"),),
                )
                g_old_inf = fp.validate_prod_snapshot(conn, ["601225"], [("000300.SH", "沪深300")])
                self.assertFalse(g_old_inf["passed"])
                self.assertTrue(any("assets_total" in e and "非有限" in e for e in g_old_inf["errors"]))
                conn.execute("DELETE FROM fuyao_financial_statement WHERE code='601225' AND report_date='2023-12-31'")

                # Non-finite valuation Infinity rejected (never serialized as invalid JSON)
                conn.execute("UPDATE fuyao_valuation_snapshot SET pe_ttm=? WHERE code='601225'", (float("inf"),))
                with self.assertRaises(fp.QualityGateError):
                    fp.publish_prod_brief(conn, ["601225"], [("000300.SH", "沪深300")], tmp_path / "out")
            finally:
                conn.close()

    def test_p0_05_manifest_checksum_partial_write_and_adhoc_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            prod_dir = tmp_path / "reports" / "prod"
            conn = fp.init_prod_db(tmp_path / "prod.db")
            try:
                _seed_minimal_clean_db(conn)
                pub = fp.publish_prod_brief(conn, ["601225"], [("000300.SH", "沪深300")], prod_dir)
                manifest_path = Path(pub["manifest_path"])
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                md_bytes = Path(pub["md_path"]).read_bytes()
                js_bytes = Path(pub["json_path"]).read_bytes()
                self.assertNotIn(b"\r\n", md_bytes)
                self.assertEqual(manifest["md_sha256"], hashlib.sha256(md_bytes).hexdigest())
                self.assertEqual(manifest["json_sha256"], hashlib.sha256(js_bytes).hexdigest())

                # mcp_server.get_prod_brief verifies manifest SHA-256 against immutable release file
                with mock.patch.object(mcp_server, "__file__", str(tmp_path / "mcp_server.py")):
                    ok_text = mcp_server.get_prod_brief()
                    self.assertIn("陕西煤业", ok_text)
                    Path(pub["release_md_path"]).write_text(ok_text + "\nTAMPERED", encoding="utf-8")
                    err_text = mcp_server.get_prod_brief()
                    self.assertIn("摘要校验失败", err_text)

                # Partial write failure (2nd file fails) must NOT update latest.json
                old_manifest_bytes = manifest_path.read_bytes()
                real_atomic = fp._atomic_write_text
                call_counter = {"n": 0}

                def fail_second(path, content):
                    call_counter["n"] += 1
                    if call_counter["n"] == 2:
                        raise OSError("simulated disk full on json write")
                    return real_atomic(path, content)

                with mock.patch.object(fp, "_atomic_write_text", side_effect=fail_second):
                    with self.assertRaises(OSError):
                        fp.publish_prod_brief(conn, ["601225"], [("000300.SH", "沪深300")], prod_dir)
                self.assertEqual(manifest_path.read_bytes(), old_manifest_bytes)
            finally:
                conn.close()

            # --codes without --out-dir auto-isolates to reports/adhoc
            captured = {}

            def fake_publish(conn, codes, benchmarks, out_dir, **kwargs):
                captured["out_dir"] = Path(out_dir)
                return {
                    "latest_trade_date": "2026-12-18",
                    "brief_sha256": "a" * 64,
                    "md_path": str(Path(out_dir) / "stock_analysis_report_20261218.md"),
                    "warnings": [],
                }

            with mock.patch.object(fuyao_prod_sync, "publish_prod_brief", side_effect=fake_publish):
                rc = fuyao_prod_sync.main(
                    ["--validate-only", "--codes", "601225", "--db", str(tmp_path / "prod.db")]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(captured["out_dir"], ROOT / "reports" / "adhoc")

    def test_p0_06_calendar_aligned_excess_and_min_vol_samples(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            conn = fp.init_prod_db(tmp_path / "prod.db")
            try:
                # Benchmark has 6 consecutive dates so 5-day window is (d0 -> d5)
                b_dates = ["2026-12-11", "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"]
                b_closes = [4000.0, 4010.0, 4020.0, 4030.0, 4040.0, 4050.0]
                # Stock is missing b_dates[0] (2026-12-11) and only has 3 bars total
                s_dates = ["2026-12-16", "2026-12-17", "2026-12-18"]
                s_closes = [20.0, 20.5, 21.0]
                _seed_minimal_clean_db(
                    conn,
                    trade_dates=s_dates,
                    closes=s_closes,
                    bench_dates=b_dates,
                    bench_closes=b_closes,
                )
                pub = fp.publish_prod_brief(conn, ["601225"], [("000300.SH", "沪深300")], tmp_path / "out")
                md = Path(pub["md_path"]).read_text(encoding="utf-8")
                js = json.loads(Path(pub["json_path"]).read_text(encoding="utf-8"))
                ret = js["stocks"][0]["returns"]
                self.assertIsNone(ret["ret_5d"])
                self.assertIn("相对沪深300：5日 —", md)
                self.assertIsNone(ret["vol_20d_pct"])
                self.assertIsNone(ret["vol_60d_pct"])
                self.assertEqual(js["portfolio_risk"]["volatility"]["601225"]["return_samples"], 2)
            finally:
                conn.close()

    def test_p1_07_futu_freshness_completeness_and_no_futu_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            conn = fp.init_prod_db(tmp_path / "prod.db")
            try:
                _seed_minimal_clean_db(conn, trade_dates=["2026-12-17", "2026-12-18"], closes=[20.0, 21.0])
                now = "2026-12-18 19:00:00"
                # Stale capital flow (2026-12-16) + very old row (>60d ago)
                for d, val in [("2026-09-01", 9e8), ("2026-12-15", 1e8), ("2026-12-16", 2e8)]:
                    conn.execute(
                        """
                        INSERT INTO futu_capital_flow (symbol, trade_date, main_in_flow, in_flow, fetched_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        ("SH.601225", d, val, val, now),
                    )
                # Stale chip distribution (2026-12-16)
                conn.execute(
                    """
                    INSERT INTO futu_chip_distribution (symbol, trade_date, current_price, avg_cost, profit_ratio, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    ("SH.601225", "2026-12-16", 20.0, 19.0, 65.0, now),
                )
                conn.commit()

                ctx = load_futu_context(conn, ["601225"], "2026-12-18")
                cf = ctx["stocks"]["601225"]["capital_flow"]
                chip = ctx["stocks"]["601225"]["chip"]
                self.assertFalse(cf["is_fresh"])
                self.assertFalse(chip["is_fresh"])
                # Row >60d ago excluded; only 2 rows remain so 5d/20d sums must be None
                self.assertEqual(cf["days_20"], 2)
                self.assertIsNone(cf["sum_5d_main_in_flow"])
                self.assertIsNone(cf["sum_20d_main_in_flow"])

                pub_v3 = fp.publish_prod_brief(conn, ["601225"], [("000300.SH", "沪深300")], tmp_path / "out_v3")
                md_v3 = Path(pub_v3["md_path"]).read_text(encoding="utf-8")
                js_v3 = json.loads(Path(pub_v3["json_path"]).read_text(encoding="utf-8"))
                self.assertEqual(js_v3["schema_version"], "fuyao-futu-prod-brief-v3")
                self.assertIn("缓存滞后", md_v3)
                delta_item = js_v3["daily_delta"]["items"][0]
                self.assertIsNone(delta_item["main_in_flow_1d"])
                self.assertIsNone(delta_item["main_in_flow_5d"])
                self.assertIsNone(delta_item["profit_ratio"])
                self.assertIn("## 四、数据告警与边界提示", md_v3)
                self.assertIn("富途资金流滞后", md_v3)
                self.assertIn("富途筹码分布滞后", md_v3)

                # use_futu=False suppresses Futu cache completely -> pure v2
                pub_v2 = fp.publish_prod_brief(
                    conn, ["601225"], [("000300.SH", "沪深300")], tmp_path / "out_v2", use_futu=False
                )
                md_v2 = Path(pub_v2["md_path"]).read_text(encoding="utf-8")
                js_v2 = json.loads(Path(pub_v2["json_path"]).read_text(encoding="utf-8"))
                self.assertEqual(js_v2["schema_version"], "fuyao-prod-brief-v2")
                self.assertNotIn("## 〇、今日边际变化速览", md_v2)
                self.assertNotIn("daily_delta", js_v2)

                # CLI --no-futu passes use_futu=False
                pool_file = tmp_path / "pool.json"
                pool_file.write_text(
                    json.dumps(
                        {
                            "codes": ["601225"],
                            "benchmarks": [{"thscode": "000300.SH", "name": "沪深300"}],
                        }
                    ),
                    encoding="utf-8",
                )
                out_cli = tmp_path / "out_cli"
                rc = fuyao_prod_sync.main(
                    [
                        "--validate-only",
                        "--no-futu",
                        "--pool",
                        str(pool_file),
                        "--db",
                        str(tmp_path / "prod.db"),
                        "--out-dir",
                        str(out_cli),
                    ]
                )
                self.assertEqual(rc, 0)
                js_cli = json.loads((out_cli / "stock_analysis_report_20261218.json").read_text(encoding="utf-8"))
                self.assertEqual(js_cli["schema_version"], "fuyao-prod-brief-v2")
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
