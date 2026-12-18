"""Run one private service. Does not change Spring, ingress, or the worker."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys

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


def main():
    if sys.argv[1:] not in ([], ["--check"], ["--ops"], ["--ops", "--check"]):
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
    if sock.exists():
        raise SystemExit("Engine socket already exists")
    os.chown(sock.parent, 10001, 10001)
    # Do not put credentials in docker inspect, shell history, a bind mount, or command arguments.
    args = container_args(image, revision, role)
    status = subprocess.run(args, input=data).returncode
    # Preserve the mounted directory across systemd restarts. Only remove the
    # old socket after Docker has actually released the container name.
    remaining = subprocess.run(
        ["docker", "ps", "-aq", "--filter", f"name=^/{name}$"],
        check=True, capture_output=True,
    )
    if not remaining.stdout.strip() and sock.is_socket():
        sock.unlink()
    raise SystemExit(status)


if __name__ == "__main__":
    main()
