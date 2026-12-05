package website.stardust.cloud;

import static website.stardust.cloud.DirectMaterialData.JSON;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.nio.charset.StandardCharsets;
import java.util.Set;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ResponseStatusException;

/** Queue the opt-in installation's free rules review after committing a chapter. */
@Component
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectMaterialReview {
    private final DirectAgentRuns reviews;
    private final SupabaseClient db;
    private final String secret;

    DirectMaterialReview(DirectAgentRuns reviews, SupabaseClient db, @Value("${WORKBENCH_BACKEND_SECRET:}") String secret) {
        this.reviews = reviews;
        this.db = db;
        this.secret = secret;
    }

    ObjectNode afterSave(String auth, ObjectNode project) {
        return afterSave(auth, project, "section_generation");
    }

    ObjectNode afterSave(String auth, ObjectNode project, String origin) {
        if (!Set.of("chat_draft", "section_generation").contains(origin)) throw new IllegalArgumentException();
        String pid = project.path("id").asText();
        if (!MaterialSkills.INNOVATION.equals(project.path("state").path("skill_id").asText(MaterialSkills.INNOVATION))) return status("disabled");
        try {
            JsonNode listing = reviews.list(auth, pid);
            String fp = listing.path("current_fingerprint").asText("");
            if (!fp.matches("[a-f0-9]{64}")) return status("unavailable");
            String parent = null;
            for (JsonNode run : listing.path("items")) {
                if (fp.equals(run.path("fingerprint").asText()) && "rules".equals(run.path("mode").asText())
                        && Set.of("completed","pending","running").contains(run.path("status").asText()))
                    return status(run.path("status").asText()).put("run_id", run.path("id").asText());
                if (parent == null && !fp.equals(run.path("fingerprint").asText()) && "completed".equals(run.path("status").asText()))
                    parent = run.path("id").asText();
            }
            // Match the legacy Python digest for cross-runtime retry after a rolling upgrade.
            String hashInput = "{\"fingerprint\":\"" + fp + "\",\"origin\":\"" + origin + "\"}";
            String key = "saved:" + DirectMaterialJobs.hex(hashInput.getBytes(StandardCharsets.UTF_8));
            ObjectNode args = JSON.objectNode().put("project_id",pid).put("mode","rules").put("key",key)
                    .put("fingerprint",fp).put("origin",origin).put("graph_version","proposal-review-cloud-v2")
                    .put("parent_id",parent);
            JsonNode run;
            if (reviews.brokerEnabled()) {
                run = reviews.savedReview(auth, args);
            } else {
                ObjectNode params = JSON.objectNode().put("p_action","submit").put("p_secret",secret).set("p_args",args);
                run = db.rpc(CloudIdentity.token(auth),"proposal_review_api",params);
            }
            if (run != null && run.path("id").isTextual() && run.path("status").isTextual())
                return status(run.get("status").textValue()).put("run_id",run.get("id").textValue());
        } catch (ResponseStatusException unavailable) {
            if (unavailable.getStatusCode().value() == 404) return status("disabled");
        }
        return status("unavailable");
    }

    private static ObjectNode status(String value) { return JSON.objectNode().put("status", value); }
}
