-- Roll out session forwarding and the compact voucher response readers first.
-- Keep the public switch signature and its EXECUTE grant as the worker kill switch.
begin;
set local lock_timeout = '3s';

create function material_private.switch_user_to_direct(
  p_secret text, p_owner uuid, p_request text, p_key bigint
) returns boolean language plpgsql security definer set search_path='' as $$
begin
  perform material_private.require_innovation_execute(
    'public.workbench_switch_to_direct(text,uuid,text,bigint,text,text,text)');
  if auth.uid() is null or p_owner is distinct from auth.uid() then
    raise exception 'owner required' using errcode='42501';
  end if;
  if not coalesce(material_private.java_submission_authorized(p_secret),false) then
    perform public.workbench_check_backend(p_secret);
  end if;
  update public.workbench_usage_events set api_key_id=null, direct_fallback=true
    where request_id=p_request and user_id=p_owner and api_key_id=p_key and p_key>0
      and model='deepseek-v4-flash' and status='reserved' and not direct_fallback;
  return found;
end $$;

create function material_private.switch_task_to_direct(
  p_secret text, p_owner uuid, p_request text, p_key bigint,
  p_kind text, p_job text, p_lease text
) returns boolean language plpgsql security definer set search_path='' as $$
begin
  perform material_private.require_innovation_execute(
    'public.workbench_switch_to_direct(text,uuid,text,bigint,text,text,text)');
  perform public.workbench_check_backend(p_secret);
  if coalesce(p_job,'')='' or coalesce(p_lease,'')='' then
    raise exception 'task lease required' using errcode='42501';
  end if;
  if p_kind='material' then
    if exists(select from material_private.java_submission_capability)
       or exists(select from public.material_jobs where id=p_job and payload->>'business_runtime'='spring-boot') then
      raise exception 'Java material meter required' using errcode='42501';
    end if;
    perform 1 from public.material_jobs where id=p_job and owner_id=p_owner and trusted_submission
      and calls ? p_request and status='running' and lease=p_lease and lease_until>=clock_timestamp()
      for update;
    if not found then return false; end if;
  elsif p_kind='review' then
    perform 1 from review_private.runs where id=p_job and owner_id=p_owner and usage_request_id=p_request
      and status='running' and lease=p_lease and lease_until>=clock_timestamp() for update;
    if not found then return false; end if;
  else
    raise exception 'task scope required' using errcode='42501';
  end if;
  update public.workbench_usage_events set api_key_id=null, direct_fallback=true
    where request_id=p_request and user_id=p_owner and api_key_id=p_key and p_key>0
      and model='deepseek-v4-flash' and status='reserved' and not direct_fallback;
  return found;
end $$;

revoke all on function material_private.switch_user_to_direct(text,uuid,text,bigint),
  material_private.switch_task_to_direct(text,uuid,text,bigint,text,text,text)
  from public,anon,authenticated,service_role;
grant execute on function material_private.switch_user_to_direct(text,uuid,text,bigint) to authenticated;
grant execute on function material_private.switch_task_to_direct(text,uuid,text,bigint,text,text,text) to anon;

create or replace function public.workbench_switch_to_direct(
  p_server_secret text, p_owner uuid, p_request text, p_key bigint,
  p_kind text, p_job text, p_lease text
) returns boolean language plpgsql security invoker set search_path='' as $$
begin
  if p_kind='' and p_job='' and p_lease='' then
    return material_private.switch_user_to_direct(p_server_secret,p_owner,p_request,p_key);
  elsif p_kind in ('material','review') then
    return material_private.switch_task_to_direct(p_server_secret,p_owner,p_request,p_key,p_kind,p_job,p_lease);
  end if;
  raise exception 'invalid switch scope' using errcode='42501';
end $$;

-- Only active vouchers need decryption. An unscoped service client can confirm
-- ownership via its existing read-only, owner-filtered redemption intent lookup.
create or replace function public.workbench_lookup_paired_voucher(p_code_hash bytea)
returns jsonb language plpgsql security definer set search_path='' as $$
declare v public.workbench_vouchers%rowtype;
begin
  if p_code_hash is null or octet_length(p_code_hash) <> 32 then
    raise exception 'invalid voucher digest' using errcode='22023';
  end if;
  select * into v from public.workbench_vouchers where code_hash=p_code_hash;
  if not found then
    raise exception 'voucher not found' using errcode='P0002';
  end if;
  if v.status not in ('active','redeemed') or v.provider_code_ciphertext is null then
    raise exception 'voucher not ready' using errcode='55000';
  end if;
  if v.status='redeemed' then
    return jsonb_build_object('status','redeemed','redeemed_by_me',
      case when auth.uid() is not null then coalesce(v.redeemed_by=auth.uid(),false) end);
  end if;
  return jsonb_build_object('status',v.status,'face_value_micro_cny',v.face_value_micro_cny,
    'provider_code_ciphertext',encode(v.provider_code_ciphertext,'hex'));
end $$;

notify pgrst, 'reload schema';
commit;
