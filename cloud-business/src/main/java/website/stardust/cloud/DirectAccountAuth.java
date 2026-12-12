package website.stardust.cloud;

import com.fasterxml.jackson.databind.*;
import com.fasterxml.jackson.databind.node.ObjectNode;
import jakarta.servlet.http.HttpServletRequest;
import java.io.IOException;
import java.util.Locale;
import java.util.Map;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.*;
import org.springframework.util.MultiValueMap;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.server.ResponseStatusException;

@RestController
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectAccountAuth {
    /** Exact method/path pairs for CloudIdentity's direct-mode exemption. GoTrue validates SDK user/logout. */
    static boolean handlesOwnAuthentication(String method, String path) {
        for (String prefix : java.util.List.of("/auth/v1/", "/api/auth/proxy/")) {
            if (path.startsWith(prefix)) {
                String suffix = path.substring(prefix.length());
                return switch (method) {
                    case "GET" -> java.util.Set.of("user","settings",".well-known/jwks.json").contains(suffix);
                    case "PUT" -> "user".equals(suffix);
                    case "POST" -> java.util.Set.of("token","signup","logout","verify","recover","resend").contains(suffix);
                    default -> false;
                };
            }
        }
        return switch (method) {
            case "GET" -> "/api/admin/provider-health".equals(path);
            case "POST" -> java.util.Set.of("/api/auth/login","/api/auth/signup","/api/pay/notify","/api/admin/provider-usage",
                    "/api/admin/reconcile-usage","/api/admin/configure-reconcile-scheduler").contains(path);
            default -> false;
        };
    }
    private final CloudAccountsAuth auth;
    private final ObjectMapper json;

    DirectAccountAuth(CloudAccountsAuth auth, ObjectMapper json) {
        this.auth = auth;
        this.json = json;
    }

    @PostMapping({"/api/auth/login", "/api/auth/signup"})
    ResponseEntity<JsonNode> password(HttpServletRequest req) throws IOException {
        boolean signup = req.getRequestURI().endsWith("/signup");
        JsonNode input = body(req);
        String email = field(input, "email", 3, 120).strip().toLowerCase(Locale.ROOT);
        ObjectNode credentials = json.createObjectNode().put("email", email)
                .put("password", field(input, "password", signup ? 8 : 1, 200));
        if (signup && input.hasNonNull("captcha_token")) {
            String challenge = field(input, "captcha_token", 0, 16384);
            if (!challenge.isEmpty()) credentials.putObject("gotrue_meta_security").put("captcha_token", challenge);
        }
        ObjectNode query = json.createObjectNode();
        if (!signup) query.put("grant_type", "password");
        return exchange(req, signup ? "signup" : "token", query, credentials, null, true);
    }

    @RequestMapping(value={"/api/auth/proxy/{operation}", "/auth/v1/{operation}",
            "/api/auth/proxy/.well-known/jwks.json", "/auth/v1/.well-known/jwks.json"},
            method={RequestMethod.GET, RequestMethod.PUT, RequestMethod.POST})
    ResponseEntity<JsonNode> sdk(@PathVariable(required=false) String operation, @RequestParam MultiValueMap<String,String> query,
            @RequestHeader(value="Authorization", required=false) String authorization, HttpServletRequest req) throws IOException {
        ObjectNode params = json.createObjectNode();
        query.forEach((key, values) -> {
            if (values.size() != 1) throw invalid();
            params.put(key, values.get(0));
        });
        if (authorization != null && !authorization.matches("(?i:Bearer) [A-Za-z0-9._~+/=-]{1,16377}"))
            throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "认证请求无效。");
        return exchange(req, operation == null ? ".well-known/jwks.json" : operation,
                params, body(req), authorization, false);
    }

    private JsonNode body(HttpServletRequest req) throws IOException {
        byte[] raw = req.getInputStream().readNBytes(16385);
        if (raw.length > 16384) throw new ResponseStatusException(HttpStatus.PAYLOAD_TOO_LARGE, "请求过大。");
        if (raw.length == 0) return json.nullNode();
        try {
            JsonNode value = json.reader().with(DeserializationFeature.FAIL_ON_TRAILING_TOKENS).readTree(raw);
            if (value == null || !value.isObject()) throw invalid();
            return value;
        } catch (IOException e) {
            throw invalid();
        }
    }

    private ResponseEntity<JsonNode> exchange(HttpServletRequest request, String path, ObjectNode query, JsonNode body,
            String authorization, boolean friendly) {
        ObjectNode command = json.createObjectNode().put("method", request.getMethod()).put("path", path);
        command.set("query", query);
        command.set("body", body);
        ObjectNode reply;
        try {
            reply = auth.exchange(authorization, command);
        } catch (ResponseStatusException e) {
            return ResponseEntity.status(e.getStatusCode()).cacheControl(CacheControl.noStore())
                    .body(json.createObjectNode().put(friendly ? "detail" : "msg", e.getReason()));
        }
        int status = reply.get("status").intValue();
        JsonNode payload = reply.get("payload");
        if (status < 300 && payload != null && java.util.Set.of("signup","token","user","verify").contains(path)) {
            request.setAttribute(DirectAccountAudit.AUTH_OWNER, payload.path("user").path("id").asText(payload.path("id").asText("")));
        }
        if (status >= 400 && friendly) {
            String message = payload.path("msg").asText(payload.path("error_description")
                    .asText(payload.path("message").asText("认证服务请求失败，请稍后重试。")));
            String lower = message.toLowerCase(Locale.ROOT);
            for (var entry : FRIENDLY.entrySet()) {
                if (lower.contains(entry.getKey())) { message = entry.getValue(); break; }
            }
            payload = json.createObjectNode().put("detail", message);
        }
        var response = ResponseEntity.status(friendly && status < 300 ? 200 : status).cacheControl(CacheControl.noStore());
        if (reply.has("retry_after")) response.header("Retry-After", reply.get("retry_after").asText());
        return response.body(status == 204 ? null : payload);
    }

    private static final Map<String,String> FRIENDLY = Map.of(
            "invalid login credentials", "邮箱或密码错误，请重新核对。",
            "user already registered", "该邮箱已被注册，请直接登录。",
            "password should be at least", "密码长度至少需要 8 个字符。",
            "email not confirmed", "该账号邮箱尚未激活，请查收验证邮件。",
            "rate limit", "操作过于频繁，请稍后再试。");

    static String field(JsonNode object, String key, int min, int max) {
        JsonNode value = object.path(key);
        if (value.isTextual()) {
            String s = value.textValue();
            int length = s.codePointCount(0, s.length());
            if (length >= min && length <= max) return s;
        }
        throw new ResponseStatusException(HttpStatus.UNPROCESSABLE_ENTITY, "请求字段无效。");
    }

    private static ResponseStatusException invalid() {
        return new ResponseStatusException(HttpStatus.BAD_REQUEST, "认证请求无效。");
    }
}
