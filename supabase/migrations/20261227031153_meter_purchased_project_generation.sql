begin;

alter table public.workbench_usage_events
  add column purchase_project_id text,
  add column purchase_provider_cost_micro_cny bigint check (purchase_provider_cost_micro_cny >= 0),
  add constraint workbench_purchase_cost_requires_project
    check (purchase_project_id is not null or purchase_provider_cost_micro_cny is null);

-- Called only after the existing project/model/lease checks. For a five-project
-- pack, the first platform generation on a new project claims a slot.
create function purchase_private.reserve_project_usage(
  p_owner uuid, p_project text, p_request text, p_model text, p_hold bigint, p_key bigint
) returns jsonb language plpgsql security invoker set search_path = '' as $$
declare
  covered boolean;
  inserted uuid;
begin
  if p_owner is distinct from auth.uid() then
    raise exception 'project meter identity mismatch' using errcode = '42501';
  end if;
  covered := purchase_private.can_generate(p_owner, p_project);
  if not covered and exists (
    select 1 from purchase_private.entitlements
    where beneficiary_id = p_owner and product = 'five_projects' and status = 'active'
  ) then
    covered := (purchase_private.bind_project(p_project)->>'project_covered')::boolean;
  end if;
  if not covered then
    return public.workbench_reserve_usage(p_owner, p_request, p_model, p_hold, p_key);
  end if;

  -- Keep the provider's usual reservation metadata and request ID, without
  -- reserving customer credits. Settlement records provider cost separately.
  insert into public.workbench_usage_events
    (user_id, request_id, model, reserved_micro_cny, api_key_id, purchase_project_id)
  values (p_owner, p_request, p_model, p_hold, p_key, p_project)
  on conflict (request_id) do nothing returning id into inserted;
  if inserted is null then
    raise exception 'model request already reserved' using errcode = 'PT409';
  end if;
  return jsonb_build_object('status', 'reserved', 'duplicate', false, 'reservation_id', inserted,
    'purchase_covered', true);
end;
$$;
revoke all on function purchase_private.reserve_project_usage(uuid, text, text, text, bigint, bigint)
  from public, anon, authenticated, service_role;

-- This path is for standalone platform images. Java authenticates the engine's
-- signed request, including project ID, before executing the capability RPC.
create function purchase_private.reserve_image(
  p_server_secret text, p_project_id text, p_request_id text, p_api_key_id bigint
) returns jsonb language plpgsql security definer set search_path = '' as $$
declare
  owner uuid := auth.uid();
begin
  if owner is null or p_server_secret is null or length(p_server_secret) < 32
     or not exists (select 1 from material_private.java_submission_capability
                   where secret_hash = sha256(convert_to(p_server_secret, 'UTF8'))) then
    raise exception 'image meter capability required' using errcode = '42501';
  end if;
  if p_request_id is null or p_request_id !~ '^o2x1_[a-f0-9]{32}$'
     or p_api_key_id is null or p_api_key_id <= 0 then
    raise exception 'invalid image reservation' using errcode = '22023';
  end if;
  if not exists (select 1 from public.projects where id = p_project_id and owner_id = owner) then
    raise exception 'project not found' using errcode = 'PT404';
  end if;
  return purchase_private.reserve_project_usage(owner, p_project_id, p_request_id,
    'gpt-image-2', 2000000, p_api_key_id);
end;
$$;
revoke all on function purchase_private.reserve_image(text, text, text, bigint)
  from public, anon, authenticated, service_role;
grant execute on function purchase_private.reserve_image(text, text, text, bigint) to authenticated;

create function public.workbench_reserve_project_image(
  p_server_secret text, p_project_id text, p_request_id text, p_api_key_id bigint
) returns jsonb language sql security invoker set search_path = '' as $$
  select purchase_private.reserve_image($1, $2, $3, $4);
$$;
revoke all on function public.workbench_reserve_project_image(text, text, text, bigint)
  from public, anon, authenticated, service_role;
grant execute on function public.workbench_reserve_project_image(text, text, text, bigint) to authenticated;

-- Extend the existing locked meter operations so late and background receipts
-- for covered requests take the same path. The old wallet operations stay intact.
do $migration$
declare
  entry record;
  definition text;
  reservation_found constant text := $marker$raise exception 'usage reservation not found' using errcode = 'P0002';
  end if;$marker$;
begin
  for entry in select * from (values
    ('material_private.java_worker_meter(text,text,text,jsonb)',
     $old$receipt := public.workbench_reserve_usage(j.owner_id,req,model,$old$,
     $new$receipt := purchase_private.reserve_project_usage(j.owner_id,j.project_id,req,model,$new$),
    ('public.workbench_settle_usage(text,bigint,text)',
     reservation_found,
     reservation_found || $new$
  if v_event.purchase_project_id is not null then
    if v_event.status = 'settled' and (
      v_event.purchase_provider_cost_micro_cny is distinct from p_actual_micro_cny
      or v_event.provider_request_id is distinct from p_provider_request_id
    ) then raise exception 'settlement receipt conflict' using errcode='PT409'; end if;
    if v_event.status not in ('reserved','settled') then
      raise exception 'usage event is not settleable' using errcode='55000';
    end if;
    if v_event.status = 'reserved' then
      update public.workbench_usage_events
      set status='settled', actual_micro_cny=0, purchase_provider_cost_micro_cny=p_actual_micro_cny,
          provider_request_id=p_provider_request_id, settled_at=now()
      where id=v_event.id;
    end if;
    select balance_micro_cny into v_balance from public.workbench_credit_wallets where user_id=v_event.user_id;
    return jsonb_build_object('status','settled','duplicate',v_event.status='settled',
      'balance_micro_cny',coalesce(v_balance,0),'purchase_covered',true);
  end if;$new$),
    ('public.workbench_refund_usage(text,text)',
     reservation_found,
     reservation_found || $new$
  if v_event.purchase_project_id is not null then
    if v_event.status not in ('reserved','refunded') then
      raise exception 'usage event is not refundable' using errcode='55000';
    end if;
    if v_event.status = 'reserved' then
      update public.workbench_usage_events set status='refunded', settled_at=now() where id=v_event.id;
    end if;
    select balance_micro_cny into v_balance from public.workbench_credit_wallets where user_id=v_event.user_id;
    return jsonb_build_object('status','refunded','duplicate',v_event.status='refunded',
      'balance_micro_cny',coalesce(v_balance,0),'purchase_covered',true);
  end if;$new$)
  ) as changes(signature, marker, replacement)
  loop
    select pg_get_functiondef(oid) into strict definition from pg_proc
    where oid = entry.signature::regprocedure and prosecdef;
    if (length(definition) - length(replace(definition, entry.marker, ''))) / length(entry.marker) <> 1 then
      raise exception 'Unexpected meter definition for %', entry.signature;
    end if;
    execute replace(definition, entry.marker, entry.replacement);
  end loop;

  -- Both old and new relay versions can retry receipt capture after a committed
  -- settlement. Covered events keep the verified cost outside the credit amount.
  if to_regprocedure('public.workbench_capture_direct_receipt(text,uuid,text,text,bigint,boolean,text,text,text)') is not null then
    select pg_get_functiondef(oid) into strict definition from pg_proc
    where oid = 'public.workbench_capture_direct_receipt(text,uuid,text,text,bigint,boolean,text,text,text)'::regprocedure
      and prosecdef;
    if length(definition) - length(replace(definition, 'e.actual_micro_cny is distinct from p_amount', ''))
        <> length('e.actual_micro_cny is distinct from p_amount') then
      raise exception 'Unexpected direct receipt definition';
    end if;
    execute replace(definition, 'e.actual_micro_cny is distinct from p_amount',
      'coalesce(e.purchase_provider_cost_micro_cny,e.actual_micro_cny) is distinct from p_amount');
  end if;
end $migration$;

commit;
