-- One transaction for existing receipt, active target, revision and account balance.
-- A NULL decision delegates insertion to the existing trusted, project-locked RPC.
begin;
create function material_private.innovation_admission(p_args jsonb, p_secret text, p_required bigint)
returns jsonb language plpgsql security definer set search_path='' as $$
declare
  uid uuid := (select auth.uid());
  p public.projects%rowtype;
  j public.material_jobs%rowtype;
  snap jsonb := p_args->'payload';
  kind text := p_args->>'kind';
  target_id text := p_args->>'target';
  skill text;
  item jsonb;
  available bigint;
begin
  if uid is null or not coalesce(material_private.submission_authorized(p_secret),false) then
    raise exception 'submission not authorized' using errcode='42501';
  end if;
  select * into p from public.projects where id=p_args->>'project_id' and owner_id=uid for update;
  if not found then raise exception 'project not owned' using errcode='42501'; end if;
  select * into j from public.material_jobs as job where job.project_id=p.id and job.owner_id=uid and
    (job.idempotency=p_args->>'idempotency' or
     (job.kind=p_args->>'kind' and job.target=target_id and job.status in ('pending','running')))
    order by job.created_at limit 1;
  if found then return material_private.public_job(j); end if;

  if p.material_revision is distinct from (snap->>'base_revision')::bigint then
    return jsonb_build_object('conflict',true);
  end if;
  skill := lower(replace(trim(coalesce(p.state_json->>'skill_id','innovation-research')),'_','-'));
  if skill <> 'innovation-research' or snap->>'owner_id' is distinct from uid::text or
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
revoke all on function material_private.innovation_admission(jsonb,text,bigint) from public,anon;
grant execute on function material_private.innovation_admission(jsonb,text,bigint) to authenticated;

create function public.material_admit_innovation_job(p_args jsonb, p_secret text, p_required bigint)
returns jsonb language sql security invoker set search_path=''
return coalesce(material_private.innovation_admission(p_args,p_secret,p_required),
                public.material_jobs_api('submit',p_args,p_secret));
revoke all on function public.material_admit_innovation_job(jsonb,text,bigint) from public,anon;
grant execute on function public.material_admit_innovation_job(jsonb,text,bigint) to authenticated;
-- The original reserve appends a call even when the ledger returns a duplicate receipt.
-- Raising inside the same transaction also rolls back the appended job slot.
create function public.material_worker_reserve_once(p_secret text, p_args jsonb)
returns jsonb language plpgsql security invoker set search_path='' as $$
declare receipt jsonb;
begin
  receipt := public.material_worker_rpc(p_secret,'reserve',p_args);
  if receipt->'duplicate' is distinct from 'false'::jsonb or receipt->>'status' is distinct from 'reserved' then
    raise exception 'new reservation unconfirmed' using errcode='PT409';
  end if;
  return receipt;
end $$;
revoke all on function public.material_worker_reserve_once(text,jsonb) from public;
grant execute on function public.material_worker_reserve_once(text,jsonb) to anon,authenticated;
commit;
