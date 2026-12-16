"""CH aggregate checks. No account identities, source rows or credentials are printed."""

import hashlib
import json
import socket
import struct
import subprocess
from uuid import uuid4


def read(command, value=None):
    head = json.dumps(command).encode()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(4)
        sock.connect("/opt/stardust-reads/run/reads.sock")
        sock.sendall(
            struct.pack("!Ii", len(head), -1 if value is None else len(value))
            + head
            + (value or b"")
        )
        with sock.makefile("rb") as stream:
            (n,) = struct.unpack("!I", stream.read(4))
            if n > 6291456:
                raise RuntimeError("bad length")
            return stream.read(n)


def verify():
    if read({"probe": True}) != b"ready":
        raise RuntimeError("probe failed")
    cmd = [
        "docker",
        "exec",
        "-i",
        "-u",
        "postgres",
        "stardust-reads-db",
        "psql",
        "-XqAt",
        "-v",
        "ON_ERROR_STOP=1",
        "-d",
        "stardust_reads",
    ]
    records = (
        subprocess.check_output(
            cmd,
            input=b"""BEGIN READ ONLY; SELECT owner,view_name,project,amount,encode(sha256(convert_to(body,'UTF8')),'hex')
      FROM workspace.snapshot;COMMIT;""",
        )
        .decode()
        .splitlines()
    )
    failures = 0
    stranger = str(uuid4())
    for row in records:
        owner, v, project, n, digest = row.split("|")
        q = {"owner": owner, "view": v, "project": project, "size": int(n)}
        if hashlib.sha256(read(q)).hexdigest() != digest:
            failures += 1
        q["owner"] = stranger
        if read(q) != b"":
            failures += 1
    if failures or not records:
        raise RuntimeError("read isolation or digest failure")
    print("verified local results and foreign misses", len(records))


if __name__ == "__main__":
    verify()
