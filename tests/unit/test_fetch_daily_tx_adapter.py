"""OPS-003：腾讯日线响应适配器（fetch_daily_tx._fetch_qfq_history）离线测试。

2026-08-03 实测根因：腾讯 fqkline/get 的 param 日期必须是虚线 YYYY-MM-DD；
紧凑 YYYYMMDD 会让 data 变为空 list，旧代码 .get(symbol) 因此崩溃。
本测试锁定：真实 dict 结构 fixture、list 结构兼容、全部 fail-closed 分支、
单次请求断言、虚线日期 param 转换。全部 mock requests，不访问网络、不写库。
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "legacy"))
sys.path.insert(0, str(ROOT / "src"))

import fetch_daily_tx
from fetch_daily_tx import TencentQuoteStructureError, _fetch_qfq_history

# 2026-08-03 实测的真实响应结构（虚线日期）：
# {"code":0, "msg":"", "data":{"sh600519":{"qfqday":[["2026-07-01","1180.100","1193.010","1196.800","1166.330","42474.000"], ...]}}}
REAL_QFQDAY = [
    ["2026-07-01", "1180.100", "1193.010", "1196.800", "1166.330", "42474.000"],
    ["2026-07-02", "1200.000", "1210.500", "1220.000", "1190.000", "50000.000"],
]


def mock_response(payload):
    response = mock.Mock()
    response.json.return_value = payload
    return response


class FetchDailyTxAdapterTests(unittest.TestCase):
    # ── 真实结构 fixture：dict + qfqday，单请求，虚线日期 ──────────
    def test_uses_newfqkline_endpoint_and_keeps_current_bar(self):
        payload = {
            "code": 0, "msg": "",
            "data": {"sh600519": {
                "qfqday": REAL_QFQDAY + [["2026-08-05", "1210.0", "1220.0", "1230.0", "1200.0", "51000.0"]],
                "qt": {}, "mx_price": {}, "prec": 0, "version": "",
            }},
        }
        with mock.patch.object(fetch_daily_tx.requests, "get", return_value=mock_response(payload)) as get:
            frame = _fetch_qfq_history("sh600519", "20260701", "20260805")
        self.assertEqual(get.call_count, 1)
        self.assertEqual(
            get.call_args.args[0],
            "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get",
        )
        self.assertEqual(str(frame.iloc[-1]["date"]), "2026-08-05")

    def test_real_fixture_dict_structure_and_single_request(self):
        payload = {
            "code": 0, "msg": "",
            "data": {"sh600519": {
                "qfqday": REAL_QFQDAY,
                "qt": {}, "mx_price": {}, "prec": 0, "version": "",
            }},
        }
        with mock.patch.object(fetch_daily_tx.requests, "get", return_value=mock_response(payload)) as get:
            frame = _fetch_qfq_history("sh600519", "20260701", "20260803")
        self.assertEqual(get.call_count, 1)  # 单请求，跨年份不按年循环
        self.assertEqual(list(frame.columns), ["date", "open", "close", "high", "low", "amount"])
        self.assertEqual(frame.iloc[0]["date"], "2026-07-01")
        self.assertEqual(frame.iloc[0]["close"], 1193.01)
        self.assertEqual(frame.iloc[1]["amount"], 50000.0)
        sent_param = get.call_args.kwargs["params"]["param"]
        self.assertIn("2026-07-01", sent_param)  # param 必须为虚线日期（根因修复）
        self.assertIn("2026-08-03", sent_param)

    def test_compact_dates_converted_to_dashed_in_param(self):
        payload = {"data": {"sh600519": {"qfqday": [["2025-12-31", "10", "10", "10", "10", "1"]]}}}
        with mock.patch.object(fetch_daily_tx.requests, "get", return_value=mock_response(payload)) as get:
            _fetch_qfq_history("sh600519", "20241201", "20260105")
        sent = get.call_args.kwargs["params"]["param"]
        self.assertEqual(sent, "sh600519,day,2024-12-01,2026-01-05,640,qfq")

    # ── list 结构兼容 ────────────────────────────────────────────
    def test_data_flat_rows_list_works(self):
        payload = {"data": [["2026-07-01", "10", "11", "12", "9", "1"]]}
        with mock.patch.object(fetch_daily_tx.requests, "get", return_value=mock_response(payload)):
            frame = _fetch_qfq_history("sh600519", "20260701", "20260803")
        self.assertEqual(frame.iloc[0]["date"], "2026-07-01")
        self.assertEqual(frame.iloc[0]["close"], 11.0)

    def test_data_wrapped_symbol_list_works(self):
        payload = {"data": [{"sh600519": {"qfqday": [["2026-07-01", "10", "11", "12", "9", "1"]]}}]}
        with mock.patch.object(fetch_daily_tx.requests, "get", return_value=mock_response(payload)):
            frame = _fetch_qfq_history("sh600519", "20260701", "20260803")
        self.assertEqual(frame.iloc[0]["date"], "2026-07-01")

    # ── fail-closed：空 / 缺 symbol / 字段异常 ────────────────────
    def test_empty_data_list_raises(self):
        payload = {"data": []}
        with mock.patch.object(fetch_daily_tx.requests, "get", return_value=mock_response(payload)):
            with self.assertRaises(TencentQuoteStructureError) as ctx:
                _fetch_qfq_history("sh600519", "20260701", "20260803")
        self.assertIn("腾讯响应结构异常", str(ctx.exception))

    def test_missing_symbol_raises(self):
        payload = {"data": {"sh600001": {"qfqday": [["2026-07-01", "10", "10", "10", "10", "1"]]}}}
        with mock.patch.object(fetch_daily_tx.requests, "get", return_value=mock_response(payload)):
            with self.assertRaises(TencentQuoteStructureError) as ctx:
                _fetch_qfq_history("sh600519", "20260701", "20260803")
        self.assertIn("腾讯响应结构异常", str(ctx.exception))

    def test_empty_qfqday_raises(self):
        payload = {"data": {"sh600519": {"qfqday": []}}}
        with mock.patch.object(fetch_daily_tx.requests, "get", return_value=mock_response(payload)):
            with self.assertRaises(TencentQuoteStructureError) as ctx:
                _fetch_qfq_history("sh600519", "20260701", "20260803")
        self.assertIn("日线数组为空", str(ctx.exception))

    def test_row_too_few_fields_raises(self):
        payload = {"data": {"sh600519": {"qfqday": [["2026-07-01", "10", "10", "10", "10"]]}}}
        with mock.patch.object(fetch_daily_tx.requests, "get", return_value=mock_response(payload)):
            with self.assertRaises(TencentQuoteStructureError) as ctx:
                _fetch_qfq_history("sh600519", "20260701", "20260803")
        self.assertIn("字段数不足", str(ctx.exception))

    def test_row_invalid_date_raises(self):
        payload = {"data": {"sh600519": {"qfqday": [["not-a-date", "10", "10", "10", "10", "1"]]}}}
        with mock.patch.object(fetch_daily_tx.requests, "get", return_value=mock_response(payload)):
            with self.assertRaises(TencentQuoteStructureError) as ctx:
                _fetch_qfq_history("sh600519", "20260701", "20260803")
        self.assertIn("日期非法", str(ctx.exception))

    def test_unknown_top_level_list_raises(self):
        payload = ["unexpected", "top-level-list"]
        with mock.patch.object(fetch_daily_tx.requests, "get", return_value=mock_response(payload)):
            with self.assertRaises(TencentQuoteStructureError) as ctx:
                _fetch_qfq_history("sh600519", "20260701", "20260803")
        self.assertIn("顶层类型 list", str(ctx.exception))

    def test_data_unknown_type_raises(self):
        payload = {"data": "unexpected-string"}
        with mock.patch.object(fetch_daily_tx.requests, "get", return_value=mock_response(payload)):
            with self.assertRaises(TencentQuoteStructureError) as ctx:
                _fetch_qfq_history("sh600519", "20260701", "20260803")
        self.assertIn("data 类型未知 str", str(ctx.exception))

    # ── 异常不被误判为 0 行：异常向上传播到 run() 的失败日志路径 ──
    def test_structure_error_propagates_to_run_failed_log(self):
        """结构异常必须让 fetch_daily_tx_for_code 抛错（run 会记 failed），
        而不是静默返回 0 行被当作非交易日。"""
        payload = {"data": []}
        with mock.patch.object(fetch_daily_tx.requests, "get", return_value=mock_response(payload)), \
             mock.patch.object(fetch_daily_tx, "get_conn") as get_conn:
            with self.assertRaises(TencentQuoteStructureError):
                fetch_daily_tx.fetch_daily_tx_for_code("600519", "20260803", "20260803")
        get_conn.assert_not_called()  # 异常发生在任何写库之前


if __name__ == "__main__":
    unittest.main()
