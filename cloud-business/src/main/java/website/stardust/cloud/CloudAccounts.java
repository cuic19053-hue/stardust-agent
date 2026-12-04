package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.JsonNodeFactory;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.math.BigDecimal;
import java.math.RoundingMode;
import java.time.Instant;
import java.time.OffsetDateTime;
import java.time.format.DateTimeParseException;
import java.util.Map;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.server.ResponseStatusException;

@RestController
class CloudAccounts {
    // Same fixed cutoff as workbench_registration_trial and proposal.billing_policy.
    private static final Instant TRIAL_CUTOFF = Instant.parse("2026-10-18T08:51:47Z");
    private static final String WALLET_COLUMNS =
            "balance_micro_cny,total_credited_micro_cny,total_spent_micro_cny,free_chat_count";
    private static final String TRANSACTION_COLUMNS =
            "id,delta_micro_cny,balance_after_micro_cny,kind,reference_id,model,request_id,created_at";

    private final SupabaseClient client;

    CloudAccounts(SupabaseClient client) {
        this.client = client;
    }

    @PostMapping("/v1/accounts/balance")
    ObjectNode balance(@RequestHeader("Authorization") String authorization) {
        String token = CloudIdentity.token(authorization);
        String userId = CloudIdentity.userId();
        String owner = "eq." + userId;
        JsonNode wallets = client.get(token, "workbench_credit_wallets",
                Map.of("select", WALLET_COLUMNS, "user_id", owner, "limit", "1"));
        JsonNode transactions = client.get(token, "workbench_credit_transactions",
                Map.of("select", TRANSACTION_COLUMNS, "user_id", owner, "order", "created_at.desc", "limit", "20"));
        if (!wallets.isArray() || wallets.size() > 1 || !transactions.isArray()) {
            throw invalidLedger();
        }

        // Missing wallets have zero display values. Only the database signup trigger creates one.
        JsonNode wallet = wallets.get(0);
        long balance = units(wallet, "balance_micro_cny");
        long credited = units(wallet, "total_credited_micro_cny");
        long spent = units(wallet, "total_spent_micro_cny");
        long availableChats = units(wallet, "free_chat_count");
        boolean trial = wallet != null && balance == 0 && credited == 0 && spent == 0
                && registeredAfterCutoff(CloudIdentity.registeredAt());

        ObjectNode result = JsonNodeFactory.instance.objectNode();
        result.put("user_id", userId);
        result.put("credits", displayCredits(balance));
        result.put("total_credited", displayCredits(credited));
        result.put("total_consumed", displayCredits(spent));
        result.put("free_chats_remaining", trial ? Math.min(3, Math.max(0, availableChats)) : 0);
        result.put("billing_mode", trial ? "trial" : "credits");
        return result.set("transactions", transactions);
    }

    private static long units(JsonNode wallet, String field) {
        if (wallet == null) return 0;
        JsonNode value = wallet.path(field);
        if (!value.isIntegralNumber() || !value.canConvertToLong()) throw invalidLedger();
        return value.longValue();
    }

    private static ResponseStatusException invalidLedger() {
        return new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "云端积分账本尚未配置");
    }

    private static boolean registeredAfterCutoff(String registeredAt) {
        try {
            return OffsetDateTime.parse(registeredAt).toInstant().isAfter(TRIAL_CUTOFF);
        } catch (DateTimeParseException e) {
            return false;
        }
    }

    private static BigDecimal displayCredits(long microCny) {
        // Match Python round(units / 100_000, 4), including its binary64 midpoint behavior.
        return new BigDecimal(microCny / 100_000.0).setScale(4, RoundingMode.HALF_EVEN);
    }
}
