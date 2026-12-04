package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.io.IOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;

/** Commits admitted tasks with a dedicated database capability, using the original user's JWT. */
@Component
public class CloudDatabaseBroker {
    private final SupabaseClient db;
    private final ObjectMapper json;
    private final String submissionSecret;
    private final String serviceSecret;
    private final URI switchEndpoint;
    private final HttpClient http = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(4))
            .followRedirects(HttpClient.Redirect.NEVER).build();

    CloudDatabaseBroker(SupabaseClient db, ObjectMapper json,
            @Value("${STARDUST_JAVA_SUBMISSION_SECRET}") String submissionSecret,
            @Value("${STARDUST_BUSINESS_SECRET}") String serviceSecret,
            @Value("${STARDUST_BROKER_URL:https://agent.stardust.website}") String broker) {
        URI uri = URI.create(broker);
        boolean fixture = "http".equals(uri.getScheme()) && "127.0.0.1".equals(uri.getHost());
        if (!(fixture || broker.equals("https://agent.stardust.website")) || uri.getUserInfo() != null
                || uri.getQuery() != null || uri.getFragment() != null || !uri.getPath().matches("/?")
                || submissionSecret.length() < 32 || submissionSecret.equals(serviceSecret)
                || !submissionSecret.equals(submissionSecret.strip())) {
            throw new IllegalStateException("Invalid database command configuration");
        }
        this.db = db;
        this.json = json;
        this.submissionSecret = submissionSecret;
        this.serviceSecret = serviceSecret;
        this.switchEndpoint = uri.resolve("/api/material/internal/business-switch");
    }

    public JsonNode submit(String userToken, ObjectNode args) {
        ObjectNode input = args.deepCopy();
        JsonNode hold = input.remove("required_micro_cny");
        ObjectNode params = json.createObjectNode().put("p_secret", submissionSecret);
        params.set("p_args", input);
        params.set("p_required", hold);
        return db.rpc(userToken, "material_admit_innovation_job", params);
    }

    public JsonNode apply(String userToken, ObjectNode args) {
        ObjectNode params = json.createObjectNode().put("p_secret", submissionSecret);
        params.set("p_args", args);
        return db.rpc(userToken, "material_apply_innovation_job", params);
    }

    // This one provider-specific capability already lives on the Vercel inference relay.
    public JsonNode switchHold(String workerToken, ObjectNode args) {
        try {
            var request = HttpRequest.newBuilder(switchEndpoint).timeout(Duration.ofSeconds(12))
                    .header("X-Stardust-Business", serviceSecret).header("Authorization", "Bearer " + workerToken)
                    .header("Content-Type", "application/json")
                    .POST(HttpRequest.BodyPublishers.ofByteArray(json.writeValueAsBytes(args))).build();
            var response = http.send(request, HttpResponse.BodyHandlers.ofString());
            if (response.statusCode() != 200 || response.body().length() > 32) throw SupabaseClient.unavailable();
            JsonNode result = json.readTree(response.body());
            if (result == null || !result.isBoolean()) throw SupabaseClient.unavailable();
            return result;
        } catch (IOException e) {
            throw SupabaseClient.unavailable();
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw SupabaseClient.unavailable();
        }
    }
}
