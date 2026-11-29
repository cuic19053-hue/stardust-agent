-- A definite rejection is recorded through the existing fenced journal RPC.
-- Make the model step retryable and return an unused trial in the same commit.
create function agent_private.release_rejected_model() returns trigger
language plpgsql security invoker set search_path = '' as $$
declare
  allocation jsonb;
  owner_id uuid;
begin
  delete from agent_private.operations where turn_id = new.turn_id and idx = new.idx;
  if exists (select 1 from agent_private.operations where turn_id = new.turn_id and kind = 'model') then
    return null;
  end if;

  delete from agent_private.operations where turn_id = new.turn_id and kind = 'trial' and status = 'completed'
    returning result into allocation;
  if jsonb_typeof(allocation) = 'number' and allocation::integer >= 0 then
    select t.owner_id into strict owner_id from agent_private.turns t where t.id = new.turn_id;
    perform public.workbench_refund_free_chat(owner_id);
  end if;
  return null;
end $$;
revoke all on function agent_private.release_rejected_model() from public, anon, authenticated;
create trigger release_rejected_model after update on agent_private.operations
for each row when (old.status = 'started' and new.status = 'completed' and new.kind = 'model'
                   and new.result->>'type' = 'provider_rejected')
execute function agent_private.release_rejected_model();
