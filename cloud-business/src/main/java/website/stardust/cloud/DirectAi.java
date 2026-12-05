package website.stardust.cloud;

import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import java.io.IOException;
import java.util.Map;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.servlet.HandlerMapping;
import org.springframework.web.server.ResponseStatusException;

/** The workbench uses the same bearer contract for retrieval, inference and project business commands. */
@RestController
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectAi {
    private final DirectEngine engine;
    private final SupabaseClient db;
    DirectAi(DirectEngine engine, SupabaseClient db) { this.engine = engine; this.db = db; }

    @PostMapping({"/api/route","/api/model-config/test"})
    void classifyOrTest(HttpServletRequest request, HttpServletResponse response) throws IOException {
        invoke(request, response, null);
    }

    @GetMapping({"/api/skill-cards","/api/health","/api/models/preset"})
    void modelInfo(HttpServletRequest request, HttpServletResponse response) throws IOException {
        invoke(request, response, null);
    }

    @PostMapping({"/api/projects/{project}/chat","/api/projects/{project}/search/papers",
            "/api/projects/{project}/search/knowledge","/api/projects/{project}/search/materials",
            "/api/projects/{project}/search/official","/api/projects/{project}/official/preview",
            "/api/projects/{project}/amendments/preview","/api/projects/{project}/intake/propose",
            "/api/projects/{project}/facts/propose","/api/projects/{project}/diagrams/propose",
            "/api/projects/{project}/review","/api/projects/{project}/validate"})
    void analyze(@PathVariable String project, HttpServletRequest request, HttpServletResponse response) throws IOException {
        own(db, request.getHeader("Authorization"), project);
        invoke(request, response, project);
    }

    private void invoke(HttpServletRequest request, HttpServletResponse response, String project) throws IOException {
        // Use this controller's matched literal mapping, never the browser's raw URI.
        String pattern = (String) request.getAttribute(HandlerMapping.BEST_MATCHING_PATTERN_ATTRIBUTE);
        String operation = pattern.substring("/api/".length());
        if (project != null) operation = operation.replace("{project}", project);
        engine.invoke(operation, request, response);
    }

    static void own(SupabaseClient db, String authorization, String project) {
        if (!project.matches("[a-f0-9]{32}"))
            throw new ResponseStatusException(HttpStatus.NOT_FOUND, "项目不存在");
        var row = db.get(CloudIdentity.token(authorization), "projects", Map.of("select","id","limit","1",
                "id","eq." + project,"owner_id","eq." + CloudIdentity.userId()));
        if (!row.isArray() || row.isEmpty())
            throw new ResponseStatusException(HttpStatus.NOT_FOUND, "项目不存在");
    }
}
