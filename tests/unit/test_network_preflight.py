"""OPS-004 网络预检测试：严格超时只读连通预检 + 稳定错误分类。

全部 mock requests，不联网、不写库。覆盖：
- HTTP 200 + dict data → 通过；连接超时 2s / 读超时 5s 的严格超时参数；
- DNS 解析失败 / 连接被拒 / 连接重置 / TLS 失败 / 连接超时 → environment_network_unavailable；
- HTTP 4xx/5xx、读超时 → source_unavailable；
- 响应无法解析为 JSON / 结构异常 → response_structure_error；
- 默认直连：调用不携带 proxies 参数，且不设置 trust_env=False
  （代理仅可经 HTTP(S)_PROXY 环境变量注入，代码不写死任何代理）。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

import requests

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from astock.ops.preflight import (
    ENV_NETWORK_UNAVAILABLE,
    PREFLIGHT_TIMEOUT,
    RESPONSE_STRUCTURE,
    SOURCE_UNAVAILABLE,
    PreflightError,
    _classify_error,
    preflight_tencent,
)


def _resp(status=200, payload=None, raise_for_status=None):
    resp = mock.Mock()
    resp.status_code = status
    resp.json.return_value = payload if payload is not None else {"data": {"sh600519": {}}}
    resp.raise_for_status.side_effect = raise_for_status
    return resp


class NetworkPreflightTests(unittest.TestCase):
    # ── 通过路径与严格超时 / 默认直连 ─────────────────────────────
    def test_pass_when_200_and_dict_data(self):
        with mock.patch("astock.ops.preflight.requests.get", return_value=_resp()) as get:
            preflight_tencent()  # 不抛即通过
        get.assert_called_once()
        _args, kwargs = get.call_args
        self.assertEqual(kwargs["timeout"], (2.0, PREFLIGHT_TIMEOUT))  # 连接 2s / 读 5s 严格超时
        self.assertNotIn("proxies", kwargs)  # 不写死代理
        self.assertIsNone(kwargs.get("trust_env"))  # 不关闭 trust_env：保留 requests 默认（读 HTTP(S)_PROXY）
        self.assertTrue(kwargs.get("params"))

    # ── DNS/连接/TLS → environment_network_unavailable ───────────
    def test_dns_failure_is_environment_network_unavailable(self):
        exc = requests.exceptions.ConnectionError(
            "HTTPConnectionPool(host='proxy.finance.qq.com'): "
            "Failed to establish a new connection: [Errno 8] nodename nor servname provided"
        )
        with self.assertRaises(PreflightError) as ctx:
            with mock.patch("astock.ops.preflight.requests.get", side_effect=exc):
                preflight_tencent()
        self.assertEqual(ctx.exception.category, ENV_NETWORK_UNAVAILABLE)

    def test_connection_refused_is_environment_network_unavailable(self):
        exc = requests.exceptions.ConnectionError(
            "Failed to establish a new connection: [Errno 61] Connection refused"
        )
        with self.assertRaises(PreflightError) as ctx:
            with mock.patch("astock.ops.preflight.requests.get", side_effect=exc):
                preflight_tencent()
        self.assertEqual(ctx.exception.category, ENV_NETWORK_UNAVAILABLE)

    def test_connection_reset_is_environment_network_unavailable(self):
        exc = requests.exceptions.ConnectionError("RemoteDisconnected: Connection reset")
        with self.assertRaises(PreflightError) as ctx:
            with mock.patch("astock.ops.preflight.requests.get", side_effect=exc):
                preflight_tencent()
        self.assertEqual(ctx.exception.category, ENV_NETWORK_UNAVAILABLE)

    def test_tls_failure_is_environment_network_unavailable(self):
        exc = requests.exceptions.SSLError("SSL: CERTIFICATE_VERIFY_FAILED certificate verify failed")
        with self.assertRaises(PreflightError) as ctx:
            with mock.patch("astock.ops.preflight.requests.get", side_effect=exc):
                preflight_tencent()
        self.assertEqual(ctx.exception.category, ENV_NETWORK_UNAVAILABLE)

    def test_connect_timeout_is_environment_network_unavailable(self):
        exc = requests.exceptions.ConnectTimeout("connect timed out")
        with self.assertRaises(PreflightError) as ctx:
            with mock.patch("astock.ops.preflight.requests.get", side_effect=exc):
                preflight_tencent()
        self.assertEqual(ctx.exception.category, ENV_NETWORK_UNAVAILABLE)

    # ── HTTP 4xx/5xx、读超时 → source_unavailable ────────────────
    def test_http_500_is_source_unavailable(self):
        resp = _resp(status=503, raise_for_status=requests.exceptions.HTTPError("503 Server Error"))
        with self.assertRaises(PreflightError) as ctx:
            with mock.patch("astock.ops.preflight.requests.get", return_value=resp):
                preflight_tencent()
        self.assertEqual(ctx.exception.category, SOURCE_UNAVAILABLE)

    def test_http_404_is_source_unavailable(self):
        resp = _resp(status=404, raise_for_status=requests.exceptions.HTTPError("404 Client Error"))
        with self.assertRaises(PreflightError) as ctx:
            with mock.patch("astock.ops.preflight.requests.get", return_value=resp):
                preflight_tencent()
        self.assertEqual(ctx.exception.category, SOURCE_UNAVAILABLE)

    def test_read_timeout_is_source_unavailable(self):
        exc = requests.exceptions.ReadTimeout("Read timed out. (read timeout=5)")
        with self.assertRaises(PreflightError) as ctx:
            with mock.patch("astock.ops.preflight.requests.get", side_effect=exc):
                preflight_tencent()
        self.assertEqual(ctx.exception.category, SOURCE_UNAVAILABLE)

    # ── 响应结构异常 → response_structure_error ──────────────────
    def test_unparseable_json_is_response_structure_error(self):
        resp = _resp(payload=None)
        resp.json.side_effect = ValueError("Expecting value: line 1 column 1 (char 0)")
        with self.assertRaises(PreflightError) as ctx:
            with mock.patch("astock.ops.preflight.requests.get", return_value=resp):
                preflight_tencent()
        self.assertEqual(ctx.exception.category, RESPONSE_STRUCTURE)

    def test_data_not_dict_is_response_structure_error(self):
        resp = _resp(payload={"data": []})  # fqkline 正常 data 为 dict
        with self.assertRaises(PreflightError) as ctx:
            with mock.patch("astock.ops.preflight.requests.get", return_value=resp):
                preflight_tencent()
        self.assertEqual(ctx.exception.category, RESPONSE_STRUCTURE)

    def test_top_level_not_dict_is_response_structure_error(self):
        resp = _resp(payload=[{"code": 0}])
        with self.assertRaises(PreflightError) as ctx:
            with mock.patch("astock.ops.preflight.requests.get", return_value=resp):
                preflight_tencent()
        self.assertEqual(ctx.exception.category, RESPONSE_STRUCTURE)

    # ── 分类函数直测：稳定映射不依赖具体异常实例 ──────────────────
    def test_classify_error_mapping(self):
        cases = [
            (requests.exceptions.SSLError("tls"), ENV_NETWORK_UNAVAILABLE),
            (requests.exceptions.ConnectTimeout("t"), ENV_NETWORK_UNAVAILABLE),
            (requests.exceptions.ConnectionError("c"), ENV_NETWORK_UNAVAILABLE),
            (requests.exceptions.HTTPError("h"), SOURCE_UNAVAILABLE),
            (requests.exceptions.ReadTimeout("r"), SOURCE_UNAVAILABLE),
            (requests.exceptions.Timeout("x"), SOURCE_UNAVAILABLE),
            (RuntimeError("unknown"), SOURCE_UNAVAILABLE),
        ]
        for exc, expected in cases:
            self.assertEqual(_classify_error(exc), expected)


if __name__ == "__main__":
    unittest.main()
