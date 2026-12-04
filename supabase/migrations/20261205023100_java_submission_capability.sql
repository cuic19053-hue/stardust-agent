-- The singleton is provisioned separately with a SHA-256 digest. Empty denies Java.
begin;
-- Pin the exact reviewed PL/pgSQL/SQL sources. A patched live all-skills gate
-- or a different revision-history implementation requires a separate review.
do $guard$
begin
 if exists (
  select 1 from (values
    ('material_private.jobs_api(text,jsonb,text)', 'c245e8a750179f26c81bff6a5f985bbf13a6000dacbfff2b37bdd439c21a1310'),
    ('material_private.apply_job(jsonb,text)', '74864c0f8949b1db56d719d67653f6aba9840ad544901d890b4557564c83403f'),
    ('material_private.innovation_admission(jsonb,text,bigint)', '4919a22c9bcf7d004e246937bc38cb816ecd45a8e393510b6e253907750b611e'),
    ('material_private.submission_authorized(text)', 'd5cff4302dceb8dd48ea820f4a1c84bc924a572d93f7f4d1aec3e3effd4cd1c9')
  ) v(signature, expected) left join pg_catalog.pg_proc p on p.oid=to_regprocedure(v.signature)
  where encode(sha256(convert_to(p.prosrc,'UTF8')),'hex') is distinct from v.expected
     or p.prosecdef is distinct from true or p.proconfig is distinct from array['search_path=""']
 ) then raise exception 'protected material function baseline mismatch'; end if;
end $guard$;

create table material_private.java_submission_capability (
 singleton boolean primary key default true check (singleton),
 secret_hash bytea not null check (octet_length(secret_hash) = 32)
);
alter table material_private.java_submission_capability enable row level security;
revoke all on material_private.java_submission_capability from public, anon, authenticated;

create function material_private.java_submission_authorized(p_secret text) returns boolean
language sql stable security invoker set search_path='' as $$
 select (select auth.uid()) is not null and coalesce(length(p_secret) >= 32, false)
   and exists (select 1 from material_private.java_submission_capability
               where secret_hash = sha256(convert_to(p_secret,'UTF8')))
$$;
revoke all on function material_private.java_submission_authorized(text) from public, anon, authenticated;

-- Missing skill_id is the existing innovation default for legacy projects.
create function material_private.is_innovation(p_state jsonb) returns boolean
language sql immutable security invoker set search_path='' as $$
 select lower(replace(btrim(coalesce(p_state->>'skill_id','innovation-research')),'_','-')) = 'innovation-research'
$$;
revoke all on function material_private.is_innovation(jsonb) from public, anon, authenticated;

-- Replace function bodies in place to preserve their OIDs and existing grants.

-- Inside a SECURITY DEFINER the current_user is the function owner. PostgREST
-- has already switched SQL role; keep that role's RPC revokes effective even
-- if the same scoped command is reached via the legacy dispatcher.
create function material_private.require_innovation_execute(variadic routines regprocedure[]) returns void
language plpgsql security invoker set search_path='' as $$
declare
 caller name := coalesce(nullif(current_setting('role'),'none'),session_user);
 routine regprocedure;
begin
 foreach routine in array routines loop
  if not has_function_privilege(caller,routine,'execute') then
   raise exception 'innovation RPC permission denied' using errcode='42501';
  end if;
 end loop;
end $$;
revoke all on function material_private.require_innovation_execute(regprocedure[]) from public, anon, authenticated;

create or replace function material_private.innovation_admission(p_args jsonb, p_secret text, p_required bigint)
returns jsonb language plpgsql security definer set search_path='' as $$
declare
  uid uuid := (select auth.uid());
  p public.projects%rowtype;
  j public.material_jobs%rowtype;
  snap jsonb := p_args->'payload';
  kind text := p_args->>'kind';
  target_id text := p_args->>'target';
  item jsonb;
  available bigint;
begin
  if uid is null or not (coalesce(material_private.submission_authorized(p_secret),false)
                         or material_private.java_submission_authorized(p_secret)) then
    raise exception 'submission not authorized' using errcode='42501';
  end if;
  perform material_private.require_innovation_execute(
    'public.material_admit_innovation_job(jsonb,text,bigint)', 'public.material_jobs_api(text,jsonb,text)',
    'material_private.innovation_admission(jsonb,text,bigint)');
  select * into p from public.projects where id=p_args->>'project_id' and owner_id=uid for update;
  if not found then raise exception 'project not owned' using errcode='42501'; end if;
  -- Scope before replay: an old receipt must not bypass the locked project's skill check.
  if not material_private.is_innovation(p.state_json) or
     not material_private.is_innovation(snap->'project'->'state') then
    raise exception 'outside innovation scope' using errcode='42501';
  end if;
  select * into j from public.material_jobs as job where job.project_id=p.id and job.owner_id=uid and
    (job.idempotency=p_args->>'idempotency' or
     (job.kind=p_args->>'kind' and job.target=target_id and job.status in ('pending','running')))
    order by job.created_at limit 1;
  if found then
    if not material_private.is_innovation(j.payload->'project'->'state') then
      raise exception 'outside innovation scope' using errcode='42501';
    end if;
    return material_private.public_job(j);
  end if;

  if p.material_revision is distinct from (snap->>'base_revision')::bigint then
    return jsonb_build_object('conflict',true);
  end if;
  if snap->>'owner_id' is distinct from uid::text or
     snap->'project'->>'id' is distinct from p.id or p_required is null or
     p_required not in (0,200000,2000000) then
    raise exception 'invalid admission scope' using errcode='22023';
  end if;
  if kind in ('section','plan') then
    select value into item from jsonb_array_elements(p.outline_json) where value->>'id'=target_id limit 1;
    if item is null or (p.state_json->'outline_confirmed') is distinct from 'true'::jsonb then
      raise exception 'outline target not confirmed' using errcode='22023';
    end if;
  elsif kind='figure' then
    select value into item from jsonb_array_elements(p.state_json->'_material_plans') where value->>'id'=target_id limit 1;
    if item is null or item->'confirmed' is distinct from 'true'::jsonb or
       coalesce(item->>'renderer','svg') is distinct from snap->'spec'->>'renderer' then
      raise exception 'figure not confirmed' using errcode='22023';
    end if;
  end if;
  if p_required > 0 then
    if (snap->'platform') is distinct from 'true'::jsonb or
       (p_required=200000 and kind not in ('section','plan','outline')) or
       (p_required=2000000 and (kind<>'figure' or item->>'renderer' is distinct from 'gpt')) then
      raise exception 'invalid admission amount' using errcode='22023';
    end if;
    select balance_micro_cny into available from public.workbench_credit_wallets where user_id=uid;
    if coalesce(available,0)<p_required then return jsonb_build_object('insufficient_credits',true); end if;
  end if;
  return null;
end $$;

create or replace function material_private.jobs_api(p_action text,p_args jsonb,p_secret text) returns jsonb
language plpgsql security definer set search_path='' as $$
declare j public.material_jobs%rowtype; uid uuid:=(select auth.uid());
 admission jsonb;
 page_offset integer; page_limit integer; path_prefix text;
begin
 if uid is null then raise exception 'authentication required' using errcode='42501'; end if;
 if not exists(select 1 from public.projects where id=p_args->>'project_id' and owner_id=uid) then
  raise exception 'project not owned' using errcode='42501'; end if;
 -- The scoped command always performs admission, even when called directly.
 -- All insertion, sanitization and legacy commands below retain their original gates.
 if p_action='innovation_submit' then
  admission := material_private.innovation_admission(p_args,p_secret,(p_args->>'required_micro_cny')::bigint);
  if admission is not null then return admission; end if;
  p_action := 'submit';
 elsif p_action in ('submit','raw','applied','cleanup_paths') and
    not coalesce(material_private.submission_authorized(p_secret),false) then
  raise exception 'submission capability rejected' using errcode='42501';
 end if;
 if p_action='has_jobs' then
  return to_jsonb(exists(select 1 from public.material_jobs where project_id=p_args->>'project_id' and owner_id=uid));
 elsif p_action='cleanup_paths' then
  page_offset:=coalesce((p_args->>'offset')::integer,0);
  page_limit:=coalesce((p_args->>'limit')::integer,500);
  if page_offset<0 or page_offset>1000000 or page_limit<1 or page_limit>500 then
   raise exception 'invalid page';
  end if;
  path_prefix:=uid::text||'/'||(p_args->>'project_id')||'/_material/';
  return coalesce((select jsonb_agg(jsonb_build_object(
   'output_path',case when left(x.payload->>'output_path',length(path_prefix))=path_prefix
    and substring(x.payload->>'output_path' from length(path_prefix)+1) ~ '^[a-f0-9]{32}[.]zip$'
    then x.payload->>'output_path' else null end,
   'image_path',case when left(x.payload->>'image_path',length(path_prefix))=path_prefix
    and substring(x.payload->>'image_path' from length(path_prefix)+1) ~ '^[a-f0-9]{32}-image[.]png$'
    then x.payload->>'image_path' else null end) order by x.created_at,x.id)
   from (select * from public.material_jobs where project_id=p_args->>'project_id' and owner_id=uid
     order by created_at,id offset page_offset limit page_limit) x),'[]'::jsonb);
 elsif p_action='submit' then
  if length(p_args->>'idempotency') not between 1 and 120 or length((p_args->'payload')::text)>8000000 then
   raise exception 'invalid job'; end if;
  if not exists(select 1 from public.projects where id=p_args->>'project_id'
   and lower(replace(btrim(coalesce(state_json->>'skill_id','innovation-research')), '_', '-')) = any(array[
    'national-project-eval','motivation-scholarship','university-scholarship','enterprise-scholarship',
    'single-scholarship','grant-application','outstanding-student','outstanding-graduate',
    'outstanding-cadre','civilized-student','class-collective','youth-league-application',
    'innovation-research','entrepreneurship-training','entrepreneurship-practice','university-research',
    'college-research','challenge-cup','internet-plus','social-survey','volunteer-teaching',
    'policy-lecture','tech-service','western-plan','graduate-recommendation','selected-graduate',
    'major-transfer','military-enlistment','csc-scholarship','exchange-program','internet-plus-red-tour',
    'outstanding-thesis','national-scholarship','summary-report','youth-league-conversion'
   ]::text[])) then raise exception 'unsupported type'; end if;
  perform 1 from public.projects where id=p_args->>'project_id' and owner_id=uid for update;
  select * into j from public.material_jobs where project_id=p_args->>'project_id' and owner_id=uid and
   (idempotency=p_args->>'idempotency' or (kind=p_args->>'kind' and target=p_args->>'target' and status in ('pending','running')))
   order by created_at limit 1;
  if not found then
   if (select material_revision from public.projects where id=p_args->>'project_id') <>
     (p_args->'payload'->>'base_revision')::bigint then return jsonb_build_object('conflict',true); end if;
   insert into public.material_jobs(id,project_id,owner_id,kind,target,idempotency,payload,trusted_submission)
   values(p_args->>'id',p_args->>'project_id',uid,p_args->>'kind',p_args->>'target',p_args->>'idempotency',p_args->'payload',true) returning * into j;
  end if;
 elsif p_action='list' then
  return coalesce((select jsonb_agg(x.item order by x.created_at desc,x.id desc) from (
   select material_private.public_job(jobrow) as item,jobrow.created_at,jobrow.id from public.material_jobs jobrow
    where jobrow.project_id=p_args->>'project_id' and jobrow.owner_id=uid order by jobrow.created_at desc,jobrow.id desc limit 30) x),'[]'::jsonb);
 elsif p_action='find' then
  select * into j from public.material_jobs where project_id=p_args->>'project_id' and owner_id=uid
   and idempotency=p_args->>'idempotency' limit 1;
  if not found then return null; end if;
 else
  select * into j from public.material_jobs where id=p_args->>'id' and project_id=p_args->>'project_id' and owner_id=uid for update;
  if not found then return null; end if;
  if p_action in ('raw','applied') and not j.trusted_submission then
   raise exception 'historical job requires review' using errcode='42501'; end if;
  if p_action='raw' then return to_jsonb(j)-'trusted_submission'; end if;
  if p_action='cancel' and j.status in ('pending','running') then
   update public.material_jobs set status='cancelled',payload=payload-'config_ciphertext',updated_at=now(),
    error='已取消后续执行，已发生的调用费用仍按原规则核对' where id=j.id returning * into j;
  elsif p_action='applied' and j.status='completed' then
   update public.material_jobs set result=p_args->'result',updated_at=now() where id=j.id returning * into j;
  elsif p_action<>'get' then raise exception 'invalid action'; end if;
 end if;
 return material_private.public_job(j);
end $$;

create or replace function material_private.apply_job(p_args jsonb,p_secret text) returns jsonb
language plpgsql security definer set search_path='' as $$
declare p public.projects%rowtype; j public.material_jobs%rowtype; conflict boolean; fields jsonb; r jsonb;
begin
 if (select auth.uid()) is null then raise exception 'authentication required' using errcode='42501'; end if;
 if p_args->'_innovation_apply' = 'true'::jsonb then
  perform material_private.require_innovation_execute(
    'public.material_apply_innovation_job(jsonb,text)', 'public.material_apply(jsonb,text)');
  if not (coalesce(material_private.submission_authorized(p_secret),false)
          or material_private.java_submission_authorized(p_secret)) then
   raise exception 'submission capability rejected' using errcode='42501';
  end if;
 elsif not coalesce(material_private.submission_authorized(p_secret),false) then
  raise exception 'submission capability rejected' using errcode='42501'; end if;
 select * into p from public.projects where id=p_args->>'project_id' and owner_id=(select auth.uid()) for update;
 if not found then raise exception 'project not owned' using errcode='42501'; end if;
 select * into j from public.material_jobs where id=p_args->>'id' and project_id=p.id and owner_id=(select auth.uid()) for update;
 if not found or j.status<>'completed' or not j.trusted_submission then raise exception 'job not applicable'; end if;
 if p_args->'_innovation_apply' = 'true'::jsonb and (
    not material_private.is_innovation(p.state_json)
    or j.payload->'project'->>'id' is distinct from p.id
    or not material_private.is_innovation(j.payload->'project'->'state')) then
  raise exception 'outside innovation scope' using errcode='42501';
 end if;
 if coalesce((j.result->>'applied')::boolean,false) then return j.result; end if;
 conflict:=p.material_revision<>(j.payload->>'base_revision')::bigint;
 r:=j.result; fields:=p_args->'fields';
 if conflict then
  r:=r||jsonb_build_object('conflict_status','user_edit_preserved','notice','输入已变化，结果保留为备选，未覆盖当前项目');
 elsif fields<>'{}'::jsonb then
  update public.projects set state_json=coalesce(fields->'state',state_json),
   outline_json=coalesce(fields->'outline',outline_json),
   sections_json=coalesce(fields->'sections',sections_json),diagrams_json=coalesce(fields->'diagrams',diagrams_json),
   updated_at=now() where id=p.id;
 end if;
 if j.kind='section' then
  insert into public.material_revisions(project_id,section_id,content,source,review_card,job_id)
  values(p.id,j.target,r->>'content',case when conflict then 'ai_generated_alternative' else 'ai_generated' end,r->'review_card',j.id)
  on conflict(job_id) do nothing;
 end if;
 r:=r||jsonb_build_object('applied',true);
 update public.material_jobs set result=r,updated_at=now() where id=j.id;
 return r;
end $$;

-- Both invoker wrappers go through the existing user-role RPC permissions.
-- The internal scope marker selects the same restricted path for direct SQL callers.
create or replace function public.material_admit_innovation_job(p_args jsonb,p_secret text,p_required bigint)
returns jsonb language sql security invoker set search_path=''
return public.material_jobs_api('innovation_submit',
  p_args || jsonb_build_object('required_micro_cny',p_required), p_secret);

create function public.material_apply_innovation_job(p_args jsonb,p_secret text)
returns jsonb language sql security invoker set search_path=''
return public.material_apply(p_args || jsonb_build_object('_innovation_apply',true),p_secret);
revoke all on function public.material_apply_innovation_job(jsonb,text) from public, anon;
grant execute on function public.material_apply_innovation_job(jsonb,text) to authenticated;
commit;
