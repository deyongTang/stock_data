import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from astock.sources.futu import FutuApiError, FutuPermissionError
from astock.sources.futu_enrich import load_futu_context, sync_futu_enrichment
from astock.sources.fuyao_prod import DEFAULT_BENCHMARKS, init_prod_db, publish_prod_brief


class FakeFutuClient:
    def __init__(
        self,
        *,
        snapshots=None,
        capital_flows=None,
        chips=None,
        consensus=None,
        stock_connect=None,
        errors=None,
    ):
        self._snapshots = snapshots
        self._capital_flows = capital_flows or {}
        self._chips = chips or {}
        self._consensus = consensus or {}
        self._stock_connect = stock_connect or {}
        self._errors = errors or {}

    def _maybe_raise(self, key: str):
        err = self._errors.get(key)
        if err is not None:
            raise err

    def get_snapshot(self, symbols):
        self._maybe_raise("snapshot")
        return self._snapshots

    def get_capital_flow_history(self, symbol, period_type="DAY", start=None, end=None, count=10, next_time=None):
        self._maybe_raise(f"capital_flow:{symbol}")
        return self._capital_flows.get(symbol, {"flow_list": []})

    def get_chip_distribution(self, symbol, date=None, count=1, ktype=2):
        self._maybe_raise(f"chip:{symbol}")
        return self._chips.get(symbol, {"items": []})

    def get_stock_connect_flow(self, symbol):
        self._maybe_raise(f"stock_connect:{symbol}")
        return self._stock_connect.get(symbol, {})

    def get_analyst_consensus(self, symbol):
        self._maybe_raise(f"consensus:{symbol}")
        return self._consensus.get(symbol, {})


class FutuEnrichTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "var" / "fuyao_prod.db"
        self.out_dir = Path(self.tmp.name) / "reports" / "prod"
        self.conn = init_prod_db(self.db_path)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _seed_fuyao_base(self, as_of: str = "2026-12-23"):
        now = "2026-12-23 16:00:00"
        self.conn.executemany(
            "INSERT INTO fuyao_stock_basic (code, thscode, name, market, industry_code, industry_name, list_date, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("688825", "688825.SH", "长鑫科技", "上交所", "881121.TI", "半导体", "2026-07-27", now),
                ("688981", "688981.SH", "中芯国际", "上交所", "881121.TI", "半导体", "2020-07-16", now),
            ],
        )
        self.conn.executemany(
            """
            INSERT INTO fuyao_daily_quote (
                code, trade_date, open, close, high, low,
                volume_shares, volume_lots, amount_yuan,
                change, pct_change, amplitude, adjust, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("688825", as_of, 38.0, 38.2, 39.0, 37.8, 1e8, 1e6, 38.2e8, 0.2, 0.5, 3.1, "forward", now),
                ("688981", as_of, 110.0, 111.6, 112.0, 109.5, 4e7, 4e5, 44.6e8, 1.6, 1.45, 2.3, "forward", now),
            ],
        )
        self.conn.executemany(
            "INSERT INTO fuyao_valuation_snapshot (code, trade_date, quote_time, close, pe_ttm, pe_mrq, pb_mrq, ps_ttm, pcf_ttm, float_market_cap, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("688825", as_of, "20261223150000", 38.2, 18.6, 14.7, 10.1, 8.7, 9.3, 1500e8, now),
                ("688981", as_of, "20261223150000", 111.6, 110.0, 98.0, 5.5, 8.8, 25.0, 2200e8, now),
            ],
        )
        self.conn.executemany(
            """
            INSERT INTO fuyao_financial_statement (
                code, report_date, disclosure_date, fiscal_year, fiscal_period,
                operating_income, net_profit, parent_net_profit, basic_eps,
                act_cash_flow_net, capex_cash, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("688825", "2026-09-30", "2026-10-31", 2026, "Q3", 2690e8, 1400e8, 1320e8, 4.0, 2500e8, 370e8, now),
                ("688981", "2026-09-30", "2026-11-13", 2026, "Q3", 600e8, 80e8, 70e8, 0.9, 280e8, 290e8, now),
                ("688981", "2025-12-31", "2026-03-27", 2025, "Q4", 670e8, 60e8, 50e8, 0.65, 200e8, 599e8, now),
                ("688981", "2025-09-30", "2026-11-13", 2025, "Q3", 495e8, 45e8, 38e8, 0.48, 123e8, 422e8, now),
            ],
        )
        for b_ths, b_name in DEFAULT_BENCHMARKS:
            self.conn.execute(
                "INSERT INTO fuyao_index_quote (thscode, index_name, trade_date, open, close, high, low, volume, amount_yuan, pct_change, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (b_ths, b_name, as_of, 4000.0, 4010.0, 4020.0, 3990.0, 1e8, 2e11, 0.25, now),
            )
        # Seed a Fuyao dividend row for 688825 to ensure Futu never overwrites it
        self.conn.execute(
            "INSERT INTO fuyao_corporate_action (code, ex_date, dividend_per_share, per_share_bonus, fetched_at) VALUES (?, ?, ?, ?, ?)",
            ("688825", "2026-10-10", 0.50, 0.0, now),
        )
        self.conn.commit()

    def test_sync_idempotency_zero_as_missing_and_partial_error_isolation(self):
        client = FakeFutuClient(
            snapshots={
                "snapshot_list": [
                    {
                        "code": "SH.688825",
                        "name": "长鑫科技",
                        "data_date": "2026-12-23",
                        "last_price": 38.2,
                        "issued_shares": 0,            # 0-as-missing -> None
                        "outstanding_shares": 0,       # 0-as-missing -> None
                        "turnover_rate": 0,            # 0-as-missing -> None
                        "close_price_5day": 0,         # 0-as-missing -> None
                        "pe_ttm_ratio": 0,             # 0-as-missing -> None
                        "dividend_lfy": 0,
                        "dividend_lfy_ratio": 0,
                    },
                    {
                        "code": "SH.688981",
                        "name": "中芯国际",
                        "data_date": "2026-12-23",
                        "last_price": 111.6,
                        "issued_shares": 8562503696,
                        "outstanding_shares": 1997288000,
                        "total_market_val": 9555e8,
                        "circular_market_val": 2229e8,
                        "turnover_rate": 2.01,
                        "pe_ttm_ratio": -15.4,         # negative PE preserved!
                    },
                ]
            },
            capital_flows={
                "SH.688825": {
                    "flow_list": [
                        {
                            "capital_flow_item_time": "2026-12-23",
                            "in_flow": 5e8,
                            "main_in_flow": 3e8,
                            "super_in_flow": 2e8,
                            "big_in_flow": 1e8,
                            "mid_in_flow": -0.5e8,
                            "sml_in_flow": -2.5e8,
                            "main_deal_ratio": 0.3457,
                            "acc_main_in_flow": 8e8,
                        }
                    ]
                },
                "SH.688981": {"flow_list": []},
            },
            chips={
                "SH.688981": {
                    "items": [
                        {
                            "timestamp": 1797955200,  # 2026-12-23 00:00:00 +08:00
                            "current_price": "111.60",
                            "avg_cost": "105.20",
                            "high_avg_cost": "120.50",
                            "low_avg_cost": "98.30",
                            "profit_ratio": "92.75",
                            "seventy_begin": "100.00",
                            "seventy_end": "115.00",
                            "ninety_begin": "92.00",
                            "ninety_end": "125.00",
                            "interval_overlap": "88.40",
                            "interpretation": "筹码集中",
                        }
                    ]
                }
            },
            consensus={
                "SH.688981": {
                    "update_time_str": "2026-12-22",
                    "rating": 4,
                    "total": 20,
                    "strong_buy": 50,
                    "buy": 30,
                    "hold": 20,
                    "average": 133.92,
                    "highest": 160.0,
                    "lowest": 95.0,
                    "num_of_target_analysts": 18,
                }
            },
            errors={
                "chip:SH.688825": FutuPermissionError("no chip permission", ret_code=-12009),
                "consensus:SH.688825": FutuApiError("unsupported", ret_code=-8),
            },
        )

        with self.conn:
            s1 = sync_futu_enrichment(
                self.conn,
                client,
                ["688825", "688981"],
                ah_pairs={"688981": "HK.00981"},
                as_of="2026-12-23",
            )
            # Re-run to verify idempotent upserts
            s2 = sync_futu_enrichment(
                self.conn,
                client,
                ["688825", "688981"],
                ah_pairs={"688981": "HK.00981"},
                as_of="2026-12-23",
            )

        self.assertEqual(s1["snapshots"], 2)
        self.assertEqual(s1["capital_flows"], 1)
        self.assertEqual(s1["chips"], 1)
        self.assertEqual(s1["consensus"], 1)
        self.assertEqual(len(s1["errors"]), 2)
        self.assertEqual(s2["snapshots"], 2)

        # Verify zero-as-missing & negative PE preservation
        r_cx = self.conn.execute(
            "SELECT issued_shares, outstanding_shares, turnover_rate, close_price_5day, pe_ttm_ratio FROM futu_quote_snapshot WHERE symbol='SH.688825'"
        ).fetchone()
        for col in ("issued_shares", "outstanding_shares", "turnover_rate", "close_price_5day", "pe_ttm_ratio"):
            self.assertIsNone(r_cx[col], f"{col} should be None when upstream is 0")

        r_smic = self.conn.execute(
            "SELECT pe_ttm_ratio FROM futu_quote_snapshot WHERE symbol='SH.688981'"
        ).fetchone()
        self.assertAlmostEqual(r_smic["pe_ttm_ratio"], -15.4)

    def test_ah_exact_math_and_v3_brief_and_v2_fallback(self):
        self._seed_fuyao_base(as_of="2026-12-23")
        ah_pairs = {"688981": "HK.00981"}
        overseas_peers = [
            {"symbol": "US.MU", "name": "美光科技", "role": "存储/DRAM海外映射"},
        ]

        # First verify graceful v2 fallback when futu_* tables are empty
        pub_v2 = publish_prod_brief(
            self.conn,
            ["688825", "688981"],
            DEFAULT_BENCHMARKS,
            self.out_dir,
            ah_pairs=ah_pairs,
            overseas_peers=overseas_peers,
        )
        md_v2 = Path(pub_v2["md_path"]).read_text(encoding="utf-8")
        js_v2 = json.loads(Path(pub_v2["json_path"]).read_text(encoding="utf-8"))
        self.assertEqual(js_v2["schema_version"], "fuyao-prod-brief-v2")
        self.assertIn("# 生产级盘后投研数据底稿 v2", md_v2)
        self.assertIn("主力资金流", md_v2)
        self.assertNotIn("cross_market", js_v2)

        # Now sync Futu data including exact 688981 + HK.00981 + FX.HKDCNH + US.MU
        client = FakeFutuClient(
            snapshots={
                "snapshot_list": [
                    {
                        "code": "SH.688825",
                        "name": "长鑫科技",
                        "data_date": "2026-12-23",
                        "last_price": 38.2,
                        "issued_shares": 10000000000,
                        "outstanding_shares": 1200000000,  # 12% < 20% -> low float warning!
                        "total_market_val": 3820e8,
                        "circular_market_val": 458.4e8,
                        "turnover_rate": 8.33,
                    },
                    {
                        "code": "SH.688981",
                        "name": "中芯国际",
                        "data_date": "2026-12-23",
                        "last_price": 111.6,
                        "issued_shares": 8562503696,
                        "outstanding_shares": 1997288000,
                        "total_market_val": 9555.75e8,
                        "circular_market_val": 2228.97e8,
                        "turnover_rate": 2.00,
                    },
                    {
                        "code": "HK.00981",
                        "name": "中芯国际(HK)",
                        "data_date": "2026-12-23",
                        "last_price": 44.48,
                        "outstanding_shares": 6014727714,
                    },
                    {
                        "code": "FX.HKDCNH",
                        "data_date": "2026-12-23",
                        "last_price": 0.85642,
                    },
                    {
                        "code": "FX.USDCNH",
                        "data_date": "2026-12-23",
                        "last_price": 7.12345,
                    },
                    {
                        "code": "US.MU",
                        "name": "Micron",
                        "data_date": "2026-12-23",
                        "last_price": 110.0,
                        "prev_close_price": 100.0,
                        "close_price_5day": 105.0,
                        "close_price_20day": 95.0,
                        "close_price_60day": 88.0,
                        "pe_ttm_ratio": 18.5,
                    },
                ]
            },
            capital_flows={
                "SH.688825": {
                    "flow_list": [
                        {
                            "capital_flow_item_time": "2026-12-23",
                            "in_flow": 5.0e8,
                            "main_in_flow": 3.2e8,
                            "super_in_flow": 2.1e8,
                            "big_in_flow": 1.1e8,
                            "mid_in_flow": -0.6e8,
                            "sml_in_flow": -2.6e8,
                            "main_deal_ratio": 0.3457,
                        },
                        {
                            "capital_flow_item_time": "2026-12-22",
                            "main_in_flow": 1.8e8,
                        },
                    ]
                }
            },
            chips={
                "SH.688825": {
                    "items": [
                        {
                            "timestamp": 1797955200,
                            "current_price": "38.20",
                            "avg_cost": "35.10",
                            "high_avg_cost": "41.20",
                            "low_avg_cost": "33.00",
                            "profit_ratio": "92.75",
                            "seventy_begin": "34.00",
                            "seventy_end": "40.50",
                            "ninety_begin": "32.50",
                            "ninety_end": "45.00",
                            "interval_overlap": "76.12",
                        }
                    ]
                }
            },
            consensus={
                "SH.688981": {
                    "update_time_str": "2026-12-22",
                    "rating": 4,
                    "total": 20,
                    "strong_buy": 45,
                    "buy": 35,
                    "hold": 20,
                    "average": 133.92,
                    "highest": 160.0,
                    "lowest": 95.0,
                    "num_of_target_analysts": 18,
                },
                "HK.00981": {
                    "average": 52.0,
                    "highest": 65.0,
                    "lowest": 40.0,
                    "num_of_target_analysts": 15,
                },
                "US.MU": {
                    "average": 132.0,
                    "num_of_target_analysts": 28,
                },
            },
            stock_connect={
                "HK.00981": {
                    "latest_daily_data": 1,
                    "day": {"shares": 5000000, "amount": "220000000", "rank": 2},
                    "week": {"shares": 12000000, "amount": "540000000", "rank": 0},
                }
            },
        )

        with self.conn:
            sync_futu_enrichment(
                self.conn,
                client,
                ["688825", "688981"],
                ah_pairs=ah_pairs,
                overseas_peers=overseas_peers,
                as_of="2026-12-23",
            )

        # Verify exact A+H math directly in context
        ctx = load_futu_context(
            self.conn,
            ["688825", "688981"],
            "2026-12-23",
            ah_pairs=ah_pairs,
            overseas_peers=overseas_peers,
            a_prices={"688825": 38.2, "688981": 111.6},
        )
        ah = ctx["stocks"]["688981"]["ah_pair"]
        expected_hk_cny = 44.48 * 0.85642
        expected_prem = (111.6 / expected_hk_cny - 1.0) * 100.0
        expected_a_shares = 8562503696 - 6014727714
        expected_mcap = expected_a_shares * 111.6 + 6014727714 * expected_hk_cny
        self.assertAlmostEqual(ah["hk_price_cny"], expected_hk_cny, places=6)
        self.assertAlmostEqual(ah["ah_premium_pct"], round(expected_prem, 2), places=2)
        self.assertEqual(ah["a_shares"], expected_a_shares)
        self.assertAlmostEqual(ah["ah_total_mcap_cny"], expected_mcap, places=2)
        self.assertIsNone(ah["stock_connect"]["week_rank"])  # 0 -> None

        # Publish v3 brief
        pub_v3 = publish_prod_brief(
            self.conn,
            ["688825", "688981"],
            DEFAULT_BENCHMARKS,
            self.out_dir,
            ah_pairs=ah_pairs,
            overseas_peers=overseas_peers,
        )
        md_v3 = Path(pub_v3["md_path"]).read_text(encoding="utf-8")
        js_v3 = json.loads(Path(pub_v3["json_path"]).read_text(encoding="utf-8"))

        self.assertEqual(js_v3["schema_version"], "fuyao-futu-prod-brief-v3")
        self.assertIn("# 生产级盘后投研数据底稿 v3（同花顺扶摇主源 + 富途 OpenAPI 增量补充）", md_v3)
        self.assertNotIn("主力资金流、扣非归母", md_v3)
        self.assertIn("北向个股日频资金流", md_v3)
        self.assertIn("### 跨市场海外映射与汇率快照（富途原生）", md_v3)
        self.assertIn("`FX.HKDCNH` **0.85642**", md_v3)
        self.assertIn("美光科技", md_v3)
        self.assertIn("132.00 (+20.00%)", md_v3)

        # Verify native float ratio & low-float warning on 688825
        self.assertIn("流通股本占比 **12.00%**（富途原生）", md_v3)
        self.assertIn("低流通盘提示", md_v3)
        # Verify main_deal_ratio multiplied by 100 once (34.57%), profit_ratio NOT multiplied by 100 (92.75%)
        self.assertIn("注：美股与汇率在晚间同步时可能处于盘中/连续报价，数据为拉取时点快照。", md_v3)
        self.assertIn("主力成交占比 34.57%", md_v3)
        self.assertIn("获利比例 **92.75%**", md_v3)
        self.assertNotIn("9275.00%", md_v3)
        # Verify Fuyao dividend preserved (0.500元)
        self.assertIn("每股现金分红 **0.500元**", md_v3)

        # Verify A+H section & joint PE-TTM (ttm_parent_np = 70 + 50 - 38 = 82e8)
        s_smic = next(s for s in js_v3["stocks"] if s["basic"]["code"] == "688981")
        expected_ah_pe = round(expected_mcap / 82e8, 2)
        self.assertAlmostEqual(s_smic["futu_enrichment"]["ah_pair"]["ah_pe_ttm"], expected_ah_pe, places=2)
        self.assertIn(f"A/H 溢价率 **{expected_prem:+.2f}%**", md_v3)
        self.assertIn("南向净流入：日+2.20亿(第2名) / 周+5.40亿（富途通道统计，非当日十大活跃榜，可能滞后1交易日）", md_v3)
        # Analyst consensus upside: 133.92 / 111.6 - 1 = +20.00%
        self.assertIn("目标价均值 **133.92**（隐含空间 **+20.00%**", md_v3)
        # Verify v2 had no daily_delta
        self.assertNotIn("## 〇、今日边际变化速览", md_v2)
        self.assertNotIn("daily_delta", js_v2)

    def test_daily_delta_chip_delta_tags_and_quiet_day(self):
        self._seed_fuyao_base(as_of="2026-12-23")
        now = "2026-12-23 16:00:00"
        # Add prior day quotes (2026-12-22): 688825 big move (+5.2%) & 52w extreme (close==high); 688981 mild (+1.45%)
        self.conn.executemany(
            """
            INSERT INTO fuyao_daily_quote (
                code, trade_date, open, close, high, low,
                volume_shares, volume_lots, amount_yuan,
                change, pct_change, amplitude, adjust, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                ("688825", "2026-12-22", 36.0, 36.3, 37.0, 35.8, 8e7, 8e5, 29.0e8, 0.3, 0.8, 3.0, "forward", now),
                ("688981", "2026-12-22", 109.0, 110.0, 111.0, 108.5, 4e7, 4e5, 44.6e8, 1.0, 0.9, 2.2, "forward", now),
            ],
        )
        # Update 688825 2026-12-23 pct_change=5.23, close=39.0 (==high -> 100% 52w extreme)
        self.conn.execute(
            "UPDATE fuyao_daily_quote SET close=39.0, high=39.0, pct_change=5.23, amount_yuan=38.2e8 WHERE code='688825' AND trade_date='2026-12-23'"
        )
        # Add new notice, news, anomaly for 688825
        self.conn.execute(
            "INSERT INTO fuyao_notice (seq, code, title, notice_date, fetched_at) VALUES (?, ?, ?, ?, ?)",
            ("seq-new-1", "688825", "长鑫科技：重大公告", "2026-12-23", now),
        )
        self.conn.execute(
            "INSERT INTO fuyao_stock_news (url, code, title, publish_time, fetched_at) VALUES (?, ?, ?, ?, ?)",
            ("https://example.com/n1", "688825", "长鑫科技发布新品", "2026-12-23 14:30:00", now),
        )
        self.conn.execute(
            "INSERT INTO fuyao_stock_anomaly (code, trade_date, tag_name, analysis_content, fetched_at) VALUES (?, ?, ?, ?, ?)",
            ("688825", "2026-12-23", "大涨", "存储板块走强", now),
        )
        # Two days of chip distribution for 688825 (17.97 -> 15.67 = -2.30pp)
        self.conn.executemany(
            """
            INSERT INTO futu_chip_distribution (symbol, trade_date, current_price, avg_cost, profit_ratio, fetched_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                ("SH.688825", "2026-12-22", 36.3, 38.0, 17.97, now),
                ("SH.688825", "2026-12-23", 39.0, 38.2, 15.67, now),
            ],
        )
        # Capital flow >= 1e8 for 688825
        self.conn.execute(
            "INSERT INTO futu_capital_flow (symbol, trade_date, main_in_flow, fetched_at) VALUES (?, ?, ?, ?)",
            ("SH.688825", "2026-12-23", -2.5e8, now),
        )
        self.conn.commit()

        pub = publish_prod_brief(self.conn, ["688825", "688981"], DEFAULT_BENCHMARKS, self.out_dir)
        md = Path(pub["md_path"]).read_text(encoding="utf-8")
        js = json.loads(Path(pub["json_path"]).read_text(encoding="utf-8"))

        # Section order: ## 〇 appears before ## 一
        idx_zero = md.index("## 〇、今日边际变化速览（`2026-12-23` vs `2026-12-22`）")
        idx_one = md.index("## 一、市场宽基基准对照")
        self.assertLess(idx_zero, idx_one)
        self.assertIn("15.67% (-2.30pp)", md)
        self.assertIn("**重点关注**：长鑫科技(", md)
        self.assertIn("常规波动", md)  # 688981

        items = {it["code"]: it for it in js["daily_delta"]["items"]}
        cx = items["688825"]
        self.assertEqual(js["daily_delta"]["prev_trade_date"], "2026-12-22")
        self.assertAlmostEqual(cx["profit_ratio_delta_pct"], -2.30, places=2)
        self.assertEqual(cx["new_notices_cnt"], 1)
        self.assertEqual(cx["new_news_cnt"], 1)
        self.assertEqual(
            set(cx["event_tags"]),
            {"大幅波动", "新官方公告", "盘面异动", "主力资金≥1亿", "52周极值区"},
        )
        self.assertEqual(items["688981"]["event_tags"], [])

        # Also verify chip context exposes prev_trade_date & profit_ratio_delta_pct
        chip_ctx = js["stocks"][0]["futu_enrichment"]["chip"]
        self.assertEqual(chip_ctx["prev_trade_date"], "2026-12-22")
        self.assertAlmostEqual(chip_ctx["profit_ratio_delta_pct"], -2.30, places=2)

        # Quiet day: remove triggers so no stock has event_tags
        self.conn.execute("DELETE FROM fuyao_notice")
        self.conn.execute("DELETE FROM fuyao_stock_anomaly")
        self.conn.execute("DELETE FROM futu_capital_flow")
        self.conn.execute("UPDATE fuyao_daily_quote SET open=36.3, low=36.0, close=36.5, high=39.0, pct_change=0.55 WHERE code='688825' AND trade_date='2026-12-23'")
        self.conn.commit()
        pub_q = publish_prod_brief(self.conn, ["688825", "688981"], DEFAULT_BENCHMARKS, self.out_dir)
        md_q = Path(pub_q["md_path"]).read_text(encoding="utf-8")
        self.assertIn("今日监控池无显著单日事件触发（常规波动）；A 线如无赔率边际变化，允许输出「持有/观望不动」。", md_q)


if __name__ == "__main__":
    unittest.main()
