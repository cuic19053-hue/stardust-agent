"""Run one private service. Does not change Spring, ingress, or the worker."""
import http.client
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from engine import HOST, SETTINGS, validate
from ops import PUBLIC_SETTINGS, public_settings


def read_credentials(directory):
    config = json.loads((directory / "engine.json").read_bytes())
    if not isinstance(config, dict) or set(config) != SETTINGS:
        raise ValueError("Invalid engine settings")
    for key in HOST:
        config[key] = (directory / key).read_text().rstrip("\n")
    return validate(config)


def container_args(image, revision, role):
    if role not in ("engine", "ops"):
        raise ValueError("Unknown service")
    engine = role == "engine"
    memory = "1536m" if engine else "256m"
    name = "stardust-ch-" + role
    args = ["docker", "run", "-i", "--rm", "--init", "--pull=never", "--name", name,
            "--network", "bridge", "--read-only", "--cap-drop", "ALL", "--user", "10001:10001",
            "--security-opt", "no-new-privileges", "--ulimit", "core=0", "--memory=" + memory,
            "--memory-swap=" + memory, "--cpus=2" if engine else "--cpus=0.5",
            "--pids-limit=160" if engine else "--pids-limit=64",
            "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,mode=1777,size=" + ("256m" if engine else "32m"),
            "--mount", f"type=bind,src={ROOT}/app,dst=/app,readonly",
            "--mount", f"type=bind,src={ROOT}/vendor,dst=/vendor,readonly",
            "--mount", f"type=bind,src={ROOT}/{role}.py,dst=/boot-{role}.py,readonly",
            "--mount", f"type=bind,src=/run/{name},dst=/run/ch-{role}"]
    if engine:
        args += ["--mount", "type=bind,src=/run/stardust-engine-callback,dst=/run/ch-callback,readonly"]
    return args + ["--workdir", "/app", "--entrypoint", "python", image, "-IB", f"/boot-{role}.py", revision]


def wait_ready(role, path, config, timeout=40):
    # Uvicorn binds the socket before its workers have imported the application.
    # Only a read-only response from the expected application signals readiness.
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        connection = http.client.HTTPConnection("localhost", timeout=2)
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(2)
                client.connect(str(path))
                connection.sock = client
                if role == "engine":
                    connection.request("GET", "/internal/direct/ai/health",
                                       headers={"X-Stardust-Engine": config["STARDUST_BUSINESS_SECRET"]})
                else:
                    connection.request("GET", "/api/ops/logs")
                response = connection.getresponse()
                body = json.loads(response.read(8192))
                if isinstance(body, dict):
                    if role == "ops" and response.status == 403 and "detail" in body:
                        return
                    if (role == "engine" and response.status == 200 and body.get("status") == "ok"
                            and body.get("skills_loaded") == 35):
                        return
        except (OSError, http.client.HTTPException, ValueError):
            pass
        finally:
            connection.close()
        time.sleep(0.25)
    raise SystemExit("Private service did not pass the readiness check")


def clear_inactive_socket(name, path):
    # RuntimeDirectoryPreserve keeps the worker's bind mount alive on restart.
    # After a hard stop a dead socket may remain inside that same directory.
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink() or not path.is_socket() or path.stat().st_uid != 10001:
        raise SystemExit("Unexpected file in runtime directory")
    remaining = subprocess.run(
        ["docker", "ps", "-aq", "--filter", f"name=^/{name}$"],
        check=True, capture_output=True,
    )
    if remaining.stdout.strip():
        raise SystemExit("Private service already exists")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(1)
        try:
            client.connect(str(path))
        except ConnectionRefusedError:
            path.unlink()
            return
    raise SystemExit("Private service socket in use")


def main():
    if sys.argv[1:] not in ([], ["--check"], ["--wait-ready"], ["--ops"],
                            ["--ops", "--check"], ["--ops", "--wait-ready"]):
        raise SystemExit("Unexpected arguments")
    role = "ops" if "--ops" in sys.argv else "engine"
    name = "stardust-ch-" + role
    image = (ROOT / "image.id").read_text().strip()
    revision = (ROOT / "commit").read_text().strip()
    if not re.fullmatch("sha256:[0-9a-f]{64}", image) or not re.fullmatch("[0-9a-f]{40}", revision):
        raise SystemExit("Missing image or release identity")
    subprocess.run(["sha256sum", "--quiet", "-c", "SHA256SUMS"], check=True, cwd=ROOT)
    try:
        directory = Path(os.environ["CREDENTIALS_DIRECTORY"])
        if role == "ops":
            config = public_settings({key: (directory / key).read_text().rstrip("\n") for key in PUBLIC_SETTINGS})
        else:
            config = read_credentials(directory)
        data = json.dumps(config).encode()
    except (KeyError, ValueError, OSError):
        raise SystemExit("Cannot verify private configuration") from None
    if len(data) > 65536:
        raise SystemExit("Oversize configuration")
    if "--check" in sys.argv:
        print("Configuration structure verified. External grants not tested.")
        return
    sock = Path("/run") / name / (role + ".sock")
    if "--wait-ready" in sys.argv:
        return wait_ready(role, sock, config)
    clear_inactive_socket(name, sock)
    os.chown(sock.parent, 10001, 10001)
    # Do not put credentials in docker inspect, shell history, a bind mount, or command arguments.
    args = container_args(image, revision, role)
    status = subprocess.run(args, input=data).returncode
    clear_inactive_socket(name, sock)
    raise SystemExit(status)


if __name__ == "__main__":
    main()
