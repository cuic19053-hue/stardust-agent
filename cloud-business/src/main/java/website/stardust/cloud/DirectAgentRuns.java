package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.Map;
import java.util.HexFormat;
import java.time.Instant;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import java.nio.charset.StandardCharsets;
import java.util.Set;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.core.env.Environment;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.server.ResponseStatusException;

@RestController
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectAgentRuns {
    private final ObjectMapper json;
    private final SupabaseClient db;
    private final Environment env;
    private final DirectEngine engine;
    DirectAgentRuns(ObjectMapper json, SupabaseClient db, Environment env, DirectEngine engine) {
        this.json=json; this.db=db; this.env=env; this.engine=engine;
    }

    private String secret() {
        String secret = env.getProperty("WORKBENCH_BACKEND_SECRET","");
        if (secret.isBlank()) throw SupabaseClient.unavailable();
        return secret;
    }

    private JsonNode journal(String auth, String action, ObjectNode args) {
        String project = args.path("project_id").asText("");
        DirectAi.own(db,auth,project);
        if (engine.brokerEnabled()) {
            journalContract(action, args);
            return engine.compute(auth, "ops-journal-" + action.replace('_', '-'), args);
        }
        var body = json.createObjectNode().put("p_action",action).put("p_secret",secret());
        body.set("p_args",args);
        return db.rpc(CloudIdentity.token(auth),"proposal_agent_turn",body);
    }

    private static void journalContract(String action, ObjectNode args) {
        switch (action) {
            case "recent", "detail" -> CloudTasksInput.fields(args, "project_id", "id", "offset");
            case "resolve" -> CloudTasksInput.fields(args, "project_id", "id", "lease");
            case "lookup" -> CloudTasksInput.fields(args, "project_id", "id", "lease", "key_hash", "request_hash", "message");
            case "open", "open_v2" -> {
                CloudTasksInput.fields(args, "project_id", "id", "lease", "key_hash", "request_hash", "message", "snapshot", "input_digest");
                CloudTasksInput.require(args.at("/snapshot/project/id").equals(args.path("project_id")));
            }
            case "begin" -> CloudTasksInput.fields(args, "project_id", "id", "lease", "idx", "kind", "request_hash", "keyed_trial");
            case "record" -> CloudTasksInput.fields(args, "project_id", "id", "lease", "idx", "result");
            case "complete" -> CloudTasksInput.fields(args, "project_id", "id", "lease", "result");
            case "suspend" -> CloudTasksInput.fields(args, "project_id", "id", "lease");
            default -> throw new ResponseStatusException(HttpStatus.NOT_FOUND);
        }
        if (Set.of("detail", "resolve", "begin", "record", "complete", "suspend").contains(action))
            CloudTasksInput.match(args, "id", CloudTasksInput.ID);
        if (!Set.of("recent", "detail", "resolve", "lookup").contains(action))
            CloudTasksInput.match(args, "lease", "[a-f0-9]{64}");
    }

    @PostMapping("/v1/engine/journal/{action}")
    JsonNode record(@PathVariable String action, @RequestHeader("Authorization") String auth, @RequestBody ObjectNode args) {
        if (!Set.of("open","open_v2","lookup","resolve","begin","record","complete","suspend","recent","detail").contains(action))
            throw new ResponseStatusException(HttpStatus.NOT_FOUND);
        return journal(auth,action,args);
    }

    @GetMapping("/api/projects/{project}/chat-runs")
    Map<String,JsonNode> turns(@PathVariable String project, @RequestHeader("Authorization") String auth,
                               @RequestParam(defaultValue="0") int offset) {
        return Map.of("runs",journal(auth,"recent",json.createObjectNode().put("project_id",project).put("offset",Math.max(0,offset))));
    }

    @GetMapping("/api/projects/{project}/chat-runs/{id}")
    JsonNode turn(@PathVariable String project,@PathVariable String id,@RequestHeader("Authorization") String auth) {
        JsonNode result = journal(auth,"detail",json.createObjectNode().put("project_id",project).put("id",id));
        if (result.isNull() || result.isEmpty()) throw new ResponseStatusException(HttpStatus.NOT_FOUND,"未找到这次对话");
        return result;
    }

    private boolean reviewsEnabled() {
        return env.getProperty("CLOUD_REVIEW_ENABLED", Boolean.class, false)
                && (engine.brokerEnabled() || env.getProperty("REVIEW_WORKER_SECRET","").length()==64
                && env.getProperty("WORKBENCH_BACKEND_SECRET","").length()==64);
    }

    private ObjectNode schedulerIdentity() {
        return json.createObjectNode().put("p_worker", env.getProperty("REVIEW_WORKER_SECRET", ""))
                .put("p_origin", DirectSchedulerOrigin.require(env.getProperty(DirectSchedulerOrigin.SETTING, "")));
    }

    @GetMapping("/api/reviews/capabilities")
    Map<String,Object> capabilities(@RequestHeader("Authorization") String auth) {
        boolean membership = env.getProperty("MEMBERSHIP_CHECKOUT_ENABLED", Boolean.class, false);
        boolean ready = reviewsEnabled();
        if (ready) {
            try {
                ready = (engine.brokerEnabled() ? engine.compute(auth, "ops-review-ready", json.createObjectNode())
                        : db.rpc(db.publicKey(), "proposal_review_scheduler_ready", schedulerIdentity())).asBoolean(false);
            } catch (ResponseStatusException ex) { ready=false; }
        }
        boolean ai = false;
        if (ready && !membership) {
            try { ai = engine.compute(null,"engine-capabilities",json.createObjectNode()).path("preset_enabled").asBoolean(); }
            catch (ResponseStatusException unavailable) { ai = false; }
        }
        return Map.of("enabled",ready,"execution","cloud_queue","ai_available",ai,
                "ai_label",membership ? "规则检查可用，AI 分章预审暂未开放"
                        : "平台 AI 预审（长文分章分段，每次调用预留 2 积分，各次按实际用量结算）");
    }

    private JsonNode review(String auth,String project,String action,ObjectNode args) {
        if (!reviewsEnabled()) throw new ResponseStatusException(HttpStatus.NOT_FOUND,"草稿预审尚未启用");
        DirectAi.own(db,auth,project);
        args.put("project_id",project);
        if (engine.brokerEnabled()) {
            switch (action) {
                case "list" -> CloudTasksInput.fields(args, "project_id");
                case "get" -> {
                    CloudTasksInput.fields(args, "project_id", "id");
                    CloudTasksInput.match(args, "id", CloudTasksInput.ID);
                }
                case "submit", "followup" -> {
                    CloudTasksInput.fields(args, "project_id", "key", "fingerprint", "mode", "parent_id", "origin", "graph_version");
                    CloudTasksInput.text(args, "key", 1, 160);
                    CloudTasksInput.match(args, "fingerprint", "[a-f0-9]{64}");
                    if (args.hasNonNull("parent_id")) CloudTasksInput.match(args, "parent_id", CloudTasksInput.ID);
                }
                default -> throw new ResponseStatusException(HttpStatus.NOT_FOUND);
            }
            return engine.compute(auth, "ops-review-" + action, args);
        }
        if (action.equals("submit")) {
            var rpc = schedulerIdentity().put("p_secret", secret());
            rpc.set("p_args", args);
            return db.rpc(CloudIdentity.token(auth), "proposal_review_submit_direct", rpc);
        }
        var rpc = json.createObjectNode().put("p_action",action);
        rpc.set("p_args",args);
        return db.rpc(CloudIdentity.token(auth),"proposal_review_api",rpc);
    }

    @GetMapping("/api/projects/{project}/reviews")
    JsonNode list(@RequestHeader("Authorization") String auth,@PathVariable String project) {
        return review(auth,project,"list",json.createObjectNode());
    }

    @GetMapping("/api/projects/{project}/reviews/{id}")
    JsonNode get(@RequestHeader("Authorization") String auth,@PathVariable String project,@PathVariable String id) {
        JsonNode result=review(auth,project,"get",json.createObjectNode().put("id",id));
        if (result.isNull() || result.isEmpty()) throw new ResponseStatusException(HttpStatus.NOT_FOUND,"检查任务不存在");
        return result;
    }

    @PostMapping("/api/projects/{project}/reviews")
    @ResponseStatus(HttpStatus.ACCEPTED)
    JsonNode submit(@RequestHeader("Authorization") String auth,@PathVariable String project,@RequestBody ObjectNode body) {
        CloudTasksInput.fields(body,"idempotency_key","fingerprint","mode","chapter_review","parent_id");
        String key = CloudTasksInput.text(body,"idempotency_key",1,160);
        String fp = CloudTasksInput.match(body,"fingerprint","[0-9a-f]{64}");
        String mode = body.path("mode").asText("rules");
        CloudTasksInput.require(Set.of("rules","model").contains(mode)
                && (!body.has("chapter_review") || body.get("chapter_review").isBoolean()));
        if (mode.equals("model") && env.getProperty("MEMBERSHIP_CHECKOUT_ENABLED", Boolean.class, false))
            throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "规则检查可用，AI 分章预审暂未开放。");
        if (mode.equals("model") && !engine.compute(null,"engine-capabilities",json.createObjectNode()).path("preset_enabled").asBoolean())
            throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE,"平台 AI 预审暂不可用");
        ObjectNode args=json.createObjectNode().put("key",key).put("fingerprint",fp).put("mode",mode).put("origin","manual")
                .put("graph_version",body.path("chapter_review").asBoolean()?"proposal-review-cloud-v3":"proposal-review-cloud-v2");
        if (body.hasNonNull("parent_id")) args.put("parent_id",CloudTasksInput.match(body,"parent_id","[a-f0-9]{32}"));
        JsonNode result = review(auth,project,"submit",args);
        if (flag(result.path("conflict"))) throw new ResponseStatusException(HttpStatus.CONFLICT,"检查输入已变化");
        if (flag(result.path("insufficient_credits"))) throw new ResponseStatusException(HttpStatus.PAYMENT_REQUIRED,"AI 预审需预留 2 积分");
        if (flag(result.path("invalid_input"))) throw new ResponseStatusException(HttpStatus.UNPROCESSABLE_ENTITY,"预审参数无效");
        if (flag(result.path("unavailable"))) throw SupabaseClient.unavailable();
        return result;
    }

    JsonNode savedReview(String auth, ObjectNode args) {
        CloudTasksInput.require("rules".equals(args.path("mode").asText()));
        return review(auth, args.path("project_id").asText(), "followup", args);
    }

    boolean brokerEnabled() { return engine.brokerEnabled(); }

    private static boolean flag(JsonNode value) {
        return value.isTextual() ? !value.textValue().isEmpty() : value.asBoolean(false);
    }

    @PostMapping("/v1/engine/reviews/{action:list|get|submit}")
    JsonNode engineReview(@PathVariable String action, @RequestHeader("Authorization") String auth, @RequestBody ObjectNode args) {
        if (action.equals("submit")) {
            // Automatic follow-up can schedule free rule checks only.
            CloudTasksInput.require("rules".equals(args.path("mode").asText()));
            if (engine.brokerEnabled()) return savedReview(auth, args);
        }
        return review(auth, args.path("project_id").asText(), action, args);
    }

    @PostMapping("/api/admin/configure-review-scheduler")
    JsonNode configure(@RequestHeader(name="X-Review-Ops-Token", defaultValue="") String token, @RequestBody ObjectNode body) {
        CloudTasksInput.fields(body, "enabled");
        CloudTasksInput.require(body.path("enabled").isBoolean());
        if (engine.brokerEnabled()) {
            if (token.length() < 32 || token.length() > 4096 || !token.matches("[!-~]+"))
                throw new ResponseStatusException(HttpStatus.FORBIDDEN);
            return engine.compute("Bearer " + token, "ops-review-configure", body);
        }
        DirectEngineResults.credential(token, env.getProperty("REVIEW_CONFIGURE_SECRET", ""));
        String worker = env.getProperty("REVIEW_WORKER_SECRET", "");
        if (worker.length() != 64) throw SupabaseClient.unavailable();
        boolean enabled = body.get("enabled").booleanValue();
        String origin = enabled ? DirectSchedulerOrigin.require(env.getProperty(DirectSchedulerOrigin.SETTING, "")) : null;
        ObjectNode args = json.createObjectNode().put("p_backend", secret()).put("p_worker", worker)
                .put("p_enabled", enabled).put("p_origin", origin);
        return db.rpc(db.publicKey(), "proposal_review_configure_direct", args);
    }

    @PostMapping("/api/reviews/internal/tick")
    JsonNode tick(@RequestHeader(name="X-Review-Timestamp", defaultValue="") String time,
                  @RequestHeader(name="X-Review-Signature", defaultValue="") String signature, @RequestBody ObjectNode body) {
        if (!reviewsEnabled()) throw new ResponseStatusException(HttpStatus.NOT_FOUND);
        String id = CloudTasksInput.match(body, "delivery_id", "[0-9a-f-]{36}");
        if (!time.matches("[0-9]{10,12}") || Math.abs(Instant.now().getEpochSecond()-Long.parseLong(time)) > 90)
            throw new ResponseStatusException(HttpStatus.FORBIDDEN);
        if (engine.brokerEnabled()) {
            CloudTasksInput.fields(body, "delivery_id");
            if (!signature.matches("[a-f0-9]{64}")) throw new ResponseStatusException(HttpStatus.FORBIDDEN);
            return engine.compute(null, "ops-review-tick", json.createObjectNode().put("delivery_id", id)
                    .put("timestamp", time).put("signature", signature));
        }
        try {
            Mac mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(env.getRequiredProperty("REVIEW_WORKER_SECRET").getBytes(StandardCharsets.UTF_8), "HmacSHA256"));
            String expected = HexFormat.of().formatHex(mac.doFinal(("stardust-review:" + id + ":" + time).getBytes(StandardCharsets.UTF_8)));
            DirectEngineResults.credential(signature, expected);
        } catch (java.security.GeneralSecurityException ex) { throw SupabaseClient.unavailable(); }
        return engine.compute(null, "review-tick", json.createObjectNode().put("delivery_id", id));
    }

    @PostMapping("/v1/worker/review-engine/{action}")
    JsonNode worker(@RequestHeader("Authorization") String auth,@PathVariable String action,@RequestBody ObjectNode args) {
        if (!reviewsEnabled()) throw new ResponseStatusException(HttpStatus.NOT_FOUND);
        // Broker workers execute the lease-bound commands locally inside the sealed engine.
        if (engine.brokerEnabled()) throw new ResponseStatusException(HttpStatus.FORBIDDEN);
        DirectEngineResults.credential(CloudIdentity.token(auth), env.getProperty("REVIEW_WORKER_SECRET", ""));
        if (action.equals("switch")) {
            CloudWorker.lease(args);
            ObjectNode job = json.createObjectNode().put("id", args.get("id").textValue()).put("lease", args.get("lease").textValue());
            JsonNode row = worker(auth, "context", job);
            if (!row.path("owner_id").asText().equals(args.path("owner").asText())) throw new ResponseStatusException(HttpStatus.FORBIDDEN);
            ObjectNode params = json.createObjectNode().put("p_server_secret", secret()).put("p_owner", row.get("owner_id").asText())
                    .put("p_key", CloudTasksInput.number(args, "api_key_id", 1))
                    .put("p_request", CloudTasksInput.match(args, "request_id", CloudWorker.USAGE_ID))
                    .put("p_kind", "review").put("p_job", args.get("id").asText()).put("p_lease", args.get("lease").asText());
            return db.rpc(db.publicKey(), "workbench_switch_to_direct", params);
        }
        if (!Set.of("health","claim","context","progress","save_report","event","model_begin",
                "model_result","checkpoint_get","checkpoint_put","checkpoint_writes","reserve","settle","refund","interaction",
                "yield","finish","recover","fail").contains(action))
            throw new ResponseStatusException(HttpStatus.NOT_FOUND);
        var rpc=json.createObjectNode().put("p_secret",CloudIdentity.token(auth)).put("p_action",action);
        rpc.set("p_args",args);
        return db.rpc(db.publicKey(),"proposal_review_worker",rpc);
    }
}
