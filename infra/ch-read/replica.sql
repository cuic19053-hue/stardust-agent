BEGIN;
REVOKE ALL ON DATABASE stardust_reads FROM PUBLIC;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
CREATE ROLE workspace_reader LOGIN NOSUPERUSER NOBYPASSRLS NOINHERIT CONNECTION LIMIT 8;
GRANT CONNECT ON DATABASE stardust_reads TO workspace_reader;
CREATE SCHEMA workspace;
GRANT USAGE ON SCHEMA workspace TO workspace_reader;
CREATE TABLE workspace.snapshot(
 owner uuid NOT NULL,
 view_name text NOT NULL,
 project text NOT NULL,
 amount integer NOT NULL,
 body text NOT NULL CHECK (octet_length(body)<=6291456 AND jsonb_typeof(body::jsonb)='array'),
 refreshed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(owner,view_name,project,amount),
 CHECK((view_name='list' AND project='' AND amount=0) OR
   (project ~ '^[a-f0-9]{32}$' AND ((view_name IN ('one','documents') AND amount=0)
    OR (view_name='messages' AND amount IN (40,41,80,200)))))
);
ALTER TABLE workspace.snapshot ENABLE ROW LEVEL SECURITY;
CREATE POLICY caller ON workspace.snapshot FOR ALL TO workspace_reader
 USING(owner=nullif(current_setting('workspace.owner',true),'')::uuid)
 WITH CHECK(owner=nullif(current_setting('workspace.owner',true),'')::uuid);
GRANT SELECT,INSERT,UPDATE(body,refreshed_at) ON workspace.snapshot TO workspace_reader;
ALTER ROLE workspace_reader SET statement_timeout='2s';
ALTER ROLE workspace_reader SET lock_timeout='600ms';
ALTER ROLE workspace_reader SET idle_in_transaction_session_timeout='4s';
COMMIT;
