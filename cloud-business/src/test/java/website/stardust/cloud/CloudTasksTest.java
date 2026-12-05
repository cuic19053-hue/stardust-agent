package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.fasterxml.jackson.databind.node.JsonNodeFactory;
import java.nio.file.Path;
import java.util.Set;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.web.server.ResponseStatusException;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.Mockito.*;

class CloudTasksTest {
    private static final JsonNodeFactory JSON = JsonNodeFactory.instance;
    private static final String ID = "a".repeat(32), PROJECT = "b".repeat(32), OWNER = "user";
    private final SupabaseClient client = mock(SupabaseClient.class);
    private final CloudDatabaseBroker broker = mock(CloudDatabaseBroker.class);
    private final CloudTasks tasks = new CloudTasks(client, broker);

    private ObjectNode submission(String target, String title) {
        var args = JSON.objectNode().put("id", ID).put("project_id", PROJECT).put("kind","section")
                .put("target", target).put("idempotency","old-click_123");
        var p = args.putObject("payload").put("base_revision",3).put("job_id",ID).put("paid",true)
                .put("platform",true).put("output_path",OWNER + "/" + PROJECT + "/_material/" + ID + ".zip")
                .put("input_snapshot","a".repeat(20));
        var project = p.putObject("project").put("material_revision",3).put("id",PROJECT);
        project.putArray("outline").addObject().put("id",target).put("title",title);
        project.putObject("state").put("outline_confirmed",true).put("method","observations");
        p.putObject("config").put("provider","preset");
        for (String k : new String[]{"messages","documents","downloads","chunks"}) p.putArray(k);
        return args;
    }

    @Test void registeredCatalogueAdmitsEveryTaskKindWithTheCorrectFirstHold() throws Exception {
        var catalogue = new ObjectMapper().readTree(Path.of("../index.json").toFile()).path("skills");
        assertFalse(catalogue.isEmpty());
        when(broker.submit(eq("jwt"), any())).thenReturn(JSON.objectNode().put("id", ID));
        for (JsonNode entry : catalogue) {
            String skill = entry.path("name").textValue();
            boolean personal = Set.of("scholarship", "honor", "political", "military", "study_abroad")
                .contains(entry.path("category").asText())
                || Set.of("graduate-recommendation", "selected-graduate", "major-transfer").contains(skill);
            assertEquals(personal, MaterialSkills.PERSONAL.contains(skill), skill);
            for (String kind : new String[]{"section", "outline", "plan", "figure", "export"}) {
                ObjectNode args = submission("project_info", "基本信息").put("kind", kind);
                var p = (ObjectNode) args.get("payload");
                var state = (ObjectNode) p.at("/project/state");
                state.put("skill_id", skill);
                if (kind.equals("section") && personal)
                    args.put("personal_section_needs_model", true);
                long hold = 200000;
                if (kind.equals("section") && skill.equals("innovation-research")) hold = 0;
                if (kind.equals("figure")) {
                    var plan = state.putArray("_material_plans").addObject().put("id", "project_info")
                        .put("confirmed", true).put("renderer", "gpt");
                    p.set("spec", plan.deepCopy());
                    hold = 2000000;
                }
                if (kind.equals("export")) {
                    p.remove("config");
                    p.put("paid", false).put("platform", false);
                    hold = 0;
                }
                tasks.admit("jwt", OWNER, args);
                assertEquals(hold, args.get("required_micro_cny").longValue(), skill + "/" + kind);
            }
        }
    }

    @Test void malformedOrUnregisteredTrackCannotReplayOrEnqueue() throws Exception {
        var json = new ObjectMapper();
        for (String raw : new String[]{"null", "[]", "42", "{\"skill_id\":null}", "{\"skill_id\":{}}",
                "{\"skill_id\":\"\"}", "{\"skill_id\":\"invented\"}"}) {
            var args = submission("method", "方法");
            ((ObjectNode) args.at("/payload/project")).set("state", json.readTree(raw));
            assertThrows(ResponseStatusException.class, () -> tasks.admit("jwt", OWNER, args));
        }
        verifyNoInteractions(client, broker);
    }

    @ParameterizedTest @ValueSource(booleans={true, false})
    void personalPlatformSectionConsumesOnlyTheVerifiedPythonDecision(boolean needsModel) {
        var args = submission("project_info", "基本信息").put("personal_section_needs_model", needsModel);
        ((ObjectNode)args.at("/payload/project/state")).put("skill_id", " GRANT_APPLICATION ");
        when(broker.submit(eq("jwt"), any())).thenReturn(JSON.objectNode().put("id", ID));
        tasks.admit("jwt", OWNER, args);
        assertEquals(needsModel ? 200000 : 0, args.path("required_micro_cny").longValue());
        assertFalse(args.has("personal_section_needs_model"));
        assertFalse(args.get("payload").has("personal_section_needs_model"));
        verify(broker).submit("jwt", args);
    }

    @Test void invalidOrMisplacedPersonalDecisionNeverReachesReplayOrWrite() throws Exception {
        for (String raw : new String[]{"null", "1", "\"false\"", "{}"}) {
            var args = submission("method", "章节");
            ((ObjectNode)args.at("/payload/project/state")).put("skill_id", "national-scholarship");
            args.set("personal_section_needs_model", new ObjectMapper().readTree(raw));
            assertThrows(ResponseStatusException.class, () -> tasks.admit("jwt", OWNER, args));
        }
        for (String skill : new String[]{"innovation-research", "challenge-cup", "national-scholarship"}) {
            var args = submission("method", "章节").put("personal_section_needs_model", false);
            ((ObjectNode)args.at("/payload/project/state")).put("skill_id", skill);
            if (skill.equals("national-scholarship")) ((ObjectNode)args.get("payload")).put("platform", false);
            assertThrows(ResponseStatusException.class, () -> tasks.admit("jwt", OWNER, args));
        }
        var outline = submission("method", "章节").put("kind", "outline").put("personal_section_needs_model", false);
        ((ObjectNode)outline.at("/payload/project/state")).put("skill_id", "national-scholarship");
        assertThrows(ResponseStatusException.class, () -> tasks.admit("jwt", OWNER, outline));
        verifyNoInteractions(client, broker);
    }

    @Test void aMissingPersonalHintCanRecoverOnlyAnExistingReceipt() {
        ObjectNode args = submission("old", "已删除的章节");
        ObjectNode project = (ObjectNode)args.at("/payload/project");
        ((ObjectNode)project.get("state")).put("skill_id", "grant-application");
        project.putArray("outline");
        assertThrows(ResponseStatusException.class, () -> tasks.admit("jwt", OWNER, args));
        var receipt = JSON.objectNode().put("id", ID).put("project_id", PROJECT).put("status", "completed");
        when(client.rpc(eq("jwt"), eq("material_jobs_api"), any())).thenReturn(receipt);
        assertSame(receipt, tasks.admit("jwt", OWNER, args));
        verifyNoInteractions(broker);
    }

    @Test void emptyNonResearchPlanIsFreeButUngroundedNonPersonalChapterCallsTheModel() {
        when(broker.submit(eq("jwt"), any())).thenReturn(JSON.objectNode().put("id", ID));
        for (String kind : new String[]{"plan", "section"}) {
            var args = submission("custom", "竞赛目标").put("kind", kind);
            var state = (ObjectNode) args.at("/payload/project/state");
            state.put("skill_id", "challenge-cup").remove("method");
            tasks.admit("jwt", OWNER, args);
            assertEquals(kind.equals("section") ? 200000 : 0, args.get("required_micro_cny").longValue());
        }
    }

    @Test void newAdmissionPassesVerifiedIdentityAndTextHoldToTheTransaction() {
        ObjectNode args = submission("method","方法");
        when(broker.submit(eq("jwt"), any())).thenReturn(JSON.objectNode().put("insufficient_credits",true));
        var e = assertThrows(ResponseStatusException.class, () -> tasks.admit("jwt",OWNER,args));
        assertEquals(402, e.getStatusCode().value());
        assertEquals("积分不足",e.getReason());
        assertEquals(OWNER,args.at("/payload/owner_id").asText());
        assertEquals(200000,args.path("required_micro_cny").asInt());
        verify(broker).submit("jwt", args);
    }

    @ParameterizedTest @ValueSource(strings={"基本信息登记", "第一章 项目概况"})
    void deterministicTitlesBypassBalanceAdmission(String title) {
        ObjectNode args = submission("method", title);
        when(broker.submit(eq("jwt"),any())).thenReturn(JSON.objectNode().put("id",ID));
        assertEquals(ID,tasks.admit("jwt",OWNER,args).path("id").asText());
        assertEquals(0,args.path("required_micro_cny").asInt());
    }

    @Test void freeRoutesEncryptedByokAndMissingGrounding() {
        when(broker.submit(eq("jwt"),any())).thenReturn(JSON.objectNode().put("id",ID));
        ObjectNode args = submission("project_info","Overview");
        tasks.admit("jwt",OWNER,args);
        assertEquals(0,args.get("required_micro_cny").longValue());
        args = submission("method","研究方法");
        ((ObjectNode)args.at("/payload/project/state")).remove("method");
        tasks.admit("jwt",OWNER,args);
        assertEquals(0,args.get("required_micro_cny").longValue());
        args = submission("method","研究方法");
        ObjectNode p = (ObjectNode) args.get("payload");
        p.remove("config");
        p.put("platform",false).put("config_ciphertext","a".repeat(48));
        tasks.admit("jwt",OWNER,args);
        assertEquals(0,args.get("required_micro_cny").longValue());
    }

    @Test void confirmedRetrievalTriggersTextAdmissionForACustomSection() {
        ObjectNode args = submission("custom", "非标准章节").put("section_evidence",true);
        when(broker.submit(eq("jwt"),any())).thenReturn(JSON.objectNode().put("id",ID));
        tasks.admit("jwt",OWNER,args);
        assertFalse(args.has("section_evidence"));
        assertEquals(200000,args.get("required_micro_cny").longValue());
    }

    @Test void trustedGptFigureNeedsImageHoldAndNonModelWorkDoesNot() {
        when(broker.submit(eq("jwt"),any())).thenReturn(JSON.objectNode().put("id",ID));
        for (String renderer : new String[]{"gpt","svg"}) {
            ObjectNode args = submission("fig","figure").put("kind","figure");
            ObjectNode p = (ObjectNode)args.get("payload");
            var plan = ((ObjectNode)args.at("/payload/project/state")).putArray("_material_plans").addObject()
                .put("id","fig").put("confirmed",true).put("renderer",renderer);
            p.set("spec",plan.deepCopy());
            if (renderer.equals("svg")) { p.remove("config"); p.put("paid",false).put("platform",false); }
            tasks.admit("jwt",OWNER,args);
            assertEquals(renderer.equals("gpt") ? 2000000 : 0, args.get("required_micro_cny").longValue());
        }
    }

    @Test void largeSnapshotPassesDirectlyToScopedRpcWithOnlyTheNewCapability() {
        CloudDatabaseBroker actual = new CloudDatabaseBroker(client, new ObjectMapper(), "j".repeat(32), "v".repeat(32));
        ObjectNode args = submission("method","方法");
        ((ObjectNode)args.at("/payload/project")).put("description","a".repeat(5_000_000));
        when(client.rpc(eq("jwt"),eq("material_admit_innovation_job"),any())).thenReturn(JSON.objectNode().put("id",ID));
        new CloudTasks(client,actual).admit("jwt",OWNER,args);
        var captured = org.mockito.ArgumentCaptor.forClass(JsonNode.class);
        verify(client).rpc(eq("jwt"),eq("material_admit_innovation_job"),captured.capture());
        JsonNode params = captured.getValue();
        assertEquals("j".repeat(32),params.get("p_secret").textValue());
        assertEquals(200_000,params.get("p_required").intValue());
        assertFalse(params.get("p_args").has("required_micro_cny"));
        assertEquals("spring-boot", params.at("/p_args/payload/business_runtime").textValue());
        assertFalse(params.at("/p_args/payload").has("direct_workbench"));
        assertEquals(5_000_000,params.at("/p_args/payload/project/description").textValue().length());
    }

    @Test void returnsOriginalReplayReceiptFromLockedAdmission() {
        JsonNode receipt = JSON.objectNode().put("id", ID).put("status","completed");
        when(broker.submit(eq("jwt"),any())).thenReturn(receipt);
        assertEquals(receipt,tasks.admit("jwt",OWNER,submission("method","方法")));
        var ordered = inOrder(client, broker);
        ordered.verify(client).rpc(eq("jwt"), eq("material_jobs_api"), any());
        ordered.verify(broker).submit(eq("jwt"), any());
    }

    @Test void replayChecksStoredTrackBeforeRevisionOrBalanceChecks() {
        ObjectNode args = submission("method", "方法").put("idempotency", "second-key");
        ((ObjectNode) args.get("payload")).put("base_revision", 99);
        ObjectNode ids = JSON.objectNode().put("project_id", PROJECT).put("idempotency", "second-key");
        ObjectNode params = JSON.objectNode().put("p_action", "find");
        params.set("p_args", ids);
        JsonNode original = JSON.objectNode().put("id", "c".repeat(32)).put("project_id", PROJECT)
                .put("status", "completed");
        ObjectNode scoped = params.deepCopy();
        ((ObjectNode) scoped.get("p_args")).put("skill_id", "innovation-research");
        when(client.rpc("jwt", "material_jobs_api", scoped)).thenReturn(original);
        when(client.rpc("jwt", "material_jobs_api", params)).thenReturn(original);

        assertSame(original, tasks.admit("jwt", OWNER, args));
        assertSame(original, tasks.lookup("Bearer jwt", "find", ids));
        verify(client).rpc("jwt", "material_jobs_api", scoped);
        verify(client).rpc("jwt", "material_jobs_api", params);
        verifyNoInteractions(broker);
    }

    @ParameterizedTest @ValueSource(strings={"owner_id", "business_runtime", "direct_workbench"})
    void rejectServerOwnedPayloadFieldsBeforeLookupOrWrite(String field) {
        ObjectNode args = submission("method","方法");
        ((ObjectNode)args.get("payload")).put(field, "spring-boot");
        assertThrows(ResponseStatusException.class, () -> tasks.admit("jwt",OWNER,args));
        verifyNoInteractions(client, broker);
    }

    @Test void applyUsesImmutableContentAndScopedExistingTransaction() {
        var args = JSON.objectNode().put("project_id",PROJECT).put("id",ID).put("revision",3);
        var fields = args.putObject("fields");
        fields.putObject("state");
        var sections = fields.putObject("sections").put("method","changed");
        var job = JSON.objectNode().put("status","completed").put("kind","section").put("target","method");
        var saved = job.putObject("result").put("content","accepted");
        when(client.rpc(eq("jwt"),eq("material_jobs_api"),any())).thenReturn(job);
        assertThrows(ResponseStatusException.class,() -> tasks.apply("Bearer jwt",args));
        verifyNoInteractions(broker);
        sections.put("method","accepted");
        tasks.apply("Bearer jwt",args);
        verify(broker).apply("jwt",args);
        saved.put("applied",true);
        assertSame(saved,tasks.apply("Bearer jwt",args));
        verifyNoMoreInteractions(broker);
    }
}
