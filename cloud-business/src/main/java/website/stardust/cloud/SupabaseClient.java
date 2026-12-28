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
        return rpc(bearer, name, params, Duration.ofSeconds(18));
    }

    JsonNode rpc(String bearer, String name, JsonNode params, Duration timeout) {
        requireIdentifier(name);
        return send(bearer, "POST", "/rest/v1/rpc/" + name, Map.of(), params, timeout);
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
        return send(bearer, method, path, query, data, Duration.ofSeconds(18));
    }

    private JsonNode send(String bearer, String method, String path, Map<String,String> query, JsonNode data, Duration timeout) {
        var url = UriComponentsBuilder.fromUriString(origin + path);
        query.forEach(url::queryParam);
        try {
            var body = data == null ? HttpRequest.BodyPublishers.noBody()
                    : HttpRequest.BodyPublishers.ofByteArray(json.writeValueAsBytes(data));
            var request = HttpRequest.newBuilder(url.build().encode().toUri()).timeout(timeout)
                    .header("apikey", key).header("Authorization", "Bearer " + bearer)
                    .header("Content-Type", "application/json").header("Prefer", "return=representation")
                    .method(method, body).build();
            var res = http.send(request, HttpResponse.BodyHandlers.ofInputStream());
            try (InputStream stream = res.body()) {
                if (res.statusCode() < 200 || res.statusCode() >= 300) {
                    throw failure(res.statusCode(), stream, path);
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

    private ResponseStatusException failure(int status, InputStream body, String path) throws IOException {
        // PostgREST may echo SQL arguments. Never propagate its raw diagnostic.
        if (status >= 400 && (status < 500 || path.endsWith("begin_card_redemption"))) {
            String detail = new String(body.readNBytes(4096), StandardCharsets.UTF_8);
            if (path.matches("/rest/v1/rpc/workbench_(backend_)?(lookup_paired_voucher|begin_card_redemption)")) {
                try {
                    JsonNode diagnostic = json.readTree(detail);
                    String code = diagnostic == null ? "" : diagnostic.path("code").asText();
                    if ("54000".equals(code)) return new ResponseStatusException(HttpStatus.TOO_MANY_REQUESTS, "卡密兑换过于频繁，请一小时后再试。");
                    if ("P0002".equals(code) || "55000".equals(code)) return new ResponseStatusException(HttpStatus.BAD_REQUEST, "卡密无效或暂不能兑换，请核对店铺发放的卡密。");
                    if ("23505".equals(code)) return new ResponseStatusException(HttpStatus.CONFLICT, "卡密已被其他用户认领。");
                } catch (com.fasterxml.jackson.core.JsonProcessingException ignored) { }
            }
            if (status >= 500) return unavailable();
            if (detail.contains("insufficient workbench credits") && detail.contains("23514")) {
                return new ResponseStatusException(HttpStatus.CONFLICT, "可用积分不足");
            }
            var known = HttpStatus.resolve(status);
            return new ResponseStatusException(known == null ? HttpStatus.BAD_REQUEST : known,
                    switch (status) {
                        case 401 -> "登录已过期，请重新登录。";
                        case 402 -> "当前项目尚未解锁，请购买套餐或兑换卡密。";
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
