"""腾讯连通性预检：单次严格超时的只读请求 + 稳定错误分类。

OPS-004：在发起 25 只逐股日线请求之前，先对腾讯做一次只读连通预检。目的：

- DNS 解析失败 / 连接失败 / TLS 失败（受限执行环境无 DNS 的典型症状）→
  ``environment_network_unavailable``，顶层任务立即失败退出，不逐股票重试 25 次、
  不浪费请求、不进入 enrich；
- 只读、严格超时（连接 2s / 读 5s）、requests 标准 trust_env：默认直连，
  代理仅可经运行环境 HTTP(S)_PROXY 环境变量注入，绝不写入代码/配置/plist；
- 稳定分类三选一：``environment_network_unavailable`` / ``source_unavailable`` /
  ``response_structure_error``，供顶层任务一次性明确记录。

本模块不写库、不写配置、不修改系统 DNS/网络设置。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import requests

# 稳定错误分类（OPS-004）
ENV_NETWORK_UNAVAILABLE = "environment_network_unavailable"  # DNS/连接/TLS 失败：环境无网络
SOURCE_UNAVAILABLE = "source_unavailable"                    # 已连上但源不可用：HTTP 4xx/5xx、读超时
RESPONSE_STRUCTURE = "response_structure_error"              # 已连上但响应结构异常

PREFLIGHT_TIMEOUT = 5.0  # 读超时（秒）；连接超时固定 2s

# 与 fetch_daily_tx 同一腾讯后端（fqkline/get），预检最能代表真实日线请求的连通性。
_PREFLIGHT_URL = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get"


class PreflightError(RuntimeError):
    """腾讯连通预检失败；``category`` 为稳定分类之一。"""

    def __init__(self, category: str, message: str):
        super().__init__(message)
        self.category = category


def _classify_error(exc: BaseException) -> str:
    """把一次请求异常映射为稳定分类。

    - ``requests.exceptions.SSLError``（TLS 失败）、``ConnectTimeout``、
      ``ConnectionError``（含 DNS 解析失败、连接被拒/重置）→
      ``environment_network_unavailable``；
    - ``HTTPError``（HTTP 4xx/5xx）、``Timeout``（读超时）→ ``source_unavailable``；
    - 其他请求异常保守归为 ``source_unavailable``。

    ``ConnectTimeout`` 同时是 ``ConnectionError`` 与 ``Timeout`` 的子类，必须先于两者判断。
    """
    if isinstance(exc, requests.exceptions.SSLError):
        return ENV_NETWORK_UNAVAILABLE
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return ENV_NETWORK_UNAVAILABLE
    if isinstance(exc, requests.exceptions.ConnectionError):
        return ENV_NETWORK_UNAVAILABLE
    if isinstance(exc, requests.exceptions.HTTPError):
        return SOURCE_UNAVAILABLE
    if isinstance(exc, requests.exceptions.Timeout):
        return SOURCE_UNAVAILABLE
    return SOURCE_UNAVAILABLE


def preflight_tencent(*, timeout: float = PREFLIGHT_TIMEOUT) -> None:
    """对腾讯 fqkline 端点做一次严格超时的只读连通预检。

    成功返回 None；失败抛 :class:`PreflightError`，``category`` 为稳定分类。
    连接超时 2s、读超时 ``timeout``（默认 5s）；requests 默认无重试、trust_env 为标准
    行为（直连为默认；代理仅可经 HTTP(S)_PROXY 环境变量注入）。
    """
    end = datetime.now().strftime("%Y-%m-%d")
    start = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    param = f"sh600519,day,{start},{end},10,qfq"
    try:
        response = requests.get(_PREFLIGHT_URL, params={"param": param}, timeout=(2.0, timeout))
        response.raise_for_status()
    except Exception as exc:
        category = _classify_error(exc)
        raise PreflightError(category, f"腾讯连通预检失败: {exc}") from exc
    try:
        payload = response.json()
    except ValueError as exc:
        raise PreflightError(RESPONSE_STRUCTURE, f"腾讯连通预检响应无法解析为 JSON: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        raise PreflightError(RESPONSE_STRUCTURE, "腾讯连通预检响应结构异常（顶层非 dict 或缺 data）")
