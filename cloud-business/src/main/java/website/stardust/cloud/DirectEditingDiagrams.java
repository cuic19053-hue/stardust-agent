package website.stardust.cloud;

import static website.stardust.cloud.DirectProjectStore.*;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.*;
import java.util.Base64;
import java.util.HexFormat;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.*;
import org.springframework.web.server.ResponseStatusException;
import org.springframework.web.bind.annotation.*;

@RestController
@RequestMapping("/api/projects/{id}")
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectEditingDiagrams {
    private final DirectProjectStore store;
    private final DirectProjectFiles files;
    private final DirectEngine engine;
    private final String submissionSecret;
    DirectEditingDiagrams(DirectProjectStore store, DirectProjectFiles files, DirectEngine engine,
                         @Value("${STARDUST_JAVA_SUBMISSION_SECRET}") String submissionSecret) {
        this.submissionSecret=submissionSecret;
        this.store=store;
        this.files=files;
        this.engine=engine;
    }

    @PostMapping("/diagrams")
    ObjectNode save(@RequestHeader("Authorization") String auth, @PathVariable String id, @RequestBody ObjectNode body) {
        ObjectNode project = store.find(auth,id);
        checkRevision(project,body);
        String title = text(body,"title",1,100);
        JsonNode raw = body.path("nodes");
        if (!raw.isArray() || raw.size()<2 || raw.size()>12) throw invalid("流程图须包含 2–12 个步骤。");
        ArrayNode nodes = arr();
        for (JsonNode value : raw) {
            if (!value.isTextual()) throw invalid("步骤须为文字。");
            if (!value.textValue().isBlank()) nodes.add(clip(value.textValue().strip(),80));
        }
        if (nodes.size()<2) throw invalid("一张流程图至少需要两个步骤。");
        String did = body.has("diagram_id") ? text(body,"diagram_id",0,80) : "";
        did = clip((did.isEmpty() ? title : did).replaceAll("[^a-zA-Z0-9_-]","_"),40);
        if (did.isEmpty()) did="diagram";
        String png = "";
        try {
            JsonNode rendered = engine.compute(auth,"project-render-diagram",obj().set("nodes",nodes));
            png = rendered.path("png").asText("");
        } catch (ResponseStatusException failure) {
            if (!failure.getStatusCode().is5xxServerError()) throw failure;
        }
        String preview = png.isEmpty() ? "" : files.uploadFigure(auth,id,picture(png,"image/png"));
        ObjectNode diagram = obj().put("id",did).put("title",title).put("preview",preview).set("nodes",nodes);
        ArrayNode diagrams = excluding(project,did);
        diagrams.add(diagram);
        saveDiagrams(auth,project,diagrams,preview);
        ObjectNode result = obj().put("success",true).put("warning", png.isEmpty()
                ? "图表暂未渲染，流程节点已保存，Word 中将附可编辑步骤。" : "");
        if (!preview.isEmpty()) diagram.put("preview_url","/api/projects/"+id+"/diagrams/"+did+"/preview");
        return result.set("diagram",diagram);
    }

    @PostMapping("/images/generate")
    ObjectNode generate(@RequestHeader("Authorization") String auth, @PathVariable String id, @RequestBody ObjectNode body) {
        ObjectNode project = store.find(auth,id);
        String prompt = text(body,"prompt",5,2000).strip();
        String hash;
        try {
            hash = HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(prompt.getBytes(StandardCharsets.UTF_8)));
        } catch (NoSuchAlgorithmException impossible) { throw new IllegalStateException(impossible); }
        // Old clients can recover the same prompt. New clients create a key per explicit intent.
        String key = "legacy." + hash;
        if (body.has("idempotency_key")) {
            key = text(body,"idempotency_key",1,120);
            if (!key.matches("[A-Za-z0-9_-]+")) throw invalid("无效的生图请求编号");
        }
        ObjectNode params = obj().put("p_secret",submissionSecret).put("p_project",id).put("p_key",key).put("p_hash",hash);
        JsonNode expected = body.path("expected_revision");
        if (!expected.isMissingNode() && !expected.isNull() &&
                (!expected.isIntegralNumber() || !expected.canConvertToLong() || expected.longValue()<0)) throw invalid("无效的项目版本");
        JsonNode receipt = intent(auth,params,"claim",obj().put("revision",expected.asLong(revision(project))));
        boolean invoke = receipt.path("status").asText().equals("invoke");
        DirectProjectFiles.Picture file = null;
        if (invoke) {
            ObjectNode input = obj().put("project_id",id).set("request",body);
            try {
                JsonNode generated = engine.compute(auth,"project-image",input);
                if (generated == null) throw SupabaseClient.unavailable();
                file = picture(generated.path("content_base64").textValue(),generated.path("mime").textValue());
                // Retry only the durable write after a transient acknowledgement failure.
                try {
                    receipt = intent(auth,params,"stage",generated);
                } catch (ResponseStatusException failure) {
                    if (!failure.getStatusCode().is5xxServerError()) throw failure;
                    receipt = intent(auth,params,"stage",generated);
                }
            } catch (ResponseStatusException failure) {
                // A 402 is returned at credit reservation, before contacting the image provider.
                if (failure.getStatusCode().value()==402) {
                    intent(auth,params,"unfunded",obj());
                    throw failure;
                }
                try { intent(auth,params,"uncertain",obj()); }
                catch (ResponseStatusException unacknowledged) { failure.addSuppressed(unacknowledged); }
                throw uncertainImage(id,key);
            }
        }
        if (receipt.path("status").asText().equals("staged")) {
            if (file == null) file = picture(receipt.path("content_base64").textValue(),receipt.path("mime").textValue());
            String path = receipt.required("preview").textValue();
            files.ensureGenerated(auth,id,receipt.required("id").textValue(),path,file);
            receipt = intent(auth,params,"ready",obj());
            if (receipt.path("status").asText().matches("missing|deleting")) files.discardFigure(auth,id,path);
        }
        if (receipt.path("status").asText().equals("ready")) {
            ObjectNode latest = store.find(auth,id);
            // Staging registers the object for deletion and advances the revision once.
            if (invoke && revision(latest) != revision(project)+1) throw imageConflict();
            String did = receipt.required("id").textValue();
            ObjectNode diagram = obj().put("id",did).put("kind","generated_image").put("title",clip(prompt,80))
                    .put("preview",receipt.required("preview").textValue());
            diagram.putArray("nodes");
            ArrayNode diagrams = ((ArrayNode)latest.required("diagrams")).deepCopy().add(diagram);
            ObjectNode fields = store.prepare(latest,obj().set("diagrams",diagrams));
            receipt = intent(auth,params,"apply",obj().put("revision",revision(latest)).set("fields",fields));
        }
        return switch (receipt.path("status").asText()) {
            case "applied" -> {
                ObjectNode diagram = ((ObjectNode)receipt.required("diagram")).deepCopy();
                diagram.put("preview_url","/api/projects/" + id + "/diagrams/" + diagram.required("id").textValue() + "/preview");
                yield obj().set("diagram",diagram);
            }
            case "claimed" -> throw new ResponseStatusException(HttpStatus.CONFLICT,"配图正在处理中，请稍后用原请求编号重试。");
            case "uncertain" -> throw uncertainImage(id,key);
            case "conflict" -> throw imageConflict();
            case "mismatch" -> throw new ResponseStatusException(HttpStatus.CONFLICT,"该生图编号已用于另一条描述。");
            case "removed" -> throw new ResponseStatusException(HttpStatus.GONE,"这张配图已从项目移除。");
            case "unfunded" -> throw new ResponseStatusException(HttpStatus.PAYMENT_REQUIRED,"本次申请时积分不足。");
            case "missing" -> throw missing();
            case "deleting" -> throw conflict();
            default -> throw SupabaseClient.unavailable();
        };
    }

    private JsonNode intent(String auth,ObjectNode params,String action,JsonNode args) {
        JsonNode result = store.db.rpc(token(auth),"direct_project_image",params.deepCopy().put("p_action",action).set("p_args",args));
        if (result == null || !result.isObject()) throw SupabaseClient.unavailable();
        return result;
    }

    private static ResponseStatusException uncertainImage(String project,String key) {
        return new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE,"生图结果待核对。请用原编号重试以查询结果；"
                + "如仍待核对，请将项目编号 " + project + " 和请求编号 " + key + " 提供给支持人员核对用量和文件。");
    }

    private static ResponseStatusException imageConflict() {
        return new ResponseStatusException(HttpStatus.CONFLICT,"项目已变化，请使用原请求编号重试以恢复配图。");
    }

    private static DirectProjectFiles.Picture picture(String base64, String claimed) {
        if (base64 == null || base64.length()>16_000_000) throw SupabaseClient.unavailable();
        try {
            var picture = DirectProjectFiles.picture(Base64.getDecoder().decode(base64));
            if (!picture.mime().equals(claimed)) throw SupabaseClient.unavailable();
            return picture;
        } catch (IllegalArgumentException malformed) { throw SupabaseClient.unavailable(); }
    }

    private void saveDiagrams(String auth, ObjectNode project, ArrayNode diagrams, String preview) {
        String id = project.required("id").textValue();
        ObjectNode fields = obj().set("diagrams",diagrams);
        ObjectNode state = object(project,"state").deepCopy();
        // Existing export snapshots may still reference the previous immutable object. Retire it on project deletion.
        for (JsonNode old : project.path("diagrams")) {
            String path = old.path("preview").asText("");
            if (path.startsWith("storage://") && !uses(diagrams,path)) {
                ArrayNode retired = state.withArrayProperty("_retired_figure_files");
                if (retired.valueStream().noneMatch(item -> path.equals(item.textValue()))) retired.add(path);
                fields.set("state",state);
            }
        }
        try {
            store.save(auth,project,fields);
        } catch (ResponseStatusException failure) {
            if (preview.isEmpty()) throw failure;
            try {
                if (failure.getStatusCode().is5xxServerError()) {
                    ObjectNode latest = store.find(auth,id);
                    if (uses(latest.path("diagrams"),preview)) return;
                    // A lost RPC acknowledgement must not lead to deletion of a still-pending write's image.
                    if (revision(latest)==revision(project))
                        store.save(auth,latest,obj().set("state",latest.required("state")));
                }
                files.discardFigure(auth,id,preview);
            } catch (ResponseStatusException uncertain) { failure.addSuppressed(uncertain); }
            throw failure;
        }
    }

    private static boolean uses(JsonNode diagrams,String preview) {
        return diagrams.valueStream().anyMatch(item -> preview.equals(item.path("preview").textValue()));
    }

    @GetMapping("/diagrams/{did}/preview")
    ResponseEntity<byte[]> preview(@RequestHeader("Authorization") String auth, @PathVariable String id, @PathVariable String did) {
        ObjectNode project = store.find(auth,id);
        for (JsonNode diagram : project.path("diagrams")) {
            if (did.equals(diagram.path("id").textValue())) {
                var file = files.preview(auth,id,diagram.path("preview").asText(""));
                return ResponseEntity.ok().contentType(MediaType.parseMediaType(file.mime())).body(file.bytes());
            }
        }
        throw missing();
    }

    @DeleteMapping("/diagrams/{did}")
    ObjectNode remove(@RequestHeader("Authorization") String auth, @PathVariable String id, @PathVariable String did) {
        ObjectNode project = store.find(auth,id);
        ArrayNode keep = excluding(project,did);
        if (keep.size()!=project.path("diagrams").size()) saveDiagrams(auth,project,keep,"");
        return obj().put("ok",true).put("diagram_id",did);
    }

    private static ArrayNode excluding(JsonNode project, String did) {
        ArrayNode result = arr();
        for (JsonNode diagram : project.path("diagrams"))
            if (!did.equals(diagram.path("id").asText())) result.add(diagram);
        return result;
    }
}
