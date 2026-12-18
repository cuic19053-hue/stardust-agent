"""Isolated operations API. The caller supplies the capability checked by the database."""
import json
import os
import sys
from types import SimpleNamespace
from urllib.parse import urlsplit

PUBLIC_SETTINGS = frozenset({"SUPABASE_URL", "SUPABASE_PUBLISHABLE_KEY"})


def public_settings(settings):
    if not isinstance(settings, dict) or set(settings) != PUBLIC_SETTINGS or any(
            not isinstance(v, str) or not v or len(v) > 8192 or v != v.strip() or
            v.upper() in {"[SENSITIVE]", "[REDACTED]", "REDACTED", "CHANGEME"} or
            any(c in v for c in "\r\n\0") for v in settings.values()):
        raise ValueError("Invalid public project configuration")
    origin = urlsplit(settings["SUPABASE_URL"])
    if (origin.scheme != "https" or not origin.hostname or origin.username is not None
            or origin.password is not None or origin.query or origin.fragment or origin.path not in ("", "/")):
        raise ValueError("Invalid project URL")
    return settings


def application(settings):
    from fastapi import FastAPI
    from proposal import observability
    from proposal.ops_api import register_ops_api

    settings = public_settings(settings)
    store = SimpleNamespace(project_url=settings["SUPABASE_URL"].rstrip("/"),
                            publishable_key=settings["SUPABASE_PUBLISHABLE_KEY"])
    observability.configure(lambda: store)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    register_ops_api(app)
    return app


if __name__ == "__main__":
    try:
        config = public_settings(json.loads(sys.stdin.buffer.read(65537)))
    except (ValueError, TypeError):
        raise SystemExit("CH operations configuration rejected") from None
    os.environ.clear()
    os.environ.update(OBSERVABILITY_ENABLED="true", HOME="/tmp", PATH="/usr/local/bin:/usr/bin:/bin")
    sys.path[:0] = ["/app/server", "/vendor"]
    import uvicorn
    # The gateway has a separate dynamic UID. The RPC verifies an operator or
    # ingest capability on every call, even when coming from another local UID.
    os.umask(0o011)
    uvicorn.run(application(config), uds="/run/ch-ops/ops.sock", http="h11", loop="asyncio",
                ws="none", proxy_headers=False, access_log=False, server_header=False,
                timeout_keep_alive=8, timeout_graceful_shutdown=15)
