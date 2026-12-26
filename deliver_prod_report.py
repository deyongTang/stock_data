#!/usr/bin/env python3
"""生产级盘后投研底稿自动投递入口（Google Drive 桌面目录同步 + SMTP 邮件分发）。

用法：
    # 1. 脱敏检查投递配置是否就绪（不打印密码）
    python3 deliver_prod_report.py --check-config

    # 2. 干跑演练：完整校验 latest.json 双摘要与邮件构建，不写云盘、不连 SMTP
    python3 deliver_prod_report.py --dry-run

    # 3. 正式投递全部已配置通道（休市日配合 --expected-date 防止重发旧报告）
    python3 deliver_prod_report.py --prod-dir reports/prod --expected-date 2026-12-25
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_SRC_DIR = Path(__file__).resolve().parent / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from astock.delivery.prod_delivery import (
    DeliveryError,
    check_key_expiry,
    default_delivery_state_path,
    load_delivery_config,
    load_verified_latest_release,
    send_alert_email,
    send_release_email,
    sync_release_to_gdrive_dir,
)


def _parse_only(raw: str | None) -> set[str]:
    if not raw or not raw.strip():
        return {"gdrive", "email"}
    parts = {item.strip().lower() for item in raw.split(",") if item.strip()}
    invalid = parts - {"gdrive", "email"}
    if invalid:
        raise ValueError(f"不支持的 --only 通道：{', '.join(sorted(invalid))}（可选 gdrive,email）")
    return parts


def _mask_email(addr: str) -> str:
    if "@" not in addr:
        return "***"
    local, domain = addr.split("@", 1)
    prefix = local[:2] if len(local) >= 2 else local[:1]
    return f"{prefix}***@{domain}"


def main(argv=None) -> int:
    root = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="生产级盘后投研底稿自动投递（Google Drive + SMTP）")
    parser.add_argument("--prod-dir", type=Path, default=root / "reports" / "prod", help="生产发布目录")
    parser.add_argument("--env", type=Path, default=root / ".env", help="环境变量配置文件路径")
    parser.add_argument("--state-file", type=Path, default=default_delivery_state_path(), help="投递去重状态文件路径")
    parser.add_argument("--only", help="仅投递指定通道，逗号分隔：gdrive,email")
    parser.add_argument("--expected-date", help="期望报告交易日 YYYY-MM-DD（不匹配时退出码 0 跳过）")
    parser.add_argument("--force", action="store_true", help="跳过重复投递保护，强制重新投递")
    parser.add_argument("--dry-run", action="store_true", help="演练校验，不写云盘、不连 SMTP")
    parser.add_argument("--check-config", action="store_true", help="脱敏检查投递配置状态，绝不打印密码")
    parser.add_argument("--send-alert", action="store_true", help="发送系统异常告警邮件至 ALERT_EMAIL_TO")
    parser.add_argument("--alert-title", default="[告警] 盘后量化任务异常", help="告警邮件标题")
    parser.add_argument("--alert-body", default="", help="告警邮件正文")
    parser.add_argument("--alert-log", type=Path, default=None, help="附带截取日志末尾 40 行")
    parser.add_argument("--check-key-expiry", action="store_true", help="检查富途 Key 到期倒计时，<=7天发送告警邮件(按日去重)")
    args = parser.parse_args(argv)

    try:
        cfg = load_delivery_config(args.env)

        if args.send_alert:
            body_parts = [args.alert_body.strip()] if args.alert_body.strip() else []
            if args.alert_log is not None and args.alert_log.is_file():
                tail_lines = args.alert_log.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
                body_parts.append("--- 日志末尾（最多40行） ---\n" + "\n".join(tail_lines))
            full_body = "\n\n".join(body_parts) or "盘后量化任务执行失败，请检查本机日志。"
            res_a = send_alert_email(
                args.alert_title,
                full_body,
                cfg,
                state_path=args.state_file,
                dry_run=args.dry_run,
            )
            print(f"[alert] {res_a['status']} | recipients={res_a.get('recipients')}")
            return 0

        if args.check_key_expiry:
            info = check_key_expiry(cfg.get("futu_key_expires_at"))
            print(f"[key-expiry] status={info['status']} expires_at={info['expires_at']} days_left={info['days_left']}")
            if info["status"] in ("warning", "expired"):
                title = f"[提醒] 富途 OpenAPI Key {'已过期' if info['status'] == 'expired' else '即将到期'}"
                msg = (
                    f"富途 Key 到期日：{info['expires_at']}\n"
                    f"剩余天数：{info['days_left']}\n"
                    "请及时登录富途 OpenAPI 后台续期并更新本地 .env。"
                )
                smtp_ready = bool(cfg["smtp_host"] and cfg["smtp_user"] and cfg["smtp_password"] and cfg["alert_to"])
                if smtp_ready:
                    res_k = send_alert_email(
                        title,
                        msg,
                        cfg,
                        dedup_key="futu_key_expiry",
                        state_path=args.state_file,
                        dry_run=args.dry_run,
                    )
                    print(f"[key-alert] {res_k['status']}")
            return 0

        channels = _parse_only(args.only)

        if args.check_config:
            gd_raw = cfg["gdrive_sync_dir"]
            if gd_raw:
                gd_path = Path(gd_raw).expanduser()
                gd_ready = gd_path.is_dir() or gd_path.parent.is_dir()
                print(f"[gdrive] 已配置路径={gd_path} | 挂载就绪={'YES' if gd_ready else 'NO'}")
            else:
                print("[gdrive] 未配置 GDRIVE_SYNC_DIR（将自动跳过）")

            smtp_ready = bool(cfg["smtp_host"] and cfg["smtp_user"] and cfg["smtp_password"] and cfg["email_to"])
            masked_user = _mask_email(cfg["smtp_user"]) if cfg["smtp_user"] else "—"
            mode = "SSL" if cfg["smtp_use_ssl"] else "STARTTLS"
            print(
                f"[email] host={cfg['smtp_host']}:{cfg['smtp_port']} ({mode}) | "
                f"user={masked_user} | pwd={'SET' if cfg['smtp_password'] else 'UNSET'} | "
                f"recipients={len(cfg['email_to'])} | ready={'YES' if smtp_ready else 'NO'}"
            )
            return 0

        release = load_verified_latest_release(args.prod_dir)

        if args.expected_date and args.expected_date.strip():
            expected = args.expected_date.strip()[:10]
            if release["as_of"] != expected:
                print(f"[skip] latest.json 日期({release['as_of']})非目标日期({expected})，跳过投递")
                return 0

        has_error = False

        if "gdrive" in channels:
            gd_raw = cfg["gdrive_sync_dir"]
            if not gd_raw:
                print("[gdrive] 未配置 GDRIVE_SYNC_DIR，跳过")
            else:
                try:
                    res = sync_release_to_gdrive_dir(
                        release,
                        Path(gd_raw),
                        state_path=args.state_file,
                        force=args.force,
                        dry_run=args.dry_run,
                    )
                    print(f"[gdrive] {res['status']} | {res.get('latest_path')}")
                except DeliveryError as exc:
                    print(f"[gdrive-error] {exc}", file=sys.stderr)
                    has_error = True

        if "email" in channels:
            smtp_ready = bool(cfg["smtp_host"] and cfg["smtp_user"] and cfg["smtp_password"] and cfg["email_to"])
            if not smtp_ready:
                print("[email] 未配置 SMTP/收件人，跳过")
            else:
                try:
                    res = send_release_email(
                        release,
                        cfg,
                        state_path=args.state_file,
                        force=args.force,
                        dry_run=args.dry_run,
                    )
                    print(f"[email] {res['status']} | recipients={res.get('recipients')}")
                except DeliveryError as exc:
                    print(f"[email-error] {exc}", file=sys.stderr)
                    has_error = True

        return 1 if has_error else 0

    except (DeliveryError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
