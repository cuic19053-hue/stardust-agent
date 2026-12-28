package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.UUID;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.DeleteMapping;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.server.ResponseStatusException;

@RestController
@ConditionalOnProperty(name = "stardust.direct-workbench", havingValue = "true")
class DirectPurchaseEntitlements {
    private final SupabaseClient db;
    private final String capability;

    DirectPurchaseEntitlements(SupabaseClient db, @Value("${PURCHASE_BACKEND_SECRET:}") String capability) {
        this.db = db;
        this.capability = capability;
    }

    @GetMapping("/api/purchases/entitlements")
    ObjectNode state(@RequestHeader("Authorization") String auth,
                     @RequestParam(value = "project_id", required = false) String projectId) {
        return read(auth, "workbench_purchase_entitlements", projectId);
    }

    @PostMapping("/api/projects/{id}/purchase-entitlement")
    ObjectNode bind(@RequestHeader("Authorization") String auth, @PathVariable("id") String projectId) {
        return read(auth, "workbench_bind_purchased_project", projectId);
    }

    @PostMapping("/api/projects/{id}/redeem-single-project-card")
    ObjectNode redeemSingleProjectCard(@RequestHeader("Authorization") String auth,
                                     @PathVariable("id") String projectId, @RequestBody JsonNode body) {
        checkProject(projectId);
        String code = body.path("code").isTextual() ? body.path("code").asText().strip() : "";
        if (!code.matches("(?i)SDP-[0-9a-f]{32}"))
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "请核对单项目卡的完整兑换码。");
        try {
            return object(db.rpc(CloudIdentity.token(auth), "workbench_redeem_single_project_card",
                    DirectProjectStore.obj().put("p_code", code).put("p_project_id", projectId)));
        } catch (ResponseStatusException error) {
            String message = switch (error.getStatusCode().value()) {
                case 404 -> "项目不存在或你无权使用，请回到自己名下的项目后再试。";
                case 409 -> "该项目已有权益，或这张卡已绑定到另一个项目。";
                case 410 -> "卡密无效、已使用或已退款，请核对订单中的兑换码。";
                default -> null;
            };
            if (message == null) throw error;
            throw new ResponseStatusException(error.getStatusCode(), message);
        }
    }

    @PostMapping("/api/purchases/redeem-account-card")
    ObjectNode redeemAccountCard(@RequestHeader("Authorization") String auth, @RequestBody JsonNode body) {
        String code = body.path("code").isTextual() ? body.path("code").asText().strip() : "";
        if (!code.matches("(?i)SD[FL]-[0-9a-f]{32}"))
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "请核对五项目包或终身卡的完整兑换码。");
        try {
            return object(db.rpc(CloudIdentity.token(auth), "workbench_redeem_account_purchase_card",
                    DirectProjectStore.obj().put("p_code", code)));
        } catch (ResponseStatusException error) {
            String message = switch (error.getStatusCode().value()) {
                case 409 -> "当前账号已有终身权益，这张卡未消耗。";
                case 410 -> "卡密无效、已使用或已退款，请核对订单中的兑换码。";
                default -> null;
            };
            if (message == null) throw error;
            throw new ResponseStatusException(error.getStatusCode(), message);
        }
    }

    private ObjectNode read(String auth, String function, String projectId) {
        checkProject(projectId);
        ObjectNode args = DirectProjectStore.obj().put("p_project_id", projectId);
        return object(db.rpc(CloudIdentity.token(auth), function, args));
    }

    @GetMapping("/api/purchases/workspace")
    ObjectNode workspaceList(@RequestHeader("Authorization") String auth,
                             @RequestParam(defaultValue = "0") int offset) {
        if (offset < 0) throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "无效的分页位置");
        return workspace(auth, "list", null, offset);
    }

    @GetMapping("/api/purchases/workspace/{id}")
    ObjectNode workspaceRead(@RequestHeader("Authorization") String auth, @PathVariable("id") String projectId) {
        return workspace(auth, "read", projectId, 0);
    }

    @PostMapping("/api/purchases/workspace/{id}")
    ObjectNode workspacePublish(@RequestHeader("Authorization") String auth, @PathVariable("id") String projectId) {
        return workspace(auth, "publish", projectId, 0);
    }

    @DeleteMapping("/api/purchases/workspace/{id}")
    ObjectNode workspaceWithdraw(@RequestHeader("Authorization") String auth, @PathVariable("id") String projectId) {
        return workspace(auth, "withdraw", projectId, 0);
    }

    private ObjectNode workspace(String auth, String action, String projectId, int offset) {
        checkProject(projectId);
        ObjectNode args = DirectProjectStore.obj().put("p_action", action)
                .put("p_project_id", projectId).put("p_offset", offset);
        return object(db.rpc(CloudIdentity.token(auth), "workbench_shared_workspace", args));
    }

    private static void checkProject(String projectId) {
        if (projectId != null && !projectId.matches("[A-Za-z0-9_-]{1,128}"))
            throw DirectProjectStore.missing();
    }

    private static ObjectNode object(JsonNode response) {
        if (response instanceof ObjectNode result) return result;
        throw SupabaseClient.unavailable();
    }

    static void requireProjectCoverage(SupabaseClient db, String auth, String projectId) {
        JsonNode allowed = db.rpc(CloudIdentity.token(auth), "workbench_membership_project_admission",
                DirectProjectStore.obj().put("p_project_id", projectId));
        if (allowed == null || !allowed.isBoolean()) throw SupabaseClient.unavailable();
        if (!allowed.booleanValue())
            throw new ResponseStatusException(HttpStatus.PAYMENT_REQUIRED, "当前项目尚未解锁，请购买套餐或兑换卡密。");
    }

    @GetMapping("/api/purchases/orders")
    ArrayNode orders(@RequestHeader("Authorization") String auth) {
        JsonNode result = db.rpc(CloudIdentity.token(auth), "workbench_purchase_orders", DirectProjectStore.obj());
        if (result instanceof ArrayNode rows) return rows;
        throw SupabaseClient.unavailable();
    }

    @GetMapping("/api/purchases/orders/{id}")
    ObjectNode orderStatus(@RequestHeader("Authorization") String auth, @PathVariable("id") UUID orderId) {
        return object(db.rpc(CloudIdentity.token(auth), "workbench_purchase_order",
                DirectProjectStore.obj().put("p_id", orderId.toString())));
    }

    // An internal checkout adapter opens an order after identifying the buyer.
    // The active HTTP routes stay read-only until a payment provider is wired.
    ObjectNode openOrder(String auth, String requestKey, String product, String projectId) {
        checkProject(projectId);
        return orderBackend(CloudIdentity.token(auth), "create", DirectProjectStore.obj()
                .put("request_key", requestKey).put("product", product).put("project_id", projectId));
    }

    // A trusted adapter provides a verified order reference, provider receipt
    // and actual amount; no browser identity is needed at callback time.
    ObjectNode confirmVerifiedPayment(UUID orderId, String paymentId, int paidFen) {
        return orderBackend(db.publicKey(), "confirm_payment", providerReceipt(orderId, paymentId, paidFen));
    }

    ObjectNode requestRefund(UUID orderId) {
        return orderBackend(db.publicKey(), "request_refund", DirectProjectStore.obj().put("order_id", orderId.toString()));
    }

    ObjectNode confirmVerifiedRefund(UUID orderId, UUID refundRequestId, String paymentId, String refundId, int refundedFen) {
        return orderBackend(db.publicKey(), "confirm_refund", providerReceipt(orderId, paymentId, refundedFen)
                .put("refund_request_id", refundRequestId.toString()).put("refund_id", refundId));
    }

    private static ObjectNode providerReceipt(UUID orderId, String paymentId, int amountFen) {
        return DirectProjectStore.obj().put("order_id", orderId.toString())
                .put("payment_id", paymentId).put("amount_fen", amountFen);
    }

    private ObjectNode orderBackend(String token, String action, ObjectNode args) {
        if (!capability.matches("[0-9a-f]{64}")) throw SupabaseClient.unavailable();
        return object(db.rpc(token, "workbench_purchase_order_backend", DirectProjectStore.obj()
                .put("p_secret", capability).put("p_action", action).set("p_args", args)));
    }
}
