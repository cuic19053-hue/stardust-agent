-- On a fresh pgvector/pgvector:pg16 cluster:
-- createdb -U postgres chunk_index_test
-- psql -X -U postgres -d chunk_index_test -f tests/sql/document_chunk_consistency.sql
\set ON_ERROR_STOP on
do $$ begin
  if current_database() <> 'chunk_index_test' or to_regclass('public.projects') is not null then
    raise exception 'requires a fresh disposable chunk_index_test database';
  end if;
end $$;

create role anon;
create role authenticated;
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
\ir ../../supabase/migrations/20261027051631_rag_project_search.sql
\ir ../../supabase/migrations/20261127164526_atomic_material_review.sql

create function pg_temp.check(ok boolean, label text) returns void language plpgsql as $$
begin
  if ok is distinct from true then raise exception 'failed: %', label; end if;
end $$;
create function pg_temp.digest(body text) returns text language sql as $$
  select encode(sha256(convert_to(body, 'UTF8')), 'hex')
$$;
create function pg_temp.batch(id text, body text) returns jsonb language sql as $$
  select jsonb_build_array(jsonb_build_object('id',md5(id),'source_ref',id,'content',body,
    'embedding_model','bge-m3','embedding_revision','v1','embedding',array_fill(0.5, array[1024])))
$$;

insert into auth.users values ('00000000-0000-0000-0000-000000000001'), ('00000000-0000-0000-0000-000000000002');
insert into projects(id,owner_id) values ('p','00000000-0000-0000-0000-000000000001'),
  ('q','00000000-0000-0000-0000-000000000002');
insert into documents(id,project_id,original_name,storage_path,kind,confirmed,confirmation_origin,extracted_text)
select id,project,id,id,kind,confirmed,origin,body from (values
  ('d','p','source',true,'user',U&'甲\000D\000A\00A0乙\001C丙\3000丁'),
  ('other','q','source',true,'user','other'),
  ('off','p','source',false,'user','off'), ('auto','p','source',true,'','auto'),
  ('tmpl','p','template',true,'user','tmpl')
) d(id,project,kind,confirmed,origin,body);

-- Include an orphan to model an import predating the FK. Default constraints
-- and triggers are restored before exercising the migration.
begin;
set local session_replication_role = replica;
insert into chunks(id,project_id,document_id,source_name,source_ref,content)
select id,p,d,d,'p.1',body from (values
  ('keep','p','d',U&' 甲\0009乙\000A丙 丁 '), ('stale','p','d','旧文字'), ('blank','p','d',U&'\1680\0085'),
  ('foreign-valid','q','other','other'), ('wrong-project','p','other','other'),
  ('revoked','p','off','off'), ('automatic','p','auto','auto'), ('template','p','tmpl','tmpl'),
  ('orphan','p','missing','orphan')
) c(id,p,d,body);
commit;
insert into rag_chunk_embeddings select id,'bge-m3','old-model-revision',array_fill(0.25::real,array[1024])::vector from chunks;
create temp table survivors as
  select c.id,to_jsonb(c) as chunk,to_jsonb(e) as embedding from chunks c join rag_chunk_embeddings e on e.chunk_id=c.id
  where c.id in ('keep','foreign-valid','automatic');
\ir ../../supabase/migrations/20261204164446_guard_document_chunk_replacement.sql
select pg_temp.check((select count(*)=3 from chunks) and (select count(*)=3 from rag_chunk_embeddings)
  and (select count(*)=3 from survivors s join chunks c on c.id=s.id join rag_chunk_embeddings e on e.chunk_id=c.id
       where to_jsonb(c)=s.chunk and to_jsonb(e)=s.embedding), 'backfill preserves reviewed and hidden legacy rows with their vectors');
select pg_temp.check(not has_function_privilege('anon','rag_replace_project_chunks(text,text,jsonb,bigint)','execute')
  and not has_function_privilege('anon','rag_replace_project_chunks(text,text,jsonb)','execute'), 'RPC grants');

set role authenticated;
set request.jwt.claim.sub='00000000-0000-0000-0000-000000000001';
select pg_temp.check(not exists(select from rag_project_search('p', array['auto']) where document_id='auto'),
                     'preserved automatic confirmation stays unsearchable');
select rag_apply_document_review('auto',0,'fresh evidence','ready',true,pg_temp.batch('fresh-auto','fresh evidence'));
select pg_temp.check(not exists(select from chunks where id='automatic')
  and exists(select from rag_project_search('p', array['fresh']) where id=md5('fresh-auto')),
  'explicit review replaces the hidden legacy index');

update documents set extraction_warning='metadata only' where id='d';
select pg_temp.check(exists(select from chunks where id='keep'), 'metadata-only update preserves index');
update documents set extracted_text='A' where id='d';
reset role;
select pg_temp.check(not exists(select from chunks where document_id='d')
  and not exists(select from rag_chunk_embeddings where chunk_id='keep'), 'direct edit physically clears index');
set role authenticated;
-- Both positional and named calls from legacy clients resolve the original RPC.
select pg_temp.check(rag_replace_project_chunks('d',pg_temp.digest('A'),pg_temp.batch('v1','A'))=1, 'legacy positional');
select pg_temp.check(rag_replace_project_chunks(p_chunks=>pg_temp.batch('v2','A'),p_document_id=>'d',
  p_expected_sha256=>pg_temp.digest('A'))=1, 'legacy named');
do $$ begin
  perform rag_apply_document_review('d',2,'updated','ready',true,'[]');
  raise exception 'empty confirmed review accepted';
exception when invalid_parameter_value then null; end $$;
select pg_temp.check((select review_revision=2 and extracted_text='A' from documents where id='d')
  and exists(select from rag_chunk_embeddings where chunk_id=md5('v2')), 'failed atomic review rolled back');
do $$ declare batch jsonb; begin
  foreach batch in array array['[]'::jsonb,pg_temp.batch('new','B')] loop
    begin
      perform rag_replace_project_chunks('missing',pg_temp.digest('A'),batch,2);
      raise exception 'missing document accepted';
    exception when sqlstate 'PT409' then null; end;
    begin
      perform rag_replace_project_chunks('d',pg_temp.digest('B'),batch,2);
      raise exception 'stale text accepted';
    exception when sqlstate 'PT409' then null; end;
    begin
      perform rag_replace_project_chunks('other',pg_temp.digest('other'),batch,0);
      raise exception 'foreign write accepted';
    exception when sqlstate 'PT409' then null; end;
  end loop;
  begin
    batch := pg_temp.batch('duplicate','A');
    perform rag_replace_project_chunks('d',pg_temp.digest('A'),batch || batch,2);
    raise exception 'duplicate rows accepted';
  exception when unique_violation then null; end;
end $$;
select pg_temp.check(exists(select from rag_chunk_embeddings where chunk_id=md5('v2')), 'stale calls preserve index');
select pg_temp.check(rag_replace_project_chunks('d',pg_temp.digest('A'),'[]',2)=0, 'matching guarded clear');
select pg_temp.check(rag_replace_project_chunks('d',pg_temp.digest('A'),pg_temp.batch('v3','A'),2)=1, 'guarded write');

update documents set confirmation_origin='' where id='d';
do $$ begin
  perform rag_replace_project_chunks('d',pg_temp.digest('A'),'[]',3);
  raise exception 'guarded clear accepted on ineligible document';
exception when sqlstate 'PT409' then null; end $$;
select pg_temp.check(rag_replace_project_chunks('d',null,'[]',null)=0, 'unconditional clear of revoked document');
update documents set confirmation_origin='user' where id='d';
select pg_temp.check(not exists(select from chunks where document_id='d'), 'reconfirmation cannot resurrect old chunks');
select rag_replace_project_chunks('d',pg_temp.digest('A'),pg_temp.batch('before-race','A'),4);

reset role;
select dblink_connect('worker',format('host=%L dbname=%L application_name=chunk_worker',
  split_part(current_setting('unix_socket_directories'),',',1),current_database()));
select dblink_exec('worker','set role authenticated');
select dblink_exec('worker',$q$set request.jwt.claim.sub='00000000-0000-0000-0000-000000000001'$q$);
create function pg_temp.await_worker_lock() returns void language plpgsql as $$
declare deadline timestamptz := clock_timestamp() + interval '5 seconds';
begin
  loop
    if exists(select 1 from pg_stat_activity where application_name='chunk_worker'
              and pg_backend_pid()=any(pg_blocking_pids(pid))) then return; end if;
    if clock_timestamp()>deadline then raise exception 'worker never waited for the document'; end if;
    perform pg_sleep(0.01);
  end loop;
end $$;

-- Observe an actual lock wait after revoke + reconfirm. Even the empty stale
-- batch sees the new revision when the reviewer commits the exact same text.
begin;
set local role authenticated;
select rag_apply_document_review('d',4,'A','ready',false,'[]') is not null;
select rag_apply_document_review('d',5,'A','ready',true,pg_temp.batch('winner','A')) is not null;
select pg_temp.check(array_agg(id)=array[md5('before-race')], 'reader sees previous complete snapshot')
from dblink('worker','select id from chunks join rag_chunk_embeddings on chunk_id=id where document_id=''d''') r(id text);
select dblink_send_query('worker',format('select rag_replace_project_chunks(%L,%L,%L,4)','d',pg_temp.digest('A'),'[]'));
select pg_temp.await_worker_lock();
commit;
do $$ begin
  perform * from dblink_get_result('worker') r(n integer);
  raise exception 'stale empty worker committed';
exception when sqlstate 'PT409' then null; end $$;
select * from dblink_get_result('worker') r(n integer);

set role authenticated;
do $$ begin
  perform rag_replace_project_chunks('d',pg_temp.digest('A'),pg_temp.batch('stale','A'),4);
  raise exception 'stale nonempty worker committed';
exception when sqlstate 'PT409' then null; end $$;
select pg_temp.check((select array_agg(id)=array[md5('winner')] from chunks where document_id='d')
  and exists(select from rag_chunk_embeddings where chunk_id=md5('winner')), 'winner IDs and vector survive ABA');

-- Reverse lock order: publish first. The extraction PATCH that waited must
-- invalidate even the just-committed rows and their vectors.
begin;
select rag_replace_project_chunks('d',pg_temp.digest('A'),pg_temp.batch('last','A'),6);
select dblink_send_query('worker',$q$update documents set confirmed=false where id='d' returning review_revision$q$);
select pg_temp.await_worker_lock();
commit;
select pg_temp.check(revision=7,'revocation waited and committed') from dblink_get_result('worker') r(revision bigint);
select dblink_disconnect('worker');
update documents set confirmed=true where id='d';
reset role;
select pg_temp.check(not exists(select from chunks where document_id='d')
  and (select count(*)=2 and bool_and(chunk_id in ('foreign-valid', md5('fresh-auto'))) from rag_chunk_embeddings), 'no resurrection or orphan vectors');
\echo document chunk consistency SQL checks passed
