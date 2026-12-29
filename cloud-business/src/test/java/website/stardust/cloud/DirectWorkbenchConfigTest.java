package website.stardust.cloud;

import static org.junit.jupiter.api.Assertions.*;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.net.SocketException;
import java.net.SocketTimeoutException;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.TreeMap;
import java.util.concurrent.Callable;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.Test;
import org.springframework.mock.env.MockEnvironment;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

class DirectWorkbenchConfigTest {
    private static final ObjectMapper JSON = new ObjectMapper();
    private static final String SECRET = "engine-only-fixture";

    private static Callable<Void> peer(ServerSocket listener, String response, boolean expectClientClose) {
        return () -> {
            try (Socket socket = listener.accept()) {
                socket.setSoTimeout(4000);
                var reader = new BufferedReader(new InputStreamReader(socket.getInputStream(), StandardCharsets.US_ASCII));
                assertEquals("POST /internal/direct/engine-capabilities HTTP/1.1", reader.readLine());
                var headers = new TreeMap<String,String>(String.CASE_INSENSITIVE_ORDER);
                for (String line; !(line = reader.readLine()).isEmpty();) {
                    String[] pair = line.split(":", 2);
                    headers.put(pair[0], pair[1].trim());
                }
                assertEquals(SECRET, headers.get("X-Stardust-Engine"));
                assertFalse(headers.containsKey("Authorization"));
                assertFalse(headers.containsKey("Cookie"));
                assertEquals(2, Integer.parseInt(headers.get("Content-Length")));
                assertEquals('{', reader.read());
                assertEquals('}', reader.read());
                socket.getOutputStream().write(response.getBytes(StandardCharsets.US_ASCII));
                socket.getOutputStream().flush();
                if (expectClientClose) {
                    // Keep the response open until the JVM cancels it. A read timeout fails the test.
                    try { assertEquals(-1, reader.read()); }
                    catch (SocketException resetByClient) { /* A TCP reset also releases the exchange. */ }
                }
            }
            return null;
        };
    }

    private static JsonNode config(MockMvc mvc) {
        return assertTimeoutPreemptively(Duration.ofSeconds(3), () -> {
            var response = mvc.perform(get("/api/config").header("Authorization", "Bearer browser-token")
                            .header("Cookie", "session=browser-only")).andExpect(status().isOk())
                    .andReturn().getResponse();
            JsonNode body = JSON.readTree(response.getContentAsByteArray());
            assertTrue(body.required("direct_spring").booleanValue());
            assertEquals("https://example.invalid", body.required("supabase_url").textValue());
            assertEquals("public-key", body.required("supabase_publishable_key").textValue());
            assertFalse(body.has("internal_detail"));
            return body;
        });
    }

    @Test
    void authConfigDoesNotContactTheEngine() throws Exception {
        try (var listener = new ServerSocket(0, 8, InetAddress.getByName("127.0.0.1"))) {
            listener.setSoTimeout(200);
            var engine = new DirectEngine("http://127.0.0.1:" + listener.getLocalPort(), SECRET, JSON, "");
            var env = new MockEnvironment().withProperty("SUPABASE_URL", "https://example.invalid")
                    .withProperty("SUPABASE_PUBLISHABLE_KEY", "public-key").withProperty("TURNSTILE_SITE_KEY", "challenge-key");
            var mvc = MockMvcBuilders.standaloneSetup(new DirectWorkbench(env, engine, JSON, new DirectBillingSettings(env))).build();
            var response = mvc.perform(get("/api/config").param("scope", "auth")).andExpect(status().isOk())
                    .andReturn().getResponse();
            JsonNode body = JSON.readTree(response.getContentAsByteArray());
            assertTrue(body.required("auth_only").booleanValue());
            assertTrue(body.required("cloud_mode").booleanValue());
            assertEquals("challenge-key", body.required("turnstile_site_key").textValue());
            assertFalse(body.has("preset_enabled"));
            assertThrows(SocketTimeoutException.class, listener::accept);
        }
    }

    @Test
    void configReleasesStalledAndOversizedResponsesAndReportsFreshCapabilities() throws Exception {
        try (var listener = new ServerSocket(0, 8, InetAddress.getByName("127.0.0.1"))) {
            listener.setSoTimeout(4000);
            var engine = new DirectEngine("http://127.0.0.1:" + listener.getLocalPort(), SECRET, JSON, "");
            var env = new MockEnvironment().withProperty("SUPABASE_URL", "https://example.invalid")
                    .withProperty("SUPABASE_PUBLISHABLE_KEY", "public-key");
            var mvc = MockMvcBuilders.standaloneSetup(new DirectWorkbench(env, engine, JSON, new DirectBillingSettings(env))).build();
            var service = Executors.newSingleThreadExecutor();
            try {
                for (String partial : new String[]{"", "{", "x".repeat(4097)}) {
                    int length = partial.length() + 64;
                    String stalled = "HTTP/1.1 200 OK\r\nContent-Length: " + length + "\r\n\r\n" + partial;
                    var upstream = service.submit(peer(listener, stalled, true));
                    JsonNode body = config(mvc);
                    assertFalse(body.required("spring_material_qa").booleanValue());
                    assertFalse(body.required("preset_enabled").booleanValue());
                    assertFalse(body.required("private_embedding_configured").booleanValue());
                    upstream.get(3, TimeUnit.SECONDS);
                }
                for (boolean preset : new boolean[]{true, false}) {
                    String flags = JSON.createObjectNode().put("preset_enabled", preset)
                            .put("private_embedding_configured", !preset).put("internal_detail", "secret").toString();
                    String chunked = "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
                            + Integer.toHexString(flags.length()) + "\r\n" + flags + "\r\n0\r\n\r\n";
                    var upstream = service.submit(peer(listener, chunked, false));
                    JsonNode body = config(mvc);
                    assertEquals(preset, body.required("preset_enabled").booleanValue());
                    assertEquals(!preset, body.required("private_embedding_configured").booleanValue());
                    upstream.get(3, TimeUnit.SECONDS);
                }
            } finally {
                service.shutdownNow();
            }
        }
    }
}
