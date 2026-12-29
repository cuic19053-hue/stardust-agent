package website.stardust.cloud;

import static website.stardust.cloud.CloudTasksInput.*;
import static website.stardust.cloud.DirectProjectStore.obj;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.security.MessageDigest;
import java.nio.charset.StandardCharsets;
import java.time.Instant;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.core.env.Environment;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.server.ResponseStatusException;

@RestController
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectEngineResults {
    private final SupabaseClient db;
    private final Environment env;

    private final DirectEngine engine;

    DirectEngineResults(SupabaseClient db, Environment env, DirectEngine engine) {
        this.db = db; this.env = env; this.engine = engine;
    }

    private String backendSecret() {
        String secret = env.getProperty("WORKBENCH_BACKEND_SECRET", "");
        if (secret.length() < 32) throw SupabaseClient.unavailable();
        return secret;
    }

    static void credential(String supplied, String expected) {
        if (expected.length() < 32 || !MessageDigest.isEqual(supplied.getBytes(StandardCharsets.UTF_8),
                expected.getBytes(StandardCharsets.UTF_8))) throw new ResponseStatusException(HttpStatus.FORBIDDEN);
    }

    @PostMapping("/v1/engine/messages")
    JsonNode addMessage(@RequestHeader("Authorization") String auth, @RequestBody ObjectNode body) {
        fields(body, "project_id", "role", "content");
        String project = match(body, "project_id", ID);
        DirectAi.own(db, auth, project);
        require(Set.of("user", "assistant", "system").contains(body.path("role").asText()));
        text(body, "content", 0, 500000);
        if (engine.brokerEnabled()) return engine.compute(auth, "ops-message-append", body);
        var params = obj().put("p_project_id", project).put("p_role", body.get("role").textValue())
                .put("p_content", body.get("content").textValue());
        return db.rpc(CloudIdentity.token(auth), "append_project_message", params);
    }

    @PostMapping("/v1/engine/token-usage")
    JsonNode tokenUsage(@RequestHeader("Authorization") String auth, @RequestBody ObjectNode body) {
        fields(body, "project_id", "task_type", "model", "prompt_tokens", "completion_tokens", "total_tokens", "latency_ms", "key_fingerprint");
        DirectAi.own(db, auth, match(body, "project_id", ID));
        for (String name : Set.of("prompt_tokens", "completion_tokens", "total_tokens", "latency_ms"))
            require(number(body, name, 0) <= Integer.MAX_VALUE);
        text(body, "task_type", 1, 120);
        text(body, "model", 1, 255);
        text(body, "key_fingerprint", 0, 255);
        if (engine.brokerEnabled()) return engine.compute(auth, "ops-token-usage", body);
        String identifier = UUID.randomUUID().toString().replace("-", "");
        db.write(CloudIdentity.token(auth), "POST", "token_usages", Map.of(),
                body.deepCopy().put("id", identifier).put("created_at", Instant.now().toString()));
        return obj().put("id", identifier);
    }

    @PostMapping("/v1/engine/interaction")
    JsonNode interaction(@RequestHeader("Authorization") String auth, @RequestBody ObjectNode body) {
        fields(body, "project_id", "request_id", "model", "input_text", "output_text", "status", "error_code");
        DirectAi.own(db, auth, match(body, "project_id", ID));
        if (engine.brokerEnabled()) {
            match(body, "request_id", CloudWorker.USAGE_ID);
            text(body, "model", 1, 120);
            text(body, "input_text", 0, 200000);
            text(body, "output_text", 0, 200000);
            match(body, "status", "started|completed|failed|unknown");
            if (body.hasNonNull("error_code")) match(body, "error_code", "[A-Z_]{1,80}");
            return engine.compute(auth, "ops-model-interaction", body);
        }
        ObjectNode params = obj().put("p_server_secret", backendSecret()).put("p_user_id", CloudIdentity.userId());
        body.properties().forEach(field -> params.set("p_" + field.getKey(), field.getValue()));
        return db.rpc(CloudIdentity.token(auth), "workbench_backend_record_model_interaction", params);
    }

    @PostMapping("/v1/engine/receipt")
    JsonNode userReceipt(@RequestHeader("Authorization") String auth, @RequestBody ObjectNode body) {
        fields(body, "request_id", "amount", "provider_id", "review_only");
        if (engine.brokerEnabled()) {
            validateReceipt(body);
            return engine.compute(auth, "ops-user-receipt", body);
        }
        return capture(CloudIdentity.token(auth), "user", CloudIdentity.userId(), "", "", body);
    }

    // The caller is the inference relay. Its service credential is distinct from
    // the document worker's transport credential. The ledger binds job, owner and request.
    @PostMapping("/v1/worker/receipt/{kind:material|review}")
    JsonNode workerReceipt(@PathVariable String kind, @RequestHeader("Authorization") String auth, @RequestBody ObjectNode body) {
        fields(body, "id", "owner", "request_id", "amount", "provider_id", "review_only");
        if (engine.brokerEnabled()) throw new ResponseStatusException(HttpStatus.FORBIDDEN);
        String owner = match(body, "owner", "[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}");
        return capture(db.publicKey(), kind, owner, match(body, "id", ID), CloudIdentity.token(auth), body);
    }

    private static void validateReceipt(ObjectNode body) {
        require(body.path("review_only").isBoolean());
        match(body, "request_id", CloudWorker.USAGE_ID);
        match(body, "provider_id", "(deepseek|bailian)_[A-Za-z0-9_-]{1,100}");
        number(body, "amount", 0);
    }

    private JsonNode capture(String token, String kind, String owner, String job, String worker, ObjectNode body) {
        require(body.path("review_only").isBoolean());
        ObjectNode params = obj().put("p_backend", backendSecret()).put("p_owner", owner).put("p_kind", kind)
                .put("p_job", job).put("p_worker", worker).put("p_request", match(body, "request_id", CloudWorker.USAGE_ID))
                .put("p_amount", number(body, "amount", 0)).put("p_provider", match(body, "provider_id", "(deepseek|bailian)_[A-Za-z0-9_-]{1,100}"))
                .put("p_review_only", body.get("review_only").booleanValue());
        return db.rpc(token, "workbench_capture_direct_receipt", params);
    }
}
