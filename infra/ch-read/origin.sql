BEGIN;
SET LOCAL lock_timeout='2s';
CREATE FUNCTION public.ch_workspace_v1(p_view text,p_project text,p_size int,p_known text)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path=pg_catalog SET timezone='UTC' AS $ch$
DECLARE u uuid:=auth.uid(); b text; h text;
BEGIN
 IF u IS NULL OR p_project IS NULL OR p_size IS NULL THEN RETURN NULL; END IF;
 IF p_view='list' AND p_project='' AND p_size=0 THEN
  SELECT jsonb_agg(t ORDER BY id)::text INTO b FROM (SELECT id,owner_id,title,level,discipline,school,state_json,outline_json,sections_json,diagrams_json,template_document_id,created_at,updated_at,material_revision FROM public.projects WHERE owner_id=u ORDER BY id LIMIT 101) t;
  IF jsonb_array_length(b::jsonb)>100 THEN RETURN NULL; END IF;
 ELSIF p_view='one' AND p_size=0 THEN
  SELECT jsonb_agg(t)::text INTO b FROM (SELECT id,owner_id,title,level,discipline,school,state_json,outline_json,sections_json,diagrams_json,template_document_id,created_at,updated_at,material_revision FROM public.projects WHERE owner_id=u AND id=p_project) t;
 ELSIF p_view='messages' AND p_size IN (40,41,80,200) THEN
  SELECT jsonb_agg(jsonb_build_object('role',role,'content',content) ORDER BY created_at DESC,id DESC)::text INTO b FROM (SELECT m.id,m.created_at,m.role,m.content FROM public.messages m JOIN public.projects p ON m.project_id=p.id WHERE p.owner_id=u AND p.id=p_project ORDER BY m.created_at DESC,m.id DESC LIMIT p_size) t;
 ELSIF p_view='documents' AND p_size=0 THEN
  SELECT jsonb_agg(t ORDER BY created_at,id)::text INTO b FROM (SELECT d.id,d.original_name,d.kind,d.content_type,d.extracted_text,d.extraction_status,d.extraction_warning,d.low_confidence_count,d.confirmed,d.confirmation_origin,d.review_revision,d.created_at,d.storage_path FROM public.documents d JOIN public.projects p ON d.project_id=p.id WHERE p.owner_id=u AND p.id=p_project ORDER BY d.created_at,d.id LIMIT 501) t;
  IF jsonb_array_length(b::jsonb)>500 THEN RETURN NULL; END IF;
 ELSE RETURN NULL;
 END IF;
 b:=coalesce(b,'[]');
 IF octet_length(b)>6291456 THEN RETURN NULL; END IF;
 h:=encode(sha256(convert_to(b,'UTF8')),'hex');
 RETURN jsonb_build_object('owner',u,'digest',h,'payload',CASE WHEN h=p_known THEN NULL ELSE b END);
END $ch$;
REVOKE ALL ON FUNCTION public.ch_workspace_v1(text,text,int,text) FROM PUBLIC,anon,service_role;
GRANT EXECUTE ON FUNCTION public.ch_workspace_v1(text,text,int,text) TO authenticated;
NOTIFY pgrst,'reload schema';
COMMIT;
