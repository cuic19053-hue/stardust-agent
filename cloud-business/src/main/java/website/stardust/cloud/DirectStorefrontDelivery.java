package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import jakarta.servlet.http.HttpServletRequest;
import java.io.IOException;
import java.math.BigDecimal;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.util.Base64;
import java.util.HexFormat;
import java.util.Map;
import javax.crypto.Cipher;
import javax.crypto.spec.GCMParameterSpec;
import javax.crypto.spec.SecretKeySpec;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.CacheControl;
import org.springframework.http.HttpStatus;
import org.springframework.http.MediaType;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.server.ResponseStatusException;

@RestController
@ConditionalOnProperty(name = "stardust.direct-workbench", havingValue = "true")
class DirectStorefrontDelivery {
    private static final int MAX_CALLBACK_BYTES = 16384;
    private static final ObjectMapper JSON = new ObjectMapper();
    private static final String REFERENCE = "[A-Za-z0-9_-]{1,128}";
    private static final SecureRandom RANDOM = new SecureRandom();
    private static final Map<String, Product> PRODUCTS = Map.of(
            "u5gPOyZQ", new Product("SDP-", 990),
            "uNLUlU2Qg", new Product("SDF-", 3990),
            "u8U19I5T7", new Product("SDL-", 19990));
    private static final String RETURN_URL = "https://agent.stardust.website/?purchase=redeem";

    private final SupabaseClient db;
    private final String databaseCapability;
    private final String paidToken;
    private final String deliveryToken;
    private final String encryptionKey;

    DirectStorefrontDelivery(SupabaseClient db,
                             @Value("${PURCHASE_BACKEND_SECRET:}") String databaseCapability,
                             @Value("${ZHUANKUAI_PAID_TOKEN:}") String paidToken,
                             @Value("${ZHUANKUAI_DELIVERY_TOKEN:}") String deliveryToken,
                             @Value("${ZHUANKUAI_CARD_KEY:}") String encryptionKey) {
        this.db = db;
        this.databaseCapability = databaseCapability;
        this.paidToken = paidToken;
        this.deliveryToken = deliveryToken;
        this.encryptionKey = encryptionKey;
    }

    @PostMapping(path = "/api/pay/zhuankuai/paid", consumes = MediaType.APPLICATION_JSON_VALUE)
    ResponseEntity<ObjectNode> paid(HttpServletRequest request) throws IOException {
        requireToken(request, paidToken);
        JsonNode body = read(request);
        JsonNode data = body.path("data");
        String event = identifier(body, "id");
        if (!"order.paid".equals(body.path("type").asText()) || !event.equals(request.getHeader("X-ZK-Event-Id"))
                || (data.has("test") && !data.path("test").isBoolean()))
            throw invalid();
        if (data.path("test").asBoolean(false)) return reply(HttpStatus.OK, obj().put("test", true));

        String productKey = identifier(data.path("product"), "url_key");
        Product product = product(productKey);
        String amount = data.path("amount").asText("");
        if (!data.path("amount").isTextual() || !amount.matches("[0-9]{1,6}(\\.[0-9]{1,2})?")
                || !"CNY".equals(data.path("currency").asText()))
            throw invalid();
        int amountFen = new BigDecimal(amount).movePointRight(2).intValueExact();
        if (amountFen != product.fen()) throw invalid();
        ObjectNode fields = fields(identifier(data, "order_no"), productKey, identifier(data.path("plan"), "code"))
                .put("event_id", event).put("payment_id", identifier(data.path("payment"), "transaction_id"))
                .put("currency", "CNY").put("amount_fen", amountFen);
        if (!"recorded".equals(backend("paid", fields).path("status").asText()))
            throw SupabaseClient.unavailable();
        return reply(HttpStatus.OK, obj().put("received", true));
    }

    @PostMapping(path = "/api/pay/zhuankuai/delivery", consumes = MediaType.APPLICATION_JSON_VALUE)
    ResponseEntity<ObjectNode> delivery(HttpServletRequest request) throws IOException {
        requireToken(request, deliveryToken);
        JsonNode body = read(request);
        if ("test".equals(body.path("mode").asText())) {
            identifier(body, "test_id");
            return reply(HttpStatus.OK, content("交付测试成功。本次未生成兑换码。"));
        }
        if (!"delivery".equals(body.path("mode").asText())) throw invalid();
        String order = identifier(body, "order_no");
        if (!order.equals(request.getHeader("Idempotency-Key"))) throw invalid();
        String productKey = identifier(body, "product_key");
        String plan = identifier(body, "plan_key");
        Product product = product(productKey);
        String code = product.prefix() + HexFormat.of().formatHex(random(16));
        String aad = order + "\n" + productKey + "\n" + plan;
        ObjectNode result = backend("issue", fields(order, productKey, plan)
                .put("code_hash", hash(code.toLowerCase(java.util.Locale.ROOT)))
                .put("encrypted_code", seal(code, aad)));
        return switch (result.path("status").asText()) {
            case "awaiting_payment" -> reply(HttpStatus.SERVICE_UNAVAILABLE, deliveryError("等待实付核验，请重试。"));
            case "refunded" -> reply(HttpStatus.GONE, deliveryError("订单已退款。"));
            case "issued" -> {
                String issued = open(result.path("encrypted_code").asText(), aad);
                if (!issued.matches(product.prefix() + "[a-f0-9]{32}")) throw SupabaseClient.unavailable();
                yield reply(HttpStatus.OK, content("兑换码：" + issued + "\n\n[回工作台兑换](" + RETURN_URL + ")"));
            }
            default -> throw SupabaseClient.unavailable();
        };
    }

    private void requireToken(HttpServletRequest request, String token) {
        if (!databaseCapability.matches("[a-f0-9]{64}") || !encryptionKey.matches("[a-f0-9]{64}")
                || !paidToken.matches("[a-f0-9]{64}") || !deliveryToken.matches("[a-f0-9]{64}")
                || paidToken.equals(deliveryToken) || paidToken.equals(encryptionKey)
                || deliveryToken.equals(encryptionKey)) throw new ResponseStatusException(HttpStatus.NOT_FOUND);
        String value = request.getHeader("Authorization");
        if (value == null || !value.startsWith("Bearer ")
                || !MessageDigest.isEqual(token.getBytes(StandardCharsets.US_ASCII),
                                          value.substring("Bearer ".length()).getBytes(StandardCharsets.UTF_8)))
            throw new ResponseStatusException(HttpStatus.UNAUTHORIZED);
    }

    private ObjectNode backend(String action, ObjectNode fields) {
        JsonNode result = db.rpc(db.publicKey(), "workbench_storefront_backend", obj()
                .put("p_secret", databaseCapability).put("p_action", action).set("p_args", fields));
        if (result instanceof ObjectNode response) return response;
        throw SupabaseClient.unavailable();
    }

    private static JsonNode read(HttpServletRequest request) throws IOException {
        byte[] contents = request.getInputStream().readNBytes(MAX_CALLBACK_BYTES + 1);
        if (contents.length > MAX_CALLBACK_BYTES) throw new ResponseStatusException(HttpStatus.PAYLOAD_TOO_LARGE);
        try {
            JsonNode json = JSON.readTree(contents);
            if (json != null && json.isObject()) return json;
        } catch (IOException ignored) {
            // Payment payloads may contain order metadata that should not enter error logs.
        }
        throw invalid();
    }

    private String seal(String content, String aad) {
        byte[] nonce = random(12);
        byte[] encrypted = crypt(Cipher.ENCRYPT_MODE, nonce, ascii(content), aad);
        return Base64.getUrlEncoder().withoutPadding().encodeToString(ByteBuffer.allocate(nonce.length + encrypted.length)
                .put(nonce).put(encrypted).array());
    }

    private String open(String encoded, String aad) {
        if (!encoded.matches("[A-Za-z0-9_-]{80,256}")) throw SupabaseClient.unavailable();
        ByteBuffer packet = ByteBuffer.wrap(Base64.getUrlDecoder().decode(encoded));
        byte[] nonce = new byte[12];
        packet.get(nonce);
        byte[] ciphertext = new byte[packet.remaining()];
        packet.get(ciphertext);
        return new String(crypt(Cipher.DECRYPT_MODE, nonce, ciphertext, aad), StandardCharsets.US_ASCII);
    }

    private byte[] crypt(int mode, byte[] nonce, byte[] value, String aad) {
        try {
            Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
            cipher.init(mode, new SecretKeySpec(HexFormat.of().parseHex(encryptionKey), "AES"),
                    new GCMParameterSpec(128, nonce));
            cipher.updateAAD(ascii(aad));
            return cipher.doFinal(value);
        } catch (GeneralSecurityException e) {
            throw SupabaseClient.unavailable();
        }
    }

    private static String hash(String value) {
        try {
            return HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(ascii(value)));
        } catch (GeneralSecurityException e) {
            throw SupabaseClient.unavailable();
        }
    }

    private static byte[] ascii(String value) {
        return value.getBytes(StandardCharsets.US_ASCII);
    }

    private static byte[] random(int length) {
        byte[] bytes = new byte[length];
        RANDOM.nextBytes(bytes);
        return bytes;
    }

    private static ObjectNode fields(String order, String product, String plan) {
        return obj().put("order_no", order).put("product_key", product).put("plan_key", plan);
    }

    private static ObjectNode content(String markdown) {
        return obj().put("title", "Stardust Agent").put("content", markdown).put("format", "markdown").putNull("error");
    }

    private static ObjectNode deliveryError(String message) {
        return obj().putNull("title").putNull("content").put("format", "markdown").put("error", message);
    }

    private static ResponseEntity<ObjectNode> reply(HttpStatus status, ObjectNode body) {
        return ResponseEntity.status(status).cacheControl(CacheControl.noStore()).body(body);
    }

    private static String identifier(JsonNode body, String key) {
        JsonNode value = body.path(key);
        if (!value.isTextual() || !value.textValue().matches(REFERENCE)) throw invalid();
        return value.textValue();
    }

    private static Product product(String key) {
        Product product = PRODUCTS.get(key);
        if (product == null) throw invalid();
        return product;
    }

    private static ObjectNode obj() {
        return DirectProjectStore.obj();
    }

    private static ResponseStatusException invalid() {
        return new ResponseStatusException(HttpStatus.BAD_REQUEST, "无效的砖块儿回调。");
    }

    private record Product(String prefix, int fen) {}
}
