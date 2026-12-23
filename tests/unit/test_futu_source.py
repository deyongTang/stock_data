import base64
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

import fetch_futu
from astock.sources.futu import (
    FutuApiError,
    FutuAuthError,
    FutuClient,
    FutuPermissionError,
    FutuRateLimitError,
    build_canonical_string,
    from_futu_symbol,
    load_futu_config,
    load_private_key,
    load_private_key_from_text,
    sign_request,
    to_futu_symbol,
)


class FakeResponse:
    def __init__(self, status_code: int, payload, headers: dict | None = None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[tuple[str, str, dict, bytes | None]] = []

    def get(self, url, headers=None, timeout=None):
        self.calls.append(("GET", url, dict(headers or {}), None))
        return self._handler("GET", url, headers or {}, None)

    def post(self, url, data=None, headers=None, timeout=None):
        self.calls.append(("POST", url, dict(headers or {}), data))
        return self._handler("POST", url, headers or {}, data)


class FutuSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ed_priv = ed25519.Ed25519PrivateKey.generate()
        cls.ed_pub = cls.ed_priv.public_key()
        cls.rsa_priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.rsa_pub = cls.rsa_priv.public_key()

    def test_symbol_normalization_and_invalid_inputs(self):
        self.assertEqual(to_futu_symbol("688825"), "SH.688825")
        self.assertEqual(to_futu_symbol("601225"), "SH.601225")
        self.assertEqual(to_futu_symbol("000001"), "SZ.000001")
        self.assertEqual(to_futu_symbol("300750"), "SZ.300750")
        self.assertEqual(to_futu_symbol("830799"), "BJ.830799")
        self.assertEqual(to_futu_symbol("430047"), "BJ.430047")
        self.assertEqual(to_futu_symbol("920001"), "BJ.920001")
        self.assertEqual(to_futu_symbol("688825.SH"), "SH.688825")
        self.assertEqual(to_futu_symbol("000001.sz"), "SZ.000001")
        self.assertEqual(to_futu_symbol("830799.bj"), "BJ.830799")
        self.assertEqual(to_futu_symbol("HK.00981"), "HK.00981")
        self.assertEqual(to_futu_symbol("us.mu"), "US.MU")
        self.assertEqual(to_futu_symbol("fx.hkdcnh"), "FX.HKDCNH")
        self.assertEqual(to_futu_symbol("SH.688825"), "SH.688825")

        self.assertEqual(from_futu_symbol("SH.688825"), "688825")
        self.assertEqual(from_futu_symbol("HK.00981"), "00981")
        self.assertEqual(from_futu_symbol("US.MU"), "MU")

        for bad in ("", "12345", "INVALID", "500001", "XX.123"):
            with self.assertRaises(ValueError):
                to_futu_symbol(bad)

    def test_canonical_string_and_ed25519_rsa_verification(self):
        # 1. GET with no query
        c_get = build_canonical_string(1798033000123, "get", "/api/v1.0/quote/permissions", "", b"")
        self.assertEqual(c_get, "1798033000123\nGET\n/api/v1.0/quote/permissions\n\n")
        self.assertEqual(c_get.count("\n"), 4)

        sig_ed = sign_request(self.ed_priv, "ed25519", 1798033000123, "GET", "/api/v1.0/quote/permissions", "", b"")
        self.assertFalse(sig_ed.startswith("Bearer "))
        self.ed_pub.verify(base64.b64decode(sig_ed), c_get.encode("utf-8"))

        # 2. GET with query
        qs = "period_type=DAY&count=5"
        c_q = build_canonical_string(1798033000123, "GET", "/api/v1.0/quote/SH.688825/capital-flow/history", qs, b"")
        self.assertEqual(c_q, "1798033000123\nGET\n/api/v1.0/quote/SH.688825/capital-flow/history\nperiod_type=DAY&count=5\n")
        sig_rsa = sign_request(self.rsa_priv, "rsa-sha256", 1798033000123, "GET", "/api/v1.0/quote/SH.688825/capital-flow/history", qs, b"")
        self.assertFalse(sig_rsa.startswith("Bearer "))
        self.rsa_pub.verify(base64.b64decode(sig_rsa), c_q.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())

        # 3. POST JSON body SHA-256
        body = json.dumps({"code_list": ["SH.688825", "SH.601225"]}, separators=(",", ":")).encode("utf-8")
        expected_sha = hashlib.sha256(body).hexdigest()
        c_post = build_canonical_string(1798033000456, "POST", "/api/v1.0/quote/snapshot", "", body)
        self.assertEqual(c_post, f"1798033000456\nPOST\n/api/v1.0/quote/snapshot\n\n{expected_sha}")
        sig_post_ed = sign_request(self.ed_priv, "ed25519", 1798033000456, "POST", "/api/v1.0/quote/snapshot", "", body)
        self.ed_pub.verify(base64.b64decode(sig_post_ed), c_post.encode("utf-8"))
        sig_post_rsa = sign_request(self.rsa_priv, "rsa-sha256", 1798033000456, "POST", "/api/v1.0/quote/snapshot", "", body)
        self.rsa_pub.verify(base64.b64decode(sig_post_rsa), c_post.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())

    def test_load_config_and_private_key_auto_detect_and_errors(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ed_path = tmp / "ed25519.pem"
            ed_bytes = self.ed_priv.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
            ed_path.write_bytes(ed_bytes)

            rsa_path = tmp / "rsa.pem"
            rsa_bytes = self.rsa_priv.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
            rsa_path.write_bytes(rsa_bytes)

            env_file = tmp / ".env"
            env_file.write_text(
                f"FUTU_API_KEY=secret-app-key-123\n"
                f"FUTU_PRIVATE_KEY_PATH={ed_path}\n"
                f"FUTU_SIGN_ALGO=auto\n",
                encoding="utf-8",
            )
            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("FUTU_")}
            with mock.patch.dict(os.environ, clean_env, clear=True):
                cfg = load_futu_config(env_file)
            self.assertEqual(cfg["api_key"], "secret-app-key-123")
            self.assertEqual(cfg["sign_algo"], "auto")
            self.assertEqual(cfg["base_url"], "https://webapi.futunn.com")

            # Auto detect Ed25519 and RSA
            _, algo_ed = load_private_key(ed_path, "auto")
            self.assertEqual(algo_ed, "ed25519")
            _, algo_rsa = load_private_key(rsa_path, "auto")
            self.assertEqual(algo_rsa, "rsa-sha256")

            # Algorithm mismatch
            with self.assertRaises(FutuAuthError):
                load_private_key(ed_path, "rsa-sha256")
            with self.assertRaises(FutuAuthError):
                load_private_key(rsa_path, "ed25519")

            # Missing key file
            with self.assertRaises(FutuAuthError):
                load_private_key(tmp / "missing.pem", "auto")

            # Corrupt key file must not leak content
            bad_path = tmp / "bad.pem"
            bad_path.write_text("NOT-A-REAL-PRIVATE-KEY-SECRET-MARKER", encoding="utf-8")
            with self.assertRaises(FutuAuthError) as ctx:
                load_private_key(bad_path, "auto")
            self.assertNotIn("SECRET-MARKER", str(ctx.exception))

    def test_server_time_calibration_rate_limit_and_permission_errors(self):
        # 1. -12006 auto-calibrates once and succeeds
        server_now = 1798033050000
        seen_ts = []
        state = {"perm_calls": 0}

        def handler_cal(method, url, headers, body):
            if url.endswith("/api/v1.0/server-time"):
                return FakeResponse(200, {"ret_code": 0, "ret_msg": "success", "data": {"server_time_ms": str(server_now)}})
            if url.endswith("/api/v1.0/quote/permissions"):
                state["perm_calls"] += 1
                seen_ts.append(int(headers["X-Timestamp"]))
                if state["perm_calls"] == 1:
                    return FakeResponse(200, {"ret_code": -12006, "ret_msg": "timestamp expired"})
                return FakeResponse(200, {"ret_code": 0, "ret_msg": "success", "data": {"open_api_granted": True}})
            raise AssertionError(url)

        client = FutuClient(
            "ak-test",
            self.ed_priv,
            "ed25519",
            session=FakeSession(handler_cal),
            clock_ms_fn=lambda: 1798033000000,
            nonce_fn=lambda: "nonce-fixed-1",
            sleep_fn=lambda _: None,
        )
        res = client.get_permissions()
        self.assertEqual(res, {"open_api_granted": True})
        self.assertEqual(seen_ts, [1798033000000, server_now])

        # 2. HTTP 429 + ret_code -12011 backoff retry using Retry-After
        sleeps = []
        rl_state = {"calls": 0}

        def handler_rl(method, url, headers, body):
            rl_state["calls"] += 1
            if rl_state["calls"] == 1:
                return FakeResponse(429, {"ret_code": -12011, "ret_msg": "too many requests"}, headers={"Retry-After": "1.5"})
            if rl_state["calls"] == 2:
                return FakeResponse(200, {"ret_code": -12011, "ret_msg": "rate limited"})
            return FakeResponse(200, {"ret_code": 0, "ret_msg": "success", "data": {"open_api_granted": True}})

        client_rl = FutuClient(
            "ak-test", self.ed_priv, "ed25519",
            session=FakeSession(handler_rl), sleep_fn=sleeps.append, max_retries=3,
        )
        self.assertEqual(client_rl.get_permissions(), {"open_api_granted": True})
        self.assertEqual(sleeps, [1.5, 2.0])

        # Exhausted rate limit raises FutuRateLimitError
        client_rl_fail = FutuClient(
            "ak-test", self.ed_priv, "ed25519",
            session=FakeSession(lambda *_: FakeResponse(429, {})),
            sleep_fn=lambda _: None, max_retries=1,
        )
        with self.assertRaises(FutuRateLimitError):
            client_rl_fail.get_permissions()

        # 3. -12009 raises FutuPermissionError (and message never contains api key)
        client_perm = FutuClient(
            "super-secret-ak", self.ed_priv, "ed25519",
            session=FakeSession(lambda *_: FakeResponse(200, {"ret_code": -12009, "ret_msg": "no quota for super-secret-ak"})),
        )
        with self.assertRaises(FutuPermissionError) as ctx_p:
            client_perm.get_permissions()
        self.assertEqual(ctx_p.exception.ret_code, -12009)
        self.assertNotIn("super-secret-ak", str(ctx_p.exception))

    def test_six_endpoints_request_format_and_headers(self):
        def handler(method, url, headers, body):
            # Verify required headers on every signed request
            self.assertEqual(headers["X-Api-Key"], "ak-verify")
            self.assertTrue(headers["X-Timestamp"].isdigit())
            self.assertTrue(1 <= len(headers["X-Nonce"]) <= 64)
            self.assertFalse(headers["Authorization"].startswith("Bearer "))

            parsed_path = url.split("https://webapi.futunn.com", 1)[1]
            if "?" in parsed_path:
                path, qs = parsed_path.split("?", 1)
            else:
                path, qs = parsed_path, ""
            canonical = build_canonical_string(headers["X-Timestamp"], method, path, qs, body or b"")
            self.ed_pub.verify(base64.b64decode(headers["Authorization"]), canonical.encode("utf-8"))

            return FakeResponse(200, {"ret_code": 0, "ret_msg": "success", "data": {"path": path, "qs": qs}})

        session = FakeSession(handler)
        client = FutuClient("ak-verify", self.ed_priv, "ed25519", session=session, clock_ms_fn=lambda: 1798033000999)

        self.assertEqual(client.get_permissions()["path"], "/api/v1.0/quote/permissions")
        snap = client.get_snapshot(["688825", "HK.00981"])
        self.assertEqual(snap["path"], "/api/v1.0/quote/snapshot")
        self.assertEqual(json.loads(session.calls[-1][3].decode("utf-8")), {"code_list": ["SH.688825", "HK.00981"]})

        cf = client.get_capital_flow_history("601225", period_type="DAY", count=5)
        self.assertEqual(cf["path"], "/api/v1.0/quote/SH.601225/capital-flow/history")
        self.assertEqual(cf["qs"], "period_type=DAY&count=5")

        chip = client.get_chip_distribution("688825", count=1, ktype=2)
        self.assertEqual(chip["path"], "/api/v1.0/quote/SH.688825/chip-distribution")
        self.assertEqual(chip["qs"], "count=1&ktype=2")

        sc = client.get_stock_connect_flow("688981")
        self.assertEqual(sc["path"], "/api/v1.0/quote/SH.688981/stock-connect/flow")

        ac = client.get_analyst_consensus("US.MU")
        self.assertEqual(ac["path"], "/api/v1.0/quote/US.MU/research/analyst-consensus")

    def test_fetch_futu_cli_check_and_probe_graceful_degradation(self):
        def handler(method, url, headers, body):
            if url.endswith("/api/v1.0/quote/permissions"):
                return FakeResponse(200, {"ret_code": 0, "ret_msg": "success", "data": {
                    "open_api_granted": True,
                    "subscribe_quota": 100,
                    "history_kline_quota": 100,
                    "markets": {"CN": {"quote": "LV1"}, "HK": {"quote": "BMP"}, "US": {"quote": "NONE"}},
                }})
            if url.endswith("/api/v1.0/quote/snapshot"):
                return FakeResponse(200, {"ret_code": 0, "ret_msg": "success", "data": [
                    {"code": "SH.688825", "last_price": 38.2}
                ]})
            if "/capital-flow/history" in url:
                return FakeResponse(200, {"ret_code": 0, "ret_msg": "success", "data": [{"main_inflow": 1.2e8}]})
            if "/chip-distribution" in url:
                return FakeResponse(200, {"ret_code": -12009, "ret_msg": "permission denied"})
            if "/stock-connect/flow" in url:
                return FakeResponse(200, {"ret_code": 0, "ret_msg": "success", "data": {"net_buy": 5e7}})
            if "/research/analyst-consensus" in url:
                return FakeResponse(200, {"ret_code": -8, "ret_msg": "unsupported"})
            raise AssertionError(url)

        fake_client = FutuClient("ak-cli", self.ed_priv, "ed25519", session=FakeSession(handler))

        out_buf = io.StringIO()
        with mock.patch.object(fetch_futu.FutuClient, "from_env", return_value=fake_client), redirect_stdout(out_buf):
            rc = fetch_futu.main(["--check", "--probe", "688825,HK.00981"])

        self.assertEqual(rc, 0)
        text = out_buf.getvalue()
        self.assertIn("open_api_granted=True", text)
        self.assertIn("market[CN]:", text)
        self.assertIn("[snapshot] OK", text)
        self.assertIn("[capital_flow] OK", text)
        self.assertIn("FutuPermissionError(ret_code=-12009)", text)
        self.assertIn("[stock_connect] OK", text)
        self.assertIn("FutuApiError(ret_code=-8)", text)

        # Neither flag returns exit code 2
        with redirect_stdout(io.StringIO()):
            self.assertEqual(fetch_futu.main([]), 2)

    def test_load_private_key_from_text_four_formats_and_env_priority(self):
        canonical = build_canonical_string(1798033000123, "GET", "/api/v1.0/quote/permissions", "", b"")

        # 1. Single-line escaped \n PEM (Ed25519 & RSA)
        ed_pem = self.ed_priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("utf-8")
        rsa_pem = self.rsa_priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("utf-8")

        k_ed_pem, a_ed_pem = load_private_key_from_text(ed_pem.replace("\n", "\\n"), "auto")
        self.assertEqual(a_ed_pem, "ed25519")
        sig = sign_request(k_ed_pem, a_ed_pem, 1798033000123, "GET", "/api/v1.0/quote/permissions")
        self.ed_pub.verify(base64.b64decode(sig), canonical.encode("utf-8"))

        k_rsa_pem, a_rsa_pem = load_private_key_from_text(rsa_pem.replace("\n", "\\n"), "auto")
        self.assertEqual(a_rsa_pem, "rsa-sha256")
        sig_r = sign_request(k_rsa_pem, a_rsa_pem, 1798033000123, "GET", "/api/v1.0/quote/permissions")
        self.rsa_pub.verify(base64.b64decode(sig_r), canonical.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())

        # 2. Headerless Base64 PKCS#8 DER (Ed25519 & RSA)
        ed_der_b64 = base64.b64encode(
            self.ed_priv.private_bytes(
                encoding=serialization.Encoding.DER,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
        ).decode("ascii")
        rsa_der_b64 = base64.b64encode(
            self.rsa_priv.private_bytes(
                encoding=serialization.Encoding.DER,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
        ).decode("ascii")

        k_ed_der, a_ed_der = load_private_key_from_text(ed_der_b64, "auto")
        self.assertEqual(a_ed_der, "ed25519")
        sig = sign_request(k_ed_der, a_ed_der, 1798033000123, "GET", "/api/v1.0/quote/permissions")
        self.ed_pub.verify(base64.b64decode(sig), canonical.encode("utf-8"))

        k_rsa_der, a_rsa_der = load_private_key_from_text(rsa_der_b64, "auto")
        self.assertEqual(a_rsa_der, "rsa-sha256")
        sig_r = sign_request(k_rsa_der, a_rsa_der, 1798033000123, "GET", "/api/v1.0/quote/permissions")
        self.rsa_pub.verify(base64.b64decode(sig_r), canonical.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())

        # 3. Raw 32-byte Ed25519 Base64 (and 64-byte seed+pub Base64)
        raw_32 = self.ed_priv.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        )
        raw_32_b64 = base64.b64encode(raw_32).decode("ascii").rstrip("=")  # test auto padding too
        k_raw32, a_raw32 = load_private_key_from_text(raw_32_b64, "auto")
        self.assertEqual(a_raw32, "ed25519")
        sig = sign_request(k_raw32, a_raw32, 1798033000123, "GET", "/api/v1.0/quote/permissions")
        self.ed_pub.verify(base64.b64decode(sig), canonical.encode("utf-8"))

        raw_64_b64 = base64.b64encode(raw_32 + b"\x00" * 32).decode("ascii")
        k_raw64, a_raw64 = load_private_key_from_text(raw_64_b64, "ed25519")
        self.assertEqual(a_raw64, "ed25519")
        sig64 = sign_request(k_raw64, a_raw64, 1798033000123, "GET", "/api/v1.0/quote/permissions")
        self.ed_pub.verify(base64.b64decode(sig64), canonical.encode("utf-8"))

        # 4. 64-char hex Ed25519 raw key
        hex_64 = raw_32.hex()
        k_hex, a_hex = load_private_key_from_text(hex_64, "auto")
        self.assertEqual(a_hex, "ed25519")
        sig_h = sign_request(k_hex, a_hex, 1798033000123, "GET", "/api/v1.0/quote/permissions")
        self.ed_pub.verify(base64.b64decode(sig_h), canonical.encode("utf-8"))

        # Invalid text must raise FutuAuthError without echoing secret marker
        with self.assertRaises(FutuAuthError) as ctx:
            load_private_key_from_text("INVALID-SECRET-KEY-MARKER-XYZ", "auto")
        self.assertNotIn("SECRET-KEY-MARKER-XYZ", str(ctx.exception))

        # Env priority: FUTU_PRIVATE_KEY wins over FUTU_PRIVATE_KEY_PATH
        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / ".env"
            env_file.write_text(
                f"FUTU_API_KEY=ak-direct\n"
                f"FUTU_PRIVATE_KEY={hex_64}\n"
                f"FUTU_PRIVATE_KEY_PATH=/nonexistent/fallback.pem\n"
                f"FUTU_SIGN_ALGO=auto\n",
                encoding="utf-8",
            )
            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("FUTU_")}
            with mock.patch.dict(os.environ, clean_env, clear=True):
                client = FutuClient.from_env(env_file, session=FakeSession(lambda *_: FakeResponse(200, {"ret_code": 0, "data": {}})))
            self.assertEqual(client.sign_algo, "ed25519")

    def test_multiline_quoted_pem_in_dotenv(self):
        ed_pem = self.ed_priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("utf-8").strip()

        rsa_pem = self.rsa_priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("utf-8").strip()

        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / ".env"
            env_file.write_text(
                f"# 混合单行与跨行引号 PEM\n"
                f"HITHINK_FINANCE_API_KEY=fuyao-dummy # 行尾注释\n"
                f"export FUTU_API_KEY=ak-multiline\n"
                f"FUTU_PRIVATE_KEY=\"{ed_pem}\"\n"
                f"FUTU_SIGN_ALGO='auto'\n",
                encoding="utf-8",
            )
            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("FUTU_")}
            with mock.patch.dict(os.environ, clean_env, clear=True):
                cfg = load_futu_config(env_file)
                self.assertEqual(cfg["api_key"], "ak-multiline")
                self.assertEqual(cfg["private_key"], ed_pem)
                self.assertEqual(cfg["sign_algo"], "auto")

                captured = {}
                def handler(method, url, headers, body):
                    captured.update(headers)
                    return FakeResponse(200, {"ret_code": 0, "data": {"open_api_granted": True}})

                client = FutuClient.from_env(env_file, session=FakeSession(handler), clock_ms_fn=lambda: 1798033000123)
                res = client.get_permissions()
                self.assertEqual(res, {"open_api_granted": True})
                canonical = build_canonical_string(captured["X-Timestamp"], "GET", "/api/v1.0/quote/permissions", "", b"")
                self.ed_pub.verify(base64.b64decode(captured["Authorization"]), canonical.encode("utf-8"))

            # Also verify single-quoted multiline RSA PEM with closing quote on its own line
            env_rsa = Path(td) / ".env.rsa"
            env_rsa.write_text(
                f"FUTU_API_KEY=ak-rsa-ml\n"
                f"FUTU_PRIVATE_KEY='\n{rsa_pem}\n'\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, clean_env, clear=True):
                cfg_rsa = load_futu_config(env_rsa)
                client_rsa = FutuClient.from_env(env_rsa, session=FakeSession(handler), clock_ms_fn=lambda: 1798033000123)
                self.assertEqual(client_rsa.sign_algo, "rsa-sha256")
                client_rsa.get_permissions()
                self.rsa_pub.verify(base64.b64decode(captured["Authorization"]), canonical.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
                self.assertIn("BEGIN PRIVATE KEY", cfg_rsa["private_key"])


if __name__ == "__main__":
    unittest.main()
