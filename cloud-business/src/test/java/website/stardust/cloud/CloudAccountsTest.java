package website.stardust.cloud;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.sun.net.httpserver.Headers;
import com.sun.net.httpserver.HttpServer;
import java.net.InetSocketAddress;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentLinkedQueue;
import java.util.concurrent.CopyOnWriteArrayList;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.ResultActions;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import static org.assertj.core.api.Assertions.assertThat;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;

class CloudAccountsTest {
    private static final String SERVICE = "fixture-service-credential-32-characters";
    private static final String OWNER = "11111111-0000-4000-8000-000000000001";
    private static final String EXCHANGE = "/v1/auth/exchange";
    private static final String BALANCE = "/v1/accounts/balance";

    record Reply(int status, String content, Map<String, String> headers) {}
    record Request(String method, URI uri, Headers headers, String body) {}

    private final ObjectMapper json = new ObjectMapper();
    private final ConcurrentLinkedQueue<Reply> replies = new ConcurrentLinkedQueue<>();
    private final List<Request> received = new CopyOnWriteArrayList<>();
    private HttpServer upstream;
    private MockMvc mvc;

    @BeforeEach
    void setUp() throws Exception {
        upstream = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        upstream.createContext("/", ex -> {
            try (ex) {
                received.add(new Request(ex.getRequestMethod(), ex.getRequestURI(), ex.getRequestHeaders(),
                        new String(ex.getRequestBody().readAllBytes(), StandardCharsets.UTF_8)));
                Reply reply = replies.poll();
                if (reply == null) reply = new Reply(500, "Unexpected fixture request", Map.of());
                reply.headers().forEach((k, v) -> ex.getResponseHeaders().set(k, v));
                byte[] bytes = reply.content().getBytes(StandardCharsets.UTF_8);
                ex.sendResponseHeaders(reply.status(), bytes.length == 0 ? -1 : bytes.length);
                ex.getResponseBody().write(bytes);
            }
        });
        upstream.start();
        String origin = "http://127.0.0.1:" + upstream.getAddress().getPort();
        var supabase = new SupabaseClient(json, origin, "fixture-public");
        mvc = MockMvcBuilders.standaloneSetup(new CloudAccounts(supabase), new CloudAccountsAuth(json, supabase, origin))
                .addFilters(new CloudIdentity(SERVICE, "worker-only-local-test-credential-0123456789", supabase, json)).setControllerAdvice(new CloudErrors()).build();
    }

    @AfterEach
    void stop() {
        upstream.stop(0);
    }

    private ResultActions call(String path, Object input, String bearer) throws Exception {
        var request = post(path).header("X-Stardust-Business", SERVICE)
                .header("X-Forwarded-For", "untrusted").header("Cookie", "unused=test")
                .contentType("application/json").content(json.writeValueAsBytes(input));
        if (bearer != null) request.header("Authorization", "Bearer " + bearer);
        return mvc.perform(request);
    }

    private ResultActions auth(String method, String path, Map<String,String> query, Object body, String token)
            throws Exception {
        return call(EXCHANGE, Map.of("method", method, "path", path, "query", query, "body", body), token);
    }

    private void success(String body) {
        replies.add(new Reply(200, body, Map.of()));
    }

    @ParameterizedTest
    @CsvSource({"POST,signup", "PUT,user"})
    void rejectsShortNewPasswordsBeforeForwarding(String method, String path) throws Exception {
        auth(method, path, Map.of(), Map.of("password", "1234567"), null)
                .andExpect(status().isUnprocessableEntity());
        assertThat(received).isEmpty();
    }

    @Test
    void signupRetainsCaptchaEmailCallbackAndRegistrationWithOneProviderCall() throws Exception {
        success("{\"id\":\"fixture\",\"created_at\":\"2026-10-19T00:00:00Z\"}");
        var body = Map.of("email", "qa@example.test", "password", "fixture-pw", "gotrue_meta_security",
                Map.of("captcha_token", "fixture-challenge"));
        String callback = "https://workbench.example.test/?flow_id=fixture&x=1";
        auth("POST", "signup", Map.of("redirect_to", callback), body, null)
                .andExpect(status().isOk()).andExpect(jsonPath("$.status").value(200))
                .andExpect(jsonPath("$.payload.created_at").value("2026-10-19T00:00:00Z"));
        assertThat(received).hasSize(1);
        var req = received.get(0);
        assertThat(req.uri().getPath()).isEqualTo("/auth/v1/signup");
        assertThat(req.uri().getRawQuery()).isEqualTo("redirect_to=https%3A%2F%2Fworkbench.example.test%2F%3Fflow_id%3Dfixture%26x%3D1");
        assertThat(req.headers().getFirst("apikey")).isEqualTo("fixture-public");
        assertThat(req.headers().getFirst("Authorization")).isNull();
        for (String name : List.of("X-Stardust-Business", "X-Forwarded-For", "Cookie")) {
            assertThat(req.headers().getFirst(name)).isNull();
        }
        assertThat(json.readTree(req.body())).isEqualTo(json.valueToTree(body));
    }

    @Test
    void successfulRefreshPreservesBothRotatedTokens() throws Exception {
        var session = Map.of("access_token", "fixture-new-access", "refresh_token", "fixture-new-refresh",
                "expires_in", 3600, "user", Map.of("id", OWNER));
        success(json.writeValueAsString(session));
        var reply = auth("POST", "token", Map.of("grant_type", "refresh_token"),
                Map.of("refresh_token", "fixture-old-refresh"), null).andExpect(status().isOk())
                .andReturn().getResponse();
        assertThat(json.readTree(reply.getContentAsByteArray()).path("payload")).isEqualTo(json.valueToTree(session));
        assertThat(received).hasSize(1);
    }

    @Test
    void providerHtmlThrottleKeepsStatusAndDateWithoutLeakingHtml() throws Exception {
        String retryDate = "Wed, 21 Oct 2026 07:28:00 GMT";
        replies.add(new Reply(429, "<h1>fixture-private</h1>", Map.of("Retry-After", retryDate)));
        auth("POST", "token", Map.of("grant_type", "password"), Map.of(), null)
                .andExpect(status().isOk()).andExpect(jsonPath("$.status").value(429))
                .andExpect(jsonPath("$.retry_after").value(retryDate))
                .andExpect(jsonPath("$.payload.msg").value("认证服务请求失败，请稍后重试。"));
    }

    @Test
    void refreshReturnsProviderThrottleWithOnlySdkErrorFields() throws Exception {
        replies.add(new Reply(429, "{\"error_code\":\"over_request_rate_limit\",\"msg\":\"Rate limit exceeded\","
                + "\"refresh_token\":\"fixture-private\"}", Map.of("Retry-After", "30", "Set-Cookie", "internal=fixture")));
        auth("POST", "token", Map.of("grant_type", "refresh_token"), Map.of("refresh_token", "fixture-refresh"), "fixture-jwt")
                .andExpect(status().isOk()).andExpect(jsonPath("$.status").value(429))
                .andExpect(jsonPath("$.payload.msg").value("Rate limit exceeded"))
                .andExpect(jsonPath("$.payload.error_code").value("over_request_rate_limit"))
                .andExpect(jsonPath("$.payload.refresh_token").doesNotExist())
                .andExpect(jsonPath("$.retry_after").value("30"))
                .andExpect(header().doesNotExist("Set-Cookie"));
        var req = received.get(0);
        assertThat(req.uri().toString()).isEqualTo("/auth/v1/token?grant_type=refresh_token");
        assertThat(req.headers().getFirst("Authorization")).isEqualTo("Bearer fixture-jwt");
        assertThat(json.readTree(req.body()).path("refresh_token").asText()).isEqualTo("fixture-refresh");
    }

    @ParameterizedTest
    @CsvSource({"GET,user", "PUT,user", "POST,verify", "POST,resend", "POST,recover", "POST,logout",
            "GET,settings", "GET,.well-known/jwks.json"})
    void sdkUsesOnlyFixedMethodAndPath(String method, String path) throws Exception {
        boolean logout = path.equals("logout");
        replies.add(new Reply(logout ? 204 : 200, logout ? "" : "{}", Map.of()));
        auth(method, path, logout ? Map.of("scope", "local") : Map.of(),
                method.equals("GET") || logout ? json.nullNode() : Map.of(), "fixture-jwt").andExpect(status().isOk())
                .andExpect(jsonPath("$.status").value(logout ? 204 : 200));
        assertThat(received).hasSize(1);
        assertThat(received.get(0).method()).isEqualTo(method);
        assertThat(received.get(0).uri().toString()).isEqualTo("/auth/v1/" + path + (logout ? "?scope=local" : ""));
    }

    @Test
    void refusesRedirectsEvenWhenProviderRequestsReplayOfPassword() throws Exception {
        replies.add(new Reply(307, "", Map.of("Location", "/redirect-target")));
        auth("POST", "token", Map.of("grant_type", "password"), Map.of("password", "fixture"), null)
                .andExpect(status().isServiceUnavailable()).andExpect(header().doesNotExist("Location"));
        assertThat(received).hasSize(1);
    }

    @Test
    void rejectsUnknownPathsVerbsQueriesAndOversizedBodiesBeforeSending() throws Exception {
        for (String path : List.of("admin/users", "../rest/v1", "https://example.test", "signup?x=1")) {
            auth("POST", path, Map.of(), Map.of(), null).andExpect(status().isNotFound());
        }
        auth("DELETE", "user", Map.of(), Map.of(), "fixture").andExpect(status().isNotFound());
        auth("POST", "token", Map.of("grant_type", "service_role"), Map.of(), null).andExpect(status().isBadRequest());
        auth("POST", "logout", Map.of("scope", "other&unexpected=y"), Map.of(), null).andExpect(status().isBadRequest());
        auth("POST", "signup", Map.of("redirect_to", "file:///tmp"), Map.of(), null).andExpect(status().isBadRequest());
        auth("POST", "signup", Map.of(), Map.of("password", "x".repeat(16384)), null)
                .andExpect(status().isPayloadTooLarge());
        assertThat(received).isEmpty();
    }

    @Test
    void requiresServiceTokenAndVerifiedWalletOwner() throws Exception {
        for (String path : List.of(EXCHANGE, BALANCE)) {
            mvc.perform(post(path).contentType("application/json").content("{}")).andExpect(status().isForbidden());
        }
        call(BALANCE, Map.of(), null).andExpect(status().isUnauthorized());
        assertThat(received).isEmpty();
        replies.add(new Reply(401, "{}", Map.of()));
        call(BALANCE, Map.of("user_id", OWNER), "expired").andExpect(status().isUnauthorized());
        assertThat(received).hasSize(1);
    }

    private void providerUser(String registeredAt) {
        success("{\"id\":\"" + OWNER + "\",\"created_at\":\"" + registeredAt
                + "\",\"user_metadata\":{\"created_at\":\"2099-01-01T00:00:00Z\"}}");
    }

    private String wallet(long balance, long credited, long spent, int remaining) {
        return "[{\"balance_micro_cny\":" + balance + ",\"total_credited_micro_cny\":" + credited
                + ",\"total_spent_micro_cny\":" + spent + ",\"free_chat_count\":" + remaining + "}]";
    }

    @Test
    void walletUsesOwnerRlsReadOnlyAndExistingDisplayScale() throws Exception {
        providerUser("2026-10-20T00:00:00Z");
        success(wallet(1_000_000, 1_123_455, 123_455, 3));
        success("[{\"delta_micro_cny\":-123455}]");
        call(BALANCE, Map.of("user_id", "someone-else", "registered_at", "2099-01-01"), "fixture-jwt")
                .andExpect(status().isOk()).andExpect(jsonPath("$.user_id").value(OWNER))
                .andExpect(jsonPath("$.credits").value(10)).andExpect(jsonPath("$.total_credited").value(11.2346))
                .andExpect(jsonPath("$.total_consumed").value(1.2346))
                .andExpect(jsonPath("$.free_chats_remaining").value(0)).andExpect(jsonPath("$.billing_mode").value("credits"))
                .andExpect(jsonPath("$.transactions[0].delta_micro_cny").value(-123455));
        assertThat(received).extracting(r -> r.uri().getPath()).containsExactly("/auth/v1/user",
                "/rest/v1/workbench_credit_wallets", "/rest/v1/workbench_credit_transactions");
        for (Request r : received) {
            assertThat(r.method()).isEqualTo("GET");
            assertThat(r.headers().getFirst("Authorization")).isEqualTo("Bearer fixture-jwt");
            assertThat(r.headers().getFirst("apikey")).isEqualTo("fixture-public");
        }
        for (Request r : received.subList(1, 3)) {
            assertThat(r.uri().getQuery()).contains("user_id=eq." + OWNER).doesNotContain("*");
        }
        assertThat(received.get(2).uri().getQuery()).contains("order=created_at.desc", "limit=20");
    }

    @ParameterizedTest
    @CsvSource({"2026-10-18T16:51:47+08:00,3,0,credits", "'',3,0,credits", "invalid,3,0,credits",
            "2026-10-18T08:51:47.000001Z,2,2,trial", "2026-10-18T08:51:48Z,9,3,trial",
            "2026-10-18T08:51:48Z,0,0,trial"})
    void trialDisplayUsesVerifiedTimestampAndExistingCount(String registeredAt, int stored, int shown, String mode)
            throws Exception {
        providerUser(registeredAt);
        success(wallet(0, 0, 0, stored));
        success("[]");
        call(BALANCE, Map.of(), "fixture").andExpect(status().isOk()).andExpect(jsonPath("$.billing_mode").value(mode))
                .andExpect(jsonPath("$.free_chats_remaining").value(shown));
    }

    @ParameterizedTest
    @CsvSource({"1,0,0", "0,1,0", "0,0,1"})
    void anyPaidHistorySuppressesStaleTrialCount(long balance, long credited, long spent) throws Exception {
        providerUser("2026-10-20T00:00:00Z");
        success(wallet(balance, credited, spent, 3));
        success("[]");
        call(BALANCE, Map.of(), "fixture").andExpect(status().isOk())
                .andExpect(jsonPath("$.free_chats_remaining").value(0)).andExpect(jsonPath("$.billing_mode").value("credits"));
    }

    @Test
    void missingWalletIsReadOnlyAndGivesNoTrial() throws Exception {
        providerUser("2026-10-20T00:00:00Z");
        success("[]");
        success("[]");
        call(BALANCE, Map.of(), "fixture").andExpect(status().isOk()).andExpect(jsonPath("$.credits").value(0))
                .andExpect(jsonPath("$.free_chats_remaining").value(0)).andExpect(jsonPath("$.billing_mode").value("credits"));
        assertThat(received).extracting(Request::method).containsExactly("GET", "GET", "GET");
    }
}
