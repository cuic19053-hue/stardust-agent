package website.stardust.cloud;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.sun.net.httpserver.HttpServer;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.atomic.AtomicReference;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.http.ResponseEntity;
import org.springframework.mock.env.MockEnvironment;
import org.springframework.test.util.ReflectionTestUtils;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.Mockito.*;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.*;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;

class DirectBillingBrokerTest {
    record Call(DirectBillingBroker.Operation operation, Map<String,String> headers, Map<String,String> query, byte[] body) {}
    final ObjectMapper json = new ObjectMapper();
    final List<Call> calls = new ArrayList<>();
    final DirectBillingSettings settings = new DirectBillingSettings(new MockEnvironment());
    final DirectBillingLedger ledger = mock(DirectBillingLedger.class);
    final DirectBillingProvider provider = mock(DirectBillingProvider.class);
    MockMvc mvc;

    @BeforeEach void setup() {
        var engine = mock(DirectEngine.class);
        when(engine.brokerEnabled()).thenReturn(true);
        when(engine.exchange(any(),anyMap(),anyMap(),nullable(byte[].class))).thenAnswer(invocation -> {
            DirectBillingBroker.Operation op = invocation.getArgument(0);
            calls.add(new Call(op, invocation.getArgument(1), invocation.getArgument(2), invocation.getArgument(3)));
            return ResponseEntity.status(op == DirectBillingBroker.Operation.REDEEM ? 202 : 200)
                    .header("X-Private-Engine-Only", "fixture").body(json.createObjectNode().put("reference","fixture"));
        });
        var broker = new DirectBillingBroker(engine);
        var db = mock(SupabaseClient.class);
        var accounts = mock(CloudAccounts.class);
        var receipts = mock(DirectBillingReceipts.class);
        mvc = MockMvcBuilders.standaloneSetup(new DirectBilling(json,accounts,ledger,settings,receipts,db,broker),
                new DirectBillingRedemption(settings,ledger,provider,accounts,broker),
                new DirectBillingAdmin(settings,provider,receipts,db,mock(DirectBillingUsage.class),broker))
                .setControllerAdvice(new CloudErrors()).build();
    }

    @Test void redemptionForwardsOnlyTheVerifiedUserAndCodeAndPreservesPending() throws Exception {
        mvc.perform(post("/api/pay/redeem").header("Authorization","Bearer fixture").header("X-Admin-Token","foreign")
                .header("X-Stardust-Engine","foreign").contentType("application/json")
                .requestAttr("stardust.verified.user","owner")
                .content("{\"code\":\"CaseSensitive123\"}"))
                .andExpect(status().isAccepted()).andExpect(jsonPath("$.reference").value("fixture"))
                .andExpect(header().doesNotExist("X-Private-Engine-Only"));
        var call = calls.get(0);
        assertEquals("/internal/direct/business/billing-redeem",call.operation.path);
        assertEquals(Map.of("Authorization","Bearer fixture"),call.headers);
        assertEquals(json.createObjectNode().put("code","CaseSensitive123"),json.readTree(call.body));
        verifyNoInteractions(ledger, provider);
    }

    @Test void ordinaryJwtCannotAuthorizeAdminOperations() throws Exception {
        for (var request : List.of(get("/api/admin/provider-health"),
                post("/api/admin/provider-usage").contentType("application/json").content("{\"request_id\":\""+"0".repeat(32)+"\"}"),
                post("/api/admin/reconcile-usage"), post("/api/admin/configure-reconcile-scheduler"),
                get("/api/admin/usage-details"), get("/api/admin/profit-summary"))) {
            mvc.perform(request.header("Authorization","Bearer fixture").requestAttr("stardust.verified.user","owner"))
                    .andExpect(status().isForbidden());
        }
        assertTrue(calls.isEmpty());
    }

    @Test void operatorAndCronHeadersAreOperationScoped() throws Exception {
        mvc.perform(post("/api/admin/reconcile-usage").header("X-Billing-Scheduler-Timestamp","1800000000")
                .header("X-Billing-Scheduler-Signature","fixture-signature").header("X-Admin-Token","foreign")
                .header("Authorization","Bearer browser")).andExpect(status().isOk());
        assertEquals(Map.of("X-Billing-Scheduler-Timestamp","1800000000","X-Billing-Scheduler-Signature","fixture-signature"),
                calls.get(0).headers);
        mvc.perform(get("/api/admin/usage-details").param("limit","100000").param("offset","-5")
                .param("project_id","sample")
                .requestAttr("stardust.verified.user","owner").header("Authorization","Bearer fixture")
                .header("X-Admin-Token","dashboard").header("X-Billing-Probe-Token","foreign")).andExpect(status().isOk());
        assertEquals(Map.of("limit","200","offset","0","project_id","sample"),calls.get(1).query);
        assertEquals(Map.of("Authorization","Bearer fixture","X-Admin-Token","dashboard"),calls.get(1).headers);
    }

    @Test void callerCannotChooseAnRpcOrDestination() throws Exception {
        mvc.perform(post("/api/pay/redeem").header("Authorization","Bearer fixture")
                .requestAttr("stardust.verified.user","owner").contentType("application/json")
                .content("{\"code\":\"CaseSensitive123\",\"rpc\":\"foreign\"}")).andExpect(status().isUnprocessableEntity());
        mvc.perform(get("/api/admin/usage-details").param("url","https://elsewhere.invalid")
                .requestAttr("stardust.verified.user","owner").header("Authorization","Bearer fixture")
                .header("X-Admin-Token","dashboard")).andExpect(status().isUnprocessableEntity());
        assertTrue(calls.isEmpty());
    }

    @Test void paymentDelegatesExactBytesAndOriginalSignature() throws Exception {
        byte[] bytes = "{ \"status\": \"paid\" }\n".getBytes(StandardCharsets.UTF_8);
        mvc.perform(post("/api/pay/notify").contentType("application/json").content(bytes))
                .andExpect(status().isUnauthorized());
        mvc.perform(post("/api/pay/notify").contentType("application/json").content(bytes)
                .header("X-Sub2-Payment-Signature","fixture-signature").header("Authorization","Bearer foreign"))
                .andExpect(status().isOk());
        assertEquals(Map.of("X-Sub2-Payment-Signature","fixture-signature"),calls.get(0).headers);
        assertArrayEquals(bytes,calls.get(0).body);
        verifyNoInteractions(ledger);
    }

    @Test void namedTransportPreservesPendingOnTheFixedPrivatePath() throws Exception {
        var listener = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        var observed = new AtomicReference<Map<String,String>>();
        listener.createContext("/internal/direct/business/billing-redeem", exchange -> {
            var headers = exchange.getRequestHeaders();
            observed.set(Map.of("method",exchange.getRequestMethod(),"user",headers.getFirst("Authorization"),
                    "service",headers.getFirst("X-Stardust-Engine"),"foreign",String.valueOf(headers.getFirst("X-Admin-Token")),
                    "body",new String(exchange.getRequestBody().readAllBytes(),StandardCharsets.UTF_8)));
            byte[] result = "{\"reference\":\"old-intent\"}".getBytes(StandardCharsets.UTF_8);
            exchange.sendResponseHeaders(202,result.length);
            try (var out = exchange.getResponseBody()) { out.write(result); }
        });
        listener.start();
        try {
            var engine = new DirectEngine("http://127.0.0.1:" + listener.getAddress().getPort(),"fixture-service",json,"");
            ReflectionTestUtils.setField(engine,"credentialBroker",true);
            var endpoint = new DirectBillingRedemption(settings, ledger, provider, mock(CloudAccounts.class),
                    new DirectBillingBroker(engine));
            String body = "{\"code\":\"CaseSensitive123\"}";
            MockMvcBuilders.standaloneSetup(endpoint).build().perform(post("/api/pay/redeem")
                    .requestAttr("stardust.verified.user","owner").header("Authorization","Bearer fixture")
                    .header("X-Admin-Token","foreign").contentType("application/json").content(body))
                    .andExpect(status().isAccepted()).andExpect(jsonPath("$.reference").value("old-intent"));
            assertEquals(Map.of("method","POST","user","Bearer fixture","service","fixture-service","foreign","null",
                    "body",body),observed.get());
        } finally { listener.stop(0); }
    }

    @Test void publicFlagsAreProjectedWithoutLeakingSealedMetadata() {
        ObjectNode view = json.createObjectNode();
        settings.publicRedemptionSettings(view,json.createObjectNode().put("card_redemption_enabled",true)
                .put("voucher_redemption_enabled",true).put("card_shop_url","https://shop.example.test")
                .put("private","secret"));
        assertTrue(view.path("card_redemption_enabled").booleanValue());
        assertTrue(view.path("voucher_redemption_enabled").booleanValue());
        assertEquals("https://shop.example.test",view.path("card_shop_url").asText());
        assertFalse(view.has("private"));
        settings.publicRedemptionSettings(view,json.createObjectNode());
        assertFalse(view.path("card_redemption_enabled").booleanValue());
        assertEquals("",view.path("card_shop_url").asText());
    }
}
