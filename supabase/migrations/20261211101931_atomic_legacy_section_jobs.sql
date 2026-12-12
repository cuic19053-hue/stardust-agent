begin;

create schema legacy_section_private;
revoke all on schema legacy_section_private from public;
grant usage on schema legacy_section_private to authenticated, service_role;

create table legacy_section_private.jobs (
  id text primary key,
  project_id text not null references public.projects(id) on delete cascade,
  section_id text not null,
  status text not null default 'pending',
  step text not null default 'queued',
  attempt integer not null default 1,
  idempotency_key text not null default '',
  base_version text not null default '',
  result jsonb not null default '{}',
  error_message text not null default '',
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create index legacy_section_jobs_scope on legacy_section_private.jobs(project_id, section_id, status);
create index legacy_section_jobs_key on legacy_section_private.jobs(project_id, idempotency_key)
  where idempotency_key <> '';
alter table legacy_section_private.jobs enable row level security;
revoke all on legacy_section_private.jobs from public, anon, authenticated, service_role;

create function legacy_section_private.job(
  p_action text, p_args jsonb, p_owner_id uuid, p_server_secret text
) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare
  owner uuid;
  job legacy_section_private.jobs%rowtype;
  job_id text := p_args->>'id';
  project_id_arg text := p_args->>'project_id';
  section_id_arg text := p_args->>'section_id';
  job_key text := coalesce(p_args->>'idempotency_key', '');
  revision bigint := (p_args->>'revision')::bigint;
  final_result jsonb := p_args->'result';
  version_id bigint;
  applied_revision bigint;
begin
  if (select auth.jwt()->>'role') = 'service_role' then
    owner := p_owner_id;
  else
    perform public.workbench_check_backend(p_server_secret);
    owner := (select auth.uid());
  end if;
  if owner is null then
    raise exception 'authentication required' using errcode = '42501';
  end if;

  if p_action in ('create', 'finish') then
    -- Take locks in project-then-job order, including when a project is being deleted.
    perform 1 from public.projects where id = project_id_arg and owner_id = owner for update;
    if not found then return null; end if;
  end if;

  if p_action in ('create', 'find_key', 'find_active') then
    select j.* into job from legacy_section_private.jobs j
    join public.projects p on p.id = j.project_id
    where p.id = project_id_arg and p.owner_id = owner and (
      (p_action in ('create', 'find_key') and job_key <> '' and j.idempotency_key = job_key)
      or (p_action in ('create', 'find_active') and j.section_id = section_id_arg
          and j.status in ('pending', 'running'))
    )
    order by (job_key <> '' and j.idempotency_key = job_key) desc, j.created_at desc limit 1;
    if found then
      return to_jsonb(job) || case when p_action = 'create' then '{"_existing":true}'::jsonb else '{}'::jsonb end;
    end if;
    if p_action <> 'create' then return null; end if;
    insert into legacy_section_private.jobs(id, project_id, section_id, idempotency_key, base_version)
    values (job_id, project_id_arg, section_id_arg, job_key, coalesce(p_args->>'base_version', ''))
    returning * into job;
    return to_jsonb(job);
  end if;

  if p_action = 'cancel' then
    update legacy_section_private.jobs j set status = 'cancelled', updated_at = now()
    from public.projects p where p.id = j.project_id and p.owner_id = owner and j.id = job_id
      and j.status in ('pending', 'running')
    returning j.* into job;
    return case when found then to_jsonb(job) else null end;
  end if;

  if p_action = 'update' then
    update legacy_section_private.jobs j set status = p_args->>'status',
      step = coalesce(p_args->>'step', j.step),
      error_message = coalesce(p_args->>'error', j.error_message), updated_at = now()
    from public.projects p where p.id = j.project_id and p.owner_id = owner and j.id = job_id
      and ((p_args->>'status' = 'running' and j.status = 'pending')
        or (p_args->>'status' = 'failed' and j.status in ('pending', 'running')))
    returning j.* into job;
    return case when found then to_jsonb(job) else null end;
  end if;

  if p_action = 'get' then
    select j.* into job from legacy_section_private.jobs j
    join public.projects p on p.id = j.project_id
    where j.id = job_id and p.owner_id = owner;
    return case when found then to_jsonb(job) else null end;
  end if;

  if p_action <> 'finish' then raise exception 'invalid legacy section job action'; end if;
  select * into job from legacy_section_private.jobs j
  where j.id = job_id and j.project_id = project_id_arg and j.section_id = section_id_arg for update;
  if not found or job.status <> 'running' then return null; end if;

  if revision is not null then
    update public.projects p set
      sections_json = jsonb_set(p.sections_json, array[job.section_id], to_jsonb(coalesce(final_result->>'content', ''))),
      state_json = coalesce(nullif(p_args->'state', 'null'::jsonb), p.state_json),
      updated_at = now()
    where p.id = job.project_id and p.material_revision = revision
    returning p.material_revision into applied_revision;
    if not found then return to_jsonb('conflict'::text); end if;
    final_result := final_result || jsonb_build_object('material_applied', true, 'material_revision', applied_revision);
  end if;

  if (p_args->>'save_version')::boolean then
    insert into public.material_revisions(project_id, section_id, source, content, review_card, job_id)
    values (job.project_id, job.section_id,
      case when revision is null then 'ai_generated_alternative' else 'ai_generated' end,
      coalesce(final_result->>'content', ''), final_result->'review_card', 'legacy:' || job.id)
    returning id into version_id;
    if revision is null then
      final_result := final_result || jsonb_build_object('alternative_version_id', version_id::text);
    end if;
  end if;

  update legacy_section_private.jobs j set status = 'completed', step = 'finished',
    result = final_result, updated_at = now() where j.id = job.id;
  return to_jsonb('completed'::text);
end $$;

revoke all on function legacy_section_private.job(text, jsonb, uuid, text) from public, anon;
grant execute on function legacy_section_private.job(text, jsonb, uuid, text) to authenticated, service_role;

create function public.legacy_section_job(
  p_action text, p_args jsonb, p_owner_id uuid default null, p_server_secret text default null
) returns jsonb
language sql security invoker set search_path = '' as $$
  select legacy_section_private.job(p_action, p_args, p_owner_id, p_server_secret);
$$;

revoke all on function public.legacy_section_job(text, jsonb, uuid, text) from public, anon;
grant execute on function public.legacy_section_job(text, jsonb, uuid, text) to authenticated, service_role;

commit;
