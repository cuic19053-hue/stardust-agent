-- Private storage only. No public API or payment activation is created here.
begin;
create schema purchase_private;
revoke all on schema purchase_private from public, anon, authenticated;

create table purchase_private.entitlements (
  payment_event_id text primary key check (length(payment_event_id) between 1 and 200),
  buyer_id uuid not null references auth.users(id),
  beneficiary_id uuid not null references auth.users(id),
  product text not null,
  price_fen integer not null,
  project_id text,
  status text not null default 'active' check (status in ('active', 'revoked')),
  created_at timestamptz not null default now(),
  check (
    (product = 'complete_project' and price_fen = 990 and buyer_id = beneficiary_id
      and project_id is not null and length(project_id) between 1 and 128)
    or
    (product = 'shared_lifetime' and price_fen = 19990 and project_id is null)
  )
);
create index purchase_entitlements_buyer_idx on purchase_private.entitlements(buyer_id, product, status);
create unique index purchase_entitlements_active_project_idx
  on purchase_private.entitlements(beneficiary_id, project_id)
  where product = 'complete_project' and status = 'active';
alter table purchase_private.entitlements enable row level security;
revoke all on purchase_private.entitlements from public, anon, authenticated;

-- Internal predicate only: the payment integration must separately verify the
-- payment and project ownership before creating an entitlement.
create function purchase_private.can_generate(p_account uuid, p_project text)
returns boolean language sql stable security invoker set search_path = '' as $$
  select exists (
    select 1 from purchase_private.entitlements e
    where e.beneficiary_id = p_account and e.status = 'active'
      and (e.product = 'shared_lifetime'
        or (e.product = 'complete_project' and e.project_id = p_project))
  )
$$;
revoke all on function purchase_private.can_generate(uuid, text) from public, anon, authenticated;
commit;
