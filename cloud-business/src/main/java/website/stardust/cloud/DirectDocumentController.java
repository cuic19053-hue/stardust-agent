package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.Map;
import java.util.Set;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.*;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.multipart.MultipartFile;
import org.springframework.web.server.ResponseStatusException;

import static website.stardust.cloud.DirectDocumentStore.*;
import static website.stardust.cloud.DirectStorageClient.*;
import static website.stardust.cloud.DirectDocumentProcessing.*;

@RestController
@RequestMapping("/api")
@ConditionalOnProperty(name="stardust.direct-workbench",havingValue="true")
class DirectDocumentController {
    private static final org.slf4j.Logger LOG = org.slf4j.LoggerFactory.getLogger(DirectDocumentController.class);
    private final DirectDocumentStore store;
    private final DirectDocumentProcessing processing;
    private final DirectStorageClient storage;

    DirectDocumentController(DirectDocumentStore store, DirectDocumentProcessing processing, DirectStorageClient storage) {
        this.store = store;
        this.processing = processing;
        this.storage = storage;
    }

    static String path(JsonNode doc) {
        String path = doc.path("storage_path").asText();
        String pid = checkPath(path);
        if (!pid.equals(doc.path("project_id").asText()) || !path.substring(path.lastIndexOf('/') + 1)
                .startsWith(id(doc.path("id").asText()) + ".")) throw error(403, "材料路径与文档不匹配");
        return path;
    }

    private static ObjectNode metadata(String pid, String did, String name, String kind, String type) {
        if (!Set.of("source", "template", "official", "photo").contains(kind)) throw error(400, "材料类型无效");
        if (name == null) throw error(422, "缺少文件名");
        name = name.replace('\\', '/');
        name = name.substring(name.lastIndexOf('/') + 1);
        if (name.isBlank() || name.length() > 255 || name.chars().anyMatch(Character::isISOControl))
            throw error(422, "文件名无效");
        String ext = extension(name);
        String mime = TYPES.get(ext);
        if (kind.equals("photo") && !mime.startsWith("image/")) throw error(415, "项目照片只支持 PNG/JPG/WebP");
        if (type != null && (type.length() > 150 || type.chars().anyMatch(Character::isISOControl)))
            throw error(422, "文件类型无效");
        return JSON.objectNode().put("id", id(did)).put("project_id", id(pid)).put("original_name", name)
                .put("kind", kind).put("content_type", type == null || type.isBlank() ? mime : type)
                .put("storage_path", CloudIdentity.userId() + "/" + pid + "/" + did + "." + ext);
    }

    private ObjectNode saveUpload(String token, ObjectNode meta, byte[] bytes) {
        String path = path(meta);
        storage.object(token, "POST", path, meta.path("content_type").asText(), bytes, false).checked();
        return registerUploaded(token, meta);
    }

    private ObjectNode registerUploaded(String token, ObjectNode meta) {
        String path = path(meta);
        try {
            return store.register(token, meta);
        } catch (ResponseStatusException ex) {
            // A lost insert receipt may still commit. Clean up only a definitively rejected fresh insert.
            if (Set.of(400,401,403,404,405,413,415,422).contains(ex.getStatusCode().value()))
                storage.remove(token, List.of(path));
            throw ex;
        }
    }

    private ObjectNode saveUpload(String token, ObjectNode meta, MultipartFile file) throws IOException {
        try (var in = file.getInputStream()) {
            storage.upload(token, "POST", path(meta), meta.path("content_type").asText(), in, false).checked();
        }
        return registerUploaded(token, meta);
    }

    @PostMapping("/projects/{pid}/documents")
    ObjectNode upload(@RequestHeader("Authorization") String auth, @PathVariable String pid,
                      @RequestParam(defaultValue="source") String kind, @RequestParam("files") List<MultipartFile> files) {
        String token = CloudIdentity.token(auth);
        store.project(token, pid);
        if (files.isEmpty() || files.size() > 12) throw error(400, "一次可上传 1–12 个文件");
        var metadata = new java.util.ArrayList<ObjectNode>();
        for (MultipartFile file : files) {
            if (file.getSize() > MAX_BYTES) throw error(413, "单个文件最大支持 50 MB。");
            metadata.add(metadata(pid, newId(), file.getOriginalFilename(), kind, null));
        }
        var items = JSON.arrayNode();
        for (int i = 0; i < files.size(); i++) {
            ObjectNode saved = null;
            ObjectNode meta = metadata.get(i);
            try {
                MultipartFile file = files.get(i);
                byte[] content = file.getSize() <= INLINE_BYTES ? file.getBytes() : null;
                saved = content == null ? saveUpload(token, meta, file) : saveUpload(token, meta, content);
                items.add(processing.process(auth, saved, content, file));
            } catch (IOException | ResponseStatusException ex) {
                if (saved != null) {
                    items.add(item(saved).put("processing_status", "unknown").put("error", "原文件已登记，请刷新材料列表核对识别进度。"));
                } else {
                    boolean unknown = ex instanceof ResponseStatusException status && (status.getStatusCode().is5xxServerError()
                            || status.getStatusCode().value() == 408);
                    ObjectNode failure = JSON.objectNode().put("save_status", unknown ? "unknown" : "failed")
                            .put("chunk_count", 0).put("needs_confirmation", unknown)
                            .put("error", unknown ? "保存结果暂不明确，请先查看材料列表。" : "文件未保存，请重试。");
                    failure.putObject("document").set("original_name", meta.get("original_name"));
                    items.add(failure);
                }
            }
        }
        return JSON.objectNode().put("note", "请逐项查看上传结果，核对确认后才能检索。").set("documents", items);
    }

    @PostMapping("/projects/{pid}/documents/from-storage")
    ObjectNode register(@RequestHeader("Authorization") String auth, @PathVariable String pid,
                        @RequestHeader(value="X-Expected-Leader-Photo",required=false) String expected,
                        @RequestBody ObjectNode input) {
        String token = CloudIdentity.token(auth);
        ObjectNode project = store.project(token, pid);
        String did = id(input.path("document_id").asText());
        String kind = input.path("kind").asText("source");
        boolean leader = flag(input, "is_leader", false);
        boolean processNow = flag(input, "process_now", true);
        if (leader && !kind.equals("photo")) throw error(422, "负责人照片须使用照片类型登记。");
        if (leader) checkLeader(project, expected, did);
        ObjectNode meta = metadata(pid, did, input.path("original_name").textValue(), kind, input.path("content_type").textValue());
        String path = path(meta);
        if (!path.equals(input.path("storage_path").textValue())) throw error(403, "上传路径与当前账号或项目不匹配");
        if (store.find(token, did) == null) {
            Reply info = storage.object(token, "HEAD", path, null, null, false).checked();
            if (info.length() > MAX_BYTES) throw error(413, "单个文件最大支持 50 MB。");
            if (leader && info.length() == 0) throw error(400, "照片文件为空");
        }
        ObjectNode saved = store.register(token, meta);
        if (leader) publishPhoto(token, project, did);
        return receipt(processNow ? processing.process(auth, saved, null) : item(saved));
    }

    @PostMapping("/projects/{pid}/official/import")
    ObjectNode importOfficial(@RequestHeader("Authorization") String auth, @PathVariable String pid,
                              @RequestBody ObjectNode input) {
        String token = CloudIdentity.token(auth);
        store.project(token, pid);
        String url = DirectProjectStore.text(input, "url", 12, 2000);
        JsonNode notice = processing.officialPreview(auth, url);
        String title = notice.get("title").textValue();
        String date = notice.path("published_at").asText("");
        String text = "[官方通知：" + title + "]\n[来源链接] " + notice.get("url").textValue()
                + "\n[页面发布日期] " + (date.isBlank() ? "页面未提供" : date)
                + "\n[抓取时间 UTC] " + notice.get("retrieved_at_utc").textValue() + "\n\n" + notice.get("content").textValue();
        String name = DirectProjectStore.clip(title, 120).replaceAll("[\\p{Cntrl}/\\\\]", "_") + ".txt";
        ObjectNode meta = metadata(pid, newId(), name, "official", "text/plain");
        meta.put("extracted_text", text).put("extraction_status", "ready").put("confirmed", false)
                .put("confirmation_origin", "").put("extraction_warning", "请核对官方页面内容后，确认加入当前项目 RAG。");
        ObjectNode saved = saveUpload(token, meta, text.getBytes(StandardCharsets.UTF_8));
        return JSON.objectNode().put("note", "通知已读取但尚未索引；核对文字并确认后，Agent 才能引用。")
                .set("document", publicDocument(saved));
    }


    private static boolean flag(ObjectNode input, String field, boolean fallback) {
        if (!input.has(field)) return fallback;
        if (!input.path(field).isBoolean()) throw error(422, "登记参数无效");
        return input.get(field).booleanValue();
    }

    @PostMapping("/documents/{did}/process")
    ObjectNode process(@RequestHeader("Authorization") String auth, @PathVariable String did) {
        return receipt(processing.process(auth, store.document(CloudIdentity.token(auth), did), null));
    }

    @PatchMapping("/documents/{did}/confirm")
    ObjectNode confirm(@RequestHeader("Authorization") String auth, @PathVariable String did, @RequestBody ObjectNode input,
                       @RequestHeader(value="X-Private-RAG-Consent", required=false) String consent,
                       @RequestHeader(value="X-Private-RAG-Project", required=false) String consentProject) {
        return processing.review(auth, did, input, consent, consentProject);
    }

    @GetMapping("/documents/{did}/file")
    ResponseEntity<org.springframework.core.io.InputStreamResource> file(@RequestHeader("Authorization") String auth, @PathVariable String did) {
        String token = CloudIdentity.token(auth);
        ObjectNode doc = store.document(token, did);
        String key = path(doc);
        var file = storage.download(token, key);
        return ResponseEntity.ok().contentType(MediaType.parseMediaType(TYPES.get(extension(key))))
                .header("X-Content-Type-Options", "nosniff").header(HttpHeaders.CONTENT_DISPOSITION,
                        ContentDisposition.attachment().filename(doc.path("original_name").asText(), StandardCharsets.UTF_8).build().toString())
                .body(file);
    }

    @DeleteMapping("/documents/{did}")
    Map<String,Boolean> delete(@RequestHeader("Authorization") String auth, @PathVariable String did) {
        String token = CloudIdentity.token(auth);
        removeDocument(token, store.document(token, did));
        return Map.of("deleted", true);
    }

    private void removeDocument(String token, ObjectNode doc) {
        String did = doc.path("id").asText();
        String pid = doc.path("project_id").asText();
        storage.remove(token, List.of(path(doc)));
        // Keep the row retryable until selection cleanup succeeds.
        for (int attempt = 0; attempt < 3; attempt++) {
            ObjectNode project = store.project(token, pid);
            ObjectNode fields = removalFields(project, doc);
            if (fields.isEmpty()) break;
            try {
                store.patchProject(token, project, fields);
                break;
            } catch (ResponseStatusException ex) {
                if (attempt == 2 || ex.getStatusCode().value() != 409) throw ex;
            }
        }
        store.db.write(token, "DELETE", "documents", Map.of("id", "eq." + did, "project_id", "eq." + pid), null);
    }

    static ObjectNode removalFields(ObjectNode project, ObjectNode doc) {
        ObjectNode state = project.withObject("state").deepCopy();
        ObjectNode fields = JSON.objectNode();
        String did = doc.path("id").asText();
        boolean selectedTemplate = did.equals(project.path("template_document_id").asText());
        if (selectedTemplate) fields.putNull("template_document_id");
        if ("template".equals(doc.path("kind").asText()) && (selectedTemplate || !project.hasNonNull("template_document_id"))
                && ("已上传模板：" + doc.path("original_name").asText()).equals(state.path("template_answer").asText())) {
            state.remove("template_answer");
            if ("has_template".equals(state.path("template_preference").asText())) state.put("template_preference", "not_asked");
        }
        clearPhoto(state, did);
        if (state.get("_material_sources") instanceof ObjectNode sources) sources.remove(did);
        if (!state.equals(project.path("state"))) fields.set("state", state);
        return fields;
    }

    private static void clearPhoto(ObjectNode state, String did) {
        boolean selected = did.equals(state.path("leader_photo").asText());
        boolean confirmed = did.equals(state.path("confirmed_facts").path("leader_photo").asText());
        if (selected) state.remove("leader_photo");
        if (confirmed) state.withObject("confirmed_facts").remove("leader_photo");
        if ((selected || confirmed) && !state.hasNonNull("leader_photo") && !state.path("confirmed_facts").hasNonNull("leader_photo")
                && state.get("fact_sources") instanceof ObjectNode sources) sources.remove("leader_photo");
    }

    private static String photo(JsonNode project) {
        return project.path("state").path("leader_photo").asText("none");
    }

    static void checkLeader(JsonNode project, String expected, String registration) {
        String current = photo(project);
        if (expected != null && !expected.equals(current) && !current.equals(registration))
            throw error(409, "负责人照片已变更，请核对最新照片后再操作。");
    }

    private void publishPhoto(String token, ObjectNode snapshot, String did) {
        ObjectNode current = store.project(token, snapshot.path("id").asText());
        if (did.equals(photo(current))) return;
        checkLeader(current, photo(snapshot), null);
        ObjectNode state = current.withObject("state").deepCopy();
        state.put("leader_photo", did);
        state.withObject("confirmed_facts").put("leader_photo", did);
        state.withObject("fact_sources").put("leader_photo", "用户在网页中上传负责人照片");
        store.patchProject(token, current, JSON.objectNode().set("state", state));
    }

    @PostMapping("/projects/{pid}/leader-photo")
    ObjectNode uploadLeader(@RequestHeader("Authorization") String auth, @PathVariable String pid,
                            @RequestHeader(value="X-Expected-Leader-Photo",required=false) String expected,
                            @RequestParam("file") MultipartFile file) throws IOException {
        String token = CloudIdentity.token(auth);
        ObjectNode snapshot = store.project(token, pid);
        checkLeader(snapshot, expected, null);
        if (file.isEmpty()) throw error(400, "照片文件为空");
        if (file.getSize() > MAX_BYTES) throw error(413, "单个文件最大支持 50 MB。");
        String did = newId();
        ObjectNode meta = metadata(pid, did, file.getOriginalFilename(), "photo", null);
        meta.put("confirmed", true).put("confirmation_origin", "user").put("extraction_status", "ready");
        ObjectNode saved = file.getSize() <= INLINE_BYTES ? saveUpload(token, meta, file.getBytes()) : saveUpload(token, meta, file);
        try {
            publishPhoto(token, snapshot, did);
        } catch (ResponseStatusException ex) {
            if (ex.getStatusCode().value() == 409) removeDocument(token, saved);
            throw ex;
        }
        try {
            discardOldPhoto(token, pid, photo(snapshot));
        } catch (ResponseStatusException unavailable) {
            // Publication is complete. The previous document can still be removed from the project.
            LOG.warn("负责人照片已经更新，旧照片暂未完成清理");
        }
        return JSON.objectNode().put("success", true).put("document_id", did).put("url", "/api/documents/" + did + "/file")
                .set("document", publicDocument(saved));
    }

    private void discardOldPhoto(String token, String pid, String did) {
        if (!did.matches("[0-9a-f]{32}")) return;
        ObjectNode doc = store.find(token, did);
        if (doc != null && pid.equals(doc.path("project_id").textValue()) && "photo".equals(doc.path("kind").textValue())
                && !did.equals(photo(store.project(token, pid)))) removeDocument(token, doc);
    }

    @DeleteMapping("/projects/{pid}/leader-photo")
    Map<String,Boolean> removeLeader(@RequestHeader("Authorization") String auth, @PathVariable String pid,
                                     @RequestHeader(value="X-Expected-Leader-Photo",required=false) String expected) {
        String token = CloudIdentity.token(auth);
        ObjectNode project = store.project(token, pid);
        checkLeader(project, expected, null);
        String did = photo(project);
        if (!did.equals("none")) {
            ObjectNode doc = did.matches("[a-f0-9]{32}") ? store.find(token, did) : null;
            if (doc != null && pid.equals(doc.path("project_id").textValue()) && "photo".equals(doc.path("kind").textValue())) {
                removeDocument(token, doc);
            } else {
                // Older project states can contain missing or unrelated IDs.
                ObjectNode state = project.withObject("state").deepCopy();
                clearPhoto(state, did);
                store.patchProject(token, project, JSON.objectNode().set("state", state));
            }
        }
        return Map.of("success", true);
    }
}
