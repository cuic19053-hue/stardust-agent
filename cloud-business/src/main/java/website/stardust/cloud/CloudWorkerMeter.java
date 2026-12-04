package website.stardust.cloud;

import static website.stardust.cloud.CloudTasksInput.*;
import static website.stardust.cloud.CloudWorker.*;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.util.HexFormat;
import java.util.Set;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.HttpStatus;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ResponseStatusException;

@Component
class CloudWorkerMeter {
    private final SupabaseClient client;
    private final String relaySecret;
    private final CloudDatabaseBroker broker;

    CloudWorkerMeter(SupabaseClient client, CloudDatabaseBroker broker,
                    @Value("${STARDUST_BUSINESS_SECRET}") String relaySecret) {
        this.client = client;
        this.broker = broker;
        this.relaySecret = relaySecret;
    }

    JsonNode decide(String secret, String action, ObjectNode args) {
        lease(args);
        String request = match(args, "request_id", USAGE_ID);
        String[] signedFields = switch (action) {
            case "reserve" -> {
                fields(args, "id", "lease", "request_id", "model", "api_key_id", "proof");
                match(args, "model", "deepseek-v4-flash|gpt-image-2");
                require(request.startsWith("o2x1_"));
                number(args, "api_key_id", 1);
                yield new String[]{"model", "api_key_id"};
            }
            case "settle" -> {
                fields(args, "id", "lease", "request_id", "amount", "provider_id", "proof");
                number(args, "amount", 0);
                match(args, "provider_id", "[a-zA-Z0-9_-]{1,128}");
                yield new String[]{"amount", "provider_id"};
            }
            case "refund" -> {
                fields(args, "id", "lease", "request_id", "reason", "proof");
                match(args, "reason", "provider_failed|interaction_log_unavailable|provider_error");
                yield new String[]{"reason"};
            }
            case "switch" -> {
                fields(args, "id", "lease", "request_id", "api_key_id", "proof");
                number(args, "api_key_id", 1);
                yield new String[]{"api_key_id"};
            }
            default -> throw new ResponseStatusException(HttpStatus.NOT_FOUND);
        };
        // The inference relay, not the document worker, inspected the provider receipt.
        // Bind its decision to the exact job, lease, usage ID and monetary fields.
        verifyRelay(action, args, signedFields);
        ObjectNode dbArgs = args.deepCopy();
        dbArgs.remove("proof");
        if (action.equals("reserve") || action.equals("switch")) {
            JsonNode context = client.rpc(client.publicKey(), "material_worker_context", scoped(secret, args));
            JsonNode payload = context == null ? JSON.nullNode() : context.path("payload");
            if (!payload.path("paid").isBoolean() || !payload.path("paid").booleanValue()
                    || !payload.path("platform").isBoolean() || !payload.path("platform").booleanValue())
                throw new ResponseStatusException(HttpStatus.FORBIDDEN, "Platform billing not authorized");
            boolean image = "figure".equals(context.path("kind").asText()) &&
                "gpt".equals(payload.path("spec").path("renderer").asText());
            boolean text = Set.of("section", "outline", "plan").contains(context.path("kind").asText());
            if (action.equals("switch")) {
                require(text);
                ObjectNode switchArgs = dbArgs.deepCopy();
                switchArgs.put("owner_id", context.path("owner_id").asText());
                return broker.switchHold(secret, switchArgs);
            }
            require(image && "gpt-image-2".equals(args.path("model").asText()) ||
                text && "deepseek-v4-flash".equals(args.path("model").asText()));
        }
        // The final mutation checks the lease, call budget and request membership while holding the row lock.
        JsonNode result;
        try {
            if (action.equals("reserve")) {
                ObjectNode params = JSON.objectNode().put("p_secret", secret);
                params.set("p_args", dbArgs);
                result = client.rpc(client.publicKey(), "material_worker_reserve_once", params);
            } else {
                result = queue(client, secret, action, dbArgs);
            }
        } catch (ResponseStatusException e) {
            if (action.equals("reserve") && e.getStatusCode().value() == 409 && "可用积分不足".equals(e.getReason()))
                throw new ResponseStatusException(HttpStatus.PAYMENT_REQUIRED, "积分不足");
            throw e;
        }
        String status = result == null ? "" : result.path("status").asText();
        if (action.equals("reserve") && (!status.equals("reserved") || !result.path("duplicate").isBoolean()
                || result.get("duplicate").booleanValue()))
            throw new ResponseStatusException(HttpStatus.CONFLICT, "New reservation unconfirmed");
        if (action.equals("settle") && !Set.of("settled", "needs_review").contains(status)
                || action.equals("refund") && !status.equals("refunded"))
            throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Billing result unconfirmed");
        return JSON.objectNode().put("status", status).put("duplicate", result.path("duplicate").asBoolean());
    }

    private void verifyRelay(String action, ObjectNode args, String[] names) {
        if (relaySecret.length() < 32) throw SupabaseClient.unavailable();
        String supplied = match(args, "proof", "[a-f0-9]{64}");
        StringBuilder data = new StringBuilder("material-meter-v1\n").append(action);
        for (String field : new String[]{"id", "lease", "request_id"}) data.append('\n').append(args.get(field).asText());
        for (String field : names) data.append('\n').append(args.get(field).asText());
        try {
            Mac mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(relaySecret.getBytes(StandardCharsets.UTF_8), "HmacSHA256"));
            if (!MessageDigest.isEqual(mac.doFinal(data.toString().getBytes(StandardCharsets.UTF_8)),
                    HexFormat.of().parseHex(supplied))) throw new ResponseStatusException(HttpStatus.FORBIDDEN);
        } catch (GeneralSecurityException e) {
            throw SupabaseClient.unavailable();
        }
    }
}
