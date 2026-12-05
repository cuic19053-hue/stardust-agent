package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.Map;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.core.env.Environment;
import org.springframework.stereotype.Component;

@Component
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectBillingLedger {
    private final SupabaseClient db;
    private final SupabaseClient privileged;
    private final String capability;

    DirectBillingLedger(SupabaseClient db, Environment env, ObjectMapper json) {
        this.db = db;
        capability = env.getProperty("WORKBENCH_BACKEND_SECRET", "");
        String key = env.getProperty("SUPABASE_SERVICE_ROLE_KEY", "");
        privileged = key.isBlank() ? null : new SupabaseClient(json, env.getRequiredProperty("SUPABASE_URL"), key);
    }

    JsonNode payment(ObjectNode args) {
        if (privileged == null) throw SupabaseClient.unavailable();
        return receipt(privileged.rpc(privileged.publicKey(), "workbench_grant_payment_credits", args));
    }

    JsonNode userRpc(String jwt, String command, ObjectNode params) {
        if (!capability.isBlank())
            return receipt(db.rpc(jwt, "workbench_backend_" + command, params.deepCopy().put("p_server_secret", capability)));
        if (privileged == null) throw SupabaseClient.unavailable();
        if (command.equals("get_intent")) {
            JsonNode rows = privileged.get(privileged.publicKey(), "workbench_card_redemptions", Map.of(
                    "select","code_ciphertext,status", "user_id","eq." + params.path("p_user_id").asText(),
                    "id","eq." + params.path("p_intent_id").asText(), "limit","1"));
            if (rows.isArray() && rows.isEmpty()) return params.objectNode();
            return receipt(rows);
        }
        return receipt(privileged.rpc(privileged.publicKey(), "workbench_" + command, params));
    }

    private static JsonNode receipt(JsonNode node) {
        if (node != null && node.isArray() && node.size() == 1) node = node.get(0);
        if (node == null || !(node.isObject() || node.isNull())) throw SupabaseClient.unavailable();
        return node;
    }
}
