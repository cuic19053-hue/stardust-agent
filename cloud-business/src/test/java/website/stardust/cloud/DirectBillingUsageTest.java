package website.stardust.cloud;

import com.fasterxml.jackson.databind.*;
import java.util.Map;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.http.HttpStatus;
import org.springframework.mock.env.MockEnvironment;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;
import org.springframework.web.server.ResponseStatusException;

import static org.assertj.core.api.Assertions.*;
import static org.mockito.Mockito.*;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.*;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;

class DirectBillingUsageTest {
    private final ObjectMapper json = new ObjectMapper();
    private final SupabaseClient db = mock(SupabaseClient.class);
    private final DirectProjectStore projects = mock(DirectProjectStore.class);
    private final DirectBillingProvider provider = mock(DirectBillingProvider.class);
    private final DirectBillingReceipts receipts = new DirectBillingReceipts(provider);
    private final MockEnvironment env = new MockEnvironment().withProperty("ADMIN_DASHBOARD_TOKEN","fixture-admin")
            .withProperty("BILLING_DIAGNOSTIC_TOKEN","probe").withProperty("WORKBENCH_BACKEND_SECRET","capability");
    private MockMvc mvc;

    @BeforeEach void setup() {
        var usage = new DirectBillingUsage(db,projects);
        mvc = MockMvcBuilders.standaloneSetup(usage,new DirectBillingAdmin(new DirectBillingSettings(env),provider,receipts,db,usage,mock(DirectBillingBroker.class)))
                .setControllerAdvice(new CloudErrors()).build();
    }

    private void usageRows() throws Exception {
        var stats = json.readTree("[{\"id\":\"a1\",\"task_type\":\"generate\",\"model\":\"m\",\"total_tokens\":8,\"completion_tokens\":3,\"prompt_tokens\":5,\"latency_ms\":100}]");
        var logs = json.readTree("[{\"key_fingerprint\":\"admin-only\",\"projects\":{\"title\":\"A\"}}]");
        when(db.get(eq("jwt"),eq("token_usages"),anyMap())).thenAnswer(call -> {
            Map<String,String> query = call.getArgument(2);
            if (query.containsKey("id")) return json.createArrayNode();
            return query.get("select").startsWith("*") ? logs.deepCopy() : stats;
        });
        when(projects.find("Bearer jwt","mine")).thenReturn(json.createObjectNode().put("title","A"));
    }

    @Test void usageShapesPreserveOwnerAndDashboardScopes() throws Exception {
        usageRows();
        mvc.perform(get("/api/projects/mine/usage?limit=900").header("Authorization","Bearer jwt"))
                .andExpect(status().isOk()).andExpect(jsonPath("$.project_id").value("mine"))
                .andExpect(jsonPath("$.stats.by_task[0].tokens").value(8))
                .andExpect(jsonPath("$.logs[0].key_fingerprint").doesNotExist())
                .andExpect(jsonPath("$.logs[0].project_title").value("A"));
        verify(db).get("jwt","token_usages",Map.of("project_id","eq.mine","order","created_at.desc","limit","200","offset","0","select","*,projects(title)"));
        mvc.perform(get("/api/projects/mine/token-stats").header("Authorization","Bearer jwt"))
                .andExpect(jsonPath("$.title").value("A")).andExpect(jsonPath("$.stats.by_model[0].model").value("m"));
        mvc.perform(get("/api/token-stats").header("Authorization","Bearer jwt"))
                .andExpect(jsonPath("$.stats.total_prompt_tokens").value(5));
        mvc.perform(get("/api/admin/usage-details").header("Authorization","Bearer jwt")).andExpect(status().isForbidden());
        mvc.perform(get("/api/admin/usage-details").header("Authorization","Bearer jwt").header("x-admin-token","fixture-admin"))
                .andExpect(jsonPath("$.billing_status").value("provider_cost_reconciliation_pending"))
                .andExpect(jsonPath("$.logs[0].key_fingerprint").value("admin-only"));
    }

    @Test void interactionLookupScopesJwtProjectAndOwnerBeforeReading() throws Exception {
        when(projects.find("Bearer jwt","foreign")).thenThrow(new ResponseStatusException(HttpStatus.NOT_FOUND,"项目不存在"));
        mvc.perform(get("/api/projects/foreign/model-interactions").header("Authorization","Bearer jwt"))
                .andExpect(status().isNotFound());
        verifyNoInteractions(db);
        when(db.get(eq("jwt"),eq("workbench_model_interactions"),anyMap())).thenReturn(json.readTree("[{\"status\":\"completed\"}]"));
        mvc.perform(get("/api/projects/mine/model-interactions?limit=201").header("Authorization","Bearer jwt")
                .requestAttr("stardust.verified.user",DirectAccountTest.OWNER)).andExpect(jsonPath("$.items[0].status").value("completed"));
        verify(db).get("jwt","workbench_model_interactions",Map.of("project_id","eq.mine","user_id","eq."+DirectAccountTest.OWNER,
                "limit","100","order","created_at.desc","select","request_id,model,input_text,output_text,status,error_code,created_at,updated_at"));
    }

    @Test void completeAndUniqueReceiptIsRequiredForCharging() throws Exception {
        String id = "o2x1_" + "a".repeat(32);
        var page = json.createObjectNode().put("page",1).put("page_size",1000).put("total",1);
        var rows = page.putArray("items");
        var row = rows.addObject().put("id",1).put("user_agent","StardustWorkbench/"+id).put("api_key_id",9)
                .put("model","gpt-image-2").put("input_tokens",10).put("output_tokens",2).put("image_output_tokens",2)
                .put("image_count",1).put("prompt","private");
        when(provider.read(anyString())).thenReturn(page);
        var result = receipts.inspect(id,9);
        assertThat(result.path("actual_micro_cny").asLong()).isEqualTo(1476);
        assertThat(result.toString()).doesNotContain("private","prompt","user_agent");
        row.put("api_key_id",10);
        assertThat(receipts.inspect(id,9).path("status").asText()).isEqualTo("ownership_mismatch");
        row.put("api_key_id",9).put("image_count",2);
        assertThat(receipts.inspect(id,9).path("status").asText()).isEqualTo("invalid_receipt_pricing");
        rows.add(row.deepCopy().put("id",2));
        page.put("total",2);
        assertThat(receipts.inspect(id,9).path("status").asText()).isEqualTo("ambiguous_receipts");
        page.put("total",1);
        assertThat(receipts.inspect(id,9).path("status").asText()).isEqualTo("incomplete_scan");
    }

    @Test void newFlashModelKeepsTheExistingVerifiedTariff() {
        var row = json.createObjectNode().put("input_tokens",10000).put("output_tokens",10000)
            .put("cache_read_tokens",0).put("input_cost",".02").put("output_cost",".08")
            .put("cache_read_cost","0").put("total_cost",".10");
        assertThat(DirectBillingReceipts.charge(row,"deepseek-v4.1-flash","o2x1_"))
            .isEqualTo(DirectBillingReceipts.charge(row,"deepseek-v4-flash","o2x1_"));
        row.put("total_cost",".99");
        assertThatThrownBy(() -> DirectBillingReceipts.charge(row,"deepseek-v4.1-flash","o2x1_"))
            .isInstanceOf(IllegalArgumentException.class);
    }

    @Test void schedulerChecksCapabilityAndDatabaseFenceBeforeClaiming() throws Exception {
        mvc.perform(post("/api/admin/reconcile-usage").header("x-billing-scheduler-signature","invalid"))
                .andExpect(status().isForbidden());
        verifyNoInteractions(db,provider);
        long tick = java.time.Instant.now().getEpochSecond()/60*60;
        String sig = java.util.HexFormat.of().formatHex(DirectBilling.hmac("probe".getBytes(),
                ("stardust-billing-tick:"+tick).getBytes()));
        when(db.publicKey()).thenReturn("public");
        when(db.rpc(eq("public"),eq("billing_reconciliation_scheduler_tick"),any(),any())).thenReturn(json.readTree("{\"status\":\"duplicate\"}"));
        mvc.perform(post("/api/admin/reconcile-usage").header("x-billing-scheduler-timestamp",Long.toString(tick))
                .header("x-billing-scheduler-signature",sig)).andExpect(jsonPath("$.processed").value(0));
        verify(db,never()).rpc(any(),eq("billing_reconciliation_worker"),any(),any());
        assertThat(DirectBillingAdmin.validTick(Long.toString(tick),sig,"probe",tick+91)).isFalse();
    }
}
