package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.math.BigDecimal;
import java.math.RoundingMode;
import java.net.URI;
import java.util.HashSet;
import java.util.Set;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.core.env.Environment;
import org.springframework.stereotype.Component;

@Component
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
public class DirectBillingSettings {
    private final Environment env;

    DirectBillingSettings(Environment env) { this.env = env; }

    String value(String name) { return env.getProperty(name, ""); }

    boolean enabled(String name) { return "true".equalsIgnoreCase(value(name)); }

    private boolean ledger() {
        return !value("WORKBENCH_BACKEND_SECRET").isBlank() || !value("SUPABASE_SERVICE_ROLE_KEY").isBlank();
    }

    private boolean login() {
        return !value("WOPALLY_SERVICE_ACCESS_TOKEN").isBlank()
                || !value("WOPALLY_SERVICE_EMAIL").isBlank() && !value("WOPALLY_SERVICE_PASSWORD").isEmpty();
    }

    private boolean redemptionConfigured() {
        return enabled("WOPALLY_REDEEM_API_VERIFIED") && !value("WOPALLY_CARD_SHOP_URL").isBlank()
                && !value("WORKBENCH_REDEEM_ENCRYPTION_KEY").isBlank()
                && value("WOPALLY_CARD_REDEEM_PATH").strip().startsWith("/")
                && value("WOPALLY_CARD_REDEEM_HISTORY_PATH").strip().startsWith("/") && ledger();
    }

    Set<BigDecimal> cardValues() {
        Set<BigDecimal> result = new HashSet<>();
        for (String item : value("WOPALLY_ALLOWED_CARD_VALUES_CNY").split(",")) {
            try {
                BigDecimal face = new BigDecimal(item.strip()).setScale(6, RoundingMode.HALF_EVEN);
                if (face.signum() > 0) result.add(face);
            } catch (NumberFormatException ignored) { }
        }
        return result;
    }

    boolean providerCardEnabled() {
        return enabled("WORKBENCH_CARD_REDEMPTION_APPROVED") && !enabled("WORKBENCH_CARD_REDEMPTION_PAUSED")
                && redemptionConfigured() && login() && !cardValues().isEmpty();
    }

    public boolean cardRedemptionEnabled() {
        // The original /api/config advertises the union for the single redemption form.
        return providerCardEnabled() || voucherRedemptionEnabled();
    }

    public boolean voucherRedemptionEnabled() {
        return enabled("WORKBENCH_VOUCHERS_APPROVED") && "false".equalsIgnoreCase(value("WORKBENCH_VOUCHERS_PAUSED"))
                && redemptionConfigured() && !value("WOPALLY_SERVICE_USER_ID").isBlank() && presetEnabled();
    }

    public boolean presetEnabled() {
        return enabled("WORKBENCH_MODEL_BUNDLE_READY") && "false".equalsIgnoreCase(value("WORKBENCH_MODEL_BUNDLE_PAUSED"))
                && !value("WOPALLY_WORKBENCH_API_KEY").isBlank() && login() && ledger()
                && keyId() > 0
                && https(value("WOPALLY_MODEL_BASE_URL"));
    }

    void publicRedemptionSettings(ObjectNode settings, JsonNode sealed) {
        boolean voucher = sealed == null ? voucherRedemptionEnabled() : sealed.path("voucher_redemption_enabled").booleanValue();
        boolean card = sealed == null ? cardRedemptionEnabled() : sealed.path("card_redemption_enabled").booleanValue();
        String shop = sealed == null ? cardShopUrl() : sealed.path("card_shop_url").asText("");
        settings.put("card_redemption_enabled", card || voucher).put("voucher_redemption_enabled", voucher)
                .put("card_shop_url", (card || voucher) && https(shop) ? shop : "");
    }

    public String cardShopUrl() {
        String url = value("WOPALLY_CARD_SHOP_URL").strip();
        return cardRedemptionEnabled() && enabled("WORKBENCH_SHOW_SHOP_LINK") && https(url) ? url : "";
    }

    long keyId() {
        String key = value("WOPALLY_WORKBENCH_API_KEY_ID");
        if (!key.matches("[0-9]+")) return 0;
        try { return Long.parseLong(key); }
        catch (NumberFormatException e) { return 0; }
    }

    private static boolean https(String value) {
        try {
            URI url = URI.create(value);
            return "https".equalsIgnoreCase(url.getScheme()) && url.getHost() != null && url.getUserInfo() == null;
        } catch (IllegalArgumentException e) {
            return false;
        }
    }
}
