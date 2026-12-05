package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.JsonNodeFactory;
import jakarta.servlet.ServletException;
import java.time.Duration;
import java.util.HashSet;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;
import org.springframework.mock.env.MockEnvironment;
import org.springframework.mock.web.MockHttpServletRequest;
import org.springframework.mock.web.MockHttpServletResponse;

import static org.assertj.core.api.Assertions.*;
import static org.mockito.Mockito.*;

class DirectAccountAuditTest {
    private final DirectEngine engine = mock(DirectEngine.class);
    private final SupabaseClient db = mock(SupabaseClient.class);
    private final MockEnvironment env = new MockEnvironment().withProperty("APP_VERSION", "abcdef0");
    private final DirectBillingSettings settings = spy(new DirectBillingSettings(env));
    private final DirectAccountAudit audit = new DirectAccountAudit(settings, db, engine);

    @AfterEach void close() { audit.close(); }

    @Test void onlyFixedOutcomesLeaveJvmWithServiceIdentity() throws Exception {
        when(engine.brokerEnabled()).thenReturn(true);
        when(engine.compute(isNull(), eq("account-audit-append"), any()))
                .thenReturn(JsonNodeFactory.instance.objectNode().put("written", 2));
        String owner = "12345678-1234-4000-8123-1234567890ab";
        var req = new MockHttpServletRequest("POST", "/api/pay/redeem");
        req.setQueryString("code=synthetic-card");
        req.setContent("{\"code\":\"synthetic-card\"}".getBytes());
        req.addHeader("Authorization", "Bearer synthetic-jwt");
        req.addHeader("X-Admin-Token", "synthetic-admin");
        req.addHeader("X-Trace-ID", "user-supplied-trace");
        var res = new MockHttpServletResponse();
        audit.doFilter(req, res, (request, response) -> {
            request.setAttribute("stardust.verified.user", owner);
            ((jakarta.servlet.http.HttpServletResponse)response).setStatus(409);
        });
        var body = ArgumentCaptor.forClass(JsonNode.class);
        verify(engine).compute(isNull(), eq("account-audit-append"), body.capture());
        var summary = body.getValue();
        var fields = new HashSet<String>();
        summary.fieldNames().forEachRemaining(fields::add);
        assertThat(fields).containsExactlyInAnyOrder("category", "trace_id", "owner_id", "http_status",
                "interrupted", "version", "started_ms", "duration_ms");
        assertThat(summary.get("trace_id").textValue()).matches("[a-f0-9]{32}")
                .isEqualTo(res.getHeader("X-Trace-ID")).isEqualTo(res.getHeader("X-Support-ID"))
                .isEqualTo(res.getHeader("X-Request-ID"));
        assertThat(summary.get("category").textValue()).isEqualTo("billing");
        assertThat(summary.get("http_status").intValue()).isEqualTo(409);
        assertThat(summary.get("owner_id").textValue()).isEqualTo(owner);
        assertThat(summary.get("version").textValue()).isEqualTo("abcdef0");
        assertThat(summary.get("interrupted").booleanValue()).isFalse();
        assertThat(summary.toString()).doesNotContain("synthetic-", "user-supplied-trace");
        verify(settings, never()).value("OBSERVABILITY_WRITE_KEY");
        verifyNoInteractions(db);
    }

    @Test void onlySupportedPostRoutesAreAuditedAndLocalFalseDisablesBrokerCapture() {
        when(engine.brokerEnabled()).thenReturn(true);
        for (var path : List.of("/auth/v1/recover", "/api/auth/proxy/token", "/api/auth/login", "/api/auth/signup",
                "/api/pay/notify", "/api/pay/create", "/api/pay/card-fingerprint", "/api/pay/redeem"))
            assertThat(audit.shouldNotFilter(new MockHttpServletRequest("POST", path))).isFalse();
        for (var path : List.of("/api/ops/logs", "/api/pay/arbitrary", "/auth/v1/unknown", "/api/auth/arbitrary",
                "/internal/direct/account-audit-append", "/api/admin/provider-usage"))
            assertThat(audit.shouldNotFilter(new MockHttpServletRequest("POST", path))).isTrue();
        assertThat(audit.shouldNotFilter(new MockHttpServletRequest("GET", "/api/auth/login"))).isTrue();
        env.setProperty("OBSERVABILITY_ENABLED", "false");
        assertThat(audit.shouldNotFilter(new MockHttpServletRequest("POST", "/api/auth/login"))).isTrue();
    }

    @Test void interruptedRequestKeepsItsOwnExceptionWhenAuditFails() {
        when(engine.brokerEnabled()).thenReturn(true);
        when(engine.compute(isNull(), eq("account-audit-append"), any())).thenThrow(new IllegalStateException("fixture"));
        var req = new MockHttpServletRequest("POST", "/api/auth/login");
        req.setAttribute(DirectAccountAudit.AUTH_OWNER, "not-a-verified-uuid");
        assertThatThrownBy(() -> audit.doFilter(req, new MockHttpServletResponse(),
                (request, response) -> { throw new ServletException("operation failed"); }))
                .isInstanceOf(ServletException.class).hasMessage("operation failed");
        var body = ArgumentCaptor.forClass(JsonNode.class);
        verify(engine).compute(isNull(), eq("account-audit-append"), body.capture());
        JsonNode summary = body.getValue();
        assertThat(summary.path("category").textValue()).isEqualTo("auth");
        assertThat(summary.path("http_status").intValue()).isEqualTo(500);
        assertThat(summary.path("interrupted").booleanValue()).isTrue();
        assertThat(summary.has("owner_id")).isFalse();
        verifyNoInteractions(db);
    }

    @Test void stalledAppendIsCancelledWithoutChangingTheLoginResponse() throws Exception {
        when(engine.brokerEnabled()).thenReturn(true);
        var cancelled = new CountDownLatch(1);
        when(engine.compute(isNull(), eq("account-audit-append"), any())).thenAnswer(invocation -> {
            try {
                new CountDownLatch(1).await(30, TimeUnit.SECONDS);
            } finally {
                cancelled.countDown();
            }
            return null;
        });
        var response = new MockHttpServletResponse();
        org.junit.jupiter.api.Assertions.assertTimeoutPreemptively(Duration.ofSeconds(6),
                () -> audit.doFilter(new MockHttpServletRequest("POST", "/api/auth/login"), response,
                        (req, res) -> res.getWriter().write("success")));
        assertThat(response.getStatus()).isEqualTo(200);
        assertThat(response.getContentAsString()).isEqualTo("success");
        assertThat(cancelled.await(1, TimeUnit.SECONDS)).isTrue();
        verifyNoInteractions(db);
    }
}
