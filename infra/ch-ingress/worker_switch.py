"""Single-consumer CH handoff. Run only in the private, verified release directory."""

import fcntl
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

base = Path("/opt/stardust-ingress")
sock = base / "queue"
name = "stardust-material-worker-direct-4ced29d87671"
previous = "stardust-queue-before-local"
candidate = "stardust-queue-candidate-local"
image = "sha256:dc93520903b86364d09d8d8fbe931d6f09918d95de592e7bbaf9edfddcd58ddd"
old_url = "https://moblm.com/stardust-direct-service"
loopback = "http://127.0.0.1:18092"
module = base / "queue-transport.py"


def require(condition, message="worker configuration changed"):
    if not condition:
        raise RuntimeError(message)


def docker(*args, data=None, timeout=30):
    proc = subprocess.run(
        ["docker", *args], input=data, capture_output=True, timeout=timeout, check=False
    )
    require(proc.returncode == 0, "docker " + args[0] + " failed")
    return proc.stdout


def info(container):
    return json.loads(docker("inspect", "--type=container", container))[0]


def environment(d):
    return dict(line.split("=", 1) for line in d["Config"]["Env"])


def idle(container, cycles=1, limit=75):
    meta = info(container)
    require(meta["State"]["Running"] and meta["Image"] == image)
    pid = meta["State"]["Pid"]
    proc = Path("/proc") / str(pid)
    last = ""
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        time.sleep(0.05)
        state = (
            (proc / "wchan").read_text().strip()
            if len(list((proc / "task").iterdir())) == 1
            else "busy"
        )
        if state == "hrtimer_nanosleep" and "poll" in last:
            require(info(container)["State"]["Pid"] == pid)
            cycles -= 1
            if cycles == 0 and (proc / "wchan").read_text().strip() == state:
                return
        last = state
    raise RuntimeError("no safe idle boundary")


def check_mounts(d, local):
    count = 6 if local else 4
    require(d["Config"]["User"] == "worker" and d["Image"] == image)
    require(len(d["Mounts"]) == count and all(not m["RW"] for m in d["Mounts"]))
    require(d["Config"]["Cmd"] == ["python", "server/material_worker.py"])
    h = d["HostConfig"]
    require(
        h["CapDrop"] == ["ALL"] and h["ReadonlyRootfs"] and h["NetworkMode"] == "bridge"
    )
    require(
        h["SecurityOpt"] == ["no-new-privileges"]
        and not h["Privileged"]
        and not h["PortBindings"]
    )
    require(h["Tmpfs"] == {"/tmp": "rw,nosuid,nodev,size=384m"})
    env = environment(d)
    require(
        env["STARDUST_BUSINESS_URL"].rstrip("/") == (loopback if local else old_url)
    )
    require(env.get("STARDUST_CH_QUEUE") == ("1" if local else None))


def prepare():
    d = info(name)
    check_mounts(d, False)
    require(d["State"]["Running"] and sock.joinpath("business.sock").is_socket())
    require(module.read_bytes() == Path("cloud_business.py").read_bytes())
    server = next(
        Path(m["Source"]) for m in d["Mounts"] if m["Destination"] == "/app/server"
    )
    content = (server / "proposal/cloud_business.py").read_bytes()
    require(
        hashlib.sha256(content).hexdigest()
        == "2e6ad8af59f0bf16e95a7a1351e4e130011a4ad91fbbf50136b867d405d5a4da"
    )
    existing = docker("ps", "-a", "--format", "{{.Names}}").decode().splitlines()
    require(previous not in existing and candidate not in existing)
    opts = [
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,size=384m",
        "--cpus",
        "1",
        "--pids-limit",
        "256",
        "--memory",
        "2g",
        "--memory-swap",
        "2g",
        "--network",
        "bridge",
        "--pull",
        "never",
    ]
    for bind in d["HostConfig"]["Binds"] + [
        f"{module}:/app/server/proposal/cloud_business.py:ro",
        f"{sock}:/run/ch-worker:ro",
    ]:
        opts += ["-v", bind]
    # The isolated probe has no production credentials and cannot claim a job.
    probe = """import os,httpx
from proposal import cloud_business as cb
assert os.getuid()==10001 and cb._worker_local
assert cb._client.get("http://127.0.0.1:18092/health").status_code==200
try:
 cb.call("/v1/worker/claim",{}, token="invalid-synthetic-probe")
except cb.CloudBusinessError as error:
 assert error.status==403
else:raise RuntimeError
print("private socket OK")"""
    synthetic = [
        "-e",
        "STARDUST_CH_QUEUE=1",
        "-e",
        "STARDUST_BUSINESS_URL=" + loopback,
        "-e",
        "STARDUST_BUSINESS_SECRET=synthetic-forbidden-worker-check-only",
    ]
    require(
        docker(
            "run", "--rm", *opts, *synthetic, image, "python", "-B", "-c", probe
        ).strip()
        == b"private socket OK"
    )
    print(
        "Unprivileged socket, service-identity rejection and immutable mounts passed",
        flush=True,
    )
    h = d["HostConfig"]
    opts += ["--log-driver", h["LogConfig"]["Type"]]
    for k, v in h["LogConfig"]["Config"].items():
        opts += ["--log-opt", k + "=" + v]
    for k, v in (d["Config"]["Labels"] or {}).items():
        opts += ["--label", k + "=" + v]
    env = environment(d)
    env.update(STARDUST_BUSINESS_URL=loopback, STARDUST_CH_QUEUE="1")
    require(all("\n" not in v and "\r" not in v for v in env.values()))
    data = "".join(k + "=" + v + "\n" for k, v in env.items()).encode()
    docker(
        "create",
        "--name",
        candidate,
        *opts,
        "--env-file",
        "/dev/stdin",
        image,
        data=data,
    )
    new = info(candidate)
    require(not new["State"]["Running"] and environment(new) == env)
    check_mounts(new, True)
    for k in (
        "Memory",
        "MemorySwap",
        "NanoCpus",
        "PidsLimit",
        "LogConfig",
        "ShmSize",
        "IpcMode",
        "NetworkMode",
        "ReadonlyRootfs",
        "SecurityOpt",
        "CapDrop",
    ):
        require(new["HostConfig"][k] == h[k], "limits differ: " + k)
    print(
        "Inactive candidate ready. All original runtime values matched except queue routing.",
        flush=True,
    )


def handoff(reverse=False):
    standby, parked = (previous, candidate) if reverse else (candidate, previous)
    live, next_worker = info(name), info(standby)
    check_mounts(live, reverse)
    check_mounts(next_worker, not reverse)
    require(not next_worker["State"]["Running"] and live["State"]["Running"])
    require(
        parked not in docker("ps", "-a", "--format", "{{.Names}}").decode().splitlines()
    )
    current_id, next_id = live["Id"], next_worker["Id"]
    idle(current_id, 2)
    print("Two idle polls, no active heartbeat", flush=True)
    docker("stop", "-t", "1", current_id)
    try:
        require(not info(current_id)["State"]["Running"])
        docker("update", "--restart=no", current_id)
        docker("rename", current_id, parked)
        docker("rename", next_id, name)
        docker("update", "--restart=unless-stopped", next_id)
        docker("start", next_id)
        require(info(next_id)["State"]["Running"])
    except Exception:
        if not info(next_id)["State"]["Running"]:
            docker("update", "--restart=no", next_id)
            if info(next_id)["Name"] == "/" + name:
                docker("rename", next_id, standby)
            if info(current_id)["Name"] != "/" + name:
                docker("rename", current_id, name)
            docker("update", "--restart=unless-stopped", current_id)
            docker("start", current_id)
        raise
    print(
        "Single active consumer. Previous container retained without auto-start.",
        flush=True,
    )
    idle(next_id, 3, 40)
    out = subprocess.run(
        ["docker", "logs", "--since", info(next_id)["State"]["StartedAt"], next_id],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=10,
        check=True,
    ).stdout
    errors = out.count(b"queue unavailable") + out.count(b"Traceback")
    print("Three post-switch idle cycles. Queue errors:", errors, flush=True)
    if errors and not reverse:
        handoff(True)
        raise RuntimeError("automatic rollback after polling errors")
    require(not errors and not info(current_id)["State"]["Running"])


if __name__ == "__main__":
    require(os.getuid() == 0 and len(sys.argv) == 2)
    with (base / "private" / "queue.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        {"prepare": prepare, "activate": handoff, "restore": lambda: handoff(True)}[
            sys.argv[1]
        ]()
