"""Narrow server-side bridge used by the isolated document Worker.

The Worker never receives Wopally credentials or the user-config encryption
key. It can ask the Vercel API to relay an inference request only while it
holds a valid job lease and the one-time worker capability.
"""
from __future__ import annotations

import hmac
import json
import os
import urllib.error
import urllib.request
from typing import Any

from . import cloud_business
from .deepseek_fallback import switch_cloud_hold
from .supabase_http import supabase_urlopen


class MaterialWorkerBridgeError(RuntimeError):
    """A generic error that never includes the bearer capability or job data."""

    def __init__(self, message: str, status_code: int = 503):
        super().__init__(message)
        self.status_code = status_code


class MaterialWorkerBridge:
    def __init__(self, secret: str, job_id: str, lease: str):
        self.secret = secret
        self.job_id = job_id
        self.lease = lease
        self.supabase_url = os.environ.get("SUPABASE_URL", "").rstrip("/")
        self.publishable_key = os.environ.get("SUPABASE_PUBLISHABLE_KEY", "")
        if not self.supabase_url.startswith("https://") or not self.publishable_key:
            raise MaterialWorkerBridgeError("worker bridge unavailable")

    def _post(self, path: str, body: dict[str, Any], *, timeout: float = 15) -> Any:
        request = urllib.request.Request(
            f"{self.supabase_url}/rest/v1/rpc/{path}",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "apikey": self.publishable_key,
                "Authorization": f"Bearer {self.publishable_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with supabase_urlopen(request, timeout=timeout) as response:
                raw = response.read(1_000_001)
            if len(raw) > 1_000_000:
                raise MaterialWorkerBridgeError("worker bridge response too large")
            return json.loads(raw) if raw else None
        except MaterialWorkerBridgeError:
            raise
        except urllib.error.HTTPError as exc:
            raise MaterialWorkerBridgeError(
                "worker lease invalid" if exc.code in (401, 403) else "worker bridge unavailable",
                403 if exc.code in (401, 403) else 503,
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            # Deliberately suppress transport/body diagnostics; they can contain
            # capability inputs or private project metadata.
            raise MaterialWorkerBridgeError("worker bridge unavailable") from None

    def _java(self, action: str, **args):
        body = {**args, "id": self.job_id, "lease": self.lease}
        signed = {"reserve": ("model", "api_key_id"), "settle": ("amount", "provider_id"),
                  "refund": ("reason",), "switch": ("api_key_id",)}
        if action in signed:
            # Only the trusted inference relay has the full business key and the verified receipt.
            values = [str(body[name]) for name in ("id", "lease", "request_id", *signed[action])]
            message = "\n".join(["material-meter-v1", action, *values]).encode()
            key = os.environ.get("STARDUST_BUSINESS_SECRET", "")
            if len(key) < 32:
                raise MaterialWorkerBridgeError("worker meter unavailable")
            body["proof"] = hmac.digest(key.encode(), message, "sha256").hex()
        try:
            return cloud_business.call("/v1/worker/" + action, body, token=self.secret)
        except cloud_business.CloudBusinessError as exc:
            raise MaterialWorkerBridgeError("worker operation unavailable", exc.status) from None

    def context(self) -> dict[str, Any]:
        if cloud_business.enabled():
            result = self._java("context")
        else:
            result = self._post(
                "material_worker_context",
                {"p_secret": self.secret, "p_job_id": self.job_id, "p_lease": self.lease},
            )
        if not isinstance(result, dict):
            raise MaterialWorkerBridgeError("worker lease invalid", 403)
        return result

    def worker_rpc(self, action: str, **args: Any) -> Any:
        if cloud_business.enabled():
            if action not in {"reserve", "settle", "refund"}:
                raise ValueError("unsupported worker meter operation")
            return self._java(action, **args)
        return self._post(
            "material_worker_rpc",
            {
                "p_secret": self.secret,
                "p_action": action,
                "p_args": {"id": self.job_id, "lease": self.lease, **args},
            },
        )

    def record_model_interaction(
        self, request_id: str, model: str, input_text: str, output_text: str,
        status: str, error_code: str | None = None,
    ) -> Any:
        if cloud_business.enabled():
            return self._java("interaction", request_id=request_id, model=model, input_text=input_text[:200000],
                              output_text=output_text[:200000], status=status, error_code=error_code)
        return self._post(
            "material_worker_record_model_interaction",
            {
                "p_secret": self.secret,
                "p_job_id": self.job_id,
                "p_lease": self.lease,
                "p_request_id": request_id,
                "p_model": model,
                "p_input_text": input_text[:200000],
                "p_output_text": output_text[:200000],
                "p_status": status,
                "p_error_code": error_code,
            },
            # Terminal interaction logging is best effort and must not hold
            # an already-returned model result behind a long database timeout.
            timeout=15 if status == "started" else 3,
        )

    def authorize_byok(self, call_id: str, operation: str) -> Any:
        if cloud_business.enabled():
            return self._java("byok", call_id=call_id, operation=operation)
        return self._post(
            "material_worker_authorize_byok",
            {
                "p_secret": self.secret,
                "p_job_id": self.job_id,
                "p_lease": self.lease,
                "p_call_id": call_id,
                "p_operation": operation,
            },
        )


class MaterialWorkerMeterStore:
    """WorkbenchMeter adapter bound to one authenticated job lease."""

    def __init__(self, bridge: MaterialWorkerBridge):
        self.bridge = bridge

    def capture_direct_receipt(self, user_id, request_id, amount, provider_id, review_only):
        from .direct_receipt_recovery import capture_cloud
        return capture_cloud(self.bridge.supabase_url, self.bridge.publishable_key, user_id,
                             request_id, amount, provider_id, review_only, kind="material",
                             job=self.bridge.job_id, worker=self.bridge.secret)

    def switch_workbench_to_direct(self, user_id, request_id, key_id):
        if cloud_business.enabled():
            return self.bridge._java("switch", request_id=request_id, api_key_id=key_id) is True
        return switch_cloud_hold(user_id, request_id, key_id, job_kind="material",
                                 job_id=self.bridge.job_id, lease=self.bridge.lease)

    def reserve_workbench_usage(self, user_id, request_id, model, amount, api_key_id=None):
        return self.bridge.worker_rpc(
            "reserve", request_id=request_id, model=model, api_key_id=api_key_id
        )

    def settle_workbench_usage(self, request_id, amount, provider_id):
        return self.bridge.worker_rpc(
            "settle", request_id=request_id, amount=amount, provider_id=provider_id
        )

    def get_workbench_usage_event(self, request_id):
        return None

    def refund_workbench_usage(self, request_id, reason="provider_error"):
        return self.bridge.worker_rpc("refund", request_id=request_id, reason=reason)

    def record_workbench_interaction(
        self, user_id, project_id, request_id, model, *, input_text="", output_text="",
        status="started", error_code=None,
    ):
        self.bridge.record_model_interaction(
            request_id, model, input_text, output_text, status, error_code
        )
