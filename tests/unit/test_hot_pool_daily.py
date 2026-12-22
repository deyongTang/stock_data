import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))
sys.path.insert(0, str(ROOT / "legacy"))

import hot_pool_daily
import generate_hot_pool_report as report
from fetch_enrich import DEFAULT_POOL, load_hot_pool
from astock.ops.preflight import (
    ENV_NETWORK_UNAVAILABLE,
    SOURCE_UNAVAILABLE,
    PreflightError,
)
from astock.rating import engine, persistence

HOT_POOL = load_hot_pool()
EXPECTED_ORDER = [
    "300700", "688981", "603650", "603986", "601225",
    "600519", "000001", "300750", "601398", "600036", "000858", "002415",
    "600276", "601888", "000651", "600887", "002594", "601012", "600030",
    "000333", "601318", "600900", "002230", "600438", "688825",
]
TARGET = "2026-08-03"
TARGET_COMPACT = "20260803"


@contextlib.contextmanager
def db_context(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def trading_days(end_iso, n):
    day = date.fromisoformat(end_iso)
    days = []
    while len(days) < n:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day -= timedelta(days=1)
    return list(reversed(days))


def quote_writer(db_path, date_iso, subset=None):
    """模拟 fetch_daily_tx.run：写日线行 + 本轮 daily_quote_tx/success 日志，可选只写部分代码。"""
    def _write(codes_arg, start, end, sleep_sec=0.3):
        target = subset if subset is not None else codes_arg
        with sqlite3.connect(db_path) as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO daily_quote(code,trade_date,close,open,high,low,volume) "
                "VALUES (?,?,?,?,?,?,?)",
                [(code, date_iso, 10.0, 10.0, 11.0, 9.0, 1.0) for code in target],
            )
            for code in target:
                conn.execute(
                    "INSERT INTO fetch_log(task_name,code,status,message) "
                    "VALUES ('daily_quote_tx',?,'success','模拟成功')",
                    (code,),
                )
    return _write


def quote_writer_with_failures(db_path, date_iso, success_subset, fail_codes):
    """模拟 fetch_daily_tx.run：成功代码写行情行 + success 日志，失败代码写 failed 日志。"""
    def _write(codes_arg, start, end, sleep_sec=0.3):
        with sqlite3.connect(db_path) as conn:
            for code in fail_codes:
                conn.execute(
                    "INSERT INTO fetch_log(task_name,code,status,message) "
                    "VALUES ('daily_quote_tx',?,'failed','模拟抓取失败')",
                    (code,),
                )
            for code in success_subset:
                conn.execute(
                    "INSERT INTO fetch_log(task_name,code,status,message) "
                    "VALUES ('daily_quote_tx',?,'success','模拟成功')",
                    (code,),
                )
            if success_subset:
                conn.executemany(
                    "INSERT OR IGNORE INTO daily_quote(code,trade_date,close,open,high,low,volume) "
                    "VALUES (?,?,?,?,?,?,?)",
                    [(code, date_iso, 10.0, 10.0, 11.0, 9.0, 1.0) for code in success_subset],
                )
    return _write


def big_market(n=1000):
    """包含热门池在内、共 n 只的唯一 6 位代码列表（作为全市场历史锚点）。"""
    codes = list(HOT_POOL)
    filler = [f"{100000 + i}" for i in range(n)]
    for code in filler:
        if code not in codes:
            codes.append(code)
        if len(codes) >= n:
            break
    return codes[:n]


class HotPoolDailyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "test.db"
        with sqlite3.connect(self.db) as conn:
            conn.executescript((ROOT / "schema.sql").read_text(encoding="utf-8"))
        self.patches = []
        self.patches.append(mock.patch.object(hot_pool_daily, "get_conn", lambda: db_context(self.db)))
        self.patches.append(mock.patch.object(hot_pool_daily, "init_db", lambda: None))
        self.log = mock.Mock()
        self.patches.append(mock.patch.object(hot_pool_daily, "log_fetch", self.log))
        # OPS-004：默认预检通过，避免既有用例触发真实 requests
        self.patches.append(mock.patch.object(hot_pool_daily, "preflight_tencent", return_value=None))
        self.patches.append(mock.patch.object(engine, "get_conn", lambda: db_context(self.db)))
        self.patches.append(mock.patch.object(persistence, "get_conn", lambda: db_context(self.db)))
        self.patches.append(mock.patch.object(engine, "log_fetch", lambda *a, **k: None))
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.temp.cleanup()

    def seed_stock(self, codes):
        with sqlite3.connect(self.db) as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO stock_basic(code,name) VALUES (?,?)",
                [(code, "股" + code) for code in codes],
            )

    def seed_quotes(self, codes, dates):
        with sqlite3.connect(self.db) as conn:
            for day in dates:
                conn.executemany(
                    "INSERT OR IGNORE INTO daily_quote(code,trade_date,close,open,high,low,volume) "
                    "VALUES (?,?,?,?,?,?,?)",
                    [(code, day, 10.0, 10.0, 11.0, 9.0, 1.0) for code in codes],
                )

    def pool_args(self):
        return mock.Mock(date=TARGET_COMPACT, skip_enrich=False, skip_flow=False, skip_boards=False,
                         allow_rule_rating=False)

    def manual_rating_args(self):
        """人工宿主机评级授权：显式 --allow-rule-rating（定时任务绝不传）。"""
        return mock.Mock(date=TARGET_COMPACT, skip_enrich=False, skip_flow=False, skip_boards=False,
                         allow_rule_rating=True)

    def skip_logs(self):
        return [
            c for c in self.log.call_args_list
            if c[0][0] == "rating_skipped_insufficient_market_coverage"
        ]

    def daily_logs(self, status):
        return [
            c for c in self.log.call_args_list
            if c[0][0] == "hot_pool_daily" and c[0][2] == status
        ]

    # ── 配置单一来源：25 只、顺序一致、fail-closed ──────────────────
    def test_hot_pool_config_has_exactly_25_codes_in_order(self):
        self.assertEqual(len(HOT_POOL), 25)
        self.assertEqual(HOT_POOL, EXPECTED_ORDER)
        self.assertEqual(len(set(HOT_POOL)), 25)
        self.assertEqual(DEFAULT_POOL, HOT_POOL)

    def test_focus_pool_stays_seven_codes(self):
        data = json.loads((ROOT / "config" / "focus_pool.json").read_text(encoding="utf-8"))
        self.assertEqual(len(data["codes"]), 7)

    def test_load_hot_pool_rejects_duplicates(self):
        bad = {"codes": [HOT_POOL[0], HOT_POOL[0]] + HOT_POOL[1:22]}
        path = Path(self.temp.name) / "dup.json"
        path.write_text(json.dumps(bad), encoding="utf-8")
        with self.assertRaises(ValueError):
            load_hot_pool(path)

    def test_load_hot_pool_rejects_illegal_code(self):
        bad = {"codes": [HOT_POOL[0], "12"] + HOT_POOL[1:23]}
        path = Path(self.temp.name) / "bad_code.json"
        path.write_text(json.dumps(bad), encoding="utf-8")
        with self.assertRaises(ValueError):
            load_hot_pool(path)

    # ── fail-closed：非 25 只 / 非法日期均在网络调用前退出 ─────────
    def test_non_25_codes_exits_before_network(self):
        with mock.patch.object(hot_pool_daily, "load_hot_pool", return_value=HOT_POOL[:24]), \
             mock.patch.object(hot_pool_daily, "run_daily") as run_daily, \
             mock.patch.object(hot_pool_daily, "enrich_basic_and_quote") as enrich, \
             mock.patch.object(hot_pool_daily, "fetch_capital_flow") as flow, \
             mock.patch.object(hot_pool_daily, "fetch_boards") as boards:
            rc = hot_pool_daily.run_pool(self.pool_args())
        self.assertEqual(rc, 1)
        run_daily.assert_not_called()
        enrich.assert_not_called()
        flow.assert_not_called()
        boards.assert_not_called()
        self.assertTrue(self.daily_logs("failed"))

    def test_illegal_date_rejected_before_network(self):
        with mock.patch.object(hot_pool_daily, "run_daily") as run_daily, \
             mock.patch.object(hot_pool_daily, "load_hot_pool") as load:
            with self.assertRaises(SystemExit):
                hot_pool_daily.run_pool(
                    mock.Mock(date="20261399", skip_enrich=False, skip_flow=False, skip_boards=False)
                )
        run_daily.assert_not_called()
        load.assert_not_called()

    # ── 非交易日 0 行：成功退出，不运行 enrich 和评级 ──────────────
    def test_zero_rows_day_skips_enrich_and_rating(self):
        with mock.patch.object(hot_pool_daily, "run_daily", lambda *a, **k: None), \
             mock.patch.object(hot_pool_daily, "enrich_basic_and_quote") as enrich, \
             mock.patch.object(hot_pool_daily, "fetch_capital_flow") as flow, \
             mock.patch.object(hot_pool_daily, "fetch_boards") as boards:
            rc = hot_pool_daily.main(["--date", TARGET_COMPACT])
        self.assertEqual(rc, 0)
        enrich.assert_not_called()
        flow.assert_not_called()
        boards.assert_not_called()
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM stock_rating").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM rating_run").fetchone()[0], 0)
        self.log.assert_any_call("hot_pool_daily", None, "success", mock.ANY)

    # ── 腾讯 25 只全失败 0 行：顶层 failed，退出非零，不运行 enrich/评级 ──
    def test_all_tencent_fail_zero_rows_exits_nonzero(self):
        self.seed_stock(HOT_POOL)
        writer = quote_writer_with_failures(self.db, TARGET, success_subset=[], fail_codes=HOT_POOL)
        with mock.patch.object(hot_pool_daily, "run_daily", writer), \
             mock.patch.object(hot_pool_daily, "enrich_basic_and_quote") as enrich, \
             mock.patch.object(hot_pool_daily, "fetch_capital_flow") as flow, \
             mock.patch.object(hot_pool_daily, "fetch_boards") as boards:
            rc = hot_pool_daily.run_pool(self.pool_args())
        self.assertNotEqual(rc, 0)
        enrich.assert_not_called()
        flow.assert_not_called()
        boards.assert_not_called()
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM stock_rating").fetchone()[0], 0)
        self.assertTrue(self.daily_logs("failed"), "全失败必须记 failed，不能伪装非交易日成功")

    # ── run_daily 自身直接抛异常：按抓取失败处理，退出非零 ─────────
    def test_run_daily_exception_handled(self):
        self.seed_stock(HOT_POOL)

        def raise_writer(*a, **k):
            raise RuntimeError("腾讯连接重置")

        with mock.patch.object(hot_pool_daily, "run_daily", raise_writer), \
             mock.patch.object(hot_pool_daily, "enrich_basic_and_quote") as enrich, \
             mock.patch.object(hot_pool_daily, "fetch_capital_flow") as flow, \
             mock.patch.object(hot_pool_daily, "fetch_boards") as boards:
            rc = hot_pool_daily.run_pool(self.pool_args())
        self.assertNotEqual(rc, 0)
        enrich.assert_not_called()
        flow.assert_not_called()
        boards.assert_not_called()
        self.assertTrue(self.daily_logs("failed"))

    # ── OPS-004：网络预检熔断（DNS/连接/TLS → environment_network_unavailable）──
    def test_preflight_dns_failure_aborts_before_daily_requests(self):
        """D1：DNS 预检失败 → 零日线请求、零 enrich、顶层 failed、退出非零。"""
        self.seed_stock(HOT_POOL)
        with mock.patch.object(
            hot_pool_daily, "preflight_tencent",
            side_effect=PreflightError(ENV_NETWORK_UNAVAILABLE, "模拟 DNS 解析失败"),
        ) as preflight, \
             mock.patch.object(hot_pool_daily, "run_daily") as run_daily, \
             mock.patch.object(hot_pool_daily, "enrich_basic_and_quote") as enrich, \
             mock.patch.object(hot_pool_daily, "fetch_capital_flow") as flow, \
             mock.patch.object(hot_pool_daily, "fetch_boards") as boards:
            rc = hot_pool_daily.run_pool(self.pool_args())
        self.assertNotEqual(rc, 0)
        preflight.assert_called_once()
        run_daily.assert_not_called()          # 不逐股票重试 25 次
        enrich.assert_not_called()
        flow.assert_not_called()
        boards.assert_not_called()
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM stock_rating").fetchone()[0], 0)
        self.assertTrue(self.daily_logs("failed"), "预检失败必须顶层 failed")
        preflight_logs = [
            c for c in self.log.call_args_list
            if c[0][0] == "hot_pool_preflight" and c[0][2] == "failed"
        ]
        self.assertTrue(preflight_logs, "必须记录 hot_pool_preflight/failed")
        self.assertIn(ENV_NETWORK_UNAVAILABLE, preflight_logs[0][0][3])

    def test_preflight_source_unavailable_aborts_before_daily_requests(self):
        """预检源不可用（HTTP 5xx）同样：零日线请求、零 enrich、退出非零。"""
        self.seed_stock(HOT_POOL)
        with mock.patch.object(
            hot_pool_daily, "preflight_tencent",
            side_effect=PreflightError(SOURCE_UNAVAILABLE, "模拟 HTTP 503"),
        ), \
             mock.patch.object(hot_pool_daily, "run_daily") as run_daily, \
             mock.patch.object(hot_pool_daily, "enrich_basic_and_quote") as enrich, \
             mock.patch.object(hot_pool_daily, "fetch_capital_flow") as flow, \
             mock.patch.object(hot_pool_daily, "fetch_boards") as boards:
            rc = hot_pool_daily.run_pool(self.pool_args())
        self.assertNotEqual(rc, 0)
        run_daily.assert_not_called()
        enrich.assert_not_called()
        flow.assert_not_called()
        boards.assert_not_called()
        self.assertTrue(self.daily_logs("failed"))

    # ── OPS-004：熔断以"本轮写入"为准，陈旧行不得掩盖本轮 0 写入 ──
    def test_all_fail_with_stale_rows_still_aborts_before_enrich(self):
        """回归缺陷：落库已有当日 25 行陈旧数据且本轮 25 只全失败 → 仍不运行 enrich。

        旧熔断以落库行数为准，陈旧行让"本轮 0 写入 + 全失败"误判为部分成功而进入
        enrich。OPS-004 改为以本轮 daily_quote_tx 成功/失败日志为准。
        """
        self.seed_stock(HOT_POOL)
        with sqlite3.connect(self.db) as conn:  # 造陈旧行：上一轮已成功 / 受限沙箱重跑场景
            conn.executemany(
                "INSERT OR IGNORE INTO daily_quote(code,trade_date,close,open,high,low,volume) "
                "VALUES (?,?,?,?,?,?,?)",
                [(code, TARGET, 10.0, 10.0, 11.0, 9.0, 1.0) for code in HOT_POOL],
            )
        writer = quote_writer_with_failures(self.db, TARGET, success_subset=[], fail_codes=HOT_POOL)
        with mock.patch.object(hot_pool_daily, "run_daily", writer), \
             mock.patch.object(hot_pool_daily, "enrich_basic_and_quote") as enrich, \
             mock.patch.object(hot_pool_daily, "fetch_capital_flow") as flow, \
             mock.patch.object(hot_pool_daily, "fetch_boards") as boards:
            rc = hot_pool_daily.run_pool(self.pool_args())
        self.assertNotEqual(rc, 0)
        with sqlite3.connect(self.db) as conn:  # 陈旧行保留（不回滚），但未新增
            n = conn.execute("SELECT COUNT(*) FROM daily_quote WHERE trade_date=?", (TARGET,)).fetchone()[0]
        self.assertEqual(n, 25)
        enrich.assert_not_called()   # 熔断：陈旧行不得掩盖本轮 0 写入 + 全失败
        flow.assert_not_called()
        boards.assert_not_called()
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM stock_rating").fetchone()[0], 0)
        self.assertTrue(self.daily_logs("failed"))

    def test_partial_success_with_stale_rows_allows_enrich(self):
        """陈旧行 + 本轮部分成功部分失败 → 保留数据、允许 enrich、顶层 failed。"""
        self.seed_stock(HOT_POOL)
        with sqlite3.connect(self.db) as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO daily_quote(code,trade_date,close,open,high,low,volume) "
                "VALUES (?,?,?,?,?,?,?)",
                [(code, TARGET, 10.0, 10.0, 11.0, 9.0, 1.0) for code in HOT_POOL],
            )
        writer = quote_writer_with_failures(
            self.db, TARGET, success_subset=HOT_POOL[:5], fail_codes=HOT_POOL[5:])
        with mock.patch.object(hot_pool_daily, "run_daily", writer), \
             mock.patch.object(hot_pool_daily, "enrich_basic_and_quote") as enrich, \
             mock.patch.object(hot_pool_daily, "fetch_capital_flow") as flow, \
             mock.patch.object(hot_pool_daily, "fetch_boards") as boards:
            rc = hot_pool_daily.run_pool(self.pool_args())
        self.assertNotEqual(rc, 0)
        enrich.assert_called_once()   # 本轮有成功写入 → 部分成功，允许 enrich
        flow.assert_called_once()
        boards.assert_called_once()
        self.assertTrue(self.daily_logs("failed"))

    # ── 部分成功（无失败）：保留数据、报告缺失代码，rc=0 ───────────
    def test_partial_success_keeps_data_and_reports_missing(self):
        subset = HOT_POOL[:10]
        self.seed_stock(HOT_POOL)
        output = io.StringIO()
        with mock.patch.object(hot_pool_daily, "run_daily", quote_writer(self.db, TARGET, subset=subset)), \
             mock.patch.object(hot_pool_daily, "enrich_basic_and_quote") as enrich, \
             mock.patch.object(hot_pool_daily, "fetch_capital_flow") as flow, \
             mock.patch.object(hot_pool_daily, "fetch_boards") as boards, \
             mock.patch("sys.stdout", output):
            rc = hot_pool_daily.run_pool(self.pool_args())
        self.assertEqual(rc, 0)
        with sqlite3.connect(self.db) as conn:
            n = conn.execute("SELECT COUNT(*) FROM daily_quote WHERE trade_date=?", (TARGET,)).fetchone()[0]
        self.assertEqual(n, 10)
        enrich.assert_called_once()
        self.assertEqual(list(enrich.call_args[0][0]), HOT_POOL)
        self.assertIn("缺失代码", output.getvalue())

    # ── 部分成功且部分抓取失败：保留成功数据、继续 enrich、顶层 failed 并列出失败代码 ──
    def test_partial_with_failures_keeps_data_and_lists_failed_codes(self):
        self.seed_stock(HOT_POOL)
        subset = HOT_POOL[:10]
        fail_codes = HOT_POOL[10:]
        writer = quote_writer_with_failures(self.db, TARGET, success_subset=subset, fail_codes=fail_codes)
        output = io.StringIO()
        with mock.patch.object(hot_pool_daily, "run_daily", writer), \
             mock.patch.object(hot_pool_daily, "enrich_basic_and_quote") as enrich, \
             mock.patch.object(hot_pool_daily, "fetch_capital_flow") as flow, \
             mock.patch.object(hot_pool_daily, "fetch_boards") as boards, \
             mock.patch("sys.stdout", output):
            rc = hot_pool_daily.run_pool(self.pool_args())
        self.assertNotEqual(rc, 0)
        with sqlite3.connect(self.db) as conn:
            n = conn.execute("SELECT COUNT(*) FROM daily_quote WHERE trade_date=?", (TARGET,)).fetchone()[0]
        self.assertEqual(n, 10)  # 保留成功数据
        enrich.assert_called_once()
        self.assertEqual(list(enrich.call_args[0][0]), HOT_POOL)  # enrich 仍全 25 只
        self.assertIn("缺失代码", output.getvalue())
        self.assertTrue(self.daily_logs("failed"))
        self.assertIn(fail_codes[0], self.daily_logs("failed")[0][0][3])  # 列出失败代码

    # ── 抓取和 enrich 范围严格为 25 只 ─────────────────────────────
    def test_fetch_and_enrich_scope_is_strictly_the_25_hot_pool(self):
        self.seed_stock(HOT_POOL)
        self.seed_quotes(HOT_POOL, trading_days(TARGET, 21))
        with mock.patch.object(hot_pool_daily, "run_daily") as run_daily, \
             mock.patch.object(hot_pool_daily, "enrich_basic_and_quote") as enrich, \
             mock.patch.object(hot_pool_daily, "fetch_capital_flow") as flow, \
             mock.patch.object(hot_pool_daily, "fetch_boards") as boards:
            rc = hot_pool_daily.run_pool(self.pool_args())
        self.assertEqual(rc, 0)
        self.assertEqual(list(run_daily.call_args[0][0]), HOT_POOL)
        self.assertEqual(list(enrich.call_args[0][0]), HOT_POOL)
        self.assertEqual(list(flow.call_args[0][0]), HOT_POOL)
        self.assertEqual(list(boards.call_args[0][0]), HOT_POOL)

    # ── 连续只维护 25 只、动态 universe 衰减为 25 时仍禁止评级 ──────
    def test_decayed_universe_25_only_never_allows_rating(self):
        self.seed_stock(HOT_POOL)
        self.seed_quotes(HOT_POOL, trading_days(TARGET, 21))  # 25 只 21 个完整交易日，目标日 25/25
        with mock.patch.object(hot_pool_daily, "run_daily", lambda *a, **k: None), \
             mock.patch.object(hot_pool_daily, "enrich_basic_and_quote"), \
             mock.patch.object(hot_pool_daily, "fetch_capital_flow"), \
             mock.patch.object(hot_pool_daily, "fetch_boards"):
            rc = hot_pool_daily.run_pool(self.pool_args())
        self.assertEqual(rc, 0)  # 跳过评级是成功，不是失败
        with db_context(self.db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM stock_rating").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM rating_run").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM rating_financial_input").fetchone()[0], 0)
        skips = self.skip_logs()
        self.assertTrue(skips, "缺少锚点不足跳过记录")
        self.assertEqual(skips[0][0][2], "success")
        self.assertIn("锚点不足", skips[0][0][3])

    # ── 有历史全市场稳定锚点，但当日有效覆盖率不足时仍禁止评级 ─────
    def test_historical_anchor_but_low_daily_coverage_blocks_rating(self):
        market = big_market(1000)
        self.seed_stock(market)
        self.seed_quotes(market, ["2026-07-15", "2026-07-16", "2026-07-17"])  # 历史锚点 1000
        with mock.patch.object(hot_pool_daily, "run_daily", quote_writer(self.db, TARGET, subset=HOT_POOL)), \
             mock.patch.object(hot_pool_daily, "enrich_basic_and_quote"), \
             mock.patch.object(hot_pool_daily, "fetch_capital_flow"), \
             mock.patch.object(hot_pool_daily, "fetch_boards"):
            rc = hot_pool_daily.run_pool(self.pool_args())
        self.assertEqual(rc, 0)
        with db_context(self.db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM stock_rating").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM rating_run").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM rating_financial_input").fetchone()[0], 0)
        skips = self.skip_logs()
        self.assertTrue(skips, "缺少覆盖不足跳过记录")
        self.assertEqual(skips[0][0][2], "success")  # 保护机制正常工作，状态 success
        self.assertIn("覆盖不足", skips[0][0][3])

    # ── 有历史全市场稳定锚点且当日覆盖达 95%：显式 as-of 评级，不回退旧日期 ──
    def test_sufficient_coverage_rates_explicit_date_not_old_default(self):
        """OPS-004R：显式 --allow-rule-rating 且 gate 满足 → 允许显式 as-of 评级，不回退旧日期。"""
        market = big_market(1000)
        self.seed_stock(market)
        self.seed_quotes(market, trading_days(TARGET, 21))  # 1000 只 21 个完整交易日，含目标日全覆盖
        with mock.patch.object(hot_pool_daily, "run_daily", lambda *a, **k: None), \
             mock.patch.object(hot_pool_daily, "enrich_basic_and_quote"), \
             mock.patch.object(hot_pool_daily, "fetch_capital_flow"), \
             mock.patch.object(hot_pool_daily, "fetch_boards"):
            rc = hot_pool_daily.run_pool(self.manual_rating_args())
        self.assertEqual(rc, 0)
        with db_context(self.db) as conn:
            run = conn.execute(
                "SELECT as_of_date, coverage_ratio, rated_count FROM rating_run ORDER BY run_id DESC LIMIT 1"
            ).fetchone()
            older = conn.execute("SELECT COUNT(*) FROM rating_run WHERE as_of_date < ?", (TARGET,)).fetchone()[0]
            n = conn.execute("SELECT COUNT(*) FROM stock_rating").fetchone()[0]
            fin = conn.execute("SELECT COUNT(*) FROM rating_financial_input").fetchone()[0]
        self.assertIsNotNone(run)
        self.assertEqual(run["as_of_date"], TARGET)
        self.assertGreaterEqual(run["coverage_ratio"], 0.95)
        self.assertEqual(older, 0)  # 绝不回退旧日期
        self.assertEqual(n, 1000)
        self.assertEqual(fin, 1000)

    # ── OPS-004R：定时任务默认绝不评级，仅显式 --allow-rule-rating 可评级 ──
    def test_default_path_never_rates_even_when_gate_satisfied(self):
        """gate 即使满足，默认（未传 --allow-rule-rating）也断言 run_rating 未调用、零写入。"""
        market = big_market(1000)
        self.seed_stock(market)
        self.seed_quotes(market, trading_days(TARGET, 21))  # 1000 只全覆盖，gate 必然满足
        with mock.patch.object(hot_pool_daily, "run_rating") as run_rating, \
             mock.patch.object(hot_pool_daily, "run_daily", lambda *a, **k: None), \
             mock.patch.object(hot_pool_daily, "enrich_basic_and_quote"), \
             mock.patch.object(hot_pool_daily, "fetch_capital_flow"), \
             mock.patch.object(hot_pool_daily, "fetch_boards"):
            rc = hot_pool_daily.run_pool(self.pool_args())  # 默认不传 --allow-rule-rating
        self.assertEqual(rc, 0)
        run_rating.assert_not_called()
        with db_context(self.db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM stock_rating").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM rating_run").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM rating_financial_input").fetchone()[0], 0)
        # 只有 gate 满足才会写该日志：断言其存在即证明"gate 满足但硬性不评级"
        skips = [
            c for c in self.log.call_args_list
            if c[0][0] == "rating_skipped_scheduled_no_rating" and c[0][2] == "success"
        ]
        self.assertTrue(skips, "gate 满足但默认不评级必须记录 rating_skipped_scheduled_no_rating/success")

    def test_allow_rule_rating_but_coverage_insufficient_still_skips(self):
        """OPS-004R：显式 --allow-rule-rating 但 gate 不满足 → 仍零评级。"""
        self.seed_stock(HOT_POOL)
        self.seed_quotes(HOT_POOL, trading_days(TARGET, 21))  # 锚点 25 < 1000，gate 不满足
        with mock.patch.object(hot_pool_daily, "run_rating") as run_rating, \
             mock.patch.object(hot_pool_daily, "run_daily", lambda *a, **k: None), \
             mock.patch.object(hot_pool_daily, "enrich_basic_and_quote"), \
             mock.patch.object(hot_pool_daily, "fetch_capital_flow"), \
             mock.patch.object(hot_pool_daily, "fetch_boards"):
            rc = hot_pool_daily.run_pool(self.manual_rating_args())
        self.assertEqual(rc, 0)
        run_rating.assert_not_called()
        with db_context(self.db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM stock_rating").fetchone()[0], 0)

    def test_launchd_wrapper_and_plist_have_no_allow_rule_rating(self):
        """OPS-004R：定时任务硬性不评级——launchd wrapper 与 plist 均不含 --allow-rule-rating。"""
        wrapper = (ROOT / "deploy" / "launchd" / "run_hot_pool_daily.zsh").read_text(encoding="utf-8")
        self.assertNotIn("allow-rule-rating", wrapper)
        plist = (ROOT / "deploy" / "launchd" / "com.stockdata.hot-pool-daily.plist").read_text(encoding="utf-8")
        self.assertNotIn("allow-rule-rating", plist)

    # ── 任一 enrich 数据源失败不抹掉其他成功结果，顶层记 failed ────
    def test_enrich_failure_does_not_erase_other_results(self):
        self.seed_stock(HOT_POOL)
        self.seed_quotes(HOT_POOL, trading_days(TARGET, 21))

        def boom(*args, **kwargs):
            raise RuntimeError("东财被限流")

        with mock.patch.object(hot_pool_daily, "run_daily", lambda *a, **k: None), \
             mock.patch.object(hot_pool_daily, "enrich_basic_and_quote", boom), \
             mock.patch.object(hot_pool_daily, "fetch_capital_flow") as flow, \
             mock.patch.object(hot_pool_daily, "fetch_boards") as boards:
            rc = hot_pool_daily.run_pool(self.pool_args())
        self.assertNotEqual(rc, 0)  # 数据源失败 → 顶层 failed → 非零退出
        flow.assert_called_once()
        boards.assert_called_once()
        self.assertTrue(
            [c for c in self.log.call_args_list if c[0][0] == "hot_pool_enrich" and c[0][2] == "failed"]
        )
        self.assertTrue(self.daily_logs("failed"), "存在数据源失败时不得伪造全成功状态")

    # ── 报告分别显示行情日、评级日、资金流日 ───────────────────────
    def test_report_shows_dates_separately_and_stale_marker(self):
        self.seed_stock(["000001", "600519"])
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                "INSERT INTO stock_rating(code,rate_date,rating,total_score) VALUES ('000001','2026-07-20','B',60)"
            )
            conn.execute("INSERT INTO daily_quote(code,trade_date,close) VALUES ('000001','2026-08-03',10)")
        rows, meta = report.load_rows(self.db)
        self.assertEqual(meta["rating_date"], "2026-07-20")
        self.assertEqual(meta["quote_date"], "2026-08-03")
        self.assertTrue(meta["rating_stale"])
        html_out = report.build_html(rows, meta)
        self.assertIn("评级陈旧", html_out)
        self.assertIn("行情日 2026-08-03", html_out)
        self.assertIn("评级日 2026-07-20", html_out)

    # ── 评级陈旧和财务输入未登记均有文案断言 ───────────────────────
    def test_report_marks_unregistered_financial_inputs(self):
        self.seed_stock(["000001"])
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                "INSERT INTO stock_rating(code,rate_date,rating,total_score) VALUES ('000001','2026-07-20','B',60)"
            )
        rows, meta = report.load_rows(self.db)
        self.assertFalse(meta["financial_registered"])
        html_out = report.build_html(rows, meta)
        self.assertIn("财务输入未登记", html_out)
        for row in rows:
            self.assertIn("财务输入未登记", row["financial_evidence"])

    def test_report_prefers_selected_observation_over_latest_indicator(self):
        self.seed_stock(["000001"])
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                "INSERT INTO rating_run(run_id,as_of_date,model_version,data_quality,rated_count) "
                "VALUES (1,'2026-07-20','rule3f-v1','verified',1)"
            )
            conn.execute(
                "INSERT INTO financial_observation(observation_id,code,report_date,eps,disclosure_date,"
                "date_quality,date_source,data_source,value_hash,first_observed_at,last_observed_at) "
                "VALUES (7,'000001','2026-03-31',1.0,'2026-04-25','actual','src','ds','h',"
                "'2026-05-01 00:00:00','2026-05-01 00:00:00')"
            )
            conn.execute(
                "INSERT INTO rating_financial_input(run_id,code,observation_id,selection_status) "
                "VALUES (1,'000001',7,'selected_actual')"
            )
            conn.execute(
                "INSERT INTO stock_rating(code,rate_date,rating,total_score) VALUES ('000001','2026-07-20','A',80)"
            )
        rows, meta = report.load_rows(self.db)
        self.assertTrue(meta["financial_registered"])
        self.assertEqual(rows[0]["financial_evidence"], "2026-03-31 · actual 披露")
        html_out = report.build_html(rows, meta)
        self.assertIn("2026-03-31 · actual 披露", html_out)

    # ── 池外代码日期更晚时不得污染热门池报告日期 ───────────────────
    def test_out_of_pool_later_dates_do_not_pollute_report(self):
        pool_code = HOT_POOL[0]
        self.seed_stock([pool_code, "999999"])
        with sqlite3.connect(self.db) as conn:
            # 池内：行情 08-01、评级 07-20、新浪资金流 08-01、东财资金流 07-25
            conn.execute("INSERT INTO daily_quote(code,trade_date,close) VALUES (?,?,?)", (pool_code, "2026-08-01", 10))
            conn.execute(
                "INSERT INTO stock_rating(code,rate_date,rating,total_score) VALUES (?,?,?,?)",
                (pool_code, "2026-07-20", "B", 60),
            )
            conn.execute(
                "INSERT INTO capital_flow_summary(code,trade_date,net_inflow,source) VALUES (?,?,?,?)",
                (pool_code, "2026-08-01", 1.0, "新浪资金流备用"),
            )
            conn.execute(
                "INSERT INTO capital_flow(code,trade_date,main_net_inflow) VALUES (?,?,?)",
                (pool_code, "2026-07-25", 2.0),
            )
            # 池外：日期全部更晚，不得污染池内日期口径
            conn.execute("INSERT INTO daily_quote(code,trade_date,close) VALUES ('999999','2026-08-03',10)")
            conn.execute(
                "INSERT INTO stock_rating(code,rate_date,rating,total_score) VALUES ('999999','2026-08-03','A',90)"
            )
            conn.execute(
                "INSERT INTO capital_flow_summary(code,trade_date,net_inflow,source) VALUES ('999999','2026-08-03',9.0,'新浪资金流备用')"
            )
            conn.execute(
                "INSERT INTO capital_flow(code,trade_date,main_net_inflow) VALUES ('999999','2026-08-03',9.0)"
            )
        rows, meta = report.load_rows(self.db)
        self.assertEqual(meta["rating_date"], "2026-07-20")
        self.assertEqual(meta["quote_date"], "2026-08-01")
        self.assertEqual(meta["flow_date"], "2026-08-01")  # 池内 capital_flow 与 summary 较新者


if __name__ == "__main__":
    unittest.main()
