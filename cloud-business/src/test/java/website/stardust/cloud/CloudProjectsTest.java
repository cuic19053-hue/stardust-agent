package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.Map;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.ResultActions;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.ArgumentMatchers.*;
import static org.mockito.Mockito.*;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;

class CloudProjectsTest {
    private static final String OWNER = "a0000000-0000-4000-8000-000000000001";
    private static final String OTHER = "a0000000-0000-4000-8000-000000000002";
    private static final String SERVICE = "project-fixture-internal-service-credential";
    private final ObjectMapper json = new ObjectMapper();
    private final SupabaseClient client = mock(SupabaseClient.class);
    private MockMvc mvc;

    @BeforeEach
    void setup() {
        when(client.user("owner-token")).thenReturn(json.createObjectNode().put("id", OWNER));
        when(client.user("other-token")).thenReturn(json.createObjectNode().put("id", OTHER));
        mvc = MockMvcBuilders.standaloneSetup(new CloudProjects(client))
                .addFilters(new CloudIdentity(SERVICE, "worker-only-local-test-credential-0123456789", client, json)).build();
    }

    private ResultActions call(String action, String token, ObjectNode body) throws Exception {
        return mvc.perform(post("/v1/projects/" + action).header("X-Stardust-Business", SERVICE)
                .header("Authorization", "Bearer " + token).contentType("application/json")
                .content(json.writeValueAsBytes(body)));
    }

    private ObjectNode input() {
        return json.createObjectNode().put("project_id", "legacy-id");
    }

    @Test
    void createsOwnerScopedRowAndReturnsDatabaseDefaults() throws Exception {
        when(client.write(eq("owner-token"), eq("POST"), eq("projects"), eq(Map.of("select", "*")), any()))
                .thenAnswer(inv -> {
                    ObjectNode inserted = ((ObjectNode)inv.getArgument(4)).deepCopy();
                    inserted.put("material_revision", 0);
                    return json.createArrayNode().add(inserted);
                });
        ObjectNode form = json.createObjectNode().put("owner_id", OTHER).put("id", "untrusted")
                .put("level", "\u00a0校级\u00a0").put("discipline", "😀".repeat(101)).put("title", "  ");
        call("create", "owner-token", form).andExpect(status().isOk())
                .andExpect(jsonPath("$.project.owner_id").value(OWNER))
                .andExpect(jsonPath("$.project.title").value("我的大创项目"))
                .andExpect(jsonPath("$.project.level").value("校级"))
                .andExpect(jsonPath("$.project.discipline").value("😀".repeat(100)))
                .andExpect(jsonPath("$.project.id").value(org.hamcrest.Matchers.matchesPattern("[a-f0-9]{32}")))
                .andExpect(jsonPath("$.project.material_revision").value(0));
    }

    @Test
    void listsOnlyTheVerifiedOwnersRowsAndPreservesLegacyShape() throws Exception {
        JsonNode row = json.createObjectNode().put("id", "legacy-id").put("state_json", "{\"x\":1}")
                .put("updated_at", "2026-10-01T01:02:03Z");
        JsonNode later = json.createObjectNode().put("id", "next-id").put("updated_at", "2026-10-02T01:02:03Z");
        when(client.get("owner-token", "projects", Map.of("select", "*", "owner_id", "eq." + OWNER,
                "order", "id.asc", "limit", "100"))).thenReturn(json.createArrayNode().add(row));
        when(client.get("owner-token", "projects", Map.of("select", "*", "owner_id", "eq." + OWNER,
                "order", "id.asc", "limit", "100", "id", "gt.legacy-id"))).thenReturn(json.createArrayNode().add(later));
        when(client.get("owner-token", "projects", Map.of("select", "*", "owner_id", "eq." + OWNER,
                "order", "id.asc", "limit", "100", "id", "gt.next-id"))).thenReturn(json.createArrayNode());
        call("list", "owner-token", json.createObjectNode().put("owner_id", OTHER))
                .andExpect(status().isOk()).andExpect(jsonPath("$.projects[0].id").value("next-id"))
                .andExpect(jsonPath("$.projects[1].state_json").value("{\"x\":1}"));
        when(client.get("owner-token", "projects", Map.of("select", "*", "owner_id", "eq." + OWNER,
                "id", "eq.legacy-id", "limit", "1"))).thenReturn(json.createArrayNode().add(row));
        call("get", "owner-token", input()).andExpect(status().isOk()).andExpect(jsonPath("$.project.id").value("legacy-id"));
    }

    @Test
    void nonOwnerSeesMissingAcrossReadsWritesAndDelete() throws Exception {
        var empty = json.createArrayNode();
        String token = "other-token";
        when(client.get(token, "projects", Map.of("select", "*", "owner_id", "eq." + OTHER,
                "id", "eq.legacy-id", "limit", "1"))).thenReturn(empty);
        when(client.write(eq(token), eq("PATCH"), eq("projects"), eq(Map.of("select", "*", "owner_id", "eq." + OTHER,
                "id", "eq.legacy-id")), any())).thenReturn(empty);
        when(client.write(token, "DELETE", "projects", Map.of("select", "id", "owner_id", "eq." + OTHER,
                "id", "eq.legacy-id"), null)).thenReturn(empty);
        ObjectNode forged = input().put("owner_id", OWNER);
        forged.putObject("fields").put("title", "foreign");
        call("get", token, forged).andExpect(status().isOk()).andExpect(jsonPath("$.project").value(org.hamcrest.Matchers.nullValue()));
        call("update", token, forged).andExpect(status().isOk()).andExpect(jsonPath("$.project").value(org.hamcrest.Matchers.nullValue()));
        call("delete", token, forged).andExpect(status().isOk()).andExpect(jsonPath("$.deleted").value(false));
        when(client.rpc(eq(token), eq("material_patch"), any())).thenReturn(json.nullNode());
        call("update", token, forged.put("expected_revision", 0)).andExpect(status().isOk())
                .andExpect(jsonPath("$.project").value(org.hamcrest.Matchers.nullValue()));
    }

    @Test
    void ordinaryPatchUsesOwnedFilterAndLegacyColumns() throws Exception {
        ObjectNode req = input();
        req.putObject("fields").putArray("outline").add("A");
        var query = Map.of("select", "*", "owner_id", "eq." + OWNER, "id", "eq.legacy-id");
        when(client.write(eq("owner-token"), eq("PATCH"), eq("projects"), eq(query), any()))
                .thenAnswer(inv -> json.createArrayNode().add((JsonNode)inv.getArgument(4)));
        call("update", "owner-token", req).andExpect(status().isOk())
                .andExpect(jsonPath("$.project.outline_json[0]").value("A")).andExpect(jsonPath("$.project.updated_at").isString());
        req.withObject("/fields").put("owner_id", OTHER);
        call("update", "owner-token", req).andExpect(status().isBadRequest());
    }

    @Test
    void revisionZeroAndPreparedTrackingReachTheCasAndConflictIsNotRetried() throws Exception {
        ObjectNode req = input().put("expected_revision", 0);
        req.putObject("fields").putObject("state").putObject("_material_tracking").put("revision", 1);
        when(client.rpc(eq("owner-token"), eq("material_patch"), any()))
                .thenReturn(json.createObjectNode().put("material_revision", 1), json.createObjectNode().put("conflict", true));
        call("update", "owner-token", req).andExpect(status().isOk()).andExpect(jsonPath("$.project.material_revision").value(1));
        call("update", "owner-token", req).andExpect(status().isConflict());
        var params = ArgumentCaptor.forClass(JsonNode.class);
        verify(client, times(2)).rpc(eq("owner-token"), eq("material_patch"), params.capture());
        assertEquals(0, params.getValue().get("p_revision").asInt());
        assertEquals(req.get("fields"), params.getValue().get("p_fields"));
        assertEquals("legacy-id", params.getValue().get("p_project_id").textValue());
        verify(client, never()).write(any(), any(), any(), any(), any());
    }

    @Test
    void amendmentUsesDocumentVersionsAndDeletionReturnsActualAffectedRow() throws Exception {
        ObjectNode req = input().put("expected_revision", 4);
        req.putObject("document_versions").put("notice-1", 3).put("notice-2", 5);
        req.putObject("fields").putObject("sections").put("intro", "draft");
        when(client.rpc(eq("owner-token"), eq("apply_notice_amendment"), any())).thenReturn(json.createObjectNode().put("conflict", true));
        call("amend", "owner-token", req).andExpect(status().isConflict());
        ObjectNode expected = json.createObjectNode().put("p_project_id", "legacy-id").put("p_revision", 4L);
        expected.set("p_documents", req.get("document_versions"));
        expected.set("p_fields", req.get("fields"));
        verify(client).rpc("owner-token", "apply_notice_amendment", expected);
        when(client.write("owner-token", "DELETE", "projects", Map.of("id", "eq.legacy-id", "select", "id", "owner_id",
                "eq." + OWNER), null)).thenReturn(json.createArrayNode().add(json.createObjectNode().put("id", "legacy-id")));
        call("delete", "owner-token", input()).andExpect(status().isOk()).andExpect(jsonPath("$.deleted").value(true));
    }
}
