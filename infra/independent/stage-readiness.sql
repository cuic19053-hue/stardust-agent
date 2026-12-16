-- Boot-time stage checks. No DDL, identities, file names, or business rows in output.
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='15s';
SET LOCAL lock_timeout='2s';
SET LOCAL search_path=pg_catalog;
WITH files AS (
    SELECT u.id,u.name,u.mime,u.size,u.received,u.complete,
           count(p.start_at) AS blocks,
           coalesce(bool_and(p.start_at%6291456=0 AND p.start_at<u.size
              AND octet_length(p.sealed)=least(6291456,u.size-p.start_at)+28),false) AS valid
      FROM file_store.uploads u LEFT JOIN file_store.parts p ON u.id=p.upload_id
     GROUP BY u.id
), holds AS (
    SELECT user_id,sum(reserved_micro_cny) AS amount
      FROM public.workbench_usage_events WHERE status='reserved' GROUP BY user_id
)
SELECT json_build_object(
    'isolated',current_database()='stardust_stage' AND current_setting('listen_addresses')=''
       AND NOT EXISTS(SELECT FROM pg_extension WHERE extname IN ('pg_net','pg_cron')),
    'baseline',(SELECT count(*)=34 AND bool_and(actual=expected AND actual_sha=expected_sha)
                FROM recovery.checks),
    'accounts',(SELECT count(*) FROM auth.users),
    'account_differences',(SELECT count(*) FROM auth.users a
        FULL JOIN src_auth.users s USING(id) WHERE a.id IS NULL OR s.id IS NULL),
    'writers',(SELECT count(*) FROM file_store.writers),
    'files',(SELECT count(*) FROM files),
    'blocks',(SELECT sum(blocks) FROM files),
    'file_issues',(SELECT count(*) FROM files f FULL JOIN src_storage.objects o USING(name)
        WHERE f.id IS NULL OR o.name IS NULL OR f.mime IS DISTINCT FROM o.mime
           OR f.size IS DISTINCT FROM o.size OR NOT f.complete OR f.received<>f.size
           OR NOT f.valid OR f.blocks<>(f.size+6291455)/6291456),
    'wallet_issues',(SELECT count(*) FROM auth.users a
        FULL JOIN public.workbench_credit_wallets w ON a.id=w.user_id
        FULL JOIN holds h ON w.user_id=h.user_id
        WHERE w.user_id IS NULL OR a.id IS NULL OR
            w.total_credited_micro_cny-w.total_spent_micro_cny-w.balance_micro_cny<>coalesce(h.amount,0)),
    'reserved',(SELECT count(*) FROM public.workbench_usage_events WHERE status='reserved')
);
COMMIT;
