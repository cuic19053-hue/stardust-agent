"""Internal commands to the Spring Boot business service on the configured cloud origin."""
from __future__ import annotations

import atexit
import asyncio
import os
import re
from urllib.parse import urlsplit

import httpx


class CloudBusinessError(RuntimeError):
    def __init__(self, status: int, detail: str = "业务服务暂不可用，请稍后重试。"):
        super().__init__(detail)
        self.status = status


def enabled() -> bool:
    return bool(os.environ.get("STARDUST_BUSINESS_URL"))


_worker_socket = "/run/ch-worker/business.sock"
_worker_local = os.environ.get("STARDUST_CH_QUEUE") == "1"
_engine_local = os.environ.get("STARDUST_CH_CALLBACK") == "1"
_callback_socket = "/run/ch-callback/business.sock"
if _worker_local and _engine_local:
    raise RuntimeError("Worker and private engine transports cannot share a process")
_worker_commands = frozenset(
    "/v1/worker/" + op for op in ("claim", "heartbeat", "checkpoint", "finish")
)


def _business_client():
    limits = httpx.Limits(max_connections=40, max_keepalive_connections=12, keepalive_expiry=30)
    socket = _worker_socket if _worker_local else _callback_socket if _engine_local else None
    return httpx.Client(
        transport=httpx.HTTPTransport(uds=socket, retries=0, limits=limits) if socket else None,
        trust_env=socket is None, timeout=httpx.Timeout(25, connect=5),
        follow_redirects=False, limits=limits,
    )


_client = _business_client()
atexit.register(_client.close)


def call(path: str, payload: dict, *, token: str | None = None, timeout: float | None = None):
    if _engine_local and (
        _worker_local or os.environ.get("STARDUST_ENGINE_ONLY", "").lower() != "true"
        or os.environ.get("STARDUST_BUSINESS_URL") != "http://127.0.0.1:18192"
        or path in _worker_commands
    ):
        raise CloudBusinessError(503)
    if _worker_local and (
        path not in _worker_commands or not token
        or os.environ.get("STARDUST_BUSINESS_URL") != "http://127.0.0.1:18092"
    ):
        raise CloudBusinessError(503)
    if path.startswith(("/v1/worker/review-engine/", "/v1/worker/receipt/")):
        from .direct_operations_broker import NOT_HANDLED, local_worker_call
        result = local_worker_call(path, payload, token)
        if result is not NOT_HANDLED:
            return result
    base = os.environ.get("STARDUST_BUSINESS_URL", "").rstrip("/")
    secret = os.environ.get("STARDUST_BUSINESS_SECRET", "")
    url = urlsplit(base)
    local = url.scheme == "http" and url.hostname == "127.0.0.1"
    if (not (url.scheme == "https" or local) or not url.hostname or url.username or url.password
            or url.query or url.fragment or len(secret) < 32 or secret != secret.strip()
            or not re.fullmatch(r"/v1/[a-zA-Z0-9/_-]+", path)):
        raise CloudBusinessError(503)
    headers = {"X-Stardust-Business": secret, "Cookie": ""}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        response = _client.post(base + path, json=payload, headers=headers,
                                timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT)
        if response.status_code >= 300:
            # The server returns curated errors; never expose upstream diagnostics.
            status = response.status_code if 400 <= response.status_code < 500 else 503
            raise CloudBusinessError(status, {
                401: "登录已过期，请重新登录。", 402: "可用积分不足，本次未提交模型任务。",
                403: "无权执行此操作。",
                404: "未找到记录。", 409: "操作未完成，请核对项目和额度后再试。",
                422: "请求字段格式不正确，请检查输入。", 429: "请求过于频繁，请稍后重试。",
            }.get(status, "业务服务暂不可用，请稍后重试。"))
        return response.json() if response.content else None
    except (httpx.HTTPError, ValueError):
        raise CloudBusinessError(503) from None


async def async_call(path: str, payload: dict, *, token: str | None = None):
    return await asyncio.to_thread(call, path, payload, token=token)
