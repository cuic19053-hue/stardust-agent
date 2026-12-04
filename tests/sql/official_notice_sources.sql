-- psql -X -U postgres -d official_notice_test -f tests/sql/official_notice_sources.sql
-- Run in a fresh disposable pgvector/pgvector:pg16 cluster. dblink opens a
-- second Unix-socket connection in this same cluster for the two races below.
\set ON_ERROR_STOP on
do $$ begin
  if current_database() <> 'official_notice_test' or to_regclass('public.projects') is not null then
    raise exception 'requires a fresh disposable official_notice_test database';
  end if;
end $$;

create role anon;
create role authenticated;
create role service_role bypassrls;
create schema extensions;
create extension dblink with schema extensions;
set search_path = public, extensions;
create schema auth;
create table auth.users(id uuid primary key);
create function auth.uid() returns uuid language sql stable as $$
  select nullif(current_setting('request.jwt.claim.sub', true), '')::uuid
$$;
grant usage on schema auth to authenticated;
create schema storage;
create table storage.objects(bucket_id text, name text);
create table storage.buckets(id text primary key, name text, public boolean, file_size_limit bigint, allowed_mime_types text[]);
create function storage.foldername(text) returns text[] language sql as $$select string_to_array($1, '/')$$;

\ir ../../supabase/migrations/20261009043834_stardust_agent_core.sql
\ir ../../supabase/migrations/20261022154243_material_pipeline.sql
\ir ../../supabase/migrations/20261027051631_rag_project_search.sql
\ir ../../supabase/migrations/20261127164526_atomic_material_review.sql

create function pg_temp.check(ok boolean, label text) returns void language plpgsql as $$
begin
  if ok is distinct from true then raise exception 'failed: %', label; end if;
end $$;
insert into auth.users values ('00000000-0000-0000-0000-000000000001'), ('00000000-0000-0000-0000-000000000002');
insert into public.projects(id, owner_id, state_json, updated_at)
select id, '00000000-0000-0000-0000-000000000001', state, '2000-01-01' from (values
  ('backfill', '{"memo":9,"official_sources":[{"title":"旧","url":"https://a","source_type":"official"},"历史",
    {"url":"https://unrelated"},{"url":"https://other","title":"old"},
    {"url":"https://a","title":"重复","source_type":"official"}]}'::jsonb),
  ('orphan','{"official_sources":[{"url":"https://gone","title":"旧","source_type":"official"}]}'),
  ('manual','{"official_sources":[{"source_type":"official","title":"手工","url":"https://m","authors":[],"year":null,
    "venue":"","doi":"","abstract":"","published_at":""},{"url":"https://m","historical":true}]}'),
  ('idle','{"memo":"无材料"}'), ('live','{}'), ('race','{}')
) p(id,state);
insert into public.documents(id,project_id,storage_path,original_name,kind,confirmed,confirmation_origin,extracted_text,created_at)
select id,p,id,name,kind,confirmed,origin,body,dt::timestamptz from (values
 ('b','backfill','B.TXT','official',true,'user','[来源链接] https://a','2025-01-01'),
 ('a','backfill','A.txt.txt','official',true,'user',U&'[来源链接] http://skip [来源链接]\00a0https://a\3000tail [来源链接] https://ignore','2025-01-01'),
 ('0','backfill','Later.txt','official',true,'user','[来源链接] https://a','2025-01-02'),
 ('extra','backfill','More.txt','official',true,'user',E'[来源链接]\nhttps://more?q=1#f,\tend','2025-01-03'),
 ('m','manual','M.txt','official',true,'user','[来源链接] https://m','2025-01-01'),
 ('wrong-kind','idle','S','source',true,'user','[来源链接] https://skip','2025-01-01'),
 ('no-user','idle','S','official',true,'','[来源链接] https://skip','2025-01-01'),
 ('unreviewed','idle','S','official',false,'user','[来源链接] https://skip','2025-01-01'),
 ('no-link','idle','S','official',true,'user','https://skip [来源链接] https://','2025-01-01'),
 ('d','live','Notice.txt','official',false,'','[来源链接] https://old','2025-01-01'),
 ('r1','race','One.txt','official',false,'','','2025-01-01'),
 ('r2','race','Two.txt','official',false,'','','2025-01-02')
) d(id,p,name,kind,confirmed,origin,body,dt);
create temp table original_manual as select state_json from public.projects where id='manual';

\ir ../../supabase/migrations/20261204162846_sync_official_notice_sources.sql

select pg_temp.check(state_json = '{"memo":9,"official_sources":[
  {"title":"A.txt","url":"https://a","source_type":"official","document_id":"a"},"历史",
  {"url":"https://unrelated"},{"url":"https://other","title":"old"},
  {"title":"More","url":"https://more?q=1#f,","source_type":"official","document_id":"extra"}]}'
  and material_revision=1 and updated_at>'2000-01-01', 'ordered backfill, first valid marker and Python whitespace')
from projects where id='backfill';
select pg_temp.check(state_json='{"official_sources":[]}' and material_revision=1,'orphan backfill') from projects where id='orphan';
select pg_temp.check(count(*)=4, 'unaffected parents keep timestamps and revisions') from projects
where id in ('idle','manual','live','race') and updated_at='2000-01-01' and material_revision=0;
select pg_temp.check(not has_schema_privilege('anon','notice_private','usage')
    and not has_function_privilege('anon','notice_private.reconcile(text,jsonb,text)','execute'), 'private helpers');

set role authenticated;
set request.jwt.claim.sub='00000000-0000-0000-0000-000000000001';
delete from documents where id='a';
select pg_temp.check(state_json#>>'{official_sources,0,title}'='B.TXT' and state_json#>>'{official_sources,0,document_id}'='b'
  and material_revision=2,'delete promotes the oldest surviving sibling') from projects where id='backfill';
delete from documents where id='0';
select pg_temp.check(material_revision=2,'deleting a nonwinning sibling leaves project revision intact') from projects where id='backfill';

update projects set state_json=jsonb_set(state_json, '{official_sources,0}', '{"url":"https://a"}') where id='backfill';
select public.rag_apply_document_review('b',0,'[来源链接] https://a','ready',true,
  '[{"id":"0000000000000000000000000000000b","source_ref":"1","content":"B"}]') is not null;
select pg_temp.check(state_json#>>'{official_sources,0,document_id}'='b' and material_revision=4,
  'review of the same URL upgrades its weak legacy entry') from projects where id='backfill';

update documents set confirmed=false where id='m';
delete from documents where id='m';
reset role;
select pg_temp.check(p.state_json=o.state_json and p.material_revision=0,'manual refs survive revoke and delete')
from projects p, original_manual o where p.id='manual';

-- Weak historical shapes are owned only for the URL on the old document.
set role authenticated;
update projects set state_json='{"memo":1,"official_sources":[{"url":"https://old"},
  {"url":"https://old","title":"weak"},{"url":"https://keep"},{"title":"legacy","url":"https://keep2"}]}' where id='live';
select public.rag_apply_document_review('d',0,'[来源链接] https://current','ready',true,
  '[{"id":"00000000000000000000000000000001","source_ref":"p1","content":"current"}]') is not null;
select pg_temp.check(state_json='{"memo":1,"official_sources":[{"url":"https://keep"},{"title":"legacy","url":"https://keep2"},
  {"title":"Notice","document_id":"d","source_type":"official","url":"https://current"}]}' and material_revision=2,
  'direct RPC replaces only original weak URL and advances project once') from projects where id='live';
create temp table old_snapshot as select state_json from projects where id='live';

do $$ begin
  perform public.rag_apply_document_review('d',1,'[来源链接] https://failed','ready',true,'[]');
  raise exception 'indexing should fail';
exception when sqlstate '22023' then null; end $$;
select pg_temp.check(p.state_json=s.state_json and p.material_revision=2 and d.review_revision=1 and c.content='current',
  'failed indexing rolls back citation, revision, document and chunks')
from projects p join documents d on d.project_id=p.id join chunks c on c.document_id=d.id, old_snapshot s where p.id='live';

select public.rag_apply_document_review('d',1,'[来源链接] https://next','ready',true,
  '[{"id":"00000000000000000000000000000002","source_ref":"p2","content":"next"}]') is not null;
update projects set state_json=(select state_json from old_snapshot)||'{"memo":2}' where id='live';
select pg_temp.check(state_json#>>'{official_sources,2,url}'='https://next' and jsonb_array_length(state_json->'official_sources')=3
  and state_json->>'memo'='2' and material_revision=4, 'stale full state retains replacement and independent edit') from projects where id='live';
select public.rag_apply_document_review('d',2,'[来源链接] https://next','ready',false,'[]') is not null;
update projects set state_json=(select state_json from old_snapshot) where id='live';
select pg_temp.check(state_json->'official_sources'='[{"url":"https://keep"},{"title":"legacy","url":"https://keep2"}]'
  and material_revision=6,'stale snapshot cannot revive a withdrawn ref') from projects where id='live';

-- The stale writer may also know only the legacy three-key shape.
update projects set state_json='{"official_sources":[{"url":"https://old","title":"旧","source_type":"official"}]}' where id='live';
select pg_temp.check(state_json->'official_sources'='[]','stale legacy shape is stripped') from projects where id='live';
update documents set confirmed=true, confirmation_origin='user' where id='d';
update projects set state_json=jsonb_set(state_json,'{official_sources}',
  (state_json->'official_sources') || '[{"title":"独立引用","url":"https://next","source_type":"official","document_id":"d","doi":""}]')
  where id='live';
delete from documents where id='d';
select pg_temp.check(state_json->'official_sources'='[{"title":"独立引用","url":"https://next","source_type":"official","document_id":"d","doi":""}]',
  'new manual entry supersedes generated ref and survives its document') from projects where id='live';

-- A direct INSERT may already be user-confirmed. Moving the row must repair
-- both parents, and a later stale save cannot restore it after deletion.
insert into documents(id,project_id,storage_path,original_name,kind,confirmed,confirmation_origin,extracted_text)
values ('move','idle','move','Moved.txt','official',true,'user','[来源链接] https://moved');
select pg_temp.check(state_json#>>'{official_sources,0,document_id}'='move' and material_revision=1,
  'direct confirmed insert') from projects where id='idle';
update documents set project_id='orphan', original_name='Renamed.txt' where id='move';
select pg_temp.check(state_json='{"memo":"无材料","official_sources":[]}' and material_revision=2,
  'old project released moved source') from projects where id='idle';
create temp table moved as select state_json from projects where id='orphan';
select pg_temp.check(state_json#>>'{official_sources,0,title}'='Renamed' and material_revision=2,
  'new project acquired renamed source') from projects where id='orphan';
delete from documents where id='move';
update projects set state_json=(select state_json from moved) where id='orphan';
select pg_temp.check(state_json='{"official_sources":[]}' and material_revision=4,
  'stale full state after deleting last owner') from projects where id='orphan';

set request.jwt.claim.sub='00000000-0000-0000-0000-000000000002';
do $$ begin
  perform public.rag_apply_document_review('r1',0,'[来源链接] https://foreign','ready',false,'[]');
  raise exception 'cross-owner review should fail';
exception when sqlstate 'PT409' then null; end $$;
reset role;

-- An asynchronous reviewer writes another document in the same project, then
-- disconnects after commit without consuming its reply. Explicitly observe the
-- lock wait so this cannot silently become a pair of serial requests.
select dblink_connect('peer',format('host=%L dbname=%L user=postgres application_name=notice_peer',
  split_part(current_setting('unix_socket_directories'),',',1),current_database()));
select dblink_exec('peer','set role authenticated');
select dblink_exec('peer',$q$set request.jwt.claim.sub='00000000-0000-0000-0000-000000000001'$q$);
create function pg_temp.await_lock() returns void language plpgsql as $$
declare deadline timestamptz := clock_timestamp()+interval '5 seconds';
begin
  loop
    if exists (select 1 from pg_stat_activity where application_name='notice_peer' and
               pg_backend_pid()=any(pg_blocking_pids(pid))) then return; end if;
    if clock_timestamp()>deadline then raise exception 'peer did not contend on project'; end if;
    perform pg_sleep(0.01);
  end loop;
end $$;
begin;
set local role authenticated;
set local request.jwt.claim.sub='00000000-0000-0000-0000-000000000001';
select public.rag_apply_document_review('r1',0,'[来源链接] https://one','ready',true,
  '[{"id":"10000000000000000000000000000001","source_ref":"1","content":"one"}]') is not null;
select dblink_send_query('peer',$q$select public.rag_apply_document_review('r2',0,'[来源链接] https://two','ready',true,
  '[{"id":"10000000000000000000000000000002","source_ref":"2","content":"two"}]')$q$);
select pg_temp.await_lock();
commit;
do $$ declare deadline timestamptz := clock_timestamp()+interval '5 seconds';
begin
  while dblink_is_busy('peer')=1 loop
    if clock_timestamp()>deadline then raise exception 'review did not finish'; end if;
    perform pg_sleep(0.01);
  end loop;
end $$;
select dblink_disconnect('peer');
set role authenticated;
set request.jwt.claim.sub='00000000-0000-0000-0000-000000000001';
do $$ begin
  perform public.rag_apply_document_review('r2',0,'[来源链接] https://two','ready',true,'[]');
  raise exception 'stale retry should conflict';
exception when sqlstate 'PT409' then null; end $$;
select pg_temp.check(state_json->'official_sources'='[
  {"url":"https://one","document_id":"r1","source_type":"official","title":"One"},
  {"url":"https://two","document_id":"r2","source_type":"official","title":"Two"}]' and material_revision=2
  and (select count(*)=2 from chunks where project_id='race'), 'both reviews committed once after lost reply') from projects where id='race';
reset role;

select dblink_connect('peer',format('host=%L dbname=%L user=postgres application_name=notice_peer',
  split_part(current_setting('unix_socket_directories'),',',1),current_database()));
select dblink_exec('peer','set role authenticated');
select dblink_exec('peer',$q$set request.jwt.claim.sub='00000000-0000-0000-0000-000000000001'$q$);
create temp table stale as select state_json from projects where id='race';
begin;
update documents set extracted_text='[来源链接] https://three' where id='r1';
select dblink_send_query('peer',format('update projects set state_json=%L where id=''race'' returning material_revision',
  state_json||'{"memo":"independent"}')) from stale;
select pg_temp.await_lock();
commit;
select pg_temp.check(revision=4,'blocked stale writer committed') from dblink_get_result('peer') as r(revision bigint);
select dblink_disconnect('peer');
select pg_temp.check(state_json->>'memo'='independent' and jsonb_array_length(state_json->'official_sources')=2
  and (state_json->'official_sources') @> '[{"url":"https://three","document_id":"r1"},{"url":"https://two","document_id":"r2"}]',
  'writer sees current documents after lock wait') from projects where id='race';
delete from projects where id='race';
select pg_temp.check(not exists(select from documents where project_id='race'), 'project cascade');
\echo official notice source SQL checks passed
