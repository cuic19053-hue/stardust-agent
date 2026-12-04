package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.NullNode;
import java.io.IOException;
import java.io.InputStream;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.Map;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.HttpStatus;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ResponseStatusException;
import org.springframework.web.util.UriComponentsBuilder;

/** Every database request uses the caller's token and the project's publishable key. */
@Component
public class SupabaseClient {
    private static final int MAX_RESPONSE = 24 * 1024 * 1024;
    private final HttpClient http = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(5))
            .followRedirects(HttpClient.Redirect.NEVER).build();
    private final ObjectMapper json;
    private final String origin;
    private final String key;

    SupabaseClient(ObjectMapper json, @Value("${SUPABASE_URL}") String origin,
                   @Value("${SUPABASE_PUBLISHABLE_KEY}") String key) {
        URI uri = URI.create(origin);
        boolean local = "http".equals(uri.getScheme()) && "127.0.0.1".equals(uri.getHost());
        if ((!local && !"https".equals(uri.getScheme())) || uri.getHost() == null || uri.getUserInfo() != null
                || uri.getQuery() != null || uri.getFragment() != null || !uri.getPath().matches("/?") || key.isBlank()) {
            throw new IllegalStateException("Invalid identity provider configuration");
        }
        this.origin = origin.replaceFirst("/$", "");
        this.key = key;
        this.json = json;
    }

    public String publicKey() { return key; }

    public JsonNode get(String bearer, String resource, Map<String,String> query) {
        return write(bearer, "GET", resource, query, null);
    }

    public JsonNode rpc(String bearer, String name, JsonNode params) {
        requireIdentifier(name);
        return send(bearer, "POST", "/rest/v1/rpc/" + name, Map.of(), params);
    }

    public JsonNode write(String bearer, String method, String resource, Map<String,String> query, JsonNode body) {
        requireIdentifier(resource);
        return send(bearer, method, "/rest/v1/" + resource, query, body);
    }

    JsonNode user(String bearer) {
        return send(bearer, "GET", "/auth/v1/user", Map.of(), null);
    }

    private static void requireIdentifier(String name) {
        if (name == null || !name.matches("[a-z][a-z0-9_]*")) {
            throw new IllegalArgumentException("Invalid database resource");
        }
    }

    private JsonNode send(String bearer, String method, String path, Map<String,String> query, JsonNode data) {
        var url = UriComponentsBuilder.fromUriString(origin + path);
        query.forEach(url::queryParam);
        try {
            var body = data == null ? HttpRequest.BodyPublishers.noBody()
                    : HttpRequest.BodyPublishers.ofByteArray(json.writeValueAsBytes(data));
            var request = HttpRequest.newBuilder(url.build().encode().toUri()).timeout(Duration.ofSeconds(18))
                    .header("apikey", key).header("Authorization", "Bearer " + bearer)
                    .header("Content-Type", "application/json").header("Prefer", "return=representation")
                    .method(method, body).build();
            var res = http.send(request, HttpResponse.BodyHandlers.ofInputStream());
            try (InputStream stream = res.body()) {
                if (res.statusCode() < 200 || res.statusCode() >= 300) {
                    throw failure(res.statusCode(), stream);
                }
                byte[] bytes = stream.readNBytes(MAX_RESPONSE + 1);
                if (bytes.length > MAX_RESPONSE) throw unavailable();
                return bytes.length == 0 ? NullNode.getInstance() : json.readTree(bytes);
            }
        } catch (IOException e) {
            throw unavailable();
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw unavailable();
        }
    }

    private ResponseStatusException failure(int status, InputStream body) throws IOException {
        // PostgREST may echo SQL arguments. Never propagate its raw diagnostic.
        if (status >= 400 && status < 500) {
            String detail = new String(body.readNBytes(4096), StandardCharsets.UTF_8);
            if (detail.contains("insufficient workbench credits") && detail.contains("23514")) {
                return new ResponseStatusException(HttpStatus.CONFLICT, "可用积分不足");
            }
            var known = HttpStatus.resolve(status);
            return new ResponseStatusException(known == null ? HttpStatus.BAD_REQUEST : known,
                    switch (status) {
                        case 401 -> "登录已过期，请重新登录。";
                        case 403 -> "无权执行此操作";
                        case 404 -> "未找到记录";
                        case 409 -> "记录已变化，请刷新后重试";
                        case 429 -> "请求过于频繁，请稍后重试";
                        default -> "数据操作未获接受";
                    });
        }
        return unavailable();
    }

    static ResponseStatusException unavailable() {
        return new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "业务服务暂不可用");
    }
}
