"""富途牛牛 OpenAPI（https://webapi.futunn.com）传统 AppKey + 私钥签名只读适配器。

设计约定：
- 支持 Ed25519 与 RSA-SHA256（PKCS#1 v1.5 + SHA256）本地私钥签名；
- 签名原文严格为 5 段 `\\n` 连接：
  `{timestamp_ms}\\n{http_method}\\n{request_path}\\n{query_string}\\n{body_part}`
- `Authorization` 为签名结果 Base64 字符串（绝不加 `Bearer ` 前缀）；
- 最终发出的 query_string 与 POST raw JSON body bytes 与签名原文 100% 字节一致；
- 遇到 `ret_code == -12006` 自动调用 `/api/v1.0/server-time` 校准时钟偏移并重试 1 次；
- 遇到 HTTP 429 或 `ret_code in (-12011, -11)` 按 `Retry-After` 或指数退避重试；
- 任何异常与日志消息均绝不包含 API Key 或私钥内容；
- 零依赖 `legacy/` 与第三方非标准包（复用 Python 环境内置 `cryptography`）。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Callable, Sequence

import requests

DEFAULT_FUTU_BASE_URL = "https://webapi.futunn.com"

_PLAIN_ASHARE_RE = re.compile(r"^\d{6}$")
_SUFFIX_ASHARE_RE = re.compile(r"^(\d{6})\.(SH|SZ|BJ)$")
_FUTU_ASHARE_RE = re.compile(r"^(SH|SZ|BJ)\.(\d{6})$")
_FUTU_HK_RE = re.compile(r"^HK\.([A-Z0-9]+)$")
_FUTU_US_RE = re.compile(r"^US\.([A-Z][A-Z0-9.-]*)$")
_FUTU_FX_RE = re.compile(r"^FX\.([A-Z0-9]+)$")


class FutuError(RuntimeError):
    """富途 OpenAPI 基础异常。"""

    def __init__(
        self,
        message: str,
        *,
        ret_code: int | None = None,
        error_code: int | str | None = None,
    ) -> None:
        super().__init__(message)
        self.ret_code = ret_code
        self.error_code = error_code


class FutuAuthError(FutuError):
    """鉴权配置缺失、私钥解析失败、签名或时钟偏移异常（-12006/-12102/HTTP 401）。"""


class FutuPermissionError(FutuError):
    """权限或行情额度不足（-12009/-9/HTTP 403）。"""


class FutuRateLimitError(FutuError):
    """触发限流且重试耗尽（-12011/-11/HTTP 429）。"""


class FutuApiError(FutuError):
    """其他业务/协议异常（如无效标的 -7、接口不支持 -8 等）。"""


def _project_root() -> Path:
    return Path(__file__).resolve().parents[3]


_HEX_64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _sanitize_text(text: str, secret: str | None = None, extra_secrets: Sequence[str] = ()) -> str:
    if not text:
        return ""
    result = text
    for item in (secret, *extra_secrets):
        if item and item in result:
            result = result.replace(item, "[REDACTED]")
    return result


def _normalize_algo(algo: str | None) -> str:
    raw = (algo or "auto").strip().lower()
    if raw in ("", "auto"):
        return "auto"
    if raw == "ed25519":
        return "ed25519"
    if raw in ("rsa", "rsa-sha256", "rsa_sha256", "rs256"):
        return "rsa-sha256"
    raise FutuAuthError(f"不支持的富途签名算法配置：{raw!r}（可选 auto / ed25519 / rsa-sha256）")


def to_futu_symbol(code: str) -> str:
    """将 A 股 6 位代码、带后缀代码或富途标准代码统一规范为富途 symbol（如 SH.688825 / HK.00981 / US.MU）。"""
    if not isinstance(code, str):
        raise ValueError(f"标的代码必须是字符串：{code!r}")
    normalized = code.strip().upper()
    if not normalized:
        raise ValueError("标的代码不能为空")

    if _FUTU_ASHARE_RE.match(normalized) or _FUTU_HK_RE.match(normalized) or _FUTU_US_RE.match(normalized) or _FUTU_FX_RE.match(normalized):
        return normalized

    m_suffix = _SUFFIX_ASHARE_RE.match(normalized)
    if m_suffix:
        digits, exch = m_suffix.groups()
        return f"{exch}.{digits}"

    if _PLAIN_ASHARE_RE.match(normalized):
        if normalized.startswith(("60", "68", "90")):
            return f"SH.{normalized}"
        if normalized.startswith(("00", "20", "30")):
            return f"SZ.{normalized}"
        if normalized.startswith(("4", "8", "92")):
            return f"BJ.{normalized}"
        raise ValueError(f"无法识别 A 股交易所归属：{code!r}")

    raise ValueError(f"非法富途标的代码格式：{code!r}")


def from_futu_symbol(symbol: str) -> str:
    """返回富途 symbol 去掉市场前缀后的代码（如 SH.688825 -> 688825，US.MU -> MU）。"""
    return to_futu_symbol(symbol).split(".", 1)[1]


def _parse_env_file_multiline(path: Path) -> dict[str, str]:
    """解析 .env 文件，兼容跨行引号值（如标准多行 PEM 私钥）与普通单行变量。"""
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


def load_futu_config(env_path: str | Path | None = None) -> dict[str, str]:
    """按「环境变量 -> 本地 .env」顺序加载富途 OpenAPI AppKey 鉴权配置。"""
    target_env = Path(env_path).expanduser() if env_path is not None else _project_root() / ".env"
    parsed = _parse_env_file_multiline(target_env)

    def _get(name: str, default: str = "") -> str:
        from_env = os.environ.get(name)
        if from_env is not None and from_env.strip():
            return from_env.strip()
        return parsed.get(name, default).strip()

    api_key = _get("FUTU_API_KEY")
    if not api_key:
        raise FutuAuthError("未配置 FUTU_API_KEY；请在 .env 中设置或通过环境变量传入")

    private_key = _get("FUTU_PRIVATE_KEY")
    raw_key_path = _get("FUTU_PRIVATE_KEY_PATH")
    if not private_key and not raw_key_path:
        raise FutuAuthError(
            "未配置 FUTU_PRIVATE_KEY 或 FUTU_PRIVATE_KEY_PATH；请在 .env 中直接填入私钥内容或指定 PEM 文件路径"
        )
    private_key_path = str(Path(raw_key_path).expanduser()) if raw_key_path else ""

    sign_algo = _normalize_algo(_get("FUTU_SIGN_ALGO", "auto"))
    base_url = (_get("FUTU_BASE_URL", DEFAULT_FUTU_BASE_URL) or DEFAULT_FUTU_BASE_URL).rstrip("/")

    return {
        "api_key": api_key,
        "private_key": private_key,
        "private_key_path": private_key_path,
        "sign_algo": sign_algo,
        "base_url": base_url,
    }


def _import_crypto():
    """按需延迟导入 cryptography，避免纯扶摇/离线渲染场景强依赖加密库。"""
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa
    except ImportError as exc:
        raise FutuAuthError("未安装 cryptography 依赖，请执行 pip install cryptography") from exc
    return hashes, serialization, ed25519, padding, rsa


def load_private_key_from_text(key_text: str, algo: str = "auto"):
    """从私钥字符串加载 Ed25519 / RSA 私钥，返回 `(private_key, resolved_algo)`。

    支持格式：
    1. 标准 PEM 或单行 `\\n` 转义 PEM（包含 `-----BEGIN`）；
    2. 64 位十六进制 Ed25519 原始私钥（32 字节）；
    3. 纯 Base64 PKCS#8 / PKCS#1 DER；
    4. 32 字节或 64 字节（取前 32 字节 seed）纯 Base64 Ed25519 原始私钥。
    """
    expected_algo = _normalize_algo(algo)
    if not isinstance(key_text, str) or not key_text.strip():
        raise FutuAuthError("富途私钥内容不能为空")

    _, serialization, ed25519, _, rsa = _import_crypto()
    normalized = key_text.strip().replace("\\n", "\n")
    key = None

    if "-----BEGIN" in normalized:
        try:
            key = serialization.load_pem_private_key(normalized.encode("utf-8"), password=None)
        except Exception as exc:
            raise FutuAuthError(f"无法解析 PEM 私钥内容（{exc.__class__.__name__}）") from exc
    else:
        compact = "".join(normalized.split())
        if _HEX_64_RE.match(compact):
            try:
                key = ed25519.Ed25519PrivateKey.from_private_bytes(bytes.fromhex(compact))
            except Exception as exc:
                raise FutuAuthError(f"无法解析十六进制 Ed25519 私钥（{exc.__class__.__name__}）") from exc
        else:
            pad_len = (-len(compact)) % 4
            padded = compact + ("=" * pad_len)
            try:
                raw_bytes = base64.b64decode(padded, validate=True)
            except Exception as exc:
                raise FutuAuthError(f"无法识别富途私钥格式：非有效 PEM / Base64 / 64位 Hex（{exc.__class__.__name__}）") from exc

            try:
                key = serialization.load_der_private_key(raw_bytes, password=None)
            except Exception:
                if len(raw_bytes) == 32:
                    key = ed25519.Ed25519PrivateKey.from_private_bytes(raw_bytes)
                elif len(raw_bytes) == 64:
                    key = ed25519.Ed25519PrivateKey.from_private_bytes(raw_bytes[:32])
                else:
                    raise FutuAuthError(
                        f"无法解析 Base64 私钥（DER 解析失败且字节长度为 {len(raw_bytes)}，非 32/64 字节 Ed25519 原始私钥）"
                    )

    if isinstance(key, ed25519.Ed25519PrivateKey):
        resolved = "ed25519"
    elif isinstance(key, rsa.RSAPrivateKey):
        resolved = "rsa-sha256"
    else:
        raise FutuAuthError(f"不支持的私钥类型：{type(key).__name__}（仅支持 Ed25519 / RSA）")

    if expected_algo != "auto" and expected_algo != resolved:
        raise FutuAuthError(
            f"签名算法与私钥类型不匹配：配置为 {expected_algo}，实际私钥为 {resolved}"
        )
    return key, resolved


def load_private_key(path: str | Path, algo: str = "auto"):
    """加载本地 PEM 私钥（Ed25519 或 RSA），返回 `(private_key, resolved_algo)`。"""
    key_path = Path(path).expanduser()
    if not key_path.is_file():
        raise FutuAuthError(f"富途私钥文件不存在：{key_path}")
    try:
        key_text = key_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise FutuAuthError(f"读取富途私钥文件失败：{key_path} ({exc.__class__.__name__})") from exc
    return load_private_key_from_text(key_text, algo)


def _detect_key_algo(private_key, algo: str = "auto") -> str:
    _, _, ed25519, _, rsa = _import_crypto()
    expected_algo = _normalize_algo(algo)
    if isinstance(private_key, ed25519.Ed25519PrivateKey):
        resolved = "ed25519"
    elif isinstance(private_key, rsa.RSAPrivateKey):
        resolved = "rsa-sha256"
    else:
        raise FutuAuthError(f"不支持的私钥对象类型：{type(private_key).__name__}（仅支持 Ed25519 / RSA）")

    if expected_algo != "auto" and expected_algo != resolved:
        raise FutuAuthError(
            f"签名算法与私钥类型不匹配：配置为 {expected_algo}，实际私钥为 {resolved}"
        )
    return resolved


def build_canonical_string(
    timestamp_ms: int | str,
    method: str,
    path: str,
    query_string: str = "",
    body_bytes: bytes = b"",
) -> str:
    """构建富途 AppKey 签名原文（固定 5 段 `\\n` 连接，保留 4 个换行符）。"""
    body_part = hashlib.sha256(body_bytes).hexdigest() if body_bytes else ""
    return f"{timestamp_ms}\n{method.upper()}\n{path}\n{query_string}\n{body_part}"


def sign_request(
    private_key,
    algo: str,
    timestamp_ms: int | str,
    method: str,
    path: str,
    query_string: str = "",
    body_bytes: bytes = b"",
) -> str:
    """计算请求 Base64 签名（绝不附加 `Bearer ` 前缀）。"""
    resolved_algo = _detect_key_algo(private_key, algo)
    canonical = build_canonical_string(timestamp_ms, method, path, query_string, body_bytes)
    payload = canonical.encode("utf-8")

    if resolved_algo == "ed25519":
        signature = private_key.sign(payload)
    else:
        hashes, _, _, padding, _ = _import_crypto()
        signature = private_key.sign(payload, padding.PKCS1v15(), hashes.SHA256())
    return base64.b64encode(signature).decode("ascii")


def _parse_retry_after(headers: dict | None) -> float | None:
    if not headers:
        return None
    for k, v in headers.items():
        if str(k).lower() == "retry-after":
            try:
                delay = float(str(v).strip())
                if delay > 0:
                    return min(delay, 30.0)
            except ValueError:
                return None
    return None


class FutuClient:
    """富途牛牛 OpenAPI 只读客户端（AppKey + Ed25519/RSA-SHA256）。"""

    def __init__(
        self,
        api_key: str,
        private_key,
        sign_algo: str = "auto",
        *,
        base_url: str = DEFAULT_FUTU_BASE_URL,
        timeout: float = 20.0,
        session=None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_ms_fn: Callable[[], int] | None = None,
        nonce_fn: Callable[[], str] | None = None,
        max_retries: int = 3,
    ) -> None:
        cleaned_key = (api_key or "").strip()
        if not cleaned_key:
            raise FutuAuthError("FUTU_API_KEY 不能为空")
        if isinstance(private_key, (str, Path)):
            loaded_key, resolved_algo = load_private_key(private_key, sign_algo)
        else:
            loaded_key = private_key
            resolved_algo = _detect_key_algo(loaded_key, sign_algo)

        self._api_key = cleaned_key
        self._private_key = loaded_key
        self.sign_algo = resolved_algo
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._session = session if session is not None else requests.Session()
        self._sleep = sleep_fn
        self._clock_ms = clock_ms_fn if clock_ms_fn is not None else (lambda: int(time.time() * 1000))
        self._nonce_fn = nonce_fn if nonce_fn is not None else (lambda: uuid.uuid4().hex)
        self._max_retries = max(0, int(max_retries))
        self._time_offset_ms = 0

    @classmethod
    def from_config(cls, cfg: dict[str, str], **kwargs) -> "FutuClient":
        private_key_text = (cfg.get("private_key") or "").strip()
        private_key_path = (cfg.get("private_key_path") or "").strip()
        sign_algo = cfg.get("sign_algo") or "auto"
        if private_key_text:
            key, resolved_algo = load_private_key_from_text(private_key_text, sign_algo)
        elif private_key_path:
            key, resolved_algo = load_private_key(private_key_path, sign_algo)
        else:
            raise FutuAuthError("未配置 FUTU_PRIVATE_KEY 或 FUTU_PRIVATE_KEY_PATH")
        return cls(
            cfg.get("api_key") or "",
            key,
            resolved_algo,
            base_url=cfg.get("base_url") or DEFAULT_FUTU_BASE_URL,
            **kwargs,
        )

    @classmethod
    def from_env(cls, env_path: str | Path | None = None, **kwargs) -> "FutuClient":
        cfg = load_futu_config(env_path)
        return cls.from_config(cfg, **kwargs)

    def _sync_server_time(self) -> int:
        url = f"{self.base_url}/api/v1.0/server-time"
        try:
            resp = self._session.get(url, timeout=self.timeout)
        except Exception as exc:
            raise FutuAuthError(
                f"校准富途服务端时间失败：{_sanitize_text(str(exc), self._api_key)}"
            ) from exc

        try:
            payload = resp.json()
        except ValueError as exc:
            raise FutuAuthError(f"富途服务端时间接口返回非 JSON（HTTP {resp.status_code}）") from exc

        data = payload.get("data") if isinstance(payload, dict) else None
        raw_ms = None
        if isinstance(data, dict) and data.get("server_time_ms") is not None:
            raw_ms = data.get("server_time_ms")
        elif isinstance(payload, dict) and payload.get("server_time_ms") is not None:
            raw_ms = payload.get("server_time_ms")

        if raw_ms is None:
            raise FutuAuthError("富途服务端时间响应缺少 server_time_ms 字段")

        try:
            server_ms = int(str(raw_ms).strip())
        except ValueError as exc:
            raise FutuAuthError("富途服务端时间 server_time_ms 非法") from exc

        self._time_offset_ms = server_ms - int(self._clock_ms())
        return server_ms

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
    ):
        upper_method = method.upper()
        clean_params = (
            [(k, v) for k, v in params.items() if v is not None]
            if params
            else []
        )
        query_string = urllib.parse.urlencode(clean_params)
        url = f"{self.base_url}{path}" + (f"?{query_string}" if query_string else "")
        body_bytes = (
            json.dumps(json_body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            if json_body is not None
            else b""
        )

        calibrated = False
        rate_attempt = 0

        while True:
            ts_ms = int(self._clock_ms()) + self._time_offset_ms
            nonce = str(self._nonce_fn())
            signature = sign_request(
                self._private_key,
                self.sign_algo,
                ts_ms,
                upper_method,
                path,
                query_string,
                body_bytes,
            )
            headers = {
                "X-Api-Key": self._api_key,
                "X-Timestamp": str(ts_ms),
                "X-Nonce": nonce,
                "Authorization": signature,
            }
            if upper_method == "POST":
                headers["Content-Type"] = "application/json; charset=utf-8"

            try:
                if upper_method == "GET":
                    resp = self._session.get(url, headers=headers, timeout=self.timeout)
                elif upper_method == "POST":
                    resp = self._session.post(url, data=body_bytes, headers=headers, timeout=self.timeout)
                else:
                    raise ValueError(f"不支持的 HTTP 方法：{upper_method}")
            except (FutuError, ValueError):
                raise
            except Exception as exc:
                raise FutuApiError(
                    f"富途 API 网络请求失败（{path}）：{_sanitize_text(str(exc), self._api_key)}"
                ) from exc

            status = getattr(resp, "status_code", 200)
            resp_headers = getattr(resp, "headers", None)

            if status == 429:
                if rate_attempt < self._max_retries:
                    delay = _parse_retry_after(resp_headers)
                    if delay is None:
                        delay = float(min(2 ** rate_attempt, 8))
                    rate_attempt += 1
                    self._sleep(delay)
                    continue
                raise FutuRateLimitError(
                    f"富途 API 触发限流（HTTP 429，{path}）",
                    ret_code=-12011,
                )

            try:
                payload = resp.json()
            except ValueError as exc:
                if status == 401:
                    raise FutuAuthError(f"富途 API 鉴权失败（HTTP 401，{path}）") from exc
                if status == 403:
                    raise FutuPermissionError(f"富途 API 权限不足（HTTP 403，{path}）") from exc
                raise FutuApiError(f"富途 API 返回非 JSON（HTTP {status}，{path}）") from exc

            if not isinstance(payload, dict):
                raise FutuApiError(f"富途 API 返回异常响应结构（HTTP {status}，{path}）")

            raw_ret = payload.get("ret_code")
            ret_code = int(raw_ret) if isinstance(raw_ret, (int, float)) or (isinstance(raw_ret, str) and raw_ret.lstrip("-").isdigit()) else None
            ret_msg = _sanitize_text(str(payload.get("ret_msg") or ""), self._api_key)
            err_code = payload.get("error_code")

            if status == 401 and ret_code in (None, 0):
                raise FutuAuthError(f"富途 API 鉴权失败（HTTP 401，{path}）", ret_code=ret_code, error_code=err_code)
            if status == 403 and ret_code in (None, 0):
                raise FutuPermissionError(f"富途 API 权限不足（HTTP 403，{path}）", ret_code=ret_code, error_code=err_code)

            if ret_code == 0 and 200 <= status < 300:
                return payload.get("data")

            if ret_code == -12006:
                if not calibrated:
                    self._sync_server_time()
                    calibrated = True
                    continue
                raise FutuAuthError(
                    f"富途 API 鉴权或时钟校验失败（ret_code={ret_code}）：{ret_msg or 'auth_failed'}",
                    ret_code=ret_code,
                    error_code=err_code,
                )

            if ret_code == -12102:
                raise FutuAuthError(
                    f"富途 API 凭证已过期（ret_code={ret_code}）：{ret_msg or 'token_expired'}",
                    ret_code=ret_code,
                    error_code=err_code,
                )

            if ret_code in (-12009, -9):
                raise FutuPermissionError(
                    f"富途 API 权限不足（ret_code={ret_code}）：{ret_msg or 'permission_denied'}",
                    ret_code=ret_code,
                    error_code=err_code,
                )

            if ret_code in (-12011, -11):
                if rate_attempt < self._max_retries:
                    delay = _parse_retry_after(resp_headers)
                    if delay is None:
                        delay = float(min(2 ** rate_attempt, 8))
                    rate_attempt += 1
                    self._sleep(delay)
                    continue
                raise FutuRateLimitError(
                    f"富途 API 触发限流（ret_code={ret_code}）：{ret_msg or 'rate_limited'}",
                    ret_code=ret_code,
                    error_code=err_code,
                )

            raise FutuApiError(
                f"富途 API 调用失败（HTTP {status}，ret_code={ret_code}，{path}）：{ret_msg or 'unknown_error'}",
                ret_code=ret_code,
                error_code=err_code,
            )

    def get_permissions(self) -> dict:
        """1. 查询 OpenAPI 开通状态、额度与分市场行情权限。"""
        return self._request("GET", "/api/v1.0/quote/permissions")

    def get_snapshot(self, symbols: Sequence[str]):
        """2. 批量获取实时/盘后快照（单次最多 400 只）。"""
        norm = list(dict.fromkeys(to_futu_symbol(s) for s in symbols))
        if not norm:
            raise ValueError("symbols 不能为空")
        if len(norm) > 400:
            raise ValueError(f"单次快照最多支持 400 个标的，当前传入 {len(norm)} 个")
        return self._request("POST", "/api/v1.0/quote/snapshot", json_body={"code_list": norm})

    def get_capital_flow_history(
        self,
        symbol: str,
        *,
        period_type: str = "DAY",
        start: str | None = None,
        end: str | None = None,
        count: int = 10,
        next_time: str | int | None = None,
    ):
        """3. 获取个股主力/资金流历史序列。"""
        sym = to_futu_symbol(symbol)
        params = {
            "period_type": period_type,
            "start": start,
            "end": end,
            "count": count,
            "next_time": next_time,
        }
        return self._request("GET", f"/api/v1.0/quote/{sym}/capital-flow/history", params=params)

    def get_chip_distribution(
        self,
        symbol: str,
        *,
        date: str | None = None,
        count: int = 1,
        ktype: int = 2,
    ):
        """4. 获取个股筹码分布数据。"""
        sym = to_futu_symbol(symbol)
        params = {
            "date": date,
            "count": count,
            "ktype": ktype,
        }
        return self._request("GET", f"/api/v1.0/quote/{sym}/chip-distribution", params=params)

    def get_stock_connect_flow(self, symbol: str):
        """5. 获取沪深港通资金流/持股动向。"""
        sym = to_futu_symbol(symbol)
        return self._request("GET", f"/api/v1.0/quote/{sym}/stock-connect/flow")

    def get_analyst_consensus(self, symbol: str):
        """6. 获取卖方分析师一致预期与评级汇总。"""
        sym = to_futu_symbol(symbol)
        return self._request("GET", f"/api/v1.0/quote/{sym}/research/analyst-consensus")
