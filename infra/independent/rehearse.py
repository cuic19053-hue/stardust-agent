"""Restore a full custom dump into a disposable, networkless second cluster."""

import re
import subprocess
import time
import uuid

SOURCE = "stardust-pg-stage"
IMAGE = "sha256:484e838076e04939d27d3e176e91c86eea96236126023be8d3059761122e579f"
DATABASE = "stardust_stage"
ROLES = """CREATE ROLE anon NOLOGIN;
CREATE ROLE authenticated NOLOGIN;
CREATE ROLE service_role NOLOGIN BYPASSRLS;
CREATE ROLE web_reader LOGIN NOINHERIT;
GRANT authenticated TO web_reader;
ALTER ROLE web_reader SET default_transaction_read_only=on;
CREATE ROLE file_api LOGIN NOINHERIT;
ALTER ROLE file_api SET statement_timeout='10s';
ALTER ROLE file_api SET idle_in_transaction_session_timeout='30s';
REVOKE ALL ON DATABASE stardust_stage FROM PUBLIC;
GRANT CONNECT ON DATABASE stardust_stage TO web_reader,file_api;"""


def run(host, args):
    return ["docker", "exec", "-i", "-u", "postgres", host, *args]


def sql(host, body):
    args = [
        "psql",
        "-XqAt",
        "-v",
        "VERBOSITY=sqlstate",
        "-v",
        "ON_ERROR_STOP=1",
        "-d",
        DATABASE,
    ]
    return (
        subprocess.check_output(run(host, args), input=body.encode(), timeout=120)
        .decode()
        .strip()
    )


def check(ok):
    if not ok:
        raise RuntimeError("isolated restore verification failed")


def summary(host):
    inventory = sql(
        host,
        "SELECT source_table,expected,expected_sha FROM recovery.checks ORDER BY source_table",
    )
    queries = []
    goal = []
    for row in inventory.splitlines():
        name, count, digest = row.split("|")
        check(re.fullmatch("[a-z_]+[.][a-z_]+", name))
        goal.append(f"{count}|{digest}")
        queries.append(f"""SELECT count(*), encode(sha256(convert_to(coalesce(string_agg(h,'' ORDER BY h COLLATE "C"),''),'UTF8')),'hex')
          FROM (SELECT encode(sha256(convert_to(to_jsonb(t)::text,'UTF8')),'hex') h FROM {name} t) x;""")
    actual = sql(host, "SET timezone='UTC';" + "\n".join(queries)).splitlines()
    check(len(goal) == 34 and goal == actual)
    sealed = sql(
        host,
        """SELECT count(*),encode(sha256(convert_to(string_agg(
        upload_id::text||':'||start_at::text||':'||encode(sha256(sealed),'hex'),',' ORDER BY upload_id,start_at),'UTF8')),'hex')
        FROM file_store.parts;
        SELECT count(*),sum(size),encode(sha256(convert_to(string_agg(to_jsonb(u)::text,',' ORDER BY u.id),'UTF8')),'hex')
        FROM file_store.uploads u WHERE complete;
        SELECT count(*) FROM pg_policies WHERE schemaname IN ('public','storage','file_store');
        SELECT count(*) FROM file_store.writers;""",
    )
    check(sealed.splitlines()[-1] == "0")
    return actual, sealed


def main():
    check(
        sql(SOURCE, "select current_database(),current_setting('listen_addresses')")
        == DATABASE + "|"
    )
    expected = summary(SOURCE)
    name = "stardust-restore-" + uuid.uuid4().hex[:12]
    target = subprocess.check_output(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "--network",
            "none",
            "--pull=never",
            "--tmpfs",
            "/var/lib/postgresql/data:rw,noexec,nosuid,nodev,size=2304m,uid=999,gid=999,mode=0700",
            "--tmpfs",
            "/var/run/postgresql:rw,nosuid,nodev,size=4m,uid=999,gid=999,mode=0755",
            "--log-driver=none",
            "--user",
            "999:999",
            "--cap-drop",
            "ALL",
            "--memory",
            "3g",
            "--cpus",
            "1.5",
            "-e",
            "POSTGRES_DB=" + DATABASE,
            "--entrypoint",
            "sh",
            IMAGE,
            "-ec",
            'export POSTGRES_PASSWORD="$(head -c 48 /dev/urandom|base64)";exec docker-entrypoint.sh postgres -c listen_addresses="" -c log_min_error_statement=panic -c log_error_verbosity=terse',
        ],
        text=True,
    ).strip()
    try:
        for _ in range(50):
            cmd = run(
                target,
                [
                    "sh",
                    "-ec",
                    'test "$(cat /proc/1/comm)" = postgres;pg_isready -q -U postgres -d '
                    + DATABASE,
                ],
            )
            if subprocess.run(cmd, capture_output=True, check=False).returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError("isolated cluster unavailable")
        sql(target, ROLES)
        print("Restoring isolated PostgreSQL 16 copy", flush=True)
        with subprocess.Popen(
            run(SOURCE, ["pg_dump", "-Fc", "-Z0", "-d", DATABASE]),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as backup:
            restored = subprocess.run(
                run(
                    target,
                    [
                        "pg_restore",
                        "--single-transaction",
                        "--exit-on-error",
                        "-d",
                        DATABASE,
                    ],
                ),
                stdin=backup.stdout,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=300,
                check=False,
            )
            backup.stdout.close()
            if restored.returncode:
                print(
                    [
                        line[:140]
                        for line in restored.stderr.decode(
                            errors="replace"
                        ).splitlines()
                        if "ERROR:" in line
                    ][:2]
                )
            check(not restored.returncode and not backup.wait(timeout=10))
        check(summary(target) == expected)
        print(
            "Restored 34 datasets, encrypted blocks, file index and policy counts matched"
        )
    finally:
        subprocess.run(
            ["docker", "stop", "--timeout", "8", target],
            stdout=subprocess.DEVNULL,
            check=True,
        )


if __name__ == "__main__":
    main()
