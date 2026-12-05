-- One read-only result for the official SQL Editor. Hashes are of function
-- source only. No job fields, capability values or migration statements leave the DB.
with baseline(signature,expected) as (values
    ('material_private.jobs_api(text,jsonb,text)', 'c245e8a750179f26c81bff6a5f985bbf13a6000dacbfff2b37bdd439c21a1310'),
    ('material_private.apply_job(jsonb,text)', '74864c0f8949b1db56d719d67653f6aba9840ad544901d890b4557564c83403f'),
    ('material_private.innovation_admission(jsonb,text,bigint)', '4919a22c9bcf7d004e246937bc38cb816ecd45a8e393510b6e253907750b611e'),
    ('material_private.submission_authorized(text)', 'd5cff4302dceb8dd48ea820f4a1c84bc924a572d93f7f4d1aec3e3effd4cd1c9')
), functions as (
 select b.signature, jsonb_build_object(
   'present',p.oid is not null,'body_matches',encode(sha256(convert_to(p.prosrc,'UTF8')),'hex')=b.expected,
   'definer',p.prosecdef,'pinned_path',p.proconfig=array['search_path=""'],
   'authenticated_execute',has_function_privilege('authenticated',p.oid,'execute'),
   'anon_execute',has_function_privilege('anon',p.oid,'execute')) as metadata
 from baseline b left join pg_catalog.pg_proc p on p.oid=to_regprocedure(b.signature)
)
select jsonb_build_object(
 'observed_utc',timezone('UTC',statement_timestamp()), 'sql_role',current_user,
 'functions',(select jsonb_object_agg(signature,metadata) from functions),
 'latest_version',(select max(version) from supabase_migrations.schema_migrations),
 'versions',(select coalesce(jsonb_agg(version order by version),'[]'::jsonb)
             from supabase_migrations.schema_migrations
             where version in ('20261204141022','20261205023000','20261205023100','20261205023200')),
 'history_columns',(select jsonb_object_agg(column_name,udt_name) from information_schema.columns
                    where table_schema='supabase_migrations' and table_name='schema_migrations'
                      and column_name in ('version','name','statements')),
 'can_register',has_table_privilege(current_user,'supabase_migrations.schema_migrations','insert'),
 'java_table_present',to_regclass('material_private.java_submission_capability') is not null,
 'java_apply_present',to_regprocedure('public.material_apply_innovation_job(jsonb,text)') is not null,
 'admit_present',to_regprocedure('public.material_admit_innovation_job(jsonb,text,bigint)') is not null,
 'reserve_once_present',to_regprocedure('public.material_worker_reserve_once(text,jsonb)') is not null,
 'material_jobs',(select jsonb_build_object('pending',count(*) filter(where status='pending'),
      'running',count(*) filter(where status='running'),'rls_filtered',row_security_active('public.material_jobs'))
   from public.material_jobs)
) as preflight;
