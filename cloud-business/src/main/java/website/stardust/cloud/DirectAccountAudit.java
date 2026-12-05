package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import jakarta.servlet.*;
import jakarta.servlet.http.*;
import java.io.IOException;
import java.time.Duration;
import java.time.Instant;
import java.util.Set;
import java.util.UUID;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.core.Ordered;
import org.springframework.core.annotation.Order;
import org.springframework.stereotype.Component;
import org.springframework.web.filter.OncePerRequestFilter;
import static com.fasterxml.jackson.databind.node.JsonNodeFactory.instance;

/** Matches the content-free auth.operation / billing.recharge events in the existing audit store. */
@Component
@Order(Ordered.HIGHEST_PRECEDENCE + 10)
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectAccountAudit extends OncePerRequestFilter {
    static final String AUTH_OWNER = "stardust.direct.auth.owner";
    private static final Logger log = LoggerFactory.getLogger(DirectAccountAudit.class);
    private final DirectBillingSettings settings;
    private final SupabaseClient db;

    DirectAccountAudit(DirectBillingSettings settings, SupabaseClient db) {
        this.settings = settings;
        this.db = db;
    }

    @Override protected boolean shouldNotFilter(HttpServletRequest request) {
        if (!settings.enabled("OBSERVABILITY_ENABLED") || !"POST".equals(request.getMethod())) return true;
        String path = request.getRequestURI();
        return !(path.startsWith("/api/pay/") || path.startsWith("/api/auth/") || path.startsWith("/auth/v1/"));
    }

    @Override protected void doFilterInternal(HttpServletRequest req,HttpServletResponse res,FilterChain chain)
            throws IOException,ServletException {
        String trace = UUID.randomUUID().toString().replace("-", "");
        String kind = req.getRequestURI().startsWith("/api/pay/") ? "billing.recharge" : "auth.operation";
        long start = System.nanoTime();
        ObjectNode received = event(trace,kind,"received","started");
        res.setHeader("X-Request-ID",trace);
        res.setHeader("X-Trace-ID",trace);
        var reply = new HttpServletResponseWrapper(res) {
            @Override public void setStatus(int status) {
                if (status >= 400) setHeader("X-Support-ID",trace);
                super.setStatus(status);
            }
            @Override public void sendError(int status,String message) throws IOException {
                setHeader("X-Support-ID",trace);
                super.sendError(status,message);
            }
            @Override public void sendError(int status) throws IOException {
                setHeader("X-Support-ID",trace);
                super.sendError(status);
            }
        };
        boolean complete = false;
        try {
            chain.doFilter(req,reply);
            complete = true;
        } finally {
            int status = complete ? reply.getStatus() : 500;
            ObjectNode finished = event(trace,kind,complete ? "response_returned" : "response_interrupted",status < 400 ? "completed" : "failed")
                    .put("http_status",status).put("duration_ms",(System.nanoTime() - start) / 1_000_000)
                    .put("level",status >= 500 ? "error" : status >= 400 ? "warning" : "info");
            Object owner = req.getAttribute("stardust.verified.user");
            if (owner == null) owner = req.getAttribute(AUTH_OWNER);
            if (owner instanceof String id && id.matches("(?i)[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")) {
                received.put("owner_id",id);
                finished.put("owner_id",id);
            }
            ObjectNode args = instance.objectNode();
            args.putArray("events").add(received).add(finished);
            try {
                ObjectNode params = instance.objectNode().put("p_key",settings.value("OBSERVABILITY_WRITE_KEY")).put("p_action","append");
                params.set("p_args",args);
                JsonNode result = db.rpc(db.publicKey(),"observability_api",params,Duration.ofSeconds(3));
                if (result == null || result.path("written").asInt() != 2) log.warn("Account audit persistence gap {}",args);
            } catch (RuntimeException e) {
                log.warn("Account audit unavailable {}",args);
            }
        }
    }

    private ObjectNode event(String trace,String kind,String stage,String status) {
        String version = settings.value("VERCEL_GIT_COMMIT_SHA");
        if (version.isEmpty()) version = settings.value("APP_VERSION");
        String env = settings.value("VERCEL_ENV");
        return instance.objectNode().put("event_id",UUID.randomUUID().toString()).put("trace_id",trace)
                .put("http_request_id",trace).put("occurred_at",Instant.now().toString()).put("event",kind)
                .put("stage",stage).put("status",status).put("level","info")
                .put("version",version.matches("[a-f0-9]{7,40}") ? version : "unknown")
                .put("environment",Set.of("production","preview","local","test").contains(env) ? env : "local");
    }
}
