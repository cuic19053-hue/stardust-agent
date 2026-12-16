-- Only feed this into the private database import pipe.
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL timezone='UTC';
SET LOCAL search_path=pg_catalog;
COPY (
WITH snapshots AS (
 SELECT owner_id AS owner,'list' AS kind,'' AS pid,0 AS n,jsonb_agg(p ORDER BY id)::text AS body
 FROM public.projects p GROUP BY owner_id HAVING count(*)<=100
 UNION ALL SELECT owner_id,'one',id,0,jsonb_build_array(p)::text FROM public.projects p
 UNION ALL SELECT p.owner_id,'documents',p.id,0,coalesce(jsonb_agg(to_jsonb(d)-'project_id' ORDER BY d.created_at,d.id)
      FILTER(WHERE d.id IS NOT NULL),'[]')::text
 FROM public.projects p LEFT JOIN public.documents d ON p.id=d.project_id GROUP BY p.owner_id,p.id HAVING count(d.id)<=500
 UNION ALL SELECT p.owner_id,'messages',p.id,w.n,coalesce((
    SELECT jsonb_agg(jsonb_build_object('role',role,'content',content) ORDER BY created_at DESC,id DESC)
    FROM (SELECT role,content,created_at,id FROM public.messages WHERE project_id=p.id ORDER BY created_at DESC,id DESC LIMIT w.n) t
 ),'[]')::text FROM public.projects p CROSS JOIN (VALUES (40),(41),(80),(200)) w(n)
)
SELECT * FROM snapshots WHERE current_database()='stardust_stage' AND current_setting('listen_addresses')=''
 AND octet_length(body)<=6291456 ORDER BY 1,2,3,4
) TO STDOUT;
COMMIT;
