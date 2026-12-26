-- New reviews select the new model; existing review records keep their model.
begin;
set local search_path = pg_catalog;
do $migration$
declare
  definition text;
  marker text := 'case when mode=''model'' then ''deepseek-v4-flash'' else '''' end';
begin
  select pg_get_functiondef(oid) into strict definition from pg_proc
    where oid='review_private.user_api(text,jsonb,text)'::regprocedure
      and prosecdef and proconfig=array['search_path=""'];
  if (length(definition) - length(replace(definition, marker, ''))) / length(marker) <> 1 then
    raise exception 'Unexpected review submission function';
  end if;
  execute replace(definition, marker,
    'case when mode=''model'' then ''deepseek-v4.1-flash'' else '''' end');
end $migration$;
commit;
