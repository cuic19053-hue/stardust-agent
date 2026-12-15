-- Apply once to a verified, isolated staging import. Never grant this cluster production credentials.
BEGIN;
DO $$
BEGIN
 IF current_database()<>'stardust_stage' OR current_setting('listen_addresses')<>'' OR
    to_regclass('recovery.file_map') IS NULL THEN RAISE EXCEPTION 'Isolated import required'; END IF;
END $$;
REVOKE ALL ON DATABASE stardust_stage FROM PUBLIC;
CREATE ROLE web_reader LOGIN NOINHERIT;
GRANT authenticated TO web_reader;
ALTER ROLE web_reader SET default_transaction_read_only=on;
CREATE ROLE file_api LOGIN NOINHERIT;
GRANT CONNECT ON DATABASE stardust_stage TO web_reader,file_api;
CREATE SCHEMA file_store;
REVOKE ALL ON SCHEMA file_store FROM PUBLIC;
CREATE TABLE file_store.writers(user_id uuid PRIMARY KEY REFERENCES auth.users ON DELETE CASCADE);
CREATE TABLE file_store.uploads(
  id uuid PRIMARY KEY, name text NOT NULL, mime text NOT NULL,
  size bigint NOT NULL CHECK(size BETWEEN 1 AND 50000000),
  received bigint NOT NULL DEFAULT 0 CHECK(received BETWEEN 0 AND size),
  created_at timestamptz NOT NULL DEFAULT now(),
  complete boolean NOT NULL DEFAULT false,
  CHECK(NOT complete OR received=size)
);
CREATE UNIQUE INDEX single_current ON file_store.uploads(name) WHERE complete;
CREATE INDEX incomplete_by_expiry ON file_store.uploads(created_at) WHERE NOT complete;
CREATE TABLE file_store.parts(
  upload_id uuid NOT NULL REFERENCES file_store.uploads(id) ON DELETE CASCADE,
  start_at bigint NOT NULL CHECK(start_at>=0),
  sealed bytea NOT NULL CHECK(octet_length(sealed) BETWEEN 29 AND 6291484),
  PRIMARY KEY(upload_id,start_at)
);
CREATE FUNCTION auth.active_account() RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER
  SET search_path='' AS $$
 SELECT EXISTS(SELECT 1 FROM auth.users WHERE id=auth.uid() AND deleted_at IS NULL
   AND NOT coalesce(is_anonymous,false) AND (banned_until IS NULL OR banned_until<=now()));
$$;
CREATE FUNCTION auth.reader_guard() RETURNS void LANGUAGE plpgsql STABLE SECURITY DEFINER
  SET search_path='' AS $$
DECLARE claims jsonb:=current_setting('request.jwt.claims')::jsonb;
BEGIN
 IF (claims->>'iss') IS DISTINCT FROM 'stardust-stage' OR (claims->>'aud') IS DISTINCT FROM 'stardust-stage'
    OR (claims->>'role') IS DISTINCT FROM 'authenticated' OR NOT auth.active_account()
    OR (claims->>'exp') IS NULL OR (claims->>'iat') IS NULL
    OR (claims->>'exp')::bigint<=extract(epoch from now())
    OR (claims->>'iat')::bigint>extract(epoch from now())+5
    OR (claims->>'exp')::bigint-(claims->>'iat')::bigint NOT BETWEEN 1 AND 300
    OR current_setting('request.method') NOT IN ('HEAD','GET')
    OR current_setting('request.path') NOT IN ('/projects','/documents','/messages',
       '/workbench_credit_wallets','/workbench_credit_transactions','/workbench_usage_events') THEN
    RAISE insufficient_privilege USING MESSAGE='Read scope denied';
 END IF;
END $$;
REVOKE ALL ON FUNCTION auth.active_account(),auth.reader_guard() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION auth.reader_guard() TO authenticated;
GRANT USAGE ON SCHEMA auth,storage,file_store TO file_api;
GRANT EXECUTE ON FUNCTION auth.active_account(),auth.uid() TO file_api;
GRANT SELECT(id,owner_id) ON public.projects TO file_api;
CREATE POLICY file_project ON public.projects FOR SELECT TO file_api USING(owner_id=auth.uid() AND auth.active_account());
GRANT SELECT ON file_store.writers TO file_api;
CREATE FUNCTION file_store.owns(path text) RETURNS boolean LANGUAGE sql STABLE SECURITY INVOKER
 SET search_path='' AS $$
 SELECT split_part(path,'/',1)=auth.uid()::text AND EXISTS(
   SELECT 1 FROM public.projects WHERE id=split_part(path,'/',2) AND owner_id=auth.uid());
$$;
CREATE FUNCTION file_store.writable() RETURNS boolean LANGUAGE sql STABLE SECURITY INVOKER
 SET search_path='' AS $$
 SELECT EXISTS(SELECT 1 FROM file_store.writers WHERE user_id=auth.uid());
$$;
REVOKE ALL ON FUNCTION file_store.owns(text),file_store.writable() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION file_store.owns(text),file_store.writable() TO file_api;
ALTER TABLE file_store.uploads ENABLE ROW LEVEL SECURITY;
ALTER TABLE file_store.parts ENABLE ROW LEVEL SECURITY;
CREATE POLICY scoped_objects ON storage.objects FOR SELECT TO file_api
 USING(bucket_id='stardust-project-files' AND file_store.owns(name));
CREATE POLICY scoped_object_changes ON storage.objects FOR ALL TO file_api
 USING(bucket_id='stardust-project-files' AND file_store.owns(name) AND file_store.writable());
CREATE POLICY scoped_uploads ON file_store.uploads FOR SELECT TO file_api USING(file_store.owns(name));
CREATE POLICY scoped_upload_changes ON file_store.uploads FOR ALL TO file_api
 USING(file_store.owns(name) AND file_store.writable());
CREATE POLICY scoped_part_read ON file_store.parts FOR SELECT TO file_api
 USING(EXISTS(SELECT FROM file_store.uploads u WHERE u.id=upload_id));
CREATE POLICY scoped_part_insert ON file_store.parts FOR INSERT TO file_api
 WITH CHECK(file_store.writable() AND EXISTS(SELECT FROM file_store.uploads u WHERE u.id=upload_id AND NOT complete));
GRANT SELECT,INSERT,UPDATE,DELETE ON storage.objects,file_store.uploads TO file_api;
GRANT SELECT,INSERT ON file_store.parts TO file_api;
ALTER ROLE file_api SET statement_timeout='10s';
ALTER ROLE file_api SET idle_in_transaction_session_timeout='30s';
COMMIT;
