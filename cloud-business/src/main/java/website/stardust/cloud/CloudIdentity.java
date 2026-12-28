package website.stardust.cloud;

import com.fasterxml.jackson.databind.ObjectMapper;
import jakarta.servlet.*;
import jakarta.servlet.http.*;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.HttpStatus;
import org.springframework.stereotype.Component;
import org.springframework.web.context.request.RequestContextHolder;
import org.springframework.web.context.request.ServletRequestAttributes;
import org.springframework.web.filter.OncePerRequestFilter;
import org.springframework.web.server.ResponseStatusException;

@Component
public class CloudIdentity extends OncePerRequestFilter {
    private static final String USER = "stardust.verified.user";
    private static final String REGISTERED = "stardust.verified.registered";
    private static final Set<String> WORKER_COMMANDS = Set.of("/v1/worker/claim", "/v1/worker/heartbeat",
            "/v1/worker/checkpoint", "/v1/worker/finish");
    @Value("${stardust.direct-workbench:false}") private boolean directWorkbench;
    private final byte[] serviceCredential;
    private final byte[] workerCredential;
    private final SupabaseClient supabase;
    private final ObjectMapper json;

    CloudIdentity(@Value("${STARDUST_BUSINESS_SECRET}") String secret,
                  @Value("${STARDUST_BUSINESS_WORKER_SECRET}") String workerSecret, SupabaseClient supabase, ObjectMapper json) {
        if (secret.length() < 32 || !secret.equals(secret.strip()) || workerSecret.length() < 32
                || !workerSecret.equals(workerSecret.strip()) || workerSecret.equals(secret)) {
            throw new IllegalStateException("A distinct business service credential is required");
        }
        serviceCredential = secret.getBytes(StandardCharsets.UTF_8);
        workerCredential = workerSecret.getBytes(StandardCharsets.UTF_8);
        this.supabase = supabase;
        this.json = json;
    }

    public static String token(String authorization) {
        if (authorization == null || !authorization.regionMatches(true, 0, "Bearer ", 0, 7)
                || authorization.length() <= 7 || authorization.length() > 16384) {
            throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "请先登录后继续。");
        }
        return authorization.substring(7).strip();
    }

    public static String userId() { return verifiedAttribute(USER); }
    public static String registeredAt() { return verifiedAttribute(REGISTERED); }

    private static String verifiedAttribute(String name) {
        var attrs = (ServletRequestAttributes) RequestContextHolder.currentRequestAttributes();
        var value = attrs.getRequest().getAttribute(name);
        if (!(value instanceof String text)) throw new ResponseStatusException(HttpStatus.UNAUTHORIZED);
        return text;
    }

    @Override protected void doFilterInternal(HttpServletRequest req, HttpServletResponse res, FilterChain chain)
            throws IOException, ServletException {
        res.setHeader("Cache-Control", "private, no-store");
        String path = req.getRequestURI();
        if ("/health".equals(path) && "GET".equals(req.getMethod())) {
            chain.doFilter(req, res);
            return;
        }
        if (directWorkbench && !path.startsWith("/v1/")) {
            if (publicWorkbenchRequest(req.getMethod(), path) || DirectAccountAuth.handlesOwnAuthentication(req.getMethod(), path)) {
                chain.doFilter(req, res);
                return;
            }
            if (!path.startsWith("/api/") || path.startsWith("/api/material/internal/")) {
                reject(res, 404, "未找到操作");
                return;
            }
            if (verifyUser(req, res)) chain.doFilter(req, res);
            return;
        }
        String supplied = req.getHeader("X-Stardust-Business");
        byte[] credential = supplied == null ? new byte[0] : supplied.getBytes(StandardCharsets.UTF_8);
        boolean worker = (WORKER_COMMANDS.contains(path)) && MessageDigest.isEqual(workerCredential, credential);
        if (!(worker || MessageDigest.isEqual(serviceCredential, credential))) {
            reject(res, 403, "服务身份无效");
            return;
        }
        if (!path.startsWith("/v1/") || !path.matches("/[a-zA-Z0-9/_-]+") || !"POST".equals(req.getMethod())) {
            reject(res, 404, "未找到操作");
            return;
        }
        if (path.startsWith("/v1/worker/")) {
            try {
                token(req.getHeader("Authorization"));
            } catch (ResponseStatusException e) {
                reject(res, 401, "缺少 Worker 凭据");
                return;
            }
        } else if (!path.startsWith("/v1/auth/")) {
            if (!verifyUser(req, res)) return;
        }
        chain.doFilter(req, res);
    }

    private static boolean publicWorkbenchRequest(String method, String path) {
        if ("GET".equals(method) || "HEAD".equals(method)) {
            return path.startsWith("/static/") || Set.of("/", "/student-intake", "/student-intake/local",
                    "/student-intake/local/rules", "/api/ping", "/api/health", "/api/config", "/api/skills",
                    "/api/skill-cards", "/api/models/preset", "/api/auth/proxy/settings").contains(path);
        }
        return "POST".equals(method) && Set.of("/api/auth/login", "/api/auth/signup", "/api/route",
                "/api/auth/proxy/token", "/api/auth/proxy/signup", "/api/auth/proxy/recover",
                "/api/auth/proxy/verify", "/api/pay/notify", "/api/pay/zhuankuai/paid",
                "/api/pay/zhuankuai/delivery", "/api/reviews/internal/tick", "/api/admin/configure-review-scheduler").contains(path);
    }

    private boolean verifyUser(HttpServletRequest req, HttpServletResponse res) throws IOException {
        try {
            var user = supabase.user(token(req.getHeader("Authorization")));
            String id = user.path("id").asText("");
            UUID.fromString(id);
            req.setAttribute(USER, id);
            req.setAttribute(REGISTERED, user.path("created_at").asText(""));
            return true;
        } catch (ResponseStatusException e) {
            reject(res, e.getStatusCode().value(), e.getReason());
        } catch (IllegalArgumentException e) {
            reject(res, 401, "无法确认登录用户。");
        }
        return false;
    }

    private void reject(HttpServletResponse res, int status, String detail) throws IOException {
        res.setStatus(status);
        res.setContentType("application/json;charset=UTF-8");
        json.writeValue(res.getOutputStream(), Map.of("detail", detail == null ? "服务请求失败" : detail));
    }
}
