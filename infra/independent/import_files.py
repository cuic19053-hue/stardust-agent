"""Shared stage importer. The CH CLI takes only per-object export keys on stdin."""

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from app.sealed import AESGCM, BLOCK, Upload

ROOT = Path("/opt/stardust-pg-stage")
ARCHIVE = Path("/var/backups/stardust/history-20261216/current/objects")
PSQL = [
    "docker",
    "exec",
    "-i",
    "-u",
    "postgres",
    "stardust-pg-stage",
    "psql",
    "-XqAt",
    "-v",
    "ON_ERROR_STOP=1",
    "-v",
    "VERBOSITY=sqlstate",
    "-d",
    "stardust_stage",
]


def check(ok):
    if not ok:
        raise RuntimeError("import validation failed")


def run():
    check(os.geteuid() == 0 and not sys.stdin.isatty())
    keys = json.load(sys.stdin)
    inventory = load_inventory(PSQL)
    check(inventory and set(keys) == {r["blob"] for r in inventory})
    keyfile = ROOT / "secrets/files"
    if not keyfile.exists():
        with keyfile.open("xb") as f:
            f.write(os.urandom(32))
        keyfile.chmod(0o400)
        os.chown(keyfile, 65534, 65534)
    cipher = AESGCM(keyfile.read_bytes())

    def read_object(name):
        path = ROOT / "objects" / name
        if not path.exists():
            path = ARCHIVE / name
        check(not path.is_symlink() and path.is_file())
        blob = path.read_bytes()
        check(blob[:4] == b"SDB2")
        return AESGCM(base64.b64decode(keys[name], validate=True)).decrypt(
            blob[4:16], blob[16:], name.encode()
        )

    import_objects(PSQL, inventory, cipher, read_object)


def load_inventory(psql):
    query = """
    SELECT json_build_object('name',o.name,'mime',o.mime,'size',o.size,'blob',f.blob,'hash',f.sha256)
    FROM storage.objects o JOIN recovery.file_map f USING(bucket_id,name)
    WHERE o.bucket_id='stardust-project-files' AND current_database()='stardust_stage'
      AND current_setting('listen_addresses')='' AND NOT EXISTS(SELECT FROM file_store.uploads);
    """
    return [
        json.loads(x)
        for x in subprocess.check_output(psql, input=query.encode()).splitlines()
    ]


def import_objects(psql, inventory, cipher, read_object):
    check(inventory)
    total = blocks = 0
    with subprocess.Popen(
        psql,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as proc:

        def write(line):
            proc.stdin.write((line + "\n").encode())

        try:
            write("BEGIN;")
            write(
                "CREATE TEMP TABLE batch(id uuid, name64 text, mime64 text, size bigint, off bigint, sealed64 text) ON COMMIT DROP;"
            )
            write("COPY batch FROM STDIN;")
            for rec in inventory:
                name = rec["blob"]
                check(re.fullmatch("[a-f0-9]{64}\\.gcm", name))
                plain = read_object(name)
                check(
                    len(plain) == rec["size"]
                    and hashlib.sha256(plain).hexdigest() == rec["hash"]
                )
                upload = Upload(uuid4(), rec["name"], rec["mime"], len(plain))
                total += len(plain)
                for off in range(0, len(plain), BLOCK):
                    encrypted = upload.seal(cipher, off, plain[off : off + BLOCK])
                    write(
                        "\t".join(
                            [
                                str(upload.id),
                                base64.b64encode(upload.name.encode()).decode(),
                                base64.b64encode(upload.mime.encode()).decode(),
                                str(upload.size),
                                str(off),
                                base64.b64encode(encrypted).decode(),
                            ]
                        )
                    )
                    blocks += 1
            write(r"\.")
            write("""INSERT INTO file_store.uploads(id,name,mime,size,received,complete)
                SELECT id,convert_from(decode(name64,'base64'),'UTF8'),convert_from(decode(mime64,'base64'),'UTF8'),
                size,size,true FROM batch WHERE off=0;
            INSERT INTO file_store.parts SELECT id,off,decode(sealed64,'base64') FROM batch;
            DO $$ BEGIN IF EXISTS (SELECT 1 FROM storage.objects o FULL JOIN file_store.uploads u USING(name)
                WHERE o.size IS DISTINCT FROM u.size OR o.mime IS DISTINCT FROM u.mime)
                THEN RAISE EXCEPTION 'inventory mismatch'; END IF; END $$;
            COMMIT;""")
        finally:
            proc.stdin.close()
        check(proc.wait() == 0)
    print(
        "imported", len(inventory), "objects", total, "bytes", blocks, "sealed blocks"
    )


if __name__ == "__main__":
    os.umask(0o077)
    run()
