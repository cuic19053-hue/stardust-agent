begin;

alter table purchase_private.entitlements drop constraint entitlements_check;
alter table purchase_private.entitlements add constraint entitlement_product_terms check (
  (product = 'complete_project' and price_fen = 990 and buyer_id = beneficiary_id
    and project_id is not null and length(project_id) between 1 and 128)
  or (product = 'five_projects' and price_fen = 3990 and buyer_id = beneficiary_id and project_id is null)
  or (product = 'shared_lifetime' and price_fen = 19990 and project_id is null)
);

create index purchase_entitlements_active_beneficiary_idx
  on purchase_private.entitlements (beneficiary_id, product, created_at, payment_event_id)
  where status = 'active';

-- Keep consumed slots even if a project is deleted. Deleting a project does not
-- turn a used purchase into a new allowance.
create table purchase_private.project_bindings (
  payment_event_id text not null references purchase_private.entitlements(payment_event_id),
  slot smallint not null check (slot between 1 and 5),
  project_id text not null check (length(project_id) between 1 and 128),
  bound_at timestamptz not null default now(),
  primary key (payment_event_id, slot),
  unique (payment_event_id, project_id)
);
alter table purchase_private.project_bindings enable row level security;
revoke all on purchase_private.project_bindings from public, anon, authenticated, service_role;

create or replace function purchase_private.can_generate(p_account uuid, p_project text)
returns boolean language sql stable security invoker set search_path = '' as $$
  select exists (
    select 1 from public.projects p
    where p.id = p_project and p.owner_id = p_account
      and exists (
        select 1 from purchase_private.entitlements e
        where e.beneficiary_id = p_account and e.status = 'active' and (
          e.product = 'shared_lifetime'
          or (e.product = 'complete_project' and e.project_id = p_project)
          or (e.product = 'five_projects' and exists (
            select 1 from purchase_private.project_bindings b
            where b.payment_event_id = e.payment_event_id and b.project_id = p_project
          ))
        )
      )
  );
$$;

-- Called by the payment adapter only after confirming the merchant, transaction,
-- SKU, actual paid amount and buyer against its own order. Use the stable provider
-- transaction ID (with a provider namespace), not a notification delivery ID.
create function purchase_private.grant_payment(
  p_payment_event_id text, p_buyer_id uuid, p_product text, p_price_fen integer,
  p_project_id text, p_lifetime_account_id uuid
) returns text language plpgsql security definer set search_path = '' as $$
declare
  beneficiary uuid := coalesce(p_lifetime_account_id, p_buyer_id);
  saved purchase_private.entitlements%rowtype;
begin
  if p_payment_event_id is null or length(p_payment_event_id) not between 1 and 200
     or p_payment_event_id <> btrim(p_payment_event_id) or p_buyer_id is null
     or p_product is null or p_price_fen is null
     or not (case p_product
       when 'complete_project' then p_price_fen = 990 and p_project_id is not null and p_lifetime_account_id is null
       when 'five_projects' then p_price_fen = 3990 and p_project_id is null and p_lifetime_account_id is null
       when 'shared_lifetime' then p_price_fen = 19990 and p_project_id is null and p_lifetime_account_id is not null
       else false end) then
    raise exception 'payment terms do not match a purchase product' using errcode = '22023';
  end if;

  -- Serialize grants and allocation for an account. A duplicate notification
  -- also succeeds after the original project is deleted or the grant revoked.
  perform 1 from auth.users where id = p_buyer_id for no key update;
  select * into saved from purchase_private.entitlements where payment_event_id = p_payment_event_id;
  if not found then
    if p_product = 'complete_project' then
      perform 1 from public.projects where id = p_project_id and owner_id = p_buyer_id for share;
      if not found then raise exception 'project is not owned by buyer' using errcode = '42501'; end if;
    end if;

    insert into purchase_private.entitlements
      (payment_event_id, buyer_id, beneficiary_id, product, price_fen, project_id)
    values (p_payment_event_id, p_buyer_id, beneficiary, p_product, p_price_fen, p_project_id)
    on conflict (payment_event_id) do nothing
    returning * into saved;

    if not found then
      select * into strict saved from purchase_private.entitlements where payment_event_id = p_payment_event_id;
    end if;
  end if;

  if (saved.buyer_id, saved.beneficiary_id, saved.product, saved.price_fen, saved.project_id)
      is distinct from (p_buyer_id, beneficiary, p_product, p_price_fen, p_project_id) then
    raise exception 'payment transaction already used with different terms' using errcode = '23505';
  end if;
  return saved.status;
end;
$$;

create function purchase_private.state(p_project_id text)
returns jsonb language plpgsql stable security definer set search_path = '' as $$
declare
  owner uuid := auth.uid();
begin
  if owner is null then raise exception 'authentication required' using errcode = '42501'; end if;
  if p_project_id is not null and not exists (
    select 1 from public.projects p where p.id = p_project_id and p.owner_id = owner
  ) then raise exception 'project not found' using errcode = 'PT404'; end if;

  return jsonb_build_object(
    'project_covered', purchase_private.can_generate(owner, p_project_id),
    'available_projects', (
      select coalesce(sum(5 - (select count(*) from purchase_private.project_bindings b
                               where b.payment_event_id = e.payment_event_id)), 0)
      from purchase_private.entitlements e
      where e.beneficiary_id = owner and e.product = 'five_projects' and e.status = 'active'
    ),
    'lifetime_purchased', exists (
      select 1 from purchase_private.entitlements e
      where e.buyer_id = owner and e.product = 'shared_lifetime' and e.status = 'active'
    ),
    'lifetime_access', exists (
      select 1 from purchase_private.entitlements e
      where e.beneficiary_id = owner and e.product = 'shared_lifetime' and e.status = 'active'
    )
  );
end;
$$;

create function purchase_private.bind_project(p_project_id text)
returns jsonb language plpgsql security definer set search_path = '' as $$
declare
  owner uuid := auth.uid();
begin
  if owner is null then raise exception 'authentication required' using errcode = '42501'; end if;
  perform 1 from auth.users where id = owner for no key update;
  perform 1 from public.projects p where p.id = p_project_id and p.owner_id = owner for share;
  if not found then raise exception 'project not found' using errcode = 'PT404'; end if;

  if not purchase_private.can_generate(owner, p_project_id) then
    insert into purchase_private.project_bindings (payment_event_id, slot, project_id)
    select e.payment_event_id, slots.slot, p_project_id
    from purchase_private.entitlements e
    cross join generate_series(1, 5) as slots(slot)
    where e.beneficiary_id = owner and e.product = 'five_projects' and e.status = 'active'
      and not exists (
        select 1 from purchase_private.project_bindings b
        where b.payment_event_id = e.payment_event_id and b.slot = slots.slot
      )
    order by e.created_at, e.payment_event_id, slots.slot
    limit 1;
  end if;

  return purchase_private.state(p_project_id);
end;
$$;

create function public.workbench_grant_purchase(
  p_payment_event_id text, p_buyer_id uuid, p_product text, p_price_fen integer,
  p_project_id text default null, p_lifetime_account_id uuid default null
) returns text language sql security invoker set search_path = '' as $$
  select purchase_private.grant_payment($1, $2, $3, $4, $5, $6);
$$;

-- CH can confirm a buyer's payment using the existing workbench capability,
-- without holding Supabase's service-role key.
create function purchase_private.grant_buyer_payment(
  p_server_secret text, p_payment_event_id text, p_product text, p_price_fen integer,
  p_project_id text, p_lifetime_account_id uuid
) returns text language plpgsql security definer set search_path = '' as $$
declare
  buyer uuid := auth.uid();
begin
  if buyer is null then raise exception 'authentication required' using errcode = '42501'; end if;
  perform public.workbench_check_backend(p_server_secret);
  return purchase_private.grant_payment(
    p_payment_event_id, buyer, p_product, p_price_fen, p_project_id, p_lifetime_account_id);
end;
$$;

create function public.workbench_backend_grant_purchase(
  p_server_secret text, p_payment_event_id text, p_product text, p_price_fen integer,
  p_project_id text default null, p_lifetime_account_id uuid default null
) returns text language sql security invoker set search_path = '' as $$
  select purchase_private.grant_buyer_payment($1, $2, $3, $4, $5, $6);
$$;

create function public.workbench_purchase_entitlements(p_project_id text default null)
returns jsonb language sql stable security invoker set search_path = '' as $$
  select purchase_private.state($1);
$$;

create function public.workbench_bind_purchased_project(p_project_id text)
returns jsonb language sql security invoker set search_path = '' as $$
  select purchase_private.bind_project($1);
$$;

revoke all on function purchase_private.grant_payment(text, uuid, text, integer, text, uuid),
  public.workbench_grant_purchase(text, uuid, text, integer, text, uuid)
  from public, anon, authenticated, service_role;
revoke all on function purchase_private.state(text), purchase_private.bind_project(text),
  public.workbench_purchase_entitlements(text), public.workbench_bind_purchased_project(text),
  purchase_private.grant_buyer_payment(text, text, text, integer, text, uuid),
  public.workbench_backend_grant_purchase(text, text, text, integer, text, uuid)
  from public, anon, authenticated, service_role;
grant usage on schema purchase_private to authenticated, service_role;
grant execute on function purchase_private.grant_payment(text, uuid, text, integer, text, uuid),
  public.workbench_grant_purchase(text, uuid, text, integer, text, uuid) to service_role;
grant execute on function purchase_private.state(text), purchase_private.bind_project(text),
  public.workbench_purchase_entitlements(text), public.workbench_bind_purchased_project(text),
  purchase_private.grant_buyer_payment(text, text, text, integer, text, uuid),
  public.workbench_backend_grant_purchase(text, text, text, integer, text, uuid) to authenticated;

commit;
