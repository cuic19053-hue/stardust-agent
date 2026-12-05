-- Accept the already provisioned JVM capability only at the six user-meter RPCs.
-- Keep their OIDs, execute grants, legacy backend authorization and ledger bodies.
begin;
set local search_path = pg_catalog;
do $migration$
declare
  target record;
  routine regprocedure;
  definition text;
  gate text;
  legacy_check constant text := 'perform public.workbench_check_backend(p_server_secret);';
begin
  perform 'material_private.java_submission_authorized(text)'::regprocedure;
  for target in select * from (values
      ('public.workbench_backend_consume_free_chat(uuid,text)', '8ee8eec7b902f11c4d3491ce14e1457b085eb64503429858e46a51c6e025c081'),
      ('public.workbench_backend_refund_free_chat(uuid,text)', '8fe2e714380c8e65c958a66ee24d9743e3339bb98ed06f48c0303fedb2ca28f9'),
      ('public.workbench_backend_reserve_usage(uuid,text,text,bigint,bigint,text)', 'd4d6d42660e3fafe589eb3e9248ed3d25a96e9578a19ba4efdfd822eeb3169f3'),
      ('public.workbench_backend_settle_usage(text,bigint,text,text)', '3e2197da4e6332b7ca82b8054997325df039c0c3f70fd57b05585a8ac2dc73ba'),
      ('public.workbench_backend_refund_usage(text,text,text)', '2c77bbe8c2df224b9acbd832253e97a0695ff6ff8803a74bd40d8b026983ca94'),
      ('public.workbench_switch_to_direct(text,uuid,text,bigint,text,text,text)', 'df46be7e62f2924815b986f5b6278412a3793a35635f9d1ca1628fca0955cfc2')
    ) as baseline(signature, digest)
  loop
    routine := target.signature::regprocedure;
    select pg_get_functiondef(oid) into definition from pg_proc
      where oid=routine and prosecdef and encode(sha256(convert_to(prosrc,'UTF8')), 'hex')=target.digest;
    if not found then
      raise exception 'Unexpected user billing RPC baseline: %', routine;
    end if;
    gate := 'material_private.java_submission_authorized(p_server_secret)';
    if routine = 'public.workbench_switch_to_direct(text,uuid,text,bigint,text,text,text)'::regprocedure then
      -- The same function has an anonymous job/lease path used by existing workers.
      -- A Java user command can switch only its authenticated owner's interactive hold.
      gate := gate || $scope$ and coalesce(nullif(current_setting('role',true),'none'),session_user)='authenticated'
        and p_owner=(select auth.uid()) and p_kind='' and p_job='' and p_lease=''$scope$;
    end if;
    execute regexp_replace(definition, 'perform public[.]workbench_check_backend[(]p_server_secret[)];',
      'if not coalesce(' || gate || ',false) then ' || legacy_check || ' end if;', 'i');
  end loop;
end $migration$;
commit;
