import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from astock.sources.fuyao import FuyaoClient, date_to_ms
from astock.sources.fuyao_prod import (
    DEFAULT_BENCHMARKS,
    QualityGateError,
    init_prod_db,
    publish_prod_brief,
    sync_prod_basic_and_boards,
    sync_prod_corporate_actions,
    sync_prod_daily_quotes,
    sync_prod_filtered_news,
    sync_prod_financials,
    sync_prod_index_quotes,
    sync_prod_market_sentiment,
    sync_prod_notices,
    sync_prod_special_signals,
    sync_prod_valuations,
)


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


class FuyaoProdTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "var" / "fuyao_prod.db"
        self.out_dir = Path(self.tmp.name) / "reports" / "prod"
        self.conn = init_prod_db(self.db_path)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _seed_valid_minimal_snapshot(self, codes: list[str], trade_date: str = "2026-12-18"):
        """Seed minimal valid data across all required production tables."""
        now = "2026-12-18 16:00:00"
        for code in codes:
            ths = f"{code}.SH" if code.startswith(("60", "68")) else f"{code}.SZ"
            self.conn.execute(
                """
                INSERT INTO fuyao_stock_basic (code, thscode, name, market, industry_code, industry_name, list_date, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (code, ths, f"测试{code}", "上交所", "881121.TI", "半导体", "2020-01-01", now),
            )
            self.conn.execute(
                """
                INSERT INTO fuyao_daily_quote (
                    code, trade_date, open, close, high, low,
                    volume_shares, volume_lots, amount_yuan,
                    change, pct_change, amplitude, adjust, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (code, trade_date, 10.0, 10.5, 10.8, 9.9, 100000.0, 1000.0, 1050000.0, 0.5, 5.0, 9.0, "forward", now),
            )
            self.conn.execute(
                """
                INSERT INTO fuyao_valuation_snapshot (
                    code, trade_date, quote_time, close, pe_ttm, pe_mrq, pb_mrq, ps_ttm, pcf_ttm, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (code, trade_date, "20261218150000", 10.5, 20.0, 19.5, 2.5, 3.0, 15.0, now),
            )
            self.conn.execute(
                """
                INSERT INTO fuyao_financial_statement (
                    code, report_date, disclosure_date, fiscal_year, fiscal_period,
                    operating_income, parent_net_profit, act_cash_flow_net, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (code, "2026-09-30", "2026-10-28", 2026, "Q3", 100e8, 12e8, 15e8, now),
            )

        for b_ths, b_name in DEFAULT_BENCHMARKS:
            self.conn.execute(
                """
                INSERT INTO fuyao_index_quote (
                    thscode, index_name, trade_date, open, close, high, low,
                    volume, amount_yuan, pct_change, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (b_ths, b_name, trade_date, 4000.0, 4020.0, 4030.0, 3990.0, 1e8, 2e11, 0.5, now),
            )
        self.conn.commit()

    def test_init_prod_db_and_full_sync_and_publish(self):
        # Verify foreign_keys and tables created by init_prod_db
        fk_on = self.conn.execute("PRAGMA foreign_keys").fetchone()[0]
        self.assertEqual(fk_on, 1)
        tables = {
            r[0]
            for r in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        self.assertTrue(
            {
                "fuyao_stock_basic",
                "fuyao_stock_board",
                "fuyao_daily_quote",
                "fuyao_index_quote",
                "fuyao_valuation_snapshot",
                "fuyao_financial_statement",
                "fuyao_notice",
                "fuyao_sync_run",
                "fuyao_corporate_action",
                "fuyao_market_sentiment",
                "fuyao_stock_anomaly",
                "fuyao_hot_rank",
                "fuyao_dragon_tiger",
                "fuyao_stock_news",
            }.issubset(tables)
        )

        codes = ["688825", "601225"]
        d1_ms = date_to_ms("2026-12-17")
        d2_ms = date_to_ms("2026-12-18")
        snap_ms = d2_ms + 15 * 3600 * 1000
        period_ms = date_to_ms("2026-09-30")
        disclosure_ms = date_to_ms("2026-10-28")

        def handler(url, params, headers):
            if url.endswith("/api/meta/tickers/search"):
                q = params.get("q")
                meta = {
                    "688825": {"ticker": "688825", "name": "长鑫科技", "list_date": "2026-07-27"},
                    "601225": {"ticker": "601225", "name": "陕西煤业", "list_date": "2014-01-28"},
                }
                return FakeResponse(200, {"code": 0, "message": "success", "data": {"item": [meta[q]]}})

            if url.endswith("/api/a-share-index/constituents/ths-index-list-by-stock"):
                return FakeResponse(
                    200,
                    {
                        "code": 0,
                        "message": "success",
                        "data": {
                            "item": [
                                {
                                    "thscode": "688825.SH",
                                    "index_list": [
                                        {"thscode": "881121.TI", "name": "半导体", "type": "industry"},
                                        {"thscode": "885921.TI", "name": "存储芯片", "type": "cn_concept"},
                                    ],
                                },
                                {
                                    "thscode": "601225.SH",
                                    "index_list": [
                                        {"thscode": "881105.TI", "name": "煤炭开采", "type": "industry"},
                                        {"thscode": "885556.TI", "name": "高股息概念", "type": "cn_concept"},
                                    ],
                                },
                            ]
                        },
                    },
                )

            if url.endswith("/api/a-share/prices/historical-batch"):
                batch = params["thscodes"].split(",")
                groups = [
                    {
                        "thscode": ths,
                        "item": [
                            {
                                "date_ms": d1_ms,
                                "open_price": 50.0,
                                "high_price": 51.0,
                                "low_price": 49.5,
                                "close_price": 50.0,
                                "volume": 200000,
                                "turnover": 10000000.0,
                            },
                            {
                                "date_ms": d2_ms,
                                "open_price": 50.5,
                                "high_price": 53.0,
                                "low_price": 50.0,
                                "close_price": 52.5,
                                "volume": 350000,
                                "turnover": 18375000.0,
                            },
                        ],
                    }
                    for ths in batch
                ]
                return FakeResponse(200, {"code": 0, "message": "success", "data": {"item": groups}})

            if url.endswith("/api/a-share-index/prices/historical-batch"):
                batch = params["thscodes"].split(",")
                groups = [
                    {
                        "thscode": ths,
                        "item": [
                            {
                                "date_ms": d1_ms,
                                "open_price": 4000.0,
                                "high_price": 4020.0,
                                "low_price": 3980.0,
                                "close_price": 4000.0,
                                "volume": 10000000,
                                "turnover": 200000000000.0,
                            },
                            {
                                "date_ms": d2_ms,
                                "open_price": 4010.0,
                                "high_price": 4060.0,
                                "low_price": 4000.0,
                                "close_price": 4040.0,
                                "volume": 12000000,
                                "turnover": 240000000000.0,
                            },
                        ],
                    }
                    for ths in batch
                ]
                return FakeResponse(200, {"code": 0, "message": "success", "data": {"item": groups}})

            if url.endswith("/api/a-share/valuations/snapshot"):
                return FakeResponse(
                    200,
                    {
                        "code": 0,
                        "message": "success",
                        "data": {
                            "timestamp": snap_ms,
                            "item": [
                                {
                                    "thscode": "688825.SH",
                                    "pe_ttm": None,
                                    "pe_mrq": None,
                                    "pb_mrq": 4.25,
                                    "ps_ttm": 8.1,
                                    "pcf_ttm": None,
                                },
                                {
                                    "thscode": "601225.SH",
                                    "pe_ttm": 10.5,
                                    "pe_mrq": 10.2,
                                    "pb_mrq": 2.1,
                                    "ps_ttm": 1.8,
                                    "pcf_ttm": 6.4,
                                },
                            ],
                        },
                    },
                )

            if url.endswith("/api/a-share/prices/snapshot"):
                return FakeResponse(
                    200,
                    {
                        "code": 0,
                        "message": "success",
                        "data": {
                            "timestamp": snap_ms,
                            "item": [
                                {"thscode": "688825.SH", "last_price": 52.5},
                                {"thscode": "601225.SH", "last_price": 52.5},
                            ],
                        },
                    },
                )

            if url.endswith("/api/a-share/financials/income-statements-batch"):
                batch = params["thscodes"].split(",")
                return FakeResponse(
                    200,
                    {
                        "code": 0,
                        "message": "success",
                        "data": {
                            "item": [
                                {
                                    "thscode": ths,
                                    "item": [
                                        {
                                            "period_end_ms": period_ms,
                                            "report_date_ms": disclosure_ms,
                                            "fiscal_year": 2026,
                                            "fiscal_period": "Q3",
                                            "operating_income": 120e8,
                                            "operating_costs": 78e8,
                                            "research_and_development_expenses": 15e8,
                                            "operating_profit": 22e8,
                                            "net_profit": 20e8,
                                            "parent_holder_net_profit": 18e8,
                                            "basic_eps": 1.8,
                                        }
                                    ],
                                }
                                for ths in batch
                            ]
                        },
                    },
                )

            if url.endswith("/api/a-share/financials/balance-sheets-batch"):
                batch = params["thscodes"].split(",")
                return FakeResponse(
                    200,
                    {
                        "code": 0,
                        "message": "success",
                        "data": {
                            "item": [
                                {
                                    "thscode": ths,
                                    "item": [
                                        {
                                            "period_end_ms": period_ms,
                                            "report_date_ms": disclosure_ms,
                                            "assets_total": 500e8,
                                            "total_current_assets": 220e8,
                                            "cash": 95e8,
                                            "accounts_receivable": 32e8,
                                            "total_debt": 180e8,
                                            "holder_equity_total": 320e8,
                                        }
                                    ],
                                }
                                for ths in batch
                            ]
                        },
                    },
                )

            if url.endswith("/api/a-share/financials/cash-flow-statements-batch"):
                batch = params["thscodes"].split(",")
                return FakeResponse(
                    200,
                    {
                        "code": 0,
                        "message": "success",
                        "data": {
                            "item": [
                                {
                                    "thscode": ths,
                                    "item": [
                                        {
                                            "period_end_ms": period_ms,
                                            "report_date_ms": disclosure_ms,
                                            "act_cash_flow_net": 27e8,
                                            "invest_cash_flow_net": -14e8,
                                            "financing_cash_flow_net": -6e8,
                                            "pay_fixed_assets_etc_cash": 12e8,
                                            "pay_dividends_profits_interest_cash": 5e8,
                                        }
                                    ],
                                }
                                for ths in batch
                            ]
                        },
                    },
                )

            if url.endswith("/api/a-share/financials/indicators"):
                return FakeResponse(
                    200,
                    {
                        "code": 0,
                        "message": "success",
                        "data": {
                            "abilities": [
                                {
                                    "ability": "profitability",
                                    "indicators": [
                                        {"index_id": "index_weighted_avg_roe", "value": "12.50"},
                                        {"index_id": "sale_gross_margin", "value": "35.00"},
                                        {"index_id": "sale_net_interest_ratio", "value": "16.67"},
                                        {"index_id": "assets_debt_ratio", "value": "36.00"},
                                        {"index_id": "calculate_operating_income_yoy_growth_ratio", "value": "24.50"},
                                        {"index_id": "calculate_parent_holder_net_profit_yoy_growth_ratio", "value": "31.20"},
                                        {"index_id": "current_ratio", "value": "2.15"},
                                    ],
                                }
                            ]
                        },
                    },
                )

            if url.endswith("/api/news/notice/list"):
                ths = params["thscode"]
                if ths == "688825.SH":
                    return FakeResponse(
                        200,
                        {
                            "code": 0,
                            "message": "success",
                            "data": {
                                "items": [
                                    {
                                        "seq": "seq-sum-1",
                                        "title": "长鑫科技：关于签署重大晶圆采购协议的公告",
                                        "date": "2026-12-17",
                                        "pc_url": "https://news.10jqka.com.cn/seq-sum-1.shtml",
                                    },
                                    {
                                        "seq": "seq-mon-2",
                                        "title": "长鑫科技：2026年11月经营情况月报",
                                        "date": "2026-12-10",
                                        "pc_url": "https://news.10jqka.com.cn/seq-mon-2.shtml",
                                    },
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
                                    "seq": "seq-coal-1",
                                    "title": "陕西煤业：2026年11月主要运营数据公告",
                                    "date": "2026-12-16",
                                    "pc_url": "https://news.10jqka.com.cn/seq-coal-1.shtml",
                                }
                            ]
                        },
                    },
                )

            if url.endswith("/api/news/notice/detail"):
                seq = params["seq"]
                if seq == "seq-sum-1":
                    return FakeResponse(
                        200,
                        {
                            "code": 0,
                            "message": "success",
                            "data": {
                                "report_period": "2026-Q4",
                                "summary": {
                                    "notice_type": "重大合同",
                                    "items": [
                                        {
                                            "title": "<b>合同金额</b>",
                                            "content": "<p>签署 50 亿元&nbsp;长期供货协议。</p>",
                                        }
                                    ],
                                },
                            },
                        },
                    )
                if seq == "seq-mon-2":
                    return FakeResponse(
                        200,
                        {
                            "code": 0,
                            "message": "success",
                            "data": {
                                "report_period": "2026-11",
                                "monthly_report_interpretation": {
                                    "notice_type": "月度经营",
                                    "summary_html": "<p>11月出货量环比增长 <b>12%</b>。</p>",
                                    "findings": [
                                        {
                                            "title": "产能利用率",
                                            "blocks": [
                                                {
                                                    "sub_title": "合肥基地",
                                                    "content_html": "<span>维持 <i>95%</i> 高位运行</span>",
                                                }
                                            ],
                                        }
                                    ],
                                },
                            },
                        },
                    )
                return FakeResponse(
                    200,
                    {
                        "code": 0,
                        "message": "success",
                        "data": {
                            "summary": {
                                "notice_type": "月度经营",
                                "items": [{"title": "产量", "content": "11月商品煤产量同比增长3.2%。"}],
                            }
                        },
                    },
                )

            raise AssertionError(f"Unexpected URL called: {url}")

        session = FakeSession(handler)
        client = FuyaoClient("test-key", session=session, sleep_fn=lambda _: None)

        with self.conn:
            b_stats = sync_prod_basic_and_boards(self.conn, client, codes)
            self.assertEqual(b_stats["codes"], 2)
            self.assertEqual(b_stats["boards"], 4)
            self.assertEqual(
                set(b_stats["industry_indices"]),
                {("881121.TI", "半导体"), ("881105.TI", "煤炭开采")},
            )

            q_stats = sync_prod_daily_quotes(self.conn, client, codes, "2026-12-17", "2026-12-18")
            self.assertEqual(q_stats["rows"], 4)

            all_indices = list(DEFAULT_BENCHMARKS) + list(b_stats["industry_indices"])
            i_stats = sync_prod_index_quotes(self.conn, client, all_indices, "2026-12-17", "2026-12-18")
            self.assertEqual(i_stats["indices"], 5)
            self.assertEqual(i_stats["rows"], 10)

            v_stats = sync_prod_valuations(self.conn, client, codes)
            self.assertEqual(v_stats["rows"], 2)
            self.assertEqual(v_stats["trade_date"], "2026-12-18")

            f_stats = sync_prod_financials(self.conn, client, codes, limit=1)
            self.assertEqual(f_stats["rows"], 2)
            self.assertEqual(f_stats["indicator_errors"], 0)

            n_stats_1 = sync_prod_notices(self.conn, client, codes)
            self.assertEqual(n_stats_1, {"notices": 3, "interpreted": 3})

            detail_calls_after_first = sum(1 for u, _, _ in session.calls if u.endswith("/api/news/notice/detail"))
            self.assertEqual(detail_calls_after_first, 3)

            # Second notice sync must skip cached notice/detail calls
            n_stats_2 = sync_prod_notices(self.conn, client, codes)
            self.assertEqual(n_stats_2, {"notices": 3, "interpreted": 0})
            detail_calls_after_second = sum(1 for u, _, _ in session.calls if u.endswith("/api/news/notice/detail"))
            self.assertEqual(detail_calls_after_second, 3)

        # Verify merged 3-statement + indicators + disclosure_date
        fin_row = self.conn.execute(
            """
            SELECT disclosure_date, operating_income, rd_expenses, cash, accounts_receivable,
                   act_cash_flow_net, capex_cash, roe_weighted, gross_margin, debt_ratio,
                   revenue_yoy, net_profit_yoy
            FROM fuyao_financial_statement
            WHERE code='688825' AND report_date='2026-09-30'
            """
        ).fetchone()
        self.assertEqual(fin_row["disclosure_date"], "2026-10-28")
        self.assertAlmostEqual(fin_row["operating_income"], 120e8)
        self.assertAlmostEqual(fin_row["rd_expenses"], 15e8)
        self.assertAlmostEqual(fin_row["cash"], 95e8)
        self.assertAlmostEqual(fin_row["accounts_receivable"], 32e8)
        self.assertAlmostEqual(fin_row["act_cash_flow_net"], 27e8)
        self.assertAlmostEqual(fin_row["capex_cash"], 12e8)
        self.assertAlmostEqual(fin_row["roe_weighted"], 12.5)
        self.assertAlmostEqual(fin_row["gross_margin"], 35.0)
        self.assertAlmostEqual(fin_row["debt_ratio"], 36.0)
        self.assertAlmostEqual(fin_row["revenue_yoy"], 24.5)
        self.assertAlmostEqual(fin_row["net_profit_yoy"], 31.2)

        # Verify HTML stripping in both summary.items and monthly_report_interpretation
        sum_notice = self.conn.execute(
            "SELECT notice_type, report_period, interpretation_text FROM fuyao_notice WHERE seq='seq-sum-1'"
        ).fetchone()
        self.assertEqual(sum_notice["notice_type"], "重大合同")
        self.assertEqual(sum_notice["report_period"], "2026-Q4")
        self.assertEqual(sum_notice["interpretation_text"], "【合同金额】签署 50 亿元 长期供货协议。")
        self.assertNotIn("<", sum_notice["interpretation_text"])

        mon_notice = self.conn.execute(
            "SELECT notice_type, report_period, interpretation_text FROM fuyao_notice WHERE seq='seq-mon-2'"
        ).fetchone()
        self.assertEqual(mon_notice["notice_type"], "月度经营")
        self.assertEqual(mon_notice["report_period"], "2026-11")
        self.assertEqual(
            mon_notice["interpretation_text"],
            "11月出货量环比增长 12% 。；【产能利用率】合肥基地：维持 95% 高位运行",
        )
        self.assertNotIn("<", mon_notice["interpretation_text"])

        # Publish brief and verify files, SHA-256 audit log, and sections
        pub = publish_prod_brief(self.conn, codes, DEFAULT_BENCHMARKS, self.out_dir)
        self.assertEqual(pub["status"], "success")
        self.assertEqual(pub["latest_trade_date"], "2026-12-18")

        md_path = self.out_dir / "stock_analysis_report_20261218.md"
        json_path = self.out_dir / "stock_analysis_report_20261218.json"
        self.assertTrue(md_path.is_file())
        self.assertTrue(json_path.is_file())
        self.assertEqual(pub["md_path"], str(md_path))
        self.assertEqual(pub["json_path"], str(json_path))
        self.assertEqual(list(self.out_dir.glob("gemini_brief*")), [])

        md_text = md_path.read_text(encoding="utf-8")
        expected_sha = hashlib.sha256(md_text.encode("utf-8")).hexdigest()
        self.assertEqual(pub["brief_sha256"], expected_sha)

        json_payload = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(json_payload["brief_sha256"], expected_sha)
        self.assertEqual(json_payload["as_of"], "2026-12-18")

        run_row = self.conn.execute(
            "SELECT status, gate_passed, brief_sha256, message FROM fuyao_sync_run ORDER BY run_id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(run_row["status"], "success")
        self.assertEqual(run_row["gate_passed"], 1)
        self.assertEqual(run_row["brief_sha256"], expected_sha)
        self.assertIn("stock_analysis_report_20261218.md", run_row["message"])

        # Verify expected benchmark, 3-statement, and notice interpretation sections
        self.assertIn("## 一、市场宽基基准对照", md_text)
        self.assertIn("沪深300", md_text)
        self.assertIn("科创50", md_text)
        self.assertIn("上证指数", md_text)
        self.assertIn("相对基准超额", md_text)
        self.assertIn("近 1 期三大财报核心质量指标", md_text)
        self.assertIn("2026-10-28", md_text)
        self.assertIn("24.50%", md_text)
        self.assertIn("31.20%", md_text)
        self.assertIn("近期官方公告与结构化解读", md_text)
        self.assertIn("【合同金额】签署 50 亿元 长期供货协议。", md_text)
        self.assertIn("11月出货量环比增长 12% 。；【产能利用率】合肥基地：维持 95% 高位运行", md_text)

    def test_quality_gate_blocks_dirty_data_and_preserves_existing_brief(self):
        self.out_dir.mkdir(parents=True, exist_ok=True)
        md_path = self.out_dir / "stock_analysis_report_20261218.md"
        sentinel = "# SENTINEL BRIEF DO NOT OVERWRITE\n保留既有有效底稿\n"
        md_path.write_bytes(sentinel.encode("utf-8"))

        codes = ["688825", "601225"]

        # (a) Misaligned latest trade dates across stocks
        self._seed_valid_minimal_snapshot(codes, trade_date="2026-12-18")
        self.conn.execute(
            "UPDATE fuyao_daily_quote SET trade_date='2026-12-17' WHERE code='601225'"
        )
        self.conn.commit()
        with self.assertRaises(QualityGateError) as ctx_a:
            publish_prod_brief(self.conn, codes, DEFAULT_BENCHMARKS, self.out_dir)
        self.assertIn("最新行情日期", str(ctx_a.exception))
        self.assertEqual(md_path.read_bytes(), sentinel.encode("utf-8"))

        # (b) Invalid OHLC (low > high)
        self.conn.execute(
            "UPDATE fuyao_daily_quote SET trade_date='2026-12-18', low=12.0, high=10.0 WHERE code='601225'"
        )
        self.conn.commit()
        with self.assertRaises(QualityGateError) as ctx_b:
            publish_prod_brief(self.conn, codes, DEFAULT_BENCHMARKS, self.out_dir)
        self.assertIn("异常 OHLC", str(ctx_b.exception))
        self.assertEqual(md_path.read_bytes(), sentinel.encode("utf-8"))

        # (c) Missing required benchmark on latest trade date
        self.conn.execute(
            "UPDATE fuyao_daily_quote SET low=9.9, high=10.8 WHERE code='601225'"
        )
        self.conn.execute(
            "DELETE FROM fuyao_index_quote WHERE thscode='000300.SH' AND trade_date='2026-12-18'"
        )
        self.conn.commit()
        with self.assertRaises(QualityGateError) as ctx_c:
            publish_prod_brief(self.conn, codes, DEFAULT_BENCHMARKS, self.out_dir)
        self.assertIn("沪深300", str(ctx_c.exception))
        self.assertEqual(md_path.read_bytes(), sentinel.encode("utf-8"))

        # All 3 gate failures logged in fuyao_sync_run with status='gate_failed'
        runs = self.conn.execute(
            "SELECT status, gate_passed, brief_sha256 FROM fuyao_sync_run ORDER BY run_id ASC"
        ).fetchall()
        self.assertEqual(len(runs), 3)
        for r in runs:
            self.assertEqual(r["status"], "gate_failed")
            self.assertEqual(r["gate_passed"], 0)
            self.assertIsNone(r["brief_sha256"])

    def test_sync_prod_financials_growth_key_fallback_and_zero(self):
        codes = ["688825", "601225"]
        self._seed_valid_minimal_snapshot(codes)
        period_ms = date_to_ms("2026-09-30")
        disclosure_ms = date_to_ms("2026-10-28")

        def handler(url, params, headers):
            if url.endswith("/api/a-share/financials/income-statements-batch"):
                batch = params["thscodes"].split(",")
                return FakeResponse(
                    200,
                    {
                        "code": 0,
                        "message": "success",
                        "data": {
                            "item": [
                                {
                                    "thscode": ths,
                                    "item": [
                                        {
                                            "period_end_ms": period_ms,
                                            "report_date_ms": disclosure_ms,
                                            "fiscal_year": 2026,
                                            "fiscal_period": "Q3",
                                            "operating_income": 100e8,
                                            "parent_holder_net_profit": 10e8,
                                        }
                                    ],
                                }
                                for ths in batch
                            ]
                        },
                    },
                )
            if url.endswith("/api/a-share/financials/balance-sheets-batch"):
                return FakeResponse(200, {"code": 0, "message": "success", "data": {"item": []}})
            if url.endswith("/api/a-share/financials/cash-flow-statements-batch"):
                return FakeResponse(200, {"code": 0, "message": "success", "data": {"item": []}})
            if url.endswith("/api/a-share/financials/indicators"):
                if params.get("thscode") == "688825.SH":
                    indicators = [
                        {"index_id": "calculate_operating_income_yoy_growth_ratio", "value": "0.00"},
                        {"index_id": "operating_income_yoy_growth_ratio", "value": "99.00"},
                        {"index_id": "calculate_parent_holder_net_profit_yoy_growth_ratio", "value": "0.00"},
                        {"index_id": "net_profit_yoy_growth_ratio", "value": "-50.00"},
                    ]
                else:
                    indicators = [
                        {"index_id": "operating_income_yoy_growth_ratio", "value": "12.34"},
                        {"index_id": "net_profit_yoy_growth_ratio", "value": "-5.67"},
                    ]
                return FakeResponse(
                    200,
                    {
                        "code": 0,
                        "message": "success",
                        "data": {"abilities": [{"ability": "growth", "indicators": indicators}]},
                    },
                )
            raise AssertionError(f"Unexpected URL called: {url}")

        session = FakeSession(handler)
        client = FuyaoClient("test-key", session=session, sleep_fn=lambda _: None)
        with self.conn:
            stats = sync_prod_financials(self.conn, client, codes, limit=1)
        self.assertEqual(stats["rows"], 2)

        row_zero = self.conn.execute(
            "SELECT revenue_yoy, net_profit_yoy FROM fuyao_financial_statement WHERE code='688825'"
        ).fetchone()
        self.assertEqual(row_zero["revenue_yoy"], 0.0)
        self.assertEqual(row_zero["net_profit_yoy"], 0.0)

        row_fb = self.conn.execute(
            "SELECT revenue_yoy, net_profit_yoy FROM fuyao_financial_statement WHERE code='601225'"
        ).fetchone()
        self.assertAlmostEqual(row_fb["revenue_yoy"], 12.34)
        self.assertAlmostEqual(row_fb["net_profit_yoy"], -5.67)

    def test_five_new_enhancements_and_strict_news_filter(self):
        codes = ["688825", "601225"]
        self._seed_valid_minimal_snapshot(codes, trade_date="2026-12-22")
        # Give realistic stock names for strict news matching
        self.conn.execute("UPDATE fuyao_stock_basic SET name='长鑫科技' WHERE code='688825'")
        self.conn.execute("UPDATE fuyao_stock_basic SET name='陕西煤业' WHERE code='601225'")

        # Seed 255 trading days for 601225 to verify MA250, 120d/250d returns, 52-week high/low
        self.conn.execute("DELETE FROM fuyao_daily_quote WHERE code='601225'")
        from datetime import date, timedelta
        base_d = date(2026, 4, 10)
        q_rows = []
        for idx in range(255):
            d_str = (base_d + timedelta(days=idx)).isoformat()
            c_price = 20.0 + idx * 0.05  # rises from 20.0 to 32.7
            q_rows.append((
                "601225", d_str, c_price - 0.1, round(c_price, 4),
                round(c_price + 0.5, 4), round(c_price - 0.5, 4),
                100000.0, 1000.0, 2500000.0, 0.05, 0.2, 4.0, "forward", "2026-12-22 16:00:00",
            ))
        # Ensure final quote aligns with 2026-12-22
        q_rows[-1] = (
            "601225", "2026-12-22", 32.5, 32.7, 33.2, 32.2,
            100000.0, 1000.0, 3270000.0, 0.05, 0.15, 3.06, "forward", "2026-12-22 16:00:00",
        )
        self.conn.executemany(
            """
            INSERT INTO fuyao_daily_quote (
                code, trade_date, open, close, high, low,
                volume_shares, volume_lots, amount_yuan,
                change, pct_change, amplitude, adjust, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            q_rows,
        )
        self.conn.execute("UPDATE fuyao_daily_quote SET trade_date='2026-12-22' WHERE code='688825'")
        self.conn.execute("UPDATE fuyao_valuation_snapshot SET trade_date='2026-12-22'")
        self.conn.execute("UPDATE fuyao_index_quote SET trade_date='2026-12-22'")

        # Seed 8 quarterly financial periods for 601225 (MD should show 6, JSON all 8)
        self.conn.execute("DELETE FROM fuyao_financial_statement WHERE code='601225'")
        fin_dates = [
            "2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31",
            "2025-09-30", "2025-06-30", "2025-03-31", "2024-12-31",
        ]
        for idx, rd in enumerate(fin_dates):
            self.conn.execute(
                """
                INSERT INTO fuyao_financial_statement (
                    code, report_date, disclosure_date, fiscal_year, fiscal_period,
                    operating_income, parent_net_profit, act_cash_flow_net,
                    dividends_paid_cash, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("601225", rd, rd, int(rd[:4]), f"Q{4 - (idx % 4)}", 100e8 + idx * 1e8, 15e8, 20e8, 5e8, "2026-12-22 16:00:00"),
            )
        self.conn.commit()

        ex1_ms = date_to_ms("2026-10-22")
        ex2_ms = date_to_ms("2026-06-25")
        ex_old_ms = date_to_ms("2024-06-25")
        anom_ts = date_to_ms("2026-12-22") + 13 * 3600 * 1000
        news_ts = date_to_ms("2026-12-22") + 11 * 3600 * 1000

        def handler(url, params, headers):
            if url.endswith("/api/a-share/corporate-actions/adjustment-factors"):
                if params.get("thscode") == "688825.SH":
                    return FakeResponse(200, {"code": 3002, "message": "no data", "data": None})
                return FakeResponse(
                    200,
                    {
                        "code": 0,
                        "message": "success",
                        "data": {
                            "item": [
                                {"ex_date_ms": ex1_ms, "dividend_per_share": 0.1, "per_share_bonus": 0},
                                {"ex_date_ms": ex2_ms, "dividend_per_share": 0.9, "per_share_bonus": None},
                                {"ex_date_ms": ex_old_ms, "dividend_per_share": 1.5, "per_share_bonus": 0},
                            ]
                        },
                    },
                )

            if url.endswith("/api/a-share/special-data/limit-up-statistics"):
                return FakeResponse(
                    200,
                    {
                        "code": 0,
                        "message": "success",
                        "data": {
                            "trade_date": "2026-12-22",
                            "seal_rate": 0.6,
                            "limit_up_stock_count": 42,
                            "open_stock_count": 28,
                            "touched_limit_up_stock_count": 70,
                            "exact_boards": [
                                {"board_num": 5, "stock_count": 1},
                                {"board_num": 2, "stock_count": 6},
                            ],
                        },
                    },
                )

            if url.endswith("/api/a-share/special-data/anomaly-analysis-stock"):
                return FakeResponse(
                    200,
                    {
                        "code": 0,
                        "message": "success",
                        "data": {
                            "timestamp": anom_ts,
                            "item": [
                                {
                                    "thscode": "688825.SH",
                                    "tag_name": "大跌",
                                    "keyword_list": ["存储芯片板块下跌"],
                                    "analysis_content": "存储芯片板块下跌拖累股价。\n（免责声明：本内容由AI技术搜集公开信息总结生成，仅供参考，不构成投资建议，以上市公司公告为准）",
                                }
                            ],
                        },
                    },
                )

            if url.endswith("/api/a-share/special-data/hot-stock-rank-trend"):
                if params.get("thscode") == "688825.SH":
                    # 6 days: rank improved from 32 (5 days ago) to 12 (latest) => +20
                    items = [
                        {"date": "2026-12-17", "rank": 32},
                        {"date": "2026-12-18", "rank": 28},
                        {"date": "2026-12-19", "rank": 25},
                        {"date": "2026-12-20", "rank": 20},
                        {"date": "2026-12-21", "rank": 15},
                        {"date": "2026-12-22", "rank": 12},
                    ]
                    return FakeResponse(200, {"code": 0, "message": "success", "data": {"item": items}})
                return FakeResponse(200, {"code": 3002, "message": "no data", "data": None})

            if url.endswith("/api/a-share/special-data/dragon-tiger-stock-institution"):
                if params.get("thscode") == "688825.SH":
                    return FakeResponse(
                        200,
                        {
                            "code": 0,
                            "message": "success",
                            "data": {
                                "trade_date": "2026-12-22",
                                "item": [
                                    {
                                        "range_days": 1,
                                        "org_buy_value": 2.5e8,
                                        "org_sell_value": 1.0e8,
                                        "org_net_value": 1.5e8,
                                        "org_buy_num": 3,
                                        "org_sell_num": 1,
                                        "org_net_rate": 4.2,
                                    }
                                ],
                            },
                        },
                    )
                return FakeResponse(200, {"code": 0, "message": "success", "data": {"trade_date": "2026-12-22", "item": []}})

            if url.endswith("/api/news/stock/timeline-list"):
                if params.get("thscode") == "688825.SH":
                    return FakeResponse(
                        200,
                        {
                            "code": 0,
                            "message": "success",
                            "data": {
                                "items": [
                                    {
                                        "id": "noise-1",
                                        "title": "OpenAI发布新一代多模态大模型引爆算力讨论",
                                        "summary": "纯噪音新闻不应入库",
                                        "publish_time_ms": news_ts,
                                        "source": "财经快讯",
                                        "jump_url": "https://example.com/noise-1",
                                    },
                                    {
                                        "id": "noise-2",
                                        "title": "清华毕业生创业获亿元融资",
                                        "summary": "不应入库",
                                        "publish_time_ms": news_ts,
                                        "source": "科技日报",
                                        "jump_url": "https://example.com/noise-2",
                                    },
                                    {
                                        "id": "hit-1",
                                        "title": "国信证券：首次覆盖给予长鑫科技“优大于市”评级",
                                        "summary": "&ensp;&ensp;长鑫科技盈利能力持续释放。" + ("核心亮点总结" * 20),
                                        "publish_time_ms": news_ts,
                                        "source": "财闻",
                                        "jump_url": "https://example.com/hit-1",
                                    },
                                    {
                                        "id": "hit-2",
                                        "title": "688825成交额突破90亿元",
                                        "summary": "资金活跃度提升。",
                                        "publish_time_ms": news_ts - 60000,
                                        "source": "证券时报",
                                        "jump_url": "https://example.com/hit-2",
                                    },
                                ]
                            },
                        },
                    )
                return FakeResponse(200, {"code": 0, "message": "success", "data": {"items": []}})

            if url.endswith("/api/news/notice/list"):
                classify = params.get("classify")
                ths = params.get("thscode")
                if ths == "688825.SH":
                    if classify == "eq-f1001":
                        return FakeResponse(200, {"code": 0, "message": "success", "data": {"items": [
                            {"seq": "earn-1", "title": "长鑫科技：2026年第三季度报告", "date": "2026-10-31"},
                        ]}})
                    if classify == "eq-f1002":
                        return FakeResponse(200, {"code": 0, "message": "success", "data": {"items": [
                            {"seq": "maj-1", "title": "长鑫科技：投资者关系活动记录表", "date": "2026-10-31"},
                        ]}})
                    return FakeResponse(200, {"code": 0, "message": "success", "data": {"items": [
                        {"seq": "all-1", "title": "长鑫科技：临时股东会决议公告", "date": "2026-12-10"},
                        {"seq": "all-2", "title": "长鑫科技：法律意见书", "date": "2026-12-10"},
                    ]}})
                if ths == "601225.SH" and classify == "all":
                    return FakeResponse(200, {"code": 0, "message": "success", "data": {"items": [
                        {"seq": "coal-plain-1", "title": "陕西煤业：常规股东会通知", "date": "2026-12-15"},
                    ]}})
                return FakeResponse(200, {"code": 0, "message": "success", "data": {"items": []}})

            if url.endswith("/api/news/notice/detail"):
                seq = params.get("seq")
                if seq == "maj-1":
                    return FakeResponse(200, {"code": 0, "message": "success", "data": {
                        "summary": {"notice_type": "INVESTOR_RELATION", "items": [{"title": "Q3表现", "content": "营收同比增长739%。"}]}
                    }})
                return FakeResponse(200, {"code": 0, "message": "success", "data": {"summary": {"notice_type": "FINANCIAL_REPORT", "items": []}}})

            raise AssertionError(f"Unexpected URL: {url}")

        session = FakeSession(handler)
        client = FuyaoClient("test-key", session=session, sleep_fn=lambda _: None)

        with self.conn:
            ca_stats = sync_prod_corporate_actions(self.conn, client, codes)
            self.assertEqual(ca_stats["rows"], 3)
            self.assertEqual(ca_stats["skipped"], ["688825"])
            # Null per_share_bonus preserved as None
            null_bonus = self.conn.execute(
                "SELECT per_share_bonus FROM fuyao_corporate_action WHERE code='601225' AND ex_date='2026-06-25'"
            ).fetchone()[0]
            self.assertIsNone(null_bonus)

            ms_stats = sync_prod_market_sentiment(self.conn, client)
            self.assertEqual(ms_stats["rows"], 1)
            self.assertEqual(ms_stats["max_consecutive_board"], 5)

            sig_stats = sync_prod_special_signals(self.conn, client, codes, latest_trade_date="2026-12-22")
            self.assertEqual(sig_stats, {"anomalies": 1, "hot_ranks": 6, "dragon_tiger": 1})
            anom_text = self.conn.execute(
                "SELECT analysis_content FROM fuyao_stock_anomaly WHERE code='688825'"
            ).fetchone()[0]
            self.assertNotIn("免责声明", anom_text)
            self.assertIn("存储芯片板块下跌拖累股价", anom_text)

            news_stats = sync_prod_filtered_news(self.conn, client, codes)
            self.assertEqual(news_stats, {"saved": 2, "filtered_out": 2})

            # Constrained detail_limit=2 must prioritize eq-f1001/eq-f1002 before 'all'
            n_stats = sync_prod_notices(self.conn, client, codes, limit=6, detail_limit=2)
            self.assertEqual(n_stats, {"notices": 5, "interpreted": 1})
            detail_seqs = [p["seq"] for u, p, _ in session.calls if u.endswith("/api/news/notice/detail")]
            self.assertEqual(detail_seqs, ["earn-1", "maj-1", "coal-plain-1"])

        pub = publish_prod_brief(self.conn, codes, DEFAULT_BENCHMARKS, self.out_dir)
        md_text = Path(pub["md_path"]).read_text(encoding="utf-8")
        payload = json.loads(Path(pub["json_path"]).read_text(encoding="utf-8"))

        # Market sentiment
        self.assertIn("### 市场情绪温度计", md_text)
        self.assertIn("60.00%", md_text)
        self.assertIn("5板", md_text)
        self.assertEqual(payload["market_sentiment"]["limit_up_count"], 42)

        # 52-week stats, MA250, 120d/250d returns, 6 MD / 8 JSON financials, trailing 12M dividend yield
        self.assertIn("MA250", md_text)
        self.assertIn("52周区间 [", md_text)
        self.assertIn("近 6 期三大财报核心质量指标", md_text)
        self.assertIn("分红支付", md_text)
        coal = next(s for s in payload["stocks"] if s["basic"]["code"] == "601225")
        self.assertEqual(len(coal["financials"]), 8)
        self.assertIsNotNone(coal["returns"]["ma250"])
        self.assertIsNotNone(coal["returns"]["ret_120d"])
        self.assertIsNotNone(coal["returns"]["ret_250d"])
        self.assertAlmostEqual(coal["dividends"]["ttm_cash_dividend_per_share"], 1.0)
        self.assertAlmostEqual(coal["dividends"]["ttm_dividend_yield_pct"], 1.0 / 32.7 * 100.0, places=4)
        self.assertIn("每股现金分红 **1.000元**", md_text)

        # Signals & strict zero-noise news
        self.assertIn("第12名（较5日前上升20位）", md_text)
        self.assertIn("[大跌] 存储芯片板块下跌拖累股价。", md_text)
        self.assertIn("1日榜 买2.50亿/卖1.00亿/净1.50亿（买3家/卖1家）", md_text)
        self.assertIn("国信证券：首次覆盖给予长鑫科技“优大于市”评级", md_text)
        self.assertIn("688825成交额突破90亿元", md_text)
        self.assertNotIn("OpenAI", md_text)
        self.assertNotIn("清华毕业生", md_text)
        self.assertNotIn("&ensp;", md_text)

        # Non-blocking warnings include missing interpreted notices for 601225
        self.assertTrue(any("暂无含结构化解读的官方公告" in w for w in pub["warnings"]))


if __name__ == "__main__":
    unittest.main()
