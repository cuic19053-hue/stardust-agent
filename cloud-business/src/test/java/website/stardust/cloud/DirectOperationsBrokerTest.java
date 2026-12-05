package website.stardust.cloud;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.Mockito.*;
import static website.stardust.cloud.DirectMaterialData.JSON;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.Arrays;
import java.util.Base64;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.mock.env.MockEnvironment;
import org.springframework.mock.web.MockHttpServletRequest;
import org.springframework.web.context.request.RequestContextHolder;
import org.springframework.web.context.request.ServletRequestAttributes;
import org.springframework.web.server.ResponseStatusException;

class DirectOperationsBrokerTest {
    private static final String PROJECT = "1".repeat(32);
    private static final String JOB = "2".repeat(32);
    private static final String OWNER = "00000000-0000-0000-0000-000000000001";
    private static final String AUTH = "Bearer jwt";
    private final ObjectMapper json = new ObjectMapper();
    private final SupabaseClient db = mock(SupabaseClient.class);
    private final DirectEngine engine = mock(DirectEngine.class);

    @BeforeEach void session() {
        var request = new MockHttpServletRequest();
        request.setAttribute("stardust.verified.user", OWNER);
        RequestContextHolder.setRequestAttributes(new ServletRequestAttributes(request));
        when(engine.brokerEnabled()).thenReturn(true);
    }

    @AfterEach void clearSession() { RequestContextHolder.resetRequestAttributes(); }

    @Test void resultPagesRequireConsistentContentAndOwnedJob() throws Exception {
        var data = new DirectMaterialData(db, mock(CloudProjects.class), engine, "", true, true);
        ObjectNode row = JSON.objectNode().put("owner_id", OWNER).put("project_id", PROJECT).put("id", JOB);
        row.putObject("result").put("content", "a".repeat(2_500_010));
        byte[] encoded = json.writeValueAsBytes(row);
        String digest = DirectMaterialJobs.hex(encoded);
        when(engine.compute(eq(AUTH), eq("ops-material-result"), any())).thenAnswer(call -> {
            ObjectNode request = call.getArgument(2);
            assertEquals(PROJECT, request.path("project_id").asText());
            assertEquals(JOB, request.path("id").asText());
            int offset = request.path("offset").asInt();
            if (offset > 0) assertEquals(digest, request.path("digest").asText());
            byte[] piece = Arrays.copyOfRange(encoded, offset, Math.min(offset + 2_500_000, encoded.length));
            return JSON.objectNode().put("offset", offset).put("size", encoded.length).put("digest", digest)
                    .put("page", Base64.getEncoder().encodeToString(piece));
        });
        assertEquals(row, data.raw(AUTH, PROJECT, JOB));
        encoded[encoded.length - 2] ^= 1;
        assertThrows(ResponseStatusException.class, () -> data.raw(AUTH, PROJECT, JOB));
        verifyNoInteractions(db);
    }

    @Test void followupRequiresRulesAndPreservesOriginalRequestIdentity() {
        var runs = new DirectAgentRuns(json, db, new MockEnvironment().withProperty("CLOUD_REVIEW_ENABLED", "true"), engine);
        var args = JSON.objectNode().put("project_id", PROJECT).put("mode", "rules").put("key", "saved:fixture")
                .put("fingerprint", "0".repeat(64)).put("origin", "section_generation")
                .put("graph_version", "proposal-review-cloud-v2").put("parent_id", JOB);
        var receipt = JSON.objectNode().put("id", JOB).put("status", "pending");
        when(db.get(eq("jwt"), eq("projects"), any())).thenReturn(JSON.arrayNode().add(JSON.objectNode().put("id", PROJECT)));
        when(engine.compute(AUTH, "ops-review-followup", args)).thenReturn(receipt);
        assertEquals(receipt, runs.engineReview("submit", AUTH, args));
        assertThrows(ResponseStatusException.class, () -> runs.engineReview("submit", AUTH, args.deepCopy().put("mode", "model")));
        verify(engine).compute(AUTH, "ops-review-followup", args);
        verify(db, never()).rpc(any(), any(), any());
    }
}
