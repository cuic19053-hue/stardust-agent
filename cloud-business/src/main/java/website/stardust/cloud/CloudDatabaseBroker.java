package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;

/** Commits admitted tasks with a dedicated database capability, using the original user's JWT. */
@Component
public class CloudDatabaseBroker {
    private final SupabaseClient db;
    private final ObjectMapper json;
    private final String submissionSecret;

    CloudDatabaseBroker(SupabaseClient db, ObjectMapper json,
            @Value("${STARDUST_JAVA_SUBMISSION_SECRET}") String submissionSecret,
            @Value("${STARDUST_BUSINESS_SECRET}") String serviceSecret) {
        if (submissionSecret.length() < 32 || submissionSecret.equals(serviceSecret)
                || !submissionSecret.equals(submissionSecret.strip())) {
            throw new IllegalStateException("Invalid database command configuration");
        }
        this.db = db;
        this.json = json;
        this.submissionSecret = submissionSecret;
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
}
