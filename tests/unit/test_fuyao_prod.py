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
    is_a_share_trading_day,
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

            if url.endswith("/api/a-share/auction/snapshot"):
                return FakeResponse(
                    200,
                    {
                        "code": 0,
                        "message": "success",
                        "data": {
                            "timestamp": snap_ms,
                            "item": [
                                {"thscode": "688825.SH", "float_market_cap": 1500e8, "last_price": 52.5},
                                {"thscode": "601225.SH", "float_market_cap": 2800e8, "last_price": 52.5},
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
        self.assertIn("分红及付息支付", md_text)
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

    def test_v2_schema_migration_and_auction_snapshot_fallback(self):
        # Create legacy DB missing float_market_cap and roe_deduct_weighted
        legacy_db = Path(self.tmp.name) / "legacy_v1.db"
        c = sqlite3.connect(legacy_db)
        c.execute("PRAGMA foreign_keys=ON")
        c.executescript(
            """
            CREATE TABLE fuyao_stock_basic (
                code TEXT PRIMARY KEY, thscode TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
                market TEXT, industry_code TEXT, industry_name TEXT, list_date TEXT, updated_at TEXT NOT NULL
            );
            CREATE TABLE fuyao_valuation_snapshot (
                code TEXT NOT NULL, trade_date TEXT NOT NULL, quote_time TEXT, close REAL,
                pe_ttm REAL, pe_mrq REAL, pb_mrq REAL, ps_ttm REAL, pcf_ttm REAL, fetched_at TEXT NOT NULL,
                PRIMARY KEY (code, trade_date), FOREIGN KEY (code) REFERENCES fuyao_stock_basic(code)
            );
            CREATE TABLE fuyao_financial_statement (
                code TEXT NOT NULL, report_date TEXT NOT NULL, disclosure_date TEXT,
                fiscal_year INTEGER, fiscal_period TEXT, operating_income REAL,
                operating_costs REAL, rd_expenses REAL, operating_profit REAL,
                net_profit REAL, parent_net_profit REAL, basic_eps REAL,
                assets_total REAL, total_current_assets REAL, cash REAL, accounts_receivable REAL,
                total_debt REAL, holder_equity_total REAL, act_cash_flow_net REAL,
                invest_cash_flow_net REAL, financing_cash_flow_net REAL, capex_cash REAL,
                dividends_paid_cash REAL, roe_weighted REAL, gross_margin REAL, net_margin REAL,
                debt_ratio REAL, revenue_yoy REAL, net_profit_yoy REAL, current_ratio REAL,
                fetched_at TEXT NOT NULL,
                PRIMARY KEY (code, report_date), FOREIGN KEY (code) REFERENCES fuyao_stock_basic(code)
            );
            INSERT INTO fuyao_stock_basic (code, thscode, name, updated_at) VALUES ('601225', '601225.SH', '陕西煤业', '2026-12-22 15:00:00');
            INSERT INTO fuyao_valuation_snapshot VALUES ('601225', '2026-12-22', '20261222150000', 29.3, 13.45, 12.48, 2.64, 1.74, 5.86, '2026-12-22 15:00:00');
            INSERT INTO fuyao_financial_statement (code, report_date, operating_income, roe_weighted, fetched_at) VALUES ('601225', '2026-09-30', 1227.66e8, 16.7, '2026-12-22 15:00:00');
            """
        )
        c.commit()
        c.close()

        # Upgrade via init_prod_db twice (idempotent)
        upgraded = init_prod_db(legacy_db)
        try:
            v_cols = {r[1] for r in upgraded.execute("PRAGMA table_info(fuyao_valuation_snapshot)").fetchall()}
            f_cols = {r[1] for r in upgraded.execute("PRAGMA table_info(fuyao_financial_statement)").fetchall()}
            self.assertIn("float_market_cap", v_cols)
            self.assertIn("roe_deduct_weighted", f_cols)
            # Existing data preserved losslessly
            old_v = upgraded.execute("SELECT pe_ttm, float_market_cap FROM fuyao_valuation_snapshot WHERE code='601225'").fetchone()
            self.assertAlmostEqual(old_v["pe_ttm"], 13.45)
            self.assertIsNone(old_v["float_market_cap"])
            old_f = upgraded.execute("SELECT roe_weighted, roe_deduct_weighted FROM fuyao_financial_statement WHERE code='601225'").fetchone()
            self.assertAlmostEqual(old_f["roe_weighted"], 16.7)
            self.assertIsNone(old_f["roe_deduct_weighted"])

            # Verify sync_prod_valuations gracefully degrades on auction/snapshot 3002
            snap_ms = date_to_ms("2026-12-23") + 15 * 3600 * 1000
            def handler_3002(url, params, headers):
                if url.endswith("/api/a-share/valuations/snapshot"):
                    return FakeResponse(200, {"code": 0, "message": "success", "data": {
                        "timestamp": snap_ms, "item": [{"thscode": "601225.SH", "pe_ttm": 13.5, "pb_mrq": 2.65}],
                    }})
                if url.endswith("/api/a-share/prices/snapshot"):
                    return FakeResponse(200, {"code": 0, "message": "success", "data": {
                        "timestamp": snap_ms, "item": [{"thscode": "601225.SH", "last_price": 29.5}],
                    }})
                if url.endswith("/api/a-share/auction/snapshot"):
                    return FakeResponse(200, {"code": 3002, "message": "no data", "data": None})
                raise AssertionError(f"Unexpected URL: {url}")

            client_degrade = FuyaoClient("test-key", session=FakeSession(handler_3002), sleep_fn=lambda _: None)
            with upgraded:
                res = sync_prod_valuations(upgraded, client_degrade, ["601225"])
            self.assertEqual(res["rows"], 1)
            row_d = upgraded.execute(
                "SELECT pe_ttm, float_market_cap FROM fuyao_valuation_snapshot WHERE code='601225' AND trade_date='2026-12-23'"
            ).fetchone()
            self.assertAlmostEqual(row_d["pe_ttm"], 13.5)
            self.assertIsNone(row_d["float_market_cap"])

            # Verify auction/snapshot populates float_market_cap and COALESCE preserves it
            def handler_ok(url, params, headers):
                if url.endswith("/api/a-share/auction/snapshot"):
                    return FakeResponse(200, {"code": 0, "message": "success", "data": {
                        "timestamp": snap_ms, "item": [{"thscode": "601225.SH", "float_market_cap": 2860e8}],
                    }})
                return handler_3002(url, params, headers)

            client_ok = FuyaoClient("test-key", session=FakeSession(handler_ok), sleep_fn=lambda _: None)
            with upgraded:
                sync_prod_valuations(upgraded, client_ok, ["601225"])
            row_ok = upgraded.execute(
                "SELECT float_market_cap FROM fuyao_valuation_snapshot WHERE code='601225' AND trade_date='2026-12-23'"
            ).fetchone()
            self.assertAlmostEqual(row_ok["float_market_cap"], 2860e8)

            # R6: Second sync_prod_valuations with 3002 must overwrite float_market_cap to NULL (no stale COALESCE)
            with upgraded:
                sync_prod_valuations(upgraded, client_degrade, ["601225"])
            row_kept = upgraded.execute(
                "SELECT float_market_cap FROM fuyao_valuation_snapshot WHERE code='601225' AND trade_date='2026-12-23'"
            ).fetchone()
            self.assertIsNone(row_kept["float_market_cap"])

            # Verify sync_prod_financials only keeps roe_deduct_weighted for 06-30/12-31 and scrubs dirty Q1/Q3 to NULL
            upgraded.execute(
                "UPDATE fuyao_financial_statement SET roe_deduct_weighted=9.41 WHERE code='601225' AND report_date='2026-09-30'"
            )
            upgraded.commit()
            period_items = [
                (date_to_ms("2026-09-30"), "2026-3", "9.41", 190e8, 170e8),
                (date_to_ms("2026-06-30"), "2026-2", "9.41", 130e8, 112e8),
                (date_to_ms("2026-03-31"), "2026-1", "16.36", 55e8, 42e8),
                (date_to_ms("2025-12-31"), "2025-4", "16.36", 220e8, 168e8),
            ]
            roe_by_report = {rep: val for _, rep, val, _, _ in period_items}
            def fin_handler(url, params, headers):
                if url.endswith("/api/a-share/financials/income-statements-batch"):
                    return FakeResponse(200, {"code": 0, "message": "success", "data": {"item": [
                        {"thscode": "601225.SH", "item": [
                            {"period_end_ms": pms, "report_date_ms": pms, "net_profit": npv, "parent_holder_net_profit": pnp}
                            for pms, _, _, npv, pnp in period_items
                        ]}
                    ]}})
                if url.endswith("/api/a-share/financials/balance-sheets-batch") or url.endswith("/api/a-share/financials/cash-flow-statements-batch"):
                    return FakeResponse(200, {"code": 0, "message": "success", "data": {"item": []}})
                if url.endswith("/api/a-share/financials/indicators"):
                    rep = params.get("report")
                    return FakeResponse(200, {"code": 0, "message": "success", "data": {"abilities": [
                        {"ability": "profitability", "indicators": [
                            {"index_id": "index_weighted_avg_roe", "value": "16.70"},
                            {"index_id": "index_deduct_weighted_avg_roe", "value": roe_by_report[rep]},
                        ]}
                    ]}})
                raise AssertionError(f"Unexpected URL: {url}")

            client_fin = FuyaoClient("test-key", session=FakeSession(fin_handler), sleep_fn=lambda _: None)
            with upgraded:
                sync_prod_financials(upgraded, client_fin, ["601225"], limit=4)
            deduct_map = {
                r["report_date"]: r["roe_deduct_weighted"]
                for r in upgraded.execute(
                    "SELECT report_date, roe_deduct_weighted FROM fuyao_financial_statement WHERE code='601225'"
                ).fetchall()
            }
            self.assertIsNone(deduct_map["2026-09-30"])
            self.assertIsNone(deduct_map["2026-03-31"])
            self.assertAlmostEqual(deduct_map["2026-06-30"], 9.41)
            self.assertAlmostEqual(deduct_map["2025-12-31"], 16.36)
            fin_q3 = upgraded.execute(
                "SELECT net_profit FROM fuyao_financial_statement WHERE code='601225' AND report_date='2026-09-30'"
            ).fetchone()
            self.assertAlmostEqual(fin_q3["net_profit"], 190e8)
        finally:
            upgraded.close()

        # Idempotent re-open
        upgraded2 = init_prod_db(legacy_db)
        upgraded2.close()

    def test_v2_brief_risk_matrix_quarterly_yoy_dividends_and_labels(self):
        from datetime import date, timedelta

        codes = ["688825", "688981", "601225"]
        as_of = "2026-12-23"
        now = "2026-12-23 16:00:00"
        self.conn.executemany(
            "INSERT INTO fuyao_stock_basic (code, thscode, name, market, industry_code, industry_name, list_date, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("688825", "688825.SH", "长鑫科技", "上交所", "881121.TI", "半导体", "2026-07-27", now),
                ("688981", "688981.SH", "中芯国际", "上交所", "881121.TI", "半导体", "2020-07-16", now),
                ("601225", "601225.SH", "陕西煤业", "上交所", "881105.TI", "煤炭开采", "2014-01-28", now),
            ],
        )

        # Seed 25 aligned trading days: 688825 & 688981 highly correlated (~0.99+), 601225 uncorrelated
        base_d = date(2026, 11, 29)
        moves_a = [0.02, -0.015, 0.03, -0.025, 0.01, -0.03, 0.025, -0.01, 0.04, -0.02,
                   0.015, -0.035, 0.02, -0.01, 0.03, -0.02, 0.01, -0.025, 0.035, -0.015,
                   0.02, -0.01, 0.025, -0.02]
        moves_c = [0.01, 0.005, -0.008, -0.012, 0.015, 0.003, -0.004, 0.007, -0.011, 0.009,
                   -0.002, 0.006, 0.01, -0.005, -0.009, 0.008, 0.004, 0.012, -0.007, -0.003,
                   0.006, 0.002, -0.005, 0.01]
        p_a, p_b, p_c = 40.0, 100.0, 28.0
        for idx in range(25):
            d_str = (base_d + timedelta(days=idx)).isoformat()
            if idx > 0:
                ma = moves_a[idx - 1]
                mb = ma * 0.9 + (0.002 if idx % 2 == 0 else -0.002)
                mc = moves_c[idx - 1]
                p_a = round(p_a * (1 + ma), 4)
                p_b = round(p_b * (1 + mb), 4)
                p_c = round(p_c * (1 + mc), 4)
            for code, pr, amt in (("688825", p_a, 100e8), ("688981", p_b, 40e8), ("601225", p_c, 8e8)):
                self.conn.execute(
                    """
                    INSERT INTO fuyao_daily_quote (
                        code, trade_date, open, close, high, low,
                        volume_shares, volume_lots, amount_yuan,
                        change, pct_change, amplitude, adjust, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (code, d_str, pr, pr, pr * 1.01, pr * 0.99, 1e6, 1e4, amt, 0.0, 0.0, 2.0, "forward", now),
                )

        # Benchmarks
        for b_ths, b_name in DEFAULT_BENCHMARKS:
            self.conn.execute(
                "INSERT INTO fuyao_index_quote (thscode, index_name, trade_date, open, close, high, low, volume, amount_yuan, pct_change, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (b_ths, b_name, as_of, 4000.0, 4010.0, 4020.0, 3990.0, 1e8, 2e11, 0.25, now),
            )

        # Valuations: 688825 low float (<20%), 688981 normal (>20%), 601225 normal
        # 688825 TTM parent NP = 1500e8 (2026Q3) + 20e8 (2025FY) - (-50e8) (2025Q3) = 1570e8; PE=10 -> implied mcap=15700e8; float=2000e8 -> 12.74% (<20%!)
        self.conn.executemany(
            "INSERT INTO fuyao_valuation_snapshot (code, trade_date, quote_time, close, pe_ttm, pe_mrq, pb_mrq, ps_ttm, pcf_ttm, float_market_cap, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("688825", as_of, "20261223150000", p_a, 10.0, 10.0, 8.0, 5.0, 6.0, 2000e8, now),
                ("688981", as_of, "20261223150000", p_b, 100.0, 90.0, 5.0, 8.0, 20.0, 3000e8, now),
                ("601225", as_of, "20261223150000", p_c, 13.0, 12.0, 2.5, 1.7, 5.8, 2800e8, now),
            ],
        )

        # Financials for 688825: prior-year loss -> 扭亏为盈, pre_ipo disclosure label
        self.conn.executemany(
            """
            INSERT INTO fuyao_financial_statement (
                code, report_date, disclosure_date, fiscal_year, fiscal_period,
                operating_income, net_profit, parent_net_profit, basic_eps,
                act_cash_flow_net, capex_cash, dividends_paid_cash,
                roe_weighted, roe_deduct_weighted, net_profit_yoy, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("688825", "2026-09-30", "2026-10-31", 2026, "Q3", 2700e8, 1600e8, 1500e8, 5.0, 2500e8, 350e8, 20e8, 95.0, 90.0, 2600.77, now),
                ("688825", "2026-06-30", "2026-08-29", 2026, "Q2", 1500e8, 800e8, 780e8, 2.6, 1300e8, 200e8, 12e8, 80.0, 75.0, 3400.0, now),
                ("688825", "2026-03-31", "2026-07-09", 2026, "Q1", 500e8, 260e8, 250e8, 0.8, 420e8, 90e8, 5e8, 35.0, 30.0, 1600.0, now),
                ("688825", "2025-12-31", "2026-07-09", 2025, "Q4", 600e8, 25e8, 20e8, 0.1, 360e8, 490e8, 30e8, 3.8, 2.1, 120.0, now),
                ("688825", "2025-09-30", "2026-10-31", 2025, "Q3", 320e8, -40e8, -50e8, -0.2, 130e8, 360e8, 23e8, None, None, None, now),
            ],
        )

        # Financials for 601225: Q3 attribution drop >5pct (Q2 parent ratio 80%, Q3 merged +100e8 but parent +30e8 -> Q3 ratio drops to 63.33%!)
        self.conn.executemany(
            """
            INSERT INTO fuyao_financial_statement (
                code, report_date, disclosure_date, fiscal_year, fiscal_period,
                operating_income, net_profit, parent_net_profit, basic_eps,
                act_cash_flow_net, capex_cash, dividends_paid_cash,
                roe_weighted, roe_deduct_weighted, net_profit_yoy, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("601225", "2026-09-30", "2026-10-28", 2026, "Q3", 1200e8, 300e8, 190e8, 1.9, 400e8, 110e8, 90e8, 16.0, 9.41, 30.0, now),
                ("601225", "2026-06-30", "2026-08-28", 2026, "Q2", 800e8, 200e8, 160e8, 1.6, 200e8, 70e8, 80e8, 11.0, 6.20, 40.0, now),
                ("601225", "2026-03-31", "2026-04-25", 2026, "Q1", 400e8, 100e8, 80e8, 0.8, 100e8, 30e8, 1e8, 4.2, 3.80, -10.0, now),
                ("601225", "2025-12-31", "2026-04-25", 2025, "Q4", 1500e8, 220e8, 180e8, 2.0, 350e8, 170e8, 200e8, 17.8, 16.5, -20.0, now),
                # comparative disclosure (>180d after list_date 2014-01-28)
                ("601225", "2025-09-30", "2026-10-28", 2025, "Q3", 1100e8, 180e8, 146e8, 1.5, 280e8, 100e8, 170e8, 13.7, 12.1, -25.0, now),
            ],
        )

        # Financials for 688981 minimal
        self.conn.execute(
            "INSERT INTO fuyao_financial_statement (code, report_date, disclosure_date, fiscal_year, fiscal_period, operating_income, net_profit, parent_net_profit, basic_eps, act_cash_flow_net, capex_cash, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("688981", "2026-09-30", "2026-11-13", 2026, "Q3", 600e8, 80e8, 70e8, 0.9, 280e8, 290e8, now),
        )

        # Historical dividends for 601225 (FY2025 payout window [2025-07-01, 2026-06-30] = 0.039 + 0.909 = 0.948; EPS=2.0 -> 47.4%)
        self.conn.executemany(
            "INSERT INTO fuyao_corporate_action (code, ex_date, dividend_per_share, per_share_bonus, fetched_at) VALUES (?, ?, ?, ?, ?)",
            [
                ("601225", "2026-10-22", 0.058, 0.0, now),
                ("601225", "2026-06-25", 0.909, 0.0, now),
                ("601225", "2025-09-26", 0.039, 0.0, now),
                ("601225", "2025-06-25", 1.136, 0.0, now),
                ("601225", "2024-10-23", 0.109, 0.0, now),
                ("601225", "2024-06-28", 1.315, 0.0, now),
            ],
        )

        # Notice with interpretation text to verify boundary prefix
        self.conn.execute(
            "INSERT INTO fuyao_notice (seq, code, title, notice_date, notice_type, interpretation_text, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("n-v2-1", "601225", "陕西煤业：11月运营数据公告", "2026-12-05", "MONTHLY_REPORT", "当前PE 12.50倍，煤炭销量平稳。", now),
        )
        self.conn.commit()

        pub = publish_prod_brief(self.conn, codes, DEFAULT_BENCHMARKS, self.out_dir)
        md_text = Path(pub["md_path"]).read_text(encoding="utf-8")
        payload = json.loads(Path(pub["json_path"]).read_text(encoding="utf-8"))

        # Schema version & headings
        self.assertEqual(payload["schema_version"], "fuyao-prod-brief-v2")
        self.assertIn("# 生产级盘后投研数据底稿 v2（同花顺扶摇单一权威源）", md_text)
        self.assertIn("## 二、监控池组合风险与相关性矩阵", md_text)
        self.assertIn("## 三、个股权威事实档案", md_text)

        # Portfolio risk & high-correlation warning
        high_pairs = payload["portfolio_risk"]["high_corr_pairs"]
        self.assertEqual(len(high_pairs), 1)
        self.assertEqual(high_pairs[0]["code_a"], "688825")
        self.assertEqual(high_pairs[0]["code_b"], "688981")
        self.assertGreaterEqual(high_pairs[0]["corr_20d"], 0.70)
        self.assertIn("**高相关警告**：长鑫科技 与 中芯国际", md_text)

        # Valuation float cap, turnover, low-float warning on 688825
        s_cx = next(s for s in payload["stocks"] if s["basic"]["code"] == "688825")
        self.assertAlmostEqual(s_cx["valuation"]["float_market_cap"], 2000e8)
        self.assertAlmostEqual(s_cx["valuation"]["turnover_est_pct"], 5.0, places=2)
        self.assertLess(s_cx["valuation"]["implied_float_ratio_pct"], 20.0)
        self.assertIn("低流通盘提示", md_text)

        # Prior-year loss correction (no +2600.77%!) & pre_ipo / comparative labels
        self.assertNotIn("+2600.77%", md_text)
        self.assertIn("扭亏为盈", md_text)
        self.assertIn("招股期(2026-10-31)", md_text)
        self.assertIn("比较期(2026-10-28)", md_text)
        self.assertIn("分红及付息支付", md_text)
        self.assertIn("自由现金流 = 经营现金流净额 − 购建长期资产付现", md_text)

        # Single-quarter decomposition & attribution drop alert for 601225
        s_coal = next(s for s in payload["stocks"] if s["basic"]["code"] == "601225")
        q_list = s_coal["quarterly_financials"]
        self.assertEqual(q_list[0]["label"], "2026Q3")
        self.assertAlmostEqual(q_list[0]["operating_income"], 400e8)
        self.assertAlmostEqual(q_list[0]["net_profit"], 100e8)
        self.assertAlmostEqual(q_list[0]["parent_net_profit"], 30e8)
        self.assertAlmostEqual(q_list[0]["minority_net_profit"], 70e8)
        self.assertAlmostEqual(q_list[0]["parent_ratio_pct"], 30.0)
        self.assertAlmostEqual(q_list[0]["fcf_balance"], 160e8)  # (400-200) - (110-70)
        # Q2 had net_profit=100, parent=80 (80%); Q3 has net_profit=100 (merged_inc=0) -> adjust Q3?
        # Here 601225 Q2 parent ratio=80%, Q3 parent ratio=30% (merged_inc=0, so no alert for 601225 because merged_inc must be > 0).
        self.assertNotIn("2026Q3 归母占比由 80.00%", md_text)

        # Dividend annual history & last FY payout ratio
        self.assertEqual(len(s_coal["dividends"]["annual_history"]), 3)
        self.assertTrue(s_coal["dividends"]["annual_history"][0]["partial"])
        self.assertAlmostEqual(s_coal["dividends"]["last_fiscal_year_payout"]["dps"], 0.948, places=3)
        self.assertAlmostEqual(s_coal["dividends"]["last_fiscal_year_payout"]["payout_ratio_pct"], 47.4, places=1)
        self.assertIn("上一财年(2025)估算分红率 **47.4%**", md_text)

        # Notice summary boundary prefix
        self.assertIn("上游官方摘要（历史时点，价格与估值以当日快照及一手报价为准）：当前PE 12.50倍", md_text)

        # Defense-in-depth: Q1/Q3 roe_deduct_weighted forced to None / — even if DB holds stale values
        coal_fin_map = {f["report_date"]: f["roe_deduct_weighted"] for f in s_coal["financials"]}
        self.assertIsNone(coal_fin_map["2026-09-30"])
        self.assertIsNone(coal_fin_map["2026-03-31"])
        self.assertAlmostEqual(coal_fin_map["2026-06-30"], 6.20)
        self.assertAlmostEqual(coal_fin_map["2025-12-31"], 16.50)
        self.assertNotIn("| 9.41% |", md_text)
        self.assertIn("扣非ROE仅在半年报(06-30)/年报(12-31)披露，扶摇在Q1/Q3静默沿用上期值，本底稿已拦截置为—。", md_text)

        # Now bump 601225 Q3 cumulative net_profit to 350e8 (Q3 merged=150e8 > Q2 100e8, parent=30e8 -> ratio=20% < 80%) to verify attribution alert triggers!
        self.conn.execute(
            "UPDATE fuyao_financial_statement SET net_profit=350e8 WHERE code='601225' AND report_date='2026-09-30'"
        )
        self.conn.commit()
        pub2 = publish_prod_brief(self.conn, codes, DEFAULT_BENCHMARKS, self.out_dir)
        md_text2 = Path(pub2["md_path"]).read_text(encoding="utf-8")
        self.assertIn("> **利润归属提示**：2026Q3 归母占比由 80.00% 降至 20.00%，单季新增合并净利中归母占比 -100.00%。", md_text2)

    def test_is_a_share_trading_day_and_cli_skip_non_trading_day(self):
        from datetime import date
        from unittest import mock

        sys.path.insert(0, str(ROOT))
        import fuyao_prod_sync

        def handler(url, params, headers):
            if url.endswith("/api/a-share/calendar/trading-days"):
                s = params.get("start_date")
                if s == "20261223":
                    return FakeResponse(200, {"code": 0, "message": "success", "data": {
                        "timestamp": 1798033000000,
                        "item": [{"date_ms": 1797955200000, "date": "20261223"}],
                    }})
                return FakeResponse(200, {"code": 0, "message": "success", "data": {
                    "timestamp": 1798033000000,
                    "item": [],
                }})
            raise AssertionError(f"Unexpected non-calendar URL called: {url}")

        session = FakeSession(handler)
        client = FuyaoClient("test-key", session=session, sleep_fn=lambda _: None)

        self.assertTrue(is_a_share_trading_day(client, "2026-12-23"))
        self.assertTrue(is_a_share_trading_day(client, date(2026, 12, 23)))
        self.assertFalse(is_a_share_trading_day(client, "2026-10-01"))
        self.assertFalse(is_a_share_trading_day(client, date(2026, 10, 1)))

        # Verify fuyao_prod_sync.main skips non-trading day cleanly with exit code 0
        self.out_dir.mkdir(parents=True, exist_ok=True)
        existing_report = self.out_dir / "stock_analysis_report_20261223.md"
        sentinel = "# EXISTING VALID REPORT\n不得覆盖\n"
        existing_report.write_bytes(sentinel.encode("utf-8"))

        cli_session = FakeSession(handler)
        cli_client = FuyaoClient("test-key", session=cli_session, sleep_fn=lambda _: None)
        fake_now = mock.Mock()
        fake_now.date.return_value = date(2026, 10, 1)

        with mock.patch.object(fuyao_prod_sync, "load_api_key", return_value="test-key"), \
             mock.patch.object(fuyao_prod_sync, "load_base_url", return_value="https://fuyao.aicubes.cn"), \
             mock.patch.object(fuyao_prod_sync, "FuyaoClient", return_value=cli_client), \
             mock.patch.object(fuyao_prod_sync, "datetime") as mock_dt:
            mock_dt.now.return_value = fake_now
            rc = fuyao_prod_sync.main([
                "--skip-non-trading-day",
                "--db", str(self.db_path),
                "--out-dir", str(self.out_dir),
            ])

        self.assertEqual(rc, 0)
        self.assertEqual(len(cli_session.calls), 1)
        self.assertTrue(cli_session.calls[0][0].endswith("/api/a-share/calendar/trading-days"))
        self.assertEqual(existing_report.read_bytes(), sentinel.encode("utf-8"))


if __name__ == "__main__":
    unittest.main()
