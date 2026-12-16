-- Report only capability categories. Never read account rows or require schema USAGE to diagnose denial.
WITH namespace AS (
  SELECT n.oid FROM pg_catalog.pg_namespace n WHERE n.nspname='auth'
), required(name) AS (
  VALUES ('users'::name),('identities'::name)
), tables AS (
  SELECT c.oid FROM required r JOIN pg_catalog.pg_class c ON c.relname=r.name
    JOIN namespace n ON n.oid=c.relnamespace
    WHERE c.relkind IN ('r','p')
)
SELECT CASE
  WHEN current_setting('transaction_read_only') <> 'on' THEN 'writable-transaction'
  WHEN NOT EXISTS (SELECT FROM namespace) THEN 'missing-auth-schema'
  WHEN NOT EXISTS (SELECT FROM namespace WHERE pg_catalog.has_schema_privilege(current_user,oid,'USAGE')) THEN 'no-auth-schema-usage'
  WHEN (SELECT count(*) FROM tables)<>2 THEN 'missing-identity-tables'
  WHEN EXISTS (SELECT FROM tables WHERE NOT pg_catalog.has_table_privilege(current_user,oid,'SELECT')) THEN 'no-identity-select'
  WHEN EXISTS (SELECT FROM tables WHERE pg_catalog.row_security_active(oid)) THEN 'filtered-identity-tables'
  WHEN EXISTS (SELECT FROM tables WHERE pg_catalog.has_any_column_privilege(current_user,oid,'INSERT,UPDATE')
    OR pg_catalog.has_table_privilege(current_user,oid,'DELETE,TRUNCATE,TRIGGER,REFERENCES')) THEN 'unexpected-write-access'
  ELSE 'identity-read-ready' END;
