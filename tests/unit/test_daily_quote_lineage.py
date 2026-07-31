import contextlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
import sys
sys.path.insert(0, str(ROOT / "src"))
import fetch_daily_tx


@contextlib.contextmanager
def conn_at(path):
    conn = sqlite3.connect(path); conn.row_factory = sqlite3.Row
    try:
        yield conn; conn.commit()
    finally: conn.close()


class DailyQuoteLineageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.db = Path(self.temp.name) / "q.db"
        with sqlite3.connect(self.db) as c: c.executescript((ROOT / "schema.sql").read_text())
    def tearDown(self): self.temp.cleanup()

    def test_tx_single_request_uses_prior_context_but_writes_only_target(self):
        frame = pd.DataFrame({"date":["2026-01-02", "2026-01-05"], "open":[10,11], "close":[10,11], "high":[11,12], "low":[9,10], "amount":[1,2]})
        with mock.patch.object(fetch_daily_tx, "_fetch_qfq_history", return_value=frame) as request, \
             mock.patch.object(fetch_daily_tx, "get_conn", lambda: conn_at(self.db)):
            self.assertEqual(fetch_daily_tx.fetch_daily_tx_for_code("600000", "20260105", "20260105"), 1)
        self.assertEqual(request.call_count, 1)
        with sqlite3.connect(self.db) as c:
            quote=c.execute("SELECT change,pct_change,amplitude FROM daily_quote").fetchone()
            lineage=c.execute("SELECT previous_trade_date,derived_status,price_adjustment FROM daily_quote_lineage").fetchone()
        self.assertEqual(quote, (1.0,10.0,20.0)); self.assertEqual(lineage, ("2026-01-02","derived_from_prior_close","qfq"))

    def test_tx_without_prior_close_records_explicit_missing_status(self):
        frame = pd.DataFrame({"date":["2026-01-05"], "open":[11], "close":[11], "high":[12], "low":[10], "amount":[2]})
        with mock.patch.object(fetch_daily_tx, "_fetch_qfq_history", return_value=frame), \
             mock.patch.object(fetch_daily_tx, "get_conn", lambda: conn_at(self.db)):
            fetch_daily_tx.fetch_daily_tx_for_code("600000", "20260105", "20260105")
        with sqlite3.connect(self.db) as c:
            self.assertEqual(c.execute("SELECT derived_status FROM daily_quote_lineage").fetchone()[0], "missing_prior_close")

    def test_qfq_adapter_makes_exactly_one_http_request_across_years(self):
        response = mock.Mock()
        response.json.return_value = {"data": {"sh600000": {"qfqday": [["2025-12-31", "10", "10", "10", "10", "1"]]}}}
        with mock.patch.object(fetch_daily_tx.requests, "get", return_value=response) as get:
            frame = fetch_daily_tx._fetch_qfq_history("sh600000", "20241201", "20260105")
        self.assertEqual(get.call_count, 1)
        self.assertEqual(frame.iloc[0]["date"], "2025-12-31")
