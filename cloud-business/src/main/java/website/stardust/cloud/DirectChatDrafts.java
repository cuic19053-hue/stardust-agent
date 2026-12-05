package website.stardust.cloud;

import static website.stardust.cloud.DirectProjectStore.*;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.web.bind.annotation.*;

@RestController
@RequestMapping("/api/projects/{id}/chat-drafts")
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectChatDrafts {
    private final DirectProjectStore projects;
    private final DirectMaterialReview reviews;
    private final DirectEngine engine;
    DirectChatDrafts(DirectProjectStore projects, DirectMaterialReview reviews, DirectEngine engine) {
        this.projects = projects;
        this.reviews = reviews;
        this.engine = engine;
    }

    private ObjectNode source(String auth, ObjectNode project) {
        String id = project.path("id").textValue();
        ObjectNode input = obj().set("project", project);
        input.set("documents", projects.documents(auth, id));
        input.set("messages", projects.messages(auth, id, 200));
        return input;
    }

    @GetMapping
    JsonNode preview(@PathVariable String id, @RequestHeader("Authorization") String auth) {
        return engine.compute(auth, "draft-analysis", source(auth, projects.find(auth, id)));
    }

    @PostMapping("/confirm")
    JsonNode confirm(@PathVariable String id, @RequestHeader("Authorization") String auth, @RequestBody ObjectNode body) {
        CloudTasksInput.fields(body, "snapshot", "items");
        CloudTasksInput.match(body, "snapshot", "[0-9a-f]{64}");
        JsonNode selected = body.path("items");
        CloudTasksInput.require(selected.isArray() && !selected.isEmpty() && selected.size() <= 40);
        ObjectNode project = projects.find(auth, id);
        ObjectNode input = source(auth, project);
        input.set("selection", body);
        JsonNode result = engine.compute(auth, "draft-analysis", input);
        ObjectNode fields = CloudTasksInput.fields(result.path("fields"), "state", "outline", "sections");
        if (!fields.path("sections").isObject() || !fields.path("state").isObject() || !fields.path("outline").isArray()
                || !result.path("backups").isArray() || !result.path("checks").isObject()) throw SupabaseClient.unavailable();
        ObjectNode params = obj().put("p_project_id", id).put("p_revision", revision(project));
        params.set("p_backups", result.get("backups"));
        params.set("p_fields", projects.prepare(project, fields));
        JsonNode row = projects.db.rpc(token(auth), "confirm_chat_draft", params);
        if (row.isNull()) throw missing();
        if (row.path("conflict").asBoolean()) throw conflict();
        ObjectNode answer = obj().put("saved", selected.size()).put("material_revision", revision(row));
        answer.set("claim_audit", result.get("checks"));
        answer.put("notice", result.at("/checks/warnings").isEmpty() ? "草稿已保存。" : "草稿已保存，仍有关键事实待核对。");
        answer.set("review", reviews.afterSave(auth, project, "chat_draft"));
        return answer;
    }
}
