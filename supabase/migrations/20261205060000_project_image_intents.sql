-- Preserve the only invocation right and its result independently of project CAS.
begin;
create table material_private.project_image_intents (
  project_id text not null references public.projects(id) on delete cascade,
  owner_id uuid not null,
  request_key text not null,
  prompt_hash text not null,
  image_id text not null default replace(gen_random_uuid()::text,'-',''),
  claimed_at timestamptz not null default clock_timestamp(),
  status text not null default 'claimed' check(status in ('claimed','staged','ready','applied','unfunded','uncertain')),
  preview text,
  mime text,
  content_base64 text,
  primary key (project_id,owner_id,request_key)
);
alter table material_private.project_image_intents enable row level security;
revoke all on material_private.project_image_intents from public,anon,authenticated,service_role;

create function public.direct_project_image(p_secret text, p_project text, p_key text, p_hash text,
                                            p_action text, p_args jsonb)
returns jsonb language plpgsql security definer set search_path='' as $$
declare
  uid uuid := (select auth.uid());
  project public.projects%rowtype;
  intent material_private.project_image_intents%rowtype;
  diagram jsonb;
  result jsonb;
begin
  if not material_private.java_submission_authorized(p_secret) then
    raise exception 'Java admission required' using errcode='42501';
  end if;
  if p_key is null or p_key !~ '^[A-Za-z0-9_.-]{1,120}$' or p_hash is null or p_hash !~ '^[0-9a-f]{64}$' then
    raise exception 'invalid image intent' using errcode='22023';
  end if;
  select * into project from public.projects where id=p_project and owner_id=uid for update;
  if not found then return jsonb_build_object('status','missing'); end if;
  if jsonb_typeof(project.state_json)='string' then project.state_json := (project.state_json #>> '{}')::jsonb; end if;
  if project.state_json ? '_direct_file_delete_revision' then return jsonb_build_object('status','deleting'); end if;
  select * into intent from material_private.project_image_intents
    where project_id=p_project and owner_id=uid and request_key=p_key;
  if not found then
    if p_action <> 'claim' then return jsonb_build_object('status','missing'); end if;
    if p_args->>'revision' is not null and (p_args->>'revision')::bigint <> project.material_revision then
      return jsonb_build_object('status','conflict');
    end if;
    insert into material_private.project_image_intents(project_id,owner_id,request_key,prompt_hash)
      values(p_project,uid,p_key,p_hash) returning * into intent;
    return jsonb_build_object('status','invoke','id',intent.image_id);
  end if;
  if intent.prompt_hash <> p_hash then return jsonb_build_object('status','mismatch'); end if;
  if intent.status='applied' then
    select value into diagram from jsonb_array_elements(project.diagrams_json)
      where value->>'id'=intent.image_id and value->>'preview'=intent.preview;
    return jsonb_build_object('status',case when diagram is null then 'removed' else 'applied' end,'diagram',diagram);
  end if;
  if p_action in ('unfunded','uncertain') and intent.status='claimed' then
    update material_private.project_image_intents set status=p_action
      where project_id=p_project and owner_id=uid and request_key=p_key returning * into intent;
  elsif p_action='stage' and intent.status in ('claimed','uncertain') then
    if coalesce(p_args->>'mime','') not in ('image/png','image/jpeg','image/webp')
      or coalesce(length(p_args->>'content_base64'),0) not between 1 and 16000000 then
      raise exception 'invalid generated file' using errcode='22023';
    end if;
    intent.preview := 'storage://' || uid::text || '/' || p_project || '/_generated/diagram-' || intent.image_id ||
      case p_args->>'mime' when 'image/png' then '.png' when 'image/jpeg' then '.jpg' else '.webp' end;
    -- Include staged objects in the existing revision-fenced project deletion manifest.
    update public.projects set state_json=jsonb_set(project.state_json,'{_retired_figure_files}',
      coalesce(project.state_json->'_retired_figure_files','[]'::jsonb) || jsonb_build_array(intent.preview))
      where id=p_project and owner_id=uid;
    update material_private.project_image_intents set status='staged',preview=intent.preview,
      mime=p_args->>'mime',content_base64=p_args->>'content_base64'
      where project_id=p_project and owner_id=uid and request_key=p_key returning * into intent;
  elsif p_action='ready' and intent.status='staged' then
    update material_private.project_image_intents set status='ready',content_base64=null
      where project_id=p_project and owner_id=uid and request_key=p_key returning * into intent;
  elsif p_action='apply' and intent.status='ready' then
    if jsonb_typeof(p_args->'revision') is distinct from 'number'
       or jsonb_typeof(p_args->'fields'->'diagrams') is distinct from 'array'
       or ((p_args->'fields') - 'state' - 'diagrams') <> '{}'::jsonb then
      raise exception 'invalid image apply' using errcode='22023';
    end if;
    result := public.material_patch(p_project,(p_args->>'revision')::bigint,p_args->'fields');
    if result->>'conflict'='true' then return jsonb_build_object('status','conflict'); end if;
    select value into strict diagram from jsonb_array_elements(result->'diagrams_json')
      where value->>'id'=intent.image_id and value->>'preview'=intent.preview;
    update material_private.project_image_intents set status='applied'
      where project_id=p_project and owner_id=uid and request_key=p_key;
    return jsonb_build_object('status','applied','diagram',diagram);
  end if;
  result := jsonb_build_object('status',intent.status,'id',intent.image_id,'preview',intent.preview,'mime',intent.mime);
  -- The HTTP transport times out after four minutes. Never assign another invocation,
  -- even when the Spring process disappeared without marking the outcome uncertain.
  if intent.status='claimed' and intent.claimed_at < clock_timestamp() - interval '5 minutes' then
    return jsonb_build_object('status','uncertain');
  end if;
  if p_action='claim' and intent.status='staged' then
    result := result || jsonb_build_object('content_base64',intent.content_base64);
  end if;
  return result;
end $$;
revoke all on function public.direct_project_image(text,text,text,text,text,jsonb) from public,anon,service_role;
grant execute on function public.direct_project_image(text,text,text,text,text,jsonb) to authenticated;
commit;
