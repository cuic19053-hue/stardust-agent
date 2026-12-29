from __future__ import annotations

import logging
import os
import re
import sqlite3
import time
import uuid
from typing import Any

from .wopally_usage import UsageUnavailable, WopallyUsage
from .official_pricing import PRICE_VERSION, direct_flash_receipt
from .flat_pricing import choose_chat_price_micro
from . import observability as obs

logger = logging.getLogger("proposal_agent.metering")

_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|password)"
    r"(\s*[:=]\s*)([^\s,;]+)"
)
_BEARER_SECRET = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}")
_OPENAI_SECRET = re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")


def _safe_interaction_text(value: str) -> str:
    text = str(value or "")
    text = _SECRET_ASSIGNMENT.sub(r"\1\2[REDACTED]", text)
    text = _BEARER_SECRET.sub("Bearer [REDACTED]", text)
    return _OPENAI_SECRET.sub("[REDACTED]", text)[:200000]

class WorkbenchMeter:
    """Reserve each upstream request independently, including tool-loop requests."""

    # Each request records its price version in the ID so an old in-flight
    # request still settles at the price in effect when it was reserved.
    TEXT_HOLD_MICRO_CNY = 200_000
    FLAT_TEXT_MODELS = {"deepseek-v4-flash", "deepseek-v4.1-flash"}

    @staticmethod
    def flat_text_enabled() -> bool:
        return os.environ.get("WORKBENCH_FLAT_TEXT_PRICING", "").lower() == "true"

    def __init__(self, store: Any, user_id: str, api_key_id: int | None, project_id: str = ""):
        self.store = store
        self.user_id = user_id
        self.api_key_id = api_key_id
        self.project_id = project_id
        self.record_interaction_text = True
        self.purchase_project_images = False
        self.purchase_project_text = False
        self.flat_text_pricing = False
        self.background_reconciliation = (
            os.environ.get("BILLING_BACKGROUND_RECONCILIATION", "").lower() == "true"
        )
        self.usage = WopallyUsage(
            timeout=2 if self.background_reconciliation else 8,
            # Never hold an interactive response for a multi-page scan. The
            # background reconciler can safely verify larger snapshots.
            max_pages=1,
        )

    def reserve(
        self, model: str, hold_micro_cny: int | None = None, *, input_text: str = ""
    ) -> str:
        flat_text = self.flat_text_pricing and model in self.FLAT_TEXT_MODELS
        if flat_text and hold_micro_cny is not None:
            raise ValueError("固定文本计费不接受外部预留金额")
        request_id = f"{PRICE_VERSION}_{uuid.uuid4().hex}"
        if self.purchase_project_images:
            if model != "gpt-image-2" or hold_micro_cny != 2_000_000 or not self.project_id:
                raise ValueError("项目权益只允许预留项目配图")
            self.store.reserve_workbench_project_image(
                self.user_id, self.project_id, request_id, self.api_key_id,
            )
        elif self.purchase_project_text:
            self.store.reserve_workbench_project_text(
                self.user_id, self.project_id, request_id, model, self.api_key_id,
            )
        else:
            self.store.reserve_workbench_usage(
                self.user_id, request_id, model,
                choose_chat_price_micro() if flat_text else hold_micro_cny or self.TEXT_HOLD_MICRO_CNY,
                self.api_key_id,
            )
        if self.project_id and hasattr(self.store, "record_workbench_interaction"):
            try:
                self.store.record_workbench_interaction(
                    self.user_id, self.project_id, request_id, model,
                    input_text=_safe_interaction_text(input_text) if self.record_interaction_text else "",
                    status="started",
                )
            except Exception:
                try:
                    self.store.refund_workbench_usage(request_id, "interaction_log_unavailable")
                except Exception:
                    logger.warning("Could not refund reservation after interaction logging failed; request_id=%s", request_id)
                raise RuntimeError("本次对话无法安全保存，模型请求未发送。") from None
        obs.bind(owner_id=self.user_id, project_id=self.project_id)
        obs.emit("billing.reserved", stage="reserve_confirmed", status="accepted",
                 usage_request_id=request_id, metadata={"billable": True})
        return request_id

    def complete_interaction(self, request_id: str, model: str, output_text: str) -> None:
        if self.project_id and hasattr(self.store, "record_workbench_interaction"):
            try:
                self.store.record_workbench_interaction(
                    self.user_id, self.project_id, request_id, model,
                    output_text=_safe_interaction_text(output_text) if self.record_interaction_text else "",
                    status="completed",
                )
            except Exception:
                logger.warning("Model interaction output could not be saved; request_id=%s", request_id)

    def fail_interaction(
        self, request_id: str, model: str, error_code: str, *, status: str = "failed"
    ) -> None:
        if self.project_id and hasattr(self.store, "record_workbench_interaction"):
            try:
                self.store.record_workbench_interaction(
                    self.user_id, self.project_id, request_id, model,
                    status=status, error_code=error_code,
                )
            except Exception:
                logger.warning("Model interaction status could not be saved; request_id=%s", request_id)

    def settle(
        self, request_id: str, model: str, *, alternate_key_id: int | None = None,
        fixed_amount: bool = False,
    ) -> dict[str, Any] | None:
        if fixed_amount:
            event = self.store.get_workbench_usage_event(request_id)
            if not isinstance(event, dict) or event.get("model") != model:
                obs.emit("billing.reconciliation_pending", stage="ledger_confirmation",
                         status="pending", level="warning", usage_request_id=request_id,
                         code="BILLING_LEDGER_UNAVAILABLE")
                return None
            amount = int(event["reserved_micro_cny"])
            provider_id = ""
        else:
            found = None
            attempts = 1 if self.background_reconciliation else 3
            for attempt in range(attempts):
                try:
                    found = self.usage.find(request_id, self.api_key_id, model)
                    if found is None and alternate_key_id is not None:
                        found = self.usage.find(request_id, alternate_key_id, model)
                except UsageUnavailable:
                    logger.warning("Provider usage delayed or unavailable; request_id=%s", request_id)
                    obs.emit("billing.reconciliation_pending", stage="provider_usage", status="pending",
                             level="warning", usage_request_id=request_id, code="BILLING_RECONCILIATION_PENDING")
                    return None  # Keep the hold until an authoritative record is recovered.
                if found is not None:
                    break
                if attempt < attempts - 1:
                    time.sleep(0.35)
            if found is None:
                obs.emit("billing.reconciliation_pending", stage="provider_usage", status="pending",
                         level="warning", usage_request_id=request_id, code="BILLING_RECONCILIATION_PENDING")
                return None
            amount, provider_id = found
        try:
            result = self.store.settle_workbench_usage(request_id, amount, provider_id)
            if not isinstance(result, dict) or result.get("status") not in {"settled", "needs_review"}:
                raise RuntimeError("Invalid settlement response")
        except (RuntimeError, ValueError, PermissionError, sqlite3.Error):
            # The upstream answer already exists. A ledger outage (including
            # commit-then-timeout) must not discard it or replay paid inference.
            # The original durable reservation is retried by the worker.
            logger.warning("Ledger settlement deferred; request_id=%s", request_id)
            obs.emit("billing.reconciliation_pending", stage="ledger_confirmation",
                     status="pending", level="warning", usage_request_id=request_id,
                     code="BILLING_LEDGER_UNAVAILABLE")
            return None
        if result.get("status") == "needs_review":
            logger.error("Provider charge exceeded reservation; request_id=%s", request_id)
        obs.emit("billing.settled", stage="ledger_confirmed",
                 status="pending" if result.get("status") == "needs_review" else "completed",
                 usage_request_id=request_id, metadata={"billable": True})
        return result

    def record_unusable_response(
        self, request_id: str, model: str, direct_response: dict[str, Any] | None = None,
    ) -> None:
        # A missing deliverable does not establish zero cost. The relay hold
        # keeps its original lookup key. Only the direct response carries the
        # official provider's receipt.
        self.fail_interaction(request_id, model, "MODEL_EMPTY_RESULT")
        if direct_response is not None:
            verified = self._direct_receipt(request_id, direct_response)
            if verified is not None:
                amount, receipt = verified
                if self._capture_direct(request_id, amount, receipt, review_only=True):
                    logger.warning("Unusable direct result awaiting review request_id=%s", request_id)

    @staticmethod
    def _direct_receipt(request_id: str, response: dict[str, Any]) -> tuple[int, str] | None:
        try:
            return direct_flash_receipt(response)
        except (KeyError, TypeError, ValueError, OverflowError, OSError, NotImplementedError):
            obs.emit("billing.reconciliation_pending", stage="direct_receipt", status="pending",
                     level="warning", usage_request_id=request_id, code="DIRECT_USAGE_UNCONFIRMED")
            return None

    def _capture_direct(self, request_id, amount, receipt, *, review_only):
        code = "DIRECT_RECEIPT_WRITE_UNCONFIRMED"
        for _ in range(2):
            try:
                status = self.store.capture_direct_receipt(
                    self.user_id, request_id, amount, receipt, review_only,
                )
            except (RuntimeError, ValueError, OSError, sqlite3.Error):
                continue
            if status == "saved":
                return True
            if status == "conflict":
                code = "DIRECT_RECEIPT_CONFLICT"
                break
        logger.error("Direct receipt requires operator attention request_id=%s code=%s", request_id, code)
        obs.emit("billing.reconciliation_pending", stage="direct_receipt", status="pending",
                 level="error", usage_request_id=request_id, code=code)
        return False

    def settle_direct(self, request_id: str, response: dict[str, Any]) -> None:
        verified = self._direct_receipt(request_id, response)
        if verified is None:
            return
        self.settle_verified_receipt(request_id, *verified)

    def settle_verified_receipt(self, request_id: str, amount: int, receipt: str) -> None:
        if not self._capture_direct(request_id, amount, receipt, review_only=False):
            return
        # Retrying an acknowledged provider receipt is idempotent, including
        # a database commit whose HTTP response was lost. Never replay inference.
        for _ in range(2):
            try:
                result = self.store.settle_workbench_usage(request_id, amount, receipt)
                if result.get("status") in {"settled", "needs_review"}:
                    obs.emit("billing.settled", stage="direct_receipt", status=result["status"],
                             usage_request_id=request_id)
                    return
            except (RuntimeError, ValueError, OSError, AttributeError, sqlite3.Error):
                pass
        logger.warning("Saved direct receipt awaiting reconciliation request_id=%s", request_id)
        obs.emit("billing.reconciliation_pending", stage="direct_receipt", status="pending",
                 level="warning", usage_request_id=request_id, code="BILLING_LEDGER_UNAVAILABLE")

    def refund(self, request_id: str) -> dict[str, Any]:
        result = self.store.refund_workbench_usage(request_id, "provider_failed")
        obs.emit("billing.refunded", stage="ledger_confirmed", usage_request_id=request_id)
        return result
