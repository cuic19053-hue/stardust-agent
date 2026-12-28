begin;

-- Existing cards keep their codes and original project-bound redemption path.
alter table purchase_private.single_project_cards
  add column product text not null default 'complete_project'
    check (product in ('complete_project', 'five_projects', 'shared_lifetime'));

create function purchase_private.issue_account_purchase_card(p_product text)
returns text language plpgsql security invoker set search_path = '' as $$
declare
  card_prefix text := case p_product when 'five_projects' then 'SDF-' when 'shared_lifetime' then 'SDL-' end;
  card_code text;
begin
  if card_prefix is null then raise exception 'unknown account card product' using errcode = '22023'; end if;
  card_code := card_prefix || replace(gen_random_uuid()::text, '-', '');
  insert into purchase_private.single_project_cards (code_hash, product)
    values (sha256(convert_to(lower(card_code), 'UTF8')), p_product);
  return card_code;
end;
$$;

create function purchase_private.redeem_account_purchase_card(p_code text)
returns jsonb language plpgsql security definer set search_path = '' as $$
declare
  buyer uuid := auth.uid();
  card purchase_private.single_project_cards%rowtype;
  entitlement purchase_private.entitlements%rowtype;
  event_id text;
  price integer;
begin
  if buyer is null then raise exception 'buyer session required' using errcode = '42501'; end if;
  if p_code is null or p_code !~* '^SD[FL]-[0-9a-f]{32}$' then
    raise exception 'invalid account card' using errcode = '22023';
  end if;
  select * into card from purchase_private.single_project_cards
    where code_hash = sha256(convert_to(lower(p_code), 'UTF8')) for update;
  if not found or card.refunded_at is not null or card.product not in ('five_projects', 'shared_lifetime') then
    raise exception 'card unavailable' using errcode = 'PT410';
  end if;

  -- Reuse the card-then-buyer lock order used by single-project cards and refunds.
  perform 1 from auth.users where id = buyer for no key update;
  if card.payment_event_id is not null then
    select * into strict entitlement from purchase_private.entitlements
      where payment_event_id = card.payment_event_id;
    if entitlement.buyer_id <> buyer or entitlement.status <> 'active' then
      raise exception 'card unavailable' using errcode = 'PT410';
    end if;
    return jsonb_build_object('product', card.product, 'duplicate', true);
  end if;
  if card.product = 'shared_lifetime' and exists (
    select 1 from purchase_private.entitlements
      where beneficiary_id = buyer and product = 'shared_lifetime' and status = 'active'
  ) then raise exception 'lifetime purchase already active' using errcode = 'PT409'; end if;

  price := case card.product when 'five_projects' then 3990 when 'shared_lifetime' then 19990 end;
  event_id := 'project-card:' || card.id;
  if purchase_private.grant_payment(event_id, buyer, card.product, price, null,
      case when card.product = 'shared_lifetime' then buyer end) <> 'active' then
    raise exception 'card unavailable' using errcode = 'PT410';
  end if;
  update purchase_private.single_project_cards set payment_event_id = event_id where id = card.id;
  return jsonb_build_object('product', card.product, 'duplicate', false);
end;
$$;

create function public.workbench_redeem_account_purchase_card(p_code text)
returns jsonb language sql security invoker set search_path = '' as $$
  select purchase_private.redeem_account_purchase_card($1);
$$;

-- Replace the former single-project implementation with a shared operator
-- operation while preserving its original function signature below.
create function purchase_private.refund_project_card(p_code text, p_refund_reference text)
returns text language plpgsql security invoker set search_path = '' as $$
declare
  card purchase_private.single_project_cards%rowtype;
  buyer uuid;
  confirmed_at timestamptz := clock_timestamp();
begin
  if p_code is null or p_code !~* '^SD[PFL]-[0-9a-f]{32}$'
     or p_refund_reference is null or length(p_refund_reference) not between 1 and 128
     or p_refund_reference <> btrim(p_refund_reference) then
    raise exception 'invalid card or refund reference' using errcode = '22023';
  end if;
  select * into card from purchase_private.single_project_cards
    where code_hash = sha256(convert_to(lower(p_code), 'UTF8')) for update;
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

create or replace function purchase_private.refund_single_project_card(p_code text, p_refund_reference text)
returns text language plpgsql security invoker set search_path = '' as $$
begin
  if p_code is null or p_code !~* '^SDP-[0-9a-f]{32}$' then
    raise exception 'invalid single-project card' using errcode = '22023';
  end if;
  return purchase_private.refund_project_card(p_code, p_refund_reference);
end;
$$;

revoke all on function purchase_private.issue_account_purchase_card(text),
  purchase_private.refund_project_card(text, text),
  purchase_private.redeem_account_purchase_card(text),
  public.workbench_redeem_account_purchase_card(text) from public, anon, authenticated, service_role;
grant execute on function purchase_private.redeem_account_purchase_card(text),
  public.workbench_redeem_account_purchase_card(text) to authenticated;

commit;
