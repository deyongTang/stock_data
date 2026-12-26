from __future__ import annotations

import base64
import hashlib
import io
import json
import smtplib
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import deliver_prod_report
from astock.delivery.prod_delivery import (
    DeliveryError,
    load_delivery_config,
    load_verified_latest_release,
    send_release_email,
    sync_release_to_gdrive_dir,
)


def _write_release(
    prod_dir: Path,
    *,
    as_of: str = "2026-12-25",
    run_id: str = "20261225_190000_abcd1234",
    codes: list[str] | None = None,
    with_daily_delta: bool = True,
) -> dict:
    date_tag = as_of.replace("-", "")
    rel_dir = prod_dir / "releases" / run_id
    rel_dir.mkdir(parents=True, exist_ok=True)
    c_list = codes or ["601225", "688825"]

    md_text = f"# 生产级盘后投研数据底稿\n\n- **数据交易日**：`{as_of}`\n- 内容测试\n"
    md_bytes = md_text.encode("utf-8")
    md_sha = hashlib.sha256(md_bytes).hexdigest()

    js_payload: dict = {
        "schema_version": "fuyao-futu-prod-brief-v3" if with_daily_delta else "fuyao-prod-brief-v2",
        "as_of": as_of,
        "generated_at": f"{as_of} 19:00:00",
        "benchmarks": {
            "000300.SH": {"thscode": "000300.SH", "name": "沪深300", "close": 4020.5, "pct_1d": 0.45}
        },
        "stocks": [
            {
                "basic": {"code": "601225", "name": "陕西煤业"},
                "latest_quote": {"close": 24.5, "pct_change": 1.25},
                "valuation": {"pe_ttm": 10.5, "pb_mrq": 2.1},
            }
        ],
    }
    if with_daily_delta:
        js_payload["daily_delta"] = {
            "as_of": as_of,
            "prev_trade_date": "2026-12-24",
            "items": [
                {
                    "code": "601225",
                    "name": "陕西煤业",
                    "close": 24.5,
                    "pct_change": 1.25,
                    "amount_change_pct": 12.3,
                    "main_in_flow_1d": 1.5e8,
                    "main_in_flow_5d": 3.2e8,
                    "profit_ratio": 72.5,
                    "profit_ratio_delta_pct": 2.1,
                    "event_tags": ["主力资金≥1亿"],
                }
            ],
        }
    js_bytes = (json.dumps(js_payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    js_sha = hashlib.sha256(js_bytes).hexdigest()

    md_rel = f"releases/{run_id}/stock_analysis_report_{date_tag}.md"
    js_rel = f"releases/{run_id}/stock_analysis_report_{date_tag}.json"
    (prod_dir / md_rel).write_bytes(md_bytes)
    (prod_dir / js_rel).write_bytes(js_bytes)

    manifest = {
        "schema_version": js_payload["schema_version"],
        "run_id": run_id,
        "as_of": as_of,
        "generated_at": js_payload["generated_at"],
        "codes": c_list,
        "md_file": md_rel,
        "json_file": js_rel,
        "md_sha256": md_sha,
        "json_sha256": js_sha,
    }
    (prod_dir / "latest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


class _FakeSmtp:
    def __init__(self, host, port, use_ssl, *, fail_login: str | None = None):
        self.host = host
        self.port = port
        self.use_ssl = use_ssl
        self.fail_login = fail_login
        self.starttls_called = False
        self.login_args = None
        self.sent_messages = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def starttls(self, context=None):
        self.starttls_called = True

    def login(self, user, password):
        if self.fail_login:
            raise RuntimeError(self.fail_login)
        self.login_args = (user, password)

    def send_message(self, msg):
        self.sent_messages.append(msg)


class TestProdDelivery(unittest.TestCase):
    def test_load_verified_latest_release_checks_hashes_and_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            prod_dir = Path(tmp) / "prod"
            m = _write_release(prod_dir)
            rel = load_verified_latest_release(prod_dir)
            self.assertEqual(rel["as_of"], "2026-12-25")
            self.assertEqual(rel["md_sha256"], m["md_sha256"])

            # Tamper MD
            md_path = prod_dir / m["md_file"]
            orig_md = md_path.read_bytes()
            md_path.write_bytes(orig_md + b"tampered")
            with self.assertRaises(DeliveryError) as ctx:
                load_verified_latest_release(prod_dir)
            self.assertIn("Markdown 摘要校验失败", str(ctx.exception))
            md_path.write_bytes(orig_md)

            # Tamper JSON
            js_path = prod_dir / m["json_file"]
            orig_js = js_path.read_bytes()
            js_path.write_bytes(orig_js + b" ")
            with self.assertRaises(DeliveryError) as ctx:
                load_verified_latest_release(prod_dir)
            self.assertIn("JSON 摘要校验失败", str(ctx.exception))
            js_path.write_bytes(orig_js)

            # Path traversal
            bad_m = dict(m, md_file="../../etc/passwd")
            (prod_dir / "latest.json").write_text(json.dumps(bad_m), encoding="utf-8")
            with self.assertRaises(DeliveryError) as ctx:
                load_verified_latest_release(prod_dir)
            self.assertIn("路径越界", str(ctx.exception))

    def test_gdrive_sync_dedup_force_and_unmounted_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            prod_dir = tmp_path / "prod"
            _write_release(prod_dir)
            rel = load_verified_latest_release(prod_dir)
            state_path = tmp_path / "delivery_state.json"

            # Unmounted parent directory must fail closed
            unmounted = tmp_path / "not_mounted" / "stock_data_reports"
            with self.assertRaises(DeliveryError) as ctx:
                sync_release_to_gdrive_dir(rel, unmounted, state_path=state_path)
            self.assertIn("未挂载", str(ctx.exception))
            self.assertFalse(unmounted.parent.exists())

            # Mounted parent: dry_run does not write
            gd_dir = tmp_path / "stock_data_reports"
            dry = sync_release_to_gdrive_dir(rel, gd_dir, state_path=state_path, dry_run=True)
            self.assertEqual(dry["status"], "dry_run")
            self.assertFalse(gd_dir.exists())

            # Real sync creates monthly archive dated copy + root latest copy with exact bytes
            res1 = sync_release_to_gdrive_dir(rel, gd_dir, state_path=state_path)
            self.assertEqual(res1["status"], "synced")
            dated = gd_dir / "archive" / "2026-12" / "stock_analysis_report_20261225.md"
            latest = gd_dir / "stock_analysis_report_latest.md"
            self.assertTrue(dated.is_file())
            self.assertFalse((gd_dir / "stock_analysis_report_20261225.md").exists())
            self.assertEqual(dated.read_bytes(), rel["md_bytes"])
            self.assertEqual(latest.read_bytes(), rel["md_bytes"])

            # Duplicate skipped
            res2 = sync_release_to_gdrive_dir(rel, gd_dir, state_path=state_path)
            self.assertEqual(res2["status"], "skipped_duplicate")

            # Force re-syncs
            res3 = sync_release_to_gdrive_dir(rel, gd_dir, state_path=state_path, force=True)
            self.assertEqual(res3["status"], "synced")

    def test_send_email_ssl_starttls_dedup_dryrun_and_secret_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            prod_dir = tmp_path / "prod"
            _write_release(prod_dir, with_daily_delta=True)
            rel = load_verified_latest_release(prod_dir)
            state_path = tmp_path / "delivery_state.json"

            cfg_ssl = {
                "smtp_host": "smtp.qq.com",
                "smtp_port": 465,
                "smtp_use_ssl": True,
                "smtp_user": "sender@qq.com",
                "smtp_password": "SUPER_SECRET_AUTH_CODE",
                "smtp_from_name": "A股投研数据底座",
                "email_to": ["partner1@example.com", "partner2@example.com"],
            }

            # dry_run does not invoke smtp_factory
            def boom_factory(*args):
                raise AssertionError("dry_run must not connect SMTP")

            dry = send_release_email(rel, cfg_ssl, state_path=state_path, dry_run=True, smtp_factory=boom_factory)
            self.assertEqual(dry["status"], "dry_run")
            self.assertEqual(dry["recipients"], 2)
            self.assertEqual(dry["attachment_bytes"], len(rel["md_bytes"]))

            # SSL 465 send + HTML delta table + attachment verification
            created: list[_FakeSmtp] = []

            def ssl_factory(host, port, use_ssl):
                s = _FakeSmtp(host, port, use_ssl)
                created.append(s)
                return s

            r_sent = send_release_email(rel, cfg_ssl, state_path=state_path, smtp_factory=ssl_factory)
            self.assertEqual(r_sent["status"], "sent")
            self.assertEqual(len(created), 1)
            self.assertFalse(created[0].starttls_called)
            msg = created[0].sent_messages[0]
            self.assertIn("2026-12-25", msg["Subject"])
            self.assertIn("监控池(2只)", msg["Subject"])
            html_part = msg.get_body(preferencelist=("html",))
            self.assertIsNotNone(html_part)
            html_text = html_part.get_content()
            self.assertIn("今日边际变化速览", html_text)
            self.assertIn("陕西煤业", html_text)
            self.assertIn("主力资金≥1亿", html_text)
            atts = list(msg.iter_attachments())
            self.assertEqual(len(atts), 1)
            self.assertEqual(atts[0].get_filename(), "stock_analysis_report_20261225.md")
            self.assertEqual(atts[0].get_payload(decode=True), rel["md_bytes"])

            # Same day + same recipients skipped
            r_dup = send_release_email(rel, cfg_ssl, state_path=state_path, smtp_factory=boom_factory)
            self.assertEqual(r_dup["status"], "skipped_duplicate")

            # Recipient change triggers resend (using STARTTLS 587)
            cfg_tls = dict(cfg_ssl, smtp_port=587, smtp_use_ssl=False, email_to=["partner1@example.com", "new@example.com"])
            tls_created: list[_FakeSmtp] = []

            def tls_factory(host, port, use_ssl):
                s = _FakeSmtp(host, port, use_ssl)
                tls_created.append(s)
                return s

            r_tls = send_release_email(rel, cfg_tls, state_path=state_path, smtp_factory=tls_factory)
            self.assertEqual(r_tls["status"], "sent")
            self.assertTrue(tls_created[0].starttls_called)

            # Force resend with SMTP failure sanitizes password
            def fail_factory(host, port, use_ssl):
                return _FakeSmtp(host, port, use_ssl, fail_login="auth failed for SUPER_SECRET_AUTH_CODE")

            with self.assertRaises(DeliveryError) as ctx:
                send_release_email(rel, cfg_ssl, state_path=state_path, force=True, smtp_factory=fail_factory)
            self.assertNotIn("SUPER_SECRET_AUTH_CODE", str(ctx.exception))
            self.assertIn("[REDACTED]", str(ctx.exception))

            # v2 payload without daily_delta renders clean fallback table
            prod_v2 = tmp_path / "prod_v2"
            _write_release(prod_v2, with_daily_delta=False)
            rel_v2 = load_verified_latest_release(prod_v2)
            v2_sent: list[_FakeSmtp] = []
            send_release_email(
                rel_v2,
                cfg_ssl,
                state_path=tmp_path / "state_v2.json",
                smtp_factory=lambda h, p, u: (v2_sent.append(_FakeSmtp(h, p, u)) or v2_sent[-1]),
            )
            self.assertIn("监控池收盘简表", v2_sent[0].sent_messages[0].get_body(preferencelist=("html",)).get_content())

    def test_cli_expected_date_check_config_skip_and_channel_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            prod_dir = tmp_path / "prod"
            _write_release(prod_dir, as_of="2026-12-25")
            state_path = tmp_path / "state.json"

            # Empty env -> both channels skipped cleanly, exit 0
            empty_env = tmp_path / "empty.env"
            empty_env.write_text("", encoding="utf-8")
            with mock.patch.dict("os.environ", {}, clear=True):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc_empty = deliver_prod_report.main(
                        ["--prod-dir", str(prod_dir), "--env", str(empty_env), "--state-file", str(state_path)]
                    )
                self.assertEqual(rc_empty, 0)
                self.assertIn("跳过", buf.getvalue())

            # Config with secret + unmounted gdrive + valid email
            secret = "MY_TOP_SECRET_16CODE"
            env_file = tmp_path / "test.env"
            env_file.write_text(
                f"GDRIVE_SYNC_DIR={tmp_path / 'no_mount' / 'gd'}\n"
                f"SMTP_HOST=smtp.qq.com\n"
                f"SMTP_PORT=465\n"
                f"SMTP_USE_SSL=true\n"
                f"SMTP_USER=alice@qq.com\n"
                f"SMTP_PASSWORD={secret}\n"
                f"REPORT_EMAIL_TO=p1@example.com,p2@example.com\n",
                encoding="utf-8",
            )
            with mock.patch.dict("os.environ", {}, clear=True):
                cfg = load_delivery_config(env_file)
                self.assertEqual(cfg["email_to"], ["p1@example.com", "p2@example.com"])

                # --check-config MUST NOT leak password
                buf_chk = io.StringIO()
                with redirect_stdout(buf_chk):
                    rc_chk = deliver_prod_report.main(["--env", str(env_file), "--check-config"])
                self.assertEqual(rc_chk, 0)
                self.assertNotIn(secret, buf_chk.getvalue())
                self.assertIn("recipients=2", buf_chk.getvalue())

                # --expected-date mismatch skips cleanly exit 0
                buf_skip = io.StringIO()
                with redirect_stdout(buf_skip):
                    rc_skip = deliver_prod_report.main(
                        [
                            "--prod-dir", str(prod_dir),
                            "--env", str(env_file),
                            "--state-file", str(state_path),
                            "--expected-date", "2026-12-26",
                        ]
                    )
                self.assertEqual(rc_skip, 0)
                self.assertIn("跳过投递", buf_skip.getvalue())

                # Single failing channel (gdrive unmounted) must NOT block email, exit 1
                email_called = {"n": 0}

                def fake_email(release, smtp_cfg, **kwargs):
                    email_called["n"] += 1
                    return {"status": "sent", "recipients": 2}

                with mock.patch.object(deliver_prod_report, "send_release_email", side_effect=fake_email):
                    err_buf = io.StringIO()
                    out_buf = io.StringIO()
                    with redirect_stdout(out_buf), redirect_stderr(err_buf):
                        rc_partial = deliver_prod_report.main(
                            [
                                "--prod-dir", str(prod_dir),
                                "--env", str(env_file),
                                "--state-file", str(state_path),
                                "--expected-date", "2026-12-25",
                            ]
                        )
                self.assertEqual(rc_partial, 1)
                self.assertEqual(email_called["n"], 1)
                self.assertIn("gdrive-error", err_buf.getvalue())
                self.assertIn("[email] sent", out_buf.getvalue())

    def test_qq_smtp_uses_two_step_auth_login_and_redacts_base64_secret(self):
        class _QqLikeSmtp:
            def __init__(self, host, port, use_ssl, *, fail_auth=None):
                self.host = host
                self.port = port
                self.use_ssl = use_ssl
                self.fail_auth = fail_auth
                self.esmtp_features = {"auth": " LOGIN PLAIN XOAUTH2"}
                self.ehlo_called = False
                self.auth_calls = []
                self.login_called = False
                self.sent_messages = []
                self.user = None
                self.password = None

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def ehlo_or_helo_if_needed(self):
                self.ehlo_called = True

            def auth_login(self, challenge=None):
                return self.user if challenge is None else self.password

            def auth(self, mechanism, authobject, *, initial_response_ok=True):
                self.auth_calls.append((mechanism, initial_response_ok, self.user, self.password))
                if self.fail_auth:
                    raise self.fail_auth

            def login(self, user, password):
                self.login_called = True
                if self.host == "smtp.qq.com":
                    raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")

            def send_message(self, msg):
                self.sent_messages.append(msg)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            prod_dir = tmp_path / "prod"
            _write_release(prod_dir)
            rel = load_verified_latest_release(prod_dir)
            secret = "QQ_AUTH_CODE_16XX"
            b64_secret = base64.b64encode(secret.encode("utf-8")).decode("ascii")

            qq_cfg = {
                "smtp_host": "smtp.qq.com",
                "smtp_port": 465,
                "smtp_use_ssl": True,
                "smtp_user": "sender@qq.com",
                "smtp_password": secret,
                "smtp_from_name": "A股投研数据底座",
                "email_to": ["partner@example.com"],
            }

            # 1. QQ SMTP uses two-step AUTH LOGIN and succeeds without calling login()
            qq_clients = []
            res_qq = send_release_email(
                rel,
                qq_cfg,
                state_path=tmp_path / "s1.json",
                smtp_factory=lambda h, p, u: (qq_clients.append(_QqLikeSmtp(h, p, u)) or qq_clients[-1]),
            )
            self.assertEqual(res_qq["status"], "sent")
            self.assertTrue(qq_clients[0].ehlo_called)
            self.assertFalse(qq_clients[0].login_called)
            self.assertEqual(
                qq_clients[0].auth_calls,
                [("LOGIN", False, "sender@qq.com", secret)],
            )
            self.assertEqual(len(qq_clients[0].sent_messages), 1)

            # 2. AUTH LOGIN 535 error preserves code and redacts both raw and base64 secrets
            err_535 = smtplib.SMTPAuthenticationError(
                535, f"Login fail raw={secret} b64={b64_secret}".encode("utf-8")
            )
            with self.assertRaises(DeliveryError) as ctx:
                send_release_email(
                    rel,
                    qq_cfg,
                    state_path=tmp_path / "s2.json",
                    smtp_factory=lambda h, p, u: _QqLikeSmtp(h, p, u, fail_auth=err_535),
                )
            msg = str(ctx.exception)
            self.assertIn("535", msg)
            self.assertNotIn(secret, msg)
            self.assertNotIn(b64_secret, msg)
            self.assertIn("[REDACTED]", msg)

            # 3. Non-QQ SMTP (e.g. smtp.163.com) still uses standard server.login()
            cfg_163 = dict(qq_cfg, smtp_host="smtp.163.com")
            c163_clients = []
            res_163 = send_release_email(
                rel,
                cfg_163,
                state_path=tmp_path / "s3.json",
                smtp_factory=lambda h, p, u: (c163_clients.append(_QqLikeSmtp(h, p, u)) or c163_clients[-1]),
            )
            self.assertEqual(res_163["status"], "sent")
            self.assertTrue(c163_clients[0].login_called)
            self.assertEqual(c163_clients[0].auth_calls, [])


if __name__ == "__main__":
    unittest.main()
