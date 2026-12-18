"""Private engine boot contract. The service manager supplies a JSON object on stdin."""
from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import sys
from urllib.parse import urlsplit


# The five host credentials already have independent protection and owners.
HOST = frozenset({
    "SUPABASE_URL", "SUPABASE_PUBLISHABLE_KEY", "STARDUST_BUSINESS_SECRET",
    "USER_CONFIG_ENCRYPTION_KEY", "WORKBENCH_REDEEM_ENCRYPTION_KEY",
})
FLAGS = frozenset("""
    MATERIAL_PLATFORM_JOBS_READY MATERIAL_HARDENED_READY MATERIAL_WORKER_READY
    MATERIAL_PIPELINE_ENABLED STORAGE_UPLOAD_PROXY_ENABLED CLOUD_REVIEW_ENABLED
    BILLING_BACKGROUND_RECONCILIATION OBSERVABILITY_ENABLED WOPALLY_REDEEM_API_VERIFIED
    WORKBENCH_CARD_REDEMPTION_PAUSED WORKBENCH_CARD_REDEMPTION_APPROVED WORKBENCH_SHOW_SHOP_LINK
    WORKBENCH_VOUCHERS_PAUSED WORKBENCH_VOUCHERS_APPROVED WORKBENCH_MODEL_BUNDLE_PAUSED
    WORKBENCH_MODEL_BUNDLE_READY
""".split())
SETTINGS = FLAGS.union("""
    DEEPSEEK_REVIEW_FALLBACK_KEY WOPALLY_REVIEW_STANDBY_KEY_ID WOPALLY_REVIEW_STANDBY_KEY
    MATERIAL_SUBMIT_SECRET REVIEW_CONFIGURE_SECRET REVIEW_WORKER_SECRET BILLING_DIAGNOSTIC_TOKEN
    OBSERVABILITY_WRITE_KEY WOPALLY_ORIGIN_IP ADMIN_DASHBOARD_TOKEN WORKBENCH_BACKEND_SECRET
    WOPALLY_ALLOWED_CARD_VALUES_CNY WOPALLY_CARD_SHOP_URL WOPALLY_CARD_REDEEM_HISTORY_PATH
    WOPALLY_CARD_REDEEM_PATH WOPALLY_MODEL_BASE_URL WOPALLY_API_URL WOPALLY_SERVICE_USER_ID
    WOPALLY_WORKBENCH_API_KEY_ID WOPALLY_WORKBENCH_API_KEY WOPALLY_SERVICE_EMAIL
    WOPALLY_SERVICE_PASSWORD
""".split())


def validate(values):
    """Validate shape, never log values. Account grants require a separate online acceptance."""
    if not isinstance(values, dict) or set(values) - (HOST | SETTINGS):
        raise ValueError("Unknown configuration fields")
    missing = []
    for name in sorted(HOST | SETTINGS):
        value = values.get(name)
        if (not isinstance(value, str) or not value.strip() or len(value) > 8192
                or value.strip().upper() in {"[SENSITIVE]", "[REDACTED]", "REDACTED", "CHANGEME"}
                or any(c in value for c in "\r\n\0")):
            missing.append(name)
    if missing:
        raise ValueError("Missing or invalid fields: " + ", ".join(missing))
    if any(values[key] not in ("true", "false") for key in FLAGS):
        raise ValueError("Feature flag must be an explicit boolean string")
    for name in ("SUPABASE_URL", "WOPALLY_API_URL", "WOPALLY_MODEL_BASE_URL", "WOPALLY_CARD_SHOP_URL"):
        parsed = urlsplit(values[name])
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.fragment or parsed.query):
            raise ValueError("Invalid application origin")
        # The application's pinned TLS transport accepts only the Wopally API host.
        if name in {"WOPALLY_API_URL", "WOPALLY_MODEL_BASE_URL"} and (
                parsed.hostname != "api.wopally.cn" or parsed.port not in (None, 443)):
            raise ValueError("Unexpected Wopally host")
    try:
        address = ipaddress.ip_address(values["WOPALLY_ORIGIN_IP"])
    except ValueError:
        raise ValueError("Invalid origin IP") from None
    if not address.is_global or address.is_multicast:
        raise ValueError("Invalid origin IP")
    for name in ("WOPALLY_CARD_REDEEM_PATH", "WOPALLY_CARD_REDEEM_HISTORY_PATH"):
        if not re.fullmatch(r"/[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*/?", values[name]):
            raise ValueError("Invalid redemption path")
    for name in ("WOPALLY_WORKBENCH_API_KEY_ID", "WOPALLY_REVIEW_STANDBY_KEY_ID", "WOPALLY_SERVICE_USER_ID"):
        if not re.fullmatch("[1-9][0-9]{0,17}", values[name]):
            raise ValueError("Invalid account identifier")
    if (values["WOPALLY_WORKBENCH_API_KEY_ID"] == values["WOPALLY_REVIEW_STANDBY_KEY_ID"]
            or values["WOPALLY_WORKBENCH_API_KEY"] == values["WOPALLY_REVIEW_STANDBY_KEY"]):
        raise ValueError("Standby identity must differ from primary")
    for name in ("STARDUST_BUSINESS_SECRET", "WORKBENCH_BACKEND_SECRET", "MATERIAL_SUBMIT_SECRET",
                 "REVIEW_CONFIGURE_SECRET", "REVIEW_WORKER_SECRET"):
        if (len(values[name]) < 32 or values[name] != values[name].strip()
                or name in {"WORKBENCH_BACKEND_SECRET", "REVIEW_WORKER_SECRET"} and len(values[name]) != 64):
            raise ValueError("Invalid service identity")
    for name in ("WORKBENCH_REDEEM_ENCRYPTION_KEY", "USER_CONFIG_ENCRYPTION_KEY"):
        if (not re.fullmatch(r"[A-Za-z0-9_+/-]{43}=?", values[name])
                or len(base64.urlsafe_b64decode(values[name].rstrip("=") + "=")) != 32):
            raise ValueError("Invalid configuration key format")
    return values


def command(values, revision):
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Invalid revision")
    # No shell, inherited proxy settings, dashboard variables, or test module selectors.
    env = {
        **validate(values), "STARDUST_ENGINE_ONLY": "true", "STARDUST_CREDENTIAL_BROKER": "true",
        "STARDUST_CH_CALLBACK": "1", "STARDUST_BUSINESS_URL": "http://127.0.0.1:18192",
        "STARDUST_SCHEDULER_PUBLIC_ORIGIN": "https://agent.stardust.website",
        "APP_VERSION": revision, "STARDUST_SOURCE_COMMIT": revision,
        # Observability uses this label independently of the serverless runtime switch.
        "VERCEL_ENV": "production",
        "PYTHONPATH": "/app:/app/server:/vendor", "PYTHONDONTWRITEBYTECODE": "1",
        "PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp", "MPLCONFIGDIR": "/tmp/matplotlib",
        "PROPOSAL_AGENT_TEMP_DIR": "/tmp/engine-data",
        "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1", "PYTHONUNBUFFERED": "1",
    }
    args = [sys.executable, "-m", "uvicorn", "server.app:app", "--workers", "2",
            "--uds", "/run/ch-engine/engine.sock", "--http", "h11", "--loop", "asyncio",
            "--no-proxy-headers", "--no-server-header", "--no-access-log", "--ws", "none",
            "--timeout-graceful-shutdown", "240", "--timeout-keep-alive", "8"]
    return args, env


if __name__ == "__main__":
    try:
        program, environment = command(json.loads(sys.stdin.buffer.read(65537)), sys.argv[1])
    except (ValueError, IndexError, TypeError):
        raise SystemExit("CH engine configuration rejected") from None
    os.execve(program[0], program, environment)
