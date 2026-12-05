package website.stardust.cloud;

import static website.stardust.cloud.DirectMaterialData.JSON;
import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.Mockito.*;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.*;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.NullNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.nio.file.Path;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

class DirectMaterialJobsTest {
    private static final String PID = "a".repeat(32), JOB = "b".repeat(32), KEY = "c".repeat(32);
    private static final String AUTH = "Bearer fixture", OWNER = "verified-owner";
    private static final String BASE = "/api/projects/" + PID + "/material";
    private final DirectMaterialData data = mock(DirectMaterialData.class);
    private final DirectEngine engine = mock(DirectEngine.class);
    private final DirectMaterialStorage storage = mock(DirectMaterialStorage.class);
    private final DirectMaterialReview review = mock(DirectMaterialReview.class);
    private final SupabaseClient db = mock(SupabaseClient.class);
    private final CloudDatabaseBroker broker = mock(CloudDatabaseBroker.class);
    private final CloudTasks tasks = new CloudTasks(db, broker);
    private final ObjectNode project = JSON.objectNode().put("id", PID).put("material_revision", 1);
    private final ObjectNode calculated = JSON.objectNode().put("input_snapshot", "a".repeat(20))
            .put("conflicting_requirements", false);
    private final ObjectNode body = JSON.objectNode().put("kind","section").put("target","intro")
            .put("revision",1).put("idempotency_key",KEY).put("confirm_paid",true);
    private final ObjectNode job = JSON.objectNode().put("id",JOB).put("project_id",PID).put("target","intro")
            .put("kind","section").put("status","pending");
    @org.junit.jupiter.api.io.TempDir Path tempRoot;
    private MockMvc mvc;
    private DirectMaterialJobs controller;

    @BeforeEach void setup() {
        controller = new DirectMaterialJobs(data,
                new DirectMaterialAdmission(data,storage,engine,tasks,true,true,"local"),
                tasks,engine,storage,review);
        mvc = MockMvcBuilders.standaloneSetup(controller).setControllerAdvice(new CloudErrors()).build();
        project.putObject("state").put("skill_id", "challenge-cup").put("outline_confirmed",true);
        project.putArray("outline").addObject().put("id","intro").put("title","介绍");
        project.putObject("sections").put("intro","手写稿");
        project.putArray("diagrams");
        when(data.project(AUTH,PID)).thenReturn(project);
        when(data.find(eq(AUTH),eq(PID),eq(KEY),any())).thenReturn(NullNode.instance);
        when(data.source(eq(AUTH), any(), anyInt())).thenAnswer(inv -> {
            var source = JSON.objectNode();
            source.set("project", project.deepCopy());
            source.putArray("documents");
            source.putArray("messages");
            return source;
        });
        when(data.documents(AUTH,PID)).thenReturn(JSON.arrayNode());
        when(data.chunks(AUTH,PID)).thenReturn(JSON.arrayNode());
        when(engine.compute(eq(AUTH),eq("material-context"),any())).thenReturn(calculated);
        when(broker.submit(eq("fixture"),any())).thenReturn(job);
        when(db.rpc(eq("fixture"),eq("material_jobs_api"),any())).thenAnswer(inv -> {
            return "get".equals(((JsonNode)inv.getArgument(2)).path("p_action").asText()) ? job : NullNode.instance;
        });
    }

    private org.springframework.test.web.servlet.ResultActions submit() throws Exception {
        return mvc.perform(post(BASE + "/jobs").header("Authorization",AUTH).requestAttr("stardust.verified.user",OWNER)
                .contentType("application/json").content(body.toString()));
    }

    @Test void catalogueSectionsUseServerSnapshotAndTheSameAtomicBroker() throws Exception {
        JsonNode tracks = new ObjectMapper().readTree(Path.of("../index.json").toFile()).path("skills");
        assertEquals(35, tracks.size());
        for (JsonNode entry : tracks) {
            String skill = entry.path("name").asText();
            ((ObjectNode)project.get("state")).put("skill_id",skill);
            calculated.remove("personal_section_needs_model");
            calculated.remove("section_evidence");
            if (MaterialSkills.INNOVATION.equals(skill)) calculated.put("section_evidence",false);
            if (MaterialSkills.PERSONAL.contains(skill)) calculated.put("personal_section_needs_model",true);
            submit().andExpect(status().isAccepted()).andExpect(jsonPath("$.id").value(JOB))
                    .andExpect(jsonPath("$.payload").doesNotExist());
        }
        verify(broker,times(35)).submit(eq("fixture"),argThat(args -> {
            JsonNode snap = args.get("payload");
            return OWNER.equals(snap.at("/project/owner_id").asText()) && OWNER.equals(snap.path("owner_id").asText())
                    && "spring-boot".equals(snap.path("business_runtime").asText())
                    && snap.path("direct_workbench").isBoolean() && snap.get("direct_workbench").booleanValue()
                    && snap.path("output_path").asText().equals(OWNER + "/" + PID + "/_material/" + snap.get("job_id").asText() + ".zip");
        }));
    }

    @Test void clientCannotSetSnapshotOrOmitModelConsent() throws Exception {
        for (String field : new String[]{"owner_id","payload","direct_workbench","required_micro_cny","section_evidence","spec"}) {
            body.put(field, "forged");
            submit().andExpect(status().isUnprocessableEntity());
            body.remove(field);
        }
        body.remove("confirm_paid");
        submit().andExpect(status().isUnprocessableEntity());
        verifyNoInteractions(engine,broker,storage);
    }

    @Test void byokReceiptAndReplaysNeverExposeApiKey() throws Exception {
        String secret = "mock-key-only";
        body.putObject("llm_config").put("provider","openai_compatible").put("api_key",secret);
        calculated.put("config_ciphertext","c".repeat(80));
        submit().andExpect(status().isAccepted());
        verify(broker).submit(eq("fixture"),argThat(a -> !a.toString().contains(secret) && a.path("required_micro_cny").asInt() == 0
                && a.at("/payload/config_ciphertext").asText().length() == 80));
        when(data.find(AUTH,PID,KEY,"challenge-cup")).thenReturn(job);
        body.put("revision",0);
        submit().andExpect(status().isAccepted());
        verifyNoMoreInteractions(broker);
        verify(engine,times(1)).compute(any(),any(),any());
    }

    @Test void onlyTheStoredConfirmedPlanDeterminesFigureTargetAndDownloads() throws Exception {
        var docId = "d".repeat(32);
        var doc = JSON.objectNode().put("id",docId).put("project_id",PID).put("kind","photo")
                .put("content_type","image/png").put("storage_path",OWNER+"/"+PID+"/"+docId+".png");
        var docs = JSON.arrayNode().add(doc);
        var plan = ((ObjectNode)project.get("state")).putArray("_material_plans").addObject()
                .put("id","illustration").put("confirmed",true).put("renderer","upload").put("document_id",docId);
        var source = JSON.objectNode();
        source.set("project",project);
        source.set("documents",docs);
        source.putArray("messages");
        calculated.set("spec",plan.deepCopy().put("text_confirmed",false));
        when(data.source(AUTH,project,30)).thenReturn(source);
        when(data.documents(AUTH,PID)).thenReturn(docs);
        when(storage.sign(eq(AUTH),anyString(),eq(false))).thenReturn("download-ticket");
        when(storage.sign(eq(AUTH),anyString(),eq(true))).thenReturn("upload-ticket");
        body.put("kind","figure").put("target","illustration").put("confirm_paid",false);
        submit().andExpect(status().isAccepted());
        verify(broker).submit(eq("fixture"),argThat(a -> docId.equals(a.at("/payload/downloads/0/id").asText())
                && "download-ticket".equals(a.at("/payload/downloads/0/url").asText())
                && !a.at("/payload/paid").asBoolean() && a.path("required_micro_cny").asLong() == 0));
        plan.put("confirmed",false);
        submit().andExpect(status().isUnprocessableEntity());
        verifyNoMoreInteractions(broker);
    }

    @Test void chunksThatLostTheirConfirmedSourceCannotReachInferenceOrAdmission() throws Exception {
        when(data.chunks(AUTH, PID)).thenReturn(JSON.arrayNode().add(JSON.objectNode()
                .put("id","chunk").put("document_id","deleted").put("content","stale")));
        submit().andExpect(status().isConflict());
        verifyNoInteractions(engine,broker);
    }

    @Test void emptyExportRequiresExplicitConfirmationAndPlanTargetsRequireConfirmedOutline() throws Exception {
        body.put("kind","export");
        project.putObject("sections");
        submit().andExpect(status().isUnprocessableEntity());
        body.put("allow_empty_draft", true);
        submit().andExpect(status().isAccepted());
        verify(data).source(AUTH,project,200);
        body.put("kind","plan");
        ((ObjectNode)project.get("state")).put("outline_confirmed",false);
        submit().andExpect(status().isUnprocessableEntity());
        verify(broker,times(1)).submit(any(),any());
    }

    @Test void mutationBeforeCommitAndInsufficientCreditUseDistinctStatuses() throws Exception {
        when(data.documents(AUTH,PID)).thenReturn(JSON.arrayNode().add("changed"));
        submit().andExpect(status().isConflict());
        verifyNoInteractions(broker);
        when(data.documents(AUTH,PID)).thenReturn(JSON.arrayNode());
        when(broker.submit(any(),any())).thenReturn(JSON.objectNode().put("insufficient_credits",true));
        submit().andExpect(status().isPaymentRequired());
    }

    @Test void recoverGrantExportRechecksPrivacyBeforeReturningReceipt() throws Exception {
        ((ObjectNode)project.get("state")).put("skill_id","grant-application");
        body.put("kind","export").put("revision",0);
        when(data.find(AUTH,PID,KEY,"grant-application")).thenReturn(job);
        when(engine.compute(eq(AUTH),eq("material-context"),any())).thenThrow(DirectProjectStore.invalid("收入偏好已变化"));
        submit().andExpect(status().isUnprocessableEntity());
        verifyNoInteractions(broker,storage);
    }

    @Test void exportRecoveryRequiresExportAndCancelIsRetryable() throws Exception {
        when(db.rpc(any(),eq("material_jobs_api"),any())).thenReturn(job);
        mvc.perform(get(BASE+"/exports/by-request/"+KEY).header("Authorization",AUTH)).andExpect(status().isNotFound());
        job.put("kind","export").put("status","cancelled");
        mvc.perform(get(BASE+"/exports/by-request/"+KEY).header("Authorization",AUTH)).andExpect(status().isOk());
        mvc.perform(post(BASE+"/jobs/"+JOB+"/cancel").header("Authorization",AUTH))
                .andExpect(jsonPath("$.status").value("cancelled"));
        verify(db, never()).rpc(any(),any(),argThat(p -> "cancel".equals(p.path("p_action").asText())));
    }

    @Test void applyingIncompleteDraftRequiresConsentAndUsesStoredContentOnly() throws Exception {
        job.put("status","completed");
        job.putObject("result").put("content","生成稿").put("review_incomplete",true);
        var raw = job.deepCopy();
        raw.putObject("payload").put("base_revision",1).put("input_snapshot","a".repeat(20));
        when(data.raw(AUTH,PID,JOB)).thenReturn(raw);
        when(broker.apply(any(),any())).thenReturn(JSON.objectNode().put("applied",true).put("content","生成稿"));
        var route = BASE+"/jobs/"+JOB+"/apply";
        mvc.perform(post(route).header("Authorization",AUTH)).andExpect(status().isConflict());
        verifyNoInteractions(broker);
        mvc.perform(post(route).header("Authorization",AUTH).contentType("application/json")
                        .content("{\"use_unreviewed_draft\":true}"))
                .andExpect(status().isOk()).andExpect(jsonPath("$.conflict_status").value("user_edit_preserved"));
        verify(broker).apply(eq("fixture"),argThat(a -> "生成稿".equals(a.at("/fields/sections/intro").asText())
                && "a7cc67a0ef58c842d32f".equals(a.at("/fields/state/_material_output_inputs/intro/blocks_version").asText())
                && a.path("revision").asInt()==1));
        verifyNoInteractions(engine);
    }

    @Test void applyPlanValidatesExactlyOneStoredSpecAndKeepsNormalizedFields() throws Exception {
        job.put("status","completed").put("kind","plan");
        ObjectNode plan = job.putObject("result").putObject("plan").put("id","figure_intro")
                .put("section_id","intro").put("title","核对");
        plan.putArray("nodes").add("步骤");
        var raw = job.deepCopy();
        raw.putObject("payload").put("base_revision",1);
        when(data.raw(AUTH,PID,JOB)).thenReturn(raw);
        var route = BASE+"/jobs/"+JOB+"/apply";
        ObjectNode normalized = plan.deepCopy().put("renderer","svg").put("text_confirmed",false);
        when(engine.compute(eq(AUTH),eq("figure-specs"),argThat(r -> r.path("items").size()==1
                && plan.equals(r.at("/items/0"))))).thenReturn(JSON.arrayNode(), JSON.arrayNode().add(normalized));
        mvc.perform(post(route).header("Authorization",AUTH)).andExpect(status().isServiceUnavailable());
        verifyNoInteractions(broker);
        when(broker.apply(eq("fixture"),any())).thenReturn(JSON.objectNode().put("applied",true));
        mvc.perform(post(route).header("Authorization",AUTH)).andExpect(status().isOk());
        verify(broker).apply(eq("fixture"),argThat(request -> normalized.equals(request.at("/fields/state/_material_plans/0"))));
    }

    @Test void staleAndPrivateWordDownloadsFailClosedAndReturnDigestForACurrentFile() throws Exception {
        job.put("status","completed").put("kind","export").putObject("result");
        var raw = job.deepCopy();
        raw.putObject("payload").put("output_path", OWNER+"/"+PID+"/_material/"+JOB+".zip")
                .set("project",project);
        when(data.raw(AUTH,PID,JOB)).thenReturn(raw);
        when(storage.stage(eq(AUTH),any(),eq("proposal.docx"),eq(true))).thenAnswer(inv -> staged());
        var check = JSON.objectNode().put("current",false).put("omitted",false);
        when(engine.compute(eq(AUTH),eq("material-export-check"),any())).thenReturn(check);
        var request = get(BASE+"/jobs/"+JOB+"/files/proposal.docx?current=true").header("Authorization",AUTH)
                .requestAttr("stardust.verified.user", OWNER);
        mvc.perform(request).andExpect(status().isConflict());
        check.put("current",true).put("omitted",true);
        mvc.perform(request).andExpect(status().isConflict());
        check.put("word_sha256","mock-hash");
        mvc.perform(request).andExpect(status().isOk()).andExpect(content().bytes(new byte[]{1,2,3}))
                .andExpect(header().string("Repr-Digest","sha-256=:A5BYxvLAy0ksUzsKTRTvd8wPeKvMztUofYShogEc+4E=:"))
                .andExpect(header().string("Cache-Control","private, no-store"));
        assertClean();
    }

    private DirectMaterialStorage.StagedFile staged() throws Exception {
        byte[] bytes = {1,2,3};
        var path = java.nio.file.Files.createTempFile(tempRoot, "selected-", ".part");
        java.nio.file.Files.write(path, bytes);
        return new DirectMaterialStorage.StagedFile(path, bytes.length, DirectMaterialJobs.sha256().digest(bytes), "mock-hash");
    }

    private void assertClean() throws Exception {
        try (var files = java.nio.file.Files.list(tempRoot)) { assertEquals(0, files.count()); }
    }

    @Test void disconnectedClientReleasesStagedFile() throws Exception {
        job.put("kind","figure").put("status","completed").putObject("result");
        ObjectNode raw = job.deepCopy();
        raw.putObject("payload").put("output_path", OWNER+"/"+PID+"/_material/"+JOB+".zip");
        when(data.raw(AUTH,PID,JOB)).thenReturn(raw);
        when(storage.stage(eq(AUTH),any(),eq("figure.png"),eq(false))).thenAnswer(inv -> staged());
        var response = mock(jakarta.servlet.http.HttpServletResponse.class);
        var out = mock(jakarta.servlet.ServletOutputStream.class);
        when(response.getOutputStream()).thenReturn(out);
        doThrow(new java.io.IOException("disconnected")).when(out).write(any(byte[].class),anyInt(),anyInt());
        doThrow(new java.io.IOException("disconnected")).when(out).write(any(byte[].class));
        var request = new org.springframework.mock.web.MockHttpServletRequest();
        request.setAttribute("stardust.verified.user",OWNER);
        org.springframework.web.context.request.RequestContextHolder.setRequestAttributes(
                new org.springframework.web.context.request.ServletRequestAttributes(request));
        try {
            assertThrows(java.io.IOException.class, () -> controller.download(AUTH,PID,JOB,"figure.png",false,response));
            assertClean();
        } finally { org.springframework.web.context.request.RequestContextHolder.resetRequestAttributes(); }
    }
}
