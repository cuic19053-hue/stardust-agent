"""Fixed, private operations for Java's direct workbench. Secrets stay on the engine."""
import base64
import hashlib
import hmac
import json
import os
import re
import urllib.error
import urllib.request
from urllib.parse import urlsplit
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request

from .direct_engine import authorize, engine_only
from .supabase_http import supabase_urlopen

ID = r"[0-9a-f]{32}"
DIGEST = r"[0-9a-f]{64}"
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
USAGE = r"(?:o2x1_|o90v1_|m12_)?" + ID
WORKER_PATHS = frozenset({"/internal/direct/ops-review-tick", "/internal/direct/ops-review-configure"})
NOT_HANDLED = object()
_signed_delivery = ContextVar("broker_signed_review_delivery", default=None)


def enabled():
    return engine_only() and os.getenv("STARDUST_CREDENTIAL_BROKER", "").lower() == "true"


def _require(ok, status=422):
    if not ok:
        raise HTTPException(status, "操作未获接受")


def _keys(body, required="", optional=""):
    required = set(required.split())
    _require(isinstance(body, dict) and required <= body.keys() <= required.union(optional.split()))


def _match(value, pattern):
    _require(isinstance(value, str) and re.fullmatch(pattern, value))


def _integer(value, maximum=2**31 - 1, minimum=0):
    _require(type(value) is int and minimum <= value <= maximum)


def _text(value, maximum, minimum=0):
    _require(isinstance(value, str) and minimum <= len(value) <= maximum)


def _secret(name, *, exact=None):
    secret = os.environ.get(name, "")
    _require(len(secret) >= 32 and secret == secret.strip() and
             (exact is None or len(secret) == exact), 503)
    return secret


def _equal(supplied, expected):
    _require(isinstance(supplied, str) and hmac.compare_digest(supplied.encode(), expected.encode()), 403)


def _service(request: Request):
    _require(enabled(), 404)
    rejection = authorize(request)
    if rejection is not None:
        raise HTTPException(rejection.status_code, "服务身份无效")
    _require(not request.query_params)
    if request.url.path not in WORKER_PATHS:
        token, _ = _session()
        scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
        _require(scheme.lower() == "bearer" and hmac.compare_digest(supplied.strip().encode(), token.encode()), 401)


def _post(token, resource, payload):
    # All resource names are literals at the call sites below. Never take a URL,
    # header, REST filter, RPC name or DB identity from the request body.
    key = os.environ.get("SUPABASE_PUBLISHABLE_KEY", "")
    origin = os.environ.get("SUPABASE_URL", "").rstrip("/")
    url = urlsplit(origin)
    _require(key and url.hostname and not (url.username or url.password or url.query or url.fragment or url.path)
             and (url.scheme == "https" or url.scheme == "http" and url.hostname == "127.0.0.1"), 503)
    req = urllib.request.Request(origin + "/rest/v1/" + resource, method="POST",
        headers={"apikey": key, "Authorization": "Bearer " + (key if token is None else token),
                 "Content-Type": "application/json", "Prefer": "return=representation"},
        data=json.dumps(payload, ensure_ascii=False).encode())
    try:
        with supabase_urlopen(req, timeout=18) as response:
            raw = response.read(16_000_001)
        _require(len(raw) <= 16_000_000, 502)
        return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raise HTTPException(exc.code if exc.code in (400, 401, 403, 404, 409, 413, 422, 429) else 503,
                            "数据库操作未确认") from None
    except (ValueError, OSError):
        raise HTTPException(503, "数据库操作未确认") from None


def _session():
    from .supabase_store import request_identity
    identity = request_identity.get()
    _require(identity and identity.get("access_token") and identity.get("user_id"), 401)
    return identity["access_token"], identity["user_id"]


def _owned(store, body, *, legacy_id=False):
    pid = body.get("project_id")
    _match(pid, r"[A-Za-z0-9_-]{1,128}" if legacy_id else ID)
    token, owner = _session()
    # Read under the verified user JWT. The write RPC checks auth.uid() again
    # in its own transaction, including project/job/lease or revision fences.
    try:
        rows = store._rest("projects", params={"id": "eq." + pid, "owner_id": "eq." + owner,
                                               "select": "id,owner_id", "limit": "1"})
    except (RuntimeError, OSError):
        raise HTTPException(503, "项目核验失败") from None
    _require(rows == [{"id": pid, "owner_id": owner}], 404)
    return token, owner


# Worker transport, job payloads and historical project hints are never
# returned by the result reader. Export checks need the original source data.
_PRIVATE_FIELDS = frozenset("""
    lease lease_hash lease_until trusted_submission config config_ciphertext ciphertext llm_config
    last_model_config api_key image_api_key access_token refresh_token authorization service_role_key supabase_service_role_key
    upload_url download_url image_upload_url image_download_url downloads worker_secret backend_secret
""".split())


def _without_credentials(value):
    if isinstance(value, list):
        return [_without_credentials(v) for v in value]
    if isinstance(value, dict):
        return {k: _without_credentials(v) for k, v in value.items()
                if k.lower() not in _PRIVATE_FIELDS}
    return value


def _material_result(store, body):
    _keys(body, "project_id id", "offset digest")
    _require(("offset" in body) == ("digest" in body))
    if "offset" in body:
        _integer(body["offset"], 16_000_000, 1)
        _match(body["digest"], DIGEST)
    _match(body["id"], ID)
    token, owner = _owned(store, body)
    _require(all(os.getenv(flag, "").lower() == "true" for flag in
                 ("MATERIAL_PIPELINE_ENABLED", "MATERIAL_HARDENED_READY")), 404)
    row = _post(token, "rpc/material_jobs_api", {"p_action": "raw",
                "p_args": {"id": body["id"], "project_id": body["project_id"]},
                "p_secret": _secret("MATERIAL_SUBMIT_SECRET")})
    _require(isinstance(row, dict) and row.get("project_id") == body["project_id"]
             and row.get("id") == body["id"] and row.get("owner_id") == owner, 404)
    _require(row.get("status") == "completed", 409)
    _require(isinstance(row.get("payload"), dict) and isinstance(row.get("result"), dict), 502)
    fields = ["output_path", "base_revision", "input_snapshot"]
    if row.get("kind") == "export":
        fields += ["project", "documents", "messages"]
    result = {k: row[k] for k in ("id", "owner_id", "project_id", "kind", "target", "status", "result")}
    result["payload"] = {k: row["payload"][k] for k in fields if k in row["payload"]}
    projected = _without_credentials(result)
    # Historic export snapshots can exceed the Vercel response size limit.
    # Every page repeats the owner/job checks and is bound to the same result.
    encoded = json.dumps(projected, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
    _require(len(encoded) <= 16_000_000, 413)
    if len(encoded) <= 2_500_000 and "offset" not in body:
        return projected
    digest = hashlib.sha256(encoded).hexdigest()
    _require(body.get("digest", digest) == digest, 409)
    offset = body.get("offset", 0)
    _require(offset < len(encoded))
    return {"size": len(encoded), "digest": digest, "offset": offset,
            "page": base64.b64encode(encoded[offset:offset + 2_500_000]).decode("ascii")}


def _cleanup(store, body, *, paths):
    _keys(body, "project_id offset" if paths else "project_id")
    token, owner = _owned(store, body, legacy_id=True)
    args = {"p_action": "cleanup_paths" if paths else "has_jobs", "p_args": dict(body)}
    if paths:
        _integer(body["offset"], 1_000_000)
        args["p_args"]["limit"] = 500
        args["p_secret"] = _secret("MATERIAL_SUBMIT_SECRET")
    result = _post(token, "rpc/material_jobs_api", args)
    if not paths:
        _require(type(result) is bool, 502)
        return result
    prefix = re.escape(f"{owner}/{body['project_id']}/_material/")
    _require(isinstance(result, list) and len(result) <= 500, 502)
    for row in result:
        _require(isinstance(row, dict) and row.keys() == {"output_path", "image_path"}, 502)
        for field, suffix in (("output_path", r"[.]zip"), ("image_path", r"-image[.]png")):
            value = row[field]
            _require(value is None or isinstance(value, str) and re.fullmatch(prefix + ID + suffix, value), 502)
    return result


def _review_secrets():
    _require(os.environ.get("CLOUD_REVIEW_ENABLED", "").lower() == "true", 404)
    return _secret("REVIEW_WORKER_SECRET", exact=64), _secret("WORKBENCH_BACKEND_SECRET", exact=64)


def _origin():
    # The direct configure RPC independently validates the public DNS origin.
    value = os.environ.get("STARDUST_SCHEDULER_PUBLIC_ORIGIN", "").rstrip("/").lower()
    _require(re.fullmatch(r"https://(?:[a-z0-9-]+[.])+[a-z0-9-]+(?::[1-9][0-9]{0,4})?", value), 503)
    return value


def _review(store, action, body, platform_ready):
    worker, backend = _review_secrets()
    if action == "ready":
        _keys(body)
        token, _ = _session()
        result = _post(token, "rpc/proposal_review_scheduler_ready", {"p_worker": worker, "p_origin": _origin()})
        _require(type(result) is bool, 502)
        return result
    token, _ = _owned(store, body)
    if action in ("list", "get"):
        _keys(body, "project_id id" if action == "get" else "project_id")
        if action == "get":
            _match(body["id"], ID)
        return _post(token, "rpc/proposal_review_api", {"p_action": action, "p_args": body})
    _keys(body, "project_id key fingerprint mode origin graph_version", "parent_id")
    _text(body["key"], 160, 1)
    _match(body["fingerprint"], DIGEST)
    if body.get("parent_id") is not None:
        _match(body["parent_id"], ID)
    _require(body["graph_version"] in ("proposal-review-cloud-v2", "proposal-review-cloud-v3"))
    _require(body["origin"] in ("manual", "chat_draft", "section_generation", "material_confirmation"))
    if action == "followup":
        _require(body["mode"] == "rules")
    else:
        _require(body["mode"] in ("rules", "model") and body["origin"] == "manual")
    if body["mode"] == "model":
        _require(platform_ready(), 503)
    return _post(token, "rpc/proposal_review_submit_direct", {"p_worker": worker, "p_origin": _origin(),
                 "p_secret": backend, "p_args": body})


_JOURNAL_FIELDS = {
    "recent": ("project_id", "id offset"), "detail": ("project_id id", "offset"),
    "resolve": ("project_id id", "lease"),
    "lookup": ("project_id key_hash request_hash", "id lease message"),
    "open": ("project_id lease key_hash request_hash input_digest snapshot message", "id"),
    "open_v2": ("project_id lease key_hash request_hash input_digest snapshot message", "id"),
    "begin": ("project_id id lease idx kind request_hash", "keyed_trial"),
    "record": ("project_id id lease idx result", ""), "complete": ("project_id id lease result", ""),
    "suspend": ("project_id id lease", ""),
}


def run_journal(store, action, body):
    _require(action in _JOURNAL_FIELDS, 404)
    _keys(body, *_JOURNAL_FIELDS[action])
    token, _ = _owned(store, body)
    if action in ("detail", "resolve", "begin", "record", "complete", "suspend"):
        _match(body["id"], ID)
    for field in ("key_hash", "request_hash", "input_digest", "lease"):
        if field in body:
            _match(body[field], DIGEST)
    if "message" in body:
        _text(body["message"], 12000, 1)
    if "snapshot" in body:
        snapshot = body["snapshot"]
        _require(isinstance(snapshot, dict) and isinstance(snapshot.get("project"), dict)
                 and snapshot["project"].get("id") == body["project_id"])
    if "idx" in body:
        _integer(body["idx"])
    if "offset" in body:
        _integer(body["offset"])
    if action == "begin":
        _require(body["kind"] in ("model", "tool", "trial"))
        if "keyed_trial" in body:
            _require(type(body["keyed_trial"]) is bool and body["kind"] == "trial")
    result = _post(token, "rpc/proposal_agent_turn", {"p_secret": _secret("WORKBENCH_BACKEND_SECRET"),
                   "p_action": action, "p_args": body})
    return _without_credentials(result)


def _receipt(token, owner, kind, job, worker, body):
    _match(body["request_id"], USAGE)
    _match(body["provider_id"], r"(deepseek|bailian)_[A-Za-z0-9_-]{1,100}")
    _integer(body["amount"], 999999999999)
    _require(type(body["review_only"]) is bool)
    result = _post(token, "rpc/workbench_capture_direct_receipt", {
        "p_backend": _secret("WORKBENCH_BACKEND_SECRET"), "p_owner": owner, "p_kind": kind,
        "p_job": job, "p_worker": worker, "p_request": body["request_id"], "p_provider": body["provider_id"],
        "p_amount": body["amount"], "p_review_only": body["review_only"],
    })
    _require(result in ("saved", "conflict"), 502)
    return result


def operations_router(get_store, platform_ready=lambda: False):
    router = APIRouter(prefix="/internal/direct", dependencies=[Depends(_service)], include_in_schema=False)

    @router.post("/ops-material-result")
    def material_result(body: dict):
        return _material_result(get_store(), body)

    @router.post("/ops-material-cleanup")
    def material_cleanup(body: dict):
        return _cleanup(get_store(), body, paths=True)

    @router.post("/ops-material-has-jobs")
    def material_has_jobs(body: dict):
        return _cleanup(get_store(), body, paths=False)

    # Bind literal paths and close over a server-selected action. No action
    # path parameter or overridable FastAPI query parameter is exposed.
    def review_handler(action):
        def endpoint(body: dict):
            return _review(get_store(), action, body, platform_ready)
        return endpoint

    def journal_handler(action):
        def endpoint(body: dict):
            return run_journal(get_store(), action, body)
        return endpoint

    for action in ("ready", "submit", "followup", "list", "get"):
        router.add_api_route("/ops-review-" + action, review_handler(action), methods=["POST"])
    for action in _JOURNAL_FIELDS:
        router.add_api_route("/ops-journal-" + action.replace("_", "-"), journal_handler(action), methods=["POST"])

    @router.post("/ops-review-configure")
    def review_configure(body: dict, request: Request):
        _keys(body, "enabled")
        _require(type(body["enabled"]) is bool)
        auth = request.headers.get("authorization", "")
        _require(auth.startswith("Bearer "), 403)
        _equal(auth[7:], _secret("REVIEW_CONFIGURE_SECRET"))
        return _post(None, "rpc/proposal_review_configure_direct", {
            "p_backend": _secret("WORKBENCH_BACKEND_SECRET"),
            "p_worker": _secret("REVIEW_WORKER_SECRET", exact=64),
            "p_origin": _origin() if body["enabled"] else None, "p_enabled": body["enabled"],
        })

    @router.post("/ops-review-tick")
    def review_tick(body: dict):
        from .cloud_review import valid_delivery, run_delivery
        _keys(body, "delivery_id timestamp signature")
        for name in body:
            _require(isinstance(body[name], str))
        worker, _ = _review_secrets()
        _require(valid_delivery(body["delivery_id"], body["timestamp"], body["signature"], worker), 403)
        mark = _signed_delivery.set(body["delivery_id"])
        try:
            return run_delivery(get_store(), body["delivery_id"])
        finally:
            _signed_delivery.reset(mark)

    @router.post("/ops-message-append")
    def message(body: dict):
        _keys(body, "project_id role content")
        _require(body["role"] in ("user", "assistant", "system"))
        _text(body["content"], 500000)
        token, _ = _owned(get_store(), body)
        return _post(token, "rpc/append_project_message", {"p_" + k: v for k, v in body.items()})

    @router.post("/ops-token-usage")
    def token_usage(body: dict):
        counts = ("prompt_tokens", "completion_tokens", "total_tokens", "latency_ms")
        _keys(body, "project_id task_type model key_fingerprint " + " ".join(counts))
        for field in counts:
            _integer(body[field])
        _text(body["model"], 255, 1)
        _text(body["task_type"], 120, 1)
        _text(body["key_fingerprint"], 255)
        token, _ = _owned(get_store(), body)
        identifier = uuid.uuid4().hex
        _post(token, "token_usages", {**body, "id": identifier, "created_at": datetime.now(timezone.utc).isoformat()})
        return {"id": identifier}

    @router.post("/ops-model-interaction")
    def interaction(body: dict):
        _keys(body, "project_id model request_id status input_text output_text error_code")
        _match(body["request_id"], USAGE)
        _text(body["model"], 120, 1)
        _require(body["status"] in ("started", "completed", "failed", "unknown"))
        for field in ("input_text", "output_text"):
            _text(body[field], 200000)
        if body["error_code"] is not None:
            _match(body["error_code"], r"[A-Z_]{1,80}")
        token, owner = _owned(get_store(), body)
        args = {"p_" + k: v for k, v in body.items()}
        return _post(token, "rpc/workbench_backend_record_model_interaction", {
            **args, "p_user_id": owner, "p_server_secret": _secret("WORKBENCH_BACKEND_SECRET"),
        })

    @router.post("/ops-user-receipt")
    def user_receipt(body: dict):
        _keys(body, "request_id provider_id amount review_only")
        token, owner = _session()
        return _receipt(token, owner, "user", "", "", body)

    return router


_REVIEW_COMMANDS = {
    "context": "", "progress": "step", "save_report": "report", "event": "node duration_ms",
    "model_begin": "", "model_result": "result", "checkpoint_get": "checkpoint_id",
    "checkpoint_put": "body", "checkpoint_writes": "checkpoint_id task_id writes",
    "reserve": "request_id model api_key_id", "settle": "request_id amount provider_id",
    "refund": "request_id", "interaction": "request_id status input_text output_text",
    "yield": "", "finish": "", "recover": "", "fail": "",
    "switch": "owner request_id api_key_id",
}


def _local_review(action, body, token):
    worker, _ = _review_secrets()
    _equal(token, worker)
    if action == "claim":
        _keys(body, "delivery_id")
        _match(body["delivery_id"], UUID)
        _require(body["delivery_id"] == _signed_delivery.get(), 403)
    elif action == "health":
        _keys(body)
    else:
        _require(action in _REVIEW_COMMANDS, 404)
        _keys(body, "id lease " + _REVIEW_COMMANDS[action], "part" if action == "model_begin" else "")
        _match(body["id"], ID)
        _match(body["lease"], ID)
    if action == "switch":
        _match(body["request_id"], USAGE)
        _match(body["owner"], UUID)
        _integer(body["api_key_id"], 2**63 - 1, 1)
        row = _local_review("context", {"id": body["id"], "lease": body["lease"]}, token)
        _require(isinstance(row, dict) and row.get("owner_id") == body["owner"], 403)
        from .deepseek_fallback import switch_cloud_hold
        return switch_cloud_hold(row["owner_id"], body["request_id"], body["api_key_id"],
                                 job_kind="review", job_id=body["id"], lease=body["lease"])
    # The checked worker API consumes a one-use delivery on claim. All other
    # mutations require the active job lease inside the same DB transaction.
    return _post(None, "rpc/proposal_review_worker", {"p_secret": worker, "p_action": action, "p_args": body})


def local_worker_call(path, payload, token):
    """Call before cloud_business.call constructs a request. None is a real result."""
    if not enabled():
        return NOT_HANDLED
    from .cloud_business import CloudBusinessError
    try:
        if path.startswith("/v1/worker/review-engine/"):
            return _local_review(path.removeprefix("/v1/worker/review-engine/"), payload, token)
        if path.startswith("/v1/worker/receipt/"):
            kind = path.removeprefix("/v1/worker/receipt/")
            _require(kind in ("material", "review"), 404)
            _keys(payload, "owner id request_id amount provider_id review_only")
            _match(payload["id"], ID)
            _match(payload["owner"], UUID)
            _text(token, 16384, 32)
            if kind == "review":
                _equal(token, _secret("REVIEW_WORKER_SECRET", exact=64))
            # Material credentials can differ between separately deployed workers.
            # DB verifies the supplied capability AND job/owner/request reservation.
            return _receipt(None, payload["owner"], kind, payload["id"], token, payload)
    except HTTPException as exc:
        raise CloudBusinessError(exc.status_code) from None
    except (OSError, ValueError):
        raise CloudBusinessError(503) from None
    return NOT_HANDLED
