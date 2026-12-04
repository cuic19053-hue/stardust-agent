-- Remember the request key of a second client that joined an active pilot job.
begin;
set local search_path = pg_catalog;

-- pg_get_functiondef includes the argument names/default, return type, SQL
-- body, invoker/volatility attributes and pinned search_path. CREATE OR
-- REPLACE keeps the wrapper OID, owner and site-specific EXECUTE grants.
do $guard$
begin
 if encode(sha256(convert_to(pg_get_functiondef(
     'public.material_jobs_api(text,jsonb,text)'::regprocedure),'UTF8')),'hex')
    <> 'c8bb1c5da729d6ed242dd99eb7a7f8ecd310db8c7218669bf11a46dc853bea78'
 or exists (
  select 1 from (values
   ('material_private.innovation_admission(jsonb,text,bigint)', 'd9231072b1a7e47c6d108d1bf556b3b53dd483462f89ac95c4b6be410f31f07b'),
   ('material_private.jobs_api(text,jsonb,text)', 'ccf37653ea06bc085344237bd242bfd7ad4405c4959ee9dedb43fa647e875fe5')
  ) baseline(signature, expected) left join pg_proc p on p.oid=to_regprocedure(baseline.signature)
  where encode(sha256(convert_to(p.prosrc,'UTF8')),'hex') is distinct from baseline.expected
     or p.prosecdef is distinct from true or p.proconfig is distinct from array['search_path=""']
 ) then raise exception 'material request recovery baseline mismatch'; end if;
end $guard$;

create table material_private.innovation_request_aliases (
 owner_id uuid not null,
 project_id text not null,
 request_key text not null check (length(request_key) between 1 and 120),
 job_id text not null references public.material_jobs(id) on delete cascade,
 primary key (owner_id, project_id, request_key)
);
create index innovation_request_aliases_job_idx on material_private.innovation_request_aliases(job_id);
alter table material_private.innovation_request_aliases enable row level security;
revoke all on material_private.innovation_request_aliases from public, anon, authenticated;

create function material_private.innovation_request_receipt(p_action text, p_args jsonb, p_secret text)
returns jsonb language plpgsql security definer set search_path='' as $$
declare
 uid uuid := (select auth.uid());
 pid text := p_args->>'project_id';
 req text := p_args->>'idempotency';
 snapshot jsonb := p_args->'payload';
 original_id text;
 receipt jsonb;
 job public.material_jobs%rowtype;
begin
 -- The helper is also callable directly. Respect revocation on every original
 -- entry point, including when returning a receipt without a fresh admission.
 perform material_private.require_innovation_execute(
   'public.material_jobs_api(text,jsonb,text)', 'material_private.jobs_api(text,jsonb,text)');
 if p_action = 'innovation_submit' then
  perform material_private.require_innovation_execute(
    'public.material_admit_innovation_job(jsonb,text,bigint)', 'material_private.innovation_admission(jsonb,text,bigint)');
  if uid is null or not (coalesce(material_private.submission_authorized(p_secret),false)
                         or material_private.java_submission_authorized(p_secret)) then
   raise exception 'submission not authorized' using errcode='42501';
  end if;
  if req is null or length(req) not between 1 and 120 then
   raise exception 'invalid request key' using errcode='22023';
  end if;
  -- Serialize lookup, admission and binding with the existing project lock.
  perform 1 from public.projects p where p.id=pid and p.owner_id=uid
    and material_private.is_innovation(p.state_json) for update;
  if not found or snapshot->>'owner_id' is distinct from uid::text or
     snapshot->'project'->>'id' is distinct from pid or
     not material_private.is_innovation(snapshot->'project'->'state') then
   raise exception 'outside innovation scope' using errcode='42501';
  end if;
  select j.id into original_id from public.material_jobs j
   where j.project_id=pid and j.owner_id=uid and j.idempotency=req;
 elsif p_action is distinct from 'find' then
  raise exception 'invalid recovery operation' using errcode='22023';
 end if;

 if original_id is null then
  select a.job_id into original_id from material_private.innovation_request_aliases a
   where a.owner_id=uid and a.project_id=pid and a.request_key=req;
 end if;
 if original_id is null then
  if p_action='find' then return null; end if;
  -- Delegate active-target selection, revision, funds and insertion to the
  -- original guarded dispatcher. Conflicts and insufficient funds have no ID.
  receipt := material_private.jobs_api('innovation_submit',p_args,p_secret);
  if receipt->>'id' is null then return receipt; end if;
 end if;

 select j.* into job from public.material_jobs j
 join public.projects p on p.id=j.project_id and p.owner_id=j.owner_id
 where j.id=coalesce(original_id,receipt->>'id') and j.owner_id=uid and j.project_id=pid
   and j.trusted_submission and j.payload->'project'->>'id'=pid
   and material_private.is_innovation(p.state_json)
   and material_private.is_innovation(j.payload->'project'->'state');
 if not found then
  if p_action='find' then return null; end if;
  raise exception 'invalid innovation receipt' using errcode='42501';
 end if;
 if original_id is null and job.idempotency<>req then
  insert into material_private.innovation_request_aliases(owner_id,project_id,request_key,job_id)
  values(uid,pid,req,job.id);
 end if;
 return material_private.public_job(job);
end $$;
revoke all on function material_private.innovation_request_receipt(text,jsonb,text) from public, anon, authenticated;
grant execute on function material_private.innovation_request_receipt(text,jsonb,text) to authenticated;

-- Plan the new helper call only on the pilot path. SQL CASE would check its
-- EXECUTE privilege even on legacy operations for a custom, non-pilot role.
create function material_private.route_job_request(p_action text,p_args jsonb,p_secret text)
returns jsonb language plpgsql security invoker set search_path='' as $$
declare receipt jsonb;
begin
 if not has_function_privilege(current_user,'public.material_jobs_api(text,jsonb,text)','execute') then
  raise exception 'material RPC permission denied' using errcode='42501';
 end if;
 if p_action='innovation_submit' then
  return material_private.innovation_request_receipt(p_action,p_args,p_secret);
 end if;
 receipt := material_private.jobs_api(p_action,p_args,p_secret);
 if p_action='find' and receipt is null and has_function_privilege(current_user,
       'material_private.innovation_request_receipt(text,jsonb,text)','execute') then
  return material_private.innovation_request_receipt('find',p_args,p_secret);
 end if;
 return receipt;
end $$;
-- This dispatcher runs entirely with caller privileges, including old private
-- RPC revokes. Custom callers with existing grants keep their legacy commands.
grant execute on function material_private.route_job_request(text,jsonb,text) to public;

create or replace function public.material_jobs_api(p_action text,p_args jsonb,p_secret text default null)
returns jsonb language sql security invoker set search_path='' as $$
 select material_private.route_job_request(p_action,p_args,p_secret)
$$;
commit;
