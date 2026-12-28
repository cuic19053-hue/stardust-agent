package website.stardust.cloud;

import static website.stardust.cloud.CloudTasksInput.*;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.JsonNodeFactory;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.util.HexFormat;
import java.util.TreeMap;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.server.ResponseStatusException;

/** User-session metering. Only the Python inference service attests usage and definite failures. */
@RestController
@RequestMapping("/v1/accounts/meter")
class CloudUserMeter {
    private final SupabaseClient db;
    private final String capability;
    private final SecretKeySpec relayKey;

    CloudUserMeter(SupabaseClient db, @Value("${STARDUST_JAVA_SUBMISSION_SECRET}") String capability,
                   @Value("${STARDUST_BUSINESS_SECRET}") String primary) {
        this.db = db;
        this.capability = capability;
        this.relayKey = new SecretKeySpec(primary.getBytes(StandardCharsets.UTF_8), "HmacSHA256");
    }

    @PostMapping("/{action:consume-trial|refund-trial|reserve|settle|refund|switch}")
    JsonNode meter(@PathVariable String action, @RequestHeader("Authorization") String authorization,
                   @RequestBody ObjectNode args) {
        String owner = CloudIdentity.userId();
        ObjectNode params = JsonNodeFactory.instance.objectNode().put("p_server_secret", capability);
        boolean finishTrial = action.equals("consume-trial") && args.has("stage");
        String rpc = switch (action) {
            case "consume-trial", "refund-trial" -> {
                if (finishTrial) {
                    fields(args, "proof", "operation_id", "stage");
                    match(args, "stage", "done");
                    params.put("p_operation_id", match(args, "operation_id", "[a-f0-9]{32}"));
                    yield "workbench_membership_finish_trial";
                }
                fields(args, "proof", "operation_id");
                params.put("p_operation_id", match(args, "operation_id", "[a-f0-9]{32}"))
                        .put("p_refund", action.equals("refund-trial"));
                yield "workbench_java_trial";
            }
            case "reserve" -> {
                fields(args, "proof", "request_id", "api_key_id", "model", "reserved_micro_cny", "project_id");
                String model = match(args, "model", "deepseek-v4(?:\\.1)?-flash|gpt-image-2");
                long hold = model.equals("gpt-image-2") ? 2_000_000 : 200_000;
                require(number(args, "reserved_micro_cny", 1) == hold);
                params.put("p_api_key_id", number(args, "api_key_id", 1))
                        .put("p_request_id", match(args, "request_id", "o2x1_[a-f0-9]{32}"));
                if (args.has("project_id")) {
                    params.put("p_project_id", match(args, "project_id", "[a-f0-9]{32}"));
                    if (model.equals("gpt-image-2")) yield "workbench_reserve_project_image";
                    params.put("p_model", model);
                    yield "workbench_reserve_project_text";
                }
                params.put("p_user_id", owner).put("p_model", model).put("p_reserved_micro_cny", hold);
                yield "workbench_backend_reserve_usage";
            }
            case "settle" -> {
                fields(args, "proof", "request_id", "actual_micro_cny", "provider_request_id");
                params.put("p_request_id", match(args, "request_id", CloudWorker.USAGE_ID))
                        .put("p_actual_micro_cny", number(args, "actual_micro_cny", 0))
                        .put("p_provider_request_id", match(args, "provider_request_id", "[a-zA-Z0-9_-]{1,128}"));
                yield "workbench_backend_settle_usage";
            }
            case "refund" -> {
                fields(args, "proof", "request_id", "reason");
                params.put("p_request_id", match(args, "request_id", CloudWorker.USAGE_ID))
                        .put("p_reason", match(args, "reason", "provider_failed|interaction_log_unavailable|provider_error"));
                yield "workbench_backend_refund_usage";
            }
            case "switch" -> {
                fields(args, "proof", "request_id", "api_key_id");
                params.put("p_owner", owner).put("p_request", match(args, "request_id", CloudWorker.USAGE_ID))
                        .put("p_key", number(args, "api_key_id", 1))
                        .put("p_kind", "").put("p_job", "").put("p_lease", "");
                yield "workbench_switch_to_direct";
            }
            default -> throw new ResponseStatusException(HttpStatus.NOT_FOUND);
        };

        verifyDecision(action, owner, args);
        JsonNode result;
        try {
            result = db.rpc(CloudIdentity.token(authorization), rpc, params);
        } catch (ResponseStatusException e) {
            if (action.equals("reserve") && e.getStatusCode().value() == 409 && "可用积分不足".equals(e.getReason()))
                throw new ResponseStatusException(HttpStatus.PAYMENT_REQUIRED, "可用积分不足");
            throw e;
        }
        if (result == null) throw SupabaseClient.unavailable();
        if (action.equals("settle") && result.isArray() && result.size() == 1) result = result.get(0);
        boolean confirmed = switch (action) {
            case "consume-trial", "refund-trial" -> finishTrial ? result.isBoolean()
                    : result.isIntegralNumber() && result.canConvertToInt()
                    && result.intValue() >= (action.equals("consume-trial") ? -1 : 0) && result.intValue() <= 3;
            case "switch" -> result.isBoolean();
            case "reserve" -> {
                // Replaying a reservation can never authorize another provider call.
                if (result.path("duplicate").isBoolean() && result.get("duplicate").booleanValue())
                    throw new ResponseStatusException(HttpStatus.CONFLICT, "模型请求已有预留记录");
                yield result.path("duplicate").isBoolean() && "reserved".equals(result.path("status").asText());
            }
            case "settle" -> settlementConfirmed(result, args);
            case "refund" -> "refunded".equals(result.path("status").asText());
            default -> false;
        };
        if (!confirmed) throw SupabaseClient.unavailable();
        return result;
    }

    private static boolean settlementConfirmed(JsonNode result, ObjectNode args) {
        if (!result.isObject() || !result.path("duplicate").isBoolean()) return false;
        // Older settled receipts contain the wallet balance only. Validate
        // echoed identifiers and amounts when a database version supplies them.
        for (String key : new String[]{"request_id", "provider_request_id"}) {
            if (result.has(key) && !args.get(key).equals(result.get(key))) return false;
        }
        JsonNode actual = result.path("actual_micro_cny");
        if (!actual.isMissingNode() && (!units(actual) || actual.longValue() != args.get("actual_micro_cny").longValue()))
            return false;
        JsonNode reserve = result.path("reserved_micro_cny");
        if (!reserve.isMissingNode() && !units(reserve)) return false;
        return switch (result.path("status").asText()) {
            case "settled" -> units(result.path("balance_micro_cny"))
                    && (reserve.isMissingNode() || reserve.longValue() >= args.get("actual_micro_cny").longValue());
            case "needs_review" -> units(actual) && units(reserve) && reserve.longValue() > 0
                    && actual.longValue() > reserve.longValue();
            default -> false;
        };
    }

    private static boolean units(JsonNode value) {
        return value.isIntegralNumber() && value.canConvertToLong() && value.longValue() >= 0;
    }

    private void verifyDecision(String action, String owner, ObjectNode args) {
        String proof = match(args, "proof", "[a-f0-9]{64}");
        var signed = new TreeMap<String, String>();
        args.fields().forEachRemaining(field -> {
            if (!field.getKey().equals("proof")) signed.put(field.getKey(), field.getValue().asText());
        });
        // Each accepted field is an integer or a bounded single-line ASCII identifier.
        var message = new StringBuilder("user-meter-v1\n").append(action).append('\n').append(owner);
        signed.forEach((key, value) -> message.append('\n').append(key).append('=').append(value));
        try {
            Mac mac = Mac.getInstance("HmacSHA256");
            mac.init(relayKey);
            if (!MessageDigest.isEqual(mac.doFinal(message.toString().getBytes(StandardCharsets.UTF_8)),
                    HexFormat.of().parseHex(proof))) throw new ResponseStatusException(HttpStatus.FORBIDDEN);
        } catch (GeneralSecurityException e) {
            throw SupabaseClient.unavailable();
        }
    }
}
