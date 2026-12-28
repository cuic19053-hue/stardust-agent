begin;

create table purchase_private.single_project_cards (
  id uuid primary key default gen_random_uuid(),
  code_hash bytea not null unique check (octet_length(code_hash) = 32),
  payment_event_id text unique references purchase_private.entitlements(payment_event_id),
  refund_reference text unique,
  refunded_at timestamptz,
  check ((refund_reference is null) = (refunded_at is null))
);
alter table purchase_private.single_project_cards enable row level security;
revoke all on purchase_private.single_project_cards from public, anon, authenticated, service_role;

-- Only a database operator can issue stock. Save the returned code for import
-- into the storefront. The database keeps only its digest.
create function purchase_private.issue_single_project_card()
returns text language plpgsql security invoker set search_path = '' as $$
declare
  card_code text := 'SDP-' || replace(gen_random_uuid()::text, '-', '');
begin
  insert into purchase_private.single_project_cards (code_hash)
    values (sha256(convert_to(lower(card_code), 'UTF8')));
  return card_code;
end;
$$;

create function purchase_private.redeem_single_project_card(p_code text, p_project_id text)
returns jsonb language plpgsql security definer set search_path = '' as $$
declare
  buyer uuid := auth.uid();
  card purchase_private.single_project_cards%rowtype;
  entitlement purchase_private.entitlements%rowtype;
  event_id text;
begin
  if buyer is null then raise exception 'buyer session required' using errcode = '42501'; end if;
  if p_code is null or p_code !~* '^SDP-[0-9a-f]{32}$'
     or p_project_id is null or p_project_id !~ '^[A-Za-z0-9_-]{1,128}$' then
    raise exception 'invalid card or project' using errcode = '22023';
  end if;

  select * into card from purchase_private.single_project_cards
    where code_hash = sha256(convert_to(lower(p_code), 'UTF8')) for update;
  if not found or card.refunded_at is not null then
    raise exception 'card unavailable' using errcode = 'PT410';
  end if;

  -- Both redemption and refund lock the card first, then the buyer. The
  -- buyer lock also serializes with the existing payment and binding flows.
  perform 1 from auth.users where id = buyer for no key update;
  perform 1 from public.projects where id = p_project_id and owner_id = buyer for share;
  if not found then raise exception 'project not found' using errcode = 'PT404'; end if;
  if card.payment_event_id is not null then
    select * into strict entitlement from purchase_private.entitlements
      where payment_event_id = card.payment_event_id;
    if entitlement.buyer_id <> buyer or entitlement.status <> 'active' then
      raise exception 'card unavailable' using errcode = 'PT410';
    end if;
    if entitlement.project_id <> p_project_id then
      raise exception 'card already bound' using errcode = 'PT409';
    end if;
    return jsonb_build_object('project_id', p_project_id, 'duplicate', true);
  end if;
  if purchase_private.can_generate(buyer, p_project_id) then
    raise exception 'project already covered' using errcode = 'PT409';
  end if;

  event_id := 'project-card:' || card.id;
  if purchase_private.grant_payment(event_id, buyer, 'complete_project', 990, p_project_id, null) <> 'active' then
    raise exception 'card unavailable' using errcode = 'PT410';
  end if;
  update purchase_private.single_project_cards set payment_event_id = event_id where id = card.id;
  return jsonb_build_object('project_id', p_project_id, 'duplicate', false);
end;
$$;

create function public.workbench_redeem_single_project_card(p_code text, p_project_id text)
returns jsonb language sql security invoker set search_path = '' as $$
  select purchase_private.redeem_single_project_card($1, $2);
$$;

-- Record a verified full refund from the storefront. The reference is stable
-- across retries. A refund can also invalidate a card that was never redeemed.
create function purchase_private.refund_single_project_card(p_code text, p_refund_reference text)
returns text language plpgsql security invoker set search_path = '' as $$
declare
  card purchase_private.single_project_cards%rowtype;
  buyer uuid;
  confirmed_at timestamptz := clock_timestamp();
begin
  if p_code is null or p_code !~* '^SDP-[0-9a-f]{32}$'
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

revoke all on function purchase_private.issue_single_project_card(),
  purchase_private.refund_single_project_card(text, text),
  purchase_private.redeem_single_project_card(text, text),
  public.workbench_redeem_single_project_card(text, text) from public, anon, authenticated, service_role;
grant execute on function purchase_private.redeem_single_project_card(text, text),
  public.workbench_redeem_single_project_card(text, text) to authenticated;

commit;
