"""Private inference/Word runtime behind the direct Spring workbench."""
import hmac
import os
import re

from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute


def engine_only():
    return os.getenv("STARDUST_ENGINE_ONLY", "").lower() == "true"


def has_business_service():
    secret = os.environ.get("STARDUST_BUSINESS_SECRET", "")
    return bool(engine_only() and os.environ.get("STARDUST_BUSINESS_URL") and
                len(secret) >= 32 and secret == secret.strip())


_AI_PREFIX = "/internal/direct/ai/"
_PROJECT_PREFIX = "projects/{project_id}/"
_AI_METHODS = {
    "route": "POST", "model-config/test": "POST",
    "skill-cards": "GET", "health": "GET", "models/preset": "GET",
    **{_PROJECT_PREFIX + suffix: "POST" for suffix in (
        "chat", "search/papers", "search/knowledge", "search/materials", "search/official",
        "official/preview", "amendments/preview", "intake/propose", "facts/propose",
        "diagrams/propose", "review", "validate",
    )},
}
_WORKER_CALLBACKS = {"/api/material/internal/model", "/api/material/internal/image",
                     "/api/material/internal/settle"}


def register_ai_operations(app):
    # Resolve only the listed callables. FastAPI binds their original request
    # models and streaming responses directly, with no forwarding or wildcard route.
    handlers = {(method, route.path): route.endpoint for route in app.routes
                if isinstance(route, APIRoute) for method in route.methods}
    for operation, method in _AI_METHODS.items():
        endpoint = handlers[method, "/api/" + operation]
        app.add_api_route(_AI_PREFIX + operation, endpoint, methods=[method], include_in_schema=False)


def ai_policy_path(method, path):
    """Return the matching browser policy path for auth and scoped RAG consent."""
    if not path.startswith(_AI_PREFIX):
        return None
    operation = path.removeprefix(_AI_PREFIX)
    if operation.startswith("projects/"):
        parts = operation.split("/", 2)
        if len(parts) != 3 or not re.fullmatch(r"[a-f0-9]{32}", parts[1]):
            return None
        template = _PROJECT_PREFIX + parts[2]
    else:
        template = operation
    if _AI_METHODS.get(template) == method:
        return "/api/" + operation
    return None


def authorize(request):
    if not engine_only():
        if request.url.path.startswith("/internal/direct/"):
            return JSONResponse({"detail": "未找到操作"}, status_code=404)
        return None
    if not has_business_service() or not os.getenv("SUPABASE_URL") or not os.getenv("SUPABASE_PUBLISHABLE_KEY"):
        return JSONResponse({"detail": "业务服务尚未配置"}, status_code=503)
    path = request.url.path
    # Worker inference and receipt callbacks have their own scoped job/lease
    # authentication. These are kept reachable to separately running workers.
    if request.method == "POST" and path in _WORKER_CALLBACKS:
        return None
    secret = os.getenv("STARDUST_BUSINESS_SECRET", "").encode()
    supplied = request.headers.get("x-stardust-engine", "").encode()
    if len(secret) < 32 or not hmac.compare_digest(secret, supplied):
        return JSONResponse({"detail": "材料引擎需要服务身份"}, status_code=403)
    from .direct_billing_broker import billing_policy_path
    if (os.getenv("STARDUST_CREDENTIAL_BROKER", "").lower() == "true"
            and billing_policy_path(request.method, path) is not None):
        return None
    if ai_policy_path(request.method, path) is not None:
        return None
    if request.method == "POST" and re.fullmatch(r"/internal/direct/[a-z][a-z0-9-]*", path):
        return None
    return JSONResponse({"detail": "未找到引擎操作"}, status_code=404)
