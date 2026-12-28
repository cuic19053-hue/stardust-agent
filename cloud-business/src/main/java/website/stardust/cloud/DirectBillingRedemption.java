package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import static website.stardust.cloud.DirectBillingBroker.Operation.*;
import jakarta.servlet.http.HttpServletRequest;
import java.math.BigDecimal;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.SecureRandom;
import java.util.Arrays;
import java.util.Base64;
import java.util.HexFormat;
import java.util.Locale;
import javax.crypto.Cipher;
import javax.crypto.spec.GCMParameterSpec;
import javax.crypto.spec.SecretKeySpec;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.*;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.server.ResponseStatusException;
import static com.fasterxml.jackson.databind.node.JsonNodeFactory.instance;

@RestController
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectBillingRedemption {
    private final DirectBillingBroker broker;
    private final DirectBillingSettings settings;
    private final DirectBillingLedger ledger;
    private final DirectBillingProvider provider;
    private final CloudAccounts accounts;
    private final SecureRandom random = new SecureRandom();
    @org.springframework.beans.factory.annotation.Value("${MEMBERSHIP_CHECKOUT_ENABLED:false}")
    private boolean membershipCheckout;

    DirectBillingRedemption(DirectBillingSettings settings, DirectBillingLedger ledger, DirectBillingProvider provider, CloudAccounts accounts, DirectBillingBroker broker) {
        this.broker = broker;
        this.settings = settings;
        this.ledger = ledger;
        this.provider = provider;
        this.accounts = accounts;
    }

    @PostMapping("/api/pay/redeem")
    ResponseEntity<ObjectNode> redeem(@RequestHeader("Authorization") String authorization, @RequestBody ObjectNode body, HttpServletRequest request) {
        if (membershipCheckout)
            throw new ResponseStatusException(HttpStatus.GONE, "请在购买与兑换页面使用项目兑换卡。");
        String jwt = CloudIdentity.token(authorization), owner = CloudIdentity.userId();
        String input = DirectAccountAuth.field(body, "code", 1, 512);
        boolean paired = input.toUpperCase(Locale.ROOT).contains("AGT1-");
        if (broker.enabled()) {
            CloudTasksInput.fields(body, "code");
            if (paired) DirectBilling.voucherHash(input);
            return broker.json(REDEEM, request, instance.objectNode().put("code", input));
        }
        String digest, code, encrypted;
        long expectedMicro = 0;
        if (paired) {
            digest = DirectBilling.voucherHash(input);
            if (!settings.voucherRedemptionEnabled())
                throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "工作台卡密尚未启用");
            JsonNode voucher = ledger.userRpc(jwt, "lookup_paired_voucher", instance.objectNode().put("p_code_hash", "\\x" + digest));
            if ("redeemed".equals(voucher.path("status").asText())) {
                // Accept the old payload only until the database rollout finishes.
                boolean mine = voucher.has("redeemed_by_me")
                        ? voucher.path("redeemed_by_me").isBoolean() && voucher.get("redeemed_by_me").booleanValue()
                        : owner.equals(voucher.path("redeemed_by").asText());
                if (voucher.path("redeemed_by_me").isNull()) {
                    // Service-role requests have no auth.uid(). A null ciphertext only reads the owner's intent.
                    JsonNode prior = ledger.userRpc(jwt, "begin_card_redemption", instance.objectNode()
                            .put("p_user_id", owner).put("p_code_hash", "\\x" + digest).putNull("p_code_ciphertext"));
                    mine = "credited".equals(prior.path("status").asText());
                }
                if (!mine)
                    throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "卡密已被其他用户兑换。");
                return credited(authorization);
            }
            if (!"active".equals(voucher.path("status").asText())) throw SupabaseClient.unavailable();
            expectedMicro = DirectBilling.units(voucher, "face_value_micro_cny");
            encrypted = voucher.path("provider_code_ciphertext").asText();
            code = decrypt(encrypted);
        } else {
            if (!settings.providerCardEnabled())
                throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "该卡密暂不能在工作台兑换；请核对店铺发放内容并保留付款订单。");
            code = input.replaceAll("(?U)\\s+", "");
            if (code.length() < 8 || code.length() > 128) throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "卡密格式无效");
            byte[] digestKey = DirectBilling.hmac(key(), utf8("workbench-card-code-digest-v1"));
            digest = HexFormat.of().formatHex(DirectBilling.hmac(digestKey, utf8(code.toUpperCase(Locale.ROOT))));
            encrypted = encrypt(code);
        }
        ObjectNode claim = instance.objectNode().put("p_user_id", owner).put("p_code_hash", "\\x" + digest).putNull("p_code_ciphertext");
        JsonNode intent = ledger.userRpc(jwt, "begin_card_redemption", claim);
        String token = "";
        boolean existing = intent.isObject() && !intent.isEmpty();
        if (!existing) {
            if (!intent.isObject()) throw SupabaseClient.unavailable();
            token = provider.login(); // Before the first durable claim, so a login outage consumes no attempt.
            intent = ledger.userRpc(jwt, "begin_card_redemption", claim.deepCopy().put("p_code_ciphertext", "\\x" + encrypted));
        }
        String id = intent.path("intent_id").asText();
        String status = intent.path("status").asText();
        if (id.isBlank() || !intent.path("duplicate").isBoolean()) throw SupabaseClient.unavailable();
        if ("credited".equals(status)) return credited(authorization);
        if ("rejected".equals(status)) throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "此卡密无效或已使用");
        boolean duplicate = intent.path("duplicate").booleanValue();
        if (!(status.equals("pending") || status.equals("needs_review")) || existing && !duplicate || !duplicate && !status.equals("pending"))
            throw SupabaseClient.unavailable();

        DirectBillingProvider.Redemption receipt;
        try {
            if (duplicate) {
                if (!paired) {
                    JsonNode saved = ledger.userRpc(jwt, "get_intent", instance.objectNode().put("p_user_id", owner).put("p_intent_id", id));
                    if ("credited".equals(saved.path("status").asText())) return credited(authorization);
                    if (!saved.path("code_ciphertext").isTextual()) return pending(id);
                    code = decrypt(saved.get("code_ciphertext").asText());
                }
                receipt = provider.history(provider.login(), code);
                if (receipt == null) return pending(id);
            } else {
                receipt = provider.redeem(token, code);
            }
        } catch (ResponseStatusException e) {
            if (!duplicate) {
                boolean rejected = !paired && e.getStatusCode().value() == 400;
                mark(jwt, id, rejected ? "rejected" : "needs_review", rejected ? "此卡密无效或已使用" : "中转站兑换结果待核对");
                if (rejected) throw e;
            }
            throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "兑换结果待核对。联系售后时请提供核对编号 " + id + "。");
        }
        long micro;
        try { micro = receipt.value().movePointRight(6).longValueExact(); }
        catch (ArithmeticException e) { micro = -1; }
        String expectedAccount = settings.value("WOPALLY_SERVICE_USER_ID").strip();
        if (micro <= 0 || (paired ? micro != expectedMicro || !expectedAccount.equals(receipt.account())
                : !settings.cardValues().contains(BigDecimal.valueOf(micro, 6)))) {
            mark(jwt, id, "needs_review", "兑换面值或接收账户待人工核对");
            throw new ResponseStatusException(HttpStatus.CONFLICT, "上游兑换结果待人工核对，暂未发放积分。");
        }
        ObjectNode completion = instance.objectNode().put("p_intent_id", id).put("p_face_value_micro_cny", micro);
        if (receipt.account().isEmpty() && !paired) completion.putNull("p_provider_user_id");
        else {
            try { completion.put("p_provider_user_id", Long.parseLong(receipt.account())); }
            catch (NumberFormatException e) { throw SupabaseClient.unavailable(); }
        }
        JsonNode result = ledger.userRpc(jwt, paired ? "complete_paired_voucher" : "complete_card_redemption", completion);
        if (!"credited".equals(result.path("status").asText()) || !result.path("duplicate").isBoolean())
            throw SupabaseClient.unavailable();
        if (result.get("duplicate").booleanValue()) return credited(authorization);
        BigDecimal added = DirectBilling.credits(micro);
        return ResponseEntity.ok(instance.objectNode().put("success", true).put("duplicate", false).put("credits_added", added)
                .put("balance", DirectBilling.credits(DirectBilling.units(result,"balance_micro_cny")))
                .put("message", "兑换成功，到账 " + added.stripTrailingZeros().toPlainString() + " 积分。"));
    }

    private ResponseEntity<ObjectNode> credited(String authorization) {
        ObjectNode result = instance.objectNode().put("success", true).put("duplicate", true).put("credits_added", 0)
                .put("message", "此卡密已兑换到账。");
        result.set("balance", accounts.balance(authorization).required("credits"));
        return ResponseEntity.ok(result);
    }

    private ResponseEntity<ObjectNode> pending(String id) {
        return ResponseEntity.accepted().body(instance.objectNode().put("success", false).put("pending", true)
                .put("reference", id).put("message", "上次兑换仍待核对。请保留订单号，联系售后时提供核对编号 " + id + "。"));
    }

    private void mark(String jwt, String id, String status, String message) {
        ledger.userRpc(jwt, "set_card_redemption_status", instance.objectNode().put("p_intent_id", id)
                .put("p_status", status).put("p_safe_message", message));
    }

    private static byte[] utf8(String value) { return value.getBytes(StandardCharsets.UTF_8); }
    private byte[] key() {
        try {
            byte[] bytes = Base64.getUrlDecoder().decode(settings.value("WORKBENCH_REDEEM_ENCRYPTION_KEY").strip());
            if (bytes.length == 32) return bytes;
        } catch (IllegalArgumentException ignored) { }
        throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "卡密安全配置不完整");
    }
    private Cipher cipher(int mode, byte[] nonce) throws GeneralSecurityException {
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(mode, new SecretKeySpec(key(), "AES"), new GCMParameterSpec(128, nonce));
        cipher.updateAAD(utf8("workbench-card-v1"));
        return cipher;
    }
    private String decrypt(String hex) {
        try {
            byte[] raw = HexFormat.of().parseHex(hex.replaceFirst("^\\\\x", ""));
            if (raw.length < 29) throw new IllegalArgumentException();
            return new String(cipher(Cipher.DECRYPT_MODE, Arrays.copyOf(raw, 12)).doFinal(raw,12,raw.length - 12), StandardCharsets.UTF_8);
        } catch (GeneralSecurityException | IllegalArgumentException e) { throw SupabaseClient.unavailable(); }
    }
    private String encrypt(String code) {
        byte[] nonce = new byte[12];
        random.nextBytes(nonce);
        try {
            byte[] ciphertext = cipher(Cipher.ENCRYPT_MODE, nonce).doFinal(utf8(code));
            return HexFormat.of().formatHex(ByteBuffer.allocate(12 + ciphertext.length).put(nonce).put(ciphertext).array());
        } catch (GeneralSecurityException e) { throw SupabaseClient.unavailable(); }
    }
}
