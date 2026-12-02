-- Keep one reservation and one job call slot across both provider attempts.
alter table public.workbench_usage_events add column direct_fallback boolean not null default false,
  add constraint workbench_direct_receipt check (not direct_fallback or
    (api_key_id is null and model='deepseek-v4-flash' and
     (status not in ('settled','needs_review') or
      coalesce(provider_request_id,'') ~ '^deepseek_[A-Za-z0-9_-]{1,100}$')));

create function public.workbench_switch_to_direct(
  p_server_secret text, p_owner uuid, p_request text, p_key bigint,
  p_kind text, p_job text, p_lease text
) returns boolean language plpgsql security definer set search_path='' as $$
begin
  perform public.workbench_check_backend(p_server_secret);
  if p_kind='material' then
    perform 1 from public.material_jobs where id=p_job and owner_id=p_owner and trusted_submission
      and calls ? p_request and status='running' and lease=p_lease and lease_until>=clock_timestamp()
      for update;
    if not found then return false; end if;
  elsif p_kind='review' then
    perform 1 from review_private.runs where id=p_job and owner_id=p_owner and usage_request_id=p_request
      and status='running' and lease=p_lease and lease_until>=clock_timestamp() for update;
    if not found then return false; end if;
  elsif p_kind is distinct from '' then
    return false;
  end if;
  update public.workbench_usage_events set api_key_id=null, direct_fallback=true
    where request_id=p_request and user_id=p_owner and api_key_id=p_key and p_key>0
      and model='deepseek-v4-flash' and status='reserved' and not direct_fallback;
  return found;
end $$;
revoke all on function public.workbench_switch_to_direct(text,uuid,text,bigint,text,text,text) from public;
grant execute on function public.workbench_switch_to_direct(text,uuid,text,bigint,text,text,text) to anon,authenticated,service_role;
