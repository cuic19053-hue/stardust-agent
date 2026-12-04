package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.fasterxml.jackson.databind.node.JsonNodeFactory;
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
        CloudDatabaseBroker actual = new CloudDatabaseBroker(client,new ObjectMapper(),"j".repeat(32),"v".repeat(32),
            "https://agent.stardust.website");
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

    @Test void replayUsesSameOwnerScopedFindAsLookupBeforeRevisionOrBalanceChecks() {
        ObjectNode args = submission("method", "方法").put("idempotency", "second-key");
        ((ObjectNode) args.get("payload")).put("base_revision", 99);
        ObjectNode ids = JSON.objectNode().put("project_id", PROJECT).put("idempotency", "second-key");
        ObjectNode params = JSON.objectNode().put("p_action", "find");
        params.set("p_args", ids);
        JsonNode original = JSON.objectNode().put("id", "c".repeat(32)).put("project_id", PROJECT)
                .put("status", "completed");
        when(client.rpc("jwt", "material_jobs_api", params)).thenReturn(original);

        assertSame(original, tasks.admit("jwt", OWNER, args));
        assertSame(original, tasks.lookup("Bearer jwt", "find", ids));
        verify(client, times(2)).rpc("jwt", "material_jobs_api", params);
        verifyNoInteractions(broker);
    }

    @ParameterizedTest @ValueSource(strings={"owner_id", "business_runtime"})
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
