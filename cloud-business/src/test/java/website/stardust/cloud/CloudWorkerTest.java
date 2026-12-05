package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.fasterxml.jackson.databind.node.JsonNodeFactory;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;
import org.springframework.http.HttpStatus;
import org.springframework.web.server.ResponseStatusException;
import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.Mockito.*;

class CloudWorkerTest {
    private static final JsonNodeFactory JSON = JsonNodeFactory.instance;
    private static final String SECRET = "w".repeat(32), REQUEST = "o2x1_" + "c".repeat(32);
    private final SupabaseClient client = mock(SupabaseClient.class);
    private static final String JAVA = "j".repeat(32);
    private final CloudWorkerMeter meter = new CloudWorkerMeter(client, JAVA, "v".repeat(32));
    private final CloudWorker worker = new CloudWorker(client,meter);

    CloudWorkerTest() { when(client.publicKey()).thenReturn("public"); }
    private ObjectNode lease() { return JSON.objectNode().put("id","a".repeat(32)).put("lease","b".repeat(32)); }
    private ObjectNode paidSection() {
        var ctx = JSON.objectNode().put("owner_id","from-db").put("kind","section");
        ctx.putObject("payload").put("paid",true).put("platform",true);
        when(client.rpc(eq("public"),eq("material_worker_context"),any())).thenReturn(ctx);
        return ctx;
    }

    @Test void onlyAnAttestedPriceAndReceiptCanSettle() {
        var args = lease().put("request_id",REQUEST).put("amount",0).put("provider_id","provider-receipt_1")
                .put("proof","ca1674597c8103191d3e41c0feaedfcf429c7d4303e42e0438dc69b21ea13ebe");
        when(client.rpc(eq("public"),eq("material_java_worker_meter"),any()))
                .thenReturn(JSON.objectNode().put("status","settled"));
        assertEquals("settled",meter.decide(SECRET,"settle",args).get("status").asText());
        args.put("amount",1);
        assertEquals(403,assertThrows(ResponseStatusException.class,
            () -> meter.decide(SECRET,"settle",args)).getStatusCode().value());
        verify(client,times(1)).rpc(eq("public"),eq("material_java_worker_meter"),any());
    }

    @Test void onlyConfirmedFundsRefusalIs402AndByokCannotReserve() {
        var ctx = paidSection();
        var args = lease().put("request_id",REQUEST).put("model","deepseek-v4-flash").put("api_key_id",7)
            .put("proof","fde806279f54ed9b152df1bf998066b3addc8e1129bae788496edefd751a5bac");
        when(client.rpc(eq("public"),eq("material_java_worker_meter"),any()))
            .thenThrow(new ResponseStatusException(HttpStatus.CONFLICT,"可用积分不足"))
            .thenThrow(new ResponseStatusException(HttpStatus.CONFLICT,"RPC conflict"));
        for (int status : new int[]{402,409})
            assertEquals(status,assertThrows(ResponseStatusException.class,
                () -> meter.decide(SECRET,"reserve",args)).getStatusCode().value());
        ((ObjectNode)ctx.get("payload")).put("platform",false);
        assertEquals(403,assertThrows(ResponseStatusException.class,
            () -> meter.decide(SECRET,"reserve",args)).getStatusCode().value());
        verify(client,times(2)).rpc(eq("public"),eq("material_java_worker_meter"),any());
    }

    @Test void switchUsesBothCapabilitiesAndDerivesOwnerInsideTheTransaction() {
        paidSection();
        var args = lease().put("request_id",REQUEST).put("api_key_id",7)
            .put("proof","928e54cb34d39b238fea75d98cc82a85ea156675b2b9fea167ac2686f95fbf76");
        when(client.rpc(eq("public"),eq("material_java_worker_meter"),any())).thenReturn(JSON.booleanNode(true));
        assertTrue(meter.decide(SECRET,"switch",args).booleanValue());
        var captured = ArgumentCaptor.forClass(JsonNode.class);
        verify(client).rpc(eq("public"),eq("material_java_worker_meter"),captured.capture());
        ObjectNode expected = JSON.objectNode().put("p_worker", SECRET).put("p_java", JAVA).put("p_action", "switch");
        expected.set("p_args", args.deepCopy().without("proof"));
        assertEquals(expected, captured.getValue());
    }

    @Test void workerFieldsAndLeaseAreScopedWithoutFreezingResultSchema() {
        var args = lease().put("status","completed");
        var result = args.putObject("result").put("new_report_property","ok");
        worker.lifecycle("Bearer " + SECRET,"finish",args);
        var captured = ArgumentCaptor.forClass(JsonNode.class);
        verify(client).rpc(eq("public"),eq("material_worker_rpc"),captured.capture());
        assertEquals(SECRET,captured.getValue().get("p_secret").asText());
        result.put("applied",true);
        assertThrows(ResponseStatusException.class,() -> worker.lifecycle("Bearer " + SECRET,"finish",args));
        var op = lease().put("call_id","d".repeat(32)).put("operation","text");
        worker.byok("Bearer " + SECRET,op);
        op.put("owner_id","injected");
        assertThrows(ResponseStatusException.class,() -> worker.byok("Bearer " + SECRET,op));
        assertThrows(ResponseStatusException.class,() -> worker.lifecycle("Bearer short","claim",JSON.objectNode()));
    }
}
