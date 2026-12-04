begin;

-- Drain in-flight document writers (including the old SELECT FOR UPDATE RPC)
-- before installing the trigger and classifying existing chunks.
lock table public.documents in exclusive mode;
lock table public.chunks in share row exclusive mode;

create function public.invalidate_document_chunks()
returns trigger language plpgsql security invoker set search_path = '' as $$
begin
  delete from public.chunks where document_id = old.id;
  return null;
end
$$;
revoke all on function public.invalidate_document_chunks() from public, anon, authenticated;

create trigger invalidate_document_chunks after update on public.documents
for each row when (
  old.extracted_text is distinct from new.extracted_text or old.project_id <> new.project_id
  or old.confirmed <> new.confirmed or old.confirmation_origin <> new.confirmation_origin or old.kind <> new.kind
) execute function public.invalidate_document_chunks();

-- Keep the original three-argument function, including its nonempty validation
-- used by rag_apply_document_review. Distinct arities without defaults also
-- let PostgREST dispatch old and new named argument sets unambiguously.
create function public.rag_replace_project_chunks(
  p_document_id text, p_expected_sha256 text, p_chunks jsonb, p_expected_revision bigint
) returns integer language plpgsql security invoker set search_path = '' as $$
declare
  doc public.documents%rowtype;
  guarded boolean := p_expected_sha256 is not null or p_expected_revision is not null;
begin
  select d.* into doc from public.documents d
  join public.projects p on p.id = d.project_id
  where d.id = p_document_id and p.owner_id = (select auth.uid())
  for update of d;

  if not found and not guarded and p_chunks = '[]'::jsonb then
    return 0; -- Idempotent legacy clear under the caller's RLS.
  end if;
  if not found or (guarded and (not doc.confirmed or doc.confirmation_origin <> 'user'
      or doc.kind = 'template')) or
      (p_expected_revision is not null and p_expected_revision <> doc.review_revision) then
    raise exception 'document revised or unavailable' using errcode = 'PT409';
  end if;

  if p_chunks is distinct from '[]'::jsonb then
    -- The existing writer validates the hash, rows and vectors under this lock.
    return public.rag_replace_project_chunks(p_document_id, p_expected_sha256, p_chunks);
  end if;
  if p_expected_sha256 is not null and p_expected_sha256 is distinct from
       encode(pg_catalog.sha256(convert_to(doc.extracted_text, 'UTF8')), 'hex') then
    raise exception 'document changed during indexing' using errcode = 'PT409';
  end if;
  delete from public.chunks where document_id = doc.id;
  return 0;
end
$$;
revoke all on function public.rag_replace_project_chunks(text,text,jsonb,bigint) from public, anon;
grant execute on function public.rag_replace_project_chunks(text,text,jsonb,bigint) to authenticated;

-- Historical chunks have no review revision. Compare individual passages to
-- eligible bodies using Python's " ".join(s.split()) whitespace semantics.
-- Keep matching rows, including their IDs, citations and attached vectors.
with whitespace(pattern) as (values (U&'[\0009-\000D\001C-\0020\0085\00A0\1680\2000-\200A\2028\2029\202F\205F\3000]+')),
reviewed as materialized (
  select d.id, d.project_id, btrim(regexp_replace(d.extracted_text collate "C", pattern, ' ', 'g')) as body
  from public.documents d cross join whitespace
  where d.confirmed and d.confirmation_origin = 'user' and d.kind <> 'template'
    and exists (select 1 from public.chunks c where c.document_id = d.id)
)
-- Legacy automatic confirmations remain stored but ineligible for retrieval.
-- A later user review replaces those rows inside the review transaction.
delete from public.chunks c where not exists (
  select 1 from public.documents legacy
  where legacy.id = c.document_id and legacy.project_id = c.project_id
    and legacy.confirmed and legacy.confirmation_origin is distinct from 'user'
) and not exists (
  select 1 from reviewed d cross join whitespace
  where d.id = c.document_id and d.project_id = c.project_id
    and strpos(d.body, nullif(btrim(regexp_replace(c.content collate "C", pattern, ' ', 'g')), '')) > 0
);

commit;
