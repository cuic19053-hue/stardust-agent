-- Keep historical RPC names, OIDs, ACLs and request aliases through a rolling upgrade.
begin;
set local search_path = pg_catalog;
do $guard$
begin
  if exists (
    select 1 from (values
      ('material_private.innovation_admission(jsonb,text,bigint)', 'd9231072b1a7e47c6d108d1bf556b3b53dd483462f89ac95c4b6be410f31f07b'),
      ('material_private.apply_job(jsonb,text)', '761d21e423e4f4a38e1ba2d6aad92d4bbbf240f7122cb34f02181413fa60a6db'),
      ('material_private.innovation_request_receipt(text,jsonb,text)', '670024586b75582e39ca5ab1e4da9b2faa85b1a06d4970962c7caf80f05a8f11'),
      ('material_private.route_job_request(text,jsonb,text)', 'f6d2a46e1505823847551c858ee6474f389a12757eb1e0f9bab79ce13a004ba7'),
      ('material_private.worker_rpc(text,text,jsonb)', '082e8bb958014d3e438adfd44fc996f7f505b5c4c46422cb67d1021ce525a8ca')
    ) baseline(signature, expected) left join pg_proc p on p.oid=to_regprocedure(baseline.signature)
    where encode(sha256(convert_to(p.prosrc,'UTF8')),'hex') is distinct from baseline.expected
       or p.prosecdef is distinct from (baseline.signature <> 'material_private.route_job_request(text,jsonb,text)') or p.proconfig is distinct from array['search_path=""']
  ) then raise exception 'registered material scope baseline mismatch'; end if;
end $guard$;

-- Only a missing key in a real state object denotes a legacy innovation project.
create function material_private.registered_material_skill(state jsonb) returns text
language sql immutable security invoker set search_path='' as $$
  select skill from (select case when jsonb_typeof(state)='object' then
    case when not (state ? 'skill_id') then 'innovation-research'
         when jsonb_typeof(state->'skill_id')='string' then
           lower(replace(btrim(state->>'skill_id'),'_','-')) end end as skill
  ) s where skill in (
    'national-project-eval', 'motivation-scholarship', 'university-scholarship',
    'enterprise-scholarship', 'single-scholarship', 'grant-application', 'outstanding-student',
    'outstanding-graduate', 'outstanding-cadre', 'civilized-student', 'class-collective',
    'youth-league-application', 'innovation-research', 'entrepreneurship-training',
    'entrepreneurship-practice', 'university-research', 'college-research', 'challenge-cup',
    'internet-plus', 'social-survey', 'volunteer-teaching', 'policy-lecture', 'tech-service',
    'western-plan', 'graduate-recommendation', 'selected-graduate', 'major-transfer',
    'military-enlistment', 'csc-scholarship', 'exchange-program', 'internet-plus-red-tour',
    'outstanding-thesis', 'national-scholarship', 'summary-report', 'youth-league-conversion'
  )
$$;
revoke all on function material_private.registered_material_skill(jsonb) from public, anon, authenticated;

create function material_private.matches_material_snapshot(state jsonb, pid text, owner uuid, snapshot jsonb)
returns boolean language sql immutable security invoker set search_path='' as $$
  select coalesce(
    snapshot->'project'->>'id'=pid
    and (not (snapshot ? 'owner_id') or snapshot->>'owner_id'=owner::text)
    and (not (snapshot->'project' ? 'owner_id') or snapshot->'project'->>'owner_id'=owner::text)
    and material_private.registered_material_skill(state)
        = material_private.registered_material_skill(snapshot->'project'->'state'), false)
$$;
revoke all on function material_private.matches_material_snapshot(jsonb,text,uuid,jsonb) from public, anon, authenticated;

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
    'material_private.innovation_admission(jsonb,text,bigint)', 'material_private.jobs_api(text,jsonb,text)');
  select * into p from public.projects where id=p_args->>'project_id' and owner_id=uid for update;
  if not found then raise exception 'project not owned' using errcode='42501'; end if;
  -- Scope before replay: an old receipt must not bypass the locked project's skill check.
  if snap->>'owner_id' is distinct from uid::text or
     not material_private.matches_material_snapshot(p.state_json,p.id,uid,snap) then
    raise exception 'outside registered material scope' using errcode='42501';
  end if;
  select * into j from public.material_jobs as job where job.project_id=p.id and job.owner_id=uid and
    (job.idempotency=p_args->>'idempotency' or
     (job.kind=p_args->>'kind' and job.target=target_id and job.status in ('pending','running')))
    order by job.created_at limit 1;
  if found then
    if not j.trusted_submission or not material_private.matches_material_snapshot(p.state_json,p.id,uid,j.payload) then
      raise exception 'outside registered material scope' using errcode='42501';
    end if;
    return material_private.public_job(j);
  end if;

  if p.material_revision is distinct from (snap->>'base_revision')::bigint then
    return jsonb_build_object('conflict',true);
  end if;
  if p_required is null or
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

create or replace function material_private.innovation_request_receipt(p_action text, p_args jsonb, p_secret text)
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
    and material_private.matches_material_snapshot(p.state_json,pid,uid,snapshot) for update;
  if not found or snapshot->>'owner_id' is distinct from uid::text then
   raise exception 'outside registered material scope' using errcode='42501';
  end if;
  select j.id into original_id from public.material_jobs j
   where j.project_id=pid and j.owner_id=uid and j.idempotency=req;
 elsif p_action='registered_find' then
  -- The Java fast path can replay a stale input, but only a trusted receipt for the same track.
  perform material_private.require_innovation_execute(
    'public.material_admit_innovation_job(jsonb,text,bigint)', 'material_private.innovation_admission(jsonb,text,bigint)');
  perform 1 from public.projects p where p.id=pid and p.owner_id=uid
    and material_private.registered_material_skill(p.state_json)=p_args->>'skill_id' for update;
  if not found then raise exception 'outside registered material scope' using errcode='42501'; end if;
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
  if p_action in ('find','registered_find') then return null; end if;
  -- Delegate active-target selection, revision, funds and insertion to the
  -- original guarded dispatcher. Conflicts and insufficient funds have no ID.
  receipt := material_private.jobs_api('innovation_submit',p_args,p_secret);
  if receipt->>'id' is null then return receipt; end if;
 end if;

 select j.* into job from public.material_jobs j
 join public.projects p on p.id=j.project_id and p.owner_id=j.owner_id
 where j.id=coalesce(original_id,receipt->>'id') and j.owner_id=uid and j.project_id=pid
   and j.trusted_submission and material_private.matches_material_snapshot(p.state_json,pid,uid,j.payload);
 if not found then
  if p_action='find' then return null; end if;
  raise exception 'invalid material receipt' using errcode='42501';
 end if;
 if original_id is null and job.idempotency<>req then
  insert into material_private.innovation_request_aliases(owner_id,project_id,request_key,job_id)
  values(uid,pid,req,job.id);
 end if;
 return material_private.public_job(job);
end $$;

create or replace function material_private.route_job_request(p_action text,p_args jsonb,p_secret text)
returns jsonb language plpgsql security invoker set search_path='' as $$
declare receipt jsonb;
begin
 if not has_function_privilege(current_user,'public.material_jobs_api(text,jsonb,text)','execute') then
  raise exception 'material RPC permission denied' using errcode='42501';
 end if;
 if p_action='find' and p_args ? 'skill_id' then
  return material_private.innovation_request_receipt('registered_find',p_args,p_secret);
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
    not material_private.matches_material_snapshot(p.state_json,p.id,p.owner_id,j.payload)
    or (p_args->'fields' ? 'state' and material_private.registered_material_skill(p_args->'fields'->'state')
        is distinct from material_private.registered_material_skill(p.state_json))) then
  raise exception 'outside registered material scope' using errcode='42501';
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

create or replace function material_private.worker_rpc(p_secret text,p_action text,p_args jsonb) returns jsonb
language plpgsql security definer set search_path='' as $$
declare j public.material_jobs%rowtype; request_id text; model text; r jsonb;
begin
 if not exists(select 1 from material_private.worker_capability
   where secret_hash=sha256(convert_to(p_secret,'UTF8'))) then
  raise exception 'worker capability rejected' using errcode='42501'; end if;
 if p_action='claim' then
  update public.material_jobs set status=case when coalesce((payload->>'paid')::boolean,false) then 'needs_review' else 'pending' end,
    error=case when coalesce((payload->>'paid')::boolean,false) then '租约中断，禁止盲目重复调用，请核对结果与费用' else '' end,
    payload=case when coalesce((payload->>'paid')::boolean,false) then payload-'config_ciphertext' else payload end,
    updated_at=now() where status='running' and trusted_submission and lease_until<now();
  -- Filter during selection, before issuing a lease. Old trusted jobs need no runtime tag.
  select job.* into j from public.material_jobs job
    join public.projects p on p.id=job.project_id and p.owner_id=job.owner_id
    where job.status='pending' and job.trusted_submission
      and material_private.matches_material_snapshot(p.state_json,p.id,p.owner_id,job.payload)
    order by job.created_at,job.id for update of job skip locked limit 1;
  if not found then return null; end if;
  update public.material_jobs set status='running',lease=replace(gen_random_uuid()::text,'-',''),
    lease_until=now()+interval '120 seconds',updated_at=now() where id=j.id returning * into j;
  return to_jsonb(j);
 end if;
 select * into j from public.material_jobs where id=p_args->>'id' for update;
 if not found or not j.trusted_submission or j.status<>'running' or j.lease is distinct from p_args->>'lease' or j.lease_until<now() then
  raise exception 'lease expired or job cancelled' using errcode='42501'; end if;
 if p_action='heartbeat' or p_action='checkpoint' then
  update public.material_jobs set lease_until=now()+interval '120 seconds',
    step=case when p_action='checkpoint' then left(p_args->>'step',100) else step end,
    result=result||coalesce(p_args->'partial','{}'::jsonb),updated_at=now() where id=j.id;
  return jsonb_build_object('ok',true);
 elsif p_action='finish' then
  if p_args->>'status' not in ('completed','failed','needs_review') then raise exception 'invalid status'; end if;
  update public.material_jobs set status=p_args->>'status',result=result||coalesce(p_args->'result','{}'),
   error=left(coalesce(p_args->>'error',''),400),payload=payload-'config_ciphertext',updated_at=now() where id=j.id;
  return jsonb_build_object('ok',true);
 elsif p_action in ('reserve','settle','refund') then
  -- Restore identity only within this guarded transaction, never mint a JWT.
  perform set_config('request.jwt.claim.sub',j.owner_id::text,true);
  perform set_config('request.jwt.claims',jsonb_build_object('sub',j.owner_id::text,'role','authenticated')::text,true);
  request_id:=p_args->>'request_id';
  if p_action='reserve' then
   model:=p_args->>'model';
   if j.kind not in ('section','figure','outline','plan') or not coalesce((j.payload->>'platform')::boolean,false)
     or model not in ('deepseek-v4-flash','gpt-image-2')
     or (j.kind in ('section','outline','plan') and model<>'deepseek-v4-flash')
     or (j.kind='figure' and model<>'gpt-image-2')
     or jsonb_array_length(j.calls)>=(case when j.kind='section' then 6 else 1 end) then raise exception 'call budget exceeded'; end if;
   r:=public.workbench_reserve_usage(j.owner_id,request_id,model,
     case when model='gpt-image-2' then 2000000 else 200000 end,(p_args->>'api_key_id')::bigint);
   update public.material_jobs set calls=calls||jsonb_build_array(request_id) where id=j.id;
   return r;
  end if;
  if not j.calls ? request_id then raise exception 'request not owned by job' using errcode='42501'; end if;
  if p_action='settle' then return public.workbench_settle_usage(request_id,(p_args->>'amount')::bigint,p_args->>'provider_id'); end if;
  return public.workbench_refund_usage(request_id,left(p_args->>'reason',120));
 end if;
 raise exception 'invalid worker action';
end $$;

commit;
