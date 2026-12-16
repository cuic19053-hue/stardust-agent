"""Reconstruct from an authenticated migration kit, on a local ephemeral Docker instance."""

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from cryptography.exceptions import InvalidTag

from app.sealed import AESGCM, Upload
from import_files import PSQL, import_objects, load_inventory
from prepare import align, execute, require, root
from source_check import differences, parse_csv, source_sql

IMAGE = "pgvector/pgvector@sha256:484e838076e04939d27d3e176e91c86eea96236126023be8d3059761122e579f"


def unseal(path, master):
    require(path.is_file() and not path.is_symlink(), "missing encrypted input")
    data = path.read_bytes()
    label = path.name.encode()
    if data[:4] == b"SDB2" and path.parent.name == "objects":
        master = hmac.digest(master, b"stardust/object/v2\0" + label, "sha256")
    else:
        require(data[:4] == b"SDB1", "unknown encryption format")
    return AESGCM(master).decrypt(data[4:16], data[16:], label)


@contextmanager
def isolated_postgres():
    require(not os.environ.get("DOCKER_HOST"), "untrusted Docker override")
    endpoint = subprocess.check_output(
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
        text=True,
    ).strip()
    require(
        endpoint.startswith("unix:///") and Path(endpoint[7:]).is_socket(),
        "local Docker required",
    )
    cid = subprocess.check_output(
        [
            "docker",
            "run",
            "--pull=never",
            "--network",
            "none",
            "--rm",
            "-d",
            "--tmpfs",
            "/var/lib/postgresql/data:rw,nosuid,nodev,noexec,size=4g",
            "--memory",
            "5g",
            "--memory-swap",
            "5g",
            "--cpus",
            "2",
            "--log-driver=none",
            "--env",
            "POSTGRES_DB=stardust_stage",
            "--entrypoint",
            "sh",
            IMAGE,
            "-ec",
            (
                'export POSTGRES_PASSWORD="$(head -c 48 /dev/urandom | base64)"; '
                'exec docker-entrypoint.sh postgres -c listen_addresses="" -c log_min_error_statement=panic '
                "-c log_error_verbosity=terse -c max_wal_size=512MB"
            ),
        ],
        text=True,
    ).strip()
    require(re.fullmatch("[0-9a-f]{64}", cid), "unexpected container id")
    try:
        for _ in range(60):
            probe = subprocess.run(
                [
                    "docker",
                    "exec",
                    "-u",
                    "postgres",
                    cid,
                    "sh",
                    "-ec",
                    'test "$(cat /proc/1/comm)" = postgres; pg_isready -U postgres -d stardust_stage -q',
                ],
                capture_output=True,
                check=False,
                timeout=5,
            )
            if probe.returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError("database initialization timeout")
        yield cid
    finally:
        subprocess.run(
            ["docker", "stop", "--timeout", "10", cid],
            stdout=subprocess.DEVNULL,
            check=True,
        )


def read_back(psql, inventory, cipher):
    # Stream blocks in index order. Never spool decrypted files or rows.
    expected = {r["name"]: r for r in inventory}
    require(len(expected) == len(inventory), "duplicate name")
    query = r"""
    BEGIN READ ONLY;
    SET LOCAL enable_seqscan=off;
    SELECT json_build_array(u.id, u.name, u.mime, u.size, p.start_at,
        replace(encode(p.sealed,'base64'),E'\n',''))
    FROM file_store.uploads u JOIN file_store.parts p ON p.upload_id=u.id
    WHERE u.complete AND u.received=u.size ORDER BY p.upload_id,p.start_at;
    COMMIT;
    """
    offset = blocks = total = 0
    current = None
    with subprocess.Popen(
        [*psql, "-c", query], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as proc:
        for line in proc.stdout:
            uid, name, mime, size, start, data = json.loads(line)
            upload = Upload(UUID(uid), name, mime, size)
            if start == 0:
                require(
                    current is None and name in expected, "missing or duplicate file"
                )
                current = upload
                digest = hashlib.sha256()
                rec = expected.pop(name)
                require((size, mime) == (rec["size"], rec["mime"]), "wrong metadata")
            require(current == upload and start == offset, "out-of-order block")
            payload = upload.open(cipher, start, base64.b64decode(data, validate=True))
            digest.update(payload)
            offset += len(payload)
            total += len(payload)
            blocks += 1
            if offset == size:
                require(digest.hexdigest() == rec["hash"], "file digest mismatch")
                current = None
                offset = 0
        require(
            proc.wait() == 0 and not expected and current is None,
            "incomplete file verification",
        )
    print(
        "verified",
        len(inventory),
        "files",
        total,
        "bytes",
        blocks,
        "authenticated blocks",
        flush=True,
    )


def check_source_projection(psql, kit):
    # Test the exact read-only source query against the restore, before schema changes.
    # The kit has flattened file metadata. Reconstruct that projection on this disposable DB only.
    fields = """ALTER TABLE storage.objects ADD COLUMN metadata jsonb;
    UPDATE storage.objects SET metadata=jsonb_build_object('eTag',etag,'size',size,'mimetype',mime);"""
    query = fields + source_sql() + "ALTER TABLE storage.objects DROP COLUMN metadata;"
    cmd = ["--csv" if word == "-XqAt" else word for word in psql]
    result = subprocess.run(
        [*cmd, "-Xq"],
        input=query.encode(),
        capture_output=True,
        check=False,
        timeout=90,
    )
    require(result.returncode == 0, "drift query failed")
    expected = parse_csv((kit / "final-checks.csv").read_text(encoding="utf-8"))
    actual = parse_csv(result.stdout.decode())
    require(not differences(expected, actual), "source projection mismatch")
    print(
        "source query verified on restored snapshot",
        len(expected),
        "tables",
        flush=True,
    )


def drill(kit, key, wrapped):
    require(
        key.is_file()
        and not key.is_symlink()
        and key.stat().st_uid == os.getuid()
        and key.stat().st_mode & 0o077 == 0,
        "invalid key permissions",
    )
    master = key.read_bytes()
    require(len(master) == 32, "invalid key")
    file_key = unseal(wrapped, master)
    require(len(file_key) == 32, "invalid file key")
    archive = unseal(kit / "database/history.pgcustom.gcm", master)
    require(archive.startswith(b"PGDMP"), "invalid archive")
    with isolated_postgres() as cid:
        result = subprocess.run(
            [
                "docker",
                "exec",
                "-i",
                "-u",
                "postgres",
                cid,
                "pg_restore",
                "--single-transaction",
                "--exit-on-error",
                "--no-owner",
                "--no-acl",
                "-d",
                "stardust_stage",
            ],
            input=archive,
            capture_output=True,
            check=False,
            timeout=180,
        )
        require(result.returncode == 0, "pg_restore failed")
        psql = [cid if word == "stardust-pg-stage" else word for word in PSQL]
        require(cid in psql, "no isolated import target")
        check_source_projection(psql, kit)
        align(cid)
        print(
            execute((root / "billing-audit.sql").read_text(), "ledger", container=cid),
            flush=True,
        )
        inventory = load_inventory(psql)
        cipher = AESGCM(file_key)
        import_objects(
            psql,
            inventory,
            cipher,
            lambda name: unseal(kit / "current/objects" / name, master),
        )
        read_back(psql, inventory, cipher)
        stats = json.loads(
            execute(
                (root / "stage-readiness.sql").read_text(),
                "stage checks",
                container=cid,
            )
        )
        require(
            stats["isolated"]
            and stats["baseline"]
            and stats["files"] == len(inventory)
            and not any(
                stats[k]
                for k in (
                    "account_differences",
                    "writers",
                    "file_issues",
                    "wallet_issues",
                )
            ),
            "stage checks failed",
        )
        print("stage checks", json.dumps(stats, sort_keys=True))
    print("isolated reconstruction passed, temporary container stopped")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kit", type=Path)
    parser.add_argument("key", type=Path)
    parser.add_argument("wrapped", type=Path)
    args = parser.parse_args()
    try:
        drill(args.kit, args.key, args.wrapped)
    except (
        InvalidTag,
        RuntimeError,
        ValueError,
        subprocess.SubprocessError,
        OSError,
    ) as error:
        sys.exit(
            "reconstruction failed: "
            + (str(error) if isinstance(error, RuntimeError) else type(error).__name__)
        )
