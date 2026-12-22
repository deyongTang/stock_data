import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from astock.sources.fuyao import (
    FuyaoApiError,
    FuyaoAuthError,
    FuyaoClient,
    FuyaoDailyLimitError,
    date_to_ms,
    ensure_stock_basic,
    export_gemini_brief,
    from_thscode,
    load_api_key,
    sync_boards,
    sync_daily_quotes,
    sync_financials,
    sync_news_and_notices,
    sync_valuations,
    to_thscode,
)

SCHEMA_SQL = (ROOT / "schema.sql").read_text(encoding="utf-8")


class FakeResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[tuple[str, dict | None, dict | None]] = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, params, headers))
        return self._handler(url, params or {}, headers or {})


class FuyaoSourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA_SQL)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _seed_basic(self, code: str, name: str, market: str = "上交所", list_date: str | None = "2020-01-01"):
        self.conn.execute(
            "INSERT INTO stock_basic (code, name, market, list_date) VALUES (?, ?, ?, ?)",
            (code, name, market, list_date),
        )

    def test_thscode_conversion_and_validation(self):
        self.assertEqual(to_thscode("600519"), "600519.SH")
        self.assertEqual(to_thscode("688825"), "688825.SH")
        self.assertEqual(to_thscode("000001"), "000001.SZ")
        self.assertEqual(to_thscode("300750"), "300750.SZ")
        self.assertEqual(to_thscode("920002"), "920002.BJ")
        self.assertEqual(to_thscode("600519.sh"), "600519.SH")
        self.assertEqual(from_thscode("688981.SH"), "688981")
        with self.assertRaises(ValueError):
            to_thscode("ABCDE")
        with self.assertRaises(ValueError):
            to_thscode("510300")

    def test_load_api_key_precedence_and_missing(self):
        env_file = Path(self.tmp.name) / ".env"
        env_file.write_text("HITHINK_FINANCE_API_KEY='file-key'\n", encoding="utf-8")

        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(load_api_key(env_path=env_file), "file-key")
            self.assertEqual(load_api_key(explicit="explicit-key", env_path=env_file), "explicit-key")

        with mock.patch.dict(os.environ, {"HITHINK_FINANCE_API_KEY": "env-key"}, clear=True):
            self.assertEqual(load_api_key(env_path=env_file), "env-key")

        empty_env = Path(self.tmp.name) / ".env.empty"
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(FuyaoAuthError):
                load_api_key(env_path=empty_env)

    def test_auth_error_and_rate_limit_behavior(self):
        secret = "super-secret-key-should-not-leak"

        auth_session = FakeSession(
            lambda url, params, headers: FakeResponse(
                200, {"code": 2001, "message": "invalid api key", "request_id": "req-auth", "data": None}
            )
        )
        client = FuyaoClient(secret, session=auth_session, sleep_fn=lambda _: None)
        with self.assertRaises(FuyaoAuthError) as ctx:
            client.preflight()
        self.assertNotIn(secret, str(ctx.exception))

        # daily_limited must NEVER retry
        daily_session = FakeSession(
            lambda url, params, headers: FakeResponse(
                429, {"code": 4001, "message": "daily_limited", "request_id": "req-daily", "data": None}
            )
        )
        slept: list[float] = []
        client_daily = FuyaoClient(secret, session=daily_session, sleep_fn=slept.append, max_retries=3)
        with self.assertRaises(FuyaoDailyLimitError):
            client_daily.preflight()
        self.assertEqual(len(daily_session.calls), 1)
        self.assertEqual(slept, [])

        # rate_limited retries and succeeds
        attempts = {"n": 0}

        def flaky_handler(url, params, headers):
            attempts["n"] += 1
            if attempts["n"] < 3:
                return FakeResponse(
                    429, {"code": 4001, "message": "rate_limited", "request_id": "req-rl", "data": None}
                )
            return FakeResponse(200, {"code": 0, "message": "success", "request_id": "req-ok", "data": {"item": []}})

        flaky_session = FakeSession(flaky_handler)
        sleeps: list[float] = []
        client_flaky = FuyaoClient(secret, session=flaky_session, sleep_fn=sleeps.append, max_retries=3)
        res = client_flaky.preflight()
        self.assertEqual(res, {"item": []})
        self.assertEqual(len(flaky_session.calls), 3)
        self.assertEqual(sleeps, [1.0, 2.0])

    def test_sync_daily_quotes_chunks_units_and_lineage(self):
        codes = [f"6000{i:02d}" for i in range(1, 13)]  # 12 codes -> batches 10 + 2
        for c in codes:
            self._seed_basic(c, f"股票{c}")

        # Pre-seed an existing turnover % on the first stock to verify it is NOT erased
        self.conn.execute(
            """
            INSERT INTO daily_quote (code, trade_date, open, close, high, low, volume, amount, turnover)
            VALUES ('600001', '2026-12-18', 10.0, 10.0, 10.5, 9.8, 1000, 1000000, 2.34)
            """
        )

        d1_ms = date_to_ms("2026-12-17")
        d2_ms = date_to_ms("2026-12-18")

        def handler(url, params, headers):
            batch = params["thscodes"].split(",")
            groups = [
                {
                    "thscode": ths,
                    "timestamp": d2_ms,
                    "item": [
                        {
                            "date_ms": d1_ms,
                            "open_price": 10.0,
                            "high_price": 10.2,
                            "low_price": 9.9,
                            "close_price": 10.0,
                            "volume": 200000,
                            "turnover": 2000000.0,
                        },
                        {
                            "date_ms": d2_ms,
                            "open_price": 10.1,
                            "high_price": 11.0,
                            "low_price": 10.0,
                            "close_price": 10.5,
                            "volume": 350050,  # shares -> 3500.5 lots
                            "turnover": 3675000.0,
                        },
                    ],
                }
                for ths in batch
            ]
            return FakeResponse(200, {"code": 0, "message": "success", "request_id": "r1", "data": {"item": groups}})

        session = FakeSession(handler)
        client = FuyaoClient("k", session=session, sleep_fn=lambda _: None)
        with self.conn:
            stats = sync_daily_quotes(self.conn, client, codes, "2026-12-18", "2026-12-18", adjust="forward")

        self.assertEqual(len(session.calls), 2)
        self.assertEqual(len(session.calls[0][1]["thscodes"].split(",")), 10)
        self.assertEqual(len(session.calls[1][1]["thscodes"].split(",")), 2)
        self.assertEqual(stats["rows"], 12)

        row = self.conn.execute(
            "SELECT close, volume, amount, pct_change, change, amplitude, turnover FROM daily_quote WHERE code='600001' AND trade_date='2026-12-18'"
        ).fetchone()
        self.assertAlmostEqual(row["close"], 10.5)
        self.assertAlmostEqual(row["volume"], 3500.5)
        self.assertAlmostEqual(row["amount"], 3675000.0)
        self.assertAlmostEqual(row["pct_change"], 5.0)
        self.assertAlmostEqual(row["change"], 0.5)
        self.assertAlmostEqual(row["amplitude"], 10.0)
        self.assertAlmostEqual(row["turnover"], 2.34)  # preserved!

        lin = self.conn.execute(
            "SELECT ohlcv_source, price_adjustment, derived_status, previous_trade_date, amount_turnover_source "
            "FROM daily_quote_lineage WHERE code='600001' AND trade_date='2026-12-18'"
        ).fetchone()
        self.assertEqual(lin["ohlcv_source"], "同花顺扶摇 forward")
        self.assertEqual(lin["price_adjustment"], "qfq")
        self.assertEqual(lin["derived_status"], "derived_from_prior_close")
        self.assertEqual(lin["previous_trade_date"], "2026-12-17")
        self.assertEqual(lin["amount_turnover_source"], "同花顺扶摇 amount_only")

    def test_sync_valuations_preserves_nulls(self):
        self._seed_basic("688825", "长鑫科技")
        ts_ms = date_to_ms("2026-12-18") + 15 * 3600 * 1000

        def handler(url, params, headers):
            if url.endswith("/api/a-share/valuations/snapshot"):
                return FakeResponse(
                    200,
                    {
                        "code": 0,
                        "message": "success",
                        "data": {
                            "timestamp": ts_ms,
                            "item": [
                                {
                                    "thscode": "688825.SH",
                                    "pe_ttm": None,
                                    "pe_mrq": None,
                                    "pb_mrq": 4.25,
                                    "ps_ttm": 8.1,
                                    "pcf_ttm": None,
                                }
                            ],
                        },
                    },
                )
            return FakeResponse(
                200,
                {
                    "code": 0,
                    "message": "success",
                    "data": {
                        "timestamp": ts_ms,
                        "item": [{"thscode": "688825.SH", "last_price": 52.3}],
                    },
                },
            )

        client = FuyaoClient("k", session=FakeSession(handler), sleep_fn=lambda _: None)
        with self.conn:
            stats = sync_valuations(self.conn, client, ["688825"])
        self.assertEqual(stats["rows"], 1)

        snap = self.conn.execute(
            "SELECT trade_date, close, pe_ttm, pb, source FROM market_snapshot WHERE code='688825'"
        ).fetchone()
        self.assertEqual(snap["trade_date"], "2026-12-18")
        self.assertAlmostEqual(snap["close"], 52.3)
        self.assertIsNone(snap["pe_ttm"])
        self.assertAlmostEqual(snap["pb"], 4.25)
        self.assertEqual(snap["source"], "同花顺扶摇估值快照")

    def test_sync_financials_updates_indicator_and_observation(self):
        self._seed_basic("601225", "陕西煤业")
        period_ms = date_to_ms("2026-09-30")
        report_ms = date_to_ms("2026-10-28")

        def handler(url, params, headers):
            if url.endswith("/api/a-share/financials/income-statements-batch"):
                return FakeResponse(
                    200,
                    {
                        "code": 0,
                        "message": "success",
                        "data": {
                            "item": [
                                {
                                    "thscode": "601225.SH",
                                    "timestamp": period_ms,
                                    "item": [
                                        {
                                            "period_end_ms": period_ms,
                                            "report_date_ms": report_ms,
                                            "operating_income": 120000000000.0,
                                            "parent_holder_net_profit": 16000000000.0,
                                            "basic_eps": 1.65,
                                        }
                                    ],
                                }
                            ]
                        },
                    },
                )
            return FakeResponse(
                200,
                {
                    "code": 0,
                    "message": "success",
                    "data": {
                        "thscode": "601225.SH",
                        "report": "2026-3",
                        "abilities": [
                            {
                                "ability": "profitability",
                                "indicators": [
                                    {"index_id": "sale_gross_margin", "value": "34.56"},
                                    {"index_id": "index_weighted_avg_roe", "value": "15.20"},
                                ],
                            },
                            {
                                "ability": "solvency",
                                "indicators": [
                                    {"index_id": "assets_debt_ratio", "value": "36.10"},
                                ],
                            },
                        ],
                    },
                },
            )

        client = FuyaoClient("k", session=FakeSession(handler), sleep_fn=lambda _: None)
        with self.conn:
            stats = sync_financials(self.conn, client, ["601225"], limit=1)
        self.assertEqual(stats["rows"], 1)

        ind = self.conn.execute(
            "SELECT revenue, net_profit, eps, roe, debt_ratio, gross_margin FROM financial_indicator WHERE code='601225' AND report_date='2026-09-30'"
        ).fetchone()
        self.assertAlmostEqual(ind["revenue"], 120000000000.0)
        self.assertAlmostEqual(ind["net_profit"], 16000000000.0)
        self.assertAlmostEqual(ind["eps"], 1.65)
        self.assertAlmostEqual(ind["roe"], 15.2)
        self.assertAlmostEqual(ind["debt_ratio"], 36.1)
        self.assertAlmostEqual(ind["gross_margin"], 34.56)

        obs = self.conn.execute(
            "SELECT data_source, gross_margin, disclosure_date, date_quality, date_source "
            "FROM financial_observation WHERE code='601225' AND report_date='2026-09-30'"
        ).fetchone()
        self.assertEqual(obs["data_source"], "同花顺扶摇财报+指标")
        self.assertAlmostEqual(obs["gross_margin"], 34.56)
        self.assertEqual(obs["disclosure_date"], "2026-10-28")
        self.assertEqual(obs["date_quality"], "actual")
        self.assertEqual(obs["date_source"], "同花顺扶摇财报")

    def test_sync_boards_sets_industry_only_from_industry_type(self):
        self._seed_basic("688981", "中芯国际")

        def handler(url, params, headers):
            return FakeResponse(
                200,
                {
                    "code": 0,
                    "message": "success",
                    "data": {
                        "item": [
                            {
                                "thscode": "688981.SH",
                                "index_list": [
                                    {"thscode": "885921.TI", "name": "芯片概念", "type": "cn_concept"},
                                    {"thscode": "881121.TI", "name": "半导体", "type": "industry"},
                                ],
                            }
                        ]
                    },
                },
            )

        client = FuyaoClient("k", session=FakeSession(handler), sleep_fn=lambda _: None)
        with self.conn:
            stats = sync_boards(self.conn, client, ["688981"])
        self.assertEqual(stats["concepts"], 2)
        self.assertEqual(stats["industries"], 1)

        basic = self.conn.execute("SELECT industry FROM stock_basic WHERE code='688981'").fetchone()
        self.assertEqual(basic["industry"], "半导体")

    def test_sync_news_and_notices_deduplicates_and_exports_brief(self):
        self._seed_basic("601225", "陕西煤业")
        pub_ms = date_to_ms("2026-12-18") + 9 * 3600 * 1000

        def handler(url, params, headers):
            if url.endswith("/api/news/stock/timeline-list"):
                return FakeResponse(
                    200,
                    {
                        "code": 0,
                        "message": "success",
                        "data": {
                            "items": [
                                {
                                    "id": "1_100",
                                    "title": "陕西煤业煤炭销量稳步增长",
                                    "source": "证券时报网",
                                    "summary": "摘要内容",
                                    "publish_time_ms": pub_ms,
                                    "jump_url": "https://news.10jqka.com.cn/c100.shtml",
                                }
                            ],
                            "has_more": False,
                            "offset": "done",
                        },
                    },
                )
            return FakeResponse(
                200,
                {
                    "code": 0,
                    "message": "success",
                    "data": {
                        "items": [
                            {
                                "seq": "9001",
                                "title": "陕西煤业：2026年三季度报告",
                                "date": "2026-10-28",
                                "pc_url": "https://news.10jqka.com.cn/field/9001.shtml",
                            }
                        ]
                    },
                },
            )

        client = FuyaoClient("k", session=FakeSession(handler), sleep_fn=lambda _: None)
        with self.conn:
            first = sync_news_and_notices(self.conn, client, ["601225"])
            second = sync_news_and_notices(self.conn, client, ["601225"])
        self.assertEqual(first, {"news_inserted": 1, "notices_inserted": 1})
        self.assertEqual(second, {"news_inserted": 0, "notices_inserted": 0})

        brief_path = Path(self.tmp.name) / "brief.md"
        brief = export_gemini_brief(self.conn, ["601225"], output_path=brief_path)
        self.assertTrue(brief_path.is_file())
        self.assertIn("陕西煤业（`601225`）", brief)
        self.assertIn("资金流（扶摇外部 API 暂未开放）", brief)
        self.assertIn("陕西煤业煤炭销量稳步增长", brief)
        self.assertIn("2026年三季度报告", brief)
        self.assertIn("近期公告（最新5条）", brief)
        self.assertIn("近期新闻（最新5条）", brief)

    def test_ensure_stock_basic_backfills_missing_list_date(self):
        self.conn.execute(
            "INSERT INTO stock_basic (code, name, market, industry, list_date) VALUES (?, ?, ?, ?, ?)",
            ("688825", "长鑫科技", "上交所", "数字芯片设计", None),
        )

        def handler(url, params, headers):
            return FakeResponse(
                200,
                {
                    "code": 0,
                    "message": "success",
                    "data": {
                        "item": [
                            {"ticker": "688825", "name": "不应覆盖", "list_date": "2026-07-27"}
                        ]
                    },
                },
            )

        client = FuyaoClient("k", session=FakeSession(handler), sleep_fn=lambda _: None)
        with self.conn:
            updated = ensure_stock_basic(self.conn, client, ["688825"])
        self.assertEqual(updated, 1)
        row = self.conn.execute(
            "SELECT name, industry, list_date FROM stock_basic WHERE code='688825'"
        ).fetchone()
        self.assertEqual(row["name"], "长鑫科技")
        self.assertEqual(row["industry"], "数字芯片设计")
        self.assertEqual(row["list_date"], "2026-07-27")

    def test_sync_news_and_notices_skips_3002_and_continues(self):
        self._seed_basic("688825", "长鑫科技")
        self._seed_basic("601225", "陕西煤业")

        def handler(url, params, headers):
            if params.get("thscode") == "688825.SH":
                return FakeResponse(
                    200, {"code": 3002, "message": "data not ready", "request_id": "r-skip", "data": None}
                )
            if url.endswith("/api/news/stock/timeline-list"):
                return FakeResponse(
                    200,
                    {
                        "code": 0,
                        "message": "success",
                        "data": {
                            "items": [
                                {
                                    "id": "n1",
                                    "title": "陕西煤业新闻",
                                    "source": "财闻",
                                    "publish_time_ms": date_to_ms("2026-12-20"),
                                    "jump_url": "https://news.example.com/n1",
                                }
                            ]
                        },
                    },
                )
            return FakeResponse(
                200,
                {
                    "code": 0,
                    "message": "success",
                    "data": {
                        "items": [
                            {
                                "seq": "a1",
                                "title": "陕西煤业公告",
                                "date": "2026-12-19",
                                "pc_url": "https://news.example.com/a1",
                            }
                        ]
                    },
                },
            )

        client = FuyaoClient("k", session=FakeSession(handler), sleep_fn=lambda _: None)
        with self.conn:
            stats = sync_news_and_notices(self.conn, client, ["688825", "601225"])
        self.assertEqual(stats, {"news_inserted": 1, "notices_inserted": 1})
        skipped = self.conn.execute(
            "SELECT COUNT(*) FROM fetch_log WHERE code='688825' AND status='skipped'"
        ).fetchone()[0]
        self.assertEqual(skipped, 2)

    def test_export_gemini_brief_mixed_source_concepts_ma_and_multi_period(self):
        self._seed_basic("688981", "中芯国际")
        # Duplicate concept names from old + fuyao sources
        self.conn.executemany(
            "INSERT INTO stock_concept (code, concept_code, concept_name, source) VALUES (?, ?, ?, ?)",
            [
                ("688981", "BK0001", "芯片概念", "东方财富slist"),
                ("688981", "885921.TI", "芯片概念", "同花顺扶摇板块"),
                ("688981", "881121.TI", "半导体", "同花顺扶摇板块"),
            ],
        )
        # 25 trading days with mixed sources
        for i in range(25):
            day = f"2026-11-{i + 1:02d}"
            price = 100.0 + i
            amt = 1e8 if i < 24 else 2e8
            src = "腾讯历史 qfq" if i < 5 else "同花顺扶摇 forward"
            self.conn.execute(
                "INSERT INTO daily_quote (code, trade_date, open, close, high, low, volume, amount, pct_change) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("688981", day, price, price, price + 1.0, price - 1.0, 10000, amt, 1.0),
            )
            self.conn.execute(
                "INSERT INTO daily_quote_lineage (code, trade_date, ohlcv_source, price_adjustment) VALUES (?, ?, ?, ?)",
                ("688981", day, src, "qfq"),
            )
        # Two financial periods
        self.conn.executemany(
            "INSERT INTO financial_indicator (code, report_date, revenue, net_profit, eps, roe, debt_ratio, gross_margin) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("688981", "2026-09-30", 600e8, 70e8, 0.9, 4.6, 34.0, 25.5),
                ("688981", "2026-06-30", 380e8, 44e8, 0.56, 2.9, 33.8, 23.1),
            ],
        )
        brief = export_gemini_brief(self.conn, ["688981"])
        self.assertIn("口径提醒：近60日行情混用多个来源", brief)
        self.assertIn("同花顺扶摇 forward", brief)
        self.assertIn("腾讯历史 qfq", brief)
        # Deduplicated concept name appears once in the concepts line
        concept_line = next(line for line in brief.splitlines() if "关联板块：" in line)
        self.assertEqual(concept_line.count("芯片概念"), 1)
        self.assertIn("均线与位置：MA5 122.00｜MA20 114.50", brief)
        self.assertIn("量能比(对比20日均额) 2.00x", brief)
        self.assertIn("近2期趋势：2026-09-30", brief)


if __name__ == "__main__":
    unittest.main()
