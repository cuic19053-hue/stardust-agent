package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import java.util.concurrent.atomic.AtomicReference;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import static org.hamcrest.Matchers.matchesPattern;
import static org.hamcrest.Matchers.nullValue;
import static org.mockito.ArgumentMatchers.*;
import static org.mockito.Mockito.*;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;

class DirectStorefrontDeliveryTest {
    private static final String PAID = "a".repeat(64);
    private static final String DELIVERY = "b".repeat(64);
    private static final String API = "/api/pay/zhuankuai/";
    private static final String ORDER = "ORDER_1";
    private final SupabaseClient db = mock(SupabaseClient.class);
    private MockMvc http;

    @BeforeEach void setup() {
        http = MockMvcBuilders.standaloneSetup(new DirectStorefrontDelivery(
                db, "c".repeat(64), PAID, DELIVERY, "d".repeat(64))).build();
    }

    @Test void publicTestsDoNotWriteAndEachEndpointRequiresItsOwnToken() throws Exception {
        String payload = """
            {"id":"evt_1","type":"order.paid","data":{"test":true}}
            """;
        http.perform(post(API + "paid").contentType(MediaType.APPLICATION_JSON).content(payload)
                .header("Authorization", "Bearer " + DELIVERY).header("X-ZK-Event-Id", "evt_1"))
                .andExpect(status().isUnauthorized());
        http.perform(post(API + "paid").contentType(MediaType.APPLICATION_JSON).content(payload)
                .header("Authorization", "Bearer " + PAID).header("X-ZK-Event-Id", "evt_1"))
                .andExpect(status().isOk()).andExpect(jsonPath("$.test").value(true));
        http.perform(post(API + "delivery").contentType(MediaType.APPLICATION_JSON)
                .content("{\"mode\":\"test\",\"test_id\":\"test_1\"}")
                .header("Authorization", "Bearer " + DELIVERY))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.title").isNotEmpty())
                .andExpect(jsonPath("$.content").value("交付测试成功。本次未生成兑换码。"))
                .andExpect(jsonPath("$.format").value("markdown"))
                .andExpect(jsonPath("$.error").value(nullValue()));
        verifyNoInteractions(db);
    }

    @Test void deliveryRequiresIdempotencyAndWithholdsCodesUntilPaymentIsVerified() throws Exception {
        when(db.publicKey()).thenReturn("public");
        when(db.rpc(eq("public"), eq("workbench_storefront_backend"), any()))
                .thenReturn(DirectProjectStore.obj().put("status", "awaiting_payment"));
        String payload = """
            {"mode":"delivery","order_no":"ORDER_1","product_key":"u5gPOyZQ","plan_key":"plan_1"}
            """;
        http.perform(post(API + "delivery").contentType(MediaType.APPLICATION_JSON).content(payload)
                .header("Authorization", "Bearer " + DELIVERY).header("Idempotency-Key", "wrong"))
                .andExpect(status().isBadRequest());
        http.perform(post(API + "delivery").contentType(MediaType.APPLICATION_JSON).content(payload)
                .header("Authorization", "Bearer " + DELIVERY).header("Idempotency-Key", ORDER))
                .andExpect(status().isServiceUnavailable())
                .andExpect(jsonPath("$.content").value(nullValue()))
                .andExpect(jsonPath("$.format").value("markdown"))
                .andExpect(jsonPath("$.error").isNotEmpty());
        verify(db).rpc(eq("public"), eq("workbench_storefront_backend"), any());
    }

    @Test void paidOrderReturnsMarkdownAndRetriesReturnTheSameCode() throws Exception {
        AtomicReference<String> storedCode = new AtomicReference<>();
        when(db.publicKey()).thenReturn("public");
        when(db.rpc(eq("public"), eq("workbench_storefront_backend"), any())).thenAnswer(call -> {
            JsonNode args = call.getArgument(2);
            String encrypted = args.path("p_args").path("encrypted_code").asText();
            storedCode.compareAndSet(null, encrypted);
            return DirectProjectStore.obj().put("status", "issued").put("encrypted_code", storedCode.get());
        });
        String payload = """
            {"mode":"delivery","order_no":"ORDER_1","product_key":"u5gPOyZQ","plan_key":"plan_1"}
            """;
        var request = post(API + "delivery").contentType(MediaType.APPLICATION_JSON).content(payload)
                .header("Authorization", "Bearer " + DELIVERY).header("Idempotency-Key", ORDER);
        String response = http.perform(request)
                .andExpect(status().isOk())
                .andExpect(header().string("Cache-Control", "no-store"))
                .andExpect(jsonPath("$.title").isNotEmpty())
                .andExpect(jsonPath("$.content").value(matchesPattern(
                        "兑换码：SDP-[0-9a-f]{32}\\R\\R\\[回工作台兑换\\]\\(https://agent\\.stardust\\.website/\\?purchase=redeem\\)")))
                .andExpect(jsonPath("$.format").value("markdown"))
                .andExpect(jsonPath("$.error").value(nullValue()))
                .andReturn().getResponse().getContentAsString();
        http.perform(request).andExpect(status().isOk()).andExpect(content().json(response));
    }

    @Test void rejectsWrongPriceWithoutRecordingPayment() throws Exception {
        String payload = """
            {"id":"evt_1","type":"order.paid","data":{"order_no":"ORDER_1","amount":"9.89","currency":"CNY",
             "product":{"url_key":"u5gPOyZQ"},"plan":{"code":"plan_1"},"payment":{"transaction_id":"receipt_1"}}}
            """;
        http.perform(post(API + "paid").contentType(MediaType.APPLICATION_JSON).content(payload)
                .header("Authorization", "Bearer " + PAID).header("X-ZK-Event-Id", "evt_1"))
                .andExpect(status().isBadRequest());
        verifyNoInteractions(db);
    }
}
