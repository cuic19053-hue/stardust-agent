package website.stardust.cloud;

import static website.stardust.cloud.CloudTasksInput.*;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.JsonNodeFactory;
import com.fasterxml.jackson.databind.node.NullNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.Set;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.server.ResponseStatusException;

@RestController
@RequestMapping("/v1/worker")
class CloudWorker {
    private final SupabaseClient client;
    private final CloudWorkerMeter meter;
    static final JsonNodeFactory JSON = JsonNodeFactory.instance;
    static final String USAGE_ID = "(?:o2x1_|o90v1_|m12_)?[a-f0-9]{32}";
    private static final Set<String> STEPS = Set.of("preparing_inputs", "model_request", "draft_saved",
        "planning_outline", "planning_figure", "writing_and_existing_review", "drawing", "checking_figure_text",
        "assembling_document", "rendering_pages", "saving_artifacts");

    CloudWorker(SupabaseClient client, CloudWorkerMeter meter) {
        this.client = client;
        this.meter = meter;
    }

    static String capability(String header) {
        String credential = CloudIdentity.token(header);
        if (credential.length() < 32) throw new ResponseStatusException(HttpStatus.FORBIDDEN);
        return credential; // The DB checks the capability and active lease in every transaction.
    }

    static void lease(ObjectNode args) {
        match(args, "id", ID);
        match(args, "lease", ID);
    }

    static JsonNode queue(SupabaseClient client, String secret, String action, ObjectNode args) {
        ObjectNode params = JSON.objectNode().put("p_secret", secret).put("p_action", action);
        params.set("p_args", args);
        return client.rpc(client.publicKey(), "material_worker_rpc", params);
    }

    static ObjectNode scoped(String secret, ObjectNode args) {
        lease(args);
        return JSON.objectNode().put("p_secret", secret).put("p_job_id", args.get("id").textValue())
            .put("p_lease", args.get("lease").textValue());
    }

    @PostMapping("/{action:claim|heartbeat|checkpoint|finish}")
    JsonNode lifecycle(@RequestHeader("Authorization") String auth, @PathVariable String action,
                       @RequestBody ObjectNode args) {
        String secret = capability(auth);
        switch (action) {
            case "claim" -> {
                fields(args);
                JsonNode job = queue(client, secret, action, args);
                if (job == null || job.isNull()) return NullNode.instance;
                // The cloud inference relay retrieves encrypted BYOK config separately.
                if (job.path("payload") instanceof ObjectNode snapshot) snapshot.remove(Set.of("config_ciphertext", "config"));
                return job;
            }
            case "heartbeat" -> fields(args, "id", "lease");
            case "checkpoint" -> {
                fields(args, "id", "lease", "step", "partial");
                require(STEPS.contains(text(args, "step", 1, 100)));
                if (args.has("partial")) {
                    ObjectNode partial = fields(args.get("partial"), "partial_content", "worker_version");
                    if (partial.has("worker_version")) text(partial, "worker_version", 1, 160);
                    if (partial.has("partial_content")) {
                        require(args.path("step").asText().equals("draft_saved"));
                        text(partial, "partial_content", 0, 40000);
                    }
                }
            }
            case "finish" -> {
                fields(args, "id", "lease", "status", "result", "error");
                String status = match(args, "status", "completed|needs_review|failed");
                if (args.has("error")) text(args, "error", 0, 400);
                if (status.equals("completed")) {
                    JsonNode result = args.path("result");
                    require(result.isObject());
                    // The result is a model/renderer document. The apply transaction alone issues apply receipts.
                    for (String reserved : Set.of("applied","conflict_status","lease","calls","trusted_submission",
                            "owner_id","project_id","idempotency","payload","config_ciphertext"))
                        require(!result.has(reserved));
                } else {
                    fields(args.path("result"), "error_code", "http_status", "worker_version");
                }
            }
            default -> throw new ResponseStatusException(HttpStatus.NOT_FOUND);
        }
        lease(args);
        return queue(client, secret, action, args);
    }

    @PostMapping("/context")
    JsonNode context(@RequestHeader("Authorization") String auth, @RequestBody ObjectNode args) {
        fields(args, "id", "lease");
        return client.rpc(client.publicKey(), "material_worker_context", scoped(capability(auth), args));
    }

    @PostMapping("/byok")
    JsonNode byok(@RequestHeader("Authorization") String auth, @RequestBody ObjectNode args) {
        fields(args, "id", "lease", "call_id", "operation");
        ObjectNode params = scoped(capability(auth), args)
            .put("p_call_id", match(args, "call_id", ID))
            .put("p_operation", match(args, "operation", "text|image"));
        return client.rpc(client.publicKey(), "material_worker_authorize_byok", params);
    }

    @PostMapping("/interaction")
    JsonNode interaction(@RequestHeader("Authorization") String auth, @RequestBody ObjectNode args) {
        fields(args, "id", "lease", "request_id", "model", "input_text", "output_text", "status", "error_code");
        ObjectNode params = scoped(capability(auth), args)
            .put("p_request_id", match(args, "request_id", USAGE_ID))
            .put("p_model", match(args, "model", "deepseek-v4(?:\\.1)?-flash|gpt-image-2"))
            .put("p_input_text", text(args, "input_text", 0, 200000))
            .put("p_output_text", text(args, "output_text", 0, 200000))
            .put("p_status", match(args, "status", "started|completed|failed|unknown"));
        if (args.hasNonNull("error_code")) params.put("p_error_code", match(args, "error_code", "[A-Z_]{1,80}"));
        return client.rpc(client.publicKey(), "material_worker_record_model_interaction", params);
    }

    @PostMapping("/{action:reserve|settle|refund|switch}")
    JsonNode charge(@RequestHeader("Authorization") String auth, @PathVariable String action,
                    @RequestBody ObjectNode args) {
        return meter.decide(capability(auth), action, args);
    }
}
