package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.JsonNodeFactory;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.HttpStatus;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ResponseStatusException;

@Component
@ConditionalOnProperty(name="stardust.direct-workbench",havingValue="true")
class DirectDocumentStore {
    static final JsonNodeFactory JSON = JsonNodeFactory.instance;
    private static final List<String> PUBLIC_FIELDS = List.of("id", "original_name", "kind", "content_type",
            "extracted_text", "extraction_status", "extraction_warning", "low_confidence_count", "confirmed",
            "confirmation_origin", "review_revision", "created_at", "storage_path");
    final SupabaseClient db;

    private final DirectProjectStore projects;

    DirectDocumentStore(SupabaseClient db, DirectProjectStore projects) {
        this.db = db;
        this.projects = projects;
    }

    static ResponseStatusException error(int status, String message) {
        return new ResponseStatusException(HttpStatus.valueOf(status), message);
    }

    static String id(String value) {
        if (value == null || !value.matches("[a-f0-9]{32}")) throw error(422, "材料或项目编号无效");
        return value;
    }

    static String newId() {
        return UUID.randomUUID().toString().replace("-", "");
    }

    static ObjectNode row(JsonNode rows) {
        if (!rows.isArray() || rows.size() > 1) throw SupabaseClient.unavailable();
        if (rows.isEmpty()) return null;
        if (rows.get(0) instanceof ObjectNode obj) return obj;
        throw SupabaseClient.unavailable();
    }

    static ObjectNode publicDocument(JsonNode doc) {
        ObjectNode out = JSON.objectNode();
        PUBLIC_FIELDS.forEach(field -> out.set(field, doc.get(field)));
        out.put("confirmed", doc.path("confirmed").asBoolean() && (doc.path("kind").asText().equals("template")
                || doc.path("confirmation_origin").asText().equals("user")));
        return out;
    }

    ObjectNode project(String token, String pid) {
        return projects.find("Bearer " + token, id(pid));
    }

    ObjectNode find(String token, String did) {
        ObjectNode doc = row(db.get(token, "documents", Map.of("select", "*", "id", "eq." + id(did))));
        if (doc != null && !did.equals(doc.path("id").textValue())) throw SupabaseClient.unavailable();
        return doc;
    }

    ObjectNode document(String token, String did) {
        ObjectNode doc = find(token, did);
        if (doc == null) throw error(404, "材料不存在");
        project(token, doc.path("project_id").asText());
        return doc;
    }

    void patchProject(String token, ObjectNode project, ObjectNode fields) {
        projects.save("Bearer " + token, project, fields);
    }

    static long revision(JsonNode row, String field) {
        JsonNode v = row.path(field);
        if (!v.isIntegralNumber() || !v.canConvertToLong() || v.longValue() < 0) throw SupabaseClient.unavailable();
        return v.longValue();
    }

    ObjectNode register(String token, ObjectNode metadata) {
        String did = metadata.path("id").asText();
        ObjectNode existing = find(token, did);
        if (existing != null) return match(existing, metadata);
        try {
            ObjectNode saved = row(db.write(token, "POST", "documents", Map.of("select", "*"), metadata));
            if (saved == null) throw SupabaseClient.unavailable();
            return match(saved, metadata);
        } catch (ResponseStatusException ex) {
            if (ex.getStatusCode().value() == 409 || ex.getStatusCode().is5xxServerError()) {
                try {
                    existing = find(token, did);
                } catch (ResponseStatusException lookupFailure) {
                    // A failed reconciliation read says nothing about the original insert.
                    throw SupabaseClient.unavailable();
                }
                if (existing != null) return match(existing, metadata);
            }
            throw ex;
        }
    }

    private ObjectNode match(ObjectNode row, ObjectNode metadata) {
        for (var field : metadata.properties()) {
            if (!field.getValue().equals(row.get(field.getKey()))) throw error(409, "材料编号已经用于其他上传");
        }
        return row;
    }
}
