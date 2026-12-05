package website.stardust.cloud;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.sun.net.httpserver.HttpServer;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.atomic.AtomicReference;
import org.junit.jupiter.api.*;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.*;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;

class CloudIdentityTest {
    private static final String SERVICE = "synthetic-service-token-for-local-tests-only";
    private static final String OWNER = "85a4838e-927c-40ec-a5b3-8a126b273a34";
    private HttpServer identityProvider;
    private MockMvc api;
    private final AtomicReference<String> received = new AtomicReference<>();

    @BeforeEach void start() throws Exception {
        var json = new ObjectMapper();
        identityProvider = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        identityProvider.createContext("/auth/v1/user", exchange -> {
            String token = exchange.getRequestHeaders().getFirst("Authorization");
            received.set(token);
            boolean valid = "Bearer signed-test-session".equals(token)
                    && "public-test-key".equals(exchange.getRequestHeaders().getFirst("apikey"));
            byte[] data = (valid ? "{\"id\":\"" + OWNER + "\",\"created_at\":\"2026-11-01T00:00:00Z\"}"
                    : "{}").getBytes(StandardCharsets.UTF_8);
            exchange.sendResponseHeaders(valid ? 200 : 401, data.length);
            try (var stream = exchange.getResponseBody()) { stream.write(data); }
        });
        identityProvider.start();
        var client = new SupabaseClient(json, "http://127.0.0.1:" + identityProvider.getAddress().getPort(), "public-test-key");
        api = MockMvcBuilders.standaloneSetup(new CloudApplication())
                .addFilters(new CloudIdentity(SERVICE, "worker-only-local-test-credential-0123456789", client, json)).build();
    }
    @AfterEach void stop() { identityProvider.stop(0); }

    @Test void sessionUsesIdentityProviderAndReturnsOnlyAccountIdentity() throws Exception {
        api.perform(post("/v1/session").header("X-Stardust-Business", SERVICE)
                .header("Authorization", "Bearer signed-test-session"))
                .andExpect(status().isOk()).andExpect(jsonPath("$.id").value(OWNER))
                .andExpect(jsonPath("$.created_at").value("2026-11-01T00:00:00Z"))
                .andExpect(header().string("Cache-Control", "private, no-store"));
        assertEquals("Bearer signed-test-session", received.get());
    }

    @Test void documentWorkerCredentialIsRestrictedToLifecycleCommands() throws Exception {
        String worker = "worker-only-local-test-credential-0123456789";
        api.perform(post("/v1/worker/heartbeat").header("X-Stardust-Business", worker))
                .andExpect(status().isUnauthorized());
        for (String action : new String[]{"/v1/session", "/v1/tasks/submit", "/v1/worker/settle"}) {
            api.perform(post(action).header("X-Stardust-Business", worker))
                    .andExpect(status().isForbidden());
        }
    }

    @Test void anOwnerSessionOrWorkerCannotAttestPersonalAdmission() throws Exception {
        for (String credential : new String[]{"", "worker-only-local-test-credential-0123456789"}) {
            api.perform(post("/v1/tasks/submit").header("X-Stardust-Business", credential)
                    .header("Authorization", "Bearer signed-test-session").contentType("application/json")
                    .content("{\"personal_section_needs_model\":false}"))
                .andExpect(status().isForbidden());
        }
        Assertions.assertNull(received.get());
    }

    @Test void serviceAndUserCredentialsAreIndependent() throws Exception {
        api.perform(post("/v1/session").header("Authorization", "Bearer signed-test-session"))
                .andExpect(status().isForbidden());
        api.perform(post("/v1/session").header("X-Stardust-Business", SERVICE))
                .andExpect(status().isUnauthorized());
        api.perform(post("/v1/session").header("X-Stardust-Business", SERVICE)
                .header("Authorization", "Bearer expired-test-session")).andExpect(status().isUnauthorized());
    }
}
