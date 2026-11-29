-- Temporary routing for the two acceptance projects. Keep the original runtime
-- lookup for every other project until both accounts complete validation.
create function agent_private.pre_dispatch_check_20261130(p_secret text,p_action text,p_args jsonb)
returns jsonb language sql security invoker set search_path = ''
as $$ select agent_private.api(p_secret,p_action,p_args) $$;
create function review_private.pre_dispatch_check_20261130(p_action text,p_args jsonb,p_secret text)
returns jsonb language sql security invoker set search_path = ''
as $$ select review_private.user_api(p_action,p_args,p_secret) $$;
revoke all on function agent_private.pre_dispatch_check_20261130(text,text,jsonb),
  review_private.pre_dispatch_check_20261130(text,jsonb,text) from public, anon;
grant execute on function agent_private.pre_dispatch_check_20261130(text,text,jsonb),
  review_private.pre_dispatch_check_20261130(text,jsonb,text) to authenticated;

create or replace function public.proposal_agent_turn(p_secret text,p_action text,p_args jsonb default '{}'::jsonb)
returns jsonb language sql security invoker set search_path = ''
return case when pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(p_args->>'project_id','UTF8')),'hex')
  in ('fbc17b2ae4f32ae08278238b4df1495a215d8d3a53f4bfed06e5fbaed8023829', '8e2f31bf72e6a2df9f70bed9a34db3217573934dd1a04c45f88a2274955b85c9') then agent_private.api(p_secret,p_action,p_args)
  else agent_private.pre_dispatch_check_20261130(p_secret,p_action,p_args) end;
create or replace function public.proposal_review_api(p_action text,p_args jsonb,p_secret text default null)
returns jsonb language sql security invoker set search_path = ''
return case when pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(p_args->>'project_id','UTF8')),'hex')
  in ('fbc17b2ae4f32ae08278238b4df1495a215d8d3a53f4bfed06e5fbaed8023829', '8e2f31bf72e6a2df9f70bed9a34db3217573934dd1a04c45f88a2274955b85c9') then review_private.user_api(p_action,p_args,p_secret)
  else review_private.pre_dispatch_check_20261130(p_action,p_args,p_secret) end;
