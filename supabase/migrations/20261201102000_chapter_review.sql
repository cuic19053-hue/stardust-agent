-- Each leased model call retains its own durable result and credit-ledger identity.
alter table review_private.runs add column active_part integer not null default 0;
create table review_private.model_parts (
  run_id text not null references review_private.runs(id) on delete cascade,
  part integer not null check (part >= 0),
  result jsonb not null,
  usage_request_id text unique,
  primary key (run_id, part)
);
alter table review_private.model_parts enable row level security;
revoke all on review_private.model_parts from public, anon, authenticated;

-- This helper is called only after worker-secret and run-lease validation under a row lock.
create function review_private.select_part(r review_private.runs, requested integer) returns jsonb
language plpgsql set search_path='' as $$
declare prior jsonb;
begin
  if r.mode <> 'model' or r.graph_version <> 'proposal-review-cloud-v3' or requested is null or requested < 0 then
    raise exception 'invalid chapter review';
  end if;
  if requested < r.active_part then
    select result into strict prior from review_private.model_parts where run_id=r.id and part=requested;
    return jsonb_build_object('cached',prior);
  end if;
  if requested = r.active_part then return null; end if;
  if r.model_state <> 'completed' or requested <> r.active_part + 1 then
    raise exception 'previous inference unresolved';
  end if;
  insert into review_private.model_parts values (r.id,r.active_part,r.model_result,r.usage_request_id);
  update review_private.runs set active_part=requested, model_state='not_started', model_result=null,
    usage_request_id=null, attempts=1 where id=r.id;
  return null;
end $$;
revoke all on function review_private.select_part(review_private.runs,integer) from public,anon,authenticated;

do $migration$
declare original text; revised text;
begin
  original := pg_get_functiondef('review_private.worker_api(text,text,jsonb)'::regprocedure);
  revised := replace(original, $old$elsif p_action='model_begin' then$old$, $new$elsif p_action='model_begin' then
    if p_args ? 'part' then
      result := review_private.select_part(r,(p_args->>'part')::integer);
      if result is not null then return result; end if;
      select * into strict r from review_private.runs where id=p_args->>'id';
    end if;$new$);
  if revised = original then raise exception 'model_begin anchor missing'; end if;
  original := revised;
  revised := replace(original, $old$values(r.id,r.project_id,'proposal_review'$old$,
    $new$values(case when r.active_part=0 then r.id else r.id||':'||r.active_part end,r.project_id,'proposal_review'$new$);
  if revised = original then raise exception 'token usage anchor missing'; end if;
  execute revised;
  original := pg_get_functiondef('review_private.user_api(text,jsonb,text)'::regprocedure);
  revised := replace(original, $old$version not in ('proposal-review-cloud-v1','proposal-review-cloud-v2')$old$,
    $new$version not in ('proposal-review-cloud-v1','proposal-review-cloud-v2','proposal-review-cloud-v3')$new$);
  if revised = original then raise exception 'review version anchor missing'; end if;
  execute revised;
end $migration$;

create or replace function review_private.public_run(p_id text) returns jsonb
language sql security definer set search_path='' as $$
  select jsonb_build_object('id',r.id,'project_id',r.project_id,'fingerprint',r.fingerprint,
    'parent_id',r.parent_id,'origin',r.origin,'mode',r.mode,'model',r.model,'graph_version',r.graph_version,
    'status',r.status,'step',r.step,'report',r.report,'error',r.error,'created_at',extract(epoch from r.created_at),
    'updated_at',extract(epoch from r.updated_at),
    'billing',jsonb_build_object('request_id',r.usage_request_id,'calls',b.calls,
      'status',coalesce(b.status,case when r.mode='rules' then 'not_applicable' else 'not_started' end),
      'reserved_micro_cny',b.reserved,'actual_micro_cny',b.actual))
  from review_private.runs r
  cross join lateral (
    select count(*) as calls,
      case when bool_or(u.status='needs_review') then 'needs_review'
           when bool_or(u.status='reserved') then 'reserved'
           when bool_or(u.status='settled') then 'settled'
           when count(*)>0 then 'refunded' end as status,
      sum(u.reserved_micro_cny) filter(where u.status='reserved') as reserved,
      sum(u.actual_micro_cny) filter(where u.status='settled') as actual
    from public.workbench_usage_events u where u.user_id=r.owner_id and u.request_id in
      (select r.usage_request_id union all select p.usage_request_id from review_private.model_parts p where p.run_id=r.id)
  ) b where r.id=p_id
$$;
