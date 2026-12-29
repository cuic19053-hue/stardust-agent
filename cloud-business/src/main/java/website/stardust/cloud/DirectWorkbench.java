package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Base64;
import java.util.HexFormat;
import java.util.LinkedHashMap;
import java.util.Map;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.context.annotation.Configuration;
import org.springframework.core.env.Environment;
import org.springframework.core.io.ClassPathResource;
import org.springframework.http.CacheControl;
import org.springframework.http.MediaType;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.server.ResponseStatusException;
import org.springframework.web.servlet.config.annotation.ResourceHandlerRegistry;
import org.springframework.web.servlet.config.annotation.WebMvcConfigurer;

@Configuration
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectAssets implements WebMvcConfigurer {
    @Override public void addResourceHandlers(ResourceHandlerRegistry handlers) {
        handlers.addResourceHandler("/static/**").addResourceLocations("classpath:/workbench/ui/")
                .setCacheControl(CacheControl.noCache());
    }
}

@RestController
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectWorkbench {
    private final Environment env;
    private final DirectEngine engine;
    private final DirectBillingSettings billing;
    private final ObjectNode skills;
    private final ObjectMapper json;
    private final String integrity;
    private final String appScriptVersion;

    DirectWorkbench(Environment env, DirectEngine engine, ObjectMapper json, DirectBillingSettings billing) throws Exception {
        this.env = env; this.engine = engine; this.json = json; this.billing = billing;
        var items = json.createArrayNode();
        try (var catalogue = new ClassPathResource("workbench/index.json").getInputStream()) {
            for (JsonNode record : json.readTree(catalogue).required("skills")) {
                var item = items.addObject().put("id",record.required("name").asText())
                        .put("name",record.required("display_name").asText());
                for (String field : new String[]{"category","description","triggers","support_level"})
                    item.set(field,record.path(field));
            }
        }
        skills = json.createObjectNode().put("total",items.size());
        skills.set("skills",items);
        byte[] appScript = new ClassPathResource("workbench/ui/app.js").getContentAsByteArray();
        appScriptVersion = HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(appScript), 0, 8);
        byte[] bytes = new ClassPathResource("workbench/ui/student-intake-local.js").getContentAsByteArray();
        integrity = "sha256-" + Base64.getEncoder().encodeToString(MessageDigest.getInstance("SHA-256").digest(bytes));
    }

    @GetMapping(value={"/","/student-intake","/student-intake/local"},produces=MediaType.TEXT_HTML_VALUE)
    ResponseEntity<String> page(jakarta.servlet.http.HttpServletRequest request) throws IOException {
        String file = switch(request.getRequestURI()) {
            case "/student-intake" -> "student-intake.html";
            case "/student-intake/local" -> "student-intake-local.html";
            default -> "index.html";
        };
        String page = new ClassPathResource("workbench/ui/"+file).getContentAsString(StandardCharsets.UTF_8);
        var reply = ResponseEntity.ok().cacheControl(CacheControl.noCache()).header("Referrer-Policy","no-referrer");
        if (file.equals("index.html"))
            page = page.replace("/static/app.js\"", "/static/app.js?v=" + appScriptVersion + "\"");
        if (file.equals("student-intake-local.html")) {
            page = page.replace("data-intake-script", "integrity=\"" + integrity + "\"");
            reply.header("Content-Security-Policy","default-src 'self'; script-src '" + integrity +
                    "'; style-src 'self'; img-src 'self' data:; connect-src 'none'; worker-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'");
        }
        return reply.body(page);
    }

    @GetMapping("/student-intake/local/rules")
    Map<String,String> intakeRules() throws IOException {
        var rules = new LinkedHashMap<String,String>();
        for (String name : new String[]{"source_contacts","student_intake","student_intake_guard","student_intake_review","student_intake_browser"})
            rules.put(name,new ClassPathResource("workbench/intake-rules/"+name+".py").getContentAsString(StandardCharsets.UTF_8));
        return rules;
    }

    @GetMapping("/api/skills")
    ObjectNode skills() { return skills; }

    @GetMapping("/api/ping")
    ObjectNode ping() {
        ObjectNode reply = json.createObjectNode().put("status","ok").put("business_runtime","spring-boot").put("layout_rev",3);
        String sha = env.getProperty("STARDUST_SOURCE_COMMIT","");
        if (sha.matches("[0-9a-f]{40}")) reply.put("commit",sha.substring(0,7)).put("commit_sha",sha)
                .put("commit_url","https://github.com/cuic19053-hue/stardust-agent/commit/" + sha);
        return reply;
    }

    @GetMapping("/api/config")
    ObjectNode config(@RequestParam(name="scope", defaultValue="") String scope) {
        var settings = json.createObjectNode().put("cloud_mode",true).put("direct_spring",true)
                .put("spring_material_qa", engine.localMaterialQaEnabled())
                .put("supabase_url",env.getRequiredProperty("SUPABASE_URL"))
                .put("supabase_publishable_key",env.getRequiredProperty("SUPABASE_PUBLISHABLE_KEY"))
                .put("turnstile_site_key",env.getProperty("TURNSTILE_SITE_KEY",""))
                .put("payment_enabled",false).put("max_upload_bytes",50_000_000)
                .put("storage_upload_endpoint","");
        boolean membership = env.getProperty("MEMBERSHIP_CHECKOUT_ENABLED", Boolean.class, false);
        settings.put("membership_checkout_enabled", membership);
        if (scope.equals("auth")) return settings.put("auth_only", true);
        JsonNode caps;
        try {
            caps = engine.capabilities();
        } catch (ResponseStatusException unavailable) {
            caps = json.createObjectNode();
        }
        billing.publicRedemptionSettings(settings, engine.brokerEnabled() ? caps : null);
        if (membership) {
            settings.put("card_redemption_enabled", false).put("voucher_redemption_enabled", false);
            settings.put("card_shop_url", "");
        }
        for (String capability : new String[]{"preset_enabled","private_embedding_configured"})
            settings.put(capability,caps.path(capability).booleanValue());
        return settings;
    }
}
