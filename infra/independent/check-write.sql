-- Run only in the temporary imported schema. Reset both identity sequences after explicit ID copy.
DO $reseed$
DECLARE t text; high_id bigint; seq regclass;
BEGIN
  FOREACH t IN ARRAY ARRAY['public.material_revisions','review_private.events'] LOOP
    seq:=pg_get_serial_sequence(t,'id')::regclass;
    IF seq IS NULL THEN RAISE EXCEPTION 'Missing identity'; END IF;
    EXECUTE format('SELECT max(id) FROM %s', t::regclass) INTO high_id;
    PERFORM setval(seq,coalesce(high_id,1),high_id IS NOT NULL);
    IF nextval(seq)<=coalesce(high_id,0) THEN RAISE EXCEPTION 'Bad sequence'; END IF;
    PERFORM setval(seq,coalesce(high_id,1),high_id IS NOT NULL);
  END LOOP;
END $reseed$;
BEGIN;
SET LOCAL statement_timeout='15s';
DO $probe$
DECLARE sample_project text; foreign_project text; actor uuid; previous_id bigint; new_id bigint; updated int;
BEGIN
 SELECT id,owner_id INTO STRICT sample_project,actor FROM public.projects ORDER BY id LIMIT 1;
 SELECT id INTO STRICT foreign_project FROM public.projects WHERE owner_id<>actor LIMIT 1;
 SELECT coalesce(max(id),0) INTO previous_id FROM public.material_revisions;
 INSERT INTO public.material_revisions(project_id,section_id,content,source) VALUES(sample_project,'probe','temporary','probe') RETURNING id INTO new_id;
 IF new_id<=previous_id THEN RAISE EXCEPTION 'Bad insert'; END IF;
 PERFORM set_config('request.jwt.claims',json_build_object('sub',actor,'role','authenticated')::text,true);
 SET LOCAL ROLE authenticated;
 IF NOT EXISTS(SELECT 1 FROM public.material_revisions WHERE id=new_id) THEN RAISE EXCEPTION 'Missing revision'; END IF;
 IF has_table_privilege('authenticated','public.material_revisions','INSERT') THEN RAISE EXCEPTION 'Unexpected grant'; END IF;
 BEGIN
   UPDATE public.projects SET state_json=state_json WHERE id=foreign_project;
   GET DIAGNOSTICS updated=ROW_COUNT;
   IF updated<>0 THEN RAISE EXCEPTION 'Cross-user edit'; END IF;
 EXCEPTION WHEN insufficient_privilege THEN NULL;
 END;
 BEGIN
   UPDATE public.workbench_credit_wallets SET balance_micro_cny=balance_micro_cny WHERE user_id=actor;
   RAISE EXCEPTION 'Unexpected wallet access';
 EXCEPTION WHEN insufficient_privilege THEN NULL;
 END;
 RESET ROLE;
END $probe$;
ROLLBACK;
SELECT 'sequences validated',2,'isolated write rolled back','ok';
