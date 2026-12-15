"""Run as root on CH via SSH. No production clients or credentials."""

import json
import subprocess
from pathlib import Path
from uuid import uuid4

ROOT = Path("/opt/stardust-pg-stage")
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


def sql(q):
    return subprocess.check_output(PSQL, input=q.encode()).decode().strip()


def main():
    if (
        sql(
            "select current_database(), current_setting('listen_addresses'),(select count(*) from file_store.writers)"
        )
        != "stardust_stage||0"
    ):
        raise RuntimeError("probe requires a closed stage")
    users = json.loads(
        sql("""SELECT json_agg(json_build_object('uid',u.id,'projects',ARRAY(SELECT id FROM src_public.projects p WHERE p.owner_id=u.id),
        'wallet',w.balance_micro_cny,'active',u.deleted_at IS NULL AND NOT coalesce(u.is_anonymous,false)
        AND (u.banned_until IS NULL OR u.banned_until<=now())) ORDER BY u.banned_until NULLS LAST)
        FROM src_auth.users u JOIN src_public.workbench_credit_wallets w ON w.user_id=u.id""")
    )
    files = json.loads(
        sql("""SELECT json_agg(json_build_object('path',name,'size',size,'sha',f.sha256) ORDER BY size DESC)
            FROM src_storage.objects o JOIN recovery.file_map f USING(bucket_id,name)""")
    )
    actors = [(str(uuid4()), uuid4().hex) for _ in range(2)]
    setup = []
    cleanup = []
    for uid, pid in actors:
        setup.append(f"""INSERT INTO auth.users(id,created_at,is_anonymous) VALUES('{uid}',now(),false);
            INSERT INTO public.projects(id,owner_id) VALUES('{pid}','{uid}');
            INSERT INTO file_store.writers VALUES('{uid}');""")
        cleanup.append(f"""DELETE FROM file_store.tickets WHERE split_part(name,'/',1)='{uid}'; DELETE FROM file_store.uploads WHERE split_part(name,'/',1)='{uid}';
            DELETE FROM storage.objects WHERE split_part(name,'/',1)='{uid}';
            DELETE FROM auth.users WHERE id='{uid}' AND EXISTS(SELECT FROM file_store.writers WHERE user_id='{uid}');""")
    sql("BEGIN;" + "".join(setup) + "COMMIT;")
    try:
        image = (
            "sha256:dc93520903b86364d09d8d8fbe931d6f09918d95de592e7bbaf9edfddcd58ddd"
        )
        cmd = [
            "docker",
            "run",
            "--rm",
            "-i",
            "--network",
            "none",
            "--read-only",
            "--user",
            "65534:65534",
            "--pull=never",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--memory",
            "512m",
            "--ulimit",
            "core=0",
            "--log-driver",
            "none",
            "--cpus",
            "1",
            "-v",
            f"{ROOT}/modules:/modules:ro",
            "-v",
            f"{ROOT}/probe.py:/probe.py:ro",
            "-v",
            f"{ROOT}/run/rest:/rest:ro",
            "-v",
            f"{ROOT}/run/storage:/storage:ro",
            "-v",
            f"{ROOT}/secrets/jwt:/session.key:ro",
            "-e",
            "PYTHONPATH=/modules",
            "--entrypoint",
            "python3",
            image,
            "-B",
            "/probe.py",
        ]
        subprocess.run(
            cmd,
            input=json.dumps(
                {"actors": actors, "users": users, "files": files}
            ).encode(),
            check=True,
            timeout=240,
        )
    finally:
        sql("BEGIN;" + "".join(cleanup) + "COMMIT;")
        print(
            "After cleanup (writers, users, files, open uploads):",
            sql("""SELECT
        (SELECT count(*) FROM file_store.writers),(SELECT count(*) FROM auth.users),
        (SELECT count(*) FROM storage.objects),(SELECT count(*) FROM file_store.uploads WHERE NOT complete)"""),
        )


if __name__ == "__main__":
    main()
