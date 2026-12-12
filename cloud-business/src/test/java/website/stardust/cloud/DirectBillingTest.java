package website.stardust.cloud;

import com.fasterxml.jackson.databind.*;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.math.BigDecimal;
import java.nio.charset.StandardCharsets;
import java.util.HexFormat;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;
import org.springframework.mock.env.MockEnvironment;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;
import org.springframework.test.web.servlet.request.MockHttpServletRequestBuilder;

import static org.assertj.core.api.Assertions.*;
import static org.mockito.Mockito.*;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.*;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;

class DirectBillingTest {
    private static final String OWNER = DirectAccountTest.OWNER;
    private static final String CODE = "AGT1-12345678-12345678-12345678-12345678";
    private final ObjectMapper json = new ObjectMapper().enable(DeserializationFeature.USE_LONG_FOR_INTS);
    private final DirectBillingLedger ledger = mock(DirectBillingLedger.class);
    private final DirectBillingProvider provider = mock(DirectBillingProvider.class);
    private final CloudAccounts accounts = mock(CloudAccounts.class);
    private final DirectBillingReceipts receipts = mock(DirectBillingReceipts.class);
    private final SupabaseClient db = mock(SupabaseClient.class);
    private final MockEnvironment env = new MockEnvironment().withProperty("SUB2_PAYMENT_WEBHOOK_SECRET","test-secret");
    private final DirectBillingSettings settings = new DirectBillingSettings(env);
    private MockMvc mvc;

    @BeforeEach void setup() {
        mvc = MockMvcBuilders.standaloneSetup(new DirectBilling(json,accounts,ledger,settings,receipts,db,mock(DirectBillingBroker.class)),
                new DirectBillingRedemption(settings,ledger,provider,accounts,mock(DirectBillingBroker.class))).setControllerAdvice(new CloudErrors()).build();
    }
    private ObjectNode object(String text) throws Exception { return (ObjectNode)json.readTree(text); }

    @Test void signedPaymentDelegatesReplayToAtomicLedgerAndReportsItsOriginalReceipt() throws Exception {
        String input = "{\"amount_cny\":1.123456,\"workbench_user_id\":\""+OWNER+"\",\"event_id\":\"order-123\",\"status\":\"paid\"}";
        String sig = sign(input);
        mvc.perform(post("/api/pay/notify").header("X-Sub2-Payment-Signature",sig).content(input + " "))
                .andExpect(status().isUnauthorized());
        verifyNoInteractions(ledger);
        when(ledger.payment(any())).thenReturn(object("{\"credited_micro_cny\":1123456,\"balance_micro_cny\":2123456,\"duplicate\":false}"),
                object("{\"credited_micro_cny\":1123456,\"balance_micro_cny\":2123456,\"duplicate\":true}"));
        for (boolean duplicate : new boolean[]{false,true}) {
            mvc.perform(post("/api/pay/notify").header("X-Sub2-Payment-Signature","sha256=" + sig).content(input))
                    .andExpect(status().isOk()).andExpect(jsonPath("$.duplicate").value(duplicate))
                    .andExpect(jsonPath("$.credits_added").value(11.2346)).andExpect(jsonPath("$.balance").value(21.2346));
        }
        var args = ArgumentCaptor.forClass(ObjectNode.class);
        verify(ledger,times(2)).payment(args.capture());
        assertThat(args.getValue()).isEqualTo(object("{\"p_user_id\":\""+OWNER+"\",\"p_event_id\":\"order-123\",\"p_amount_micro_cny\":1123456}"));
        String fractional = input.replace("1.123456","1.12345600000000001");
        mvc.perform(post("/api/pay/notify").header("X-Sub2-Payment-Signature",sign(fractional)).content(fractional))
                .andExpect(status().isBadRequest());
        verifyNoMoreInteractions(ledger);
    }

    private String sign(String body) {
        return HexFormat.of().formatHex(DirectBilling.hmac("test-secret".getBytes(StandardCharsets.UTF_8),body.getBytes(StandardCharsets.UTF_8)));
    }

    private MockHttpServletRequestBuilder redeem(String code) throws Exception {
        return post("/api/pay/redeem").header("Authorization","Bearer jwt").requestAttr("stardust.verified.user",OWNER)
                .contentType("application/json").content(json.writeValueAsBytes(json.createObjectNode().put("code",code)));
    }

    private void enableRaw() {
        env.withProperty("WORKBENCH_CARD_REDEMPTION_APPROVED","true").withProperty("WOPALLY_REDEEM_API_VERIFIED","true")
            .withProperty("WOPALLY_SERVICE_ACCESS_TOKEN","test").withProperty("WOPALLY_CARD_REDEEM_PATH","/redeem")
            .withProperty("WOPALLY_CARD_REDEEM_HISTORY_PATH","/history").withProperty("WORKBENCH_BACKEND_SECRET","fixture")
            .withProperty("WOPALLY_CARD_SHOP_URL","https://shop.example.test")
            .withProperty("WOPALLY_ALLOWED_CARD_VALUES_CNY","12").withProperty("WORKBENCH_REDEEM_ENCRYPTION_KEY",DirectAccountTest.KEY);
    }
    private void enableVoucher() {
        enableRaw();
        env.withProperty("WORKBENCH_CARD_REDEMPTION_APPROVED","false").withProperty("WORKBENCH_VOUCHERS_APPROVED","true")
                .withProperty("WORKBENCH_VOUCHERS_PAUSED","false").withProperty("WORKBENCH_MODEL_BUNDLE_READY","true")
                .withProperty("WORKBENCH_MODEL_BUNDLE_PAUSED","false").withProperty("WOPALLY_MODEL_BASE_URL","https://station.example.test")
                .withProperty("WOPALLY_WORKBENCH_API_KEY","test").withProperty("WOPALLY_WORKBENCH_API_KEY_ID","123")
                .withProperty("WOPALLY_SERVICE_USER_ID","99");
    }

    @Test void defaultFlagsBlockWritesAndVoucherOnlyShopMatchesPublicConfig() throws Exception {
        mvc.perform(redeem(CODE)).andExpect(status().isServiceUnavailable());
        mvc.perform(redeem("CaseSensitive0001")).andExpect(status().isBadRequest());
        verifyNoInteractions(provider,ledger);
        enableVoucher();
        assertThat(settings.cardRedemptionEnabled()).isTrue();
        assertThat(settings.voucherRedemptionEnabled()).isTrue();
        assertThat(settings.providerCardEnabled()).isFalse();
        assertThat(settings.cardShopUrl()).isEmpty();
        env.setProperty("WORKBENCH_SHOW_SHOP_LINK","true");
        assertThat(settings.cardShopUrl()).isEqualTo("https://shop.example.test");
        env.setProperty("WORKBENCH_VOUCHERS_PAUSED","true");
        assertThat(settings.cardShopUrl()).isEmpty();
        assertThat(DirectBilling.voucherHash("订单："+CODE.toLowerCase())).isEqualTo(DirectBilling.voucherHash(CODE));
        assertThatThrownBy(() -> DirectBilling.voucherHash(CODE+" "+CODE)).hasMessageContaining("一张");
    }

    @Test void duplicateLooksUpOriginalCaseAndDoesNotSubmitOrCreditAnUnconfirmedReceipt() throws Exception {
        enableRaw();
        when(ledger.userRpc(eq("jwt"),eq("begin_card_redemption"),any())).thenReturn(object("{\"intent_id\":\"intent\",\"status\":\"pending\",\"duplicate\":true}"));
        when(ledger.userRpc(eq("jwt"),eq("get_intent"),any())).thenReturn(object("{\"status\":\"pending\",\"code_ciphertext\":\"000102030405060708090a0b0463a57e9680ac68e435fefdd4d9485db20f32840c1a00c5ab3ee6ac9a8332f42e\"}"));
        when(provider.login()).thenReturn("fixture");
        mvc.perform(redeem("casesensitive0001")).andExpect(status().isAccepted())
                .andExpect(jsonPath("$.reference").value("intent")).andExpect(jsonPath("$.pending").value(true));
        verify(provider).history("fixture","CaseSensitive0001");
        verify(provider,never()).redeem(any(),any());
        verify(ledger,never()).userRpc(any(),contains("complete"),any());
    }

    @Test void redeemedVoucherRequiresOwnerWithoutProviderSecretsOrAnotherCredit() throws Exception {
        enableVoucher();
        when(accounts.balance(any())).thenReturn(object("{\"credits\":12}"));
        when(ledger.userRpc(eq("jwt"),eq("lookup_paired_voucher"),any())).thenReturn(
                object("{\"status\":\"redeemed\",\"redeemed_by_me\":true}"),
                object("{\"status\":\"redeemed\",\"redeemed_by_me\":false}"),
                object("{\"status\":\"redeemed\",\"redeemed_by\":\""+OWNER+"\"}"),
                object("{\"status\":\"redeemed\",\"redeemed_by_me\":null}"));
        when(ledger.userRpc(eq("jwt"),eq("begin_card_redemption"),any())).thenReturn(object("{\"status\":\"credited\"}"));
        mvc.perform(redeem(CODE)).andExpect(status().isOk()).andExpect(jsonPath("$.credits_added").value(0));
        mvc.perform(redeem(CODE)).andExpect(status().isBadRequest());
        mvc.perform(redeem(CODE)).andExpect(status().isOk()).andExpect(jsonPath("$.duplicate").value(true));
        mvc.perform(redeem(CODE)).andExpect(status().isOk()).andExpect(jsonPath("$.duplicate").value(true));
        verify(provider,never()).login();
        verify(ledger,never()).userRpc(any(),eq("complete_paired_voucher"),any());
    }

    @Test void confirmedVoucherRequiresMatchingAccountAndFaceBeforeAtomicCompletion() throws Exception {
        enableVoucher();
        when(ledger.userRpc(eq("jwt"),eq("lookup_paired_voucher"),any())).thenReturn(object(
                "{\"status\":\"active\",\"face_value_micro_cny\":12000000,\"provider_code_ciphertext\":\"000102030405060708090a0b0463a57e9680ac68e435fefdd4d9485db20f32840c1a00c5ab3ee6ac9a8332f42e\"}"));
        when(ledger.userRpc(eq("jwt"),eq("begin_card_redemption"),any())).thenReturn(json.createObjectNode(),
                object("{\"intent_id\":\"intent\",\"status\":\"pending\",\"duplicate\":false}"));
        when(provider.login()).thenReturn("fixture");
        when(provider.redeem("fixture","CaseSensitive0001")).thenReturn(new DirectBillingProvider.Redemption(BigDecimal.valueOf(12),"100"));
        mvc.perform(redeem(CODE)).andExpect(status().isConflict());
        verify(ledger).userRpc(eq("jwt"),eq("set_card_redemption_status"),argThat(args -> args.path("p_status").asText().equals("needs_review")));
        verify(ledger,never()).userRpc(any(),contains("complete"),any());
    }

    @Test void newClaimConfirmsReceiptAndRecordsOnlyCiphertext() throws Exception {
        enableRaw();
        when(provider.login()).thenReturn("fixture");
        when(ledger.userRpc(eq("jwt"),eq("begin_card_redemption"),any())).thenReturn(json.createObjectNode(),
                object("{\"intent_id\":\"mine\",\"status\":\"pending\",\"duplicate\":false}"));
        when(provider.redeem("fixture","CaseSensitive0001")).thenReturn(new DirectBillingProvider.Redemption(BigDecimal.valueOf(12),"99"));
        when(ledger.userRpc(eq("jwt"),eq("complete_card_redemption"),any())).thenReturn(object(
                "{\"status\":\"credited\",\"balance_micro_cny\":12100000,\"duplicate\":false}"));
        mvc.perform(redeem("CaseSensitive0001")).andExpect(status().isOk())
                .andExpect(jsonPath("$.credits_added").value(120)).andExpect(jsonPath("$.balance").value(121));
        var args = ArgumentCaptor.forClass(ObjectNode.class);
        verify(ledger,times(2)).userRpc(eq("jwt"),eq("begin_card_redemption"),args.capture());
        assertThat(args.getValue().path("p_user_id").asText()).isEqualTo(OWNER);
        assertThat(args.getValue().path("p_code_ciphertext").asText()).startsWith("\\x").doesNotContain("CaseSensitive");
        verify(ledger).userRpc("jwt","complete_card_redemption",object("{\"p_intent_id\":\"mine\",\"p_face_value_micro_cny\":12000000,\"p_provider_user_id\":99}"));
    }
}
