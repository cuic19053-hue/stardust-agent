package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.io.IOException;
import java.net.URI;
import java.net.URLEncoder;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.Map;
import java.util.Set;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.server.ResponseStatusException;

/** Only these GoTrue operations can receive a browser session. No cookies or forwarded IP headers. */
@RestController
class CloudAccountsAuth {
    private static final Map<String, Set<String>> METHODS = Map.of(
            "token", Set.of("POST"), "signup", Set.of("POST"), "user", Set.of("GET", "PUT"),
            "logout", Set.of("POST"), "verify", Set.of("POST"), "recover", Set.of("POST"),
            "resend", Set.of("POST"), "settings", Set.of("GET"), ".well-known/jwks.json", Set.of("GET"));
    private static final Set<String> GRANTS = Set.of("password", "refresh_token", "pkce", "id_token", "web3");
    private static final Set<String> CALLBACK_PATHS = Set.of("signup", "verify", "recover", "resend", "user");
    private static final Set<String> ERROR_FIELDS =
            Set.of("msg", "message", "error", "error_description", "code", "error_code");
    private static final String RETRY_AFTER =
            "[0-9]{1,12}|[A-Za-z]{3}, [0-9]{2} [A-Za-z]{3} [0-9]{4} [0-9]{2}:[0-9]{2}:[0-9]{2} GMT";
    private static final int MAX_REQUEST = 16 * 1024;
    private static final int MAX_RESPONSE = 1024 * 1024;

    private final HttpClient http = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(5))
            .followRedirects(HttpClient.Redirect.NEVER).build();
    private final ObjectMapper json;
    private final SupabaseClient client;
    private final String base;

    CloudAccountsAuth(ObjectMapper json, SupabaseClient client, @Value("${SUPABASE_URL}") String origin) {
        this.json = json;
        this.client = client;
        // SupabaseClient validates this same configured origin at startup.
        this.base = origin.replaceFirst("/$", "") + "/auth/v1/";
    }

    @PostMapping("/v1/auth/exchange")
    ObjectNode exchange(@RequestHeader(value = "Authorization", required = false) String authorization,
                        @RequestBody ObjectNode command) {
        String path = command.path("path").asText("");
        String method = command.path("method").asText("");
        if (!METHODS.getOrDefault(path, Set.of()).contains(method)) {
            throw new ResponseStatusException(HttpStatus.NOT_FOUND, "认证接口不存在。");
        }
        URI endpoint = URI.create(base + path + queryString(path, method, command.path("query")));
        var request = HttpRequest.newBuilder(endpoint).timeout(Duration.ofSeconds(15))
                .header("apikey", client.publicKey()).header("Content-Type", "application/json");
        if (authorization != null) {
            String bearer = CloudIdentity.token(authorization);
            if (!bearer.matches("[A-Za-z0-9._~+/=-]+")) throw invalid();
            request.header("Authorization", "Bearer " + bearer);
        }

        JsonNode body = command.path("body");
        var publisher = HttpRequest.BodyPublishers.noBody();
        try {
            if (!body.isNull() && !body.isMissingNode()) {
                if (!body.isObject() || method.equals("GET")) throw invalid();
                byte[] bytes = json.writeValueAsBytes(body);
                if (bytes.length > MAX_REQUEST) {
                    throw new ResponseStatusException(HttpStatus.PAYLOAD_TOO_LARGE, "请求过大。");
                }
                if (("signup".equals(path) || ("user".equals(path) && "PUT".equals(method))) && body.has("password")) {
                    JsonNode password = body.path("password");
                    if (!password.isTextual() || password.textValue().codePointCount(0, password.textValue().length()) < 8)
                        throw new ResponseStatusException(HttpStatus.UNPROCESSABLE_ENTITY, "密码长度至少需要 8 个字符。");
                }
                publisher = HttpRequest.BodyPublishers.ofByteArray(bytes);
            }
            var response = http.send(request.method(method, publisher).build(), HttpResponse.BodyHandlers.ofInputStream());
            try (var stream = response.body()) {
                int status = response.statusCode();
                if (status < 200 || (status >= 300 && status < 400) || status > 599) {
                    throw unavailable();
                }
                byte[] bytes = stream.readNBytes(MAX_RESPONSE + 1);
                if (bytes.length > MAX_RESPONSE) throw unavailable();
                JsonNode payload = null;
                if (bytes.length > 0) {
                    try {
                        payload = json.readTree(bytes);
                    } catch (IOException malformed) {
                        if (status < 400) throw unavailable();
                    }
                }
                if (status >= 400) {
                    payload = errorPayload(payload);
                } else if (payload == null ? !path.equals("logout") : !payload.isObject()) {
                    throw unavailable();
                }
                ObjectNode result = json.createObjectNode().put("status", status);
                result.set("payload", payload);
                response.headers().firstValue("Retry-After")
                        .filter(v -> v.matches(RETRY_AFTER))
                        .ifPresent(v -> result.put("retry_after", v));
                return result;
            }
        } catch (IOException e) {
            throw unavailable();
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw unavailable();
        }
    }

    private static String queryString(String path, String method, JsonNode query) {
        if (!query.isObject()) throw invalid();
        if (path.equals("token")) {
            String grant = query.path("grant_type").asText("");
            if (query.size() != 1 || !GRANTS.contains(grant)) throw invalid();
            return "?grant_type=" + grant;
        }
        if (query.isEmpty()) return "";
        if (query.size() != 1) throw invalid();
        String scope = query.path("scope").asText("");
        if (path.equals("logout") && Set.of("global", "local", "others").contains(scope)) {
            return "?scope=" + scope;
        }
        if (CALLBACK_PATHS.contains(path) && !method.equals("GET") && query.path("redirect_to").isTextual()) {
            // An email callback is a parameter checked by GoTrue's configured redirect allowlist.
            // It never becomes this service's HTTP destination.
            String url = query.get("redirect_to").textValue();
            try {
                URI callback = URI.create(url);
                boolean webUrl = "https".equals(callback.getScheme()) || "http".equals(callback.getScheme());
                if (url.length() <= 2048 && webUrl && callback.getHost() != null && callback.getUserInfo() == null) {
                    return "?redirect_to=" + URLEncoder.encode(url, StandardCharsets.UTF_8);
                }
            } catch (IllegalArgumentException e) {
                throw invalid();
            }
        }
        throw invalid();
    }

    private ObjectNode errorPayload(JsonNode data) {
        ObjectNode error = json.createObjectNode();
        if (data != null && data.isObject()) {
            ERROR_FIELDS.forEach(field -> {
                JsonNode value = data.get(field);
                if (value != null && (value.isTextual() || value.isIntegralNumber())) error.set(field, value);
            });
            JsonNode reasons = data.path("weak_password").path("reasons");
            if (reasons.isArray()) error.putObject("weak_password").set("reasons", reasons);
        }
        if (error.isEmpty()) error.put("msg", "认证服务请求失败，请稍后重试。");
        return error;
    }

    private static ResponseStatusException invalid() {
        return new ResponseStatusException(HttpStatus.BAD_REQUEST, "认证请求无效。");
    }

    private static ResponseStatusException unavailable() {
        return new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "无法连接云端认证服务，请稍后重试。");
    }
}
