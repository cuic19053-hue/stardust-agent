package website.stardust.cloud;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.sun.net.httpserver.HttpServer;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.mock.web.MockHttpServletRequest;
import org.springframework.web.context.request.RequestContextHolder;
import org.springframework.web.context.request.ServletRequestAttributes;
import org.springframework.web.server.ResponseStatusException;

import static org.junit.jupiter.api.Assertions.*;

class DirectStorageClientTest {
    private static final String OWNER = DirectDocumentControllerTest.OWNER;
    private static final String KEY = DirectDocumentControllerTest.KEY;
    private final ObjectMapper json = new ObjectMapper();
    private HttpServer local;
    private DirectStorageClient storage;
    private String base;

    @BeforeEach
    void setup() throws Exception {
        local = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        String origin = "http://127.0.0.1:" + local.getAddress().getPort();
        base = "/storage/v1/object/" + DirectStorageClient.BUCKET;
        storage = new DirectStorageClient(new SupabaseClient(json,origin,"publishable-fixture"),json,origin);
        var request = new MockHttpServletRequest();
        request.setAttribute("stardust.verified.user", OWNER);
        RequestContextHolder.setRequestAttributes(new ServletRequestAttributes(request));
        local.start();
    }

    @AfterEach
    void stop() {
        RequestContextHolder.resetRequestAttributes();
        local.stop(0);
    }

    @Test
    void streamedUploadAndDownloadPreserveContentLengthAndBytes() throws Exception {
        byte[] sample = new byte[2 * DirectStorageClient.INLINE_BYTES];
        new java.util.Random(42).nextBytes(sample);
        var received = new AtomicReference<byte[]>();
        local.createContext(base, exchange -> {
            if (exchange.getRequestMethod().equals("POST")) {
                if (String.valueOf(sample.length).equals(exchange.getRequestHeaders().getFirst("Content-Length")))
                    received.set(exchange.getRequestBody().readAllBytes());
                exchange.sendResponseHeaders(201, -1);
            } else {
                exchange.sendResponseHeaders(200, sample.length);
                exchange.getResponseBody().write(sample);
            }
            exchange.close();
        });
        try (var input = new java.io.ByteArrayInputStream(sample)) {
            assertEquals(201, storage.upload("fixture", "POST", KEY, "text/plain", input, false).status());
        }
        assertArrayEquals(sample, received.get());
        try (var input = storage.download("fixture", KEY).getInputStream()) {
            assertArrayEquals(sample, input.readAllBytes());
        }
    }

    @Test
    void storageUsesOnlyTheConfiguredObjectOriginAndUsersJwt() throws Exception {
        var seen = new AtomicReference<String>();
        var requestBody = new AtomicReference<byte[]>();
        local.createContext(base, exchange -> {
            seen.set(String.join(" ",exchange.getRequestMethod(),exchange.getRequestURI().getPath(),
                    exchange.getRequestHeaders().getFirst("Authorization"),exchange.getRequestHeaders().getFirst("apikey")));
            requestBody.set(exchange.getRequestBody().readAllBytes());
            byte[] content = "[]".getBytes(StandardCharsets.UTF_8);
            exchange.sendResponseHeaders(200,content.length);
            exchange.getResponseBody().write(content);
            exchange.close();
        });
        byte[] bytes = {1,2,3,4};
        storage.object("fixture","POST",KEY,"text/plain",bytes,false).checked();
        assertArrayEquals(bytes,requestBody.get());
        assertEquals("POST " + base + "/" + KEY + " Bearer fixture publishable-fixture",seen.get());
        var removed = storage.remove("fixture", List.of(KEY));
        assertEquals("DELETE " + base + " Bearer fixture publishable-fixture",seen.get());
        assertEquals(KEY,json.readTree(requestBody.get()).at("/prefixes/0").textValue());
        assertTrue(json.readTree(removed.body()).isArray());
    }

    @Test
    void rejectsForeignAndAmbiguousKeysBeforeTransferAndNeverFollowsRedirects() {
        var calls = new AtomicInteger();
        local.createContext("/", exchange -> {
            calls.incrementAndGet();
            exchange.getResponseHeaders().set("Location","/elsewhere");
            exchange.sendResponseHeaders(307,-1);
            exchange.close();
        });
        for (String key : List.of(KEY.replace(OWNER,"foreign"),KEY + "/extra",KEY + "?q",KEY + "%2f..")) {
            var denied = assertThrows(ResponseStatusException.class, () -> storage.object("fixture","GET",key,null,null,false));
            assertEquals(403,denied.getStatusCode().value());
        }
        assertEquals(0,calls.get());
        assertThrows(ResponseStatusException.class, () -> storage.object("fixture","GET",KEY,null,null,false));
        assertEquals(1,calls.get());
    }
}
