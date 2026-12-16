package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;
import org.springframework.mock.env.MockEnvironment;
import org.springframework.mock.web.MockMultipartFile;
import org.springframework.test.util.ReflectionTestUtils;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.ArgumentMatchers.*;
import static org.mockito.AdditionalMatchers.aryEq;
import static org.mockito.Mockito.*;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.*;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;
import static website.stardust.cloud.DirectDocumentStore.JSON;

class DirectDocumentControllerTest {
    static final String PID = "1".repeat(32), DID = "2".repeat(32), OWNER = "00000000-0000-4000-8000-000000000001";
    static final String AUTH = "Bearer fixture", TOKEN = "fixture", KEY = OWNER + "/" + PID + "/" + DID + ".txt";
    final ObjectMapper mapper = new ObjectMapper();
    final SupabaseClient db = mock(SupabaseClient.class);
    final DirectEngine engine = mock(DirectEngine.class);
    final DirectStorageClient storage = mock(DirectStorageClient.class);
    ObjectNode project, doc;
    MockMvc mvc;

    @BeforeEach
    void setup() {
        var identity = new CloudIdentity("a".repeat(32), "b".repeat(32), db, mapper);
        ReflectionTestUtils.setField(identity, "directWorkbench", true);
        when(db.user(TOKEN)).thenReturn(JSON.objectNode().put("id", OWNER));
        var projects = new DirectProjectStore(new CloudProjects(db), db, new MockEnvironment());
        var store = new DirectDocumentStore(db, projects);
        var processing = new DirectDocumentProcessing(store, engine, storage, false);
        mvc = MockMvcBuilders.standaloneSetup(new DirectDocumentController(store, processing, storage),
                new DirectStorageController(storage, store)).addFilters(identity).setControllerAdvice(new CloudErrors()).build();
        project = JSON.objectNode().put("id", PID).put("owner_id", OWNER).put("material_revision", 3);
        project.putObject("state_json").put("skill_id", "class-collective");
        when(db.get(eq(TOKEN), eq("projects"), argThat(q -> q != null && ("eq." + PID).equals(q.get("id"))
                && ("eq." + OWNER).equals(q.get("owner_id"))))).thenAnswer(inv -> JSON.arrayNode().add(project));
        doc = registration().without(List.of("process_now","document_id"));
        doc.put("id", DID).put("project_id", PID).put("review_revision", 5).put("confirmed", false)
                .put("extracted_text", "学生文字").put("extraction_status", "ready").put("confirmation_origin", "");
        when(db.get(eq(TOKEN), eq("documents"), anyMap())).thenAnswer(inv -> JSON.arrayNode().add(doc));
    }

    ObjectNode registration() {
        return JSON.objectNode().put("document_id", DID).put("storage_path", KEY).put("kind", "source")
                .put("original_name", "资料.txt").put("content_type", "text/plain").put("process_now", false);
    }

    @Test
    void officialImportUsesOnlyFetchedEvidenceAndReturnsAnUnconfirmedOwnedDocument() throws Exception {
        String source = "https://school.edu.cn/notice";
        when(engine.compute(eq(AUTH),eq("document-official-preview"),eq(JSON.objectNode().put("url",source))))
                .thenReturn(JSON.objectNode().put("title","学校通知").put("url",source).put("published_at","")
                        .put("retrieved_at_utc","2026-12-05T00:00:00Z").put("content","申请要求原文"));
        when(storage.object(eq(TOKEN),eq("POST"),anyString(),eq("text/plain"),any(byte[].class),eq(false)))
                .thenReturn(new DirectStorageClient.Reply(200,"application/json",new byte[0],0));
        when(db.get(eq(TOKEN),eq("documents"),anyMap())).thenReturn(JSON.arrayNode());
        when(db.write(eq(TOKEN),eq("POST"),eq("documents"),anyMap(),any())).thenAnswer(inv ->
                JSON.arrayNode().add(((ObjectNode) inv.getArgument(4)).deepCopy().put("review_revision",0)));
        mvc.perform(post("/api/projects/" + PID + "/official/import").header("Authorization",AUTH)
                .contentType("application/json").content(JSON.objectNode().put("url",source).put("content","伪造的文字")
                        .put("confirmed",true).toString()))
                .andExpect(status().isOk()).andExpect(jsonPath("$.document.original_name").value("学校通知.txt"))
                .andExpect(jsonPath("$.document.kind").value("official"))
                .andExpect(jsonPath("$.document.confirmed").value(false))
                .andExpect(jsonPath("$.document.extraction_status").value("ready")).andExpect(jsonPath("$.note").isString());
        var record = ArgumentCaptor.forClass(JsonNode.class);
        verify(db).write(eq(TOKEN),eq("POST"),eq("documents"),anyMap(),record.capture());
        JsonNode saved = record.getValue();
        assertEquals(PID,saved.path("project_id").textValue());
        String text = "[官方通知：学校通知]\n[来源链接] " + source
                + "\n[页面发布日期] 页面未提供\n[抓取时间 UTC] 2026-12-05T00:00:00Z\n\n申请要求原文";
        assertEquals(text,saved.path("extracted_text").asText());
        verify(storage).object(eq(TOKEN),eq("POST"),eq(OWNER + "/" + PID + "/" + saved.path("id").asText() + ".txt"),
                eq("text/plain"),aryEq(text.getBytes(java.nio.charset.StandardCharsets.UTF_8)),eq(false));
        verify(db,never()).rpc(any(),any(),any());
    }

    @Test
    void foreignOfficialImportIsRejectedBeforeFetchOrStorage() throws Exception {
        project.put("owner_id","a different owner");
        mvc.perform(post("/api/projects/" + PID + "/official/import").header("Authorization",AUTH)
                .contentType("application/json").content("{\"url\":\"https://school.edu.cn/notice\"}"))
                .andExpect(status().isNotFound());
        verifyNoInteractions(engine,storage);
        verify(db,never()).write(any(),any(),any(),any(),any());
    }

    @Test
    void registrationRetryReusesRowWithoutCallingProcessor() throws Exception {
        mvc.perform(post("/api/projects/" + PID + "/documents/from-storage").header("Authorization", AUTH)
                .contentType("application/json").content(registration().toString())).andExpect(status().isOk())
                .andExpect(jsonPath("$.documents[0].document.id").value(DID))
                .andExpect(jsonPath("$.documents[0].document.project_id").doesNotExist());
        verify(db, never()).write(any(),any(),any(),any(),any());
        verifyNoInteractions(engine, storage);
    }

    @Test
    void newRegistrationChecksStorageAndReturnsDatabaseRevision() throws Exception {
        when(db.get(eq(TOKEN),eq("documents"),anyMap())).thenReturn(JSON.arrayNode());
        when(storage.object(TOKEN,"HEAD",KEY,null,null,false)).thenReturn(new DirectStorageClient.Reply(200,"text/plain",new byte[0],10));
        when(db.write(eq(TOKEN),eq("POST"),eq("documents"),anyMap(),any())).thenReturn(JSON.arrayNode().add(doc));
        mvc.perform(post("/api/projects/" + PID + "/documents/from-storage").header("Authorization", AUTH)
                .contentType("application/json").content(registration().toString())).andExpect(status().isOk())
                .andExpect(jsonPath("$.documents[0].document.review_revision").value(5));
        verify(storage).object(TOKEN,"HEAD",KEY,null,null,false);
    }

    @Test
    void rejectCrossProjectPathsAndLateInvalidBatchBeforeAnyWrite() throws Exception {
        mvc.perform(post("/api/projects/" + PID + "/documents/from-storage").header("Authorization", AUTH)
                .contentType("application/json").content(registration().put("storage_path", KEY.replace(PID, DID)).toString()))
                .andExpect(status().isForbidden());
        mvc.perform(multipart("/api/projects/" + PID + "/documents")
                .file(new MockMultipartFile("files", "a.txt", "text/plain", new byte[]{1}))
                .file(new MockMultipartFile("files", "bad.bin", "application/octet-stream", new byte[]{2}))
                .header("Authorization", AUTH)).andExpect(status().isUnsupportedMediaType());
        verifyNoInteractions(engine, storage);
        verify(db, never()).write(any(),any(),any(),any(),any());
    }

    @Test
    void reviewValidatesRevisionThenPublishesTextAndChunksTogether() throws Exception {
        String url = "/api/documents/" + DID + "/confirm";
        mvc.perform(patch(url).header("Authorization", AUTH).contentType("application/json")
                .content("{\"confirmed\":true,\"expected_revision\":4}")).andExpect(status().isConflict());
        verifyNoInteractions(engine);
        ObjectNode index = JSON.objectNode().put("index_mode","keyword_fallback");
        index.putArray("chunks").addObject().put("source_ref", "行 1").put("content","校对后");
        when(engine.compute(eq(AUTH),eq("document-index"),any())).thenReturn(index);
        when(db.rpc(eq(TOKEN),eq("rag_apply_document_review"),any())).thenReturn(doc.deepCopy().put("confirmed",true)
                .put("confirmation_origin","user").put("review_revision",6));
        mvc.perform(patch(url).header("Authorization",AUTH).header("X-Private-RAG-Consent","cloudflare-bge-m3-v1")
                .header("X-Private-RAG-Project",DID).contentType("application/json")
                .content("{\"confirmed\":true,\"corrected_text\":\"校对后\",\"expected_revision\":5}"))
                .andExpect(status().isOk()).andExpect(jsonPath("$.document.confirmed").value(true))
                .andExpect(jsonPath("$.indexed_chunks").value(1));
        verify(engine).compute(eq(AUTH),eq("document-index"),argThat(p -> !p.path("allow_private_embeddings").asBoolean(true)));
        var params = ArgumentCaptor.forClass(JsonNode.class);
        verify(db).rpc(eq(TOKEN),eq("rag_apply_document_review"),params.capture());
        assertEquals(5, params.getValue().path("p_expected_revision").asLong());
        assertEquals("校对后", params.getValue().path("p_text").textValue());
        assertTrue(params.getValue().at("/p_chunks/0/id").asText().matches("[a-f0-9]{32}"));
    }

    @Test
    void delayedExtractionDoesNotOverwriteAnotherReview() throws Exception {
        doc.put("extraction_status","pending");
        when(storage.object(TOKEN,"GET",KEY,null,null,false)).thenReturn(new DirectStorageClient.Reply(200,"text/plain",new byte[]{1},1));
        when(engine.compute(eq(AUTH),eq("document-extract-stored"),any())).thenReturn(JSON.objectNode().put("status","ready")
                .put("text","旧识别").put("warning","").put("low_confidence_count",0));
        when(db.write(eq(TOKEN),eq("PATCH"),eq("documents"),anyMap(),any())).thenAnswer(inv -> {
            Map<String,String> q = inv.getArgument(3);
            assertEquals("eq.5",q.get("review_revision"));
            assertEquals("eq.false",q.get("confirmed"));
            doc.put("extracted_text","另一页已校对").put("confirmed",true).put("confirmation_origin","user").put("review_revision",6);
            return JSON.arrayNode();
        });
        mvc.perform(post("/api/documents/" + DID + "/process").header("Authorization",AUTH)).andExpect(status().isOk())
                .andExpect(jsonPath("$.documents[0].document.extracted_text").value("另一页已校对"));
    }

    @Test
    void downloadAndDeleteUseStoredOwnedObject() throws Exception {
        byte[] bytes = {1,2,3};
        when(storage.download(TOKEN,KEY)).thenReturn(new org.springframework.core.io.InputStreamResource(new java.io.ByteArrayInputStream(bytes)));
        String url = "/api/documents/" + DID;
        mvc.perform(get(url + "/file").header("Authorization",AUTH)).andExpect(status().isOk())
                .andExpect(content().bytes(bytes)).andExpect(header().string("Content-Disposition",org.hamcrest.Matchers.containsString("attachment")));
        mvc.perform(delete(url).header("Authorization",AUTH)).andExpect(status().isOk()).andExpect(jsonPath("$.deleted").value(true));
        verify(storage).remove(TOKEN,List.of(KEY));
        verify(db).write(TOKEN,"DELETE","documents",Map.of("id","eq." + DID,"project_id","eq." + PID),null);
    }

    @Test
    void multipartUploadSavesThenExtractsAndReturnsPerFileReceipt() throws Exception {
        when(db.get(eq(TOKEN),eq("documents"),anyMap())).thenReturn(JSON.arrayNode());
        when(storage.object(eq(TOKEN),eq("POST"),anyString(),eq("text/plain"),any(byte[].class),eq(false)))
                .thenReturn(new DirectStorageClient.Reply(200,"application/json",new byte[0],0));
        var inserted = new java.util.concurrent.atomic.AtomicReference<ObjectNode>();
        when(db.write(eq(TOKEN),eq("POST"),eq("documents"),anyMap(),any())).thenAnswer(inv -> {
            inserted.set(((ObjectNode)inv.getArgument(4)).deepCopy().put("review_revision",0).put("extraction_status","pending"));
            return JSON.arrayNode().add(inserted.get());
        });
        when(engine.compute(eq(AUTH),eq("document-extract"),any())).thenReturn(JSON.objectNode().put("status","ready")
                .put("text","[行 1] 原文").put("warning","").put("low_confidence_count",0));
        when(db.write(eq(TOKEN),eq("PATCH"),eq("documents"),anyMap(),any())).thenAnswer(inv -> {
            ObjectNode saved = inserted.get().deepCopy().setAll((ObjectNode)inv.getArgument(4));
            return JSON.arrayNode().add(saved.put("review_revision",1));
        });
        mvc.perform(multipart("/api/projects/" + PID + "/documents").file(new MockMultipartFile("files",
                "原件.txt","text/plain","原文".getBytes(java.nio.charset.StandardCharsets.UTF_8))).header("Authorization",AUTH))
                .andExpect(status().isOk()).andExpect(jsonPath("$.documents[0].document.original_name").value("原件.txt"))
                .andExpect(jsonPath("$.documents[0].document.extracted_text").value("[行 1] 原文"))
                .andExpect(jsonPath("$.documents[0].document.confirmed").value(false))
                .andExpect(jsonPath("$.documents[0].needs_confirmation").value(true));
    }

    @Test
    void photoSelectionUsesProjectRevisionAndHeaderAndRepeatIsIdempotent() throws Exception {
        String photoKey = KEY.replace(".txt",".png");
        ObjectNode form = registration().put("storage_path",photoKey).put("kind","photo").put("content_type","image/png")
                .put("original_name","负责人.png").put("is_leader",true);
        doc.put("storage_path",photoKey).put("kind","photo").put("content_type","image/png").put("original_name","负责人.png");
        when(db.rpc(eq(TOKEN),eq("material_patch"),any())).thenAnswer(inv -> {
            JsonNode params = inv.getArgument(2);
            assertEquals(3,params.path("p_revision").asInt());
            JsonNode state = params.at("/p_fields/state");
            assertEquals(DID,state.path("leader_photo").asText());
            assertEquals(DID,state.at("/confirmed_facts/leader_photo").asText());
            project.set("state_json",state.deepCopy());
            return project.put("material_revision",4);
        });
        for (int retry = 0; retry < 2; retry++) {
            mvc.perform(post("/api/projects/" + PID + "/documents/from-storage").header("Authorization",AUTH)
                    .header("X-Expected-Leader-Photo","none").contentType("application/json").content(form.toString()))
                    .andExpect(status().isOk()).andExpect(jsonPath("$.documents[0].document.id").value(DID));
        }
        verify(db,times(1)).rpc(eq(TOKEN),eq("material_patch"),any());
        verifyNoInteractions(engine,storage);
    }

    @Test
    void failedPhotoFileCleanupLeavesSelectionAndRowRetryable() throws Exception {
        project.withObject("state_json").put("leader_photo",DID);
        String photoKey = KEY.replace(".txt",".png");
        doc.put("kind","photo").put("storage_path",photoKey);
        when(storage.remove(TOKEN,List.of(photoKey))).thenThrow(SupabaseClient.unavailable());
        mvc.perform(delete("/api/projects/" + PID + "/leader-photo").header("Authorization",AUTH)
                .header("X-Expected-Leader-Photo",DID)).andExpect(status().isServiceUnavailable());
        verify(db,never()).rpc(any(),any(),any());
        verify(db,never()).write(any(),any(),any(),any(),any());
    }

    @Test
    void staleLeaderPhotoIsRejectedBeforeFileOrDbWrite() throws Exception {
        project.withObject("state_json").put("leader_photo",DID);
        String url = "/api/projects/" + PID + "/leader-photo";
        mvc.perform(delete(url).header("Authorization",AUTH).header("X-Expected-Leader-Photo","none")).andExpect(status().isConflict());
        mvc.perform(multipart(url).file(new MockMultipartFile("file","new.png","image/png",new byte[]{1}))
                .header("Authorization",AUTH).header("X-Expected-Leader-Photo","none")).andExpect(status().isConflict());
        verifyNoInteractions(engine,storage);
        verify(db, never()).rpc(any(),any(),any());
    }

    @Test
    void storageProxyRejectsForeignKeyAndDownloadsOnlyOwnedPath() throws Exception {
        String url = "/api/storage/proxy/object/" + DirectStorageClient.BUCKET + "/";
        mvc.perform(get(url + KEY.replace(OWNER,"someone-else")).header("Authorization",AUTH)).andExpect(status().isForbidden());
        verifyNoInteractions(storage);
        byte[] file = {5,6};
        when(storage.download(TOKEN,KEY)).thenReturn(new org.springframework.core.io.InputStreamResource(new java.io.ByteArrayInputStream(file)));
        mvc.perform(get(url + KEY).header("Authorization",AUTH)).andExpect(status().isOk()).andExpect(content().bytes(file));
    }

    private void localParser() {
        doc.put("extraction_status","pending");
        when(engine.localDocuments()).thenReturn(true);
        when(engine.extractLocal(anyString(),anyString(),any())).thenReturn(JSON.objectNode().put("status","ready")
                .put("text","本机处理").put("warning","").put("low_confidence_count",0));
        when(db.write(eq(TOKEN),eq("PATCH"),eq("documents"),anyMap(),any())).thenAnswer(inv ->
                JSON.arrayNode().add(doc.deepCopy().setAll((ObjectNode)inv.getArgument(4)).deepCopy()));
    }

    @Test void storedFilesAreStreamedOnlyAsCurrentOwner() throws Exception {
        localParser();
        var input = spy(new java.io.ByteArrayInputStream(new byte[]{1,2,3}));
        when(storage.download(TOKEN,KEY)).thenReturn(new org.springframework.core.io.InputStreamResource(input));
        mvc.perform(post("/api/documents/" + DID + "/process").header("Authorization",AUTH))
                .andExpect(status().isOk()).andExpect(jsonPath("$.documents[0].document.extracted_text").value("本机处理"));
        verify(engine).extractLocal(eq("资料.txt"),eq("source"),same(input));
        verify(input).close();
        verify(engine,never()).compute(any(),any(),any());
    }

    @Test void ownerMismatchRejectedBeforeDownloadOrExtraction() throws Exception {
        localParser();
        doc.put("storage_path", "another-owner/"+PID+"/"+DID+".txt");
        mvc.perform(post("/api/documents/" + DID + "/process").header("Authorization",AUTH))
                .andExpect(status().isForbidden());
        verifyNoInteractions(storage);
        verify(engine,never()).extractLocal(any(),any(),any());
        verify(db,never()).write(any(),any(),any(),any(),any());
    }

    @Test void photoDoesNotDownloadOriginal() throws Exception {
        localParser();
        doc.put("kind","photo").put("storage_path",KEY.replace(".txt",".png")).put("original_name","照片.png");
        mvc.perform(post("/api/documents/" + DID + "/process").header("Authorization",AUTH))
                .andExpect(status().isOk());
        verify(engine).extractLocal(eq("照片.png"),eq("photo"),any());
        verifyNoInteractions(storage);
    }

    @Test void freshLargeUploadNeverFetchesASecondCopy() throws Exception {
        localParser();
        when(db.get(eq(TOKEN),eq("documents"),anyMap())).thenReturn(JSON.arrayNode());
        when(storage.upload(eq(TOKEN),eq("POST"),anyString(),eq("text/plain"),any(),eq(false)))
                .thenReturn(new DirectStorageClient.Reply(200,"application/json",new byte[0],0));
        when(db.write(eq(TOKEN),eq("POST"),eq("documents"),anyMap(),any())).thenAnswer(inv ->
                JSON.arrayNode().add(((ObjectNode)inv.getArgument(4)).deepCopy().put("review_revision",0).put("extraction_status","pending")));
        byte[] bytes = new byte[DirectStorageClient.INLINE_BYTES+23];
        when(engine.extractLocal(eq("原件.txt"),eq("source"),any())).thenAnswer(inv -> {
            assertArrayEquals(bytes, ((java.io.InputStream)inv.getArgument(2)).readAllBytes());
            return JSON.objectNode().put("status","ready").put("text","复用上传流").put("warning","").put("low_confidence_count",0);
        });
        mvc.perform(multipart("/api/projects/" + PID + "/documents").file(new MockMultipartFile("files",
                "原件.txt","text/plain",bytes)).header("Authorization",AUTH))
                .andExpect(status().isOk()).andExpect(jsonPath("$.documents[0].document.extracted_text").value("复用上传流"));
        verify(storage,never()).download(any(),any());
        verify(engine,never()).compute(any(),any(),any());
    }
}
