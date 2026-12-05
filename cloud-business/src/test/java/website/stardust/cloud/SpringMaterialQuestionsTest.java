package website.stardust.cloud;

import static org.junit.jupiter.api.Assertions.*;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.util.List;
import java.util.Map;
import org.mockito.ArgumentCaptor;
import org.springframework.http.HttpStatus;
import org.springframework.mock.env.MockEnvironment;
import org.springframework.http.MediaType;
import org.springframework.mock.http.client.MockClientHttpRequest;
import org.springframework.test.web.client.MockRestServiceServer;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;
import org.springframework.web.client.RestClient;
import org.springframework.web.server.ResponseStatusException;
import static org.mockito.Mockito.*;
import static org.springframework.test.web.client.match.MockRestRequestMatchers.requestTo;
import static org.springframework.test.web.client.match.MockRestRequestMatchers.header;
import static org.springframework.test.web.client.response.MockRestResponseCreators.*;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

class SpringMaterialQuestionsTest {
    private final ObjectMapper json = new ObjectMapper();
    private final SpringMaterialQuestions qa = new SpringMaterialQuestions(null, json, null, null, "", 11434);
    private final List<SpringMaterialQuestions.Sentence> choices =
            List.of(new SpringMaterialQuestions.Sentence(2, "经费尚未到账。"));

    @Test void springUsesOnlyTheVerifiedOwnersSavedKeyAndConfirmedInput() throws Exception {
        var db = mock(SupabaseClient.class);
        var accounts = new DirectAccountConfig(json, db, new MockEnvironment()
                .withProperty("USER_CONFIG_ENCRYPTION_KEY", DirectAccountTest.KEY), mock(DirectEngine.class));
        var transport = RestClient.builder();
        var upstream = MockRestServiceServer.bindTo(transport).build();
        var endpoint = new SpringMaterialQuestions(db, json, accounts, new DeepSeekMaterialChat(transport), "", 11434);
        var mvc = MockMvcBuilders.standaloneSetup(accounts, endpoint).setControllerAdvice(new CloudErrors()).build();
        var projects = Map.of("alice", "a".repeat(32), "bob", "b".repeat(32));
        String question = "纸箱放在哪里？", passage = "纸箱放在书架旁。";
        var body = json.createObjectNode().put("question", question)
                .put("provider", "deepseek").put("owner_id", "spoofed").put("api_key", "request-secret")
                .put("history", "private history").put("source_name", "private filename");
        body.putArray("sources").add(passage + "学生电话为测试号码。");

        for (String user : List.of("alice", "bob")) {
            String project = projects.get(user);
            var saved = json.createObjectNode().put("provider", "openai_compatible")
                    .put("base_url", "https://api.deepseek.com/v1/").put("model", "deepseek-chat")
                    .put("api_key", user + "-fixture").put("image_api_key", "image-secret");
            mvc.perform(post("/api/user/llm-config").requestAttr("stardust.verified.user", user)
                            .header("Authorization", "Bearer jwt-" + user).contentType("application/json")
                            .content(saved.toString())).andExpect(status().isOk());
            var row = ArgumentCaptor.forClass(JsonNode.class);
            verify(db).write(eq("jwt-" + user), eq("PUT"), eq("user_model_configs"),
                    eq(Map.of("owner_id", "eq." + user)), row.capture());
            when(db.get("jwt-" + user, "user_model_configs", Map.of("owner_id", "eq." + user,
                    "select", "ciphertext", "limit", "1"))).thenReturn(json.createArrayNode().add(row.getValue()));
            when(db.get("jwt-" + user, "projects", Map.of("select", "id", "limit", "1", "id", "eq." + project,
                    "owner_id", "eq." + user))).thenReturn(json.createArrayNode().add(json.createObjectNode().put("id", project)));
            upstream.expect(requestTo("https://api.deepseek.com/chat/completions"))
                    .andExpect(header("Authorization", "Bearer " + user + "-fixture"))
                    .andExpect(req -> {
                        var sent = json.readTree(((MockClientHttpRequest) req).getBodyAsBytes());
                        assertEquals("deepseek-chat", sent.path("model").asText());
                        assertEquals(2, sent.path("messages").size());
                        var evidence = json.readTree(sent.path("messages").get(1).path("content").asText());
                        var expected = json.createObjectNode().put("question", question);
                        expected.putArray("sentences").addObject().put("id", 1).put("text", passage);
                        assertEquals(expected, evidence);
                        for (String secret : List.of("fixture", "request-secret", "image-secret", project, "jwt-",
                                "private history", "private filename")) assertFalse(sent.toString().contains(secret));
                    })
                    .andRespond(withSuccess(json.writeValueAsString(Map.of("usage", Map.of("prompt_tokens", 9, "completion_tokens", 4, "total_tokens", 13), "choices", List.of(Map.of("message",
                            Map.of("role", "assistant", "content", "{\"answer\":\"书架旁\",\"coverage\":\"full\",\"ids\":[1]}"))))),
                            MediaType.APPLICATION_JSON));
        }
        for (String user : List.of("alice", "bob")) {
            body.put("project_id", projects.get(user));
            var reply = mvc.perform(post("/v1/engine/material-answer").requestAttr("stardust.verified.user", user)
                            .header("Authorization", "Bearer jwt-" + user).contentType("application/json").content(body.toString()))
                    .andExpect(status().isOk()).andExpect(jsonPath("$.model").value("deepseek-chat"))
                    .andExpect(jsonPath("$.usage.total_tokens").value(13))
                    .andExpect(jsonPath("$.selection.quotes[0].text").value(passage)).andReturn();
            assertFalse(reply.getResponse().getContentAsString().contains("fixture"));
        }
        // Fail authorization before looking up a key, including when the caller supplies another owner.
        body.put("project_id", projects.get("alice")).put("owner_id", "alice");
        when(db.get("jwt-bob", "projects", Map.of("select", "id", "limit", "1", "id", "eq." + projects.get("alice"),
                "owner_id", "eq.bob"))).thenReturn(json.createArrayNode());
        mvc.perform(post("/v1/engine/material-answer").requestAttr("stardust.verified.user", "bob")
                        .header("Authorization", "Bearer jwt-bob").contentType("application/json").content(body.toString()))
                .andExpect(status().isNotFound());
        verify(db, times(1)).get(eq("jwt-bob"), eq("user_model_configs"), anyMap());
        upstream.verify();
    }

    @ParameterizedTest
    @ValueSource(strings = {"", "http://api.deepseek.com", "https://api.deepseek.com.invalid/v1",
            "https://api.deepseek.com@other.example", "https://api.deepseek.com:443/relay", "https://api.deepseek.com/v1?k=x"})
    void missingOrUnofficialConfigurationNeverInvokesAModel(String url) {
        var builder = RestClient.builder();
        var upstream = MockRestServiceServer.bindTo(builder).build();
        var chat = new DeepSeekMaterialChat(builder);
        var config = json.createObjectNode().put("provider", "openai_compatible").put("base_url", url)
                .put("model", "deepseek-chat").put("api_key", "fixture");
        for (var invalid : List.of(config, json.nullNode(), json.createObjectNode().put("provider", "preset"))) {
            var ex = assertThrows(ResponseStatusException.class,
                    () -> chat.answer(invalid, "instruction", "{}"));
            assertEquals(HttpStatus.UNPROCESSABLE_ENTITY, ex.getStatusCode());
        }
        upstream.verify();
    }

    @Test void providerDiagnosticsAndRedirectsAreNeverRelayedOrRetried() {
        for (var status : List.of(HttpStatus.TEMPORARY_REDIRECT, HttpStatus.TOO_MANY_REQUESTS, HttpStatus.SERVICE_UNAVAILABLE)) {
            var builder = RestClient.builder();
            var upstream = MockRestServiceServer.bindTo(builder).build();
            upstream.expect(requestTo("https://api.deepseek.com/chat/completions")).andRespond(withStatus(status)
                    .location(java.net.URI.create("https://other.invalid/")).body("fixture-secret"));
            var config = json.createObjectNode().put("provider", "openai_compatible").put("base_url", "https://api.deepseek.com")
                    .put("model", "deepseek-chat").put("api_key", "fixture-secret");
            var ex = assertThrows(ResponseStatusException.class,
                    () -> new DeepSeekMaterialChat(builder).answer(config, "instruction", "{}"));
            assertEquals(HttpStatus.SERVICE_UNAVAILABLE, ex.getStatusCode());
            assertFalse(ex.getMessage().contains("fixture-secret"));
            assertNull(ex.getCause());
            upstream.verify();
        }
    }

    @Test void restoresTheOriginalSentenceAndDocumentNumber() {
        var result = qa.selection("{\"answer\":\"尚未到账\",\"coverage\":\"partial\",\"ids\":[1]}", choices);
        assertEquals("partial", result.path("coverage").asText());
        var quote = result.path("quotes").get(0);
        assertEquals(2, quote.path("source").asInt());
        assertEquals("经费尚未到账。", quote.path("text").asText());
    }

    @ParameterizedTest
    @ValueSource(strings = {"", "not JSON", "{\"answer\":\"尚未到账\",\"coverage\":\"full\",\"ids\":[1]} {}",
            "{\"answer\":\"尚未到账\",\"coverage\":\"full\",\"ids\":[1],\"text\":\"替换引文\"}",
            "{\"answer\":\"尚未到账\",\"coverage\":\"full\",\"ids\":[2]}", "{\"answer\":\"尚未到账\",\"coverage\":\"full\",\"ids\":[1,1]}",
            "{\"answer\":\"尚未到账\",\"coverage\":\"full\",\"ids\":[1.0]}", "{\"answer\":\"已到账\",\"coverage\":\"full\",\"ids\":[1]}",
            "{\"answer\":\"尚未到账\",\"coverage\":\"full\",\"ids\":[]}"})
    void rejectsMalformedOrUnknownSelections(String result) {
        assertTrue(qa.selection(result, choices).isEmpty());
    }

    @Test void insufficientEvidenceHasNoCitations() {
        var result = qa.selection("{\"answer\":\"尚未到账\",\"coverage\":\"none\",\"ids\":[]}", choices);
        assertEquals("none", result.path("coverage").asText());
        assertTrue(result.path("quotes").isArray() && result.path("quotes").isEmpty());
        assertTrue(qa.selection("{\"answer\":\"\",\"coverage\":\"none\",\"ids\":[1]}", choices).path("quotes").isEmpty());
    }

    @Test void skipsOversizedSentencesWithoutDroppingNegationsOrChangingSourceIds() {
        var sources = json.createArrayNode().add("甲".repeat(420) + "。").add("尚未获奖。\n申报已提交！");
        var actual = SpringMaterialQuestions.sentences(sources);
        assertEquals(List.of(new SpringMaterialQuestions.Sentence(2, "尚未获奖。"),
                             new SpringMaterialQuestions.Sentence(2, "申报已提交！")), actual);
    }
}
