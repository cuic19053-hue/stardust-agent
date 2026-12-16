-- Isolated identity store, not exposed via PostgREST.
BEGIN;
CREATE ROLE ch_login LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOINHERIT;
ALTER ROLE ch_login SET statement_timeout = '4s';
ALTER ROLE ch_login SET lock_timeout = '2s';
ALTER ROLE ch_login SET idle_in_transaction_session_timeout = '5s';
REVOKE ALL ON DATABASE ch_accounts FROM PUBLIC;
GRANT CONNECT ON DATABASE ch_accounts TO ch_login;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
CREATE SCHEMA identity_store;
REVOKE ALL ON SCHEMA identity_store FROM PUBLIC;
GRANT USAGE ON SCHEMA identity_store TO ch_login;
CREATE TABLE identity_store.accounts (
  id uuid PRIMARY KEY, email text NOT NULL, created_at timestamptz NOT NULL,
  verifier text NOT NULL, verified boolean NOT NULL DEFAULT false,
  suspended_until timestamptz, deleted boolean NOT NULL DEFAULT true,
  anonymous boolean NOT NULL DEFAULT true, mfa boolean NOT NULL DEFAULT true,
  generation bigint NOT NULL DEFAULT 1 CHECK(generation > 0),
  CHECK(length(btrim(email)) BETWEEN 3 AND 320)
);
CREATE UNIQUE INDEX accounts_email ON identity_store.accounts(lower(btrim(email)));
CREATE TABLE identity_store.sessions (
  id uuid PRIMARY KEY,
  account uuid NOT NULL REFERENCES identity_store.accounts ON DELETE CASCADE,
  generation bigint NOT NULL,
  access_digest bytea NOT NULL UNIQUE CHECK(octet_length(access_digest)=32),
  refresh_digest bytea NOT NULL UNIQUE CHECK(octet_length(refresh_digest)=32),
  valid_until timestamptz NOT NULL,
  absolute_end timestamptz NOT NULL,
  CHECK(valid_until <= absolute_end)
);
CREATE INDEX sessions_owner ON identity_store.sessions(account);
CREATE INDEX sessions_expiry ON identity_store.sessions(absolute_end);
CREATE TABLE identity_store.budget (
  label bytea PRIMARY KEY CHECK(octet_length(label)=32),
  start_at timestamptz NOT NULL, used integer NOT NULL CHECK(used>0)
);
CREATE INDEX budget_expiry ON identity_store.budget(start_at);
GRANT SELECT, UPDATE(verifier) ON identity_store.accounts TO ch_login;
GRANT SELECT, INSERT, DELETE, UPDATE(access_digest,refresh_digest,valid_until)
  ON identity_store.sessions TO ch_login;
GRANT SELECT, INSERT, DELETE, UPDATE(used,start_at) ON identity_store.budget TO ch_login;
COMMIT;
