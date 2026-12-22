import contextlib
import io
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
import sys
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "legacy"))
import audit_daily_quote_lineage
import fetch_daily
import fetch_daily_tx
import fetch_enrich


@contextlib.contextmanager
def conn_at(path):
    conn = sqlite3.connect(path); conn.row_factory = sqlite3.Row
    try:
        yield conn; conn.commit()
    finally: conn.close()


class DailyQuoteLineageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.db = Path(self.temp.name) / "q.db"
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            c.executescript((ROOT / "schema.sql").read_text())
    def tearDown(self): self.temp.cleanup()

    def seed_stock(self, code="600000"):
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("INSERT INTO stock_basic(code,name) VALUES (?,?)", (code, "测试股份"))

    @staticmethod
    def tx_frame():
        return pd.DataFrame({
            "date": ["2026-01-02", "2026-01-05"],
            "open": [10, 11], "close": [10, 11], "high": [11, 12],
            "low": [9, 10], "amount": [1, 2],
        })

    @staticmethod
    def em_frame():
        return pd.DataFrame({
            "日期": ["2026-01-05"], "开盘": [11.0], "收盘": [11.0],
            "最高": [12.0], "最低": [10.0], "成交量": [2.0],
            "成交额": [2200.0], "振幅": [20.0], "涨跌幅": [10.0],
            "涨跌额": [1.0], "换手率": [1.5],
        })

    @staticmethod
    def snapshot(amount_wan=1.0, turnover_pct=2.0):
        return {"600000": {
            "name": "测试股份", "price": 11.0, "last_close": 10.0,
            "open": 11.0, "volume": 2.0, "date": "20260105150000",
            "change": 1.0, "pct_change": 10.0, "high": 12.0, "low": 10.0,
            "amount_wan": amount_wan, "turnover_pct": turnover_pct,
            "pe_ttm": 12.0, "amplitude": 20.0, "mcap_yi": 10.0,
            "float_mcap_yi": 8.0, "pb": 1.2,
        }}

    def test_tx_single_request_uses_prior_context_but_writes_only_target(self):
        frame = self.tx_frame()
        with mock.patch.object(fetch_daily_tx, "_fetch_qfq_history", return_value=frame) as request, \
             mock.patch.object(fetch_daily_tx, "get_conn", lambda: conn_at(self.db)):
            self.assertEqual(fetch_daily_tx.fetch_daily_tx_for_code("600000", "20260105", "20260105"), 1)
        self.assertEqual(request.call_count, 1)
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            quote=c.execute("SELECT change,pct_change,amplitude FROM daily_quote").fetchone()
            lineage=c.execute("SELECT previous_trade_date,derived_status,price_adjustment FROM daily_quote_lineage").fetchone()
        self.assertEqual(quote, (1.0,10.0,20.0)); self.assertEqual(lineage, ("2026-01-02","derived_from_prior_close","qfq"))

    def test_tx_without_prior_close_records_explicit_missing_status(self):
        frame = pd.DataFrame({"date":["2026-01-05"], "open":[11], "close":[11], "high":[12], "low":[10], "amount":[2]})
        with mock.patch.object(fetch_daily_tx, "_fetch_qfq_history", return_value=frame), \
             mock.patch.object(fetch_daily_tx, "get_conn", lambda: conn_at(self.db)):
            fetch_daily_tx.fetch_daily_tx_for_code("600000", "20260105", "20260105")
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(c.execute("SELECT derived_status FROM daily_quote_lineage").fetchone()[0], "missing_prior_close")

    def test_qfq_adapter_makes_exactly_one_http_request_across_years(self):
        response = mock.Mock()
        response.json.return_value = {"data": {"sh600000": {"qfqday": [["2025-12-31", "10", "10", "10", "10", "1"]]}}}
        with mock.patch.object(fetch_daily_tx.requests, "get", return_value=response) as get:
            frame = fetch_daily_tx._fetch_qfq_history("sh600000", "20241201", "20260105")
        self.assertEqual(get.call_count, 1)
        self.assertEqual(frame.iloc[0]["date"], "2025-12-31")

    def test_eastmoney_history_registers_all_field_groups(self):
        self.seed_stock()
        with mock.patch.object(fetch_daily.ak, "stock_zh_a_hist", return_value=self.em_frame()), \
             mock.patch.object(fetch_daily, "get_conn", lambda: conn_at(self.db)):
            self.assertEqual(fetch_daily.fetch_daily_for_code("600000", "20260105", "20260105"), 1)
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            quote = c.execute("SELECT close,amount,turnover FROM daily_quote").fetchone()
            lineage = c.execute("""SELECT ohlcv_source,price_adjustment,derived_source,
                derived_status,amount_turnover_source FROM daily_quote_lineage""").fetchone()
        self.assertEqual(quote, (11.0, 2200.0, 1.5))
        self.assertEqual(lineage, (
            "东方财富历史 qfq", "qfq", "东方财富历史 qfq", "native", "东方财富历史 qfq"
        ))

    def test_snapshot_updates_only_amount_turnover_and_preserves_lineage(self):
        self.seed_stock()
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("""INSERT INTO daily_quote
                (code,trade_date,open,close,high,low,volume,amount,amplitude,pct_change,change,turnover)
                VALUES ('600000','2026-01-05',11,11,12,10,2,100,20,10,1,0.5)""")
            c.execute("""INSERT INTO daily_quote_lineage
                (code,trade_date,ohlcv_source,price_adjustment,derived_source,previous_trade_date,derived_status)
                VALUES ('600000','2026-01-05','腾讯历史 qfq','qfq','腾讯历史 qfq','2026-01-02','derived_from_prior_close')""")
        with mock.patch.object(fetch_enrich, "tencent_quote", return_value=self.snapshot()), \
             mock.patch.object(fetch_enrich, "get_conn", lambda: conn_at(self.db)):
            fetch_enrich.enrich_basic_and_quote(["600000"])
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            quote = c.execute("""SELECT open,close,high,low,volume,amount,amplitude,
                pct_change,change,turnover FROM daily_quote""").fetchone()
            lineage = c.execute("""SELECT ohlcv_source,derived_source,previous_trade_date,
                amount_turnover_source FROM daily_quote_lineage""").fetchone()
        self.assertEqual(quote, (11.0, 11.0, 12.0, 10.0, 2.0, 10000.0, 20.0, 10.0, 1.0, 2.0))
        self.assertEqual(lineage, ("腾讯历史 qfq", "腾讯历史 qfq", "2026-01-02", "腾讯 qt.gtimg.cn"))

    def test_snapshot_does_not_create_daily_quote(self):
        self.seed_stock()
        with mock.patch.object(fetch_enrich, "tencent_quote", return_value=self.snapshot()), \
             mock.patch.object(fetch_enrich, "get_conn", lambda: conn_at(self.db)):
            fetch_enrich.enrich_basic_and_quote(["600000"])
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM daily_quote").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT count(*) FROM daily_quote_lineage").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT count(*) FROM market_snapshot").fetchone()[0], 1)

    def test_incomplete_snapshot_does_not_erase_amount_or_claim_lineage(self):
        self.seed_stock()
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("""INSERT INTO daily_quote(code,trade_date,amount,turnover)
                VALUES ('600000','2026-01-05',100,0.5)""")
        with mock.patch.object(fetch_enrich, "tencent_quote", return_value=self.snapshot(turnover_pct=None)), \
             mock.patch.object(fetch_enrich, "get_conn", lambda: conn_at(self.db)):
            fetch_enrich.enrich_basic_and_quote(["600000"])
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(c.execute("SELECT amount,turnover FROM daily_quote").fetchone(), (100.0, 0.5))
            self.assertEqual(c.execute("SELECT count(*) FROM daily_quote_lineage").fetchone()[0], 0)

    def test_lineage_failure_rolls_back_quote_write(self):
        self.seed_stock()
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("""CREATE TRIGGER reject_lineage BEFORE INSERT ON daily_quote_lineage
                BEGIN SELECT RAISE(ABORT, 'lineage failure'); END""")
        with mock.patch.object(fetch_daily_tx, "_fetch_qfq_history", return_value=self.tx_frame()), \
             mock.patch.object(fetch_daily_tx, "get_conn", lambda: conn_at(self.db)):
            with self.assertRaises(sqlite3.IntegrityError):
                fetch_daily_tx.fetch_daily_tx_for_code("600000", "20260105", "20260105")
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM daily_quote").fetchone()[0], 0)

    def test_tx_history_then_snapshot_keeps_field_group_ownership(self):
        self.seed_stock()
        with mock.patch.object(fetch_daily_tx, "_fetch_qfq_history", return_value=self.tx_frame()), \
             mock.patch.object(fetch_daily_tx, "get_conn", lambda: conn_at(self.db)):
            fetch_daily_tx.fetch_daily_tx_for_code("600000", "20260105", "20260105")
        with mock.patch.object(fetch_enrich, "tencent_quote", return_value=self.snapshot()), \
             mock.patch.object(fetch_enrich, "get_conn", lambda: conn_at(self.db)):
            fetch_enrich.enrich_basic_and_quote(["600000"])
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            lineage = c.execute("""SELECT ohlcv_source,derived_source,amount_turnover_source
                FROM daily_quote_lineage""").fetchone()
            quote = c.execute("SELECT close,change,amount,turnover FROM daily_quote").fetchone()
        self.assertEqual(lineage, ("腾讯历史 qfq", "腾讯历史 qfq", "腾讯 qt.gtimg.cn"))
        self.assertEqual(quote, (11.0, 1.0, 10000.0, 2.0))

    def test_eastmoney_history_then_snapshot_keeps_field_group_ownership(self):
        self.seed_stock()
        with mock.patch.object(fetch_daily.ak, "stock_zh_a_hist", return_value=self.em_frame()), \
             mock.patch.object(fetch_daily, "get_conn", lambda: conn_at(self.db)):
            fetch_daily.fetch_daily_for_code("600000", "20260105", "20260105")
        with mock.patch.object(fetch_enrich, "tencent_quote", return_value=self.snapshot()), \
             mock.patch.object(fetch_enrich, "get_conn", lambda: conn_at(self.db)):
            fetch_enrich.enrich_basic_and_quote(["600000"])
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            lineage = c.execute("""SELECT ohlcv_source,derived_source,amount_turnover_source
                FROM daily_quote_lineage""").fetchone()
            quote = c.execute("SELECT close,change,amount,turnover FROM daily_quote").fetchone()
        self.assertEqual(lineage, ("东方财富历史 qfq", "东方财富历史 qfq", "腾讯 qt.gtimg.cn"))
        self.assertEqual(quote, (11.0, 1.0, 10000.0, 2.0))

    def test_snapshot_then_tx_history_preserves_snapshot_field_group(self):
        self.seed_stock()
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("""INSERT INTO daily_quote(code,trade_date,open,close,high,low,volume)
                VALUES ('600000','2026-01-05',90,90,91,89,1)""")
        with mock.patch.object(fetch_enrich, "tencent_quote", return_value=self.snapshot()), \
             mock.patch.object(fetch_enrich, "get_conn", lambda: conn_at(self.db)):
            fetch_enrich.enrich_basic_and_quote(["600000"])
        with mock.patch.object(fetch_daily_tx, "_fetch_qfq_history", return_value=self.tx_frame()), \
             mock.patch.object(fetch_daily_tx, "get_conn", lambda: conn_at(self.db)):
            fetch_daily_tx.fetch_daily_tx_for_code("600000", "20260105", "20260105")
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            lineage = c.execute("""SELECT ohlcv_source,derived_source,amount_turnover_source
                FROM daily_quote_lineage""").fetchone()
            quote = c.execute("SELECT close,change,amount,turnover FROM daily_quote").fetchone()
        self.assertEqual(lineage, ("腾讯历史 qfq", "腾讯历史 qfq", "腾讯 qt.gtimg.cn"))
        self.assertEqual(quote, (11.0, 1.0, 10000.0, 2.0))

    def test_snapshot_lineage_failure_rolls_back_amount_update(self):
        self.seed_stock()
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("""INSERT INTO daily_quote(code,trade_date,amount,turnover)
                VALUES ('600000','2026-01-05',100,0.5)""")
            c.execute("""CREATE TRIGGER reject_lineage BEFORE INSERT ON daily_quote_lineage
                BEGIN SELECT RAISE(ABORT, 'lineage failure'); END""")
        with mock.patch.object(fetch_enrich, "tencent_quote", return_value=self.snapshot()), \
             mock.patch.object(fetch_enrich, "get_conn", lambda: conn_at(self.db)):
            with self.assertRaises(sqlite3.IntegrityError):
                fetch_enrich.enrich_basic_and_quote(["600000"])
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(c.execute("SELECT amount,turnover FROM daily_quote").fetchone(), (100.0, 0.5))
            self.assertEqual(c.execute("SELECT count(*) FROM market_snapshot").fetchone()[0], 0)

    def test_audit_cli_is_read_only_and_rejects_relative_path(self):
        self.seed_stock()
        with contextlib.closing(sqlite3.connect(self.db)) as c, c:
            c.execute("INSERT INTO daily_quote(code,trade_date,close) VALUES ('600000','2026-01-05',11)")
        before = self.db.stat().st_mtime_ns
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertIsNone(audit_daily_quote_lineage.main(["--db", str(self.db.resolve())]))
        self.assertIn("legacy_unknown=1", output.getvalue())
        self.assertEqual(self.db.stat().st_mtime_ns, before)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            audit_daily_quote_lineage.main(["--db", "relative.db"])
