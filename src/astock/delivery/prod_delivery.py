"""生产级盘后投研底稿自动投递层（纯标准库、零外部第三方依赖）。

核心保证：
1. 投递前强制校验 `reports/prod/latest.json` 及 MD + JSON 双文件磁盘字节 SHA-256（含防路径穿越）；
2. Google Drive 本地桌面目录未挂载或父目录缺失时 fail-closed 报错，绝不静默伪造孤儿目录；
3. 标准 SMTP 邮件（默认 QQ 邮箱 SSL 465，兼容 STARTTLS 587）支持纯文本 + HTML 速览表 + Markdown 附件；
4. 全部通道基于 `var/delivery_state.json` 幂等去重，防同日重复同步或误发多封打扰合作伙伴；
5. 任何异常消息均对 SMTP 授权码/密码执行 `[REDACTED]` 脱敏。
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import re
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from typing import Any, Callable

SHANGHAI_TZ = timezone(timedelta(hours=8))

_REQUIRED_MANIFEST_KEYS = (
    "run_id",
    "as_of",
    "codes",
    "md_file",
    "json_file",
    "md_sha256",
    "json_sha256",
)


class DeliveryError(RuntimeError):
    """投递校验、挂载点检查或 SMTP 发送异常。"""


def _project_root() -> Path:
    return Path(__file__).resolve().parents[3]


def default_delivery_state_path() -> Path:
    return _project_root() / "var" / "delivery_state.json"


def _now_local() -> str:
    return datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _sanitize_secret(text: str, secret: str | None) -> str:
    if not text:
        return ""
    if not secret:
        return text
    out = text.replace(secret, "[REDACTED]")
    try:
        b64 = base64.b64encode(secret.encode("utf-8")).decode("ascii")
        if b64:
            out = out.replace(b64, "[REDACTED]")
    except Exception:
        pass
    return out


def _smtp_login(server: Any, host: str, user: str, password: str) -> None:
    """登录 SMTP；对 QQ 邮箱优先显式走两步 AUTH LOGIN，规避 Python 3.13 AUTH PLAIN 触发断连。"""
    norm_host = host.strip().lower()
    is_qq = norm_host == "qq.com" or norm_host.endswith(".qq.com")
    if (
        is_qq
        and hasattr(server, "ehlo_or_helo_if_needed")
        and hasattr(server, "auth")
        and hasattr(server, "auth_login")
    ):
        server.ehlo_or_helo_if_needed()
        auth_caps = str((getattr(server, "esmtp_features", {}) or {}).get("auth", "")).upper().split()
        if "LOGIN" in auth_caps:
            server.user = user
            server.password = password
            server.auth("LOGIN", server.auth_login, initial_response_ok=False)
            return
    server.login(user, password)


def _parse_env_file(path: Path) -> dict[str, str]:
    """纯标准库 .env 解析器（支持单行变量、export 前缀、行尾注释及跨行引号值）。"""
    values: dict[str, str] = {}
    if not path.is_file():
        return values

    lines = path.read_text(encoding="utf-8").splitlines()
    idx = 0
    total = len(lines)
    while idx < total:
        raw_line = lines[idx]
        idx += 1
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue

        if value and value[0] in ("'", '"'):
            quote = value[0]
            if len(value) >= 2 and value.endswith(quote):
                value = value[1:-1]
            else:
                parts = [value[1:]]
                while idx < total:
                    nxt = lines[idx]
                    idx += 1
                    nxt_r = nxt.rstrip()
                    if nxt_r.endswith(quote):
                        parts.append(nxt_r[:-1])
                        break
                    parts.append(nxt)
                value = "\n".join(parts)
        elif " #" in value:
            value = value.split(" #", 1)[0].strip()

        values[key] = value
    return values


def _parse_bool(raw: str, default: bool = True) -> bool:
    cleaned = raw.strip().lower()
    if not cleaned:
        return default
    if cleaned in ("true", "1", "yes", "on"):
        return True
    if cleaned in ("false", "0", "no", "off"):
        return False
    return default


def _parse_recipients(raw: str) -> list[str]:
    if not raw or not raw.strip():
        return []
    items = re.split(r"[,;]+", raw)
    out: list[str] = []
    seen_lower: set[str] = set()
    for item in items:
        addr = item.strip()
        if not addr:
            continue
        low = addr.lower()
        if low not in seen_lower:
            seen_lower.add(low)
            out.append(addr)
    return out


def load_delivery_config(env_path: str | Path | None = None) -> dict[str, Any]:
    """按「环境变量 -> 本地 .env」顺序加载投递配置（严禁将真实凭据写入仓库）。"""
    target_env = Path(env_path).expanduser() if env_path is not None else _project_root() / ".env"
    parsed = _parse_env_file(target_env)

    def _get(name: str, default: str = "") -> str:
        from_env = os.environ.get(name)
        if from_env is not None and from_env.strip():
            return from_env.strip()
        return parsed.get(name, default).strip()

    raw_port = _get("SMTP_PORT", "465")
    try:
        smtp_port = int(raw_port) if raw_port else 465
    except ValueError as exc:
        raise DeliveryError(f"SMTP_PORT 配置非法：{raw_port!r}") from exc

    email_to = _parse_recipients(_get("REPORT_EMAIL_TO", ""))
    alert_to = _parse_recipients(_get("ALERT_EMAIL_TO", "")) or email_to[:1]
    return {
        "gdrive_sync_dir": _get("GDRIVE_SYNC_DIR", ""),
        "smtp_host": _get("SMTP_HOST", "smtp.qq.com") or "smtp.qq.com",
        "smtp_port": smtp_port,
        "smtp_use_ssl": _parse_bool(_get("SMTP_USE_SSL", "true"), default=True),
        "smtp_user": _get("SMTP_USER", ""),
        "smtp_password": _get("SMTP_PASSWORD", ""),
        "smtp_from_name": _get("SMTP_FROM_NAME", "A股投研数据底座") or "A股投研数据底座",
        "email_to": email_to,
        "alert_to": alert_to,
        "futu_key_expires_at": _get("FUTU_KEY_EXPIRES_AT", ""),
    }


def check_key_expiry(
    expires_at_str: str | None,
    *,
    today: Any | None = None,
    warn_days: int = 7,
) -> dict[str, Any]:
    """检查富途 Key 到期倒计时（返回 ok / warning / expired）。"""
    raw = str(expires_at_str or "").strip()
    if not raw:
        return {"configured": False, "expires_at": None, "days_left": None, "status": "ok"}
    try:
        exp_d = datetime.strptime(raw[:10], "%Y-%m-%d").date()
    except ValueError:
        return {"configured": True, "expires_at": raw, "days_left": None, "status": "warning", "error": "日期格式非法(需 YYYY-MM-DD)"}
    ref_d = today if today is not None else datetime.now(SHANGHAI_TZ).date()
    days_left = (exp_d - ref_d).days
    if days_left < 0:
        status = "expired"
    elif days_left <= warn_days:
        status = "warning"
    else:
        status = "ok"
    return {
        "configured": True,
        "expires_at": exp_d.isoformat(),
        "days_left": days_left,
        "status": status,
    }


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp_path.write_bytes(data)
    os.replace(tmp_path, path)


def _load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.is_file():
        return {}
    try:
        loaded = json.loads(state_path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _save_state(state_path: Path, state: dict[str, Any]) -> None:
    raw = (json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(state_path, raw)


def load_verified_latest_release(prod_dir: Path) -> dict[str, Any]:
    """加载并严格核验 `latest.json` 清单及 MD + JSON 双文件 SHA-256 完整性。"""
    resolved_prod = prod_dir.resolve()
    manifest_path = resolved_prod / "latest.json"
    if not manifest_path.is_file():
        raise DeliveryError(f"缺少生产发布清单：{manifest_path}")

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        raise DeliveryError(f"读取 latest.json 失败：{exc}") from exc

    if not isinstance(manifest, dict):
        raise DeliveryError("latest.json 根节点必须为 JSON 对象")

    missing = [k for k in _REQUIRED_MANIFEST_KEYS if not manifest.get(k)]
    if missing:
        raise DeliveryError(f"latest.json 缺少必填字段：{', '.join(missing)}")

    md_rel = str(manifest["md_file"])
    json_rel = str(manifest["json_file"])
    md_path = (resolved_prod / md_rel).resolve()
    json_path = (resolved_prod / json_rel).resolve()

    if not md_path.is_relative_to(resolved_prod) or not json_path.is_relative_to(resolved_prod):
        raise DeliveryError("latest.json 文件路径越界，已拒绝投递")
    if not md_path.is_file():
        raise DeliveryError(f"latest.json 指向的 Markdown 报告不存在：{md_rel}")
    if not json_path.is_file():
        raise DeliveryError(f"latest.json 指向的 JSON 报告不存在：{json_rel}")

    md_bytes = md_path.read_bytes()
    actual_md_sha = hashlib.sha256(md_bytes).hexdigest()
    expected_md_sha = str(manifest["md_sha256"])
    if actual_md_sha != expected_md_sha:
        raise DeliveryError(
            f"Markdown 摘要校验失败（{md_rel}，expected={expected_md_sha[:12]}, actual={actual_md_sha[:12]}）"
        )

    json_bytes = json_path.read_bytes()
    actual_json_sha = hashlib.sha256(json_bytes).hexdigest()
    expected_json_sha = str(manifest["json_sha256"])
    if actual_json_sha != expected_json_sha:
        raise DeliveryError(
            f"JSON 摘要校验失败（{json_rel}，expected={expected_json_sha[:12]}, actual={actual_json_sha[:12]}）"
        )

    try:
        json_payload = json.loads(json_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, TypeError) as exc:
        raise DeliveryError(f"解析 JSON 报告失败：{exc}") from exc

    return {
        "manifest": manifest,
        "as_of": str(manifest["as_of"]),
        "run_id": str(manifest["run_id"]),
        "codes": list(manifest["codes"]),
        "md_path": md_path,
        "json_path": json_path,
        "md_bytes": md_bytes,
        "md_text": md_bytes.decode("utf-8"),
        "json_payload": json_payload,
        "md_sha256": expected_md_sha,
        "json_sha256": expected_json_sha,
    }


def sync_release_to_gdrive_dir(
    release: dict[str, Any],
    sync_dir: Path,
    *,
    state_path: Path | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """将已验签 Markdown 报告原子同步至本地 Google Drive 桌面目录（月度冷归档 archive/YYYY-MM/ + 根目录最新热指针）。"""
    target_dir = Path(sync_dir).expanduser()
    if not target_dir.is_dir() and not target_dir.parent.is_dir():
        raise DeliveryError(
            f"Google Drive 本地同步目录未挂载或父目录不存在：{target_dir}（请确认客户端已挂载）"
        )

    date_tag = release["as_of"].replace("-", "")
    archive_dir = target_dir / "archive" / release["as_of"][:7]
    dated_path = archive_dir / f"stock_analysis_report_{date_tag}.md"
    latest_path = target_dir / "stock_analysis_report_latest.md"
    eff_state_path = state_path or default_delivery_state_path()

    state = _load_state(eff_state_path)
    prev_gd = state.get("gdrive") if isinstance(state.get("gdrive"), dict) else {}
    if (
        not force
        and prev_gd.get("md_sha256") == release["md_sha256"]
        and dated_path.is_file()
        and latest_path.is_file()
    ):
        return {
            "status": "skipped_duplicate",
            "dated_path": str(dated_path),
            "latest_path": str(latest_path),
            "md_sha256": release["md_sha256"],
        }

    if dry_run:
        return {
            "status": "dry_run",
            "dated_path": str(dated_path),
            "latest_path": str(latest_path),
            "bytes": len(release["md_bytes"]),
        }

    target_dir.mkdir(exist_ok=True)
    md_bytes: bytes = release["md_bytes"]
    _atomic_write_bytes(dated_path, md_bytes)
    _atomic_write_bytes(latest_path, md_bytes)

    expected_sha = release["md_sha256"]
    if hashlib.sha256(dated_path.read_bytes()).hexdigest() != expected_sha:
        raise DeliveryError(f"云盘归档文件写入回读校验失败：{dated_path}")
    if hashlib.sha256(latest_path.read_bytes()).hexdigest() != expected_sha:
        raise DeliveryError(f"云盘最新指针文件写入回读校验失败：{latest_path}")

    state["gdrive"] = {
        "as_of": release["as_of"],
        "md_sha256": expected_sha,
        "run_id": release["run_id"],
        "delivered_at": _now_local(),
    }
    _save_state(eff_state_path, state)

    return {
        "status": "synced",
        "dated_path": str(dated_path),
        "latest_path": str(latest_path),
        "md_sha256": expected_sha,
    }


def sync_etf_release_to_gdrive_dir(
    release: dict[str, Any],
    sync_dir: Path,
    *,
    state_path: Path | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """将已验签 ETF 配置底稿同步至 Google Drive（根目录唯一 latest + archive/etf/YYYY-MM/ 冷归档）。"""
    target_dir = Path(sync_dir).expanduser()
    if not target_dir.is_dir() and not target_dir.parent.is_dir():
        raise DeliveryError(
            f"Google Drive 本地同步目录未挂载或父目录不存在：{target_dir}（请确认客户端已挂载）"
        )

    date_tag = release["as_of"].replace("-", "")
    archive_dir = target_dir / "archive" / "etf" / release["as_of"][:7]
    dated_path = archive_dir / f"etf_allocation_report_{date_tag}.md"
    latest_path = target_dir / "etf_allocation_report_latest.md"
    eff_state_path = state_path or default_delivery_state_path()

    state = _load_state(eff_state_path)
    prev_gd = state.get("gdrive_etf") if isinstance(state.get("gdrive_etf"), dict) else {}
    if (
        not force
        and prev_gd.get("md_sha256") == release["md_sha256"]
        and dated_path.is_file()
        and latest_path.is_file()
    ):
        return {
            "status": "skipped_duplicate",
            "dated_path": str(dated_path),
            "latest_path": str(latest_path),
            "md_sha256": release["md_sha256"],
        }

    if dry_run:
        return {
            "status": "dry_run",
            "dated_path": str(dated_path),
            "latest_path": str(latest_path),
            "bytes": len(release["md_bytes"]),
        }

    target_dir.mkdir(exist_ok=True)
    md_bytes: bytes = release["md_bytes"]
    _atomic_write_bytes(dated_path, md_bytes)
    _atomic_write_bytes(latest_path, md_bytes)

    expected_sha = release["md_sha256"]
    if hashlib.sha256(dated_path.read_bytes()).hexdigest() != expected_sha:
        raise DeliveryError(f"云盘 ETF 归档文件写入回读校验失败：{dated_path}")
    if hashlib.sha256(latest_path.read_bytes()).hexdigest() != expected_sha:
        raise DeliveryError(f"云盘 ETF 最新指针文件写入回读校验失败：{latest_path}")

    state["gdrive_etf"] = {
        "as_of": release["as_of"],
        "md_sha256": expected_sha,
        "run_id": release["run_id"],
        "delivered_at": _now_local(),
    }
    _save_state(eff_state_path, state)

    return {
        "status": "synced",
        "dated_path": str(dated_path),
        "latest_path": str(latest_path),
        "md_sha256": expected_sha,
    }


def _fmt_num(val: Any, digits: int = 2, suffix: str = "") -> str:
    if val is None:
        return "—"
    try:
        return f"{float(val):.{digits}f}{suffix}"
    except (TypeError, ValueError):
        return "—"


def _fmt_signed(val: Any, digits: int = 2, suffix: str = "%") -> str:
    if val is None:
        return "—"
    try:
        return f"{float(val):+.{digits}f}{suffix}"
    except (TypeError, ValueError):
        return "—"


def _fmt_flow(val: Any) -> str:
    if val is None:
        return "—"
    try:
        num = float(val)
    except (TypeError, ValueError):
        return "—"
    if abs(num) >= 1e8:
        return f"{num / 1e8:+.2f}亿"
    return f"{num / 1e4:+.1f}万"


def _render_email_bodies(
    release: dict[str, Any],
    *,
    key_expiry_info: dict[str, Any] | None = None,
) -> tuple[str, str]:
    payload = release.get("json_payload") or {}
    as_of = release["as_of"]
    run_id = release["run_id"]
    generated_at = str(payload.get("generated_at") or "—")
    codes = release["codes"]
    daily_delta = payload.get("daily_delta") if isinstance(payload.get("daily_delta"), dict) else None
    benchmarks = payload.get("benchmarks") if isinstance(payload.get("benchmarks"), dict) else {}
    stocks = payload.get("stocks") if isinstance(payload.get("stocks"), list) else []

    text_lines = [
        f"盘后投研数据底稿（{as_of}）",
        f"监控池：{len(codes)} 只（{', '.join(codes)}）",
        f"生成时间：{generated_at} | 版本：{run_id} | 质量门禁：PASSED",
        "",
    ]

    html_parts = [
        "<!doctype html><html><body style=\"font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;color:#1f2937;line-height:1.5;max-width:920px;margin:0 auto;padding:16px;\">",
        f"<h2 style=\"margin:0 0 8px 0;font-size:18px;color:#111827;\">盘后投研数据底稿（{html.escape(as_of)}）</h2>",
        (
            "<p style=\"margin:0 0 14px 0;font-size:13px;color:#4b5563;\">"
            f"监控池：{len(codes)} 只（{html.escape(', '.join(codes))}） ｜ "
            f"生成时间：{html.escape(generated_at)} ｜ 版本：<code>{html.escape(run_id)}</code> ｜ "
            "质量门禁：<strong style=\"color:#059669;\">PASSED</strong></p>"
        ),
    ]

    if key_expiry_info and key_expiry_info.get("configured") and key_expiry_info.get("status") in ("warning", "expired"):
        exp_dt = key_expiry_info.get("expires_at") or "未知"
        d_left = key_expiry_info.get("days_left")
        if key_expiry_info["status"] == "expired":
            notice = f"提醒：富途 OpenAPI Key 已于 {exp_dt} 过期（已超 {abs(int(d_left))} 天），请尽快登录后台续期。"
        elif d_left is not None:
            notice = f"提醒：富途 OpenAPI Key 将于 {exp_dt} 到期（剩余 {d_left} 天），请提前续期避免增量数据中断。"
        else:
            notice = f"提醒：FUTU_KEY_EXPIRES_AT={exp_dt} 格式异常，请检查 .env。"
        text_lines.insert(0, f"【{notice}】\n")
        html_parts.insert(
            1,
            "<div style=\"background:#fef3c7;border:1px solid #f59e0b;color:#92400e;padding:8px 12px;"
            f"border-radius:6px;margin:0 0 12px 0;font-size:13px;\"><strong>{html.escape(notice)}</strong></div>",
        )

    td_style = "border:1px solid #e5e7eb;padding:6px 8px;font-size:13px;"
    th_style = "border:1px solid #d1d5db;background:#f3f4f6;padding:6px 8px;font-size:13px;text-align:left;"

    if daily_delta and isinstance(daily_delta.get("items"), list) and daily_delta["items"]:
        prev_td = daily_delta.get("prev_trade_date") or ""
        period_lbl = f"{as_of} vs {prev_td}" if prev_td else as_of
        text_lines.append(f"【今日边际变化速览（{period_lbl}）】")
        html_parts.append(f"<h3 style=\"font-size:15px;margin:12px 0 6px 0;\">今日边际变化速览（{html.escape(period_lbl)}）</h3>")
        html_parts.append("<table style=\"border-collapse:collapse;width:100%;margin-bottom:14px;\">")
        html_parts.append(
            "<thead><tr>"
            f"<th style=\"{th_style}\">标的</th>"
            f"<th style=\"{th_style}text-align:right;\">收盘 / 日涨跌</th>"
            f"<th style=\"{th_style}text-align:right;\">成交额较前日</th>"
            f"<th style=\"{th_style}text-align:right;\">当日主力净流入</th>"
            f"<th style=\"{th_style}text-align:right;\">5日主力净流入</th>"
            f"<th style=\"{th_style}text-align:right;\">筹码获利比例</th>"
            f"<th style=\"{th_style}\">边际事件标签</th>"
            "</tr></thead><tbody>"
        )
        for it in daily_delta["items"]:
            name_code = f"{it.get('name') or it.get('code')} ({it.get('code')})"
            close_s = f"{_fmt_num(it.get('close'))} ({_fmt_signed(it.get('pct_change'))})"
            amt_s = _fmt_signed(it.get("amount_change_pct"))
            m1_s = _fmt_flow(it.get("main_in_flow_1d"))
            m5_s = _fmt_flow(it.get("main_in_flow_5d"))
            pr_val = _fmt_num(it.get("profit_ratio"), suffix="%")
            pr_d = it.get("profit_ratio_delta_pct")
            pr_s = f"{pr_val} ({pr_d:+.2f}pp)" if pr_d is not None else pr_val
            tags = it.get("event_tags") or []
            tags_s = " / ".join(str(t) for t in tags) if tags else "常规波动"

            text_lines.append(
                f"- {name_code}: {close_s} | 成交额较前日 {amt_s} | 主力1日 {m1_s} / 5日 {m5_s} | 获利比例 {pr_s} | {tags_s}"
            )
            html_parts.append(
                "<tr>"
                f"<td style=\"{td_style}\"><strong>{html.escape(name_code)}</strong></td>"
                f"<td style=\"{td_style}text-align:right;\">{html.escape(close_s)}</td>"
                f"<td style=\"{td_style}text-align:right;\">{html.escape(amt_s)}</td>"
                f"<td style=\"{td_style}text-align:right;\">{html.escape(m1_s)}</td>"
                f"<td style=\"{td_style}text-align:right;\">{html.escape(m5_s)}</td>"
                f"<td style=\"{td_style}text-align:right;\">{html.escape(pr_s)}</td>"
                f"<td style=\"{td_style}\">{html.escape(tags_s)}</td>"
                "</tr>"
            )
        html_parts.append("</tbody></table>")
    else:
        text_lines.append("【监控池收盘简表（纯扶摇 v2）】")
        html_parts.append("<h3 style=\"font-size:15px;margin:12px 0 6px 0;\">监控池收盘简表（纯扶摇 v2）</h3>")
        html_parts.append("<table style=\"border-collapse:collapse;width:100%;margin-bottom:14px;\">")
        html_parts.append(
            "<thead><tr>"
            f"<th style=\"{th_style}\">标的</th>"
            f"<th style=\"{th_style}text-align:right;\">收盘</th>"
            f"<th style=\"{th_style}text-align:right;\">日涨跌</th>"
            f"<th style=\"{th_style}text-align:right;\">PE-TTM</th>"
            f"<th style=\"{th_style}text-align:right;\">PB-MRQ</th>"
            "</tr></thead><tbody>"
        )
        for st in stocks:
            b = st.get("basic") or {}
            q = st.get("latest_quote") or {}
            v = st.get("valuation") or {}
            nc = f"{b.get('name') or b.get('code')} ({b.get('code')})"
            c_s = _fmt_num(q.get("close"))
            p_s = _fmt_signed(q.get("pct_change"))
            pe_s = _fmt_num(v.get("pe_ttm"))
            pb_s = _fmt_num(v.get("pb_mrq"))
            text_lines.append(f"- {nc}: 收盘 {c_s} ({p_s}) | PE-TTM {pe_s} | PB-MRQ {pb_s}")
            html_parts.append(
                "<tr>"
                f"<td style=\"{td_style}\"><strong>{html.escape(nc)}</strong></td>"
                f"<td style=\"{td_style}text-align:right;\">{html.escape(c_s)}</td>"
                f"<td style=\"{td_style}text-align:right;\">{html.escape(p_s)}</td>"
                f"<td style=\"{td_style}text-align:right;\">{html.escape(pe_s)}</td>"
                f"<td style=\"{td_style}text-align:right;\">{html.escape(pb_s)}</td>"
                "</tr>"
            )
        html_parts.append("</tbody></table>")

    if benchmarks:
        bench_text_items = []
        bench_html_items = []
        for _, b_st in benchmarks.items():
            if not isinstance(b_st, dict):
                continue
            label = f"{b_st.get('name') or b_st.get('thscode')} {_fmt_num(b_st.get('close'))} ({_fmt_signed(b_st.get('pct_1d'))})"
            bench_text_items.append(label)
            bench_html_items.append(html.escape(label))
        if bench_text_items:
            text_lines.append("")
            text_lines.append("宽基基准：" + " ｜ ".join(bench_text_items))
            html_parts.append(
                "<p style=\"margin:8px 0;font-size:13px;color:#374151;\"><strong>宽基基准：</strong>"
                + " ｜ ".join(bench_html_items)
                + "</p>"
            )

    disclaimer = "本邮件为确定性客观事实数据底稿，非投资建议；完整报告见附件 Markdown 文件。"
    text_lines.append("")
    text_lines.append(disclaimer)
    html_parts.append(
        "<hr style=\"border:none;border-top:1px solid #e5e7eb;margin:14px 0;\">"
        f"<p style=\"margin:0;font-size:12px;color:#6b7280;\">{html.escape(disclaimer)}</p>"
        "</body></html>"
    )
    return "\n".join(text_lines), "".join(html_parts)


def build_release_email_message(release: dict[str, Any], smtp_cfg: dict[str, Any]) -> EmailMessage:
    """构建带纯文本 + HTML 速览表 + Markdown 附件的订阅邮件对象。"""
    email_to = list(smtp_cfg.get("email_to") or [])
    smtp_user = str(smtp_cfg.get("smtp_user") or "").strip()
    smtp_from_name = str(smtp_cfg.get("smtp_from_name") or "A股投研数据底座").strip()
    as_of = release["as_of"]
    date_tag = as_of.replace("-", "")
    codes = release["codes"]

    key_exp = check_key_expiry(smtp_cfg.get("futu_key_expires_at"))
    plain_body, html_body = _render_email_bodies(release, key_expiry_info=key_exp)

    msg = EmailMessage()
    msg["Subject"] = f"[盘后投研底稿] {as_of} 监控池({len(codes)}只) 双源权威数据报告"
    msg["From"] = formataddr((smtp_from_name, smtp_user))
    msg["To"] = ", ".join(email_to)
    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype="html")
    msg.add_attachment(
        release["md_bytes"],
        maintype="text",
        subtype="markdown",
        filename=f"stock_analysis_report_{date_tag}.md",
    )
    return msg


def _recipients_digest(recipients: list[str]) -> str:
    canonical = ",".join(sorted(r.strip().lower() for r in recipients if r.strip()))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def send_release_email(
    release: dict[str, Any],
    smtp_cfg: dict[str, Any],
    *,
    state_path: Path | None = None,
    force: bool = False,
    dry_run: bool = False,
    smtp_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """通过标准 SMTP 发送已验签底稿至订阅合作伙伴（默认 QQ 邮箱 SSL 465）。"""
    host = str(smtp_cfg.get("smtp_host") or "").strip()
    port = int(smtp_cfg.get("smtp_port") or 465)
    use_ssl = bool(smtp_cfg.get("smtp_use_ssl", True))
    user = str(smtp_cfg.get("smtp_user") or "").strip()
    password = str(smtp_cfg.get("smtp_password") or "")
    recipients = list(smtp_cfg.get("email_to") or [])

    if not host or not user or not password or not recipients:
        raise DeliveryError("SMTP 配置不完整（需配置 SMTP_HOST、SMTP_USER、SMTP_PASSWORD 与 REPORT_EMAIL_TO）")

    rec_sha = _recipients_digest(recipients)
    eff_state_path = state_path or default_delivery_state_path()
    state = _load_state(eff_state_path)
    prev_email = state.get("email") if isinstance(state.get("email"), dict) else {}
    if (
        not force
        and prev_email.get("as_of") == release["as_of"]
        and prev_email.get("recipients_sha256") == rec_sha
    ):
        return {
            "status": "skipped_duplicate",
            "as_of": release["as_of"],
            "recipients": len(recipients),
        }

    msg = build_release_email_message(release, smtp_cfg)
    subject = str(msg["Subject"])

    if dry_run:
        return {
            "status": "dry_run",
            "subject": subject,
            "recipients": len(recipients),
            "attachment_bytes": len(release["md_bytes"]),
        }

    try:
        if smtp_factory is not None:
            client = smtp_factory(host, port, use_ssl)
        elif use_ssl:
            client = smtplib.SMTP_SSL(host, port, timeout=30, context=ssl.create_default_context())
        else:
            client = smtplib.SMTP(host, port, timeout=30)

        with client as server:
            if not use_ssl:
                server.starttls(context=ssl.create_default_context())
            _smtp_login(server, host, user, password)
            server.send_message(msg)
    except Exception as exc:
        safe_msg = _sanitize_secret(f"{type(exc).__name__}: {exc}", password)
        raise DeliveryError(f"SMTP 邮件发送失败：{safe_msg}") from exc

    state["email"] = {
        "as_of": release["as_of"],
        "md_sha256": release["md_sha256"],
        "recipients_sha256": rec_sha,
        "run_id": release["run_id"],
        "delivered_at": _now_local(),
    }
    _save_state(eff_state_path, state)

    return {
        "status": "sent",
        "subject": subject,
        "recipients": len(recipients),
    }


def send_alert_email(
    subject: str,
    body: str,
    smtp_cfg: dict[str, Any],
    *,
    dedup_key: str | None = None,
    state_path: Path | None = None,
    dry_run: bool = False,
    smtp_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """向 ALERT_EMAIL_TO（回退首收件人）发送系统告警邮件，支持脱敏与可选日内幂等去重。"""
    host = str(smtp_cfg.get("smtp_host") or "").strip()
    port = int(smtp_cfg.get("smtp_port") or 465)
    use_ssl = bool(smtp_cfg.get("smtp_use_ssl", True))
    user = str(smtp_cfg.get("smtp_user") or "").strip()
    password = str(smtp_cfg.get("smtp_password") or "")
    recipients = list(smtp_cfg.get("alert_to") or (smtp_cfg.get("email_to") or [])[:1])
    smtp_from_name = str(smtp_cfg.get("smtp_from_name") or "A股投研数据底座").strip()

    if not host or not user or not password or not recipients:
        raise DeliveryError("告警邮件 SMTP 配置不完整（需 SMTP_HOST、SMTP_USER、SMTP_PASSWORD 与 ALERT_EMAIL_TO/REPORT_EMAIL_TO）")

    safe_body = _sanitize_secret(body or "", password)
    safe_subject = _sanitize_secret(subject or "[系统告警]", password)

    eff_state_path = state_path or default_delivery_state_path()
    state = _load_state(eff_state_path)
    alerts_state = state.get("alerts") if isinstance(state.get("alerts"), dict) else {}
    today_tag = datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d")
    if dedup_key and alerts_state.get(dedup_key) == today_tag:
        return {"status": "skipped_duplicate", "recipients": len(recipients), "dedup_key": dedup_key}

    if dry_run:
        return {"status": "dry_run", "recipients": len(recipients), "subject": safe_subject}

    msg = EmailMessage()
    msg["Subject"] = safe_subject
    msg["From"] = formataddr((smtp_from_name, user))
    msg["To"] = ", ".join(recipients)
    msg.set_content(safe_body)
    html_body = (
        "<!doctype html><html><body style=\"font-family:-apple-system,BlinkMacSystemFont,sans-serif;color:#1f2937;\">"
        f"<h3 style=\"color:#b91c1c;margin:0 0 8px 0;\">{html.escape(safe_subject)}</h3>"
        f"<pre style=\"background:#f9fafb;border:1px solid #e5e7eb;padding:12px;border-radius:6px;white-space:pre-wrap;font-size:12px;\">{html.escape(safe_body)}</pre>"
        "</body></html>"
    )
    msg.add_alternative(html_body, subtype="html")

    factory = smtp_factory or _default_smtp_factory
    try:
        with factory(host, port, use_ssl) as server:
            if not use_ssl:
                server.starttls(context=ssl.create_default_context())
            _smtp_login(server, host, user, password)
            server.send_message(msg)
    except Exception as exc:
        raise DeliveryError(_sanitize_secret(f"告警邮件发送失败：{type(exc).__name__}: {exc}", password)) from exc

    if dedup_key:
        alerts_state[dedup_key] = today_tag
        state["alerts"] = alerts_state
        _save_state(eff_state_path, state)

    return {"status": "sent", "recipients": len(recipients), "subject": safe_subject}
