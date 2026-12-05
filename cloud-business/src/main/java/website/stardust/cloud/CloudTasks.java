package website.stardust.cloud;

import static website.stardust.cloud.CloudTasksInput.*;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.JsonNodeFactory;
import com.fasterxml.jackson.databind.node.NullNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.Set;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.server.ResponseStatusException;

@RestController
@RequestMapping("/v1/tasks")
class CloudTasks {
    private final SupabaseClient client;
    private final CloudDatabaseBroker broker;

    CloudTasks(SupabaseClient client, CloudDatabaseBroker broker) {
        this.client = client;
        this.broker = broker;
    }

    private JsonNode jobs(String token, String action, ObjectNode args) {
        ObjectNode params = JsonNodeFactory.instance.objectNode().put("p_action", action);
        params.set("p_args", args);
        JsonNode result = client.rpc(token, "material_jobs_api", params);
        return result == null ? NullNode.instance : result;
    }

    @PostMapping("/{action:list|find|get|cancel}")
    JsonNode lookup(@RequestHeader("Authorization") String authorization, @PathVariable String action,
                    @RequestBody ObjectNode args) {
        switch (action) {
            case "list" -> fields(args, "project_id");
            case "find" -> {
                fields(args, "project_id", "idempotency");
                text(args, "idempotency", 1, 120);
            }
            case "get", "cancel" -> {
                fields(args, "project_id", "id");
                match(args, "id", "[a-zA-Z0-9_-]{1,120}");
            }
            default -> throw new ResponseStatusException(HttpStatus.NOT_FOUND);
        }
        match(args, "project_id", "[a-zA-Z0-9_-]{1,120}");
        return jobs(CloudIdentity.token(authorization), action, args);
    }

    @PostMapping("/submit")
    JsonNode submit(@RequestHeader("Authorization") String authorization, @RequestBody ObjectNode args) {
        return admit(CloudIdentity.token(authorization), CloudIdentity.userId(), args);
    }

    JsonNode admit(String token, String owner, ObjectNode args) {
        return admit(token, owner, args, false);
    }

    JsonNode admit(String token, String owner, ObjectNode args, boolean directWorkbench) {
        fields(args, "id", "project_id", "kind", "target", "idempotency", "payload", "section_evidence",
            "personal_section_needs_model");
        String projectId = match(args, "project_id", ID);
        String requestKey = text(args, "idempotency", 1, 120);
        String id = match(args, "id", ID);
        String kind = match(args, "kind", "section|outline|plan|figure|export");
        String target = text(args, "target", 0, 80);
        ObjectNode payload = fields(args.path("payload"), "job_id", "project", "base_revision",
            "input_snapshot", "documents", "chunks", "messages", "spec", "paid", "platform", "downloads",
            "environment", "config", "config_ciphertext", "private_retrieval", "output_path", "upload_url",
            "image_path", "image_upload_url", "image_download_url");
        require(id.equals(payload.path("job_id").textValue()) &&
            projectId.equals(payload.path("project").path("id").textValue()));
        require(payload.path("project").isObject() && !payload.path("project").has("owner_id"));
        JsonNode project = payload.get("project");
        JsonNode state = project.path("state");
        String skill = MaterialSkills.registered(state);
        boolean platformSection = kind.equals("section") && payload.path("platform").isBoolean()
            && payload.get("platform").booleanValue();
        JsonNode evidence = args.remove("section_evidence");
        require(evidence == null || (platformSection && MaterialSkills.INNOVATION.equals(skill) && evidence.isBoolean()));
        JsonNode personal = args.remove("personal_section_needs_model");
        boolean personalPlatformSection = platformSection && MaterialSkills.PERSONAL.contains(skill);
        require(personal == null || (personalPlatformSection && personal.isBoolean()));

        // Resolve the caller's request key before checking a potentially stale snapshot.
        ObjectNode lookup = JsonNodeFactory.instance.objectNode().put("project_id", projectId)
            .put("idempotency", requestKey).put("skill_id", skill);
        JsonNode existing = jobs(token, "find", lookup);
        if (!existing.isNull()) {
            if (!existing.path("id").isTextual() || !projectId.equals(existing.path("project_id").textValue()))
                throw SupabaseClient.unavailable();
            return existing;
        }
        // A lost receipt can be recovered even if the user has since removed the target chapter.
        require(!personalPlatformSection || personal != null);
        match(payload, "input_snapshot", "[a-f0-9]{20}");
        long revision = number(payload, "base_revision", 0);
        require(number(payload.path("project"), "material_revision", 0) == revision);
        for (String name : Set.of("documents", "chunks", "messages", "downloads"))
            require(payload.path(name).isArray());

        boolean modelCall = switch (kind) {
            case "section", "plan" -> {
                require(state.path("outline_confirmed").isBoolean() && state.get("outline_confirmed").booleanValue());
                require(item(project.path("outline"), target) != null);
                yield true;
            }
            case "figure" -> {
                JsonNode plan = item(state.path("_material_plans"), target);
                JsonNode spec = payload.path("spec");
                require(plan != null && plan.path("confirmed").isBoolean() && plan.get("confirmed").booleanValue()
                    && target.equals(spec.path("id").textValue()));
                String renderer = plan.path("renderer").asText("svg");
                require(Set.of("svg", "python", "upload", "overlay", "gpt").contains(renderer));
                require(renderer.equals(spec.path("renderer").textValue()));
                yield renderer.equals("gpt");
            }
            case "outline" -> true;
            default -> false;
        };
        require(payload.path("paid").isBoolean() && payload.get("paid").booleanValue() == modelCall);
        boolean savedProfile = directWorkbench && modelCall && "saved_byok".equals(payload.at("/config/provider").textValue());
        boolean preset = modelCall && !savedProfile && !payload.has("config_ciphertext");
        if (preset) {
            ObjectNode config = fields(payload.path("config"), "provider");
            require("preset".equals(config.path("provider").textValue()));
        } else if (savedProfile) {
            fields(payload.path("config"), "provider");
            require(text(payload, "config_ciphertext", 40, 32000).matches("[A-Za-z0-9_=-]+"));
        } else if (modelCall) {
            require(!payload.has("config") && text(payload, "config_ciphertext", 40, 32000).matches("[A-Za-z0-9_=-]+"));
        } else {
            require(!payload.has("config") && !payload.has("config_ciphertext"));
        }
        require(payload.path("platform").isBoolean() && payload.get("platform").booleanValue() == preset);
        String root = owner + "/" + projectId + "/_material/" + id;
        require((root + ".zip").equals(payload.path("output_path").textValue()));
        if (payload.has("image_path")) require((root + "-image.png").equals(payload.get("image_path").textValue()));
        // The RPC locks the project and repeats duplicate/active-target and revision checks before insert.
        long required = preset ? CloudTasksInference.required(skill, project, kind, target, payload,
            evidence != null && evidence.booleanValue(), personal != null && personal.booleanValue()) : 0;
        payload.put("owner_id", owner).put("business_runtime", "spring-boot");
        if (directWorkbench) payload.put("direct_workbench", true);
        ((ObjectNode) project).put("owner_id", owner);
        args.put("required_micro_cny", required);
        JsonNode receipt = broker.submit(token, args);
        if (receipt == null || !receipt.isObject()) throw SupabaseClient.unavailable();
        if (receipt.path("insufficient_credits").isBoolean() && receipt.get("insufficient_credits").booleanValue())
            throw new ResponseStatusException(HttpStatus.PAYMENT_REQUIRED, "积分不足");
        return receipt;
    }

    @PostMapping("/result")
    JsonNode result(@RequestHeader("Authorization") String authorization, @RequestBody ObjectNode args) {
        return lookup(authorization, "get", args);
    }

    @PostMapping("/apply")
    JsonNode apply(@RequestHeader("Authorization") String authorization, @RequestBody ObjectNode args) {
        fields(args, "project_id", "id", "revision", "fields");
        ObjectNode ids = args.deepCopy().retain("project_id","id");
        JsonNode job = result(authorization, ids);
        if (!"completed".equals(job.path("status").asText()))
            throw new ResponseStatusException(HttpStatus.CONFLICT, "Task cannot be applied");
        JsonNode saved = job.path("result");
        if (saved.path("applied").asBoolean()) return saved;
        number(args, "revision", 0); // material_apply compares the immutable job revision under the project lock.
        JsonNode content = args.path("fields");
        switch (job.path("kind").asText()) {
            case "section" -> {
                fields(content, "state", "sections");
                require(content.path("state").isObject() && saved.path("content").isTextual() &&
                    saved.get("content").equals(content.path("sections").path(job.path("target").asText())));
            }
            case "plan" -> {
                fields(content, "state");
                require(item(content.path("state").path("_material_plans"), saved.path("plan").path("id").asText()) != null);
            }
            case "figure" -> {
                fields(content, "state", "diagrams");
                JsonNode figure = item(content.path("diagrams"), job.path("target").asText());
                require(figure != null && job.get("id").equals(figure.path("material_job_id")));
            }
            case "export" -> fields(content);
            default -> throw new ResponseStatusException(HttpStatus.CONFLICT, "Task cannot be applied");
        }
        return broker.apply(CloudIdentity.token(authorization), args);
    }

    static JsonNode item(JsonNode items, String id) {
        if (!items.isArray() || id.isEmpty()) return null;
        for (JsonNode item : items) if (id.equals(item.path("id").textValue())) return item;
        return null;
    }
}
