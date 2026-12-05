"""Read-only probes. The HTTPS destination and loopback target are fixed."""
import argparse
from functools import partial
import http.client
import ipaddress
import json
import os
from pathlib import Path
import sys
import time

HOST = "moblm.com"
PREFIX = "/stardust-business"
SESSION = "/v1/session"


def request(local, method, path, secret=None, peer=None, command=None, port=18091):
    conn = (http.client.HTTPConnection("127.0.0.1", port, timeout=8) if local
            else http.client.HTTPSConnection(HOST, timeout=8))
    try:
        conn.connect()
        if peer and ipaddress.ip_address(conn.sock.getpeername()[0]) != ipaddress.ip_address(peer):
            raise SystemExit("Worker did not reach the expected local gateway.")
        headers = {"Content-Type": "application/json"}
        if secret is not None:
            headers["X-Stardust-Business"] = secret
        body = json.dumps(command or {}).encode() if method == "POST" else None
        conn.request(method, path if local else PREFIX + path, body=body, headers=headers)
        response = conn.getresponse()
        kind = response.getheader("Content-Type", "").split(";")[0]
        if kind != "application/json":
            raise SystemExit(f"Expected JVM JSON, got HTTP {response.status} and a different content type.")
        return response.status, json.loads(response.read(1024 * 1024))
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("route", choices=["host", "https", "worker"])
    parser.add_argument("--commit", help="expected source label, required for host")
    parser.add_argument("--gateway", help="expected Docker gateway IP, required for worker")
    parser.add_argument("--secret-file", type=Path, help="otherwise use the caller's service environment")
    parser.add_argument("--port", type=int, help="loopback listener for host probes (default 18091)")
    args = parser.parse_args()
    host = args.route == "host"
    worker = args.route == "worker"
    if (host and not args.commit) or (worker and not args.gateway):
        parser.error("host requires --commit and worker requires --gateway")
    if args.gateway and not worker:
        parser.error("--gateway is for the worker route")
    if args.port is not None and (not host or not 1 <= args.port <= 65535):
        parser.error("--port requires a valid host probe port")
    probe = partial(request, port=args.port or 18091)
    if host:
        status, obj = probe(True, "GET", "/health")
        if status != 200 or obj != {"status": "ok", "service": "stardust-cloud-business", "commit": args.commit}:
            raise SystemExit("Release identity check failed.")
    for token, expected in [(None, 403), ("invalid-smoke-token", 403)]:
        status, obj = probe(host, "POST", SESSION, token, args.gateway)
        if status != expected or not isinstance(obj.get("detail"), str):
            raise SystemExit(f"Service credential denial failed (HTTP {status}).")
    token = args.secret_file.read_text() if args.secret_file else os.environ.get("STARDUST_BUSINESS_SECRET", "")
    if len(token) < 32 or token != token.strip():
        raise SystemExit("A validly formatted service credential is required.")
    cases = [(SESSION, 403), ("/v1/worker/heartbeat", 401)] if worker else [(SESSION, 401)]
    for path, expected in cases:
        status, obj = probe(host, "POST", path, token, args.gateway)
        if status != expected or not isinstance(obj.get("detail"), str):
            raise SystemExit(f"Unexpected service authorization on {path} (HTTP {status}, expected {expected}).")
    if not worker:
        start = time.monotonic()
        status, obj = probe(host, "POST", "/v1/auth/exchange", token,
                              command={"method": "GET", "path": "settings", "query": {}})
        if status != 200 or obj.get("status") != 200 or not isinstance(obj.get("payload", {}).get("external"), dict):
            raise SystemExit("Provider public settings check failed.")
        print(f"Provider settings ready in {round(1000 * (time.monotonic() - start))} ms")
    print(f"{args.route} passed service authentication and JSON checks")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, http.client.HTTPException):
        sys.exit("Probe failed to connect, negotiate TLS or read a valid JVM response.")
