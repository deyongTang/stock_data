from __future__ import annotations

import ast
import importlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import fetch_fuyao
import fuyao_prod_sync
from astock.config import database_path
from astock.sources import fuyao_prod as fp
from astock.sources.fuyao import FuyaoDailyLimitError, FuyaoError


class _MappingFuyaoClient:
    def __init__(self, handler):
        self.handler = handler

    def get(self, path: str, params: dict | None = None):
        return self.handler(path, dict(params or {}))


def _seed_basic(conn, code: str, name: str):
    conn.execute(
        "INSERT OR REPLACE INTO fuyao_stock_basic (code, thscode, name, list_date, updated_at) "
        "VALUES (?, ?, ?, '2020-01-01', '2026-12-23 19:00:00')",
        (code, f"{code}.SH", name),
    )


def _seed_minimal_publishable(conn, code: str = "601225", name: str = "陕西煤业"):
    now = "2026-12-23 19:00:00"
    _seed_basic(conn, code, name)
    for d, p in (("2026-12-22", 20.0), ("2026-12-23", 21.0)):
        conn.execute(
            """
            INSERT OR REPLACE INTO fuyao_daily_quote (
                code, trade_date, open, high, low, close, pct_change,
                volume_shares, volume_lots, amount_yuan, adjust, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, 1.0, 1e6, 1e4, 2e7, 'forward', ?)
            """,
            (code, d, p, p + 0.5, p - 0.5, p, now),
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO fuyao_index_quote (
                thscode, index_name, trade_date, open, high, low, close, pct_change, amount_yuan, fetched_at
            ) VALUES ('000300.SH', '沪深300', ?, 4000.0, 4020.0, 3990.0, 4010.0, 0.2, 1e11, ?)
            """,
            (d, now),
        )
    conn.execute(
        """
        INSERT OR REPLACE INTO fuyao_valuation_snapshot (
            code, trade_date, quote_time, close, pe_ttm, pb_mrq, float_market_cap, fetched_at
        ) VALUES (?, '2026-12-23', '150000', 21.0, 10.0, 2.0, 2e11, ?)
        """,
        (code, now),
    )
    conn.execute(
        """
        INSERT OR REPLACE INTO fuyao_financial_statement (
            code, report_date, fiscal_year, fiscal_period, disclosure_date,
            operating_income, net_profit, parent_net_profit, act_cash_flow_net, capex_cash, basic_eps, fetched_at
        ) VALUES (?, '2026-06-30', 2026, '2026-2', '2026-08-20', 8e10, 1.5e10, 1.2e10, 1.6e10, 3e9, 1.2, ?)
        """,
        (code, now),
    )
    conn.commit()


class TestAuditRemediationP1(unittest.TestCase):
    def test_p1_08_news_composite_pk_and_legacy_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy_news.db"
            # Create a legacy DB where fuyao_stock_news has single-column PK (url)
            raw = sqlite3.connect(db_path)
            raw.execute(
                """
                CREATE TABLE fuyao_stock_basic (
                    code TEXT PRIMARY KEY, thscode TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
                    market TEXT, industry_code TEXT, industry_name TEXT, list_date TEXT, updated_at TEXT NOT NULL
                )
                """
            )
            raw.execute(
                """
                CREATE TABLE fuyao_stock_news (
                    url TEXT PRIMARY KEY, code TEXT NOT NULL, title TEXT NOT NULL,
                    summary TEXT, publish_time TEXT, source TEXT, fetched_at TEXT NOT NULL,
                    FOREIGN KEY (code) REFERENCES fuyao_stock_basic(code)
                )
                """
            )
            raw.execute(
                "INSERT INTO fuyao_stock_basic (code, thscode, name, updated_at) VALUES ('688825', '688825.SH', '长鑫科技', '2026-12-23')"
            )
            raw.execute(
                "INSERT INTO fuyao_stock_basic (code, thscode, name, updated_at) VALUES ('688981', '688981.SH', '中芯国际', '2026-12-23')"
            )
            raw.execute(
                "INSERT INTO fuyao_stock_news (url, code, title, publish_time, source, fetched_at) "
                "VALUES ('https://example.test/old', '688825', '长鑫科技旧闻', '2026-12-22 10:00:00', '测试', '2026-12-22')"
            )
            raw.commit()
            raw.close()

            conn = fp.init_prod_db(db_path)
            try:
                pk_cols = {
                    r[1] for r in conn.execute("PRAGMA table_info(fuyao_stock_news)").fetchall() if int(r[5] or 0) > 0
                }
                self.assertEqual(pk_cols, {"code", "url"})
                # Legacy row preserved
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM fuyao_stock_news WHERE url='https://example.test/old'").fetchone()[0],
                    1,
                )

                # Shared URL mentioning BOTH companies must be saved under BOTH codes
                shared_url = "https://example.test/shared-semis"

                def handler(path, params):
                    if path == "/api/news/stock/timeline-list":
                        return {
                            "items": [
                                {
                                    "title": "长鑫科技与中芯国际联合扩产观察",
                                    "summary": "共同新闻",
                                    "jump_url": shared_url,
                                    "source": "财联社",
                                    "publish_time_ms": 1798000000000,
                                }
                            ]
                        }
                    raise AssertionError(path)

                stats = fp.sync_prod_filtered_news(conn, _MappingFuyaoClient(handler), ["688825", "688981"])
                self.assertEqual(stats["saved"], 2)
                rows = conn.execute(
                    "SELECT code FROM fuyao_stock_news WHERE url=? ORDER BY code", (shared_url,)
                ).fetchall()
                self.assertEqual([r["code"] for r in rows], ["688825", "688981"])
            finally:
                conn.close()

    def test_p1_08_board_refresh_deletes_stale_and_protects_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = fp.init_prod_db(Path(tmp) / "prod.db")
            try:
                def make_client(boards):
                    def handler(path, params):
                        if path == "/api/meta/tickers/search":
                            return {"item": [{"ticker": "601225", "name": "陕西煤业", "list_date": "2014-01-28"}]}
                        if path == "/api/a-share-index/constituents/ths-index-list-by-stock":
                            return {"item": [{"thscode": "601225.SH", "index_list": boards}]}
                        raise AssertionError(path)
                    return _MappingFuyaoClient(handler)

                # First snapshot: old + keep
                fp.sync_prod_basic_and_boards(
                    conn,
                    make_client([
                        {"thscode": "881101.TI", "name": "旧板块", "type": "concept"},
                        {"thscode": "881102.TI", "name": "保留板块", "type": "industry"},
                    ]),
                    ["601225"],
                )
                # Second snapshot: keep + new -> old removed
                fp.sync_prod_basic_and_boards(
                    conn,
                    make_client([
                        {"thscode": "881102.TI", "name": "保留板块", "type": "industry"},
                        {"thscode": "881103.TI", "name": "新板块", "type": "concept"},
                    ]),
                    ["601225"],
                )
                cur_boards = {
                    r["board_code"]
                    for r in conn.execute("SELECT board_code FROM fuyao_stock_board WHERE code='601225'").fetchall()
                }
                self.assertEqual(cur_boards, {"881102.TI", "881103.TI"})

                # Empty snapshot must NOT wipe existing boards
                fp.sync_prod_basic_and_boards(conn, make_client([]), ["601225"])
                after_empty = {
                    r["board_code"]
                    for r in conn.execute("SELECT board_code FROM fuyao_stock_board WHERE code='601225'").fetchall()
                }
                self.assertEqual(after_empty, {"881102.TI", "881103.TI"})
            finally:
                conn.close()

    def test_p1_09_sync_run_audit_lifecycle_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "prod.db"
            out_dir = tmp_path / "out"
            pool_file = tmp_path / "pool.json"
            pool_file.write_text(
                json.dumps({"codes": ["601225"], "benchmarks": [{"thscode": "000300.SH", "name": "沪深300"}]}),
                encoding="utf-8",
            )
            conn = fp.init_prod_db(db_path)
            try:
                _seed_minimal_publishable(conn)
                # 1. Success
                fp.publish_prod_brief(
                    conn,
                    ["601225"],
                    [("000300.SH", "沪深300")],
                    out_dir,
                    expected_trade_date="2026-12-23",
                    started_at="2026-12-23 19:00:00",
                    duration_ms=123,
                )
                # 2. Gate failed
                with self.assertRaises(fp.QualityGateError):
                    fp.publish_prod_brief(
                        conn,
                        ["601225"],
                        [("000300.SH", "沪深300")],
                        out_dir,
                        expected_trade_date="2026-12-24",
                        started_at="2026-12-24 19:00:00",
                        duration_ms=45,
                    )
            finally:
                conn.close()

            # 3. Daily limit error via CLI
            fake_limited = mock.Mock()
            with (
                mock.patch.object(fuyao_prod_sync, "load_api_key", return_value="k"),
                mock.patch.object(fuyao_prod_sync, "load_base_url", return_value="https://example.test"),
                mock.patch.object(fuyao_prod_sync, "FuyaoClient", return_value=fake_limited),
                mock.patch.object(fuyao_prod_sync, "is_a_share_trading_day", return_value=True),
                mock.patch.object(fuyao_prod_sync, "sync_prod_basic_and_boards", side_effect=FuyaoDailyLimitError("limit hit")),
            ):
                rc1 = fuyao_prod_sync.main(
                    ["--pool", str(pool_file), "--db", str(db_path), "--out-dir", str(out_dir), "--as-of", "2026-12-23"]
                )
            self.assertEqual(rc1, 2)

            # 4. Generic FuyaoError via CLI
            with (
                mock.patch.object(fuyao_prod_sync, "load_api_key", return_value="k"),
                mock.patch.object(fuyao_prod_sync, "load_base_url", return_value="https://example.test"),
                mock.patch.object(fuyao_prod_sync, "FuyaoClient", return_value=fake_limited),
                mock.patch.object(fuyao_prod_sync, "is_a_share_trading_day", return_value=True),
                mock.patch.object(fuyao_prod_sync, "sync_prod_basic_and_boards", side_effect=FuyaoError("upstream down")),
            ):
                rc2 = fuyao_prod_sync.main(
                    ["--pool", str(pool_file), "--db", str(db_path), "--out-dir", str(out_dir), "--as-of", "2026-12-23"]
                )
            self.assertEqual(rc2, 1)

            check = fp.init_prod_db(db_path)
            try:
                rows = check.execute(
                    "SELECT status, started_at, finished_at, duration_ms, expected_trade_date FROM fuyao_sync_run ORDER BY run_id"
                ).fetchall()
                statuses = [r["status"] for r in rows]
                self.assertEqual(statuses, ["success", "gate_failed", "daily_limited", "sync_error"])
                for r in rows:
                    self.assertIsNotNone(r["started_at"])
                    self.assertIsNotNone(r["finished_at"])
                    self.assertIsNotNone(r["duration_ms"])
                    self.assertGreaterEqual(r["duration_ms"], 0)
                    self.assertIsNotNone(r["expected_trade_date"])
            finally:
                check.close()

    def test_p1_10_lazy_cryptography_and_futu_imports(self):
        # Hide cryptography and reload futu / futu_enrich / fuyao_prod_sync
        blocked = {
            "cryptography": None,
            "cryptography.hazmat": None,
            "cryptography.hazmat.primitives": None,
            "cryptography.hazmat.primitives.asymmetric": None,
        }
        saved = {k: sys.modules.get(k) for k in blocked}
        try:
            sys.modules.update(blocked)
            for mod_name in ("astock.sources.futu", "astock.sources.futu_enrich", "fuyao_prod_sync"):
                if mod_name in sys.modules:
                    del sys.modules[mod_name]
            futu_mod = importlib.import_module("astock.sources.futu")
            futu_enrich_mod = importlib.import_module("astock.sources.futu_enrich")
            importlib.import_module("fuyao_prod_sync")

            self.assertEqual(futu_mod.to_futu_symbol("688825"), "SH.688825")
            self.assertTrue(callable(futu_enrich_mod.load_futu_context))
            with self.assertRaises(futu_mod.FutuAuthError) as ctx:
                futu_mod.load_private_key_from_text("-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----")
            self.assertIn("cryptography", str(ctx.exception))
        finally:
            for k, old in saved.items():
                if old is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = old
            # Restore clean cached modules for subsequent tests
            for mod_name in ("astock.sources.futu", "astock.sources.futu_enrich", "fuyao_prod_sync"):
                if mod_name in sys.modules:
                    del sys.modules[mod_name]
            importlib.import_module("astock.sources.futu")
            importlib.import_module("astock.sources.futu_enrich")
            importlib.import_module("fuyao_prod_sync")

    def test_p1_11_mcp_readonly_and_fetch_fuyao_legacy_guard(self):
        mcp_src = (ROOT / "mcp_server.py").read_text(encoding="utf-8")
        tree = ast.parse(mcp_src)
        func_names = {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
        self.assertNotIn("refresh_ratings", func_names)
        self.assertNotIn("save_ratings", mcp_src)
        self.assertNotIn("compute_ratings", mcp_src)
        self.assertIn("mode=ro", mcp_src)
        self.assertIn("PRAGMA query_only=ON", mcp_src)

        # fetch_fuyao.py must refuse default write to legacy a_stock.db without --allow-legacy-db
        with tempfile.TemporaryDirectory() as tmp:
            fake_legacy_db = Path(tmp) / "a_stock.db"
            sqlite3.connect(fake_legacy_db).close()
            with (
                mock.patch.object(fetch_fuyao, "database_path", return_value=fake_legacy_db),
                mock.patch.object(fetch_fuyao, "load_api_key", side_effect=AssertionError("should not load api key")),
            ):
                rc_blocked = fetch_fuyao.main(["--codes", "601225"])
            self.assertEqual(rc_blocked, 1)
            self.assertTrue(database_path().name == "a_stock.db")

        # Isolated scratch --db is allowed past the legacy guard
        with tempfile.TemporaryDirectory() as tmp:
            scratch_db = Path(tmp) / "scratch.db"
            sqlite3.connect(scratch_db).close()
            fake_client = mock.Mock()
            with (
                mock.patch.object(fetch_fuyao, "load_api_key", return_value="k"),
                mock.patch.object(fetch_fuyao, "load_base_url", return_value="https://example.test"),
                mock.patch.object(fetch_fuyao, "FuyaoClient", return_value=fake_client),
                mock.patch.object(fetch_fuyao, "sync_daily_quotes", return_value={"rows": 0, "source": "test"}),
            ):
                rc_ok = fetch_fuyao.main(["--codes", "601225", "--db", str(scratch_db), "--only", "quotes"])
            self.assertEqual(rc_ok, 0)


if __name__ == "__main__":
    unittest.main()
