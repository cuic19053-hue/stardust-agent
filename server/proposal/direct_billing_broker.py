"""Fixed private aliases for the workbench's existing authenticated billing handlers."""
from contextvars import ContextVar
import hmac
import os
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request
from fastapi.routing import APIRoute

from .direct_engine import authorize, engine_only
from .supabase_store import request_identity


_PREFIX = "/internal/direct/business/"
# Keep the original verbs, request models, authentication, responses and ledger.
_ROUTES = {
    ("POST", "billing-redeem"): "/api/pay/redeem",
    ("GET", "billing-balance"): "/api/user/balance",
    ("POST", "billing-payment-notify"): "/api/pay/notify",
    ("GET", "billing-profit-summary"): "/api/admin/profit-summary",
    ("GET", "billing-usage-details"): "/api/admin/usage-details",
    ("GET", "billing-provider-health"): "/api/admin/provider-health",
    ("POST", "billing-provider-usage"): "/api/admin/provider-usage",
    ("POST", "billing-configure-reconcile"): "/api/admin/configure-reconcile-scheduler",
    ("POST", "billing-reconcile"): "/api/admin/reconcile-usage",
}
_USER = {"billing-redeem", "billing-balance", "billing-profit-summary", "billing-usage-details"}
_active = ContextVar("direct_billing_handler", default=None)
_CARD_RPCS = frozenset({
    "workbench_lookup_paired_voucher", "workbench_begin_card_redemption",
    "workbench_get_intent", "workbench_complete_paired_voucher",
    "workbench_complete_card_redemption", "workbench_set_card_redemption_status",
})


def billing_policy_path(method, path):
    if path.startswith(_PREFIX):
        return _ROUTES.get((method, path[len(_PREFIX):]))
    return None


def billing_capabilities(config):
    """Project only public flags and the operator-approved HTTPS shop link from app_config()."""
    card = config.get("card_redemption_enabled") is True
    voucher = config.get("voucher_redemption_enabled") is True
    url = config.get("card_shop_url", "")
    try:
        link = urlsplit(url)
        shop = url if (card or voucher) and link.scheme == "https" and link.hostname and link.username is None else ""
    except (ValueError, TypeError):
        shop = ""
    return {"card_redemption_enabled": card or voucher, "voucher_redemption_enabled": voucher,
            "preset_enabled": config.get("preset_enabled") is True, "card_shop_url": shop}


def allows_ledger_rpc(function):
    """Used inside SupabaseStore only while a fixed legacy handler is executing."""
    operation = _active.get()
    if operation == "billing-redeem":
        return function in _CARD_RPCS
    return operation == "billing-payment-notify" and function == "workbench_grant_payment_credits"


def _guard(operation):
    async def guarded(request: Request):
        if not engine_only() or os.getenv("STARDUST_CREDENTIAL_BROKER", "").lower() != "true":
            raise HTTPException(404, "未找到操作")
        denied = authorize(request)
        if denied is not None:
            raise HTTPException(denied.status_code, "业务服务身份无效")
        if operation in _USER:
            identity = request_identity.get() or {}
            scheme, _, token = request.headers.get("authorization", "").partition(" ")
            if (not identity.get("user_id") or scheme.lower() != "bearer" or not token.strip()
                    or not hmac.compare_digest(token.strip().encode(), identity.get("access_token", "").encode())):
                raise HTTPException(401, "请先登录后继续。")
        allowed_query = {"limit", "offset", "project_id"} if operation == "billing-usage-details" else set()
        if set(request.query_params) - allowed_query:
            raise HTTPException(422, "业务请求参数无效")
        if operation in ("billing-redeem", "billing-provider-usage"):
            field = "code" if operation == "billing-redeem" else "request_id"
            body = await request.json()
            if not isinstance(body, dict) or body.keys() != {field}:
                raise HTTPException(422, "业务请求字段无效")
        context = _active.set(operation)
        try:
            yield
        finally:
            _active.reset(context)
    return guarded


def register_billing_operations(app):
    """Mount after the original billing routes. Middleware maps aliases via billing_policy_path."""
    handlers = {(method, route.path): route.endpoint for route in app.routes
                if isinstance(route, APIRoute) for method in route.methods}
    for (method, operation), path in _ROUTES.items():
        app.add_api_route(_PREFIX + operation, handlers[method, path], methods=[method],
                          dependencies=[Depends(_guard(operation))], include_in_schema=False)
