"""Build stage schemas after an authorized pg_restore into a new offline container."""

import re
import subprocess
from functools import partial
from pathlib import Path

root = Path(__file__).resolve().parent
repo = root.parents[1]


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def execute(body, step="preflight", *, container):
    reply = subprocess.run(
        [
            "docker",
            "exec",
            "-i",
            "-u",
            "postgres",
            container,
            "psql",
            "-XqAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-v",
            "VERBOSITY=sqlstate",
            "-d",
            "stardust_stage",
        ],
        input=body.encode(),
        capture_output=True,
        check=False,
        timeout=180,
    )
    require(reply.returncode == 0, "failed at " + step)
    return reply.stdout.decode().strip()


def relation(name):
    require(re.fullmatch("[a-z_]+[.][a-z_]+", name), "invalid identifier")
    return ".".join('"' + part + '"' for part in name.split("."))


def digest_query(name):
    return f"""SELECT '{name}', count(*), encode(sha256(convert_to(coalesce(string_agg(h,'' ORDER BY h COLLATE "C"),''),'UTF8')),'hex')
FROM (SELECT encode(sha256(convert_to(to_jsonb(t)::text,'UTF8')),'hex') h FROM {relation(name)} t) x"""


prelude = """
ALTER SCHEMA public RENAME TO src_public;
CREATE SCHEMA public;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO PUBLIC;
CREATE ROLE anon NOLOGIN;
CREATE ROLE authenticated NOLOGIN;
CREATE ROLE service_role NOLOGIN BYPASSRLS;
CREATE SCHEMA extensions;
CREATE EXTENSION pgcrypto WITH SCHEMA extensions;
CREATE SCHEMA auth;
CREATE TABLE auth.users (LIKE src_auth.users INCLUDING ALL);
CREATE TABLE auth.identities (LIKE src_auth.identities INCLUDING ALL);
ALTER TABLE auth.identities ADD FOREIGN KEY(user_id) REFERENCES auth.users;
CREATE FUNCTION auth.uid() RETURNS uuid LANGUAGE sql STABLE AS $$
  SELECT nullif(current_setting('request.jwt.claims',true)::jsonb->>'sub','')::uuid $$;
GRANT USAGE ON SCHEMA auth TO anon,authenticated;
CREATE SCHEMA storage;
CREATE TABLE storage.buckets(id text PRIMARY KEY,name text,public boolean,file_size_limit bigint,allowed_mime_types text[]);
CREATE TABLE storage.objects (LIKE src_storage.objects INCLUDING ALL);
ALTER TABLE storage.objects ENABLE ROW LEVEL SECURITY;
GRANT USAGE ON SCHEMA storage TO authenticated;
GRANT SELECT ON storage.objects TO authenticated;
CREATE FUNCTION storage.foldername(text) RETURNS text[] LANGUAGE sql IMMUTABLE AS $$ SELECT string_to_array($1,'/') $$;
"""


def align(container="stardust-pg-stage"):
    sql = partial(execute, container=container)
    inventory = sql(
        "SELECT source_table,expected,expected_sha FROM recovery.checks ORDER BY source_table;"
    )
    checks = [
        {"source_table": n, "row_count": int(c), "rowset_sha256": d}
        for n, c, d in (r.split("|") for r in inventory.splitlines())
    ]
    tables = {c["source_table"] for c in checks}
    require(
        len(tables) == 34 and all(re.fullmatch("[a-z_]+[.][a-z_]+", t) for t in tables),
        "unexpected import",
    )
    require(
        sql(
            "SELECT current_database(),current_setting('listen_addresses'),to_regnamespace('src_auth'),to_regnamespace('auth');"
        )
        == "stardust_stage|||auth",
        "expected fresh isolated restore",
    )
    schemas = sorted({s.split(".")[0] for s in tables} - {"public"})
    sql(
        "".join(f'ALTER SCHEMA "{s}" RENAME TO "src_{s}";' for s in schemas) + prelude,
        "prelude",
    )
    source = (
        root / "migrations"
        if (root / "migrations").is_dir()
        else repo / "supabase/migrations"
    )
    migrations = sorted(source.glob("*.sql"))
    ddl_list = [
        "create schema cron; create schema net; create schema vault; revoke all on schema cron,net,vault from public;"
    ]
    require(len(migrations) == 59, "review the migration set before importing")
    for p in migrations:
        ddl = p.read_text()
        if p.name.endswith("billing_reconciliation_scheduler.sql"):
            ddl = ddl.replace("create extension if not exists pg_cron;", "").replace(
                "create extension if not exists pg_net;", ""
            )
        ddl_list.append(ddl)
    sql("\n".join(ddl_list), "migrations")
    print(
        "replayed",
        len(migrations),
        "SQL scripts, schedulers disabled; pgvector enabled",
        flush=True,
    )
    order = [
        "auth.users",
        "auth.identities",
        "public.projects",
        "public.documents",
        "public.chunks",
        "public.messages",
        "public.user_model_configs",
        "public.token_usages",
        "public.material_jobs",
        "public.material_revisions",
        "public.workbench_model_interactions",
        "public.workbench_credit_wallets",
        "public.workbench_credit_transactions",
        "public.workbench_usage_events",
        "public.workbench_vouchers",
        "public.workbench_card_redemptions",
        "storage.objects",
        "agent_private.turns",
        "agent_private.operations",
        "review_private.runs",
        "review_private.checkpoints",
        "review_private.deliveries",
        "review_private.writes",
        "review_private.events",
        "review_private.model_parts",
        "billing_private.reconciliation_queue",
        "billing_private.direct_receipts",
        "legacy_section_private.jobs",
        "material_private.innovation_request_aliases",
        "material_private.project_image_intents",
        "material_private.user_trial_receipts",
        "public.rag_public_sources",
        "public.rag_public_chunks",
        "public.rag_chunk_embeddings",
    ]
    require(set(order) == tables and len(order) == len(tables), "invalid order")
    # Use column names. Keep FK enforcement enabled and defer only the circular template pointer.

    cmd = [
        "BEGIN;",
        "SET LOCAL search_path=public,extensions;",
        "ALTER TABLE public.projects ALTER CONSTRAINT projects_template_document_id_fkey DEFERRABLE INITIALLY DEFERRED;",
    ]
    for n in order:
        if n.startswith("public.rag_"):
            require(
                not int(next(c["row_count"] for c in checks if c["source_table"] == n)),
                "nonempty vectors",
            )
            continue
        q = relation(n)
        src = relation("src_" + n)
        cmd.append("ALTER TABLE " + q + " DISABLE TRIGGER USER;")
        cmd.append(f"""DO $block$ DECLARE cols text; BEGIN
          SELECT string_agg(quote_ident(attname),',' ORDER BY attnum) INTO cols FROM pg_attribute
            WHERE attrelid='{src}'::regclass AND attnum>0 AND NOT attisdropped;
          EXECUTE format('INSERT INTO {q} (%s) OVERRIDING SYSTEM VALUE SELECT %s FROM {src}',cols,cols);
          EXCEPTION WHEN OTHERS THEN RAISE NOTICE 'TABLE {n}'; RAISE;
          END $block$;""")
    cmd.append("SET CONSTRAINTS ALL IMMEDIATE;")
    cmd.extend(
        "ALTER TABLE " + relation(n) + " ENABLE TRIGGER USER;"
        for n in order
        if not n.startswith("public.rag_")
    )
    cmd.extend(
        [
            "ALTER TABLE public.projects ALTER CONSTRAINT projects_template_document_id_fkey NOT DEFERRABLE;",
            "COMMIT;",
        ]
    )
    sql("\n".join(cmd), "load")
    print("reloaded all tables", flush=True)
    print(sql((root / "check-write.sql").read_text(), "insert-probe"), flush=True)
    query = " UNION ALL ".join(digest_query(n) for n in sorted(tables))
    results = sql("SET timezone='UTC';" + query + ";", "hashes")
    actual = {
        a: (int(b), c) for a, b, c in (line.split("|") for line in results.splitlines())
    }
    bad = [
        n
        for n in tables
        if actual[n]
        != next(
            (int(r["row_count"]), r["rowset_sha256"])
            for r in checks
            if r["source_table"] == n
        )
    ]
    print(
        "source digest mismatches",
        bad,
        "rows",
        sum(v[0] for v in actual.values()),
        flush=True,
    )
    require(not bad, "check failed")
    print(sql((root / "tenant-check.sql").read_text(), "rls"), flush=True)

    sql((root / "storage.sql").read_text(), "storage")
    sql((root / "tickets.sql").read_text(), "tickets")


if __name__ == "__main__":
    align()
