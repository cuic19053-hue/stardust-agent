begin;

create table purchase_private.orders (
  id uuid primary key default gen_random_uuid(),
  buyer_id uuid not null references auth.users(id),
  request_key text not null check (request_key ~ '^[A-Za-z0-9_-]{1,100}$'),
  product text not null,
  price_fen integer not null,
  project_id text,
  status text not null default 'pending_payment',
  payment_id text unique check (payment_id ~ '^[A-Za-z0-9_-]{1,128}$'),
  refund_request_id uuid unique,
  refund_id text unique check (refund_id ~ '^[A-Za-z0-9_-]{1,128}$'),
  entitlement_issued boolean not null default false,
  created_at timestamptz not null default now(),
  paid_at timestamptz,
  refund_requested_at timestamptz,
  refunded_at timestamptz,
  unique (buyer_id, request_key),
  check (
    (product = 'complete_project' and price_fen = 990 and project_id is not null and project_id ~ '^[A-Za-z0-9_-]{1,128}$')
    or (product = 'five_projects' and price_fen = 3990 and project_id is null)
    or (product = 'shared_lifetime' and price_fen = 19990 and project_id is null)
  ),
  check (status in ('pending_payment', 'paid', 'fulfillment_failed', 'refund_pending', 'refunded')),
  check ((status = 'pending_payment') = (payment_id is null)
         and (payment_id is null) = (paid_at is null)),
  check ((status in ('refund_pending', 'refunded')) = (refund_request_id is not null)
         and (refund_request_id is null) = (refund_requested_at is null)),
  check ((status = 'refunded') = (refund_id is not null)
         and (refund_id is null) = (refunded_at is null)),
  check (status <> 'paid' or entitlement_issued),
  check (status not in ('pending_payment', 'fulfillment_failed') or not entitlement_issued)
);

create unique index purchase_pending_project_order
  on purchase_private.orders (buyer_id, project_id) where status = 'pending_payment' and product = 'complete_project';
create unique index purchase_pending_lifetime_order
  on purchase_private.orders (buyer_id) where status = 'pending_payment' and product = 'shared_lifetime';
create index purchase_orders_buyer_recent on purchase_private.orders (buyer_id, created_at desc, id);
alter table purchase_private.orders enable row level security;
revoke all on purchase_private.orders from public, anon, authenticated, service_role;

create function purchase_private.order_view(p_order purchase_private.orders)
returns jsonb language sql stable security invoker set search_path = '' as $$
  select jsonb_build_object('id', ($1).id, 'product', ($1).product, 'price_fen', ($1).price_fen,
    'project_id', ($1).project_id, 'status', ($1).status, 'created_at', ($1).created_at,
    'paid_at', ($1).paid_at, 'refunded_at', ($1).refunded_at);
$$;
revoke all on function purchase_private.order_view(purchase_private.orders) from public, anon, authenticated, service_role;

create function purchase_private.get_order(p_id uuid)
returns jsonb language plpgsql stable security definer set search_path = '' as $$
declare
  purchase purchase_private.orders%rowtype;
begin
  if auth.uid() is null then raise exception 'buyer session required' using errcode = '42501'; end if;
  select * into purchase from purchase_private.orders where id = p_id and buyer_id = auth.uid();
  if not found then raise exception 'order not found' using errcode = 'PT404'; end if;
  return purchase_private.order_view(purchase);
end;
$$;

create function public.workbench_purchase_order(p_id uuid)
returns jsonb language sql stable security invoker set search_path = '' as $$
  select purchase_private.get_order($1);
$$;

create function purchase_private.list_orders()
returns jsonb language plpgsql stable security definer set search_path = '' as $$
declare
  owner uuid := auth.uid();
begin
  if owner is null then raise exception 'buyer session required' using errcode = '42501'; end if;
  return coalesce((
    select jsonb_agg(purchase_private.order_view(o.purchase) order by o.created_at desc, o.id)
    from (select p as purchase, p.created_at, p.id from purchase_private.orders p
          where p.buyer_id = owner order by p.created_at desc, p.id limit 50) o
  ), '[]'::jsonb);
end;
$$;

create function public.workbench_purchase_orders()
returns jsonb language sql stable security invoker set search_path = '' as $$
  select purchase_private.list_orders();
$$;

revoke all on function purchase_private.get_order(uuid), public.workbench_purchase_order(uuid),
  purchase_private.list_orders(), public.workbench_purchase_orders()
  from public, anon, authenticated, service_role;
grant execute on function purchase_private.get_order(uuid), public.workbench_purchase_order(uuid),
  purchase_private.list_orders(), public.workbench_purchase_orders() to authenticated;

create function purchase_private.order_backend(p_secret text, p_action text, p_args jsonb)
returns jsonb language plpgsql security definer set search_path = '' as $$
declare
  purchase purchase_private.orders%rowtype;
  owner uuid;
  sku text := p_args->>'product';
  project text := p_args->>'project_id';
  request text := p_args->>'request_key';
  transaction_id text := p_args->>'payment_id';
  provider_refund text := p_args->>'refund_id';
  refund_request uuid;
  price integer;
begin
  perform purchase_private.backend_action(p_secret, 'check', '{}'::jsonb);
  if p_action = 'check' then return jsonb_build_object('status', 'ready'); end if;

  if p_action = 'create' then
    owner := auth.uid();
    if owner is null then raise exception 'buyer session required' using errcode = '42501'; end if;
    price := case sku when 'complete_project' then 990 when 'five_projects' then 3990
      when 'shared_lifetime' then 19990 end;
    if price is null or request is null or request !~ '^[A-Za-z0-9_-]{1,100}$'
       or (sku = 'complete_project' and (project is null or project !~ '^[A-Za-z0-9_-]{1,128}$'))
       or (sku <> 'complete_project' and project is not null) then
      raise exception 'invalid purchase terms' using errcode = '22023';
    end if;

    perform 1 from auth.users where id = owner for no key update;
    select * into purchase from purchase_private.orders where buyer_id = owner and request_key = request;
    if found then
      if (purchase.product, purchase.project_id) is distinct from (sku, project) then
        raise exception 'order request already used' using errcode = 'PT409';
      end if;
      return purchase_private.order_view(purchase);
    end if;
    if sku = 'complete_project' then
      perform 1 from public.projects where id = project and owner_id = owner for share;
      if not found then raise exception 'project not found' using errcode = 'PT404'; end if;
      if purchase_private.can_generate(owner, project) then
        raise exception 'project already covered' using errcode = 'PT409';
      end if;
    end if;
    if sku = 'shared_lifetime' and exists (
      select 1 from purchase_private.entitlements where buyer_id = owner and product = sku and status = 'active'
    ) then raise exception 'lifetime purchase already active' using errcode = 'PT409'; end if;
    insert into purchase_private.orders (buyer_id, request_key, product, price_fen, project_id)
      values (owner, request, sku, price, project) returning * into purchase;
    return purchase_private.order_view(purchase);
  end if;

  if p_action is null or p_action not in ('confirm_payment', 'request_refund', 'confirm_refund')
     or p_args->>'order_id' is null then raise exception 'invalid order action' using errcode = '22023'; end if;
  -- Acquire the buyer lock before the order lock, matching entitlement allocation.
  select buyer_id into owner from purchase_private.orders where id = (p_args->>'order_id')::uuid;
  if not found then raise exception 'order not found' using errcode = 'PT404'; end if;
  perform 1 from auth.users where id = owner for no key update;
  select * into strict purchase from purchase_private.orders where id = (p_args->>'order_id')::uuid for update;

  if p_action = 'confirm_payment' then
    if transaction_id is null or transaction_id !~ '^[A-Za-z0-9_-]{1,128}$'
       or purchase.price_fen is distinct from (p_args->>'amount_fen')::integer then
      raise exception 'payment does not match order' using errcode = '22023';
    end if;
    if purchase.payment_id is not null then
      if purchase.payment_id <> transaction_id then
        raise exception 'order already has a different payment' using errcode = 'PT409';
      end if;
      return purchase_private.order_view(purchase);
    end if;

    -- If another purchase covered this project while checkout was pending, or
    -- the project was removed, record the capture so it can be refunded.
    update purchase_private.orders set payment_id = transaction_id, paid_at = clock_timestamp(),
      status = 'fulfillment_failed' where id = purchase.id returning * into purchase;
    if purchase.product = 'complete_project' then
      perform 1 from public.projects where id = purchase.project_id and owner_id = owner for share;
      if not found or purchase_private.can_generate(owner, purchase.project_id) then
        return purchase_private.order_view(purchase);
      end if;
    end if;
    if purchase.product = 'shared_lifetime' and exists (
      select 1 from purchase_private.entitlements where buyer_id = owner
        and product = 'shared_lifetime' and status = 'active'
    ) then return purchase_private.order_view(purchase); end if;

    if purchase_private.grant_payment('alipay:' || transaction_id, owner, purchase.product, purchase.price_fen,
          purchase.project_id, case when purchase.product = 'shared_lifetime' then owner end) <> 'active' then
      raise exception 'payment already revoked' using errcode = 'PT409';
    end if;
    update purchase_private.orders set status = 'paid', entitlement_issued = true
      where id = purchase.id returning * into purchase;
    return purchase_private.order_view(purchase);
  end if;

  if p_action = 'request_refund' then
    if purchase.status in ('paid', 'fulfillment_failed') then
      update purchase_private.orders set status = 'refund_pending',
        refund_request_id = gen_random_uuid(), refund_requested_at = clock_timestamp()
      where id = purchase.id returning * into purchase;
    elsif purchase.status not in ('refund_pending', 'refunded') then
      raise exception 'refund requires a captured payment' using errcode = 'PT409';
    end if;
    return purchase_private.order_view(purchase) || jsonb_build_object('refund_request_id', purchase.refund_request_id,
      'payment_id', purchase.payment_id);
  end if;

  refund_request := (p_args->>'refund_request_id')::uuid;
  if purchase.refund_request_id is null or purchase.refund_request_id is distinct from refund_request
     or purchase.payment_id is distinct from transaction_id
     or purchase.price_fen is distinct from (p_args->>'amount_fen')::integer
     or provider_refund is null or provider_refund !~ '^[A-Za-z0-9_-]{1,128}$' then
    raise exception 'refund does not match request' using errcode = '22023';
  end if;
  if purchase.status = 'refunded' then
    if purchase.refund_id <> provider_refund then
      raise exception 'order already has a different refund' using errcode = 'PT409';
    end if;
    return purchase_private.order_view(purchase);
  end if;

  if purchase.entitlement_issued then
    perform purchase_private.backend_action(p_secret, 'refund', jsonb_build_object(
      'payment_event_id', 'alipay:' || transaction_id, 'refund_event_id', 'alipay:' || provider_refund,
      'buyer_id', owner, 'product', purchase.product, 'price_fen', purchase.price_fen));
  end if;
  update purchase_private.orders set status = 'refunded', refund_id = provider_refund, refunded_at = clock_timestamp()
    where id = purchase.id returning * into purchase;
  return purchase_private.order_view(purchase);
end;
$$;

create function public.workbench_purchase_order_backend(p_secret text, p_action text, p_args jsonb)
returns jsonb language sql security invoker set search_path = '' as $$
  select purchase_private.order_backend($1, $2, $3);
$$;
revoke all on function purchase_private.order_backend(text, text, jsonb),
  public.workbench_purchase_order_backend(text, text, jsonb) from public, anon, authenticated, service_role;
grant execute on function purchase_private.order_backend(text, text, jsonb),
  public.workbench_purchase_order_backend(text, text, jsonb) to anon, authenticated;

commit;
