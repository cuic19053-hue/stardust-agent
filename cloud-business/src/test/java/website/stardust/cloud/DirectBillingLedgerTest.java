package website.stardust.cloud;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.sun.net.httpserver.HttpServer;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.atomic.AtomicReference;
import org.junit.jupiter.api.Test;
import org.springframework.mock.env.MockEnvironment;
import static org.assertj.core.api.Assertions.*;

class DirectBillingLedgerTest {
    @Test void cardCapabilityStaysWithUserJwtAndPaymentRoleOnlyReachesPaymentRpc() throws Exception {
        var json = new ObjectMapper();
        var path = new AtomicReference<String>();
        var auth = new AtomicReference<String>();
        var key = new AtomicReference<String>();
        var body = new AtomicReference<String>();
        var fixture = HttpServer.create(new InetSocketAddress("127.0.0.1",0),0);
        fixture.createContext("/", exchange -> {
            try (exchange) {
                path.set(exchange.getRequestURI().getPath());
                auth.set(exchange.getRequestHeaders().getFirst("Authorization"));
                key.set(exchange.getRequestHeaders().getFirst("apikey"));
                body.set(new String(exchange.getRequestBody().readAllBytes(),StandardCharsets.UTF_8));
                byte[] reply = "{}".getBytes(StandardCharsets.UTF_8);
                exchange.sendResponseHeaders(200,reply.length);
                exchange.getResponseBody().write(reply);
            }
        });
        fixture.start();
        try {
            String origin = "http://127.0.0.1:" + fixture.getAddress().getPort();
            var env = new MockEnvironment().withProperty("SUPABASE_URL",origin)
                    .withProperty("SUPABASE_SERVICE_ROLE_KEY","fixture-role").withProperty("WORKBENCH_BACKEND_SECRET","fixture-capability");
            var ledger = new DirectBillingLedger(new SupabaseClient(json,origin,"fixture-public"),env,json);
            var claim = json.createObjectNode().put("p_user_id",DirectAccountTest.OWNER).put("p_code_hash","fixture-digest");
            ledger.userRpc("fixture-jwt","begin_card_redemption",claim);
            assertThat(path.get()).isEqualTo("/rest/v1/rpc/workbench_backend_begin_card_redemption");
            assertThat(auth.get()).isEqualTo("Bearer fixture-jwt");
            assertThat(key.get()).isEqualTo("fixture-public");
            assertThat(json.readTree(body.get()).path("p_server_secret").asText()).isEqualTo("fixture-capability");
            assertThat(claim.has("p_server_secret")).isFalse();
            ledger.payment(json.createObjectNode().put("p_event_id","fixture-payment").put("p_amount_micro_cny",100L)
                    .put("p_user_id",DirectAccountTest.OWNER));
            assertThat(path.get()).isEqualTo("/rest/v1/rpc/workbench_grant_payment_credits");
            assertThat(auth.get()).isEqualTo("Bearer fixture-role");
            assertThat(key.get()).isEqualTo("fixture-role");
            assertThat(body.get()).doesNotContain("fixture-role","fixture-capability");
        } finally { fixture.stop(0); }
    }
}
