begin;

create table purchase_private.backend_capability (
  singleton boolean primary key default true check (singleton),
  secret_hash bytea not null check (octet_length(secret_hash) = 32)
);
alter table purchase_private.backend_capability enable row level security;
revoke all on purchase_private.backend_capability from public, anon, authenticated, service_role;

alter table purchase_private.entitlements
  add column refund_event_id text unique check (length(refund_event_id) between 1 and 200),
  add column revoked_at timestamptz;

create function purchase_private.backend_action(p_secret text, p_action text, p_args jsonb)
returns text language plpgsql security definer set search_path = '' as $$
declare
  payment_id text := p_args->>'payment_event_id';
  refund_id text := p_args->>'refund_event_id';
  buyer uuid;
  purchase purchase_private.entitlements%rowtype;
begin
  if p_secret is null or p_secret !~ '^[0-9a-f]{64}$' or not exists (
    select 1 from purchase_private.backend_capability
    where secret_hash = sha256(convert_to(p_secret, 'UTF8'))
  ) then raise exception 'purchase capability required' using errcode = '42501'; end if;
  if p_action = 'check' then return 'ready'; end if;
  if p_action = 'grant' then
    buyer := auth.uid();
    if buyer is null then raise exception 'buyer session required' using errcode = '42501'; end if;
    return purchase_private.grant_payment(payment_id, buyer, p_args->>'product',
      (p_args->>'price_fen')::integer, p_args->>'project_id',
      case when p_args->>'product' = 'shared_lifetime' then buyer end);
  end if;
  if p_action is distinct from 'refund' or refund_id is null or length(refund_id) not between 1 and 200
     or refund_id <> btrim(refund_id) or payment_id is null then
    raise exception 'invalid refund reference' using errcode = '22023';
  end if;

  -- The provider adapter supplies the buyer, SKU and full refunded amount from
  -- its verified order. Take the same buyer lock as grant and project binding.
  buyer := (p_args->>'buyer_id')::uuid;
  if buyer is null then raise exception 'refund buyer required' using errcode = '22023'; end if;
  perform 1 from auth.users where id = buyer for no key update;
  select * into purchase from purchase_private.entitlements
  where payment_event_id = payment_id and buyer_id = buyer for update;
  if not found then raise exception 'purchase not found' using errcode = 'PT404'; end if;
  if (purchase.product, purchase.price_fen) is distinct from
     (p_args->>'product', (p_args->>'price_fen')::integer) then
    raise exception 'refund does not match original purchase' using errcode = '22023';
  end if;
  if purchase.status = 'revoked' then
    if purchase.refund_event_id is distinct from refund_id then
      raise exception 'purchase already revoked by another refund' using errcode = 'PT409';
    end if;
    return 'revoked';
  end if;
  update purchase_private.entitlements
  set status = 'revoked', refund_event_id = refund_id, revoked_at = now()
  where payment_event_id = payment_id;
  return 'revoked';
end;
$$;

create function public.workbench_purchase_backend(p_secret text, p_action text, p_args jsonb)
returns text language sql security invoker set search_path = '' as $$
  select purchase_private.backend_action($1, $2, $3);
$$;

revoke all on function purchase_private.backend_action(text, text, jsonb),
  public.workbench_purchase_backend(text, text, jsonb) from public, anon, authenticated, service_role;
grant usage on schema purchase_private to anon;
grant execute on function purchase_private.backend_action(text, text, jsonb),
  public.workbench_purchase_backend(text, text, jsonb) to anon, authenticated;

create function purchase_private.buyer_state(p_project_id text)
returns jsonb language sql stable security definer set search_path = '' as $$
  select purchase_private.state($1) || jsonb_build_object('five_projects_purchased', exists (
    select 1 from purchase_private.entitlements e
    where e.buyer_id = auth.uid() and e.product = 'five_projects' and e.status = 'active'
  ));
$$;
revoke all on function purchase_private.buyer_state(text) from public, anon, authenticated, service_role;
grant execute on function purchase_private.buyer_state(text) to authenticated;

create or replace function public.workbench_purchase_entitlements(p_project_id text default null)
returns jsonb language sql stable security invoker set search_path = '' as $$
  select purchase_private.buyer_state($1);
$$;

-- Explicitly published, read-only snapshots. Regular project rows, uploads and
-- drafts retain their original ownership rules.
create table purchase_private.shared_projects (
  project_id text primary key references public.projects(id) on delete cascade,
  publisher_id uuid not null references auth.users(id) on delete cascade,
  title text not null check (length(title) between 1 and 160),
  sections jsonb not null check (jsonb_typeof(sections) = 'object' and octet_length(sections::text) <= 1048576),
  published_at timestamptz not null default now()
);
create index purchase_shared_projects_recent_idx on purchase_private.shared_projects(published_at desc, project_id);
alter table purchase_private.shared_projects enable row level security;
revoke all on purchase_private.shared_projects from public, anon, authenticated, service_role;

create function purchase_private.workspace(p_action text, p_project_id text, p_offset integer)
returns jsonb language plpgsql security definer set search_path = '' as $$
declare
  buyer uuid := auth.uid();
  shared jsonb;
begin
  if buyer is null then raise exception 'buyer session required' using errcode = '42501'; end if;
  if p_action = 'withdraw' then
    delete from purchase_private.shared_projects where publisher_id = buyer and project_id = p_project_id;
    return jsonb_build_object('withdrawn', found);
  end if;
  if not exists (
    select 1 from purchase_private.entitlements e
    where e.buyer_id = buyer and e.product = 'shared_lifetime' and e.status = 'active'
  ) then raise exception 'active lifetime purchase required' using errcode = '42501'; end if;
  if p_action = 'list' then
    if p_offset is null or p_offset < 0 then raise exception 'invalid page' using errcode = '22023'; end if;
    return jsonb_build_object('items', coalesce((
      select jsonb_agg(to_jsonb(s) order by s.published_at desc, s.project_id) from (
        select p.project_id, p.title, p.published_at, p.publisher_id = buyer as mine
        from purchase_private.shared_projects p
        order by p.published_at desc, p.project_id offset p_offset limit 21
      ) s
    ), '[]'::jsonb));
  end if;
  if p_action = 'read' then
    select jsonb_build_object('project_id', p.project_id, 'title', p.title, 'sections', p.sections,
                              'mine', p.publisher_id = buyer) into shared
    from purchase_private.shared_projects p where p.project_id = p_project_id;
    if shared is null then raise exception 'shared project not found' using errcode = 'PT404'; end if;
    return shared;
  end if;
  if p_action is distinct from 'publish' then raise exception 'invalid workspace action' using errcode = '22023'; end if;

  -- Serialize publication against refunds for the same buyer.
  perform 1 from auth.users where id = buyer for no key update;
  if not exists (
    select 1 from purchase_private.entitlements e
    where e.buyer_id = buyer and e.product = 'shared_lifetime' and e.status = 'active'
  ) then raise exception 'active lifetime purchase required' using errcode = '42501'; end if;
  insert into purchase_private.shared_projects (project_id, publisher_id, title, sections)
    select p.id, p.owner_id, coalesce(nullif(btrim(left(p.title,160)), ''), '未命名项目'), p.sections_json
    from public.projects p
    where p.id = p_project_id and p.owner_id = buyer and jsonb_typeof(p.sections_json) = 'object'
      and p.sections_json <> '{}'::jsonb
    on conflict (project_id) do update set title = excluded.title, sections = excluded.sections, published_at = now()
    where shared_projects.publisher_id = buyer;
  if not found then raise exception 'no saved project text to publish' using errcode = 'PT404'; end if;
  return jsonb_build_object('published', true);
end;
$$;

create function public.workbench_shared_workspace(
  p_action text, p_project_id text default null, p_offset integer default 0
) returns jsonb language sql security invoker set search_path = '' as $$
  select purchase_private.workspace($1, $2, $3);
$$;
revoke all on function purchase_private.workspace(text, text, integer),
  public.workbench_shared_workspace(text, text, integer) from public, anon, authenticated, service_role;
grant execute on function purchase_private.workspace(text, text, integer),
  public.workbench_shared_workspace(text, text, integer) to authenticated;

commit;
