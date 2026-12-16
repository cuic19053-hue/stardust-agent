"""Only synthetic cache rows in an isolated, disposable PostgreSQL instance."""

import subprocess
import sys
from pathlib import Path

here = Path(__file__).resolve().parent
sys.path.insert(0, str(here.parent / "independent"))
from cold_recovery import isolated_postgres


def test_expiry():
    with isolated_postgres() as cid:
        base = ["docker", "exec", "-i", "-u", "postgres", cid]
        subprocess.run(base + ["createdb", "stardust_reads"], check=True)

        def run(sql, db="stardust_reads", reject=False):
            proc = subprocess.run(
                base + ["psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-d", db],
                input=sql,
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert (proc.returncode != 0) == reject, "unexpected SQL outcome"
            return proc.stdout.strip()

        expire = (here / "expire.sql").read_text()
        run(expire, "stardust_stage", reject=True)
        run((here / "replica.sql").read_text())
        run("""
            INSERT INTO workspace.snapshot
              SELECT gen_random_uuid(),'list','',0,'[]',now()-age
              FROM unnest(ARRAY[interval '26h', interval '23h', interval '0h']) age;
            CREATE TABLE workspace.other(x int);
            INSERT INTO workspace.other VALUES(7);
            CREATE FUNCTION workspace.ignored() RETURNS trigger LANGUAGE plpgsql
              AS $$ BEGIN RETURN OLD; END $$;
            CREATE TRIGGER unexpected BEFORE DELETE ON workspace.snapshot
              FOR EACH ROW EXECUTE FUNCTION workspace.ignored();
        """)
        run(expire, reject=True)
        assert run("SELECT count(*) FROM workspace.snapshot") == "3"
        run("DROP TRIGGER unexpected ON workspace.snapshot")
        assert run(expire) == "expired cache entries 1"
        assert run(expire) == "expired cache entries 0"
        assert run("SELECT count(*) FROM workspace.snapshot") == "2"
        assert run("SELECT x FROM workspace.other") == "7"
        run("SET ROLE workspace_reader; DELETE FROM workspace.snapshot", reject=True)
        print(
            "Scope, schema guard, expiry, fresh rows, idempotency and reader permissions passed"
        )


if __name__ == "__main__":
    test_expiry()
