package website.stardust.cloud;

import java.net.URI;
import java.util.Locale;
import java.util.regex.Pattern;
import org.springframework.http.HttpStatus;
import org.springframework.web.server.ResponseStatusException;

final class DirectSchedulerOrigin {
    static final String SETTING = "STARDUST_SCHEDULER_PUBLIC_ORIGIN";
    private static final String LABEL = "[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?";
    private static final Pattern DNS = Pattern.compile("(?:" + LABEL + "\\.)+(?:[a-z]{2,63}|xn--[a-z0-9](?:[a-z0-9-]{0,57}[a-z0-9])?)");
    private static final Pattern PRIVATE_SUFFIX = Pattern.compile("\\.(?:arpa|localhost|localdomain|local|internal|lan|onion|invalid|example|test)$");

    static String require(String configured) {
        try {
            URI uri = URI.create(configured);
            String host = uri.getHost();
            String path = uri.getRawPath();
            if ("https".equalsIgnoreCase(uri.getScheme()) && host != null && host.length() <= 253
                    && uri.getRawUserInfo() == null && uri.getRawQuery() == null && uri.getRawFragment() == null
                    && (path.isEmpty() || path.equals("/")) && !uri.getRawAuthority().endsWith(":")
                    && uri.getPort() != 0 && uri.getPort() <= 65535) {
                host = host.toLowerCase(Locale.ROOT);
                if (DNS.matcher(host).matches() && !PRIVATE_SUFFIX.matcher(host).find())
                    return "https://" + host + (uri.getPort() < 0 ? "" : ":" + uri.getPort());
            }
        } catch (IllegalArgumentException ignored) {
            // Expose the setting name without echoing credentials or malformed input.
        }
        throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE,
                "启用调度需要在服务端配置 " + SETTING + " 为本工作台的公开 HTTPS origin");
    }

    private DirectSchedulerOrigin() {}
}
