package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import static website.stardust.cloud.DirectBillingBroker.Operation.*;
import jakarta.servlet.http.HttpServletRequest;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.time.Instant;
import java.util.*;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.server.ResponseStatusException;
import static com.fasterxml.jackson.databind.node.JsonNodeFactory.instance;

@RestController
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectBillingAdmin {
    private final DirectBillingBroker broker;
    private final DirectBillingSettings settings;
    private final DirectBillingProvider provider;
    private final DirectBillingReceipts receipts;
    private final SupabaseClient db;
    private final DirectBillingUsage usage;

    DirectBillingAdmin(DirectBillingSettings settings, DirectBillingProvider provider, DirectBillingReceipts receipts, SupabaseClient db, DirectBillingUsage usage, DirectBillingBroker broker) {
        this.broker = broker;
        this.usage = usage;
        this.settings = settings;
        this.provider = provider;
        this.receipts = receipts;
        this.db = db;
    }

    @GetMapping("/api/admin/profit-summary")
    ResponseEntity<ObjectNode> profit(HttpServletRequest req) {
        if (broker.enabled()) return broker.call(PROFIT, req);
        dashboard(req);
        throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE,"真实卡密销售与上游成本对账尚未接通，暂不提供利润结论");
    }

    @GetMapping("/api/admin/usage-details")
    ResponseEntity<ObjectNode> details(HttpServletRequest req, @RequestParam(defaultValue="50") int limit,
            @RequestParam(defaultValue="0") int offset, @RequestParam(name="project_id",required=false) String project) {
        if (broker.enabled()) {
            Map<String,String> query = new HashMap<>();
            query.put("limit", Integer.toString(Math.max(1, Math.min(200, limit))));
            query.put("offset", Integer.toString(Math.max(0, offset)));
            if (project != null) query.put("project_id", project);
            return broker.exchange(DETAILS, req, Map.copyOf(query), null);
        }
        dashboard(req);
        String jwt = CloudIdentity.token(req.getHeader("Authorization"));
        return ResponseEntity.ok(usage.report(jwt,project,limit,offset,true).put("billing_status","provider_cost_reconciliation_pending"));
    }

    @GetMapping("/api/admin/provider-health")
    ResponseEntity<ObjectNode> health(HttpServletRequest req) {
        if (broker.enabled()) return broker.call(HEALTH, req);
        dashboard(req);
        return ResponseEntity.ok(providerHealth());
    }

    private ObjectNode providerHealth() {
        long key = settings.keyId();
        var result = instance.objectNode().put("account_login",false).put("usage_query",false)
                .put("key_bound",false).put("preset_enabled",settings.presetEnabled());
        var models = result.putArray("models_listed");
        try { result.put("station_health_http",provider.health()); }
        catch (ResponseStatusException e) { result.put("station_health_error","Unavailable"); }
        try {
            JsonNode keys = provider.read("/api/v1/keys?page=1&page_size=100").path("items");
            result.put("account_login",true);
            for (JsonNode row : keys) {
                if (row.path("id").asLong() == key && row.path("group_id").asLong() == 127 && "active".equals(row.path("status").asText()))
                    result.put("key_bound",true);
            }
        } catch (ResponseStatusException e) { return result.put("error","工作台服务账户暂不可用"); }
        try {
            JsonNode receipt = receipts.inspect("0".repeat(32),key);
            result.put("usage_query",Set.of("confirmed","receipt_not_found").contains(receipt.path("status").asText()));
        } catch (ResponseStatusException | IllegalArgumentException ignored) { }
        try {
            JsonNode rows = provider.read("/api/v1/usage?page=1&page_size=100&api_key_id=" + key);
            if (!rows.isArray()) rows = rows.path("items");
            ObjectNode audit = result.putObject("official_price_sample_audit");
            for (String model : List.of("deepseek-v4-flash","gpt-image-2")) {
                int verified = 0, invalid = 0;
                for (JsonNode row : rows) {
                    if (!row.path("api_key_id").isIntegralNumber() || row.get("api_key_id").asLong() != key
                            || !model.equals(row.path("model").asText())) continue;
                    try { DirectBillingReceipts.charge(row,model,"o2x1_"); verified++; }
                    catch (IllegalArgumentException | ArithmeticException e) { invalid++; }
                }
                audit.putObject(model).put("verified",verified).put("unverifiable",invalid);
            }
        } catch (ResponseStatusException e) { result.put("official_price_sample_audit","unavailable"); }
        if (!settings.value("WOPALLY_WORKBENCH_API_KEY").isBlank()) {
            try {
                var names = new TreeSet<String>();
                for (JsonNode row : provider.models()) {
                    String name = row.path("id").asText();
                    if (Set.of("deepseek-v4-flash","gpt-image-2").contains(name)) names.add(name);
                }
                names.forEach(models::add);
            } catch (ResponseStatusException ignored) { }
        }
        return result;
    }

    @PostMapping("/api/admin/provider-usage")
    ResponseEntity<ObjectNode> inspect(HttpServletRequest req,@RequestBody ObjectNode input) {
        if (!broker.enabled()) operator(req);
        String id = input.path("request_id").asText("");
        if (!id.matches(DirectBillingReceipts.REQUEST_ID)) throw new ResponseStatusException(HttpStatus.UNPROCESSABLE_ENTITY,"用量编号无效");
        if (broker.enabled()) {
            CloudTasksInput.fields(input, "request_id");
            return broker.json(INSPECT, req, instance.objectNode().put("request_id", id));
        }
        if (settings.keyId() <= 0) throw SupabaseClient.unavailable();
        return ResponseEntity.ok(receipts.inspect(id,settings.keyId()));
    }

    @PostMapping("/api/admin/configure-reconcile-scheduler")
    ResponseEntity<? extends JsonNode> configure(HttpServletRequest req) {
        if (broker.enabled()) return broker.call(CONFIGURE, req);
        operator(req);
        return ResponseEntity.ok(worker("configure_scheduler",instance.objectNode()));
    }

    @PostMapping("/api/admin/reconcile-usage")
    ResponseEntity<ObjectNode> reconcile(HttpServletRequest req) {
        if (broker.enabled()) return broker.call(RECONCILE, req);
        return ResponseEntity.ok(reconcileLocal(req));
    }

    private ObjectNode reconcileLocal(HttpServletRequest req) {
        String secret = requireConfigured("BILLING_DIAGNOSTIC_TOKEN");
        boolean background;
        if (equal(secret,req.getHeader("x-billing-probe-token"))) {
            background = "background".equals(req.getHeader("x-billing-scheduler-mode"));
        } else {
            String timestamp = req.getHeader("x-billing-scheduler-timestamp");
            if (!validTick(timestamp,req.getHeader("x-billing-scheduler-signature"),secret,Instant.now().getEpochSecond()))
                throw forbidden();
            String status = worker("scheduler_tick",instance.objectNode().put("timestamp",Long.parseLong(timestamp))).path("status").asText();
            if (Set.of("duplicate","expired").contains(status)) return batch("idle",0,0);
            if (!"accepted".equals(status)) throw SupabaseClient.unavailable();
            background = true;
        }
        int processed = 0;
        long alerts = 0, started = System.nanoTime();
        String status = "idle";
        while (processed < 5 && System.nanoTime() - started < 15_000_000_000L) {
            JsonNode job = worker("claim",instance.objectNode());
            status = job.path("status").asText();
            if ("claimed".equals(status)) status = resolve(job);
            else if (!"idle".equals(status)) throw SupabaseClient.unavailable();
            if (!background) {
                long count = DirectBilling.units(worker("alerts",instance.objectNode()),"alert_count");
                if (count < 0) throw SupabaseClient.unavailable();
                alerts += count;
            }
            if ("idle".equals(status)) break;
            processed++;
        }
        return batch(status,processed,alerts);
    }

    private static ObjectNode batch(String status,int processed,long alerts) {
        return instance.objectNode().put("status",status).put("processed",processed).put("alert_count",alerts);
    }

    private String resolve(JsonNode job) {
        String id = job.path("request_id").asText();
        ObjectNode args = instance.objectNode().put("request_id",id).put("lease_id",job.path("lease_id").asText());
        long key = job.path("api_key_id").asLong(0);
        if (key <= 0) return outcome("replay_direct",args);
        JsonNode receipt;
        try { receipt = receipts.inspect(id,key); }
        catch (ResponseStatusException | IllegalArgumentException e) { return outcome("defer",args.put("reason","provider_unavailable")); }
        String reason = receipt.path("status").asText();
        if (reason.equals("confirmed")) {
            if (job.path("model").equals(receipt.path("model"))) {
                args.set("actual_micro_cny",receipt.required("actual_micro_cny"));
                args.set("provider_request_id",receipt.required("provider_request_id"));
                return outcome("complete",args);
            }
            reason = "model_mismatch";
        }
        return outcome("defer",args.put("reason",reason));
    }
    private String outcome(String action,ObjectNode args) {
        String status = worker(action,args).path("status").asText("");
        if (status.isBlank()) throw SupabaseClient.unavailable();
        return status;
    }
    private JsonNode worker(String action,ObjectNode args) {
        ObjectNode params = instance.objectNode().put("p_backend_secret",requireConfigured("WORKBENCH_BACKEND_SECRET"))
                .put("p_worker_secret",requireConfigured("BILLING_DIAGNOSTIC_TOKEN"));
        String rpc = switch (action) {
            case "configure_scheduler" -> {
                params.put("p_origin", DirectSchedulerOrigin.require(settings.value(DirectSchedulerOrigin.SETTING)));
                yield "billing_reconciliation_scheduler_direct";
            }
            case "scheduler_tick" -> {
                params.set("p_timestamp",args.required("timestamp"));
                yield "billing_reconciliation_scheduler_tick";
            }
            default -> {
                params.put("p_action",action).set("p_args",args);
                yield "billing_reconciliation_worker";
            }
        };
        JsonNode result = db.rpc(db.publicKey(),rpc,params,java.time.Duration.ofSeconds(4));
        if (result == null || !result.isObject()) throw SupabaseClient.unavailable();
        return result;
    }

    static boolean validTick(String timestamp,String signature,String secret,long now) {
        if (timestamp == null || !timestamp.matches("[0-9]{10}") || signature == null || !signature.matches("[a-f0-9]{64}"))
            return false;
        long tick = Long.parseLong(timestamp);
        return tick % 60 == 0 && now - tick >= -10 && now - tick <= 90 && MessageDigest.isEqual(
                HexFormat.of().parseHex(signature), DirectBilling.hmac(secret.getBytes(StandardCharsets.UTF_8),
                        ("stardust-billing-tick:" + timestamp).getBytes(StandardCharsets.UTF_8)));
    }

    private void dashboard(HttpServletRequest req) {
        if (!equal(requireConfigured("ADMIN_DASHBOARD_TOKEN"),req.getHeader("x-admin-token"))) throw forbidden();
    }
    private void operator(HttpServletRequest req) {
        if (!equal(requireConfigured("BILLING_DIAGNOSTIC_TOKEN"),req.getHeader("x-billing-probe-token"))) throw forbidden();
    }
    private String requireConfigured(String key) {
        String s = settings.value(key);
        if (s.isEmpty()) throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE,"管理服务凭据尚未配置");
        return s;
    }
    private static boolean equal(String expected,String supplied) {
        return supplied != null && MessageDigest.isEqual(expected.getBytes(StandardCharsets.UTF_8),supplied.getBytes(StandardCharsets.UTF_8));
    }
    private static ResponseStatusException forbidden() { return new ResponseStatusException(HttpStatus.FORBIDDEN,"无权执行此操作"); }
}
