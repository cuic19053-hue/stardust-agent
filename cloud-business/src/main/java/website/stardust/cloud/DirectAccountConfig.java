package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.net.InetAddress;
import java.net.URI;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;
import java.time.Instant;
import java.util.Arrays;
import java.util.Base64;
import java.util.Locale;
import java.util.Map;
import javax.crypto.Cipher;
import javax.crypto.spec.GCMParameterSpec;
import javax.crypto.spec.SecretKeySpec;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.core.env.Environment;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.server.ResponseStatusException;

@RestController
@RequestMapping("/api/user/llm-config")
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectAccountConfig {
    private final ObjectMapper json;
    private final SupabaseClient db;
    private final DirectEngine engine;
    private final String key;
    private final SecureRandom random = new SecureRandom();

    DirectAccountConfig(ObjectMapper json, SupabaseClient db, Environment env, DirectEngine engine) {
        this.json = json;
        this.db = db;
        this.engine = engine;
        this.key = brokered() ? "" : env.getProperty("USER_CONFIG_ENCRYPTION_KEY", "");
    }

    boolean brokered() { return engine.brokerEnabled(); }

    JsonNode materialCompletion(String auth, String pid, JsonNode request) {
        ObjectNode body = json.createObjectNode().put("project_id", pid);
        body.set("request", request);
        return engine.compute(auth, "material-deepseek-completion", body);
    }

    @GetMapping
    ObjectNode get(@RequestHeader("Authorization") String authorization) {
        if (!brokered()) return json.createObjectNode().set("config", saved(authorization));
        CloudIdentity.userId();
        JsonNode reply = engine.compute(authorization, "account-model-status", json.createObjectNode());
        JsonNode config = reply.required("config");
        if (config.isNull()) return json.createObjectNode().putNull("config");
        ObjectNode view = json.createObjectNode();
        for (String field : new String[]{"provider", "model", "base_url", "image_model", "image_base_url"})
            if (config.path(field).isTextual()) view.set(field, config.get(field));
        for (String field : new String[]{"has_api_key", "has_image_api_key", "image_reuse_text", "deepseek_ready"})
            view.put(field, config.path(field).booleanValue());
        return json.createObjectNode().set("config", view);
    }

    JsonNode saved(String authorization) {
        if (brokered()) throw SupabaseClient.unavailable();
        String owner = CloudIdentity.userId();
        JsonNode rows = db.get(CloudIdentity.token(authorization), "user_model_configs",
                Map.of("owner_id", "eq." + owner, "select", "ciphertext", "limit", "1"));
        if (!rows.isArray() || rows.size() > 1) throw SupabaseClient.unavailable();
        if (rows.isEmpty()) return json.nullNode();
        try {
            byte[] raw = Base64.getUrlDecoder().decode(rows.get(0).path("ciphertext").asText());
            if (raw.length < 28) throw new IllegalArgumentException();
            byte[] nonce = Arrays.copyOf(raw, 12);
            byte[] plain = cipher(owner, nonce, Cipher.DECRYPT_MODE).doFinal(raw, 12, raw.length - 12);
            JsonNode config = json.readTree(plain);
            if (!config.isObject()) throw new IllegalArgumentException();
            return config;
        } catch (Exception e) {
            throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "云端配置读取失败，请稍后重试。");
        }
    }

    @PostMapping
    Map<String,Boolean> save(@RequestHeader("Authorization") String authorization, @RequestBody ObjectNode input) {
        String owner = CloudIdentity.userId();
        if (brokered()) {
            CloudTasksInput.fields(input, "provider", "model", "base_url", "api_key", "image_model", "image_base_url",
                    "image_api_key", "image_reuse_text");
            if (!engine.compute(authorization, "account-model-save", input).path("saved").booleanValue())
                throw SupabaseClient.unavailable();
            return Map.of("saved", true);
        }
        ObjectNode config = validated(input);
        ObjectNode row = json.createObjectNode().put("owner_id", owner).put("updated_at", Instant.now().toString());
        try {
            byte[] nonce = new byte[12];
            random.nextBytes(nonce);
            byte[] encrypted = cipher(owner, nonce, Cipher.ENCRYPT_MODE).doFinal(json.writeValueAsBytes(config));
            row.put("ciphertext", Base64.getUrlEncoder().encodeToString(
                    ByteBuffer.allocate(12 + encrypted.length).put(nonce).put(encrypted).array()));
        } catch (Exception e) {
            throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "云端配置保存失败，请稍后重试。");
        }
        // PostgREST single-row PUT is an atomic upsert filtered by its full primary key.
        db.write(CloudIdentity.token(authorization), "PUT", "user_model_configs", Map.of("owner_id", "eq." + owner), row);
        return Map.of("saved", true);
    }

    @DeleteMapping
    Map<String,Boolean> delete(@RequestHeader("Authorization") String authorization) {
        if (brokered()) {
            CloudIdentity.userId();
            if (!engine.compute(authorization, "account-model-delete", json.createObjectNode()).path("deleted").booleanValue())
                throw SupabaseClient.unavailable();
            return Map.of("deleted", true);
        }
        db.write(CloudIdentity.token(authorization), "DELETE", "user_model_configs",
                Map.of("owner_id", "eq." + CloudIdentity.userId()), null);
        return Map.of("deleted", true);
    }

    private Cipher cipher(String owner, byte[] nonce, int mode) throws Exception {
        byte[] raw = Base64.getUrlDecoder().decode(key);
        if (raw.length != 32) throw new IllegalArgumentException();
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(mode, new SecretKeySpec(raw, "AES"), new GCMParameterSpec(128, nonce));
        cipher.updateAAD(("user-model-config:v1:" + owner).getBytes(StandardCharsets.UTF_8));
        return cipher;
    }

    private ObjectNode validated(ObjectNode input) {
        String provider = input.has("provider") ? input.get("provider").asText() : "preset";
        ObjectNode config = json.createObjectNode().put("provider", provider);
        if ("preset".equals(provider))
            return config.put("model", "workbench-bundle").put("base_url", "").put("api_key", "").put("image_api_key", "");
        if (!"openai_compatible".equals(provider)) throw invalid("云端仅支持平台模型或自定义 API。");
        for (var field : Map.of("model",160, "base_url",500, "api_key",1000,
                "image_model",160, "image_base_url",500, "image_api_key",1000).entrySet()) {
            String name = field.getKey();
            config.put(name, input.has(name) ? DirectAccountAuth.field(input, name, 0, field.getValue())
                    : name.equals("model") ? "deepseek-chat" : "");
        }
        if (input.has("image_reuse_text") && !input.get("image_reuse_text").isBoolean()) throw invalid("图像配置无效。");
        config.put("image_reuse_text", input.path("image_reuse_text").asBoolean(false));
        if (config.path("model").textValue().isBlank() || config.path("api_key").textValue().isBlank())
            throw invalid("自定义 API 需要填写 API 地址、模型名称和 API Key。");
        validateEndpoint(config.path("base_url").textValue());
        return config;
    }

    private static void validateEndpoint(String text) {
        try {
            URI uri = URI.create(text.strip());
            if (!"https".equalsIgnoreCase(uri.getScheme()) || uri.getHost() == null || uri.getRawUserInfo() != null
                    || uri.getRawQuery() != null || uri.getRawFragment() != null || uri.getPort() > 65535)
                throw new IllegalArgumentException();
            String host = uri.getHost().toLowerCase(Locale.ROOT).replaceFirst("\\.$", "");
            if (host.equals("localhost") || host.equals("localhost.localdomain") || host.endsWith(".local"))
                throw new IllegalArgumentException();
            if ((host.contains(":") || host.matches("[0-9.]+")) && !publicAddress(InetAddress.getByName(host)))
                throw new IllegalArgumentException();
        } catch (Exception e) {
            throw invalid("自定义 API 地址必须是公网 HTTPS 地址，且不能包含账号、查询参数或片段。");
        }
    }

    static boolean publicAddress(InetAddress address) {
        if (address.isAnyLocalAddress() || address.isLoopbackAddress() || address.isLinkLocalAddress()
                || address.isSiteLocalAddress() || address.isMulticastAddress()) return false;
        byte[] b = address.getAddress();
        int first = b[0] & 255, second = b[1] & 255, third = b[2] & 255;
        if (b.length == 16) return (first & 224) == 32 && !(first == 32 && second == 1 && third == 13 && (b[3] & 255) == 184);
        return !(first == 0 || first >= 224 || first == 100 && (second & 192) == 64
                || first == 192 && second == 0 && (third == 0 || third == 2)
                || first == 198 && (second == 18 || second == 19 || second == 51 && third == 100)
                || first == 203 && second == 0 && third == 113);
    }

    private static ResponseStatusException invalid(String message) {
        return new ResponseStatusException(HttpStatus.UNPROCESSABLE_ENTITY, message);
    }
}
