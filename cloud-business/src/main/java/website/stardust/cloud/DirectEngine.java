package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import java.io.IOException;
import java.io.InputStream;
import java.net.URI;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.ByteBuffer;
import java.nio.file.Path;
import java.time.Duration;
import java.util.Arrays;
import java.util.List;
import java.util.Map;
import java.util.stream.Collectors;
import java.util.Set;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.Flow;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ResponseStatusException;

/** Private fixed-origin transport. Each caller chooses a specific engine operation. */
@Component
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectEngine implements DirectBillingBroker.Transport {
    private final URI origin;
    private final String secret;
    private final ObjectMapper json;
    private final boolean localQaEnabled;
    @Value("${STARDUST_CREDENTIAL_BROKER:false}")
    private boolean credentialBroker;

    private OfflineCompute offline;

    @Value("${STARDUST_OFFLINE_COMPUTE:false}")
    void enableOffline(boolean enabled) {
        if (!enabled) return;
        offline = new OfflineCompute(Path.of("/run/stardust-offline/compute.sock"), json);
        // Exercise the real filesystem permissions as the dynamic Spring service user.
        var log = System.getLogger(DirectEngine.class.getName());
        try {
            var response = offline.invoke("figure-specs",
                    json.createObjectNode().set("items", json.createArrayNode()), Duration.ofSeconds(5));
            var sample = new java.io.ByteArrayInputStream("CH stream check".getBytes(StandardCharsets.UTF_8));
            var doc = offline.extract("sample.txt", "source", sample, Duration.ofSeconds(5));
            if (response.status() == 200 && response.body().isArray() && response.body().isEmpty()
                    && doc.status() == 200 && doc.body().path("text").asText().contains("CH stream check")) {
                log.log(System.Logger.Level.INFO, "Offline computation probe passed");
                log.log(System.Logger.Level.INFO, "CH document stream probe passed");
                return;
            }
        } catch (IOException unavailable) {
            // The worker may still be starting. Keep unrelated services available.
        }
        log.log(System.Logger.Level.WARNING, "Offline computation probe failed");
    }

    boolean localDocuments() { return offline != null; }

    JsonNode extractLocal(String name, String kind, InputStream source) {
        if (offline == null) throw engineFailure(503);
        try {
            var result = offline.extract(name, kind, source, Duration.ofSeconds(100));
            if (result.status() != 200) throw engineFailure(result.status());
            return result.body();
        } catch (IOException ex) {
            throw engineFailure(503);
        }
    }

    boolean brokerEnabled() { return credentialBroker; }
    private final HttpClient http = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(4))
            .followRedirects(HttpClient.Redirect.NEVER).build();
    private static final int MAX_JSON = 16 * 1024 * 1024;

    DirectEngine(@Value("${STARDUST_AI_ENGINE_URL}") String url,
                 @Value("${STARDUST_BUSINESS_SECRET}") String secret, ObjectMapper json,
                 @Value("${STARDUST_MATERIAL_QA_MODEL:}") String localQaModel) {
        localQaEnabled = !localQaModel.isBlank();
        origin = URI.create(url);
        boolean loopback = "http".equals(origin.getScheme()) && "127.0.0.1".equals(origin.getHost());
        if (!(loopback || "https".equals(origin.getScheme())) || origin.getHost() == null
                || origin.getRawUserInfo() != null || origin.getRawQuery() != null || origin.getRawFragment() != null
                || !origin.getRawPath().matches("/?")) throw new IllegalStateException("Invalid AI engine origin");
        this.secret = secret;
        this.json = json;
    }

    private HttpRequest.Builder request(String authorization, String path) {
        boolean info = path.equals("/internal/direct/engine-capabilities") || path.equals("/internal/direct/ai/models/preset");
        var request = HttpRequest.newBuilder(origin.resolve(path)).timeout(info ? Duration.ofSeconds(credentialBroker ? 8 : 3) : Duration.ofMinutes(4))
                .header("X-Stardust-Engine", secret);
        // The private loopback ASGI service speaks HTTP/1.1, without h2c upgrades.
        if ("http".equals(origin.getScheme())) request.version(HttpClient.Version.HTTP_1_1);
        if (authorization != null) request.header("Authorization", authorization);
        return request;
    }

    @Override
    public ResponseEntity<ObjectNode> exchange(DirectBillingBroker.Operation op, Map<String,String> headers,
                                               Map<String,String> query, byte[] body) {
        if (!credentialBroker || !op.headers.containsAll(headers.keySet())
                || (!query.isEmpty() && (op != DirectBillingBroker.Operation.DETAILS
                    || !Set.of("limit", "offset", "project_id").containsAll(query.keySet()))))
            throw new IllegalArgumentException("Invalid billing operation");
        String path = op.path;
        if (!query.isEmpty()) {
            path += "?" + query.entrySet().stream().map(e -> e.getKey() + "="
                    + URLEncoder.encode(e.getValue(), StandardCharsets.UTF_8)).collect(Collectors.joining("&"));
        }
        var builder = request(null, path).header("Content-Type", "application/json");
        headers.forEach(builder::header);
        var response = send(builder.method(op.method, body == null ? HttpRequest.BodyPublishers.noBody()
                : HttpRequest.BodyPublishers.ofByteArray(body)).build());
        try (var input = response.body()) {
            if (response.statusCode() / 100 != 2) throw engineFailure(response.statusCode());
            byte[] bytes = input.readNBytes(MAX_JSON + 1);
            if (bytes.length > MAX_JSON) throw engineFailure(502);
            var node = json.readTree(bytes);
            if (!(node instanceof ObjectNode result)) throw engineFailure(502);
            return ResponseEntity.status(response.statusCode()).body(result);
        } catch (IOException e) {
            throw engineFailure(502);
        }
    }

    JsonNode compute(String authorization, String operation, JsonNode body) {
        if (!operation.matches("[a-z][a-z0-9-]*")) throw new IllegalArgumentException("Invalid operation");
        if (operation.equals("engine-capabilities")) return capabilities();
        if (offline != null && OfflineCompute.supports(operation, body)) {
            // Local work must never send the document or bearer to another host on failure.
            try {
                var result = offline.invoke(operation, body, Duration.ofSeconds(45));
                if (result.status() == 200) return result.body();
                throw engineFailure(result.status());
            } catch (IOException unavailable) {
                throw engineFailure(503);
            }
        }
        try {
            var req = request(authorization, "/internal/direct/" + operation).header("Content-Type","application/json")
                    .POST(HttpRequest.BodyPublishers.ofByteArray(json.writeValueAsBytes(body))).build();
            var response = send(req);
            try (InputStream input = response.body()) {
                if (response.statusCode() < 200 || response.statusCode() >= 300)
                    throw engineFailure(response.statusCode());
                byte[] bytes = input.readNBytes(MAX_JSON + 1);
                if (bytes.length > MAX_JSON) throw engineFailure(502);
                return json.readTree(bytes);
            }
        } catch (IOException e) {
            throw engineFailure(502);
        }
    }

    JsonNode capabilities() {
        var req = request(null, "/internal/direct/engine-capabilities").header("Content-Type", "application/json")
                .POST(HttpRequest.BodyPublishers.ofString("{}")).build();
        var exchange = http.sendAsync(req, info -> new CapabilityBody());
        try {
            // The future completes only after the entire body. Cancelling the original
            // HTTP exchange also releases a stalled connection on JDK 17.
            var response = exchange.get(credentialBroker ? 8 : 1, TimeUnit.SECONDS);
            if (response.statusCode() / 100 != 2) throw engineFailure(response.statusCode());
            JsonNode flags = json.readTree(response.body());
            if (flags == null || !flags.isObject()) throw engineFailure(502);
            return flags;
        } catch (TimeoutException timeout) {
            exchange.cancel(true);
            throw engineFailure(504);
        } catch (InterruptedException interrupted) {
            exchange.cancel(true);
            Thread.currentThread().interrupt();
            throw engineFailure(503);
        } catch (ExecutionException | IOException failed) {
            throw engineFailure(502);
        }
    }

    private static final class CapabilityBody implements HttpResponse.BodySubscriber<byte[]> {
        private final ByteBuffer bytes = ByteBuffer.allocate(4096);
        private final CompletableFuture<byte[]> result = new CompletableFuture<>();
        private Flow.Subscription subscription;

        @Override public CompletableFuture<byte[]> getBody() { return result; }

        @Override public void onSubscribe(Flow.Subscription subscription) {
            this.subscription = subscription;
            subscription.request(Long.MAX_VALUE);
        }

        @Override public void onNext(List<ByteBuffer> chunks) {
            for (ByteBuffer chunk : chunks) {
                if (chunk.remaining() > bytes.remaining()) {
                    subscription.cancel();
                    result.completeExceptionally(new IOException("Engine capability response exceeds 4096 bytes"));
                    return;
                }
                bytes.put(chunk);
            }
        }

        @Override public void onComplete() { result.complete(Arrays.copyOf(bytes.array(), bytes.position())); }
        @Override public void onError(Throwable error) { result.completeExceptionally(error); }
    }

    boolean localMaterialQaEnabled() { return localQaEnabled; }

    void invoke(String operation, HttpServletRequest incoming, HttpServletResponse outgoing) throws IOException {
        if (!operation.matches("[a-z0-9-]+(?:/[a-z0-9-]+)*")) throw new IllegalArgumentException("Invalid AI operation");
        String path = "/internal/direct/ai/" + operation;
        if ("true".equals(incoming.getParameter("stream"))) path += "?stream=true";
        var destination = request(incoming.getHeader("Authorization"), path);
        if (localQaEnabled && operation.matches("projects/[a-f0-9]{32}/chat"))
            destination.header("X-Stardust-Local-Material-QA", "enabled");
        for (String header : List.of("Content-Type","Accept","X-Private-Rag-Consent","X-Private-Rag-Project"))
            if (incoming.getHeader(header) != null) destination.header(header,incoming.getHeader(header));
        var body = HttpRequest.BodyPublishers.noBody();
        if (!"GET".equals(incoming.getMethod())) {
            byte[] bytes = incoming.getInputStream().readNBytes(MAX_JSON + 1);
            if (bytes.length > MAX_JSON) throw new ResponseStatusException(HttpStatus.PAYLOAD_TOO_LARGE);
            body = HttpRequest.BodyPublishers.ofByteArray(bytes);
        }
        var response = send(destination.method(incoming.getMethod(), body).build());
        try (var input = response.body()) {
            int status = response.statusCode();
            if (status / 100 == 3) throw engineFailure(502);
            outgoing.setStatus(status);
            String type = response.headers().firstValue("Content-Type").orElse("application/json");
            outgoing.setContentType(type);
            outgoing.setHeader("Cache-Control","private, no-store");
            if (type.startsWith("text/event-stream")) {
                outgoing.setHeader("X-Accel-Buffering","no");
                byte[] buffer = new byte[8192];
                var output = outgoing.getOutputStream();
                int len;
                while ((len = input.read(buffer)) != -1) {
                    output.write(buffer,0,len);
                    output.flush();
                }
            } else {
                input.transferTo(outgoing.getOutputStream());
            }
        }
    }

    private HttpResponse<InputStream> send(HttpRequest request) {
        try {
            return http.send(request, HttpResponse.BodyHandlers.ofInputStream());
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw engineFailure(503);
        } catch (IOException e) {
            throw engineFailure(503);
        }
    }

    private static ResponseStatusException engineFailure(int code) {
        return new ResponseStatusException(HttpStatus.valueOf(Set.of(400,401,402,403,404,409,413,422,429,502,503,504).contains(code) ? code : 502),
                "材料引擎未能完成本次请求。");
    }
}
