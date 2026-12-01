-- Pin both confirmed notices and the draft until the existing project CAS commits.
create function public.apply_notice_amendment(
  p_project_id text, p_revision bigint, p_documents jsonb, p_fields jsonb
) returns jsonb language plpgsql security invoker set search_path = '' as $$
declare
  project_revision bigint;
  actual_versions jsonb;
begin
  select material_revision into project_revision from public.projects
    where id = p_project_id and owner_id = (select auth.uid()) for update;
  if not found then return null; end if;
  if project_revision is distinct from p_revision
     or jsonb_typeof(p_documents) is distinct from 'object' then
    return jsonb_build_object('conflict', true);
  end if;
  if (select count(*) from jsonb_object_keys(p_documents)) <> 2 then
    return jsonb_build_object('conflict', true);
  end if;
  select jsonb_object_agg(id, review_revision) into actual_versions from (
    select d.id, d.review_revision from public.documents d
      where d.project_id = p_project_id and p_documents ? d.id
        and d.confirmed and d.confirmation_origin = 'user'
        and d.extraction_status = 'ready' and d.kind = 'official'
      order by d.id for share
  ) as locked_documents;
  if actual_versions is distinct from p_documents then
    return jsonb_build_object('conflict', true);
  end if;
  if jsonb_typeof(p_fields->'sections') is distinct from 'object'
     or (p_fields - 'sections' - 'state') <> '{}'::jsonb
     or (p_fields ? 'state' and jsonb_typeof(p_fields->'state') <> 'object') then
    raise exception 'invalid amendment' using errcode = '22023';
  end if;
  return public.material_patch(p_project_id, p_revision, p_fields);
end;
$$;
revoke all on function public.apply_notice_amendment(text,bigint,jsonb,jsonb) from public, anon;
grant execute on function public.apply_notice_amendment(text,bigint,jsonb,jsonb) to authenticated;
