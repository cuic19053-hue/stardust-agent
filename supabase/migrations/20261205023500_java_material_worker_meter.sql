-- Provisioning the existing JVM digest activates Java-only material metering.
-- Keep existing queue/ledger ACLs and in-flight request IDs across the upgrade.
begin;
set local search_path=pg_catalog;

do $migration$
declare
  routine regprocedure;
  definition text;
  marker text;
begin
  routine := 'material_private.worker_rpc(text,text,jsonb)'::regprocedure;
  select pg_get_functiondef(oid) into strict definition from pg_proc
    where oid=routine and prosecdef and proconfig=array['search_path=""']
      and encode(sha256(convert_to(prosrc,'UTF8')),'hex')='f046b007a3591d8c20e99096c0599d876c5b98cdcfd3b21de5a7a9ffdde135c8';
  marker := 'elsif p_action in (''reserve'',''settle'',''refund'') then';
  execute replace(definition,marker,marker || $gate$
    if exists(select from material_private.java_submission_capability)
       or j.payload->>'business_runtime'='spring-boot' then
      raise exception 'Java material meter required' using errcode='42501';
    end if;$gate$);

  -- The old provider relay keeps its review and interactive paths. A material
  -- switch in Java mode uses the job-bound meter below, with the key on the hold.
  routine := 'public.workbench_switch_to_direct(text,uuid,text,bigint,text,text,text)'::regprocedure;
  select pg_get_functiondef(oid) into strict definition from pg_proc
    where oid=routine and prosecdef and proconfig=array['search_path=""']
      and encode(sha256(convert_to(prosrc,'UTF8')),'hex')='0be861aeb76b28cd36cf531d109ff22f5cfc0df955fa872a4c6ff996de8c7cd9';
  marker := 'if p_kind=''material'' then';
  execute replace(definition,marker,marker || $gate$
    if exists(select from material_private.java_submission_capability)
       or exists(select from public.material_jobs where id=p_job and payload->>'business_runtime'='spring-boot') then
      raise exception 'Java material meter required' using errcode='42501';
    end if;$gate$);
end $migration$;

create function material_private.java_worker_meter(p_worker text,p_java text,p_action text,p_args jsonb)
returns jsonb language plpgsql security definer set search_path='' as $$
declare
  j public.material_jobs%rowtype;
  req text := p_args->>'request_id';
  model text := p_args->>'model';
  key_id bigint;
  receipt jsonb;
begin
  perform material_private.require_innovation_execute(
    'public.material_java_worker_meter(text,text,text,jsonb)',
    'public.material_worker_rpc(text,text,jsonb)', 'material_private.worker_rpc(text,text,jsonb)');
  if p_java is not distinct from p_worker or length(p_java)<32
     or not exists(select from material_private.java_submission_capability
                   where secret_hash=sha256(convert_to(p_java,'UTF8')))
     or not exists(select from material_private.worker_capability
                   where secret_hash=sha256(convert_to(p_worker,'UTF8'))) then
    raise exception 'material meter capability rejected' using errcode='42501';
  end if;
  if p_action is null or p_action not in ('reserve','settle','refund','switch')
     or req is null or req !~ '^(o2x1_|o90v1_|m12_)?[a-f0-9]{32}$' then
    raise exception 'invalid material meter command' using errcode='22023';
  end if;

  select * into j from public.material_jobs where id=p_args->>'id' and trusted_submission
    and status='running' and lease=p_args->>'lease' and lease_until>=clock_timestamp() for update;
  if not found then raise exception 'inactive material lease' using errcode='42501'; end if;
  -- Derive identity from the locked job, including for old pending reservations.
  perform set_config('request.jwt.claim.sub',j.owner_id::text,true);
  perform set_config('request.jwt.claims',jsonb_build_object('sub',j.owner_id,'role','authenticated')::text,true);

  if p_action in ('reserve','switch') then
    key_id := (p_args->>'api_key_id')::bigint;
    if key_id is null or key_id<=0 or j.payload->'platform' is distinct from 'true'::jsonb
       or j.payload->'paid' is distinct from 'true'::jsonb then
      raise exception 'platform billing not authorized' using errcode='42501';
    end if;
  end if;
  if p_action='reserve' then
    perform material_private.require_innovation_execute('public.material_worker_reserve_once(text,jsonb)');
    if req !~ '^o2x1_[a-f0-9]{32}$' or model is null or not (
      (j.kind in ('section','outline','plan') and model='deepseek-v4-flash') or
      (j.kind='figure' and j.payload->'spec'->>'renderer' is not distinct from 'gpt' and model='gpt-image-2')
    ) or jsonb_array_length(j.calls)>=(case when j.kind='section' then 6 else 1 end) then
      raise exception 'invalid model or call budget' using errcode='22023';
    end if;
    receipt := public.workbench_reserve_usage(j.owner_id,req,model,
      case when model='gpt-image-2' then 2000000 else 200000 end,key_id);
    if receipt->'duplicate' is distinct from 'false'::jsonb or receipt->>'status' is distinct from 'reserved' then
      raise exception 'new reservation unconfirmed' using errcode='PT409';
    end if;
    update public.material_jobs set calls=calls||jsonb_build_array(req) where id=j.id;
    return receipt;
  end if;
  if not j.calls ? req or not exists(select from public.workbench_usage_events
                                     where request_id=req and user_id=j.owner_id) then
    raise exception 'request not owned by material job' using errcode='42501';
  end if;
  if p_action='settle' then
    return public.workbench_settle_usage(req,(p_args->>'amount')::bigint,p_args->>'provider_id');
  elsif p_action='refund' then
    return public.workbench_refund_usage(req,left(p_args->>'reason',120));
  end if;

  perform material_private.require_innovation_execute('public.workbench_switch_to_direct(text,uuid,text,bigint,text,text,text)');
  update public.workbench_usage_events set api_key_id=null,direct_fallback=true
    where request_id=req and user_id=j.owner_id and api_key_id=key_id
      and j.kind in ('section','outline','plan') and public.workbench_usage_events.model='deepseek-v4-flash' and status='reserved' and not direct_fallback;
  return to_jsonb(found);
end $$;
revoke all on function material_private.java_worker_meter(text,text,text,jsonb) from public,anon,authenticated;

create function public.material_java_worker_meter(p_worker text,p_java text,p_action text,p_args jsonb)
returns jsonb language sql security invoker set search_path=''
return material_private.java_worker_meter(p_worker,p_java,p_action,p_args);
revoke all on function public.material_java_worker_meter(text,text,text,jsonb) from public,anon,authenticated;
grant execute on function public.material_java_worker_meter(text,text,text,jsonb),
  material_private.java_worker_meter(text,text,text,jsonb) to anon;
commit;
