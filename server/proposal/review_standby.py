"""Confirm a gateway routing rejection before sending a chapter review once to standby."""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode

from .workflow import CRITIC_SYSTEM_PROMPT, CriticResponse
from .wopally_client import WopallyClient, WopallyUnavailable


def configured_key_id() -> int | None:
    raw = os.environ.get("WOPALLY_REVIEW_STANDBY_KEY_ID", "")
    if raw.isascii() and raw.isdecimal() and 0 < len(raw) < 19:
        key_id = int(raw)
        if key_id > 0 and raw != os.environ.get("WOPALLY_WORKBENCH_API_KEY_ID"):
            return key_id
    return None


def is_section_review(context: dict, body: dict) -> bool:
    messages = body.get("messages")
    response_format = body.get("response_format")
    if not isinstance(response_format, dict) or response_format.get("type") != "json_schema":
        return False
    contract = response_format.get("json_schema")
    if not isinstance(contract, dict) or contract.get("strict") is not True:
        return False
    schema = contract.get("schema")
    if not isinstance(schema, dict) or not isinstance(schema.get("properties"), dict):
        return False
    # The worker image and the Vercel API may use different Pydantic versions.
    # Match the trusted critic and its protocol fields, independent of descriptions.
    return (
        context.get("kind") == "section" and isinstance(messages, list) and len(messages) == 2
        and messages[0] == {"role": "system", "content": CRITIC_SYSTEM_PROMPT}
        and isinstance(messages[1], dict) and messages[1].get("role") == "user"
        and contract.get("name") == "structured_response"
        and schema.get("title") == CriticResponse.__name__
        and schema["properties"].keys() == CriticResponse.model_fields.keys()
    )


def confirmed_routing_rejection(request_id: str, primary_id: int, model: str) -> bool:
    """The same operator-owned request must have a gateway routing error and no upstream status."""
    client = WopallyClient(timeout=2)
    query = urlencode({"api_key_id": primary_id, "model": model, "status_code": 503,
                       "category": "service_unavailable", "page": 1, "page_size": 20})
    marker = f"StardustWorkbench/{request_id}"
    try:
        # The gateway writes its terminal log asynchronously after the HTTP response.
        for attempt in range(2):
            page = client._request(f"/api/v1/usage/errors?{query}")
            if not isinstance(page, dict) or not isinstance(page.get("items"), list):
                return False
            rows = [r for r in page["items"] if isinstance(r, dict) and r.get("user_agent") == marker]
            if rows or attempt:
                break
            time.sleep(0.35)
        if len(rows) != 1 or type(rows[0].get("id")) is not int:
            return False
        row = client._request(f"/api/v1/usage/errors/{rows[0]['id']}")
        if not isinstance(row, dict):
            return False
        return (
            row.get("id") == rows[0]["id"] and row.get("user_agent") == marker
            and row.get("category") == "service_unavailable" and row.get("status_code") == 503
            and row.get("inbound_endpoint") == "/v1/chat/completions"
            and row.get("model") == model and row.get("stream") is False
            and row.get("upstream_status_code") is None
            and json.loads(row.get("error_body", "")) == {
                "error": {"message": "Service temporarily unavailable", "type": "api_error"}}
        )
    except (WopallyUnavailable, OSError, ValueError, TypeError):
        return False


def direct_rejection(error: urllib.error.HTTPError) -> bool:
    """Accept a 429 or the gateway's specific overloaded/no-route envelope."""
    if error.code == 429:
        return True
    if error.code != 503:
        return False
    try:
        return json.loads(error.read(4097)) == {
            "error": {"message": "Service temporarily unavailable", "type": "api_error"}
        }
    except (OSError, ValueError):
        return False


def open_direct_review(body: dict, key: str, timeout: float):

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    # DeepSeek officially supports JSON Output. The critic prompt defines the
    # rubric; the normal worker independently validates it and recomputes scores.
    payload = {
        "model": "deepseek-flash", "messages": body["messages"],
        "response_format": {"type": "json_object"}, "stream": False,
        "thinking": {"type": "disabled"}, "temperature": 0,
        "max_tokens": body["max_tokens"],
    }
    req = urllib.request.Request(
        "https://api.deepseek.com/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        method="POST",
    )
    return urllib.request.build_opener(NoRedirect()).open(req, timeout=timeout)
