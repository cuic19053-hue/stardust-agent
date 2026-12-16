-- Reconstructible response cache only. Abort on any unexpected table dependency.
BEGIN;
SET LOCAL search_path = pg_catalog;
SET LOCAL lock_timeout = '500ms';
SET LOCAL statement_timeout = '5s';
DO $$
BEGIN
 IF current_database() <> 'stardust_reads' OR current_setting('listen_addresses') <> ''
    OR to_regnamespace('auth') IS NOT NULL OR to_regnamespace('recovery') IS NOT NULL
 THEN RAISE EXCEPTION 'Expected private CH read cache'; END IF;
END $$;
LOCK TABLE ONLY workspace.snapshot IN ROW EXCLUSIVE MODE;
DO $$
DECLARE target oid := 'workspace.snapshot'::regclass;
BEGIN
 IF NOT EXISTS (SELECT FROM pg_class WHERE oid=target AND relkind='r' AND relrowsecurity)
 OR EXISTS (SELECT FROM pg_trigger WHERE tgrelid=target)
 OR EXISTS (SELECT FROM pg_rewrite WHERE ev_class=target)
 OR EXISTS (SELECT FROM pg_constraint WHERE confrelid=target)
 OR EXISTS (SELECT FROM pg_inherits WHERE inhparent=target OR inhrelid=target)
 OR (SELECT array_agg(attname::text ORDER BY attnum) FROM pg_attribute
     WHERE attrelid=target AND attnum>0 AND NOT attisdropped)
    IS DISTINCT FROM ARRAY['owner','view_name','project','amount','body','refreshed_at']
 THEN RAISE EXCEPTION 'Unexpected cache layout'; END IF;
END $$;
WITH expired AS (
 DELETE FROM ONLY workspace.snapshot
 WHERE refreshed_at < transaction_timestamp() - interval '24 hours'
 RETURNING 1
)
SELECT 'expired cache entries ' || count(*) FROM expired;
COMMIT;
