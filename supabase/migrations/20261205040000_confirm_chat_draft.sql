-- Save replaced sections and commit the confirmed draft in one owner-scoped transaction.
create function public.confirm_chat_draft(p_project_id text, p_revision bigint, p_backups jsonb, p_fields jsonb)
returns jsonb language plpgsql security invoker set search_path = '' as $$
declare
  project public.projects%rowtype;
  sid text;
begin
  select * into project from public.projects
    where id = p_project_id and owner_id = (select auth.uid()) for update;
  if not found then return null; end if;
  if project.material_revision is distinct from p_revision then return jsonb_build_object('conflict', true); end if;
  if jsonb_typeof(p_backups) is distinct from 'array' or jsonb_array_length(p_backups) > 40
     or jsonb_typeof(p_fields->'sections') is distinct from 'object'
     or jsonb_typeof(p_fields->'state') is distinct from 'object'
     or jsonb_typeof(p_fields->'outline') is distinct from 'array'
     or (p_fields - 'sections' - 'state' - 'outline') <> '{}'::jsonb then
    raise exception 'invalid draft' using errcode='22023';
  end if;
  for sid in select distinct jsonb_array_elements_text(p_backups) loop
    if project.sections_json ? sid and (project.sections_json->>sid) is distinct from (p_fields->'sections'->>sid) then
      insert into public.material_revisions(project_id, section_id, content, source)
        values(p_project_id, sid, project.sections_json->>sid, 'before_chat_replacement');
    end if;
  end loop;
  return public.material_patch(p_project_id, p_revision, p_fields);
end $$;
revoke all on function public.confirm_chat_draft(text,bigint,jsonb,jsonb) from public,anon;
grant execute on function public.confirm_chat_draft(text,bigint,jsonb,jsonb) to authenticated;

create function public.append_project_message(p_project_id text, p_role text, p_content text)
returns jsonb language plpgsql security invoker set search_path = '' as $$
declare message_id text;
begin
  if p_role is null or p_role not in ('assistant','user','system') or p_content is null
      or length(p_content) > 500000 then raise exception 'invalid message' using errcode='22023'; end if;
  update public.projects set updated_at=now() where id=p_project_id and owner_id=(select auth.uid());
  if not found then raise exception 'unknown project' using errcode='42501'; end if;
  message_id := replace(gen_random_uuid()::text,'-','');
  insert into public.messages(id,project_id,role,content,created_at) values(message_id,p_project_id,p_role,p_content,now());
  return jsonb_build_object('id',message_id);
end $$;
revoke all on function public.append_project_message(text,text,text) from public,anon;
grant execute on function public.append_project_message(text,text,text) to authenticated;
