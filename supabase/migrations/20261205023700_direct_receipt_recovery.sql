-- The relay records only the priced, verified official receipt before settlement.
begin;
create table billing_private.direct_receipts (
  request_id text primary key references public.workbench_usage_events(request_id) on delete cascade,
  provider_id text not null unique check (provider_id ~ '^deepseek_[A-Za-z0-9_-]{1,100}$'),
  actual_micro_cny bigint not null check (actual_micro_cny between 0 and 999999999999),
  review_only boolean not null
);
alter table billing_private.direct_receipts enable row level security;
revoke all on billing_private.direct_receipts from public, anon, authenticated, service_role;

create function public.workbench_capture_direct_receipt(
  p_backend text, p_owner uuid, p_request text, p_provider text, p_amount bigint,
  p_review_only boolean, p_kind text, p_job text, p_worker text
) returns text language plpgsql security definer set search_path='' as $$
declare
  e public.workbench_usage_events%rowtype;
begin
  perform public.workbench_check_backend(p_backend);
  if p_kind='user' then
    if coalesce(nullif(current_setting('role',true),'none'),session_user)<>'authenticated'
      or auth.uid() is null or auth.uid() is distinct from p_owner then
      raise exception 'owner required' using errcode='42501';
    end if;
  elsif p_kind='material' then
    -- A response can arrive after lease expiry. Only the trusted relay plus the
    -- worker credential can append to an already authorized call on this job.
    if not exists(select from material_private.worker_capability
          where secret_hash=sha256(convert_to(p_worker,'UTF8')))
      or not exists(select from public.material_jobs where id=p_job and owner_id=p_owner
                    and trusted_submission and calls ? p_request) then
      raise exception 'material call required' using errcode='42501';
    end if;
  elsif p_kind='review' then
    perform review_private.check_worker(p_worker);
    if not exists(select from review_private.runs r where r.id=p_job and r.owner_id=p_owner and
        (r.usage_request_id=p_request or exists(select from review_private.model_parts p
          where p.run_id=r.id and p.usage_request_id=p_request))) then
      raise exception 'review call required' using errcode='42501';
    end if;
  else
    raise exception 'invalid receipt scope' using errcode='42501';
  end if;

  select * into e from public.workbench_usage_events where request_id=p_request
    and user_id=p_owner and direct_fallback and api_key_id is null
    and model='deepseek-v4-flash' for update;
  if not found then raise exception 'direct reservation required' using errcode='42501'; end if;
  if e.status<>'reserved' and (e.status not in ('settled','needs_review')
      or e.actual_micro_cny is distinct from p_amount or e.provider_request_id is distinct from p_provider) then
    return 'conflict';
  end if;
  insert into billing_private.direct_receipts(request_id,provider_id,actual_micro_cny,review_only)
    values(p_request,p_provider,p_amount,p_review_only) on conflict do nothing;
  if exists(select from billing_private.direct_receipts where request_id=p_request
      and provider_id=p_provider and actual_micro_cny=p_amount and review_only=p_review_only) then
    return 'saved';
  end if;
  return 'conflict';
end $$;
revoke all on function public.workbench_capture_direct_receipt(text,uuid,text,text,bigint,boolean,text,text,text)
  from public,anon,authenticated,service_role;
grant execute on function public.workbench_capture_direct_receipt(text,uuid,text,text,bigint,boolean,text,text,text)
  to anon,authenticated;

-- Keep the original RPC, execution grants, dual capability checks, queue lock
-- and lease check. The new branch runs inside the existing settlement transaction.
do $migration$
declare
  routine regprocedure := 'billing_private.reconcile_rpc(text,text,text,jsonb)'::regprocedure;
  definition text;
  marker constant text := '    if p_action=''complete'' then';
begin
  select pg_get_functiondef(oid) into strict definition from pg_proc
    where oid=routine and prosecdef and proconfig=array['search_path=""']
      and encode(sha256(convert_to(prosrc,'UTF8')),'hex') in (
          'af2c94db2148b74eec81085c9816f8fa69e316162802ae3bfa87dec709e8eaba',
          'c52646a0cd12dd17cf9f577b3dc83fbd29cd5aa1738e695e395d7f8812cacdcc');
  -- The second hash identifies the same SQL tokens with production whitespace.
  if strpos(definition,marker)=0 or strpos(definition,'p_action in (''complete'',''defer'')')=0
     or strpos(definition,'''invalid_key'',''incomplete_scan''')=0 then
    raise exception 'Unexpected reconciliation definition';
  end if;
  definition := replace(definition, 'p_action in (''complete'',''defer'')',
                                    'p_action in (''complete'',''defer'',''replay_direct'')');
  definition := replace(definition, '''invalid_key'',''incomplete_scan''',
                                    '''invalid_key'',''incomplete_scan'',''manual_review_required''');
  execute replace(definition,marker,$replay$    if p_action='replay_direct' or (p_action='complete' and e.direct_fallback) then
      -- Only the durable, verified receipt on this reservation can supply
      -- settlement values. A missing or unusable response leaves the hold open.
      select jsonb_build_object('actual_micro_cny',d.actual_micro_cny,'provider_request_id',d.provider_id,
                                'review_only',d.review_only) into p_args
        from billing_private.direct_receipts d where e.direct_fallback and d.request_id=q.request_id;
      if found and p_args->'review_only'='false'::jsonb then
        p_action := 'complete';
      else
        p_action := 'defer';
        p_args := jsonb_build_object('reason',case when not e.direct_fallback then 'invalid_key'
          when p_args is null then 'receipt_not_found' else 'manual_review_required' end);
      end if;
    end if;
$replay$ || marker);
end $migration$;
commit;
