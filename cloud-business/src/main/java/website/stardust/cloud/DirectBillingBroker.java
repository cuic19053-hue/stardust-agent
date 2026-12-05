package website.stardust.cloud;

import com.fasterxml.jackson.databind.node.ObjectNode;
import jakarta.servlet.http.HttpServletRequest;
import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ResponseStatusException;

/** Fixed legacy operations whose original handler must verify the caller's own credentials. */
@Component
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectBillingBroker {
    enum Operation {
        REDEEM("POST", "billing-redeem", "Authorization"),
        BALANCE("GET", "billing-balance", "Authorization"),
        NOTIFY("POST", "billing-payment-notify", "X-Sub2-Payment-Signature"),
        PROFIT("GET", "billing-profit-summary", "Authorization", "X-Admin-Token"),
        DETAILS("GET", "billing-usage-details", "Authorization", "X-Admin-Token"),
        HEALTH("GET", "billing-provider-health", "X-Admin-Token"),
        INSPECT("POST", "billing-provider-usage", "X-Billing-Probe-Token"),
        CONFIGURE("POST", "billing-configure-reconcile", "X-Billing-Probe-Token"),
        RECONCILE("POST", "billing-reconcile", "X-Billing-Probe-Token", "X-Billing-Scheduler-Mode",
                  "X-Billing-Scheduler-Timestamp", "X-Billing-Scheduler-Signature");

        final String method;
        final String path;
        final List<String> headers;

        Operation(String method, String name, String... headers) {
            this.method = method;
            this.path = "/internal/direct/business/" + name;
            this.headers = List.of(headers);
        }
    }

    /** The shared engine client pins the origin, authenticates the service, and preserves status and JSON. */
    interface Transport {
        ResponseEntity<ObjectNode> exchange(Operation operation, Map<String,String> headers,
                                            Map<String,String> query, byte[] body);
    }

    private final DirectEngine engine;

    DirectBillingBroker(DirectEngine engine) {
        this.engine = engine;
    }

    boolean enabled() { return engine.brokerEnabled(); }

    ResponseEntity<ObjectNode> call(Operation op, HttpServletRequest request) {
        return exchange(op, request, Map.of(), null);
    }

    ResponseEntity<ObjectNode> json(Operation op, HttpServletRequest request, ObjectNode body) {
        return exchange(op, request, Map.of(), body.toString().getBytes(StandardCharsets.UTF_8));
    }

    ResponseEntity<ObjectNode> exchange(Operation op, HttpServletRequest request, Map<String,String> query, byte[] body) {
        if (!enabled() || !op.method.equals(request.getMethod())) throw SupabaseClient.unavailable();
        Map<String,String> headers = new HashMap<>();
        for (String name : op.headers) {
            String value = request.getHeader(name);
            if (value != null && !value.isBlank()) headers.put(name, value);
        }
        if (op.headers.contains("Authorization")) {
            CloudIdentity.token(headers.get("Authorization"));
            CloudIdentity.userId(); // verified request attribute from the Java session filter
        }
        if (op == Operation.RECONCILE) {
            if (!headers.containsKey("X-Billing-Probe-Token") && !(headers.containsKey("X-Billing-Scheduler-Timestamp")
                    && headers.containsKey("X-Billing-Scheduler-Signature"))) throw forbidden();
        } else if (!headers.keySet().containsAll(op.headers)) {
            if (op == Operation.NOTIFY) throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "付款回调签名无效");
            throw forbidden();
        }
        if (!query.keySet().containsAll(request.getParameterMap().keySet()))
            throw new ResponseStatusException(HttpStatus.UNPROCESSABLE_ENTITY, "业务请求参数无效");
        var reply = engine.exchange(op, Map.copyOf(headers), query, body);
        // Only the status and JSON belong to the public contract, never engine headers.
        return ResponseEntity.status(reply.getStatusCode()).body(reply.getBody());
    }

    private static ResponseStatusException forbidden() {
        return new ResponseStatusException(HttpStatus.FORBIDDEN, "无权执行此操作");
    }
}
