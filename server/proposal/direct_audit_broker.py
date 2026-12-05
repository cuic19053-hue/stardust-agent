"""Append the two content-free stages of one Spring account request on the private engine."""
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from . import observability as obs
from .direct_engine import authorize, engine_only

ACCOUNT_AUDIT_PATH = "/internal/direct/account-audit-append"


class _AccountOutcome(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    category: Literal["auth", "billing"]
    trace_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    owner_id: str | None = Field(default=None, pattern=r"(?i)^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    version: str = Field(pattern=r"^(?:[0-9a-f]{7,40}|unknown)$")
    started_ms: int = Field(ge=0, le=4102444800000)  # Unix milliseconds through 2100.
    duration_ms: int = Field(ge=0, le=1000000000000)  # Same ceiling as observability.write_event.
    http_status: int = Field(ge=100, le=599)
    interrupted: bool

    def events(self):
        started = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=self.started_ms)
        finished = started + timedelta(milliseconds=self.duration_ms)
        common = dict(trace_id=self.trace_id, http_request_id=self.trace_id, version=self.version,
                      environment=obs.environment(), event={"auth": "auth.operation", "billing": "billing.recharge"}[self.category])
        if self.owner_id is not None:
            common["owner_id"] = self.owner_id
        # The same Java trace produces the same two DB keys on redelivery.
        namespace = uuid.UUID(hex=self.trace_id)
        return [
            dict(common, event_id=str(uuid.uuid5(namespace, "received")), occurred_at=started.isoformat(),
                 stage="received", status="started", level="info"),
            dict(common, event_id=str(uuid.uuid5(namespace, "finished")), occurred_at=finished.isoformat(),
                 stage="response_interrupted" if self.interrupted else "response_returned",
                 status="failed" if self.http_status >= 400 else "completed",
                 level="error" if self.http_status >= 500 else "warning" if self.http_status >= 400 else "info",
                 duration_ms=self.duration_ms, http_status=self.http_status),
        ]


def register_account_audit(app):
    @app.post(ACCOUNT_AUDIT_PATH, include_in_schema=False)
    async def append_account_audit(request: Request):
        if not engine_only() or os.getenv("STARDUST_CREDENTIAL_BROKER", "").lower() != "true":
            raise HTTPException(404, "未找到操作")
        denied = authorize(request)
        if denied is not None:
            return denied
        if "authorization" in request.headers or request.query_params:
            raise HTTPException(422, "审计请求参数无效")
        raw = bytearray()
        async for part in request.stream():
            if len(raw) + len(part) > 512:
                raise HTTPException(413, "审计请求过大")
            raw.extend(part)
        try:
            outcome = _AccountOutcome.model_validate_json(raw)
        except ValidationError:
            raise HTTPException(422, "审计请求字段无效") from None
        if outcome.interrupted and outcome.http_status != 500:
            raise HTTPException(422, "审计请求状态无效")
        if not obs.enabled():
            return {"disabled": True}
        key = os.environ.get("OBSERVABILITY_WRITE_KEY")
        if not key:
            raise HTTPException(503, "审计写入暂不可用")
        try:
            result = await run_in_threadpool(obs.rpc, key, "append", {"events": outcome.events()})
        except (OSError, ValueError, TypeError, RuntimeError):
            raise HTTPException(503, "审计写入暂不可用") from None
        if not isinstance(result, dict) or type(result.get("written")) is not int or result["written"] != 2:
            raise HTTPException(503, "审计写入未完成")
        return {"written": 2}
