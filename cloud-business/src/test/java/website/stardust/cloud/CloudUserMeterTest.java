package website.stardust.cloud;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.ResultActions;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import static org.mockito.Mockito.*;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;

class CloudUserMeterTest {
    private static final String OWNER = "00000000-0000-0000-0000-000000000001";
    private static final String PRIMARY = "v".repeat(32), WORKER = "w".repeat(32), CAPABILITY = "j".repeat(32);
    private static final String REQUEST = "o2x1_" + "a".repeat(32);
    private final ObjectMapper json = new ObjectMapper();
    private final SupabaseClient db = mock(SupabaseClient.class);
    private MockMvc api;

    @BeforeEach void setup() {
        when(db.user("session")).thenReturn(json.createObjectNode().put("id", OWNER));
        api = MockMvcBuilders.standaloneSetup(new CloudUserMeter(db, CAPABILITY, PRIMARY))
                .setControllerAdvice(new CloudErrors()).addFilters(new CloudIdentity(PRIMARY, WORKER, db, json)).build();
    }

    private ResultActions send(String service, String action, ObjectNode args) throws Exception {
        return api.perform(post("/v1/accounts/meter/" + action).header("X-Stardust-Business", service)
                .header("Authorization", "Bearer session").contentType("application/json")
                .content(json.writeValueAsBytes(args)));
    }

    @Test void settlementRequiresTheExactPythonDecisionAndReturnsTheDatabaseReceipt() throws Exception {
        ObjectNode args = json.createObjectNode().put("request_id", REQUEST).put("actual_micro_cny", 2500)
                .put("provider_request_id", "deepseek_fixture")
                .put("proof", "47c5eada7bdd1567641a3e50ffbe79672702a9db62be1712530a80088513fb39");
        ObjectNode expected = json.createObjectNode().put("p_request_id", REQUEST).put("p_actual_micro_cny", 2500L)
                .put("p_provider_request_id", "deepseek_fixture").put("p_server_secret", CAPABILITY);
        var receipt = json.createObjectNode().put("status", "settled").put("duplicate", true).put("balance_micro_cny", 0);
        when(db.rpc("session", "workbench_backend_settle_usage", expected)).thenReturn(receipt);
        send(PRIMARY, "settle", args).andExpect(status().isOk()).andExpect(content().json(receipt.toString()));
        send(PRIMARY, "settle", args.deepCopy().put("actual_micro_cny", 0)).andExpect(status().isForbidden());
        send(PRIMARY, "settle", args.deepCopy().put("provider_request_id", "other")).andExpect(status().isForbidden());
        send(PRIMARY, "settle", args.deepCopy().put("owner_id", OWNER)).andExpect(status().isUnprocessableEntity());
        verify(db, times(1)).rpc(any(), any(), any());
    }

    @Test void signedImageReservationUsesOnlyTheAttestedProject() throws Exception {
        String project = "b".repeat(32);
        ObjectNode args = json.createObjectNode().put("request_id", REQUEST).put("model", "gpt-image-2")
                .put("api_key_id", 17).put("reserved_micro_cny", 2_000_000).put("project_id", project)
                .put("proof", "107096fab2b4fbe06403c1c68ee1ac0626673a4e8ab87dc10e7b4ecda3dad1ee");
        ObjectNode expected = json.createObjectNode().put("p_request_id", REQUEST).put("p_api_key_id", 17L)
                .put("p_project_id", project).put("p_server_secret", CAPABILITY);
        var receipt = json.createObjectNode().put("status", "reserved").put("duplicate", false)
                .put("purchase_covered", true);
        when(db.rpc("session", "workbench_reserve_project_image", expected)).thenReturn(receipt);
        send(PRIMARY, "reserve", args).andExpect(status().isOk()).andExpect(content().json(receipt.toString()));
        send(PRIMARY, "reserve", args.deepCopy().put("project_id", "c".repeat(32))).andExpect(status().isForbidden());
        send(PRIMARY, "reserve", args.deepCopy().put("model", "deepseek-v4-flash")
                .put("reserved_micro_cny", 200_000)).andExpect(status().isForbidden());
        verify(db, times(1)).rpc(any(), any(), any());
    }

    @Test void settlementRequiresTheCompleteLegacyOrReviewReceipt() throws Exception {
        ObjectNode args = json.createObjectNode().put("request_id", REQUEST).put("actual_micro_cny", 2500)
                .put("provider_request_id", "deepseek_fixture")
                .put("proof", "47c5eada7bdd1567641a3e50ffbe79672702a9db62be1712530a80088513fb39");
        var settled = json.createObjectNode().put("status", "settled").put("balance_micro_cny", 17);
        var review = json.createObjectNode().put("status", "needs_review").put("duplicate", false)
                .put("reserved_micro_cny", 2000).put("actual_micro_cny", 2500);
        when(db.rpc(any(), eq("workbench_backend_settle_usage"), any()))
                .thenReturn(settled, settled.deepCopy().put("duplicate", true).put("balance_micro_cny", -1),
                        review.deepCopy().put("actual_micro_cny", 2501), review.deepCopy().put("reserved_micro_cny", 3000),
                        review.deepCopy().put("provider_request_id", "different"),
                        json.createArrayNode().add(review).add(review), json.createArrayNode().add(review));
        for (int i = 0; i < 6; i++)
            send(PRIMARY, "settle", args).andExpect(status().isServiceUnavailable());
        send(PRIMARY, "settle", args).andExpect(status().isOk()).andExpect(content().json(review.toString()));
    }

    @Test void workerCredentialCannotUseAnyUserCommandEvenWithTheOwnerSession() throws Exception {
        for (String op : new String[]{"consume-trial", "refund-trial", "reserve", "refund", "settle", "switch"}) {
            send(WORKER, op, json.createObjectNode()).andExpect(status().isForbidden());
        }
        verifyNoInteractions(db);
    }

    @Test void trialProofCannotAuthorizeAnotherOperationOrIdentity() throws Exception {
        var args = json.createObjectNode().put("operation_id", "c".repeat(32)).put("proof", "22b362fdd1078724444b63f2c9055446650f3b2cb3a443177e4620558d10d5e5");
        send(PRIMARY, "consume-trial", args).andExpect(status().isForbidden());
        when(db.user("session")).thenReturn(json.createObjectNode().put("id", "00000000-0000-0000-0000-000000000002"));
        send(PRIMARY, "refund-trial", args).andExpect(status().isForbidden());
        verify(db, never()).rpc(any(), any(), any());
    }
}
