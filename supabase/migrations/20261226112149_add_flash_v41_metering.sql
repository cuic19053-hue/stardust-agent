-- Add the new text model without changing old reservations, tariffs, or ACLs.
-- Refuse to modify unexpected function bodies so deployment fails closed.
begin;
set local search_path = pg_catalog;
do $migration$
declare
  routine regprocedure;
  definition text;
  marker text;
  replacement text;
  entry record;
begin
  for entry in select * from (values
    ('material_private.worker_rpc(text,text,jsonb)',
     'model not in (''deepseek-v4-flash'',''gpt-image-2'')',
     'model not in (''deepseek-v4-flash'',''deepseek-v4.1-flash'',''gpt-image-2'')'),
    ('material_private.worker_rpc(text,text,jsonb)',
     'model<>''deepseek-v4-flash''',
     'model not in (''deepseek-v4-flash'',''deepseek-v4.1-flash'')'),
    ('material_private.record_model_interaction(text,text,text,text,text,text,text,text,text)',
     'p_model not in (''deepseek-v4-flash'',''gpt-image-2'')',
     'p_model not in (''deepseek-v4-flash'',''deepseek-v4.1-flash'',''gpt-image-2'')'),
    ('material_private.record_model_interaction(text,text,text,text,text,text,text,text,text)',
     'p_model<>''deepseek-v4-flash''',
     'p_model not in (''deepseek-v4-flash'',''deepseek-v4.1-flash'')'),
    ('material_private.java_worker_meter(text,text,text,jsonb)',
     'and model=''deepseek-v4-flash'') or',
     'and model in (''deepseek-v4-flash'',''deepseek-v4.1-flash'')) or')
  ) as changes(signature, old_text, new_text)
  loop
    routine := entry.signature::regprocedure;
    select pg_get_functiondef(oid) into strict definition
      from pg_proc where oid = routine and prosecdef and proconfig = array['search_path=""'];
    marker := entry.old_text;
    replacement := entry.new_text;
    if (length(definition) - length(replace(definition, marker, ''))) / length(marker) <> 1 then
      raise exception 'Unexpected function definition for %', entry.signature;
    end if;
    execute replace(definition, marker, replacement);
  end loop;
end $migration$;
commit;
