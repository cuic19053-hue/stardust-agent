"""Read production activity for the Stardust workbench. Print aggregate results only."""
import argparse
import fcntl
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
WRANGLER = ROOT / "infra/storage-worker/node_modules/.bin/wrangler"
OPS = Path.home() / "Library/Application Support/StardustOps/stardust-ops"
HOST = "agent.stardust.website"
ZONE = "stardust.website"
STATE_DIR = Path.home() / "Library/Application Support/StardustActivity"


def utcstamp(value):
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_json(args, error, *, stdin=None, timeout=45):
    result = subprocess.run(args, input=stdin, capture_output=True, text=True,
                            cwd=ROOT, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"{error} (exit {result.returncode})")
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise RuntimeError(error) from None


def cf_read(path, token, body=None):
    args = ["/usr/bin/curl", "--silent", "--show-error", "--fail", "--retry", "2",
            "--retry-all-errors", "--retry-delay", "1", "--connect-timeout", "5",
            "--max-time", "12", "--header", "@-", "--header", "Content-Type: application/json"]
    if body is not None:
        args.extend(["--data-binary", json.dumps(body)])
    args.extend(["--", "https://api.cloudflare.com/client/v4/" + path])
    return run_json(args, "Cloudflare analytics unavailable", stdin=f"Authorization: Bearer {token}\n")


def edge_activity(start, end):
    auth = run_json([str(WRANGLER), "auth", "token", "--json"], "Cloudflare login unavailable")
    token = next((auth[k] for k in ("token", "oauthToken", "access_token", "apiToken")
                  if isinstance(auth.get(k), str) and auth[k]), None)
    if not token or "\r" in token or "\n" in token:
        raise RuntimeError("Cloudflare credentials unavailable")
    zones = cf_read("zones?name=" + ZONE, token).get("result")
    if not isinstance(zones, list) or len(zones) != 1 or zones[0].get("name") != ZONE:
        raise RuntimeError("Production zone unavailable")
    base = {"datetime_geq": utcstamp(start), "datetime_lt": utcstamp(end),
            "clientRequestHTTPHost": HOST, "edgeResponseStatus_geq": 200, "edgeResponseStatus_lt": 300}
    filters = {
        "sessionTokens": {"clientRequestHTTPMethodName": "POST",
                          "clientRequestPath_in": ["/api/auth/proxy/token", "/auth/v1/token"]},
        "login": {"clientRequestHTTPMethodName": "POST", "clientRequestPath": "/api/auth/login"},
        "workbench": {"clientRequestHTTPMethodName": "GET", "clientRequestPath": "/api/projects"},
        "projectReads": {"clientRequestHTTPMethodName": "GET",
                         "clientRequestPath_like": "/api/projects/" + "_" * 32},
        "projectWrites": {"clientRequestHTTPMethodName_in": ["POST", "PUT", "PATCH", "DELETE"],
                          "clientRequestPath_like": "/api/projects%"},
    }
    declarations = ["$zone: string"]
    fields = []
    variables = {"zone": zones[0]["id"]}
    for key, selected in filters.items():
        declarations.append(f"${key}: ZoneHttpRequestsAdaptiveGroupsFilter_InputObject")
        fields.append(f"{key}: httpRequestsAdaptiveGroups(limit:1, filter:${key}) {{ count }}")
        variables[key] = {**base, **selected}
    query = "query(" + ",".join(declarations) + "){viewer{zones(filter:{zoneTag:$zone}){" + " ".join(fields) + "}}}"
    result = cf_read("graphql", token, {"query": query, "variables": variables})
    if result.get("errors"):
        reason = str(result["errors"][0].get("message", "query failed"))
        raise RuntimeError("Cloudflare activity query: " + reason[:200])
    result_zones = result["data"]["viewer"]["zones"]
    if len(result_zones) != 1:
        raise RuntimeError("Production analytics coverage unavailable")
    counts = {}
    for name in filters:
        rows = result_zones[0][name]
        if not isinstance(rows, list) or len(rows) > 1:
            raise RuntimeError("Incomplete edge activity result")
        count = rows[0]["count"] if rows else 0
        if type(count) is not int or count < 0:
            raise RuntimeError("Invalid edge activity result")
        counts[name] = count
    return counts


def recorded_actions(start, end):
    report = run_json([str(OPS), "logs", "list", "--source", "cloud", "--environment", "production",
                       "--since", utcstamp(start), "--until", utcstamp(end)], "Production log coverage unavailable",
                      timeout=90)
    if report.get("coverage_gap", True) is not None or not isinstance(report.get("events"), list):
        raise RuntimeError("Production log coverage incomplete")
    # A request reaching the application on behalf of an account is evidence of use.
    # Exclude authentication maintenance, reconciliation, worker callbacks and health probes.
    interactive = {"model.http", "draft.operation", "upload.operation", "export.operation",
                   "task.operation", "download.served"}
    total = authenticated = 0
    for row in report["events"]:
        if row["environment"] != "production" or not row.get("owner_id"):
            continue
        at = datetime.fromisoformat(row["occurred_at"].replace("Z", "+00:00"))
        if not start <= at < end:
            continue
        if row["event"] == "auth.operation" and row["status"] == "completed":
            authenticated += 1
        if (row["event"] in interactive and row["stage"] == "received" and
                row["status"] == "started" and not row.get("job_id")):
            total += 1
    return total, authenticated


def main():
    end = datetime.now(timezone.utc).replace(microsecond=0)
    start = end - timedelta(hours=24)
    edges = edge_activity(start, end)
    actions, authenticated = recorded_actions(start, end)
    if actions or any(edges[k] for k in ("login", "workbench", "projectReads", "projectWrites")):
        status = "active"
    elif edges["sessionTokens"] or authenticated:
        # These sources do not distinguish a fresh SDK login from an automatic refresh.
        status = "session_only"
    else:
        status = "idle"
    return {"status": status,
            "window_start": utcstamp(start), "window_end": utcstamp(end),
            "edge_requests": edges, "recorded_user_operations": actions,
            "account_auth_events": authenticated}


def update_delivery(directory, sample=None, ack=None):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "mail-state.json"
    with (directory / "mail-state.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads(path.read_text()) if path.exists() else {}
        original = state.copy()
        if ack is not None:
            if state.get("episode") != ack:
                raise RuntimeError("This inactivity period is no longer current")
            state["sent"] = True
            output = {"acknowledged": ack}
        else:
            if state.get("checked_until", "") > sample["window_end"]:
                raise RuntimeError("A newer activity check has completed")
            state["checked_until"] = sample["window_end"]
            if sample["status"] == "active":
                state.pop("episode", None)
                state.pop("sent", None)
            if sample["status"] == "idle" and not state.get("episode"):
                stamp = sample["window_end"].replace("-", "").replace(":", "")
                state.update(episode="STARDUST24-" + stamp, sent=False)
            output = {**sample, "email_due": sample["status"] == "idle" and not state.get("sent")}
            if output["email_due"]:
                output["episode"] = state["episode"]
        if state != original:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state) + "\n")
            os.replace(tmp, path)
        return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ack", metavar="EPISODE", help="Mark one confirmed Gmail delivery")
    args = parser.parse_args()
    try:
        result = update_delivery(STATE_DIR, ack=args.ack) if args.ack else update_delivery(STATE_DIR, sample=main())
        print(json.dumps(result, ensure_ascii=False))
    except (RuntimeError, ValueError, OSError, KeyError, TypeError, IndexError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"status": "unknown", "reason": str(exc) if isinstance(exc, RuntimeError)
                          else type(exc).__name__}, ensure_ascii=False))
        sys.exit(1)
