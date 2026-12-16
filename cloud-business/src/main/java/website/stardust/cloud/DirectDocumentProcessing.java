package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.io.IOException;
import java.io.InputStream;
import org.springframework.web.multipart.MultipartFile;
import java.util.Map;
import java.util.Set;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ResponseStatusException;

import static website.stardust.cloud.DirectDocumentStore.*;

@Component
@ConditionalOnProperty(name="stardust.direct-workbench",havingValue="true")
class DirectDocumentProcessing {
    private final DirectDocumentStore store;
    private final DirectEngine engine;
    private final DirectStorageClient storage;
    private final boolean materialPipeline;

    DirectDocumentProcessing(DirectDocumentStore store, DirectEngine engine, DirectStorageClient storage,
                             @Value("${MATERIAL_PIPELINE_ENABLED:false}") boolean materialPipeline) {
        this.store = store;
        this.engine = engine;
        this.storage = storage;
        this.materialPipeline = materialPipeline;
    }

    JsonNode officialPreview(String auth, String url) {
        JsonNode notice = engine.compute(auth, "document-official-preview", JSON.objectNode().put("url", url));
        for (String field : java.util.List.of("title", "url", "retrieved_at_utc", "content")) {
            if (notice == null || !notice.path(field).isTextual()) throw SupabaseClient.unavailable();
        }
        return notice;
    }

    static ObjectNode item(JsonNode doc) {
        ObjectNode result = JSON.objectNode().put("chunk_count", 0)
                .put("needs_confirmation", !doc.path("kind").asText().equals("template")
                        && !publicDocument(doc).path("confirmed").asBoolean());
        result.set("document", publicDocument(doc));
        if (doc.path("extraction_status").asText().equals("error"))
            result.put("error", doc.path("extraction_warning").asText("识别失败，请重试。"));
        return result;
    }

    static ObjectNode receipt(ObjectNode item) {
        return JSON.objectNode().put("note", "原文件已保存，非模板文字须经核对确认后才能检索。")
                .set("documents", JSON.arrayNode().add(item));
    }

    ObjectNode process(String auth, ObjectNode doc, byte[] content) {
        return process(auth, doc, content, null);
    }

    ObjectNode process(String auth, ObjectNode doc, byte[] content, MultipartFile upload) {
        String token = CloudIdentity.token(auth);
        String did = doc.path("id").asText();
        String pid = doc.path("project_id").asText();
        if (doc.path("confirmed").asBoolean() || "ready".equals(doc.path("extraction_status").asText())) return item(doc);
        ObjectNode project = store.project(token, pid);
        ObjectNode input = JSON.objectNode().put("kind", doc.path("kind").asText())
                .put("original_name", doc.path("original_name").asText());
        JsonNode result;
        if (content != null && content.length <= DirectStorageClient.INLINE_BYTES) {
            result = engine.compute(auth, "document-extract", input.put("content_base64", content));
        } else if (engine.localDocuments()) {
            String path = DirectDocumentController.path(doc);
            String kind = input.path("kind").asText();
            // The original upload is still available on this request. Re-open it after storage
            // registration instead of downloading a second copy. Delayed jobs use caller auth.
            try (InputStream data = "photo".equals(kind) ? InputStream.nullInputStream()
                    : upload != null ? upload.getInputStream() : storage.download(token, path).getInputStream()) {
                result = engine.extractLocal(input.path("original_name").asText(), kind, data);
            } catch (IOException ex) {
                throw error(503, "材料读取未完成，请稍后重试。");
            }
        } else {
            input.put("project_id", pid).put("document_id", did).put("storage_path", DirectDocumentController.path(doc));
            result = engine.compute(auth, "document-extract-stored", input);
        }
        if (result == null || !Set.of("ready", "needs_review", "error").contains(result.path("status").asText())
                || !result.path("text").isTextual() || !result.path("warning").isTextual()
                || !result.path("low_confidence_count").canConvertToInt()) throw SupabaseClient.unavailable();
        String status = result.path("status").asText();
        boolean template = doc.path("kind").asText().equals("template") && !status.equals("error");
        if (template && !project.path("template_document_id").asText("").equals(did)) {
            ObjectNode state = project.withObject("state").deepCopy();
            state.put("template_preference", "has_template").put("template_answer", "已上传模板：" + doc.path("original_name").asText());
            store.patchProject(token, project, JSON.objectNode().put("template_document_id", did).set("state", state));
        }
        var patch = JSON.objectNode().put("extracted_text", result.path("text").asText()).put("extraction_status", status)
                .put("extraction_warning", result.path("warning").asText())
                .put("low_confidence_count", result.path("low_confidence_count").intValue())
                .put("confirmed", template).put("confirmation_origin", "");
        ObjectNode saved = row(store.db.write(token, "PATCH", "documents", Map.of("id", "eq." + did, "project_id", "eq." + pid,
                "review_revision", "eq." + revision(doc, "review_revision"), "confirmed", "eq.false",
                "extraction_status", "neq.ready"), patch));
        if (saved == null) saved = store.document(token, did);
        touch(token, saved);
        return item(saved);
    }

    ObjectNode review(String auth, String did, ObjectNode input, String consent, String consentProject) {
        String token = CloudIdentity.token(auth);
        ObjectNode doc = store.document(token, did);
        String pid = doc.path("project_id").asText();
        if (doc.path("kind").asText().equals("template")) throw error(400, "模板不作为项目事实材料索引。");
        if (!input.path("confirmed").isBoolean() || (input.hasNonNull("corrected_text")
                && !input.path("corrected_text").isTextual())) throw error(422, "校对参数无效");
        long revision = revision(doc, "review_revision");
        if (input.hasNonNull("expected_revision")) {
            JsonNode expected = input.path("expected_revision");
            if (!expected.isIntegralNumber() || !expected.canConvertToLong() || expected.longValue() < 0)
                throw error(422, "校对版本无效");
            if (expected.longValue() != revision) throw error(409, "材料已更新，请重新核对。");
        }
        boolean confirmed = input.path("confirmed").asBoolean();
        String text = input.path("corrected_text").asText(doc.path("extracted_text").asText(""));
        if (text.codePointCount(0, text.length()) > 200000) throw error(422, "材料校对文字最多支持 200,000 个字符。");
        if (confirmed && text.isBlank()) throw error(400, "识别文字为空，请先补充再确认。");
        var params = JSON.objectNode().put("p_document_id", did).put("p_expected_revision", revision)
                .put("p_text", text).put("p_status", confirmed ? "ready" : doc.path("extraction_status").asText())
                .put("p_confirmed", confirmed);
        ArrayNode chunks = params.putArray("p_chunks");
        String mode = "not_indexed";
        if (confirmed) {
            JsonNode index;
            try {
                index = engine.compute(auth, "document-index", JSON.objectNode().put("text", text).put("project_id", pid)
                        .put("allow_private_embeddings", "cloudflare-bge-m3-v1".equals(consent) && pid.equals(consentProject)));
            } catch (ResponseStatusException failure) {
                if (failure.getStatusCode().value() == 409) throw failure;
                publish(token, params.put("p_confirmed", false));
                throw failure;
            }
            if (index == null || !index.path("chunks").isArray()
                    || !Set.of("keyword_fallback","vector").contains(index.path("index_mode").asText()))
                throw SupabaseClient.unavailable();
            if (index.path("chunks").isEmpty()) throw error(400, "材料中没有可索引的正文，请核对后再确认。");
            for (JsonNode chunk : index.path("chunks")) {
                if (!(chunk instanceof ObjectNode row)) throw SupabaseClient.unavailable();
                chunks.add(row.deepCopy().put("id", newId()));
            }
            mode = index.path("index_mode").asText();
        }
        ObjectNode saved = publish(token, params);
        return JSON.objectNode().put("indexed_chunks", chunks.size()).put("index_mode", mode)
                .set("document", publicDocument(saved));
    }

    private ObjectNode publish(String token, ObjectNode params) {
        JsonNode response = store.db.rpc(token, "rag_apply_document_review", params);
        if (!(response instanceof ObjectNode saved) || !saved.path("id").equals(params.path("p_document_id")))
            throw SupabaseClient.unavailable();
        touch(token, saved);
        return saved;
    }

    // Match materials.touch_document's content fingerprint across the two workbenches.
    static String sourceDigest(ObjectNode doc) {
        var fields = new java.util.StringJoiner(", ", "{", "}");
        for (String key : java.util.List.of("confirmed", "extracted_text", "kind", "low_confidence_count", "original_name")) {
            fields.add("\"" + key + "\": " + doc.get(key));
        }
        try {
            byte[] digest = java.security.MessageDigest.getInstance("SHA-256")
                    .digest(fields.toString().getBytes(java.nio.charset.StandardCharsets.UTF_8));
            return java.util.HexFormat.of().formatHex(digest, 0, 10);
        } catch (java.security.NoSuchAlgorithmException ex) {
            throw new IllegalStateException(ex);
        }
    }

    // Material drafts include this map in their source fingerprint. Refresh from live rows on CAS retry.
    void touch(String token, ObjectNode doc) {
        if (!materialPipeline) return;
        String did = doc.path("id").asText();
        for (int attempt = 0; attempt < 3; attempt++) {
            ObjectNode project = store.project(token, doc.path("project_id").asText());
            ObjectNode live = store.find(token, did);
            ObjectNode state = project.withObject("state").deepCopy();
            ObjectNode sources = state.withObject("_material_sources");
            if (live != null && publicDocument(live).path("confirmed").asBoolean())
                sources.put(did, sourceDigest(live));
            else sources.remove(did);
            if (state.equals(project.path("state"))) return;
            try {
                store.patchProject(token, project, JSON.objectNode().set("state", state));
                return;
            } catch (ResponseStatusException ex) {
                if (attempt == 2 || ex.getStatusCode().value() != 409) throw ex;
            }
        }
    }
}
