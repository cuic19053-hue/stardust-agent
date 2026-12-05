begin;
set local search_path = pg_catalog;

-- This private receipt is written in the same transaction as the wallet update.
create table material_private.user_trial_receipts (
  owner_id uuid not null references auth.users(id) on delete cascade,
  operation_id uuid not null,
  consumed_remaining integer check (consumed_remaining between -1 and 3),
  refunded_remaining integer check (refunded_remaining between 0 and 3),
  primary key (owner_id, operation_id)
);
alter table material_private.user_trial_receipts enable row level security;
revoke all on material_private.user_trial_receipts from public, anon, authenticated;

create function material_private.refund_trial_once(owner uuid, operation uuid) returns integer
language plpgsql security invoker set search_path='' as $$
declare r material_private.user_trial_receipts%rowtype;
begin
  select * into r from material_private.user_trial_receipts
    where owner_id=owner and operation_id=operation for update;
  if not found or coalesce(r.consumed_remaining,-1)<0 then
    raise exception 'trial allocation unavailable' using errcode='PT409';
  end if;
  if r.refunded_remaining is null then
    r.refunded_remaining := public.workbench_refund_free_chat(owner);
    update material_private.user_trial_receipts set refunded_remaining=r.refunded_remaining
      where owner_id=owner and operation_id=operation;
  end if;
  return r.refunded_remaining;
end $$;
revoke all on function material_private.refund_trial_once(uuid,uuid) from public, anon, authenticated;

create function public.workbench_java_trial(p_operation_id uuid, p_refund boolean, p_server_secret text)
returns integer language plpgsql security definer set search_path='' as $$
declare
  owner uuid := auth.uid();
  r material_private.user_trial_receipts%rowtype;
begin
  if owner is null or not material_private.java_submission_authorized(p_server_secret) then
    raise exception 'authorization required' using errcode='42501';
  end if;
  if p_operation_id is null or p_refund is null then
    raise exception 'missing trial operation' using errcode='22023';
  end if;
  if p_refund then
    perform material_private.require_innovation_execute('public.workbench_backend_refund_free_chat(uuid,text)');
    return material_private.refund_trial_once(owner,p_operation_id);
  end if;
  perform material_private.require_innovation_execute('public.workbench_backend_consume_free_chat(uuid,text)');
  insert into material_private.user_trial_receipts(owner_id,operation_id)
    values(owner,p_operation_id) on conflict do nothing;
  select * into strict r from material_private.user_trial_receipts
    where owner_id=owner and operation_id=p_operation_id for update;
  if r.refunded_remaining is not null then
    raise exception 'trial allocation released' using errcode='PT409';
  end if;
  if r.consumed_remaining is null then
    r.consumed_remaining := public.workbench_consume_free_chat(owner);
    update material_private.user_trial_receipts set consumed_remaining=r.consumed_remaining
      where owner_id=owner and operation_id=p_operation_id;
  end if;
  return r.consumed_remaining;
end $$;
revoke all on function public.workbench_java_trial(uuid,boolean,text) from public, anon, authenticated;
grant execute on function public.workbench_java_trial(uuid,boolean,text) to authenticated;

-- Old Python instances keep their original backend-only trial RPCs. The Java
-- credential can no longer perform an unkeyed trial mutation through them.
create or replace function public.workbench_backend_consume_free_chat(p_user_id uuid,p_server_secret text)
returns integer language plpgsql security definer set search_path=pg_catalog,public as $$
begin
  perform public.workbench_check_backend(p_server_secret);
  if p_user_id is distinct from (select auth.uid()) then
    raise exception 'identity mismatch' using errcode='42501';
  end if;
  return public.workbench_consume_free_chat(p_user_id);
end $$;
create or replace function public.workbench_backend_refund_free_chat(p_user_id uuid,p_server_secret text)
returns integer language plpgsql security definer set search_path=pg_catalog,public as $$
begin
  perform public.workbench_check_backend(p_server_secret);
  if p_user_id is distinct from (select auth.uid()) then
    raise exception 'identity mismatch' using errcode='42501';
  end if;
  return public.workbench_refund_free_chat(p_user_id);
end $$;

-- Preserve integer journal results for historical turns and rolling readers.
alter table agent_private.operations add column trial_operation_id uuid;
-- Begin returns a fresh durable ID only for a new, fenced Java trial step.
-- A completed step still replays its numeric result, including historical rows.
do $migration$
declare
  routine regprocedure := 'agent_private.api(text,text,jsonb)'::regprocedure;
  definition text;
  original constant text := $old$    insert into agent_private.operations(turn_id,idx,kind,request_hash,status)
      values(t.id,(p_args->>'idx')::integer,p_args->>'kind',p_args->>'request_hash','started');
    return jsonb_build_object('cached',false);$old$;
begin
  select pg_get_functiondef(oid) into strict definition from pg_proc where oid=routine and prosecdef;
  if strpos(definition,original)=0 then raise exception 'Unexpected trial journal baseline'; end if;
  execute replace(definition,original,$new$    insert into agent_private.operations(turn_id,idx,kind,request_hash,status,trial_operation_id)
      values(t.id,(p_args->>'idx')::integer,p_args->>'kind',p_args->>'request_hash','started',
        case when p_args->>'kind'='trial' and p_args->'keyed_trial'='true'::jsonb then gen_random_uuid() end)
      returning * into op;
    return jsonb_strip_nulls(jsonb_build_object('cached',false,
      'trial_operation_id',replace(op.trial_operation_id::text,'-','')));$new$);
end $migration$;

create or replace function agent_private.release_rejected_model() returns trigger
language plpgsql security invoker set search_path='' as $$
declare allocation agent_private.operations%rowtype; owner uuid;
begin
  delete from agent_private.operations where turn_id=new.turn_id and idx=new.idx;
  if exists (select 1 from agent_private.operations where turn_id=new.turn_id and kind='model') then
    return null;
  end if;
  delete from agent_private.operations where turn_id=new.turn_id and kind='trial' and status='completed'
    returning * into allocation;
  if jsonb_typeof(allocation.result)='number' and allocation.result::integer>=0 then
    select t.owner_id into strict owner from agent_private.turns t where t.id=new.turn_id;
    if allocation.trial_operation_id is null then
      perform public.workbench_refund_free_chat(owner);
    else
      perform material_private.refund_trial_once(owner, allocation.trial_operation_id);
    end if;
  end if;
  return null;
end $$;

-- Compare the durable receipt under the existing usage row lock, including
-- calls made by the reconciliation worker. Preserve the historical JSON shapes.
do $migration$
declare
  routine regprocedure := 'public.workbench_settle_usage(text,bigint,text)'::regprocedure;
  definition text;
  marker constant text := '  if v_event.status = ''settled'' then';
begin
  select pg_get_functiondef(oid) into strict definition from pg_proc
    where oid=routine and prosecdef and encode(sha256(convert_to(prosrc,'UTF8')),'hex')='87ab511ad052d6b6386dadb7977f8938a382d83d8a57bb4c54302573f05dd202';
  execute replace(definition,marker,$guard$  if v_event.status in ('settled','needs_review') then
    if v_event.actual_micro_cny is distinct from p_actual_micro_cny
       or v_event.provider_request_id is distinct from p_provider_request_id then
      raise exception 'settlement receipt conflict' using errcode='PT409';
    end if;
    if v_event.status='needs_review' then
      return jsonb_build_object('status','needs_review','duplicate',true,
        'reserved_micro_cny',v_event.reserved_micro_cny,'actual_micro_cny',v_event.actual_micro_cny);
    end if;
  end if;
$guard$ || marker);
end $migration$;
commit;
