package website.stardust.cloud;

import static website.stardust.cloud.DirectMaterialData.*;
import static website.stardust.cloud.CloudTasksInput.fields;
import static website.stardust.cloud.CloudTasksInput.require;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.Base64;
import java.util.HexFormat;
import java.util.Set;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.HttpStatus;
import jakarta.servlet.http.HttpServletResponse;
import java.io.IOException;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.server.ResponseStatusException;

@RestController
@RequestMapping("/api/projects/{pid}/material")
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectMaterialJobs {
    private final DirectMaterialData data;
    private final DirectMaterialAdmission admission;
    private final CloudTasks tasks;
    private final DirectEngine engine;
    private final DirectMaterialStorage storage;
    private final DirectMaterialReview review;

    DirectMaterialJobs(DirectMaterialData data, DirectMaterialAdmission admission, CloudTasks tasks,
            DirectEngine engine, DirectMaterialStorage storage, DirectMaterialReview review) {
        this.data = data;
        this.admission = admission;
        this.tasks = tasks;
        this.engine = engine;
        this.storage = storage;
        this.review = review;
    }

    @PostMapping("/jobs")
    @ResponseStatus(HttpStatus.ACCEPTED)
    JsonNode submit(@RequestHeader("Authorization") String auth, @PathVariable String pid, @RequestBody ObjectNode body,
            @RequestHeader(name="X-Private-Rag-Consent", defaultValue="") String consent,
            @RequestHeader(name="X-Private-Rag-Project", defaultValue="") String scope) {
        return admission.submit(auth, pid, body, pid.equals(scope) && "cloudflare-bge-m3-v1".equals(consent));
    }

    @GetMapping("/jobs")
    JsonNode list(@RequestHeader("Authorization") String auth, @PathVariable String pid) {
        data.project(auth, pid);
        return tasks.lookup(auth, "list", ids(pid));
    }

    @GetMapping("/{type:jobs|exports}/by-request/{requestId}")
    JsonNode find(@RequestHeader("Authorization") String auth, @PathVariable String pid, @PathVariable String requestId,
            @PathVariable String type) {
        require(requestId.matches(CloudTasksInput.ID));
        data.project(auth, pid);
        JsonNode job = tasks.lookup(auth, "find", ids(pid).put("idempotency", requestId));
        if (job.isNull() || ("exports".equals(type) && !"export".equals(job.path("kind").asText()))) throw missing();
        return job;
    }

    private static ObjectNode jobIds(String pid, String id) {
        if (!id.matches(CloudTasksInput.ID)) throw missing();
        return ids(pid).put("id", id);
    }

    @GetMapping("/jobs/{id}")
    JsonNode status(@RequestHeader("Authorization") String auth, @PathVariable String pid, @PathVariable String id) {
        data.project(auth, pid);
        JsonNode job = tasks.lookup(auth, "get", jobIds(pid, id));
        if (job.isNull()) throw missing();
        return job;
    }

    @PostMapping("/jobs/{id}/cancel")
    JsonNode cancel(@RequestHeader("Authorization") String auth, @PathVariable String pid, @PathVariable String id) {
        JsonNode job = status(auth, pid, id);
        if (!Set.of("pending","running").contains(job.path("status").asText())) return job;
        try {
            JsonNode cancelled = tasks.lookup(auth, "cancel", jobIds(pid, id));
            if (cancelled.isNull()) throw missing();
            return cancelled;
        } catch (ResponseStatusException error) {
            JsonNode latest = status(auth, pid, id);
            if (!Set.of("pending","running").contains(latest.path("status").asText())) return latest;
            throw error;
        }
    }

    private JsonNode completed(String auth, String pid, String id, boolean applying) {
        JsonNode status = tasks.lookup(auth, "get", jobIds(pid, id));
        if ("needs_review".equals(status.path("status").asText()))
            throw new ResponseStatusException(HttpStatus.CONFLICT, "这项材料需要核对后才能使用。");
        if (!"completed".equals(status.path("status").asText()))
            throw applying ? new ResponseStatusException(HttpStatus.CONFLICT, "任务未完成") : missing();
        JsonNode job = data.raw(auth, pid, id);
        if (!"completed".equals(job.path("status").asText()) || !job.path("result").isObject())
            throw new ResponseStatusException(HttpStatus.CONFLICT, "任务结果已变化");
        return job;
    }

    @PostMapping("/jobs/{id}/apply")
    JsonNode apply(@RequestHeader("Authorization") String auth, @PathVariable String pid, @PathVariable String id,
            @RequestBody(required=false) ObjectNode body) {
        if (body != null) {
            fields(body, "use_unreviewed_draft");
            require(!body.has("use_unreviewed_draft") || body.get("use_unreviewed_draft").isBoolean());
        }
        ObjectNode project = data.project(auth, pid);
        JsonNode raw = completed(auth, pid, id, true);
        String kind = raw.path("kind").asText(), target = raw.path("target").asText();
        ObjectNode result = raw.get("result").deepCopy();
        if ("outline".equals(kind)) return result.put("applied", false).put("confirmed", false);
        if (result.path("applied").asBoolean()) return receipt(auth, project, kind, target, result);
        if (DirectProjectStore.revision(project) < CloudTasksInput.number(raw.path("payload"), "base_revision", 0))
            throw DirectProjectStore.conflict();
        ObjectNode fields = JSON.objectNode();
        ObjectNode state = project.get("state").deepCopy();
        switch (kind) {
            case "section" -> {
                if (incomplete(result) && (body == null || !body.path("use_unreviewed_draft").asBoolean()))
                    throw new ResponseStatusException(HttpStatus.CONFLICT, "本轮检查未完成，请先查看草稿并选择是否使用。");
                if (!result.path("content").isTextual()) throw SupabaseClient.unavailable();
                ObjectNode sections = project.get("sections").deepCopy();
                sections.set(target, result.get("content"));
                fields.set("sections", sections);
                ObjectNode source = state.withObjectProperty("_material_output_inputs").putObject(target)
                        .put("snapshot", raw.at("/payload/input_snapshot").asText());
                source.set("sources", result.has("evidence") ? result.get("evidence") : JSON.arrayNode());
                source.put("blocks_version", DirectMaterialSources.digest(sections.get(target)));
                fields.set("state", state);
            }
            case "plan" -> {
                JsonNode plan = result.path("plan");
                if (!plan.path("id").isTextual()) throw SupabaseClient.unavailable();
                ObjectNode input = JSON.objectNode().set("items", JSON.arrayNode().add(plan));
                JsonNode specs = engine.compute(auth, "figure-specs", input);
                if (specs == null || !specs.isArray() || specs.size() != 1
                        || !plan.get("id").equals(specs.get(0).path("id"))) throw SupabaseClient.unavailable();
                state.set("_material_plans", replaced(state.path("_material_plans"), specs.get(0)));
                fields.set("state", state);
            }
            case "figure" -> {
                if (!(result.get("asset") instanceof ObjectNode saved) || !target.equals(saved.path("id").asText()))
                    throw SupabaseClient.unavailable();
                // Verify the finished image is readable before exposing it in the project.
                storage.fileSha256(auth, outputPath(pid, id, raw), "figure.png");
                ObjectNode asset = saved.deepCopy().put("material_job_id", id).put("text_confirmed", false);
                asset.remove("text_confirmation");
                fields.set("diagrams", replaced(project.path("diagrams"), asset));
            }
            case "export" -> { }
            default -> throw new ResponseStatusException(HttpStatus.CONFLICT, "任务类型不支持应用");
        }
        if (!fields.isEmpty()) fields = DirectMaterialViews.prepare(project, fields);
        var args = jobIds(pid, id).put("revision", CloudTasksInput.number(raw.path("payload"), "base_revision", 0));
        args.set("fields", fields);
        JsonNode applied = tasks.apply(auth, args);
        if (!(applied instanceof ObjectNode saved)) throw SupabaseClient.unavailable();
        if ("section".equals(kind) && saved.path("applied").asBoolean())
            saved.set("review", review.afterSave(auth, project));
        return receipt(auth, project, kind, target, saved);
    }

    private ObjectNode receipt(String auth, ObjectNode project, String kind, String target, ObjectNode result) {
        if (!"section".equals(kind) || !result.path("applied").asBoolean() || result.hasNonNull("conflict_status")) return result;
        ObjectNode latest = data.project(auth, project.get("id").asText());
        if (CloudTasks.item(latest.path("outline"), target) == null || !latest.path("sections").path(target).equals(result.path("content")))
            return result.put("conflict_status", "user_edit_preserved").put("notice", "正文随后有更新，生成稿保留在任务区。");
        return result.put("material_revision", DirectProjectStore.revision(latest));
    }

    private static ArrayNode replaced(JsonNode original, JsonNode value) {
        var result = JSON.arrayNode();
        for (JsonNode item : original) if (!value.path("id").equals(item.path("id"))) result.add(item);
        return result.add(value);
    }

    static boolean incomplete(JsonNode result) {
        return result.path("review_incomplete").asBoolean() || result.path("revision_incomplete").asBoolean()
            || !result.path("grounding_issues").isEmpty() || "review_failed".equals(result.path("status").asText())
            || "failed".equals(result.at("/review_card/review_status").asText());
    }

    static MessageDigest sha256() {
        try { return MessageDigest.getInstance("SHA-256"); }
        catch (NoSuchAlgorithmException e) { throw new IllegalStateException(e); }
    }

    static String hex(byte[] bytes) { return HexFormat.of().formatHex(sha256().digest(bytes)); }

    private String outputPath(String pid, String id, JsonNode raw) {
        String path = DirectMaterialStorage.root(CloudIdentity.userId(), pid, id) + ".zip";
        require(path.equals(raw.at("/payload/output_path").textValue()));
        return path;
    }

    @GetMapping("/jobs/{id}/files/{name}")
    void download(@RequestHeader("Authorization") String auth, @PathVariable String pid, @PathVariable String id,
            @PathVariable String name, @RequestParam(defaultValue="false") boolean current,
            HttpServletResponse response) throws IOException {
        if (!name.matches(DirectMaterialStorage.FILE)) throw missing();
        data.project(auth, pid);
        JsonNode job = completed(auth, pid, id, false);
        boolean export = "export".equals(job.path("kind").asText());
        try (var file = storage.stage(auth, outputPath(pid, id, job), name, export)) {
            if (export) checkExport(auth, pid, id, job, name, current, file.wordHash());
            setFileHeaders(response, name, job, file);
            // Synchronous servlet transfer keeps cleanup in scope on success and client disconnect.
            file.copyTo(response.getOutputStream());
        }
    }

    private void checkExport(String auth, String pid, String id, JsonNode job, String name,
            boolean current, String wordHash) {
        boolean word = name.equals("proposal.docx");
        ObjectNode submitted = JSON.objectNode();
        for (String key : Set.of("project", "documents", "messages")) submitted.set(key, job.path("payload").get(key));
        var input = JSON.objectNode().put("current", word && current).put("job_id", id);
        input.set("submitted", submitted);
        input.set("live", data.source(auth, data.project(auth, pid), 200));
        JsonNode check = engine.compute(auth, "material-export-check", input);
        if (check == null || !check.path("current").isBoolean() || !check.path("omitted").isBoolean())
            throw SupabaseClient.unavailable();
        if (!check.get("current").booleanValue())
            throw new ResponseStatusException(HttpStatus.CONFLICT, "项目已更新，请重新导出。");
        if (check.get("omitted").booleanValue() && (!(word || "proposal.pdf".equals(name) || name.startsWith("page-"))
                || wordHash.isEmpty() || !wordHash.equals(check.path("word_sha256").textValue())))
            throw new ResponseStatusException(HttpStatus.CONFLICT, "请按当前收入使用偏好重新导出。");
    }

    private static void setFileHeaders(HttpServletResponse response, String name, JsonNode job,
            DirectMaterialStorage.StagedFile file) {
        response.setHeader("Cache-Control", "private, no-store");
        response.setHeader("X-Content-Type-Options", "nosniff");
        response.setHeader("Content-Disposition", "attachment; filename=\"" + name + "\"");
        response.setContentLengthLong(file.size());
        String type = switch (name.substring(name.lastIndexOf('.') + 1)) {
            case "docx" -> "application/vnd.openxmlformats-officedocument.wordprocessingml.document";
            case "png" -> "image/png";
            case "pdf" -> "application/pdf";
            case "json" -> "application/json";
            default -> "application/octet-stream";
        };
        if ("proposal.docx".equals(name)) response.setHeader("Repr-Digest", "sha-256=:" + Base64.getEncoder().encodeToString(file.digest()) + ":");
        if ("figure.png".equals(name) && "figure".equals(job.path("kind").asText()))
            response.setHeader("X-Figure-SHA256", HexFormat.of().formatHex(file.digest()));
        response.setContentType(type);
    }
}
