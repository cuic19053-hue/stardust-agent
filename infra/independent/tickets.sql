-- One local staging capability per transfer. Consumption and object creation share a transaction.
BEGIN;
DO $$ BEGIN IF current_database()<>'stardust_stage' OR current_setting('listen_addresses')<>'' THEN
 RAISE EXCEPTION 'isolated stage required'; END IF; END $$;
CREATE TABLE file_store.tickets(
 digest bytea PRIMARY KEY CHECK(octet_length(digest)=32),name text NOT NULL,
 direction text NOT NULL CHECK(direction IN ('GET','PUT')),
 version uuid, expires timestamptz NOT NULL
);
ALTER TABLE file_store.tickets ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_ticket ON file_store.tickets FOR ALL TO file_api USING(file_store.owns(name))
 WITH CHECK(file_store.owns(name) AND (direction='GET' OR file_store.writable()));
GRANT SELECT,INSERT,DELETE,UPDATE(version) ON file_store.tickets TO file_api;
COMMIT;
