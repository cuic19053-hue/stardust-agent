package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.node.*;
import java.util.HashMap;
import java.util.Map;
import java.util.UUID;
import org.springframework.core.env.Environment;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.HttpStatus;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ResponseStatusException;

/** Projects are always fetched with an owner filter and changed through material_patch. */
@Component
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectProjectStore {
    static final JsonNodeFactory JSON = JsonNodeFactory.instance;
    static final String PENDING_DELETE = "_direct_file_delete_revision";
    private static final ObjectMapper LEGACY_ROWS = new ObjectMapper();
    private static final String DOC_COLUMNS = "id,original_name,kind,content_type,extracted_text,extraction_status,"
            + "extraction_warning,low_confidence_count,confirmed,confirmation_origin,review_revision,created_at,storage_path";
    final SupabaseClient db;
    final CloudProjects cloud;

    private final Environment env;

    DirectProjectStore(CloudProjects cloud, SupabaseClient db, Environment env) {
        this.env = env;
        this.cloud = cloud;
        this.db = db;
    }

    static ObjectNode obj() { return JSON.objectNode(); }
    static ArrayNode arr() { return JSON.arrayNode(); }
    static String newId() { return UUID.randomUUID().toString().replace("-", ""); }
    static String token(String auth) { return CloudIdentity.token(auth); }

    static ResponseStatusException invalid(String detail) {
        return new ResponseStatusException(HttpStatus.UNPROCESSABLE_ENTITY, detail);
    }
    static ResponseStatusException missing() {
        return new ResponseStatusException(HttpStatus.NOT_FOUND, "项目或记录不存在");
    }
    static ResponseStatusException conflict() {
        return new ResponseStatusException(HttpStatus.CONFLICT, "项目已经变化，请刷新后核对。");
    }
    static String text(JsonNode body, String key, int min, int max) {
        JsonNode value = body.path(key);
        if (!value.isTextual()) throw invalid("字段格式有误：" + key);
        String s = value.textValue();
        int length = s.codePointCount(0, s.length());
        if (length < min || length > max) throw invalid("字段长度有误：" + key);
        return s;
    }
    static String clip(String s, int max) {
        return s.substring(0, s.offsetByCodePoints(0, Math.min(s.codePointCount(0,s.length()), max)));
    }
    static ObjectNode object(JsonNode body, String key) {
        if (body.get(key) instanceof ObjectNode value) return value;
        throw invalid("字段格式有误：" + key);
    }

    static ObjectNode dto(JsonNode row) {
        if (row == null || row.isNull()) throw missing();
        if (!(row instanceof ObjectNode raw)) throw SupabaseClient.unavailable();
        ObjectNode project = raw.deepCopy();
        for (String key : new String[]{"state", "outline", "sections", "diagrams"}) {
            JsonNode v = project.remove(key + "_json");
            boolean array = key.equals("outline") || key.equals("diagrams");
            if (v != null && v.isTextual()) {
                try { v = LEGACY_ROWS.readTree(v.textValue()); }
                catch (JsonProcessingException malformed) { throw SupabaseClient.unavailable(); }
            }
            if (v == null || v.isNull()) v = array ? arr() : obj();
            if (array ? !v.isArray() : !v.isObject()) throw SupabaseClient.unavailable();
            project.set(key, v);
        }
        return project;
    }

    ObjectNode find(String auth, String id) {
        if (!id.matches("[A-Za-z0-9_-]{1,128}")) throw missing();
        ObjectNode row = dto(cloud.get(auth, obj().put("project_id", id)).get("project"));
        if (!id.equals(row.path("id").textValue()) || !CloudIdentity.userId().equals(row.path("owner_id").textValue())) throw missing();
        if (row.path("state").path(PENDING_DELETE).isIntegralNumber())
            throw new ResponseStatusException(HttpStatus.CONFLICT, "项目附件正在清理，请重试删除。");
        return row;
    }

    static long revision(JsonNode project) {
        JsonNode value = project.path("material_revision");
        if (!value.isIntegralNumber() || !value.canConvertToLong() || value.longValue() < 0)
            throw SupabaseClient.unavailable();
        return value.longValue();
    }
    static void checkRevision(JsonNode current, JsonNode request) {
        if (!request.hasNonNull("expected_revision")) return;
        JsonNode expected = request.get("expected_revision");
        if (!expected.isIntegralNumber() || !expected.canConvertToLong() || expected.longValue() < 0)
            throw invalid("无效的项目版本");
        if (expected.longValue() != revision(current)) throw conflict();
    }

    private boolean material(JsonNode project) {
        if (!env.getProperty("MATERIAL_PIPELINE_ENABLED", Boolean.class, false)) return false;
        try {
            MaterialSkills.registered(project.path("state"));
            return true;
        } catch (ResponseStatusException unknown) { return false; }
    }

    ObjectNode view(ObjectNode project) {
        if (material(project)) {
            ObjectNode context = DirectMaterialViews.view(project, null);
            project.set("material", context.put("worker_ready",env.getProperty("MATERIAL_WORKER_READY",Boolean.class,false)));
        }
        return project;
    }

    ArrayNode list(String auth) {
        ArrayNode projects = arr();
        for (JsonNode raw : cloud.list(auth).required("projects")) {
            if (!CloudIdentity.userId().equals(raw.path("owner_id").textValue())) throw SupabaseClient.unavailable();
            projects.add(view(dto(raw)));
        }
        return projects;
    }

    ObjectNode prepare(ObjectNode project, ObjectNode fields) {
        ObjectNode updated = project.deepCopy().setAll(fields);
        return material(updated) ? DirectMaterialViews.prepare(project, fields) : fields;
    }

    ObjectNode save(String auth, ObjectNode current, ObjectNode fields) {
        if (fields.isEmpty()) return current;
        ObjectNode request = obj().put("project_id", current.path("id").asText())
                .put("expected_revision", revision(current)).set("fields", prepare(current,fields));
        return dto(cloud.update(auth, request).get("project"));
    }

    ArrayNode messages(String auth, String id, int limit) {
        JsonNode rows = cloud.snapshot(token(auth), "messages", id, limit);
        if (rows == null) rows = db.get(token(auth), "messages", Map.of("project_id","eq." + id,
            "select","role,content", "order","created_at.desc,id.desc","limit",String.valueOf(limit)));
        if (!rows.isArray()) throw SupabaseClient.unavailable();
        ArrayNode messages = arr();
        for (int i = rows.size() - 1; i >= 0; i--) messages.add(rows.get(i));
        return messages;
    }

    ArrayNode rows(String auth, String table, Map<String,String> query) {
        ArrayNode result = arr();
        Map<String,String> page = new HashMap<>(query);
        page.put("limit", "500");
        while (true) {
            page.put("offset", String.valueOf(result.size()));
            JsonNode rows = db.get(token(auth), table, page);
            if (!(rows instanceof ArrayNode batch)) throw SupabaseClient.unavailable();
            if (batch.isEmpty()) return result;
            result.addAll(batch);
        }
    }

    ArrayNode documents(String auth, String id) {
        JsonNode snapshot = cloud.snapshot(token(auth), "documents", id, 0);
        ArrayNode docs = snapshot instanceof ArrayNode local ? local : rows(auth, "documents", Map.of("project_id","eq." + id,
                "select", DOC_COLUMNS, "order","created_at.asc,id.asc"));
        for (JsonNode doc : docs) {
            if (!"template".equals(doc.path("kind").asText()) && !"user".equals(doc.path("confirmation_origin").asText()))
                ((ObjectNode)doc).put("confirmed", false);
        }
        return docs;
    }
}
