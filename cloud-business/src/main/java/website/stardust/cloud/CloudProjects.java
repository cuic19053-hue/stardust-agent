package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.JsonNodeFactory;
import com.fasterxml.jackson.databind.node.NullNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.time.Instant;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.HashMap;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.server.ResponseStatusException;

@RestController
@RequestMapping("/v1/projects")
class CloudProjects {
    private static final JsonNodeFactory JSON = JsonNodeFactory.instance;
    private static final Set<String> EDITABLE = Set.of("title", "level", "discipline", "school",
            "state", "outline", "sections", "diagrams", "template_document_id");
    private static final Map<String, String> JSON_COLUMNS = Map.of("state", "state_json",
            "outline", "outline_json", "sections", "sections_json", "diagrams", "diagrams_json");
    private final SupabaseClient client;
    @org.springframework.beans.factory.annotation.Autowired(required=false)
    private WorkspaceReads reads;

    JsonNode snapshot(String token, String view, String id, int count) {
        return reads == null ? null : reads.fetch(token, CloudIdentity.userId(), view, id, count);
    }
    @Value("${stardust.direct-workbench:false}")
    private boolean directWorkbench;

    CloudProjects(SupabaseClient client) {
        this.client = client;
    }

    @PostMapping("/create")
    ObjectNode create(@RequestHeader("Authorization") String authorization, @RequestBody ObjectNode input) {
        return createWithState(authorization, input, null);
    }

    ObjectNode createWithState(String authorization, ObjectNode input, ObjectNode state) {
        String token = CloudIdentity.token(authorization);
        ObjectNode row = JSON.objectNode();
        row.put("owner_id", CloudIdentity.userId());
        row.put("id", UUID.randomUUID().toString().replace("-", ""));
        row.put("title", createText(input, "title", 160, "我的大创项目"));
        row.put("level", createText(input, "level", 40, ""));
        row.put("discipline", createText(input, "discipline", 100, ""));
        row.put("school", createText(input, "school", 120, ""));
        if (state != null) row.set("state_json", state);
        JsonNode inserted = first(client.write(token, "POST", "projects", Map.of("select", "*"), row));
        if (inserted.isNull()) {
            throw new ResponseStatusException(HttpStatus.BAD_GATEWAY, "Project insert returned no row");
        }
        return project(inserted);
    }

    @PostMapping("/list")
    ObjectNode list(@RequestHeader("Authorization") String authorization) {
        String token = CloudIdentity.token(authorization);
        Map<String,String> query = new HashMap<>(Map.of("owner_id", ownerFilter(), "select", "*",
                "order", "id.asc", "limit", "100"));
        var projects = new ArrayList<JsonNode>();
        // The server may cap pages below our requested limit. An immutable cursor
        // keeps edits to updated_at from moving a project across that cursor.
        JsonNode snapshot = snapshot(token, "list", "", 0);
        if (snapshot != null) snapshot.forEach(projects::add);
        else while (true) {
            JsonNode page = client.get(token, "projects", Map.copyOf(query));
            if (page == null || !page.isArray()) throw SupabaseClient.unavailable();
            if (page.isEmpty()) break;
            page.forEach(projects::add);
            query.put("id", "gt." + page.get(page.size() - 1).required("id").asText());
        }
        // Stable sort retains database ID order when two updates share a timestamp.
        projects.sort(Comparator.comparing((JsonNode p) -> Instant.parse(p.required("updated_at").asText())).reversed());
        return JSON.objectNode().set("projects", JSON.arrayNode().addAll(projects));
    }

    @PostMapping("/get")
    ObjectNode get(@RequestHeader("Authorization") String authorization, @RequestBody ObjectNode input) {
        String token = CloudIdentity.token(authorization);
        return project(find(token, projectId(input)));
    }

    @PostMapping("/update")
    ObjectNode update(@RequestHeader("Authorization") String authorization, @RequestBody ObjectNode input) {
        String token = CloudIdentity.token(authorization);
        String id = projectId(input);
        ObjectNode fields = object(input, "fields");
        for (var field : fields.properties()) {
            if (!EDITABLE.contains(field.getKey())) {
                throw invalid("Unknown project field");
            }
        }
        // Direct engines and editors must submit the revision used to derive their fields.
        if (directWorkbench || input.hasNonNull("expected_revision")) {
            ObjectNode params = revisionParams(input, id);
            params.set("p_fields", fields);
            return checkedPatch(client.rpc(token, "material_patch", params));
        }
        if (fields.isEmpty()) {
            return project(find(token, id));
        }
        ObjectNode patch = JSON.objectNode();
        fields.properties().forEach(e -> patch.set(JSON_COLUMNS.getOrDefault(e.getKey(), e.getKey()), e.getValue()));
        patch.put("updated_at", Instant.now().toString());
        return project(first(client.write(token, "PATCH", "projects", ownedQuery(id, "*"), patch)));
    }

    @PostMapping("/amend")
    ObjectNode amend(@RequestHeader("Authorization") String authorization, @RequestBody ObjectNode input) {
        String token = CloudIdentity.token(authorization);
        ObjectNode params = revisionParams(input, projectId(input));
        params.set("p_documents", object(input, "document_versions"));
        params.set("p_fields", object(input, "fields"));
        return checkedPatch(client.rpc(token, "apply_notice_amendment", params));
    }

    // Called by the trusted store only after its attachment/worker artifact cleanup succeeds.
    @PostMapping("/delete")
    ObjectNode delete(@RequestHeader("Authorization") String authorization, @RequestBody ObjectNode input) {
        JsonNode deleted = first(client.write(CloudIdentity.token(authorization), "DELETE", "projects",
                ownedQuery(projectId(input), "id"), null));
        return JSON.objectNode().put("deleted", !deleted.isNull());
    }

    private JsonNode find(String token, String id) {
        JsonNode snapshot = snapshot(token, "one", id, 0);
        if (snapshot != null) return first(snapshot);
        Map<String, String> query = new HashMap<>(ownedQuery(id, "*"));
        query.put("limit", "1");
        return first(client.get(token, "projects", query));
    }

    private static Map<String, String> ownedQuery(String id, String select) {
        return Map.of("id", "eq." + id, "owner_id", ownerFilter(), "select", select);
    }

    private static String ownerFilter() {
        return "eq." + CloudIdentity.userId();
    }

    private static ObjectNode revisionParams(ObjectNode input, String id) {
        JsonNode revision = input.path("expected_revision");
        if (!revision.isIntegralNumber() || !revision.canConvertToLong() || revision.longValue() < 0) {
            throw invalid("Invalid project revision");
        }
        return JSON.objectNode().put("p_project_id", id).put("p_revision", revision.longValue());
    }

    private static ObjectNode checkedPatch(JsonNode result) {
        if (result != null && result.path("conflict").asBoolean(false)) {
            throw new ResponseStatusException(HttpStatus.CONFLICT, "Project revision conflict");
        }
        return project(result);
    }

    private static ObjectNode project(JsonNode row) {
        return JSON.objectNode().set("project", row);
    }

    private static JsonNode first(JsonNode rows) {
        if (rows == null || !rows.isArray()) {
            throw new ResponseStatusException(HttpStatus.BAD_GATEWAY, "Expected a project row list");
        }
        return rows.isEmpty() ? NullNode.instance : rows.get(0);
    }

    private static ObjectNode object(ObjectNode input, String key) {
        if (input.get(key) instanceof ObjectNode value) {
            return value;
        }
        throw invalid("Expected " + key);
    }

    private static String projectId(ObjectNode input) {
        String id = input.path("project_id").textValue();
        if (id == null || id.isBlank()) {
            throw invalid("Missing project ID");
        }
        return id;
    }

    private static String createText(ObjectNode input, String key, int limit, String fallback) {
        // Match Python str.strip(), including non-breaking spaces and NEXT LINE.
        String value = input.path(key).asText("").replaceAll("(?U)^[\\s\\x1c-\\x1f]+|[\\s\\x1c-\\x1f]+$", "");
        if (value.isEmpty()) {
            return fallback;
        }
        int length = Math.min(value.codePointCount(0, value.length()), limit);
        return value.substring(0, value.offsetByCodePoints(0, length));
    }

    private static ResponseStatusException invalid(String message) {
        return new ResponseStatusException(HttpStatus.BAD_REQUEST, message);
    }
}
