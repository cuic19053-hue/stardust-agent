begin;

create schema notice_private;
revoke all on schema notice_private from public;
grant usage on schema notice_private to authenticated, service_role;

-- Python re.search(r"\[来源链接\]\s*(https://\S+)", text). PostgreSQL's
-- locale-dependent [:space:] misses some Python whitespace (including NBSP).
create function notice_private.source_url(body text) returns text
language sql immutable strict parallel safe set search_path = '' as $$
  with chars(ws) as (values (U&'\0009-\000D\001C-\0020\0085\00A0\1680\2000-\200A\2028\2029\202F\205F\3000'))
  select substring(body collate "C" from '\[来源链接\][' || ws || ']*(https://[^' || ws || ']+)') from chars
$$;

-- Extra keys, including empty citation metadata, identify a separate manual
-- reference. Only the exact old writer shape and its document-bound successor
-- are globally reconstructible.
create function notice_private.generated(ref jsonb) returns boolean
language sql immutable parallel safe set search_path = '' as $$
  select case when ref->>'source_type' = 'official'
                   and jsonb_typeof(ref->'url') = 'string'
                   and jsonb_typeof(ref->'title') = 'string'
    then (ref - array['title','url','source_type'] = '{}'::jsonb
       or (jsonb_typeof(ref->'document_id') = 'string'
           and ref - array['title','url','source_type','document_id'] = '{}'::jsonb))
    else false end is true
$$;

create index documents_confirmed_official_project_idx on public.documents(project_id, created_at, id)
where kind = 'official' and confirmed and confirmation_origin = 'user';

-- Return the proposed state with only its derived citations reconciled. The
-- old URL is supplied solely by the document trigger, never by a state write
-- or the backfill. Preserve relative order and duplicates of manual entries.
create function notice_private.reconcile(project_key text, state jsonb, old_url text) returns jsonb
language sql stable security invoker set search_path = '' as $$
  with existing(refs) as (values (state->'official_sources')),
  entries as (
    select ref, ord, notice_private.generated(ref) or (old_url is not null and
      (ref = jsonb_build_object('url', old_url) or
       (ref = jsonb_build_object('url', old_url, 'title', ref->'title')
        and jsonb_typeof(ref->'title') = 'string'))) as managed
    from existing,
      jsonb_array_elements(case when refs is null then '[]'::jsonb
                                when jsonb_typeof(refs) = 'array' then refs
                                else jsonb_build_array(refs) end) with ordinality as r(ref, ord)
  ), documents as materialized (
    select d.id, d.created_at, d.original_name, notice_private.source_url(d.extracted_text) as url
    from public.documents d where d.project_id = project_key
      and d.kind = 'official' and d.confirmed and d.confirmation_origin = 'user'
  ), winners as (
    select distinct on (url) * from documents
    where url is not null and not exists (
      select 1 from entries where not managed and ref->>'url' = documents.url
    )
    order by url, created_at, id
  ), merged as (
    select ref, ord, null::timestamptz as created_at, null::text as id from entries where not managed
    union all
    select jsonb_build_object(
      'title', case when right(original_name, 4) = '.txt' then left(original_name, -4) else original_name end,
      'url', url, 'source_type', 'official', 'document_id', id
    ), (select min(ord) from entries where managed and ref->>'url' = winners.url), created_at, id
    from winners
  )
  select case when not exists (select 1 from winners) and jsonb_typeof(existing.refs) is distinct from 'array' then state
    else jsonb_set(state, '{official_sources}',
      coalesce((select jsonb_agg(ref order by ord nulls last, created_at, id) from merged), '[]')) end
  from existing
$$;

create function notice_private.document_changed() returns trigger
language plpgsql security invoker set search_path = '' as $$
declare
  prior_url text;
  next_url text;
  prior_project text;
  next_project text;
  p record;
  corrected jsonb;
begin
  if tg_op <> 'INSERT' and old.kind = 'official' then
    prior_url := notice_private.source_url(old.extracted_text);
    if prior_url is not null then prior_project := old.project_id; end if;
  end if;
  if tg_op <> 'DELETE' and new.kind = 'official' and new.confirmed and new.confirmation_origin = 'user' then
    next_url := notice_private.source_url(new.extracted_text);
    if next_url is not null then next_project := new.project_id; end if;
  end if;
  if prior_project is null and next_project is null then return null; end if;

  -- Serialize on the parent before reading siblings. NO KEY UPDATE coexists
  -- with the FK key-share locks of concurrent inserts. The following SELECT
  -- takes a fresh snapshot after any wait. Moves lock both parents in order.
  for p in select id, state_json from public.projects where id in (prior_project, next_project)
           order by id for no key update loop
    select notice_private.reconcile(p.id, p.state_json,
      case when p.id = prior_project then prior_url end) into corrected;
    if corrected is distinct from p.state_json then
      update public.projects set state_json = corrected, updated_at = clock_timestamp() where id = p.id;
    end if;
  end loop;
  return null;
end
$$;

create trigger sync_official_notice_document after insert or delete or
  update of id, project_id, kind, confirmed, confirmation_origin, original_name, created_at, extracted_text
on public.documents for each row execute function notice_private.document_changed();

-- A whole-state writer may have read before a review/delete committed. The
-- parent is already locked here. Edit NEW in place so this never re-enters the
-- project update or increments its material revision a second time.
create function notice_private.project_changed() returns trigger
language plpgsql security invoker set search_path = '' as $$
begin
  new.state_json := notice_private.reconcile(new.id, new.state_json, null);
  if new.updated_at = old.updated_at and
     (new.state_json->'official_sources') is distinct from (old.state_json->'official_sources') then
    new.updated_at := clock_timestamp();
  end if;
  return new;
end
$$;

create trigger reconcile_official_notice_state before update of state_json on public.projects
for each row when ((old.state_json->'official_sources') is distinct from (new.state_json->'official_sources'))
execute function notice_private.project_changed();

revoke all on all functions in schema notice_private from public, anon, authenticated, service_role;
grant execute on function notice_private.source_url(text), notice_private.generated(jsonb),
  notice_private.reconcile(text,jsonb,text) to authenticated, service_role;

-- Include orphaned generated citations even when there are no documents.
-- Only read eligible documents and only write changed parents.
with candidates as (
  select distinct project_id as id from public.documents
  where kind = 'official' and confirmed and confirmation_origin = 'user'
    and notice_private.source_url(extracted_text) is not null
  union
  select p.id from public.projects p
  where p.state_json->'official_sources' @> '[{"source_type":"official"}]' and exists (
    select 1 from jsonb_array_elements(case when jsonb_typeof(p.state_json->'official_sources') = 'array'
      then p.state_json->'official_sources' else '[]' end) r where notice_private.generated(r)
  )
), repaired as materialized (
  select p.id, notice_private.reconcile(p.id, p.state_json, null) as state
  from candidates c join public.projects p on p.id = c.id
)
update public.projects p set state_json = r.state, updated_at = clock_timestamp()
from repaired r where p.id = r.id and p.state_json is distinct from r.state;

commit;
