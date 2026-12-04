-- Preserve the existing server-only RPC and its authenticated capability wrapper.
create or replace function public.workbench_begin_card_redemption(
  p_user_id uuid,
  p_code_hash bytea,
  p_code_ciphertext bytea
) returns jsonb
language plpgsql
security definer
set search_path = pg_catalog, public
as $$
declare
  v_intent public.workbench_card_redemptions%rowtype;
  v_recent_count integer;
begin
  if p_user_id is null or p_code_hash is null or octet_length(p_code_hash) <> 32 then
    raise exception 'invalid redemption request' using errcode = '22023';
  end if;

  -- Without ciphertext the application is only checking the caller's prior
  -- submission. This path creates no intent and consumes no hourly allowance.
  if p_code_ciphertext is null then
    return coalesce((
      select jsonb_build_object('intent_id', id, 'status', status,
                                'safe_message', safe_message, 'duplicate', true)
      from public.workbench_card_redemptions
      where user_id = p_user_id and code_hash = p_code_hash
    ), '{}'::jsonb);
  end if;

  -- Serialize per-user card submissions so concurrent requests cannot bypass
  -- the hourly guard. Duplicate submissions are returned without re-counting.
  perform pg_advisory_xact_lock(hashtextextended(p_user_id::text, 0));

  select * into v_intent
  from public.workbench_card_redemptions
  where code_hash = p_code_hash;
  if found then
    if v_intent.user_id <> p_user_id then
      raise exception 'card already claimed' using errcode = '23505';
    end if;
    return jsonb_build_object(
      'intent_id', v_intent.id,
      'status', v_intent.status,
      'face_value_micro_cny', v_intent.face_value_micro_cny,
      'duplicate', true
    );
  end if;

  select count(*) into v_recent_count
  from public.workbench_card_redemptions
  where user_id = p_user_id and created_at >= now() - interval '1 hour';
  if v_recent_count >= 10 then
    raise exception 'card redemption rate limit exceeded' using errcode = '54000';
  end if;

  insert into public.workbench_card_redemptions(user_id, code_hash, code_ciphertext)
  values (p_user_id, p_code_hash, p_code_ciphertext)
  returning * into v_intent;

  return jsonb_build_object(
    'intent_id', v_intent.id,
    'status', v_intent.status,
    'face_value_micro_cny', v_intent.face_value_micro_cny,
    'duplicate', false
  );
end;
$$;
