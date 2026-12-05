package website.stardust.cloud;

import com.fasterxml.jackson.databind.*;
import com.fasterxml.jackson.databind.node.ObjectNode;
import static website.stardust.cloud.DirectBillingBroker.Operation.*;
import jakarta.servlet.http.HttpServletRequest;
import java.io.IOException;
import java.math.BigDecimal;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.text.Normalizer;
import java.util.HexFormat;
import java.util.Locale;
import java.util.Map;
import java.util.regex.Pattern;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.server.ResponseStatusException;

@RestController
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectBilling {
    private final DirectBillingBroker broker;
    private final ObjectMapper json;
    private final CloudAccounts accounts;
    private final DirectBillingLedger ledger;
    private final DirectBillingSettings settings;
    private final DirectBillingReceipts receipts;
    private final SupabaseClient db;
    private static final Pattern VOUCHER = Pattern.compile("(?<![A-Z0-9])AGT1-(?:[0-9A-F]{8}-){3}[0-9A-F]{8}(?![A-Z0-9])");

    DirectBilling(ObjectMapper json, CloudAccounts accounts, DirectBillingLedger ledger, DirectBillingSettings settings,
            DirectBillingReceipts receipts, SupabaseClient db, DirectBillingBroker broker) {
        this.broker = broker;
        this.json = json;
        this.accounts = accounts;
        this.ledger = ledger;
        this.settings = settings;
        this.receipts = receipts;
        this.db = db;
    }

    @GetMapping("/api/user/balance")
    ResponseEntity<ObjectNode> balance(@RequestHeader("Authorization") String authorization, HttpServletRequest request) {
        if (broker.enabled() && !settings.enabled("BILLING_BACKGROUND_RECONCILIATION"))
            return broker.call(BALANCE, request);
        if (settings.presetEnabled() && !settings.enabled("BILLING_BACKGROUND_RECONCILIATION"))
            reconcilePending(CloudIdentity.token(authorization),CloudIdentity.userId());
        return ResponseEntity.ok(accounts.balance(authorization));
    }

    private void reconcilePending(String jwt, String owner) {
        JsonNode events = db.get(jwt,"workbench_usage_events",Map.of("select","request_id,model,api_key_id",
                "user_id","eq." + owner,"status","eq.reserved","order","created_at.asc","limit","20"));
        if (!events.isArray()) throw SupabaseClient.unavailable();
        long key = settings.keyId();
        for (JsonNode event : events) {
            if (!event.path("api_key_id").isIntegralNumber() || event.get("api_key_id").asLong() != key) continue;
            String id = event.path("request_id").asText("");
            try {
                ObjectNode receipt = receipts.inspect(id,key,1);
                if (!"confirmed".equals(receipt.path("status").asText()) || !event.path("model").equals(receipt.path("model"))) continue;
                ObjectNode args = json.createObjectNode().put("p_request_id",id);
                args.set("p_actual_micro_cny",receipt.required("actual_micro_cny"));
                args.set("p_provider_request_id",receipt.required("provider_request_id"));
                ledger.userRpc(jwt,"settle_usage",args);
            } catch (ResponseStatusException | IllegalArgumentException e) {
                // The original durable hold is retried by the next read or the leased worker.
                org.slf4j.LoggerFactory.getLogger(DirectBilling.class).warn("Wallet reconciliation deferred");
            }
        }
    }

    @PostMapping("/api/pay/card-fingerprint")
    Map<String,String> fingerprint(@RequestBody ObjectNode body) {
        CloudIdentity.userId();
        return Map.of("fingerprint", voucherHash(DirectAccountAuth.field(body, "code", 1, 512)));
    }

    static String voucherHash(String text) {
        String normalized = Normalizer.normalize(text, Normalizer.Form.NFKC).toUpperCase(Locale.ROOT);
        String code = normalized.replaceAll("(?U)\\s+", "");
        if (!VOUCHER.matcher(code).matches()) {
            var match = VOUCHER.matcher(normalized);
            if (!match.find()) throw invalidVoucher();
            code = match.group();
            if (match.find()) throw invalidVoucher();
        }
        try {
            return HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(
                    ("workbench-voucher-v1:" + code).getBytes(StandardCharsets.US_ASCII)));
        } catch (GeneralSecurityException e) { throw new IllegalStateException(e); }
    }

    private static ResponseStatusException invalidVoucher() {
        return new ResponseStatusException(HttpStatus.BAD_REQUEST, "请粘贴一张 AGT1- 开头的工作台专用卡密；若店铺发放的不是此格式，请保留订单联系店铺。");
    }

    @PostMapping("/api/pay/create")
    void create(@RequestBody ObjectNode body) {
        if (!body.path("plan_id").isTextual() || !body.path("pay_type").asText("alipay").matches("alipay|wxpay"))
            throw new ResponseStatusException(HttpStatus.UNPROCESSABLE_ENTITY, "订单参数无效");
        throw new ResponseStatusException(HttpStatus.GONE, "已切换为卡密兑换，直接支付接口已关闭");
    }

    @GetMapping("/api/pay/orders/{orderId}")
    void order() { throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "云端支付账本尚未接通"); }

    @PostMapping("/api/pay/notify")
    ResponseEntity<ObjectNode> notify(HttpServletRequest request) throws IOException {
        boolean sealed = broker.enabled();
        String secret = sealed ? "" : settings.value("SUB2_PAYMENT_WEBHOOK_SECRET");
        if (!sealed && secret.isEmpty()) throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "付款回调尚未配置");
        byte[] body = request.getInputStream().readNBytes(65537);
        if (body.length > 65536) throw new ResponseStatusException(HttpStatus.PAYLOAD_TOO_LARGE, "请求过大");
        if (sealed) return broker.exchange(NOTIFY, request, Map.of(), body);
        String signature = request.getHeader("X-Sub2-Payment-Signature");
        String supplied = signature == null ? "" : signature.strip().toLowerCase(Locale.ROOT).replaceFirst("^sha256=", "");
        if (!supplied.matches("[0-9a-f]{64}") || !MessageDigest.isEqual(
                HexFormat.of().parseHex(supplied), hmac(secret.getBytes(StandardCharsets.UTF_8), body)))
            throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "付款回调签名无效");
        JsonNode event;
        try {
            event = json.reader().with(DeserializationFeature.USE_BIG_DECIMAL_FOR_FLOATS,
                    DeserializationFeature.FAIL_ON_TRAILING_TOKENS).readTree(body);
        } catch (IOException e) { throw invalidEvent(); }
        if (event == null || !event.isObject() || !"paid".equals(event.path("status").asText())
                || event.has("currency") && !"CNY".equals(event.get("currency").asText())
                || !event.path("event_id").isTextual() || !event.path("workbench_user_id").isTextual()) throw invalidEvent();
        String owner = event.path("workbench_user_id").textValue();
        String id = event.path("event_id").textValue();
        if (!owner.matches("(?i)[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}") || id.strip().length() < 8 || id.length() > 160)
            throw invalidEvent();
        String configured = settings.value("SUB2_PAYMENT_MAX_CNY");
        BigDecimal maximum;
        try { maximum = new BigDecimal(configured.isEmpty() ? "10000" : configured); }
        catch (NumberFormatException e) { throw SupabaseClient.unavailable(); }
        long micro;
        try {
            BigDecimal amount = new BigDecimal(event.path("amount_cny").asText());
            if (amount.signum() <= 0 || amount.compareTo(maximum) > 0 || amount.stripTrailingZeros().scale() > 6)
                throw invalidEvent();
            micro = amount.movePointRight(6).longValueExact();
        } catch (NumberFormatException | ArithmeticException e) { throw invalidEvent(); }
        JsonNode receipt = ledger.payment(json.createObjectNode().put("p_user_id", owner)
                .put("p_event_id", id).put("p_amount_micro_cny", micro));
        if (!receipt.path("duplicate").isBoolean()) throw SupabaseClient.unavailable();
        return ResponseEntity.ok(json.createObjectNode().put("success", true).put("duplicate", receipt.get("duplicate").booleanValue())
                .put("workbench_user_id", owner).put("credits_added", credits(units(receipt, "credited_micro_cny")))
                .put("balance", credits(units(receipt, "balance_micro_cny"))));
    }

    static long units(JsonNode object, String field) {
        JsonNode node = object.path(field);
        if (!node.isIntegralNumber() || !node.canConvertToLong()) throw SupabaseClient.unavailable();
        return node.longValue();
    }

    static BigDecimal credits(long micro) {
        return new BigDecimal(micro / 100000.0).setScale(4, java.math.RoundingMode.HALF_EVEN);
    }

    static byte[] hmac(byte[] key, byte[] bytes) {
        try {
            Mac mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(key, "HmacSHA256"));
            return mac.doFinal(bytes);
        } catch (GeneralSecurityException e) { throw new IllegalStateException(e); }
    }

    private static ResponseStatusException invalidEvent() {
        return new ResponseStatusException(HttpStatus.BAD_REQUEST, "付款回调内容或金额无效");
    }
}
