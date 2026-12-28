begin;

create table purchase_private.storefront_orders (
  order_no text primary key check (order_no ~ '^[A-Za-z0-9_-]{1,128}$'),
  event_id text not null unique,
  payment_id text not null unique,
  product_key text not null,
  plan_key text not null,
  product text not null,
  paid_fen integer not null,
  card_id uuid unique references purchase_private.single_project_cards(id),
  encrypted_code text,
  accepted_at timestamptz not null default clock_timestamp(),
  refund_reference text unique,
  refunded_at timestamptz,
  check (refunded_at is not null or (card_id is null) = (encrypted_code is null)),
  check ((refund_reference is null) = (refunded_at is null))
);
alter table purchase_private.storefront_orders enable row level security;
revoke all on purchase_private.storefront_orders from public, anon, authenticated, service_role;

create function purchase_private.refund_project_card_id(p_card_id uuid, p_refund_reference text)
returns text language plpgsql security invoker set search_path = '' as $$
declare
  card purchase_private.single_project_cards%rowtype;
  buyer uuid;
  confirmed_at timestamptz := clock_timestamp();
begin
  if p_card_id is null
     or p_refund_reference is null or length(p_refund_reference) not between 1 and 128
     or p_refund_reference <> btrim(p_refund_reference) then
    raise exception 'invalid card or refund reference' using errcode = '22023';
  end if;
  select * into card from purchase_private.single_project_cards
    where id = p_card_id for update;
  if not found then raise exception 'card not found' using errcode = 'PT404'; end if;
  if card.refund_reference is not null then
    if card.refund_reference <> p_refund_reference then
      raise exception 'card already refunded with another reference' using errcode = 'PT409';
    end if;
    return 'refunded';
  end if;
  if card.payment_event_id is not null then
    select buyer_id into strict buyer from purchase_private.entitlements
      where payment_event_id = card.payment_event_id;
    perform 1 from auth.users where id = buyer for no key update;
    update purchase_private.entitlements set
      status = 'revoked', refund_event_id = 'project-card:' || p_refund_reference, revoked_at = confirmed_at
      where payment_event_id = card.payment_event_id and status = 'active';
    if not found then raise exception 'card entitlement already revoked' using errcode = 'PT409'; end if;
  end if;
  update purchase_private.single_project_cards
    set refund_reference = p_refund_reference, refunded_at = confirmed_at where id = card.id;
  return 'refunded';
end;
$$;

create or replace function purchase_private.refund_project_card(p_code text, p_refund_reference text)
returns text language plpgsql security invoker set search_path='' as $$
declare
  card_id uuid;
begin
  if p_code is null or p_code !~* '^SD[PFL]-[0-9a-f]{32}$' then
    raise exception 'invalid card' using errcode='22023';
  end if;
  select id into card_id from purchase_private.single_project_cards
    where code_hash=sha256(convert_to(lower(p_code), 'UTF8'));
  if not found then raise exception 'card not found' using errcode='PT404'; end if;
  return purchase_private.refund_project_card_id(card_id,p_refund_reference);
end;
$$;

-- The operator verifies a full, completed provider refund before using the provider's receipt ID.
create function purchase_private.refund_storefront_order(p_order_no text, p_payment_id text,
    p_refund_reference text, p_amount_fen integer)
returns text language plpgsql security invoker set search_path='' as $$
declare
  receipt purchase_private.storefront_orders%rowtype;
begin
  select * into receipt from purchase_private.storefront_orders where order_no=p_order_no for update;
  if not found then raise exception 'order not found' using errcode='PT404'; end if;
  if receipt.payment_id is distinct from p_payment_id or receipt.paid_fen is distinct from p_amount_fen
      or p_refund_reference is null or p_refund_reference !~ '^[A-Za-z0-9_-]{1,128}$' then
    raise exception 'refund does not match verified payment' using errcode='PT409';
  end if;
  if receipt.refund_reference is not null then
    if receipt.refund_reference <> p_refund_reference then
      raise exception 'order already refunded with another reference' using errcode='PT409';
    end if;
    return 'refunded';
  end if;
  if receipt.card_id is not null then
    perform purchase_private.refund_project_card_id(receipt.card_id,p_refund_reference);
  end if;
  update purchase_private.storefront_orders set refund_reference=p_refund_reference,
    refunded_at=clock_timestamp(), encrypted_code=null where order_no=p_order_no;
  return 'refunded';
end;
$$;

create function purchase_private.storefront_backend(p_secret text,p_action text,p_args jsonb)
returns jsonb language plpgsql security definer set search_path='' as $$
declare
  ref text := p_args->>'order_no';
  sku text := p_args->>'product_key';
  plan text := p_args->>'plan_key';
  eid text := p_args->>'event_id';
  pid text := p_args->>'payment_id';
  digest text := p_args->>'code_hash';
  encrypted text := p_args->>'encrypted_code';
  expected_product text;
  expected_fen integer;
  receipt purchase_private.storefront_orders%rowtype;
  new_card uuid;
begin
  perform purchase_private.backend_action(p_secret,'check','{}'::jsonb);
  if ref is null or ref !~ '^[A-Za-z0-9_-]{1,128}$'
     or plan is null or plan !~ '^[A-Za-z0-9_-]{1,128}$' then
    raise exception 'invalid storefront order' using errcode='22023';
  end if;
  select product,amount_fen into expected_product,expected_fen from (values
    ('u5gPOyZQ','complete_project',990),('uNLUlU2Qg','five_projects',3990),('u8U19I5T7','shared_lifetime',19990)
  ) as products(product_key,product,amount_fen) where product_key=sku;
  if not found then raise exception 'unknown storefront product' using errcode='22023'; end if;

  if p_action='paid' then
    if eid is null or eid !~ '^[A-Za-z0-9_-]{1,128}$' or pid is null or pid !~ '^[A-Za-z0-9_-]{1,128}$'
        or (p_args->>'currency') is distinct from 'CNY'
        or p_args->'amount_fen' is distinct from to_jsonb(expected_fen) then
      raise exception 'storefront payment does not match product' using errcode='PT409';
    end if;
    insert into purchase_private.storefront_orders(order_no,event_id,payment_id,product_key,plan_key,product,paid_fen)
      values(ref,eid,pid,sku,plan,expected_product,expected_fen)
      on conflict(order_no) do nothing;
  elsif p_action is distinct from 'issue' then
    raise exception 'invalid storefront action' using errcode='22023';
  end if;

  select * into receipt from purchase_private.storefront_orders where order_no=ref for update;
  if not found then
    return jsonb_build_object('status','awaiting_payment');
  end if;
  if receipt.product_key <> sku or receipt.plan_key <> plan then
    raise exception 'storefront product or plan mismatch' using errcode='PT409';
  end if;
  if p_action='paid' then
    if receipt.payment_id <> pid then
      raise exception 'conflicting payment reference' using errcode='PT409';
    end if;
    return jsonb_build_object('status','recorded');
  end if;
  if receipt.refunded_at is not null then return jsonb_build_object('status','refunded'); end if;
  if receipt.card_id is not null then
    if exists(select 1 from purchase_private.single_project_cards where id=receipt.card_id and refunded_at is not null) then
      return jsonb_build_object('status','refunded');
    end if;
    return jsonb_build_object('status','issued','encrypted_code',receipt.encrypted_code);
  end if;
  if digest is null or digest !~ '^[a-f0-9]{64}$' or encrypted is null
      or length(encrypted) not between 80 and 256 or encrypted !~ '^[A-Za-z0-9_-]+$' then
    raise exception 'invalid encrypted storefront card' using errcode='22023';
  end if;
  insert into purchase_private.single_project_cards(code_hash,product)
    values(decode(digest,'hex'),expected_product) returning id into new_card;
  update purchase_private.storefront_orders set card_id=new_card,encrypted_code=encrypted where order_no=ref;
  return jsonb_build_object('status','issued','encrypted_code',encrypted);
exception when unique_violation then
  raise exception 'conflicting storefront receipt' using errcode='PT409';
end;
$$;

create function public.workbench_storefront_backend(p_secret text,p_action text,p_args jsonb)
returns jsonb language sql security invoker set search_path='' as $$
  select purchase_private.storefront_backend($1,$2,$3);
$$;

revoke all on function purchase_private.refund_project_card_id(uuid,text),
  purchase_private.refund_storefront_order(text,text,text,integer),
  purchase_private.storefront_backend(text,text,jsonb), public.workbench_storefront_backend(text,text,jsonb)
  from public, anon, authenticated, service_role;
grant execute on function purchase_private.storefront_backend(text,text,jsonb),
  public.workbench_storefront_backend(text,text,jsonb) to anon;

commit;
