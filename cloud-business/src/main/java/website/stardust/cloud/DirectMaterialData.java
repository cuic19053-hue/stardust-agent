package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.JsonNodeFactory;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.util.HashMap;
import java.util.Map;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.HttpStatus;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ResponseStatusException;

@Component
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectMaterialData {
    static final JsonNodeFactory JSON = JsonNodeFactory.instance;
    static final int MAX_CONTEXT = 7_000_000;
    private static final ObjectMapper MAPPER = new ObjectMapper();
    private final SupabaseClient db;
    private final CloudProjects projects;
    private final String readerSecret;
    private final boolean enabled;
    private final DirectEngine engine;

    DirectMaterialData(SupabaseClient db, CloudProjects projects, DirectEngine engine,
            @Value("${MATERIAL_SUBMIT_SECRET:}") String readerSecret,
            @Value("${MATERIAL_PIPELINE_ENABLED:false}") boolean pipeline,
            @Value("${MATERIAL_HARDENED_READY:false}") boolean hardened) {
        this.db = db;
        this.projects = projects;
        this.readerSecret = readerSecret;
        this.engine = engine;
        this.enabled = pipeline && hardened && (engine.brokerEnabled() ||
                readerSecret.length() >= 32 && readerSecret.equals(readerSecret.strip()));
    }

    static ObjectNode ids(String pid) {
        if (!pid.matches(CloudTasksInput.ID)) throw missing();
        return JSON.objectNode().put("project_id", pid);
    }

    static ResponseStatusException missing() {
        return new ResponseStatusException(HttpStatus.NOT_FOUND, "未找到项目、任务或文件");
    }

    ObjectNode project(String auth, String pid) {
        if (!enabled) throw missing();
        JsonNode row = projects.get(auth, ids(pid)).path("project");
        if (!(row instanceof ObjectNode) || !pid.equals(row.path("id").textValue())
                || !CloudIdentity.userId().equals(row.path("owner_id").textValue())) throw missing();
        ObjectNode project = DirectProjectStore.dto(row);
        project.remove("owner_id");
        MaterialSkills.registered(project.path("state"));
        return project;
    }

    void requireMembership(String auth, String pid) {
        DirectPurchaseEntitlements.requireProjectCoverage(db, auth, pid);
    }

    JsonNode find(String auth, String pid, String key, String skill) {
        var args = JSON.objectNode().put("p_action", "find");
        args.set("p_args", ids(pid).put("idempotency", key).put("skill_id", skill));
        JsonNode result = db.rpc(CloudIdentity.token(auth), "material_jobs_api", args);
        if (result == null || (!result.isNull() && (!pid.equals(result.path("project_id").textValue())
                || !result.path("id").isTextual()))) throw SupabaseClient.unavailable();
        return result;
    }

    JsonNode raw(String auth, String pid, String id) {
        if (!id.matches(CloudTasksInput.ID)) throw missing();
        JsonNode job;
        if (engine.brokerEnabled()) {
            job = brokerResult(auth, pid, id);
        } else {
            ObjectNode args = JSON.objectNode().put("p_action", "raw").put("p_secret", readerSecret);
            args.set("p_args", ids(pid).put("id", id));
            job = db.rpc(CloudIdentity.token(auth), "material_jobs_api", args);
        }
        if (job == null || !id.equals(job.path("id").textValue()) || !pid.equals(job.path("project_id").textValue())
                || !CloudIdentity.userId().equals(job.path("owner_id").textValue())) throw missing();
        return job;
    }

    private JsonNode brokerResult(String auth, String pid, String id) {
        var query = ids(pid).put("id", id);
        JsonNode first = engine.compute(auth, "ops-material-result", query);
        if (first == null || !first.has("page")) return first;
        long size = CloudTasksInput.number(first, "size", 1);
        if (size > 16_000_000) throw tooLarge();
        String hash = CloudTasksInput.match(first, "digest", "[a-f0-9]{64}");
        var bytes = new ByteArrayOutputStream((int) size);
        JsonNode page = first;
        try {
            while (true) {
                if (page == null || !hash.equals(page.path("digest").textValue()) ||
                        CloudTasksInput.number(page, "size", 1) != size ||
                        CloudTasksInput.number(page, "offset", 0) != bytes.size() || !page.path("page").isTextual())
                    throw SupabaseClient.unavailable();
                byte[] part = page.get("page").binaryValue();
                if (part.length != Math.min(2_500_000, size - bytes.size())) throw SupabaseClient.unavailable();
                bytes.writeBytes(part);
                if (bytes.size() == size) break;
                page = engine.compute(auth, "ops-material-result", query.put("offset", bytes.size()).put("digest", hash));
            }
            byte[] joined = bytes.toByteArray();
            if (!hash.equals(DirectMaterialJobs.hex(joined))) throw SupabaseClient.unavailable();
            return MAPPER.readTree(joined);
        } catch (IOException invalid) {
            throw SupabaseClient.unavailable();
        }
    }

    private ArrayNode rows(String auth, String table, Map<String,String> filters, int limit) {
        var query = new HashMap<>(filters);
        ArrayNode result = JSON.arrayNode();
        int bytes = 0;
        while (result.size() < limit) {
            query.put("offset", Integer.toString(result.size()));
            query.put("limit", Integer.toString(Math.min(500, limit - result.size())));
            JsonNode page = db.get(CloudIdentity.token(auth), table, query);
            if (page == null || !page.isArray()) throw SupabaseClient.unavailable();
            if (page.isEmpty()) break;
            bytes += page.toString().getBytes(java.nio.charset.StandardCharsets.UTF_8).length;
            if (bytes > MAX_CONTEXT) throw tooLarge();
            result.addAll((ArrayNode) page);
        }
        return result;
    }

    static ResponseStatusException tooLarge() {
        return new ResponseStatusException(HttpStatus.PAYLOAD_TOO_LARGE, "本次上下文过大，请拆分项目资料");
    }

    ArrayNode documents(String auth, String pid) {
        ArrayNode docs = rows(auth, "documents", Map.of("select", "*", "project_id", "eq." + pid,
                "order", "created_at.asc,id.asc"), Integer.MAX_VALUE);
        for (JsonNode doc : docs) {
            if (!pid.equals(doc.path("project_id").textValue())) throw SupabaseClient.unavailable();
            if (!"template".equals(doc.path("kind").asText()) && !"user".equals(doc.path("confirmation_origin").asText()))
                ((ObjectNode) doc).put("confirmed", false);
            ((ObjectNode) doc).remove("stored_path");
        }
        return docs;
    }

    ArrayNode chunks(String auth, String pid) {
        ArrayNode chunks = rows(auth, "chunks", Map.of("select", "*,documents!inner(confirmed,kind)",
                "project_id", "eq." + pid, "documents.project_id", "eq." + pid, "documents.confirmed", "eq.true",
                "documents.confirmation_origin", "eq.user", "documents.kind", "neq.template", "order", "id.asc"),
                Integer.MAX_VALUE);
        for (JsonNode chunk : chunks) {
            ObjectNode item = (ObjectNode) chunk;
            if (!pid.equals(item.path("project_id").textValue())) throw SupabaseClient.unavailable();
            item.remove("documents");
            item.set("embedding", item.remove("embedding_json"));
        }
        return chunks;
    }

    ArrayNode messages(String auth, String pid, int count) {
        ArrayNode messages = rows(auth, "messages", Map.of("select", "role,content", "project_id", "eq." + pid,
                "order", "created_at.desc,id.desc"), count);
        ArrayNode ordered = JSON.arrayNode();
        for (int i = messages.size() - 1; i >= 0; i--) ordered.add(messages.get(i));
        return ordered;
    }

    ObjectNode source(String auth, ObjectNode project, int messages) {
        String pid = project.path("id").asText();
        ObjectNode result = JSON.objectNode();
        result.set("project", project);
        result.set("documents", documents(auth, pid));
        result.set("messages", messages(auth, pid, messages));
        return result;
    }
}
