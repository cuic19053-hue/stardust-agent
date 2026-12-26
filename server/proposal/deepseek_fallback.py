"""One official DeepSeek replacement for a platform relay request."""
import http.client
import json
import os
import time
import urllib.error
import urllib.request

from . import observability as obs
from .supabase_http import supabase_urlopen


TRANSPORT_ERRORS = (OSError, http.client.HTTPException, EOFError)
PRIMARY_TIMEOUT = 22


def configured_key(model, platform):
    if platform and model in {"deepseek-v4-flash", "deepseek-v4.1-flash"}:
        return os.environ.get("DEEPSEEK_REVIEW_FALLBACK_KEY", "").strip()
    return ""


def can_replace_primary(error):
    # A rate-limit rejection precedes inference. A timeout, disconnect or
    # gateway error can arrive after the primary accepted the paid request.
    return isinstance(error, urllib.error.HTTPError) and error.code == 429


class DirectRouteUnavailable(RuntimeError):
    pass


def switch_cloud_hold(owner, request_id, key_id, *, token=None, job_kind="", job_id="", lease=""):
    if job_kind:
        if token or job_kind not in {"material", "review"} or not job_id or not lease:
            raise PermissionError("任务切换需要有效的任务和租约。")
    elif not token or job_id or lease:
        raise PermissionError("交互切换需要用户会话。")
    key = os.environ["SUPABASE_PUBLISHABLE_KEY"]
    request = urllib.request.Request(
        os.environ["SUPABASE_URL"].rstrip("/") + "/rest/v1/rpc/workbench_switch_to_direct",
        data=json.dumps({"p_server_secret": os.environ["WORKBENCH_BACKEND_SECRET"],
                         "p_owner": owner, "p_request": request_id, "p_key": key_id,
                         "p_kind": job_kind, "p_job": job_id, "p_lease": lease}).encode(),
        headers={"Content-Type": "application/json", "apikey": key, "Authorization": "Bearer " + (token or key)},
        method="POST",
    )
    with supabase_urlopen(request, timeout=4) as response:
        return json.loads(response.read(64)) is True


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def official_json_format(payload, fmt):
    if fmt.get("type") in {"json_object", "json_schema"}:
        instruction = "请返回一个合法 JSON 对象。"
        if fmt["type"] == "json_schema":
            instruction += "输出须符合以下 JSON Schema：" + json.dumps(
                fmt["json_schema"]["schema"], ensure_ascii=False, separators=(",", ":"))
        messages = list(payload["messages"])
        if messages and messages[0].get("role") == "system" and isinstance(messages[0].get("content"), str):
            messages[0] = {**messages[0], "content": messages[0]["content"] + "\n" + instruction}
        else:
            messages.insert(0, {"role": "system", "content": instruction})
        payload.update(response_format={"type": "json_object"}, messages=messages)


def official_request(body, key):
    payload = {k: body[k] for k in ("messages", "tools", "tool_choice", "max_tokens", "temperature",
                                     "top_p", "stop") if k in body}
    payload.update(model="deepseek-flash", stream=False, thinking={"type": "disabled"})
    official_json_format(payload, body.get("response_format") or {})
    return urllib.request.Request(
        "https://api.deepseek.com/chat/completions", data=json.dumps(payload, ensure_ascii=False).encode(),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"}, method="POST")


def open_official(body, key, meter, request_id, deadline):
    request = official_request(body, key)
    if deadline - time.monotonic() < 5:
        raise DirectRouteUnavailable("本次生成超时，请稍后查看任务状态。")
    if meter is not None:
        try:
            switched = meter.store.switch_workbench_to_direct(meter.user_id, request_id, meter.api_key_id)
        except Exception:
            raise DirectRouteUnavailable("本次积分预留状态待核对，请稍后查看积分记录。") from None
        if not switched:
            raise DirectRouteUnavailable("本次生成未完成，请查看原任务和积分记录。")
    obs.emit("model.direct_fallback", stage="official_invoke", status="started", usage_request_id=request_id)
    remaining = min(45, deadline - time.monotonic())
    if remaining <= 0:
        if meter is not None:
            meter.refund(request_id)
        raise DirectRouteUnavailable("本次生成超时，请稍后重试。")
    return urllib.request.build_opener(_NoRedirect()).open(request, timeout=remaining)
