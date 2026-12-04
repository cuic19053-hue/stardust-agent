-- Preserve a recoverable copy in the transaction that replaces or clears a chapter.
create index material_revisions_history_page
  on public.material_revisions(project_id, section_id, created_at desc, id desc);

create function material_private.retain_replaced_section_text() returns trigger
language plpgsql security invoker set search_path = '' as $$
begin
  insert into public.material_revisions(project_id, section_id, source, content)
  select old.id, prior.key, 'before_replacement', prior.value #>> '{}'
  from jsonb_each(old.sections_json) as prior
  where jsonb_typeof(prior.value) = 'string' and btrim(prior.value #>> '{}') <> ''
    and (new.sections_json -> prior.key) is distinct from prior.value
    and not exists (
      select 1 from public.material_revisions v
      where v.project_id = old.id and v.section_id = prior.key and v.content = (prior.value #>> '{}')
    );
  return new;
end;
$$;

revoke all on function material_private.retain_replaced_section_text() from public, anon, authenticated;
create trigger retain_replaced_section_text after update of sections_json on public.projects
for each row when (old.sections_json is distinct from new.sections_json)
execute function material_private.retain_replaced_section_text();

-- The project update archives the old text before allocating the generated revision ID.
create or replace function material_private.apply_job(p_args jsonb,p_secret text) returns jsonb
language plpgsql security definer set search_path='' as $$
declare p public.projects%rowtype; j public.material_jobs%rowtype; conflict boolean; fields jsonb; r jsonb;
begin
 if (select auth.uid()) is null then raise exception 'authentication required' using errcode='42501'; end if;
 if not coalesce(material_private.submission_authorized(p_secret),false) then
  raise exception 'submission capability rejected' using errcode='42501'; end if;
 select * into p from public.projects where id=p_args->>'project_id' and owner_id=(select auth.uid()) for update;
 if not found then raise exception 'project not owned' using errcode='42501'; end if;
 select * into j from public.material_jobs where id=p_args->>'id' and project_id=p.id and owner_id=(select auth.uid()) for update;
 if not found or j.status<>'completed' or not j.trusted_submission then raise exception 'job not applicable'; end if;
 if coalesce((j.result->>'applied')::boolean,false) then return j.result; end if;
 conflict:=p.material_revision<>(j.payload->>'base_revision')::bigint;
 r:=j.result; fields:=p_args->'fields';
 if conflict then
  r:=r||jsonb_build_object('conflict_status','user_edit_preserved','notice','输入已变化，结果保留为备选，未覆盖当前项目');
 elsif fields<>'{}'::jsonb then
  update public.projects set state_json=coalesce(fields->'state',state_json),
   outline_json=coalesce(fields->'outline',outline_json),
   sections_json=coalesce(fields->'sections',sections_json),diagrams_json=coalesce(fields->'diagrams',diagrams_json),
   updated_at=now() where id=p.id;
 end if;
 if j.kind='section' then
  insert into public.material_revisions(project_id,section_id,content,source,review_card,job_id)
  values(p.id,j.target,r->>'content',case when conflict then 'ai_generated_alternative' else 'ai_generated' end,r->'review_card',j.id)
  on conflict(job_id) do nothing;
 end if;
 r:=r||jsonb_build_object('applied',true);
 update public.material_jobs set result=r,updated_at=now() where id=j.id;
 return r;
end $$;
