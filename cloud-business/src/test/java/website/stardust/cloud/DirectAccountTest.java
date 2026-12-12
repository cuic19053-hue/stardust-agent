package website.stardust.cloud;

import com.fasterxml.jackson.databind.*;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.Map;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;
import org.springframework.mock.env.MockEnvironment;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import static org.assertj.core.api.Assertions.*;
import static org.mockito.Mockito.*;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.*;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;

class DirectAccountTest {
    static final String OWNER = "11111111-0000-4000-8000-000000000001";
    static final String KEY = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=";
    private final ObjectMapper json = new ObjectMapper();
    private final CloudAccountsAuth goTrue = mock(CloudAccountsAuth.class);
    private final SupabaseClient db = mock(SupabaseClient.class);
    private MockMvc mvc;

    @BeforeEach void setup() {
        mvc = MockMvcBuilders.standaloneSetup(new DirectAccountAuth(goTrue,json),
                new DirectAccountConfig(json,db,new MockEnvironment().withProperty("USER_CONFIG_ENCRYPTION_KEY",KEY), mock(DirectEngine.class)))
                .setControllerAdvice(new CloudErrors()).build();
    }

    @Test void sdkReturnsRotatedSessionAtBothPaths() throws Exception {
        when(goTrue.exchange(eq("Bearer public-key"),any())).thenReturn((ObjectNode)json.readTree(
                "{\"status\":200,\"payload\":{\"access_token\":\"rotated\",\"refresh_token\":\"new-refresh\"}}"));
        for (String prefix : new String[]{"/api/auth/proxy/","/auth/v1/"}) {
            mvc.perform(post(prefix + "token?grant_type=refresh_token").contentType("application/json")
                    .content("{\"refresh_token\":\"old-refresh\"}").header("Authorization","Bearer public-key"))
                    .andExpect(status().isOk()).andExpect(jsonPath("$.refresh_token").value("new-refresh"))
                    .andExpect(jsonPath("$.status").doesNotExist()).andExpect(header().string("Cache-Control","no-store"));
        }
        var command = ArgumentCaptor.forClass(ObjectNode.class);
        verify(goTrue,times(2)).exchange(eq("Bearer public-key"),command.capture());
        assertThat(command.getValue().path("query").path("grant_type").asText()).isEqualTo("refresh_token");
        assertThat(command.getValue().path("body").path("refresh_token").asText()).isEqualTo("old-refresh");
    }

    @Test void signupKeepsCaptchaAndReturnsFriendlyThrottle() throws Exception {
        when(goTrue.exchange(isNull(),any())).thenReturn((ObjectNode)json.readTree(
                "{\"status\":429,\"retry_after\":\"30\",\"payload\":{\"msg\":\"rate limit exceeded\"}}"));
        mvc.perform(post("/api/auth/signup").contentType("application/json")
                .content("{\"email\":\" A@B.test \",\"password\":\"secret88\",\"captcha_token\":\"test-token\"}"))
                .andExpect(status().isTooManyRequests()).andExpect(header().string("Retry-After","30"))
                .andExpect(jsonPath("$.detail").value("操作过于频繁，请稍后再试。"));
        var command = ArgumentCaptor.forClass(ObjectNode.class);
        verify(goTrue).exchange(isNull(),command.capture());
        assertThat(command.getValue().path("body").path("email").asText()).isEqualTo("a@b.test");
        assertThat(command.getValue().path("body").path("gotrue_meta_security").path("captcha_token").asText()).isEqualTo("test-token");
    }

    @Test void shortExistingPasswordsStillLoginButCannotRegister() throws Exception {
        String body = "{\"email\":\"a@b.test\",\"password\":\"123456\"}";
        mvc.perform(post("/api/auth/signup").content(body)).andExpect(status().isUnprocessableEntity());
        verifyNoInteractions(goTrue);
        when(goTrue.exchange(isNull(),any())).thenReturn((ObjectNode)json.readTree("{\"status\":200,\"payload\":{}}"));
        mvc.perform(post("/api/auth/login").content(body)).andExpect(status().isOk());
    }

    @Test void malformedSdkRequestsNeverReachProvider() throws Exception {
        mvc.perform(post("/auth/v1/token?grant_type=password&grant_type=refresh_token"))
                .andExpect(status().isBadRequest());
        mvc.perform(post("/api/auth/proxy/signup").content(" ".repeat(16385))).andExpect(status().isPayloadTooLarge());
        mvc.perform(post("/auth/v1/token").content("{} []")).andExpect(status().isBadRequest());
        mvc.perform(post("/auth/v1/token").header("Authorization","Basic wrong")).andExpect(status().isUnauthorized());
        verifyNoInteractions(goTrue);
        assertThat(DirectAccountAuth.handlesOwnAuthentication("GET","/auth/v1/admin/users")).isFalse();
        assertThat(DirectAccountAuth.handlesOwnAuthentication("POST","/api/admin/usage-details")).isFalse();
        assertThat(DirectAccountAuth.handlesOwnAuthentication("POST","/api/pay/redeem")).isFalse();
    }

    @Test void directFilterLetsGoTrueHandleRefreshAndStillProtectsWalletAndInternalCommands() throws Exception {
        String secret = "fixture-business-credential-long-enough";
        var identity = new CloudIdentity(secret,"fixture-worker-credential-also-long-enough",db,json);
        org.springframework.test.util.ReflectionTestUtils.setField(identity,"directWorkbench",true);
        var auth = new DirectAccountAuth(goTrue,json);
        var fixture = MockMvcBuilders.standaloneSetup(auth).addFilters(identity).setControllerAdvice(new CloudErrors()).build();
        when(goTrue.exchange(isNull(),any())).thenReturn((ObjectNode)json.readTree("{\"status\":200,\"payload\":{\"access_token\":\"new\"}}"));
        fixture.perform(post("/auth/v1/token?grant_type=refresh_token").content("{\"refresh_token\":\"old\"}"))
                .andExpect(status().isOk());
        fixture.perform(get("/api/user/balance")).andExpect(status().isUnauthorized());
        fixture.perform(post("/v1/auth/exchange")).andExpect(status().isForbidden());
        verifyNoInteractions(db);
    }

    @Test void contentFreeAuditKeepsVerifiedOwnerAndOmitsCredentials() throws Exception {
        var env = new MockEnvironment().withProperty("OBSERVABILITY_ENABLED","true").withProperty("OBSERVABILITY_WRITE_KEY","audit-key");
        var audit = new DirectAccountAudit(new DirectBillingSettings(env),db,mock(DirectEngine.class));
        var fixture = MockMvcBuilders.standaloneSetup(new DirectAccountAuth(goTrue,json)).addFilters(audit)
                .setControllerAdvice(new CloudErrors()).build();
        when(db.publicKey()).thenReturn("public");
        when(db.rpc(eq("public"),eq("observability_api"),any(),any())).thenReturn(json.createObjectNode().put("written",2));
        when(goTrue.exchange(isNull(),any())).thenReturn((ObjectNode)json.readTree(
                "{\"status\":200,\"payload\":{\"user\":{\"id\":\""+OWNER+"\"},\"access_token\":\"private-access\"}}"));
        fixture.perform(post("/api/auth/login").content("{\"email\":\"me@fixture.test\",\"password\":\"private-password\"}"))
                .andExpect(status().isOk()).andExpect(header().exists("X-Trace-ID"));
        var params = ArgumentCaptor.forClass(JsonNode.class);
        verify(db).rpc(eq("public"),eq("observability_api"),params.capture(),eq(java.time.Duration.ofSeconds(3)));
        var events = params.getValue().path("p_args").path("events");
        assertThat(events.size()).isEqualTo(2);
        assertThat(events.get(1).path("owner_id").asText()).isEqualTo(OWNER);
        assertThat(events.get(1).path("event").asText()).isEqualTo("auth.operation");
        assertThat(events.toString()).doesNotContain("private-password","private-access","me@fixture.test","audit-key");
    }

    @Test void brokerStatusForwardsVerifiedBearerAndOnlyDisplaysPublicFields() throws Exception {
        var engine = mock(DirectEngine.class);
        when(engine.brokerEnabled()).thenReturn(true);
        var account = new DirectAccountConfig(json, db, new MockEnvironment(), engine);
        var web = MockMvcBuilders.standaloneSetup(account).setControllerAdvice(new CloudErrors()).build();
        var upstream = json.createObjectNode();
        upstream.putObject("config").put("model", "deepseek-chat").put("provider", "openai_compatible")
                .put("deepseek_ready", true).put("has_api_key", true).put("api_key", "synthetic-secret")
                .put("ciphertext", "private-snapshot").put("access_token", "private-access");
        when(engine.compute("Bearer jwt", "account-model-status", json.createObjectNode())).thenReturn(upstream);
        web.perform(get("/api/user/llm-config").requestAttr("stardust.verified.user", OWNER).header("Authorization","Bearer jwt"))
                .andExpect(status().isOk()).andExpect(jsonPath("$.config.has_api_key").value(true))
                .andExpect(jsonPath("$.config.deepseek_ready").value(true)).andExpect(jsonPath("$.config.api_key").doesNotExist())
                .andExpect(jsonPath("$.config.ciphertext").doesNotExist()).andExpect(jsonPath("$.config.access_token").doesNotExist());
        verifyNoInteractions(db);
    }

    @Test void readsExistingPythonCiphertextButRejectsAnotherOwner() throws Exception {
        String ciphertext = "AAECAwQFBgcICQoLPCCmaaqTq3_oM7Wxk4YICO237muTFDIMWROM53EMIp4jcd6V8Kp34VaeXYvh_1xNnDxC8IhTSwgWJSqv5zBwMHFl45c=";
        var rows = json.createArrayNode();
        rows.addObject().put("ciphertext",ciphertext);
        when(db.get(eq("jwt"),eq("user_model_configs"),anyMap())).thenReturn(rows);
        mvc.perform(get("/api/user/llm-config").requestAttr("stardust.verified.user",OWNER).header("Authorization","Bearer jwt"))
                .andExpect(status().isOk()).andExpect(jsonPath("$.config.api_key").value("fixture"));
        mvc.perform(get("/api/user/llm-config").requestAttr("stardust.verified.user","another").header("Authorization","Bearer jwt"))
                .andExpect(status().isServiceUnavailable());
        verify(db).get("jwt","user_model_configs",Map.of("owner_id","eq."+OWNER,"select","ciphertext","limit","1"));
    }

    @Test void customConfigUsesSingleEncryptedUpsertAndOwnerBoundDelete() throws Exception {
        var request = post("/api/user/llm-config").requestAttr("stardust.verified.user",OWNER)
                .header("Authorization","Bearer jwt").contentType("application/json");
        String input = "{\"provider\":\"openai_compatible\",\"base_url\":\"https://api.example.test/v1\",\"api_key\":\"private-fixture\"}";
        mvc.perform(request.content(input.replace("api.example.test","127.0.0.1"))).andExpect(status().isUnprocessableEntity());
        verifyNoInteractions(db);
        mvc.perform(request.content(input)).andExpect(status().isOk()).andExpect(jsonPath("$.saved").value(true));
        var row = ArgumentCaptor.forClass(JsonNode.class);
        verify(db).write(eq("jwt"),eq("PUT"),eq("user_model_configs"),eq(Map.of("owner_id","eq."+OWNER)),row.capture());
        assertThat(row.getValue().toString()).doesNotContain("private-fixture","api.example.test");
        var rows = json.createArrayNode().add(row.getValue());
        when(db.get(eq("jwt"),eq("user_model_configs"),anyMap())).thenReturn(rows);
        mvc.perform(get("/api/user/llm-config").requestAttr("stardust.verified.user",OWNER).header("Authorization","Bearer jwt"))
                .andExpect(jsonPath("$.config.api_key").value("private-fixture"));
        mvc.perform(delete("/api/user/llm-config").requestAttr("stardust.verified.user",OWNER).header("Authorization","Bearer jwt"))
                .andExpect(jsonPath("$.deleted").value(true));
        verify(db).write("jwt","DELETE","user_model_configs",Map.of("owner_id","eq."+OWNER),null);
    }
}
