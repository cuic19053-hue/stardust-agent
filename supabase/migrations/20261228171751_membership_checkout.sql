begin;

create table purchase_private.membership_runtime (
    singleton boolean primary key default true check (singleton),
    enabled boolean not null default false,
    trial_daily_micro_cny bigint not null default 5000000 check (trial_daily_micro_cny >= 0)
);
insert into purchase_private.membership_runtime default values;
alter table purchase_private.membership_runtime enable row level security;
revoke all on purchase_private.membership_runtime from public, anon, authenticated, service_role;

create function purchase_private.membership_enforced()
returns boolean language sql stable security invoker set search_path='' as $$
    select enabled from purchase_private.membership_runtime where singleton;
$$;
revoke all on function purchase_private.membership_enforced() from public, anon, authenticated, service_role;

create or replace function purchase_private.buyer_state(p_project_id text)
returns jsonb language sql stable security definer set search_path='' as $$
    with member as (
        select purchase_private.state($1) as account,
            exists (
                select 1 from purchase_private.entitlements
                where buyer_id = auth.uid() and product = 'five_projects' and status = 'active'
            ) as five_projects,
            exists (
                select 1 from purchase_private.entitlements
                where buyer_id = auth.uid() and product = 'complete_project' and status = 'active'
            ) as single_project
    )
    select account || jsonb_build_object(
        'five_projects_purchased', five_projects,
        'membership_tier', case
            when (account->>'lifetime_purchased')::boolean then 'shared_lifetime'
            when five_projects then 'five_projects'
            when single_project then 'complete_project'
            else 'trial'
        end
    ) from member;
$$;

create function purchase_private.project_admission(p_project_id text)
returns boolean language plpgsql stable security definer set search_path='' as $$
declare
    rights jsonb;
begin
    rights := purchase_private.state(p_project_id);
    if p_project_id is null then
        raise exception 'project required' using errcode='22023';
    end if;
    return not purchase_private.membership_enforced()
        or (rights->>'project_covered')::boolean
        or (rights->>'available_projects')::integer > 0;
end;
$$;

create function public.workbench_membership_project_admission(p_project_id text)
returns boolean language sql stable security invoker set search_path='' as $$
    select purchase_private.project_admission($1);
$$;
revoke all on function purchase_private.project_admission(text),
    public.workbench_membership_project_admission(text) from public, anon, authenticated, service_role;
grant execute on function purchase_private.project_admission(text),
    public.workbench_membership_project_admission(text) to authenticated;

-- Worker and image reservations already share this function. Serialize its
-- entitlement decision with the same buyer lock used by a confirmed refund.
create or replace function purchase_private.reserve_project_usage(
    p_owner uuid, p_project text, p_request text, p_model text, p_hold bigint, p_key bigint
) returns jsonb language plpgsql security invoker set search_path='' as $$
declare
    covered boolean;
    inserted uuid;
begin
    if p_owner is null or p_owner is distinct from auth.uid() then
        raise exception 'project meter identity mismatch' using errcode='42501';
    end if;
    perform 1 from auth.users where id = p_owner for no key update;
    covered := purchase_private.can_generate(p_owner, p_project);
    if not covered and exists (
        select 1 from purchase_private.entitlements
        where beneficiary_id = p_owner and product = 'five_projects' and status = 'active'
    ) then
        covered := (purchase_private.bind_project(p_project)->>'project_covered')::boolean;
    end if;
    if not covered then
        if purchase_private.membership_enforced() then
            raise exception 'project entitlement required' using errcode='PT402';
        end if;
        return public.workbench_reserve_usage(p_owner, p_request, p_model, p_hold, p_key);
    end if;

    insert into public.workbench_usage_events
        (user_id, request_id, model, reserved_micro_cny, api_key_id, purchase_project_id)
    values (p_owner, p_request, p_model, p_hold, p_key, p_project)
    on conflict (request_id) do nothing returning id into inserted;
    if inserted is null then
        raise exception 'model request already reserved' using errcode='PT409';
    end if;
    return jsonb_build_object('status', 'reserved', 'duplicate', false, 'reservation_id', inserted,
        'purchase_covered', true);
end;
$$;

create function purchase_private.reserve_text(
    p_secret text, p_project_id text, p_request_id text, p_model text, p_api_key_id bigint
) returns jsonb language plpgsql security definer set search_path='' as $$
declare owner uuid := auth.uid();
begin
    if owner is null or not material_private.java_submission_authorized(p_secret) then
        raise exception 'meter capability required' using errcode='42501';
    end if;
    if p_request_id is null or p_request_id !~ '^o2x1_[a-f0-9]{32}$'
        or p_model is null or p_model not in ('deepseek-v4-flash', 'deepseek-v4.1-flash')
        or p_api_key_id is null or p_api_key_id <= 0 then
        raise exception 'invalid text reservation' using errcode='22023';
    end if;
    if not exists (select 1 from public.projects where id=p_project_id and owner_id=owner) then
        raise exception 'project not found' using errcode='PT404';
    end if;
    return purchase_private.reserve_project_usage(owner, p_project_id, p_request_id, p_model, 200000, p_api_key_id);
end;
$$;

create function public.workbench_reserve_project_text(
    p_server_secret text, p_project_id text, p_request_id text, p_model text, p_api_key_id bigint
) returns jsonb language sql security invoker set search_path='' as $$
    select purchase_private.reserve_text($1, $2, $3, $4, $5);
$$;
revoke all on function purchase_private.reserve_text(text,text,text,text,bigint),
    public.workbench_reserve_project_text(text,text,text,text,bigint) from public, anon, authenticated, service_role;
grant execute on function purchase_private.reserve_text(text,text,text,text,bigint),
    public.workbench_reserve_project_text(text,text,text,text,bigint) to authenticated;

-- A paid provider request reserves its trial cost ceiling before dispatch. The
-- daily ceiling is conservative and retains unknown upstream attempts.
create table purchase_private.trial_budget_days (
    budget_day date primary key,
    allocated_micro_cny bigint not null default 0 check (allocated_micro_cny >= 0)
);
alter table purchase_private.trial_budget_days enable row level security;
revoke all on purchase_private.trial_budget_days from public, anon, authenticated, service_role;

alter table material_private.user_trial_receipts
    add column budget_day date references purchase_private.trial_budget_days(budget_day),
    add column admitted_at timestamptz,
    add column finished_at timestamptz;

create index membership_trial_receipts_active on material_private.user_trial_receipts(owner_id, admitted_at)
    where finished_at is null and budget_day is not null;

create function purchase_private.release_trial_budget()
returns trigger language plpgsql security definer set search_path='' as $$
begin
    update purchase_private.trial_budget_days set allocated_micro_cny=allocated_micro_cny-200000
        where budget_day=new.budget_day;
    new.finished_at := coalesce(new.finished_at, clock_timestamp());
    return new;
end;
$$;
revoke all on function purchase_private.release_trial_budget() from public, anon, authenticated, service_role;
create trigger membership_trial_release_budget before update of refunded_remaining
    on material_private.user_trial_receipts for each row
    when (old.refunded_remaining is null and new.refunded_remaining is not null and new.budget_day is not null)
    execute function purchase_private.release_trial_budget();

create or replace function material_private.refund_trial_once(owner uuid, operation uuid)
returns integer language plpgsql security invoker set search_path='' as $$
declare receipt material_private.user_trial_receipts%rowtype;
begin
    perform 1 from auth.users where id=owner for no key update;
    select * into receipt from material_private.user_trial_receipts
        where owner_id=owner and operation_id=operation for update;
    if not found or coalesce(receipt.consumed_remaining,-1)<0 then
        raise exception 'trial allocation unavailable' using errcode='PT409';
    end if;
    if receipt.refunded_remaining is null then
        receipt.refunded_remaining := public.workbench_refund_free_chat(owner);
        update material_private.user_trial_receipts set refunded_remaining=receipt.refunded_remaining
            where owner_id=owner and operation_id=operation;
    end if;
    return receipt.refunded_remaining;
end;
$$;

create or replace function public.workbench_java_trial(p_operation_id uuid, p_refund boolean, p_server_secret text)
returns integer language plpgsql security definer set search_path='' as $$
declare
    owner uuid := auth.uid();
    receipt material_private.user_trial_receipts%rowtype;
    today date := (clock_timestamp() at time zone 'Asia/Shanghai')::date;
    trial_limit bigint;
    remaining integer;
    ceiling constant bigint := 200000;
begin
    if owner is null or not material_private.java_submission_authorized(p_server_secret) then
        raise exception 'authorization required' using errcode='42501';
    end if;
    if p_operation_id is null or p_refund is null then
        raise exception 'missing trial operation' using errcode='22023';
    end if;
    perform 1 from auth.users where id=owner for no key update;

    if p_refund then
        perform material_private.require_innovation_execute('public.workbench_backend_refund_free_chat(uuid,text)');
        return material_private.refund_trial_once(owner,p_operation_id);
    end if;

    perform material_private.require_innovation_execute('public.workbench_backend_consume_free_chat(uuid,text)');
    select * into receipt from material_private.user_trial_receipts
        where owner_id=owner and operation_id=p_operation_id for update;
    if found and receipt.refunded_remaining is not null then
        raise exception 'trial allocation released' using errcode='PT409';
    end if;
    if receipt.consumed_remaining is not null then
        if purchase_private.membership_enforced() and receipt.budget_day is null then
            return -1;
        end if;
        return receipt.consumed_remaining;
    end if;
    if purchase_private.membership_enforced() then
        if exists (
            select 1 from material_private.user_trial_receipts
            where owner_id=owner and budget_day is not null and finished_at is null
                and admitted_at > clock_timestamp() - interval '2 minutes'
        ) then return -1; end if;
        select trial_daily_micro_cny into strict trial_limit
            from purchase_private.membership_runtime where singleton;
        insert into purchase_private.trial_budget_days(budget_day) values(today) on conflict do nothing;
        update purchase_private.trial_budget_days set allocated_micro_cny = allocated_micro_cny + ceiling
            where budget_day=today and allocated_micro_cny <= trial_limit - ceiling;
        if not found then return -1; end if;
    else
        today := null;
    end if;

    remaining := public.workbench_consume_free_chat(owner);
    if remaining < 0 and today is not null then
        update purchase_private.trial_budget_days set allocated_micro_cny=allocated_micro_cny-ceiling
            where budget_day=today;
        today := null;
    end if;
    insert into material_private.user_trial_receipts(owner_id,operation_id,consumed_remaining,budget_day,admitted_at)
        values(owner,p_operation_id,remaining,today,clock_timestamp())
        on conflict(owner_id,operation_id) do update
        set consumed_remaining=excluded.consumed_remaining,budget_day=excluded.budget_day,admitted_at=excluded.admitted_at;
    return remaining;
end;
$$;

create function purchase_private.finish_trial(p_operation_id uuid,p_secret text)
returns boolean language plpgsql security definer set search_path='' as $$
begin
    if auth.uid() is null or not material_private.java_submission_authorized(p_secret) then
        raise exception 'trial capability required' using errcode='42501';
    end if;
    update material_private.user_trial_receipts set finished_at=coalesce(finished_at,clock_timestamp())
        where owner_id=auth.uid() and operation_id=p_operation_id and budget_day is not null;
    return found;
end;
$$;

create function public.workbench_membership_finish_trial(p_operation_id uuid,p_server_secret text)
returns boolean language sql security invoker set search_path='' as $$
    select purchase_private.finish_trial($1, $2);
$$;
revoke all on function purchase_private.finish_trial(uuid,text),
    public.workbench_membership_finish_trial(uuid,text) from public, anon, authenticated, service_role;
grant execute on function purchase_private.finish_trial(uuid,text),
    public.workbench_membership_finish_trial(uuid,text) to authenticated;

commit;
