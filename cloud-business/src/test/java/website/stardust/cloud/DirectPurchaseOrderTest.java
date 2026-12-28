package website.stardust.cloud;

import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.UUID;
import org.junit.jupiter.api.Test;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.mockito.Mockito.*;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.*;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;
import static website.stardust.cloud.DirectProjectStore.obj;

class DirectPurchaseOrderTest {
    private static final String CAPABILITY = "a".repeat(64);
    private static final UUID ORDER = UUID.fromString("00000000-0000-0000-0000-000000000001");
    private static final UUID REFUND = UUID.fromString("00000000-0000-0000-0000-000000000002");
    private final SupabaseClient db = mock(SupabaseClient.class);
    private final DirectPurchaseEntitlements service = new DirectPurchaseEntitlements(db, CAPABILITY);

    private void result(String bearer, String action, ObjectNode input, String status) {
        var payload = obj().put("p_secret", CAPABILITY).put("p_action", action).set("p_args", input);
        when(db.rpc(bearer, "workbench_purchase_order_backend", payload)).thenReturn(obj().put("status", status));
    }

    @Test void providerAdapterUsesVerifiedReceiptRatherThanBuyerSuppliedFields() {
        when(db.publicKey()).thenReturn("site-key");
        result("buyer-session", "create", obj().put("request_key", "sample").put("product", "five_projects")
                .putNull("project_id"), "pending_payment");
        var receipt = obj().put("order_id", ORDER.toString()).put("payment_id", "payment").put("amount_fen", 3990);
        result("site-key", "confirm_payment", receipt, "paid");
        result("site-key", "request_refund", obj().put("order_id", ORDER.toString()), "refund_pending");
        result("site-key", "confirm_refund", receipt.deepCopy().put("refund_request_id", REFUND.toString())
                .put("refund_id", "refund"), "refunded");

        assertEquals("pending_payment",
                service.openOrder("Bearer buyer-session", "sample", "five_projects", null).path("status").asText());
        assertEquals("paid",
                service.confirmVerifiedPayment(ORDER, "payment", 3990).path("status").asText());
        assertEquals("refund_pending", service.requestRefund(ORDER).path("status").asText());
        assertEquals("refunded",
                service.confirmVerifiedRefund(ORDER, REFUND, "payment", "refund", 3990).path("status").asText());
    }

    @Test void publicControllerOnlyReadsOrderStatus() throws Exception {
        var mvc = MockMvcBuilders.standaloneSetup(service).build();
        var row = obj().put("id", ORDER.toString()).put("status", "pending_payment");
        when(db.rpc("buyer-session", "workbench_purchase_order", obj().put("p_id", ORDER.toString()))).thenReturn(row);
        when(db.rpc("buyer-session", "workbench_purchase_orders", obj())).thenReturn(DirectProjectStore.arr().add(row));
        mvc.perform(get("/api/purchases/orders").header("Authorization", "Bearer buyer-session"))
                .andExpect(status().isOk()).andExpect(jsonPath("$[0].status").value("pending_payment"));
        mvc.perform(get("/api/purchases/orders/{id}", ORDER).header("Authorization", "Bearer buyer-session"))
                .andExpect(status().isOk()).andExpect(jsonPath("$.id").value(ORDER.toString()));
        mvc.perform(post("/api/purchases/orders").header("Authorization", "Bearer buyer-session"))
                .andExpect(status().isMethodNotAllowed());
    }

    @Test void singleProjectCardUsesTheBuyersSessionAndProject() throws Exception {
        var mvc = MockMvcBuilders.standaloneSetup(service).setControllerAdvice(new CloudErrors()).build();
        var card = "SDP-" + "a".repeat(32);
        when(db.rpc("buyer-session", "workbench_redeem_single_project_card",
                obj().put("p_code", card).put("p_project_id", "test-project")))
                .thenReturn(obj().put("project_id", "test-project").put("duplicate", false));
        var route = "/api/projects/test-project/redeem-single-project-card";
        mvc.perform(post(route).header("Authorization", "Bearer buyer-session").contentType("application/json")
                        .content(obj().put("code", "invalid").toString()))
                .andExpect(status().isBadRequest());
        verifyNoInteractions(db);
        mvc.perform(post(route).header("Authorization", "Bearer buyer-session").contentType("application/json")
                        .content(obj().put("code", " " + card + " ").toString()))
                .andExpect(status().isOk()).andExpect(jsonPath("$.project_id").value("test-project"))
                .andExpect(jsonPath("$.duplicate").value(false)).andExpect(jsonPath("$.code").doesNotExist());
    }

    @Test void accountCardUsesTheBuyersSessionWithoutAcceptingClientProductOrAccount() throws Exception {
        var mvc = MockMvcBuilders.standaloneSetup(service).setControllerAdvice(new CloudErrors()).build();
        String card = "SDF-" + "9".repeat(32);
        when(db.rpc("buyer-session", "workbench_redeem_account_purchase_card", obj().put("p_code", card)))
                .thenReturn(obj().put("product", "five_projects").put("duplicate", false));
        var route = "/api/purchases/redeem-account-card";
        mvc.perform(post(route).header("Authorization", "Bearer buyer-session").contentType("application/json")
                        .content(obj().put("code", "SDP-" + "a".repeat(32)).toString()))
                .andExpect(status().isBadRequest());
        verifyNoInteractions(db);
        mvc.perform(post(route).header("Authorization", "Bearer buyer-session").contentType("application/json")
                        .content(obj().put("code", card).put("product", "shared_lifetime")
                                .put("buyerId", "other-user").put("price_fen", 1).toString()))
                .andExpect(status().isOk()).andExpect(jsonPath("$.product").value("five_projects"))
                .andExpect(jsonPath("$.duplicate").value(false)).andExpect(jsonPath("$.code").doesNotExist());
        verify(db).rpc("buyer-session", "workbench_redeem_account_purchase_card", obj().put("p_code", card));
    }
}
