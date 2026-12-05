-- Existing named jobs and their callbacks stay active through migration. A
-- successful configuration replaces the named job transactionally.
begin;

create function billing_private.require_scheduler_origin(p_origin text) returns void
language plpgsql immutable set search_path='' as $$
declare host text; port text;
begin
  if p_origin is null or length(p_origin)>267 or p_origin !~ '^https://([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+([a-z]{2,63}|xn--[a-z0-9]([a-z0-9-]{0,57}[a-z0-9])?)(:[1-9][0-9]{0,4})?$' then
    raise exception 'public HTTPS scheduler origin required' using errcode='22023';
  end if;
  host := split_part(substr(p_origin,9),':',1);
  port := split_part(substr(p_origin,9),':',2);
  if length(host)>253 or host ~ '\.(arpa|localhost|localdomain|local|internal|lan|onion|invalid|example|test)$'
     or nullif(port,'')::int>65535 then
    raise exception 'public HTTPS scheduler origin required' using errcode='22023';
  end if;
end $$;
revoke all on function billing_private.require_scheduler_origin(text) from public, anon, authenticated;

-- Existing enabled review queues retain their previously configured destination.
alter table review_private.config add column callback_origin text;
update review_private.config set callback_origin='https://agent.stardust.website' where singleton and enabled;

create or replace function review_private.notify(p_run text) returns void
language plpgsql security definer set search_path='' as $$
declare d uuid; stamp text; secret text; origin text;
begin
  select callback_origin into origin from review_private.config where singleton and enabled;
  if origin is null then return; end if;
  select decrypted_secret into secret from vault.decrypted_secrets where name='stardust_review_worker';
  if secret is null then return; end if;
  update review_private.runs set notified_until=clock_timestamp()+interval '90 seconds'
    where id=p_run and status='pending' and (notified_until is null or notified_until<clock_timestamp());
  if not found then return; end if;
  insert into review_private.deliveries(run_id) values(p_run) returning id into d;
  stamp := extract(epoch from clock_timestamp())::bigint::text;
  perform net.http_post(url:=origin || '/api/reviews/internal/tick',
    body:=jsonb_build_object('delivery_id',d::text),
    headers:=jsonb_build_object('Content-Type','application/json',
      'x-review-timestamp',stamp,'x-review-signature',
      encode(extensions.hmac('stardust-review:'||d::text||':'||stamp,secret,'sha256'),'hex')),
    timeout_milliseconds:=55000);
end $$;

create function review_private.configure(p_backend text,p_worker text,p_enabled boolean,p_origin text) returns jsonb
language plpgsql security definer set search_path='' as $$
declare sid uuid; jid bigint;
begin
  perform public.workbench_check_backend(p_backend);
  if p_worker is null or octet_length(p_worker)<>64 then raise exception 'invalid capability'; end if;
  if p_enabled then perform billing_private.require_scheduler_origin(p_origin); end if;
  update review_private.config set callback_origin=case when p_enabled then p_origin end,
    worker_hash=pg_catalog.sha256(pg_catalog.convert_to(p_worker,'UTF8')),
    enabled=p_enabled where singleton;
  if not p_enabled then
    update review_private.runs set status=case when model_state='started' then 'needs_review' else 'pending' end,
      lease=null,lease_until=null,notified_until=null,updated_at=clock_timestamp()
      where status='running';
  end if;
  select id into sid from vault.secrets where name='stardust_review_worker';
  if sid is null then perform vault.create_secret(p_worker,'stardust_review_worker','Signs one-use review deliveries');
  else perform vault.update_secret(sid,p_worker,'stardust_review_worker','Signs one-use review deliveries'); end if;
  select cron.schedule('stardust-proposal-review','* * * * *','select review_private.dispatch()') into jid;
  return jsonb_build_object('enabled',p_enabled,'job_id',jid);
end $$;

create function billing_private.configure_scheduler(
  p_backend_secret text, p_worker_secret text, p_origin text
) returns jsonb language plpgsql security definer set search_path='' as $$
declare secret_id uuid; scheduled_job bigint;
begin
  perform public.workbench_check_backend(p_backend_secret);
  if p_worker_secret is null or octet_length(p_worker_secret) <> 64 or not exists (
    select 1 from billing_private.worker_capability
    where secret_hash=pg_catalog.sha256(pg_catalog.convert_to(p_worker_secret,'UTF8'))
  ) then raise exception 'worker capability required' using errcode='42501'; end if;
  perform billing_private.require_scheduler_origin(p_origin);
  select id into secret_id from vault.secrets where name='stardust_billing_reconcile_token';
  if secret_id is null then
    perform vault.create_secret(p_worker_secret,'stardust_billing_reconcile_token',
      'Credential used to sign short-lived billing scheduler ticks');
  else
    perform vault.update_secret(secret_id,p_worker_secret,'stardust_billing_reconcile_token',
      'Credential used to sign short-lived billing scheduler ticks');
  end if;
  select cron.schedule('stardust-billing-reconcile','*/5 * * * *',format($command$
    select net.http_post(
      url := %L,
      headers := jsonb_build_object(
        'Content-Type','application/json',
        'User-Agent','StardustBillingReconciler/1.0',
        'x-billing-scheduler-timestamp',t.tick,
        'x-billing-scheduler-signature',encode(extensions.hmac(
          'stardust-billing-tick:' || t.tick, t.secret, 'sha256'),'hex')
      ),
      body := '{}'::jsonb,
      timeout_milliseconds := 55000
    ) from (
      select extract(epoch from date_trunc('minute',clock_timestamp()))::bigint::text as tick,
        (select decrypted_secret from vault.decrypted_secrets
         where name='stardust_billing_reconcile_token') as secret
    ) t
  $command$, p_origin || '/api/admin/reconcile-usage')) into scheduled_job;
  return jsonb_build_object('status','configured','job_id',scheduled_job);
end $$;

-- Direct RPCs require an explicit destination. Legacy callers retain the old
-- argument lists, operator checks, job names, callback paths and HMAC formats.
create or replace function review_private.configure(p_backend text,p_worker text,p_enabled boolean) returns jsonb
language sql security definer set search_path=''
return review_private.configure(p_backend,p_worker,p_enabled,'https://agent.stardust.website');

create or replace function billing_private.configure_scheduler(p_backend_secret text,p_worker_secret text) returns jsonb
language sql security definer set search_path=''
return billing_private.configure_scheduler(p_backend_secret,p_worker_secret,'https://agent.stardust.website');

create function public.proposal_review_configure_direct(p_backend text,p_worker text,p_enabled boolean,p_origin text)
returns jsonb language sql security invoker set search_path=''
return review_private.configure(p_backend,p_worker,p_enabled,p_origin);

create function public.billing_reconciliation_scheduler_direct(p_backend_secret text,p_worker_secret text,p_origin text)
returns jsonb language sql security invoker set search_path=''
return billing_private.configure_scheduler(p_backend_secret,p_worker_secret,p_origin);

-- Submitting a review can notify immediately, before the next cron tick. Hold
-- the matching configuration stable through insertion and notification.
create function review_private.direct_scheduler_ready(p_worker text,p_origin text) returns boolean
language plpgsql security definer set search_path='' as $$
begin
  perform 1 from review_private.config where singleton and enabled and callback_origin=p_origin
    and worker_hash=sha256(convert_to(p_worker,'UTF8')) for share;
  return found;
end $$;

create function public.proposal_review_scheduler_ready(p_worker text,p_origin text) returns boolean
language sql security invoker set search_path=''
return review_private.direct_scheduler_ready(p_worker,p_origin);

create function public.proposal_review_submit_direct(p_worker text,p_origin text,p_secret text,p_args jsonb)
returns jsonb language sql security invoker set search_path=''
return case when review_private.direct_scheduler_ready(p_worker,p_origin)
  then review_private.user_api('submit',p_args,p_secret) else jsonb_build_object('unavailable',true) end;

revoke all on function review_private.direct_scheduler_ready(text,text), public.proposal_review_scheduler_ready(text,text),
  public.proposal_review_submit_direct(text,text,text,jsonb) from public,anon,authenticated;
grant execute on function review_private.direct_scheduler_ready(text,text), public.proposal_review_scheduler_ready(text,text)
  to anon,authenticated;
grant execute on function public.proposal_review_submit_direct(text,text,text,jsonb) to authenticated;

revoke all on function review_private.configure(text,text,boolean,text),
  billing_private.configure_scheduler(text,text,text), public.proposal_review_configure_direct(text,text,boolean,text),
  public.billing_reconciliation_scheduler_direct(text,text,text) from public,anon,authenticated;
grant execute on function review_private.configure(text,text,boolean,text),
  billing_private.configure_scheduler(text,text,text), public.proposal_review_configure_direct(text,text,boolean,text),
  public.billing_reconciliation_scheduler_direct(text,text,text) to anon,authenticated;
commit;
