-- Keep pending legacy receipts on their original route. The reserved synthetic
-- key ID flags only new requests that the trusted relay sends to this provider.
begin;
set local lock_timeout = '3s';

alter table public.workbench_usage_events
  add column direct_provider text,
  drop constraint workbench_direct_receipt,
  add constraint workbench_direct_receipt check (
    (direct_provider is null or (direct_provider = 'bailian' and direct_fallback))
    and (not direct_fallback or (
      api_key_id is null and (
        (direct_provider is null and model = 'deepseek-v4-flash'
          and (status not in ('settled','needs_review')
            or coalesce(provider_request_id,'') ~ '^deepseek_[A-Za-z0-9_-]{1,100}$'))
        or (direct_provider is not distinct from 'bailian' and model in ('deepseek-v4-flash','deepseek-v4.1-flash','gpt-image-2')
          and (status not in ('settled','needs_review')
            or coalesce(provider_request_id,'') ~ '^bailian_[A-Za-z0-9_-]{1,100}$'))
      )
    ))
  );

alter table billing_private.direct_receipts drop constraint direct_receipts_provider_id_check,
  add constraint direct_receipts_provider_id_check
    check (provider_id ~ '^(deepseek|bailian)_[A-Za-z0-9_-]{1,100}$');

do $migration$
declare
  entry record;
  definition text;
begin
  for entry in select * from (values
    ('material_private.switch_user_to_direct(text,uuid,text,bigint)',
     $old$set api_key_id=null, direct_fallback=true$old$,
     $new$set api_key_id=null, direct_fallback=true,
      direct_provider=case when p_key=2100000001 then 'bailian' end$new$),
    ('material_private.switch_user_to_direct(text,uuid,text,bigint)',
     $old$and model='deepseek-v4-flash' and status='reserved' and not direct_fallback$old$,
     $new$and (model='deepseek-v4-flash' or (p_key=2100000001
        and model in ('deepseek-v4.1-flash','gpt-image-2')))
      and status='reserved' and not direct_fallback$new$),
    ('material_private.switch_task_to_direct(text,uuid,text,bigint,text,text,text)',
     $old$set api_key_id=null, direct_fallback=true$old$,
     $new$set api_key_id=null, direct_fallback=true,
      direct_provider=case when p_key=2100000001 then 'bailian' end$new$),
    ('material_private.switch_task_to_direct(text,uuid,text,bigint,text,text,text)',
     $old$and model='deepseek-v4-flash' and status='reserved' and not direct_fallback$old$,
     $new$and (model='deepseek-v4-flash' or (p_key=2100000001
        and model in ('deepseek-v4.1-flash','gpt-image-2')))
      and status='reserved' and not direct_fallback$new$),
    ('material_private.java_worker_meter(text,text,text,jsonb)',
     $old$set api_key_id=null,direct_fallback=true$old$,
     $new$set api_key_id=null,direct_fallback=true,
      direct_provider=case when key_id=2100000001 then 'bailian' end$new$),
    ('material_private.java_worker_meter(text,text,text,jsonb)',
     $old$and j.kind in ('section','outline','plan') and public.workbench_usage_events.model='deepseek-v4-flash' and status='reserved' and not direct_fallback$old$,
     $new$and ((j.kind in ('section','outline','plan') and (
        public.workbench_usage_events.model='deepseek-v4-flash'
        or (key_id=2100000001 and public.workbench_usage_events.model='deepseek-v4.1-flash')))
       or (key_id=2100000001 and j.kind='figure' and j.payload->'spec'->>'renderer'='gpt'
         and public.workbench_usage_events.model='gpt-image-2'))
      and status='reserved' and not direct_fallback$new$),
    ('public.workbench_capture_direct_receipt(text,uuid,text,text,bigint,boolean,text,text,text)',
     $old$and model='deepseek-v4-flash' for update;$old$,
     $new$and ((direct_provider is null and model='deepseek-v4-flash'
       and p_provider ~ '^deepseek_[A-Za-z0-9_-]{1,100}$')
      or (direct_provider='bailian' and model in ('deepseek-v4-flash','deepseek-v4.1-flash','gpt-image-2')
       and p_provider ~ '^bailian_[A-Za-z0-9_-]{1,100}$')) for update;$new$)
  ) as patches(signature, old_code, new_code)
  loop
    select pg_get_functiondef(oid) into strict definition from pg_proc
      where oid=entry.signature::regprocedure and prosecdef and proconfig=array['search_path=""'];
    if length(definition)-length(replace(definition, entry.old_code, '')) <> length(entry.old_code) then
      raise exception 'Unexpected billing function definition: %', entry.signature;
    end if;
    execute replace(definition, entry.old_code, entry.new_code);
  end loop;
end
$migration$;

notify pgrst, 'reload schema';
commit;
