package website.stardust.cloud;

import com.fasterxml.jackson.databind.*;
import jakarta.annotation.PreDestroy;
import java.io.IOException;
import java.math.BigDecimal;
import java.net.InetAddress;
import java.net.URI;
import java.net.UnknownHostException;
import java.util.List;
import org.apache.hc.client5.http.DnsResolver;
import org.apache.hc.client5.http.classic.methods.HttpUriRequestBase;
import org.apache.hc.client5.http.config.RequestConfig;
import org.apache.hc.client5.http.impl.classic.*;
import org.apache.hc.client5.http.impl.io.PoolingHttpClientConnectionManagerBuilder;
import org.apache.hc.core5.http.ContentType;
import org.apache.hc.core5.http.io.entity.ByteArrayEntity;
import org.apache.hc.core5.util.Timeout;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.HttpStatus;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ResponseStatusException;

/** Only operator-configured origins and fixed service operations. Never automatically replay a redemption. */
@Component
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectBillingProvider {
    record Redemption(BigDecimal value, String account) { }
    private final DirectBillingSettings settings;
    private final ObjectMapper json;
    private final CloseableHttpClient http;
    private final String pin;
    private String cachedToken = "";
    private long expiresAt;

    DirectBillingProvider(DirectBillingSettings settings, ObjectMapper json) {
        this.settings = settings;
        this.json = json;
        pin = settings.value("WOPALLY_ORIGIN_IP").strip();
        var manager = PoolingHttpClientConnectionManagerBuilder.create();
        if (!pin.isEmpty()) manager.setDnsResolver(new DnsResolver() {
            public InetAddress[] resolve(String host) throws UnknownHostException {
                if (!"api.wopally.cn".equalsIgnoreCase(host) || !(pin.matches("[0-9.]+") || pin.matches("[0-9a-fA-F:]+") && pin.contains(":")))
                    throw new UnknownHostException();
                InetAddress ip = InetAddress.getByName(pin);
                if (!DirectAccountConfig.publicAddress(ip)) throw new UnknownHostException();
                return new InetAddress[]{ip};
            }
            public String resolveCanonicalHostname(String host) { return host; }
        });
        http = HttpClients.custom().setConnectionManager(manager.build()).disableAutomaticRetries()
                .disableRedirectHandling().disableCookieManagement().setDefaultRequestConfig(RequestConfig.custom()
                        .setConnectTimeout(Timeout.ofSeconds(5)).setConnectionRequestTimeout(Timeout.ofSeconds(5))
                        .setResponseTimeout(Timeout.ofSeconds(10)).build()).build();
    }

    @PreDestroy void close() throws IOException { http.close(); }

    private String origin() {
        String url = settings.value("WOPALLY_API_URL").strip().replaceFirst("/$", "");
        return url.isEmpty() ? "https://api.wopally.cn" : url;
    }

    synchronized String login() {
        String provided = settings.value("WOPALLY_SERVICE_ACCESS_TOKEN").strip();
        if (!provided.isEmpty()) return provided;
        if (!cachedToken.isEmpty() && expiresAt > System.nanoTime()) return cachedToken;
        String email = settings.value("WOPALLY_SERVICE_EMAIL").strip(), password = settings.value("WOPALLY_SERVICE_PASSWORD");
        if (email.isEmpty() || password.isEmpty()) throw unavailable();
        JsonNode result = call(origin() + "/api/v1/auth/login", "", json.createObjectNode()
                .put("email", email).put("password", password), false);
        String expected = settings.value("WOPALLY_SERVICE_USER_ID").strip();
        String token = result.path("access_token").asText("");
        if (token.isBlank() || (!expected.isEmpty() && !expected.equals(result.path("user").path("id").asText())))
            throw unavailable();
        cachedToken = token;
        expiresAt = System.nanoTime() + Math.max(0, Math.min(600, result.path("expires_in").asLong(600) - 60)) * 1_000_000_000L;
        return token;
    }

    Redemption redeem(String token, String code) {
        JsonNode row = call(origin() + path("WOPALLY_CARD_REDEEM_PATH"), token, json.createObjectNode().put("code", code), true);
        return result(row, account(row));
    }

    Redemption history(String token, String code) {
        for (int page = 1; page <= 5; page++) {
            JsonNode data = call(origin() + path("WOPALLY_CARD_REDEEM_HISTORY_PATH")
                    + "?page=" + page + "&page_size=100", token, null, false);
            JsonNode rows = data.isArray() ? data : data.path("items");
            if (!rows.isArray()) rows = data.path("records");
            if (!rows.isArray() || rows.size() > 100) throw unavailable();
            for (JsonNode row : rows) {
                if (code.equals(row.path("code").asText("").replaceAll("(?U)\\s+", "")))
                    return result(row, account(row));
            }
            if (rows.size() < 100) break;
        }
        return null;
    }

    JsonNode read(String path) { return call(origin() + path, login(), null, false); }

    int health() {
        try {
            URI uri = URI.create(origin() + "/health");
            checkOrigin(uri);
            return http.execute(new HttpUriRequestBase("GET",uri), response -> response.getCode());
        } catch (IOException | IllegalArgumentException e) { throw unavailable(); }
    }

    JsonNode models() {
        return call(settings.value("WOPALLY_MODEL_BASE_URL").replaceFirst("/$", "") + "/models",
                settings.value("WOPALLY_WORKBENCH_API_KEY"), null, false);
    }

    private String path(String setting) {
        String value = settings.value(setting).strip();
        if (!value.startsWith("/") || value.startsWith("//") || value.contains("#") || value.contains("?")) throw unavailable();
        return value;
    }

    private static Redemption result(JsonNode row, String account) {
        if (!"balance".equalsIgnoreCase(row.path("type").asText())) throw unavailable();
        try {
            BigDecimal value = new BigDecimal(row.path("value").asText());
            if (value.signum() <= 0 || value.scale() > 128 || value.precision() > 128) throw unavailable();
            return new Redemption(value, account);
        } catch (NumberFormatException e) { throw unavailable(); }
    }

    private String account(JsonNode row) {
        String account = row.path("user_id").asText(row.path("user").path("id").asText(""));
        // A password login verifies the configured account. A supplied token needs the receipt's own account ID.
        if (account.isEmpty() && settings.value("WOPALLY_SERVICE_ACCESS_TOKEN").isBlank())
            return settings.value("WOPALLY_SERVICE_USER_ID").strip();
        return account;
    }

    private JsonNode call(String url, String token, JsonNode body, boolean redeem) {
        try {
            URI uri = URI.create(url);
            checkOrigin(uri);
            var req = new HttpUriRequestBase(body == null ? "GET" : "POST", uri);
            if (!token.isEmpty()) req.setHeader("Authorization", "Bearer " + token);
            req.setHeader("Accept", "application/json");
            if (body != null) req.setEntity(new ByteArrayEntity(json.writeValueAsBytes(body), ContentType.APPLICATION_JSON));
            return http.execute(req, res -> {
                int status = res.getCode();
                if (redeem && List.of(400,404,422).contains(status)) throw rejected();
                if (status == 401 && settings.value("WOPALLY_SERVICE_ACCESS_TOKEN").isBlank()) {
                    synchronized (this) { if (cachedToken.equals(token)) cachedToken = ""; }
                }
                if (status < 200 || status >= 300 || res.getEntity() == null) throw unavailable();
                byte[] raw = res.getEntity().getContent().readNBytes(8_388_609);
                if (raw.length > 8_388_608) throw unavailable();
                JsonNode data = json.reader().with(DeserializationFeature.USE_BIG_DECIMAL_FOR_FLOATS).readTree(raw);
                if (data == null || !data.isObject()) throw unavailable();
                if (data.hasNonNull("code") && !"0".equals(data.get("code").asText()))
                    throw redeem ? rejected() : unavailable();
                return data.has("data") ? data.get("data") : data;
            });
        } catch (IOException | IllegalArgumentException e) { throw unavailable(); }
    }

    private static ResponseStatusException rejected() {
        return new ResponseStatusException(HttpStatus.BAD_REQUEST, "卡密无效、已使用或不适用于余额充值");
    }
    private void checkOrigin(URI uri) {
        if (!"https".equalsIgnoreCase(uri.getScheme()) || uri.getHost() == null || uri.getRawUserInfo() != null
                || uri.getFragment() != null || (!pin.isEmpty() && (!"api.wopally.cn".equalsIgnoreCase(uri.getHost())
                || !(uri.getPort() == -1 || uri.getPort() == 443)))) throw unavailable();
    }
    static ResponseStatusException unavailable() {
        return new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "暂时无法确认中转站的处理结果");
    }
}
