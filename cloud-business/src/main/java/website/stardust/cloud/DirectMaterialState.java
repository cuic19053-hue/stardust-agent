package website.stardust.cloud;

import static website.stardust.cloud.CloudTasksInput.*;
import static website.stardust.cloud.DirectProjectStore.arr;
import static website.stardust.cloud.DirectProjectStore.obj;
import static website.stardust.cloud.DirectProjectStore.revision;
import static website.stardust.cloud.DirectProjectStore.missing;
import static website.stardust.cloud.DirectProjectStore.conflict;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.HashSet;
import java.util.Set;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.web.bind.annotation.*;

@RestController
@RequestMapping("/api/projects/{pid}/material")
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectMaterialState {
    private final DirectMaterialData data;
    private final DirectProjectStore projects;
    private final DirectEngine engine;
    private final CloudTasks tasks;
    private final DirectMaterialStorage storage;
    private final boolean workerReady;

    DirectMaterialState(DirectMaterialData data, DirectProjectStore projects, DirectEngine engine,
                        CloudTasks tasks, DirectMaterialStorage storage,
                        @Value("${MATERIAL_WORKER_READY:false}") boolean workerReady) {
        this.data = data;
        this.projects = projects;
        this.engine = engine;
        this.tasks = tasks;
        this.storage = storage;
        this.workerReady = workerReady;
    }

    @GetMapping
    ObjectNode get(@PathVariable String pid, @RequestHeader("Authorization") String auth) {
        ObjectNode project = data.project(auth, pid);
        ObjectNode result = obj().put("worker_ready", workerReady);
        result.set("context", DirectMaterialViews.view(project, data.documents(auth, pid)));
        result.set("requirements", project.path("state").path("_material_requirements").isArray()
                ? project.at("/state/_material_requirements") : arr());
        result.set("plans", project.path("state").path("_material_plans").isArray()
                ? project.at("/state/_material_plans") : arr());
        result.set("jobs", tasks.lookup(auth, "list", DirectMaterialData.ids(pid)));
        return result;
    }

    private ObjectNode current(String auth, String pid, JsonNode body) {
        ObjectNode project = data.project(auth, pid);
        if (number(body, "revision", 0) != revision(project)) throw conflict();
        return project;
    }

    private ObjectNode saveState(String auth, ObjectNode project, String key, JsonNode value) {
        ObjectNode state = project.get("state").deepCopy();
        state.set(key, value);
        return projects.save(auth, project, obj().set("state", state));
    }

    @PutMapping("/requirements")
    JsonNode requirements(@PathVariable String pid, @RequestHeader("Authorization") String auth,
                          @RequestBody ObjectNode body) {
        fields(body, "revision", "items");
        ObjectNode project = current(auth, pid, body);
        JsonNode rows = body.path("items");
        require(rows.isArray() && rows.size() <= 50);
        ArrayNode rules = arr();
        for (JsonNode row : rows) {
            ObjectNode rule = DirectMaterialSources.storedRule(row);
            require(rule != null);
            rules.add(rule);
        }
        return DirectMaterialViews.view(saveState(auth, project, "_material_requirements", rules), null);
    }

    @PostMapping("/acknowledge")
    JsonNode acknowledge(@PathVariable String pid, @RequestHeader("Authorization") String auth,
                         @RequestBody ObjectNode body) {
        fields(body, "revision", "snapshot", "nodes");
        ObjectNode project = current(auth, pid, body);
        JsonNode current = DirectMaterialViews.view(project, null);
        JsonNode nodes = body.path("nodes");
        require(nodes.isArray() && nodes.size() <= 100);
        if (!text(body, "snapshot", 1, 120).equals(current.path("snapshot").textValue())) throw conflict();
        JsonNode stale = current.path("stale");
        for (JsonNode node : nodes) {
            require(node.isTextual());
            if (!stale.isObject() || !stale.has(node.textValue())) throw conflict();
        }
        ObjectNode receipt = obj().set("snapshot", body.get("snapshot"));
        receipt.set("nodes", nodes);
        return DirectMaterialViews.view(saveState(auth, project, "_material_ack", receipt), null);
    }

    @PutMapping("/plans")
    ObjectNode plans(@PathVariable String pid, @RequestHeader("Authorization") String auth,
                     @RequestBody ObjectNode body) {
        fields(body, "revision", "items");
        ObjectNode project = current(auth, pid, body);
        require(body.path("items").isArray() && body.get("items").size() <= 30);
        JsonNode plans = engine.compute(auth, "figure-specs", obj().set("items", body.get("items")));
        if (!plans.isArray() || plans.size() != body.get("items").size()) throw SupabaseClient.unavailable();
        var ids = new HashSet<String>();
        var documents = new HashSet<String>();
        for (JsonNode doc : projects.documents(auth, pid)) documents.add(doc.path("id").asText());
        for (JsonNode item : plans) {
            String id = item.path("id").asText();
            require(ids.add(id) && CloudTasks.item(project.path("outline"), item.path("section_id").asText()) != null);
            for (JsonNode source : item.path("source_ids")) require(documents.contains(source.asText()));
            if (!item.path("document_id").asText("").isEmpty()) require(documents.contains(item.get("document_id").asText()));
            JsonNode old = CloudTasks.item(project.at("/state/_material_plans"), id);
            if (old != null && !figureContent(old).equals(figureContent(item))) ((ObjectNode) item).put("text_confirmed", false);
        }
        ObjectNode saved = saveState(auth, project, "_material_plans", plans);
        ObjectNode result = obj().set("plans", plans);
        result.set("context", DirectMaterialViews.view(saved, null));
        return result;
    }

    private static ObjectNode figureContent(JsonNode spec) {
        ObjectNode content = spec.deepCopy();
        content.remove(Set.of("confirmed", "text_confirmed"));
        return content;
    }

    @PostMapping("/figures/{figure}/confirm-text")
    JsonNode confirmText(@PathVariable String pid, @PathVariable String figure, @RequestHeader("Authorization") String auth,
                        @RequestBody ObjectNode body) {
        fields(body, "revision", "job_id", "image_sha256");
        ObjectNode project = current(auth, pid, body);
        String job = match(body, "job_id", ID);
        String hash = match(body, "image_sha256", "[a-f0-9]{64}");
        ArrayNode diagrams = project.get("diagrams").deepCopy();
        JsonNode asset = CloudTasks.item(diagrams, figure);
        if (!(asset instanceof ObjectNode row) || !row.hasNonNull("material_job_id")) throw missing();
        JsonNode scene = row.path("scene_text");
        if (!job.equals(row.path("material_job_id").textValue())) throw conflict();
        require(scene.isArray() && !scene.isEmpty());
        JsonNode raw = data.raw(auth, pid, job);
        if (!"figure".equals(raw.path("kind").asText()) || !figure.equals(raw.path("target").asText())
                || !"completed".equals(raw.path("status").asText()) || !scene.equals(raw.at("/result/asset/scene_text"))) throw conflict();
        String path = DirectMaterialStorage.root(CloudIdentity.userId(), pid, job) + ".zip";
        if (!path.equals(raw.at("/payload/output_path").textValue())) throw conflict();
        if (!storage.fileSha256(auth, path, "figure.png").equals(hash)) throw conflict();
        ObjectNode receipt = obj().put("job_id", job).put("sha256", hash).set("scene_text", scene);
        if (row.path("text_confirmed").asBoolean() && receipt.equals(row.get("text_confirmation"))) return DirectMaterialViews.view(project, null);
        row.put("text_confirmed", true).set("text_confirmation", receipt);
        return projects.save(auth, project, obj().set("diagrams", diagrams));
    }
}
