-- Resolve the two private entry points when the migration is applied. At call
-- time the signed-in role still needs EXECUTE on each underlying function.
create or replace function public.proposal_agent_turn(
  p_secret text, p_action text, p_args jsonb default '{}'::jsonb
) returns jsonb
language sql security invoker set search_path = ''
return agent_private.api(p_secret, p_action, p_args);

create or replace function public.proposal_review_api(
  p_action text, p_args jsonb, p_secret text default null
) returns jsonb
language sql security invoker set search_path = ''
return review_private.user_api(p_action, p_args, p_secret);

-- Remove the previous dispatchers retained during the two-project rollout.
drop function if exists agent_private.pre_dispatch_check_20261130(text,text,jsonb);
drop function if exists review_private.pre_dispatch_check_20261130(text,jsonb,text);
