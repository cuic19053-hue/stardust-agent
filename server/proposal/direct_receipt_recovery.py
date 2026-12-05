"""Write-only handoff from a verified official response to the existing ledger worker."""
import json
import os
import urllib.request

from .supabase_http import supabase_urlopen


def capture_cloud(url, key, owner, request_id, amount, provider_id, review_only, *,
                  token=None, kind="user", job="", worker=""):
    from .direct_engine import engine_only
    if engine_only():
        from . import cloud_business
        fields = {"request_id": request_id, "amount": amount, "provider_id": provider_id, "review_only": review_only}
        if kind == "user":
            return cloud_business.call("/v1/engine/receipt", fields, token=token)
        if kind not in {"material", "review"}:
            raise ValueError("Invalid receipt scope")
        return cloud_business.call("/v1/worker/receipt/" + kind, {**fields, "id": job, "owner": owner}, token=worker)
    backend = os.environ.get("WORKBENCH_BACKEND_SECRET", "")
    if not backend:
        raise RuntimeError("Receipt writer unavailable")
    request = urllib.request.Request(
        url.rstrip("/") + "/rest/v1/rpc/workbench_capture_direct_receipt",
        data=json.dumps({
            "p_backend": backend, "p_owner": owner, "p_request": request_id,
            "p_amount": amount, "p_provider": provider_id, "p_review_only": review_only,
            "p_kind": kind, "p_job": job, "p_worker": worker,
        }).encode(),
        headers={"Content-Type": "application/json", "apikey": key,
                 "Authorization": "Bearer " + (token or key)}, method="POST",
    )
    with supabase_urlopen(request, timeout=3) as response:
        return json.loads(response.read(64))
