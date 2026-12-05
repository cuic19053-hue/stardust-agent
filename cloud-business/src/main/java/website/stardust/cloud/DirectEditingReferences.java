package website.stardust.cloud;

import static website.stardust.cloud.DirectProjectStore.*;
import com.fasterxml.jackson.databind.*;
import com.fasterxml.jackson.databind.node.*;
import java.io.IOException;
import java.net.URI;
import java.net.URLEncoder;
import java.net.http.*;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.*;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.server.ResponseStatusException;

@RestController
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectEditingReferences {
    private final DirectProjectStore store;
    private final ObjectMapper json;
    private final HttpClient http = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(4))
            .followRedirects(HttpClient.Redirect.NEVER).build();

    DirectEditingReferences(DirectProjectStore store, ObjectMapper json) { this.store=store; this.json=json; }

    @PostMapping("/api/projects/{id}/references/confirm")
    ObjectNode confirm(@RequestHeader("Authorization") String auth, @PathVariable String id, @RequestBody ObjectNode body) {
        ObjectNode project = store.find(auth,id);
        ObjectNode ref = obj().put("title",text(body,"title",3,500));
        Map.of("venue",300,"doi",200,"url",1000,"abstract",5000,"source_type",40,"published_at",80)
                .forEach((key,max) -> ref.put(key,body.has(key) ? text(body,key,0,max) : key.equals("source_type") ? "paper" : ""));
        ArrayNode authors = ref.putArray("authors");
        if (body.has("authors") && !body.get("authors").isArray()) throw invalid("作者须为列表");
        for (JsonNode author : body.path("authors")) {
            if (!author.isTextual()) throw invalid("作者须为文本");
            if (authors.size()<12) authors.add(clip(author.textValue(),160));
        }
        if (body.hasNonNull("year") && !body.get("year").isIntegralNumber()) throw invalid("年份须为整数");
        ref.set("year",body.get("year"));
        String doi = ref.get("doi").textValue().replaceFirst("^https?://doi\\.org/","");
        if (!doi.isEmpty()) {
            verify(doi,ref.get("title").textValue());
            ref.put("doi",doi);
        }
        boolean official = Set.of("official","policy","school_notice").contains(ref.path("source_type").textValue());
        if (official && !officialUrl(ref.path("url").textValue())) throw invalid("官方通知只接受 edu.cn 或 gov.cn 来源链接。");
        String key = official ? "official_sources" : "references";
        for (int attempt=0;;attempt++) {
            checkRevision(project,body);
            ObjectNode state = object(project,"state").deepCopy();
            JsonNode prior = state.path(key);
            ArrayNode refs = prior.isArray() ? ((ArrayNode)prior).deepCopy() : arr();
            if (!prior.isMissingNode() && !prior.isArray()) refs.add(prior);
            boolean found=false;
            for (int i=0;i<refs.size();i++) {
                JsonNode previous = refs.get(i);
                if (!previous.isObject()) continue;
                if (official && previous.path("url").equals(ref.path("url"))) {
                    if (managed(previous)) refs.set(i,ref);
                    found=true;
                    break;
                }
                if (!official && same(previous,ref)) { found=true; break; }
            }
            if (!found) refs.add(ref);
            if (!refs.equals(prior)) {
                state.set(key,refs);
                try {
                    ObjectNode saved = store.save(auth,project,obj().set("state",state));
                    return receipt(saved.path("state").path(key),ref);
                } catch (ResponseStatusException e) {
                    if (attempt>=2 || e.getStatusCode().value()!=409 || body.hasNonNull("expected_revision")) throw e;
                    project=store.find(auth,id);
                    continue;
                }
            }
            return receipt(refs,ref);
        }
    }

    private static ObjectNode receipt(JsonNode refs, JsonNode ref) {
        return obj().put("confirmed",true).put("source_type",ref.path("source_type").asText()).set("references",refs);
    }

    static boolean officialUrl(String url) {
        try {
            URI uri = URI.create(url);
            String host = uri.getHost();
            if (host==null || uri.getUserInfo()!=null || !Set.of("https","http").contains(uri.getScheme())) return false;
            host=host.toLowerCase(Locale.ROOT);
            return host.endsWith(".edu.cn") || host.endsWith(".gov.cn");
        } catch (IllegalArgumentException e) { return false; }
    }

    private static boolean managed(JsonNode value) {
        Set<String> keys = value.properties().stream().map(Map.Entry::getKey).collect(java.util.stream.Collectors.toSet());
        if (!value.has("source_type")) return Set.of("title","url").containsAll(keys);
        return "official".equals(value.path("source_type").asText()) && value.path("title").isTextual()
                && Set.of("title","url","source_type","document_id").containsAll(keys);
    }

    private static boolean same(JsonNode saved, JsonNode ref) {
        if (!ref.path("doi").asText("").isEmpty() || !saved.path("doi").asText("").isEmpty())
            return ref.path("doi").asText("").equalsIgnoreCase(saved.path("doi").asText(""));
        if (!ref.path("url").asText("").isEmpty() || !saved.path("url").asText("").isEmpty())
            return ref.path("url").asText().strip().equals(saved.path("url").asText("").strip())
                    && ref.path("title").asText().strip().equals(saved.path("title").asText("").strip());
        return ref.path("title").equals(saved.path("title")) && ref.path("year").asText("").equals(saved.path("year").asText(""))
                && ref.path("authors").equals(saved.hasNonNull("authors") ? saved.get("authors") : arr())
                && ref.path("venue").asText("").equals(saved.path("venue").asText(""));
    }

    private void verify(String doi, String title) {
        String url = "https://api.crossref.org/works/" + URLEncoder.encode(doi,StandardCharsets.UTF_8).replace("+","%20");
        var request = HttpRequest.newBuilder(URI.create(url)).header("User-Agent","StardustWorkbench/1.0")
                .timeout(Duration.ofSeconds(10)).build();
        try {
            var response = http.send(request,HttpResponse.BodyHandlers.ofInputStream());
            try (var input = response.body()) {
                if (response.statusCode()!=200) throw invalid("无法核验该 DOI。");
                byte[] bytes = input.readNBytes(1_000_001);
                if (bytes.length>1_000_000) throw invalid("无法核验该 DOI。");
                String verified = json.readTree(bytes).path("message").path("title").path(0).asText("");
                if (verified.isBlank() || !normalize(verified).equals(normalize(title)))
                    throw invalid("输入标题与 DOI 记录不一致。");
            }
        } catch (IOException e) { throw invalid("无法核验该 DOI。"); }
        catch (InterruptedException e) { Thread.currentThread().interrupt(); throw SupabaseClient.unavailable(); }
    }
    private static String normalize(String title) {
        return title.toLowerCase(Locale.ROOT).replaceAll("[^a-z0-9\\u4e00-\\u9fff]","");
    }
}
