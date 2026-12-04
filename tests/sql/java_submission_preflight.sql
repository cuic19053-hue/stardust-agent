-- Read-only catalog checks. No function source, capability hash or business row is returned.
begin read only;
select v.signature, p.oid is not null as present,
       encode(sha256(convert_to(p.prosrc,'UTF8')),'hex') = v.expected as body_matches_review,
       p.prosecdef as security_definer, p.proconfig @> array['search_path=""'] as pinned_path,
       has_function_privilege('authenticated',p.oid,'execute') as authenticated_execute,
       has_function_privilege('anon',p.oid,'execute') as anon_execute
from (values
    ('material_private.jobs_api(text,jsonb,text)', 'c245e8a750179f26c81bff6a5f985bbf13a6000dacbfff2b37bdd439c21a1310'),
    ('material_private.apply_job(jsonb,text)', '74864c0f8949b1db56d719d67653f6aba9840ad544901d890b4557564c83403f'),
    ('material_private.innovation_admission(jsonb,text,bigint)', '4919a22c9bcf7d004e246937bc38cb816ecd45a8e393510b6e253907750b611e'),
    ('material_private.submission_authorized(text)', 'd5cff4302dceb8dd48ea820f4a1c84bc924a572d93f7f4d1aec3e3effd4cd1c9')
) v(signature,expected) left join pg_catalog.pg_proc p on p.oid=to_regprocedure(v.signature)
order by v.signature;

select version, count(*) as registered from supabase_migrations.schema_migrations
where version in ('20261204141022','20261205023000','20261205023100') group by version order by version;

select column_name, udt_name from information_schema.columns
where table_schema='supabase_migrations' and table_name='schema_migrations'
  and column_name in ('version','name','statements') order by ordinal_position;
select to_regclass('material_private.java_submission_capability') is not null as java_table_present,
       to_regprocedure('public.material_apply_innovation_job(jsonb,text)') is not null as java_apply_present;
commit;
