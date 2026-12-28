package website.stardust.cloud;

import static website.stardust.cloud.CloudTasksInput.*;
import static website.stardust.cloud.DirectMaterialData.JSON;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.Map;
import java.util.Set;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.HttpStatus;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ResponseStatusException;

@Component
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectMaterialAdmission {
    private final DirectMaterialData data;
    private final DirectMaterialStorage storage;
    private final DirectEngine engine;
    private final CloudTasks tasks;
    private final boolean workerReady;
    private final boolean platformReady;
    private final String environment;
    @Value("${MEMBERSHIP_CHECKOUT_ENABLED:false}") private boolean membershipCheckout;

    DirectMaterialAdmission(DirectMaterialData data, DirectMaterialStorage storage, DirectEngine engine, CloudTasks tasks,
            @Value("${MATERIAL_WORKER_READY:false}") boolean workerReady,
            @Value("${MATERIAL_PLATFORM_JOBS_READY:false}") boolean platformReady,
            @Value("${VERCEL_ENV:local}") String environment) {
        this.data = data;
        this.storage = storage;
        this.engine = engine;
        this.tasks = tasks;
        this.workerReady = workerReady;
        this.platformReady = platformReady;
        this.environment = environment;
    }

    JsonNode submit(String auth, String pid, ObjectNode body, boolean consent) {
        fields(body, "revision", "kind", "target", "idempotency_key", "llm_config", "confirm_paid", "allow_empty_draft");
        String kind = match(body, "kind", "section|outline|figure|export|plan");
        String target = body.has("target") ? text(body, "target", 0, 80) : "";
        String key = text(body, "idempotency_key", 1, 120);
        long revision = number(body, "revision", 0);
        // The settings screen may submit its masked account view. Status flags are display-only.
        if (body.get("llm_config") instanceof ObjectNode profile) {
            for (String flag : Set.of("deepseek_ready", "has_api_key", "has_image_api_key")) {
                if (profile.has(flag)) require(profile.remove(flag).isBoolean() && engine.brokerEnabled());
            }
        }
        ObjectNode requestedConfig = body.hasNonNull("llm_config")
                ? fields(body.get("llm_config"), "provider", "model", "base_url", "api_key",
                        "image_model", "image_base_url", "image_api_key", "image_reuse_text")
                : JSON.objectNode().put("provider", "preset");
        for (String flag : Set.of("confirm_paid", "allow_empty_draft"))
            require(!body.has(flag) || body.get(flag).isBoolean());
        ObjectNode project = data.project(auth, pid);
        String owner = CloudIdentity.userId();
        // Recover a prior acceptance even if the project has since advanced. The scoped
        // find also checks the CURRENT track and the trusted job under the project lock.
        String track = MaterialSkills.registered(project.path("state"));
        JsonNode prior = data.find(auth, pid, key, track);
        if (!prior.isNull()) {
            // A recovered export still observes the current family's income preference.
            if (kind.equals("export") && Set.of("grant-application","motivation-scholarship").contains(track)) {
                var source = data.source(auth, project, 200);
                bounded(source);
                var request = JSON.objectNode().put("kind","export").put("target",target).set("source",source);
                JsonNode checked = engine.compute(auth, "material-context", request);
                if (checked == null || !checked.path("input_snapshot").isTextual()) throw SupabaseClient.unavailable();
            }
            return prior;
        }
        unavailableUnless(workerReady, "材料 Worker 尚未启用");
        if (revision != DirectProjectStore.revision(project)) throw DirectProjectStore.conflict();
        JsonNode state = project.path("state");
        JsonNode plan = null;
        switch (kind) {
            case "section", "plan" -> require(state.path("outline_confirmed").isBoolean()
                    && state.get("outline_confirmed").booleanValue() && CloudTasks.item(project.path("outline"), target) != null);
            case "figure" -> {
                plan = CloudTasks.item(state.path("_material_plans"), target);
                require(plan != null && plan.path("confirmed").isBoolean() && plan.get("confirmed").booleanValue());
            }
            case "export" -> {
                boolean draft = false;
                for (JsonNode item : project.path("outline"))
                    draft |= !project.path("sections").path(item.path("id").asText()).asText("").isBlank();
                if (!draft && !body.path("allow_empty_draft").asBoolean())
                    throw DirectProjectStore.invalid("尚无已保存的章节正文，请先保存或确认导出空白草稿。");
            }
        }
        boolean model = Set.of("section", "plan", "outline").contains(kind)
                || plan != null && "gpt".equals(plan.path("renderer").asText());
        ObjectNode config = null;
        boolean platform = false;
        if (model) {
            if (!body.path("confirm_paid").asBoolean()) throw DirectProjectStore.invalid("请明确确认本轮模型调用");
            config = requestedConfig;
            String provider = config.path("provider").asText("preset");
            require(Set.of("preset", "openai_compatible").contains(provider));
            platform = provider.equals("preset");
            if (platform) {
                unavailableUnless(platformReady, "平台材料模型任务暂不可用");
                if (membershipCheckout) data.requireMembership(auth, pid);
            }
        }
        String id = DirectProjectStore.newId();
        String savedSnapshot = null;
        if (model && !platform && engine.brokerEnabled()) {
            // A chapter can reference the current owner's saved profile, never a client-supplied credential.
            for (String keyField : Set.of("api_key", "image_api_key"))
                require(!config.has(keyField) || config.get(keyField).isTextual() && config.get(keyField).textValue().isEmpty());
            ObjectNode scope = DirectMaterialData.ids(pid).put("job_id", id).put("kind", kind).put("target", target);
            JsonNode reply = engine.compute(auth, "chapter-model-params", scope);
            fields(reply, "config_ciphertext");
            savedSnapshot = text(reply, "config_ciphertext", 40, 32000);
            config = null; // material-context computes the snapshot without handling any BYOK parameters.
        }
        var snapshot = data.source(auth, project, kind.equals("export") ? 200 : 30);
        snapshot.set("chunks", data.chunks(auth, pid));
        checkSources(snapshot);
        bounded(snapshot);
        var context = JSON.objectNode().put("kind", kind).put("target", target).put("private_retrieval", consent);
        context.set("source", snapshot);
        context.set("config", config);
        JsonNode parsed = engine.compute(auth, "material-context", context);
        if (parsed == null || !parsed.path("conflicting_requirements").isBoolean()) throw SupabaseClient.unavailable();
        if (model && parsed.get("conflicting_requirements").booleanValue())
            throw new ResponseStatusException(HttpStatus.CONFLICT, "适用要求存在同级冲突，请先确认");
        if (platform && "section".equals(kind)) {
            if (MaterialSkills.INNOVATION.equals(track) && !parsed.path("section_evidence").isBoolean()
                    || MaterialSkills.PERSONAL.contains(track) && !parsed.path("personal_section_needs_model").isBoolean())
                throw SupabaseClient.unavailable();
        }
        String root = DirectMaterialStorage.root(owner, pid, id);
        snapshot.put("job_id", id).put("base_revision", revision).put("paid", model).put("platform", platform)
                .put("input_snapshot", match(parsed, "input_snapshot", "[a-f0-9]{20}"))
                .put("environment", environment).put("output_path", root + ".zip");
        snapshot.set("spec", kind.equals("figure") ? parsed.get("spec") : null);
        if (model) {
            if (platform) snapshot.putObject("config").put("provider", "preset");
            else if (savedSnapshot != null) {
                snapshot.putObject("config").put("provider", "saved_byok");
                snapshot.put("config_ciphertext", savedSnapshot);
            } else snapshot.put("config_ciphertext", text(parsed, "config_ciphertext", 40, 32000));
        }
        if (consent && parsed.has("private_retrieval")) {
            checkHits(snapshot.path("chunks"), parsed.get("private_retrieval"));
            snapshot.set("private_retrieval", parsed.get("private_retrieval"));
        }
        stageFiles(auth, owner, pid, root, kind, snapshot);
        bounded(snapshot);
        if (!snapshot.path("documents").equals(data.documents(auth, pid))
                || !snapshot.path("chunks").equals(data.chunks(auth, pid)))
            throw DirectProjectStore.conflict();
        ObjectNode args = DirectMaterialData.ids(pid).put("id", id).put("kind",kind).put("target",target)
                .put("idempotency",key).set("payload", snapshot);
        for (String hint : Set.of("section_evidence", "personal_section_needs_model"))
            if (parsed.has(hint)) args.set(hint, parsed.get(hint));
        JsonNode receipt = tasks.admit(CloudIdentity.token(auth), owner, args, true);
        if (receipt.path("conflict").asBoolean()) throw DirectProjectStore.conflict();
        if (!receipt.path("id").isTextual()) throw SupabaseClient.unavailable();
        return receipt;
    }

    private static void bounded(JsonNode source) {
        if (source.toString().getBytes(StandardCharsets.UTF_8).length > DirectMaterialData.MAX_CONTEXT)
            throw DirectMaterialData.tooLarge();
    }

    private static void unavailableUnless(boolean ready, String reason) {
        if (!ready) throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, reason);
    }

    private static void checkSources(ObjectNode snapshot) {
        var documents = new HashMap<String,JsonNode>();
        for (JsonNode doc : snapshot.path("documents")) {
            String id = doc.path("id").asText("");
            if (!id.matches(CloudTasksInput.ID) || documents.put(id, doc) != null)
                throw DirectProjectStore.conflict();
        }
        var ids = new java.util.HashSet<String>();
        for (JsonNode chunk : snapshot.path("chunks")) {
            String id = chunk.path("id").asText("");
            JsonNode document = documents.get(chunk.path("document_id").asText(""));
            if (id.isEmpty() || !ids.add(id) || document == null || !document.path("confirmed").asBoolean()
                    || !"user".equals(document.path("confirmation_origin").textValue())
                    || "template".equals(document.path("kind").textValue()))
                throw DirectProjectStore.conflict();
        }
    }

    private static void checkHits(JsonNode chunks, JsonNode cache) {
        Map<String,JsonNode> indexed = new HashMap<>();
        for (JsonNode chunk : chunks) indexed.put(chunk.path("id").asText(), chunk);
        require(cache.path("result").path("results").isArray());
        for (JsonNode hit : cache.at("/result/results")) {
            JsonNode chunk = indexed.get(hit.path("chunk_id").asText());
            if (chunk == null || !chunk.path("document_id").equals(hit.path("document_id"))
                    || !chunk.path("content").equals(hit.path("text")) || !chunk.path("source_ref").equals(hit.path("source_ref")))
                throw DirectProjectStore.conflict();
        }
    }

    private void stageFiles(String auth, String owner, String pid, String root, String kind, ObjectNode snap) {
        var downloads = snap.putArray("downloads");
        JsonNode spec = snap.path("spec");
        String renderer = spec.path("renderer").asText();
        if ("figure".equals(kind) || "export".equals(kind))
            snap.put("upload_url", storage.sign(auth, root + ".zip", true));
        if ("gpt".equals(renderer)) {
            String path = root + "-image.png";
            snap.put("image_path", path).put("image_upload_url", storage.sign(auth, path, true))
                    .put("image_download_url", storage.sign(auth, path, false));
        }
        if ("upload".equals(renderer)) {
            JsonNode image = CloudTasks.item(snap.path("documents"), spec.path("document_id").asText());
            require(image != null && image.path("content_type").asText().startsWith("image/"));
        }
        for (JsonNode doc : snap.path("documents")) {
            boolean export = "export".equals(kind) && Set.of("photo", "template").contains(doc.path("kind").asText());
            if (export || "upload".equals(renderer) && doc.path("id").equals(spec.path("document_id")))
                downloads.addObject().put("kind", "document").put("id", doc.path("id").asText())
                        .put("url", storage.sign(auth, DirectMaterialStorage.documentPath(owner, pid, doc), false));
        }
        if ("export".equals(kind)) for (JsonNode figure : snap.at("/project/diagrams")) {
            String previous = figure.path("material_job_id").asText("");
            if (!previous.isEmpty()) {
                stageFigure(auth, pid, previous, "figure", figure.path("id").asText(), downloads);
            }
        }
        String base = spec.path("base_asset_job").asText("");
        if (!base.isEmpty()) stageFigure(auth, pid, base, "base", spec.path("id").asText(), downloads);
    }

    private void stageFigure(String auth, String pid, String job, String kind, String target, ArrayNode downloads) {
        JsonNode raw = data.raw(auth, pid, job);
        if (!"completed".equals(raw.path("status").asText()) || !"figure".equals(raw.path("kind").asText())
                || ("figure".equals(kind) && !target.equals(raw.path("target").textValue())))
            throw new ResponseStatusException(HttpStatus.CONFLICT, "所选图表资产未完成或需要核对");
        String path = DirectMaterialStorage.root(CloudIdentity.userId(), pid, job) + ".zip";
        require(path.equals(raw.at("/payload/output_path").textValue()));
        downloads.addObject().put("kind", kind).put("id", target).put("url", storage.sign(auth, path, false));
    }
}
