"""Adapter from the public account API to the fixed Spring Auth and wallet commands."""
import json
import re

import httpx
from fastapi import HTTPException, Request

from . import cloud_business


_RETRY_AFTER = re.compile(r"[0-9]{1,12}|[A-Za-z]{3}, [0-9]{2} [A-Za-z]{3} [0-9]{4} [0-9]{2}:[0-9]{2}:[0-9]{2} GMT")


async def exchange(method: str, path: str, query: dict, body: dict | None, *, token: str | None = None) -> httpx.Response:
    try:
        reply = await cloud_business.async_call("/v1/auth/exchange", {
            "method": method, "path": path, "query": query, "body": body,
        }, token=token)
    except cloud_business.CloudBusinessError as exc:
        return httpx.Response(exc.status, json={"msg": str(exc)})

    # Only a status, Auth JSON and optionally Retry-After cross the internal boundary.
    if not isinstance(reply, dict):
        reply = {}
    status, payload = reply.get("status"), reply.get("payload")
    valid_status = type(status) is int and (200 <= status < 300 or 400 <= status <= 599)
    empty_logout = valid_status and status < 300 and path == "logout" and payload is None
    if not valid_status or "payload" not in reply or not (empty_logout or isinstance(payload, dict)):
        return httpx.Response(503, json={"msg": "认证服务暂不可用，请稍后重试。"})

    headers = {}
    retry = reply.get("retry_after")
    if isinstance(retry, str) and _RETRY_AFTER.fullmatch(retry):
        headers["Retry-After"] = retry
    return httpx.Response(status, headers=headers, json=payload)


async def sdk_response(request: Request, path: str, body: bytes) -> httpx.Response:
    query = dict(request.query_params)
    if len(query) != len(request.query_params.multi_items()):
        raise HTTPException(400, "认证请求无效。")
    try:
        payload = json.loads(body) if body else None
        if body and not isinstance(payload, dict):
            raise ValueError
        if body:
            # Reject non-finite numbers and unpaired surrogates before HTTP serialization.
            json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, RecursionError):
        raise HTTPException(400, "认证请求无效。") from None
    token = None
    authorization = request.headers.get("authorization")
    if authorization is not None:
        match = re.fullmatch(r"Bearer ([A-Za-z0-9._~+/=-]{1,16377})", authorization, re.IGNORECASE | re.ASCII)
        if not match:
            raise HTTPException(401, "认证请求无效。")
        token = match.group(1)
    return await exchange(request.method, path, query, payload, token=token)


def balance(token: str) -> dict:
    return cloud_business.call("/v1/accounts/balance", {}, token=token)
