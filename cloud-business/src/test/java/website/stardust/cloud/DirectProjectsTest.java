package website.stardust.cloud;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.ArgumentMatchers.*;
import static org.mockito.Mockito.*;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.*;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;
import static website.stardust.cloud.DirectProjectStore.*;

import com.fasterxml.jackson.databind.*;
import com.fasterxml.jackson.databind.node.*;
import java.util.Map;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;
import org.springframework.mock.env.MockEnvironment;
import org.springframework.test.util.ReflectionTestUtils;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.request.MockHttpServletRequestBuilder;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

class DirectProjectsTest {
    private static final String OWNER = "ac000000-0000-4000-8000-000000000001";
    private static final String OTHER = "ac000000-0000-4000-8000-000000000002";
    private static final String ID = "1".repeat(32), BASE = "/api/projects/" + ID;
    private final ObjectMapper json = new ObjectMapper();
    private final SupabaseClient db = mock(SupabaseClient.class);
    private final DirectEngine engine = mock(DirectEngine.class);
    private final ObjectNode row = obj().put("id",ID).put("owner_id",OWNER).put("material_revision",4).put("title","原题");
    private MockMvc mvc;
    private Map<String,String> query(String owner) {
        return Map.of("id","eq."+ID,"owner_id","eq."+owner,"limit","1","select","*");
    }

    @BeforeEach
    void setup() throws Exception {
        row.putObject("state_json").put("skill_id","challenge-cup");
        row.putArray("outline_json").addObject().put("id","intro").put("title","前言");
        row.putObject("sections_json").put("intro","原文");
        row.putArray("diagrams_json");
        when(db.user("jwt")).thenReturn(obj().put("id",OWNER));
        when(db.user("other")).thenReturn(obj().put("id",OTHER));
        when(db.get("jwt","projects",query(OWNER))).thenAnswer(inv -> arr().add(row.deepCopy()));
        when(db.get("other","projects",query(OTHER))).thenReturn(arr());
        when(db.rpc(eq("jwt"),eq("material_patch"),any())).thenAnswer(inv -> {
            JsonNode request=inv.getArgument(2);
            if (request.required("p_revision").asInt()!=row.get("material_revision").intValue())
                return obj().put("conflict",true);
            assertEquals(ID,request.required("p_project_id").asText());
            request.required("p_fields").properties().forEach(field -> {
                String key=field.getKey();
                row.set(DirectProjects.METADATA.containsKey(key) ? key : key+"_json",field.getValue());
            });
            return row.put("material_revision",row.path("material_revision").asInt()+1).deepCopy();
        });
        DirectProjectStore store=new DirectProjectStore(new CloudProjects(db),db,new MockEnvironment());
        var files = new DirectProjectFiles(store,json,engine,"http://127.0.0.1","unneeded");
        var identity = new CloudIdentity("s".repeat(32),"w".repeat(32),db,json);
        ReflectionTestUtils.setField(identity,"directWorkbench",true);
        mvc=MockMvcBuilders.standaloneSetup(new DirectProjects(store,json),new DirectEditingSections(store),
                new DirectEditingFacts(store),new DirectEditingReferences(store,json),
                new DirectEditingConfirmations(store,engine),new DirectEditingDiagrams(store,files,engine,"test"),files)
                .setControllerAdvice(new CloudErrors()).addFilters(identity).build();
    }

    private MockHttpServletRequestBuilder body(MockHttpServletRequestBuilder request, ObjectNode payload) throws Exception {
        return request.header("Authorization","Bearer jwt").contentType("application/json").content(json.writeValueAsBytes(payload));
    }

    @Test
    void foreignAndMissingSessionsCannotReadOrPatch() throws Exception {
        mvc.perform(get(BASE)).andExpect(status().isUnauthorized());
        mvc.perform(get(BASE).header("Authorization","Bearer other")).andExpect(status().isNotFound());
        mvc.perform(patch(BASE).header("Authorization","Bearer other").contentType("application/json")
                .content("{\"title\":\"别人的项目\"}")).andExpect(status().isNotFound());
        verify(db,never()).rpc(anyString(),anyString(),any());
    }

    @Test
    void createAllCatalogueSkillsFromBrowserJson() throws Exception {
        when(db.write(eq("jwt"),eq("POST"),eq("projects"),anyMap(),any())).thenAnswer(inv ->
                arr().add(((ObjectNode)inv.getArgument(4)).deepCopy().put("material_revision",0)));
        try (var file=getClass().getResourceAsStream("/workbench/index.json")) {
            for (JsonNode skill : json.readTree(file).get("skills")) {
                String name=skill.get("name").asText();
                mvc.perform(body(post("/api/projects"),obj().put("skill_id",name.replace('-','_')).put("owner_id",OTHER)))
                        .andExpect(status().isOk()).andExpect(jsonPath("$.owner_id").value(OWNER))
                        .andExpect(jsonPath("$.state.skill_id").value(name))
                        .andExpect(jsonPath("$.state.skill_name").value(skill.path("display_name").asText()))
                        .andExpect(jsonPath("$.state_json").doesNotExist());
            }
        }
        mvc.perform(body(post("/api/projects/conversation"),obj())).andExpect(status().isOk())
                .andExpect(jsonPath("$.state.skill_id").value("")).andExpect(jsonPath("$.messages[0].role").value("assistant"));
        mvc.perform(body(post("/api/projects/start"),obj())).andExpect(status().isOk())
                .andExpect(jsonPath("$.state.skill_id").doesNotExist()).andExpect(jsonPath("$.messages[0].content").isString());
    }

    @Test
    void projectDetailUsesPublicDocumentStateAndChronologicalMessages() throws Exception {
        row.put("state_json","{\"skill_id\":\"challenge-cup\"}");
        when(db.get(eq("jwt"),eq("documents"),anyMap())).thenReturn(
                arr().add(obj().put("kind","official").put("confirmed",true)),arr());
        when(db.get(eq("jwt"),eq("messages"),anyMap())).thenReturn(arr().add(obj().put("content","新")).add(obj().put("content","旧")));
        mvc.perform(get(BASE).header("Authorization","Bearer jwt")).andExpect(status().isOk())
                .andExpect(jsonPath("$.documents[0].confirmed").value(false)).andExpect(jsonPath("$.messages[0].content").value("旧"))
                .andExpect(jsonPath("$.state.skill_id").value("challenge-cup"));
    }

    @Test
    void outlineRetiresTextAndSectionSaveUsesBothPreconditions() throws Exception {
        ObjectNode form=obj().put("expected_revision",4);
        form.putArray("outline").addObject().put("id","summary").put("title","摘要");
        mvc.perform(body(put(BASE+"/outline"),form)).andExpect(status().isOk())
                .andExpect(jsonPath("$.archived_outline[0].id").value("intro")).andExpect(jsonPath("$.material_revision").value(5));
        assertEquals("原文",row.at("/sections_json/intro").asText());
        ObjectNode edit=obj().put("content","甲😀乙").put("expected_revision",5).put("base_content","过期正文");
        mvc.perform(body(put(BASE+"/sections/summary"),edit)).andExpect(status().isConflict());
        mvc.perform(body(put(BASE+"/sections/summary"),edit.put("base_content",""))).andExpect(status().isOk())
                .andExpect(jsonPath("$.character_count").value(3));
        mvc.perform(body(put(BASE+"/sections/summary"),edit)).andExpect(status().isConflict());
    }

    @Test
    void factFormChecksBaseAndUpdatesFactsAndMetadataTogether() throws Exception {
        ObjectNode form=obj().put("expected_revision",4);
        form.putObject("facts").put("project_name","新题").put("education_level","本科");
        form.putObject("project").put("school","学校");
        ObjectNode base=form.putObject("base");
        base.putObject("facts").put("education_level","").put("project_name","");
        base.putObject("project").put("title","过期").put("school","");
        mvc.perform(body(put(BASE+"/facts/form"),form)).andExpect(status().isConflict());
        base.withObject("/project").put("title","原题");
        mvc.perform(body(put(BASE+"/facts/form"),form)).andExpect(status().isOk())
                .andExpect(jsonPath("$.project.title").value("新题")).andExpect(jsonPath("$.project.school").value("学校"))
                .andExpect(jsonPath("$.confirmed_facts.education_level").value("本科"))
                .andExpect(jsonPath("$.material_revision").value(5));
        verify(db,times(1)).rpc(eq("jwt"),eq("material_patch"),any());
        form.put("expected_revision",5).remove("base");
        form.withObject("/facts").put("skill_id","bad");
        mvc.perform(body(put(BASE+"/facts/form"),form)).andExpect(status().isUnprocessableEntity());
    }

    @Test
    void paperConfirmationDeduplicatesAndRejectsUnverifiedOfficialDomains() throws Exception {
        ObjectNode ref=obj().put("title","一篇论文").put("source_type","paper").put("year",2025);
        mvc.perform(body(post(BASE+"/references/confirm"),ref)).andExpect(status().isOk())
                .andExpect(jsonPath("$.references.length()").value(1));
        mvc.perform(body(post(BASE+"/references/confirm"),ref)).andExpect(status().isOk())
                .andExpect(jsonPath("$.references.length()").value(1));
        mvc.perform(body(post(BASE+"/references/confirm"),ref.put("source_type","official").put("url","https://school.edu.cn.example.org/x")))
                .andExpect(status().isUnprocessableEntity());
        verify(db,times(1)).rpc(eq("jwt"),eq("material_patch"),any());
    }

    @Test
    void historyCursorPreservesBigintAndRestoreIsScopedAndFenced() throws Exception {
        long vid=9007199254740993L;
        ObjectNode version=obj().put("id",vid).put("project_id",ID).put("section_id","intro").put("content","旧版本")
                .put("created_at","2026-12-05T00:00:00Z");
        when(db.get(eq("jwt"),eq("material_revisions"),anyMap())).thenAnswer(inv -> {
            Map<String,String> query=inv.getArgument(2);
            assertEquals("eq."+ID,query.get("project_id"));
            if (!"eq.intro".equals(query.get("section_id"))) return arr();
            if (query.containsKey("id")) return arr().add(version);
            return arr().add(version).add(version.deepCopy().put("id",vid-1));
        });
        mvc.perform(get(BASE+"/sections/intro/versions?limit=1").header("Authorization","Bearer jwt")).andExpect(status().isOk())
                .andExpect(jsonPath("$.versions[0].id").value(String.valueOf(vid))).andExpect(jsonPath("$.next_cursor").value(String.valueOf(vid)));
        String path="/versions/"+vid+"/restore";
        mvc.perform(body(post(BASE+"/sections/other"+path),obj())).andExpect(status().isNotFound());
        mvc.perform(body(post(BASE+"/sections/intro"+path),obj().put("expected_revision",3))).andExpect(status().isConflict());
        mvc.perform(body(post(BASE+"/sections/intro"+path),obj().put("expected_revision",4))).andExpect(status().isOk())
                .andExpect(jsonPath("$.content").value("旧版本")).andExpect(jsonPath("$.material_revision").value(5));
    }

    @Test
    void amendmentWritesOnlyComputedFieldsWithBothSourceFences() throws Exception {
        ObjectNode selection=obj().put("revision",4).put("previous_document_id","older").put("current_document_id","newer");
        selection.putArray("selected_ids").add("edit");
        for (String did : java.util.List.of("older","newer")) {
            when(db.get(eq("jwt"),eq("documents"),argThat(query -> query != null && ("eq."+did).equals(query.get("id"))
                    && ("eq."+ID).equals(query.get("project_id")))))
                    .thenReturn(arr().add(obj().put("id",did).put("project_id",ID).put("review_revision",3)));
        }
        ObjectNode verified=obj();
        verified.putObject("document_versions").put("older",3).put("newer",3);
        verified.putObject("sections").put("intro","已确认修订");
        verified.putObject("receipt").put("snapshot","computed");
        verified.putObject("verification").put("status","passed");
        when(engine.compute(eq("Bearer jwt"),eq("project-check-amendment"),any())).thenReturn(verified);
        when(db.rpc(eq("jwt"),eq("apply_notice_amendment"),any())).thenReturn(obj().put("conflict",true));
        selection.putObject("fields").put("title","伪造的字段");
        mvc.perform(body(post(BASE+"/amendments/apply"),selection)).andExpect(status().isConflict());
        var args=ArgumentCaptor.forClass(JsonNode.class);
        verify(db).rpc(eq("jwt"),eq("apply_notice_amendment"),args.capture());
        assertEquals(4,args.getValue().path("p_revision").asInt());
        assertEquals(verified.path("document_versions"),args.getValue().path("p_documents"));
        assertEquals("已确认修订",args.getValue().at("/p_fields/sections/intro").asText());
        assertFalse(args.getValue().at("/p_fields").has("title"));
        assertEquals("computed",args.getValue().at("/p_fields/state/notice_amendments/0/snapshot").asText());
    }

    @Test
    void confirmFactRequiresMatchingUserQuoteOrReviewedDocument() throws Exception {
        String quote="参加志愿服务十小时";
        ObjectNode fact=obj().put("key","service_hours").put("value",quote).put("source_quote",quote);
        when(db.get(eq("jwt"),eq("messages"),anyMap())).thenReturn(arr().add(obj().put("role","assistant").put("content",quote)));
        when(db.get(eq("jwt"),eq("documents"),anyMap())).thenReturn(
                arr().add(obj().put("kind","source").put("extracted_text",quote).put("confirmed",true)),arr());
        mvc.perform(body(post(BASE+"/facts/confirm"),fact)).andExpect(status().isUnprocessableEntity());
        when(db.get(eq("jwt"),eq("messages"),anyMap())).thenReturn(arr().add(obj().put("role","user").put("content",quote)));
        mvc.perform(body(post(BASE+"/facts/confirm"),fact)).andExpect(status().isOk()).andExpect(jsonPath("$.confirmed").value(true));
        assertEquals(quote,row.at("/state_json/fact_sources/service_hours").asText());
        verify(db,times(1)).rpc(eq("jwt"),eq("material_patch"),any());
    }

    @Test
    void applyRejectsConflictThatHappenedAfterSnapshot() throws Exception {
        when(db.rpc(eq("jwt"),eq("material_patch"),any())).thenReturn(obj().put("conflict",true));
        mvc.perform(body(patch(BASE),obj().put("title","新题"))).andExpect(status().isConflict());
        verify(db,never()).write(any(),any(),any(),anyMap(),any());
    }

    @Test
    void fileCleanupRequiresACasReservationAndFencesEditorsDuringRetry() throws Exception {
        var doc=obj().put("storage_path",OWNER+"/"+ID+"/file.txt");
        when(db.get(eq("jwt"),eq("documents"),anyMap())).thenReturn(arr().add(doc),arr());
        when(db.rpc(eq("jwt"),eq("material_jobs_api"),any())).thenReturn(JSON.booleanNode(false));
        when(db.rpc(eq("jwt"),eq("material_patch"),any())).thenReturn(obj().put("conflict",true));
        mvc.perform(delete(BASE).header("Authorization","Bearer jwt")).andExpect(status().isConflict());
        var command=ArgumentCaptor.forClass(JsonNode.class);
        verify(db).rpc(eq("jwt"),eq("material_patch"),command.capture());
        assertEquals(4,command.getValue().path("p_revision").asInt());
        assertEquals(4,command.getValue().at("/p_fields/state/"+PENDING_DELETE).asInt());
        row.withObject("/state_json").put(PENDING_DELETE,4);
        mvc.perform(body(put(BASE+"/sections/intro"),obj().put("content","已进入清理流程")))
                .andExpect(status().isConflict());
        verify(db,never()).write(any(),eq("DELETE"),eq("projects"),anyMap(),any());
    }

    @Test
    void deleteRequiresRevisionAndOwnerPredicateAfterCheckingJobFiles() throws Exception {
        when(db.get(eq("jwt"),eq("documents"),anyMap())).thenReturn(arr());
        when(db.rpc(eq("jwt"),eq("material_jobs_api"),any())).thenReturn(JSON.booleanNode(false));
        when(db.write(eq("jwt"),eq("DELETE"),eq("projects"),eq(Map.of("owner_id","eq."+OWNER,
                "id","eq."+ID,"select","id","material_revision","eq.4")),isNull())).thenReturn(arr().add(obj().put("id",ID)));
        mvc.perform(delete(BASE+"?expected_revision=3").header("Authorization","Bearer jwt")).andExpect(status().isConflict());
        mvc.perform(delete(BASE+"?expected_revision=4").header("Authorization","Bearer jwt")).andExpect(status().isOk())
                .andExpect(jsonPath("$.deleted").value(true));
    }
}
