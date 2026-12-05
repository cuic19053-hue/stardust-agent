-- Isolated test doubles for Vault, cron and pg_net. No requests leave PostgreSQL.
create schema vault;
create table vault.secrets(id uuid primary key default gen_random_uuid(),name text unique,secret text);
create view vault.decrypted_secrets as select id,name,secret as decrypted_secret from vault.secrets;
create function vault.create_secret(text,text,text) returns uuid language sql as $$
  insert into vault.secrets(secret,name) values($1,$2) returning id $$;
create function vault.update_secret(uuid,text,text,text) returns void language sql as $$
  update vault.secrets set secret=$2,name=$3 where id=$1 $$;
create schema cron;
create table cron.job(jobid bigint generated always as identity,jobname text unique,schedule text,command text);
create function cron.schedule(text,text,text) returns bigint language sql as $$
  insert into cron.job(jobname,schedule,command) values($1,$2,$3)
  on conflict(jobname) do update set schedule=excluded.schedule,command=excluded.command returning jobid $$;
create schema net;
create table net.requests(id bigint generated always as identity,url text,body jsonb,headers jsonb);
create function net.http_post(url text,body jsonb,params jsonb default '{}',headers jsonb default '{}',
  timeout_milliseconds int default 2000) returns bigint language sql as $$
  insert into net.requests(url,body,headers) values($1,$2,$4) returning id $$;
