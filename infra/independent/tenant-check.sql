SET search_path=public,pg_catalog;
SELECT 'rls policies',count(*) FROM pg_policies WHERE schemaname IN ('public','storage');
BEGIN;
SET LOCAL statement_timeout='75s';
SET LOCAL jit=off;
DO $verify$
DECLARE u record; want bigint[]; seen bigint[]; count_users int:=0; failures int:=0;
BEGIN
 FOR u IN SELECT id FROM auth.users LOOP
  SELECT ARRAY[
   (SELECT count(*) FROM src_public.projects p WHERE p.owner_id=u.id),
   (SELECT count(*) FROM src_public.documents d JOIN src_public.projects p ON p.id=d.project_id WHERE p.owner_id=u.id),
   (SELECT count(*) FROM src_public.messages m JOIN src_public.projects p ON p.id=m.project_id WHERE p.owner_id=u.id),
   (SELECT count(*) FROM src_public.workbench_credit_wallets w WHERE w.user_id=u.id),
   (SELECT count(*) FROM src_public.workbench_credit_transactions t WHERE t.user_id=u.id),
   (SELECT count(*) FROM src_public.workbench_usage_events t WHERE t.user_id=u.id),
   (SELECT count(*) FROM src_public.user_model_configs c WHERE c.owner_id=u.id),
   (SELECT count(*) FROM src_storage.objects o WHERE split_part(o.name,'/',1)=u.id::text)
  ] INTO want;
  PERFORM set_config('request.jwt.claims',json_build_object('sub',u.id,'role','authenticated')::text,true);
  SET LOCAL ROLE authenticated;
  SELECT ARRAY[
    (SELECT count(*) FROM projects),
    (SELECT count(*) FROM documents),
    (SELECT count(*) FROM messages),
    (SELECT count(*) FROM workbench_credit_wallets),
    (SELECT count(*) FROM workbench_credit_transactions),
    (SELECT count(*) FROM workbench_usage_events),
    (SELECT count(*) FROM user_model_configs),
    (SELECT count(*) FROM storage.objects)
  ] INTO seen;
  IF seen IS DISTINCT FROM want OR EXISTS (SELECT FROM projects WHERE owner_id<>u.id)
      OR EXISTS (SELECT FROM documents d WHERE NOT EXISTS (SELECT FROM projects p WHERE p.id=d.project_id))
      OR EXISTS (SELECT FROM messages m WHERE NOT EXISTS (SELECT FROM projects p WHERE p.id=m.project_id))
      OR EXISTS (SELECT FROM workbench_credit_wallets WHERE user_id<>u.id)
      OR EXISTS (SELECT FROM workbench_credit_transactions WHERE user_id<>u.id)
      OR EXISTS (SELECT FROM workbench_usage_events WHERE user_id<>u.id)
      OR EXISTS (SELECT FROM user_model_configs WHERE owner_id<>u.id)
      OR EXISTS (SELECT FROM storage.objects WHERE split_part(name,'/',1)<>u.id::text) THEN
   failures:=failures+1;
  END IF;
  RESET ROLE;
  count_users:=count_users+1;
 END LOOP;
 IF failures<>0 OR count_users=0 OR count_users<>(SELECT count(*) FROM src_auth.users) THEN RAISE EXCEPTION 'Tenant check failed'; END IF;
 IF has_table_privilege('authenticated','public.workbench_credit_wallets','UPDATE')
    OR has_table_privilege('authenticated','public.workbench_card_redemptions','SELECT')
    OR has_table_privilege('anon','public.projects','SELECT')
    OR has_table_privilege('anon','public.workbench_credit_wallets','SELECT') THEN
   RAISE EXCEPTION 'Unexpected permissions';
 END IF;
 IF EXISTS (SELECT 1 FROM workbench_credit_wallets w LEFT JOIN
    (SELECT user_id,sum(reserved_micro_cny) held FROM workbench_usage_events
    WHERE status='reserved' GROUP BY user_id) h USING(user_id)
    WHERE total_credited_micro_cny-total_spent_micro_cny-balance_micro_cny<>coalesce(held,0))
    THEN RAISE EXCEPTION 'Balance mismatch'; END IF;
 IF EXISTS (SELECT FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
            JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname IN ('auth','public','storage') AND t.tgenabled='D')
    THEN RAISE EXCEPTION 'Inactive triggers'; END IF;
END $verify$;
SELECT 'tenants checked',count(*),'access scopes',8 FROM auth.users;
SELECT 'wallets balanced',count(*) FROM public.workbench_credit_wallets;
SELECT 'reserved, unchanged',count(*),count(distinct user_id) FROM public.workbench_usage_events WHERE status='reserved';
SELECT 'external extensions',count(*) FROM pg_extension WHERE extname IN ('pg_net','pg_cron');
ROLLBACK;
