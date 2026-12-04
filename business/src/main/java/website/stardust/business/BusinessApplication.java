package website.stardust.business;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import jakarta.servlet.http.HttpServletRequest;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.context.annotation.Bean;
import org.springframework.http.MediaType;
import org.springframework.security.config.Customizer;
import org.springframework.security.config.annotation.web.builders.HttpSecurity;
import org.springframework.security.config.http.SessionCreationPolicy;
import org.springframework.security.core.userdetails.User;
import org.springframework.security.provisioning.InMemoryUserDetailsManager;
import org.springframework.security.web.SecurityFilterChain;
import org.springframework.security.web.access.intercept.AuthorizationFilter;
import org.springframework.web.filter.OncePerRequestFilter;
import org.springframework.web.server.ResponseStatusException;
import org.springframework.web.servlet.function.*;

import java.net.URI;
import java.util.Map;
import java.util.UUID;

import static org.springframework.cloud.gateway.server.mvc.filter.BeforeFilterFunctions.*;
import static org.springframework.cloud.gateway.server.mvc.handler.HandlerFunctions.http;
import static org.springframework.web.servlet.function.RequestPredicates.*;
import static website.stardust.business.ChapterJobs.fail;

@SpringBootApplication
public class BusinessApplication {
    public static void main(String[] args) { SpringApplication.run(BusinessApplication.class, args); }

    @Bean
    InMemoryUserDetailsManager accounts(@Value("${STARDUST_PASSWORD}") String password,
                                        @Value("${STARDUST_WORKER_TOKEN}") String token) {
        if (password.length() < 12 || token.length() < 32 || password.equals(token))
            throw new IllegalStateException("请设置独立的本地登录密码和 Worker 凭据");
        return new InMemoryUserDetailsManager(
            User.withUsername("student").password("{noop}" + password).roles("STUDENT").build(),
            User.withUsername("worker").password("{noop}" + token).roles("WORKER").build());
    }

    @Bean
    SecurityFilterChain access(HttpSecurity security) throws Exception {
        // Browser credentials are scoped to this loopback origin. CLI and worker clients use Basic.
        var originGuard = new OncePerRequestFilter() {
            @Override protected void doFilterInternal(HttpServletRequest request, jakarta.servlet.http.HttpServletResponse response,
                    jakarta.servlet.FilterChain chain) throws java.io.IOException, jakarta.servlet.ServletException {
                String origin = request.getHeader("Origin");
                String host = request.getHeader("Host");
                boolean local = host != null && host.matches("(127\\.0\\.0\\.1|localhost)(:[0-9]+)?");
                if (!local || (origin != null && !origin.equals("http://" + host))
                        || "cross-site".equals(request.getHeader("Sec-Fetch-Site"))) {
                    response.sendError(403);
                    return;
                }
                chain.doFilter(request, response);
            }
        };
        return security.csrf(c -> c.disable()).formLogin(c -> c.disable()).logout(c -> c.disable())
            .sessionManagement(c -> c.sessionCreationPolicy(SessionCreationPolicy.STATELESS))
            .addFilterBefore(originGuard, AuthorizationFilter.class)
            .authorizeHttpRequests(c -> c.dispatcherTypeMatchers(jakarta.servlet.DispatcherType.ERROR).permitAll()
                .requestMatchers("/internal/**").hasRole("WORKER")
                .anyRequest().hasRole("STUDENT")).httpBasic(Customizer.withDefaults()).build();
    }

    @Bean
    RouterFunction<ServerResponse> routes(ChapterJobs jobs,
            @Value("${STARDUST_PYTHON_PORT:8101}") int pythonPort,
            @Value("${STARDUST_LOCAL_GATEWAY_TOKEN}") String backendToken) {
        String chapter = "/api/projects/{project}/sections/{section}";
        RequestPredicate pilot = r -> jobs.supports(r.pathVariable("project"));
        var business = RouterFunctions.route()
            .route(POST(chapter + "/generate").and(pilot), r -> submit(r, jobs, true))
            .route(POST(chapter + "/jobs").and(pilot), r -> submit(r, jobs, false))
            .route(GET(chapter + "/jobs/{job:j[0-9a-f]{32}}"), r -> json(200,
                jobs.get(r.pathVariable("project"), r.pathVariable("section"), r.pathVariable("job"))))
            .POST(chapter + "/jobs/{job:j[0-9a-f]{32}}/cancel", r -> {
                var outcome = jobs.cancel(r.pathVariable("project"), r.pathVariable("section"), r.pathVariable("job"),
                    "true".equals(r.param("release_uncertain").orElse("")));
                return json(200, Map.of("cancelled", true, "job", outcome));
            })
            .GET("/api/projects/{project}/chapter-jobs/active", r -> json(200,
                Map.of("jobs", jobs.active(r.pathVariable("project")))))
            .GET("/api/innovation/quota", r -> json(200, jobs.quota()))
            .POST("/internal/chapters/claim", r -> {
                var task = jobs.claim();
                return task == null ? ServerResponse.noContent().build() : json(200, task);
            })
            .POST("/internal/chapters/{id}/heartbeat", r -> {
                jobs.heartbeat(r.pathVariable("id"), r.headers().firstHeader("X-Job-Attempt"));
                return ServerResponse.noContent().build();
            })
            .POST("/internal/chapters/{id}/finish", r -> {
                var data = r.body(ObjectNode.class);
                String receipt = data.path("receipt").asText();
                if (receipt.length() != 36 || !(data.get("result") instanceof ObjectNode result))
                    throw fail(422, "无效回执");
                jobs.finish(r.pathVariable("id"), r.headers().firstHeader("X-Job-Attempt"), receipt, data.path("outcome").asText(), result);
                return ServerResponse.noContent().build();
            })
            .route(path("/internal/**"), r -> ServerResponse.notFound().build())
            .onError(ResponseStatusException.class, (ex,r) -> {
                var problem = (ResponseStatusException)ex;
                return json(problem.getStatusCode().value(), Map.of("detail", problem.getReason()));
            }).build();
        var proxy = org.springframework.cloud.gateway.server.mvc.handler.GatewayRouterFunctions.route("existing-workbench")
            .route(path("/error").negate(), http())
            .before(uri(URI.create("http://127.0.0.1:" + pythonPort)))
            .before(removeRequestHeader("Authorization"))
            .before(setRequestHeader("X-Stardust-Gateway", backendToken))
            .build();
        return business.and(proxy);
    }

    private ServerResponse submit(ServerRequest request, ChapterJobs jobs, boolean generate) throws Exception {
        JsonNode body = request.headers().contentLength().orElse(-1) == 0 ? null : request.body(JsonNode.class);
        String key = request.headers().firstHeader("Idempotency-Key");
        if (key == null && body != null) key = body.path("idempotency_key").asText(null);
        if (key == null || key.isEmpty()) key = UUID.randomUUID().toString();
        if (key.length() > 120) throw fail(422, "请求编号过长");
        JsonNode config = body == null ? null : body.get("llm_config");
        if (config != null && !config.isNull() && !"ollama".equals(config.path("provider").asText()))
            throw fail(422, "本地 Java 试点请在模型设置中选择 Ollama");
        String model = config == null ? "" : config.path("model").asText("");
        if (model.length() > 150) throw fail(422, "模型名称过长");
        var job = jobs.submit(request.pathVariable("project"), request.pathVariable("section"), key, model);
        return json(202, generate ? Map.of("status", "processing", "job_id", job.get("id").asText()) : job);
    }

    private static ServerResponse json(int status, Object value) {
        return ServerResponse.status(status).contentType(MediaType.APPLICATION_JSON)
            .header("Cache-Control", "private, no-store").body(value);
    }
}
