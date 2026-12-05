package website.stardust.cloud;

import static website.stardust.cloud.DirectProjectStore.*;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.io.IOException;
import java.net.URI;
import java.net.http.*;
import java.time.Duration;
import java.util.*;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.web.bind.annotation.*;

@RestController
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectProjectFiles {
    private final DirectProjectStore store;
    private final ObjectMapper json;
    private final URI endpoint;
    private final String readerSecret;
    private final DirectEngine engine;
    private final HttpClient http = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(5))
            .followRedirects(HttpClient.Redirect.NEVER).build();

    DirectProjectFiles(DirectProjectStore store, ObjectMapper json, DirectEngine engine, @Value("${SUPABASE_URL}") String origin,
                       @Value("${MATERIAL_SUBMIT_SECRET:}") String readerSecret) {
        this.store = store;
        this.engine = engine;
        this.json = json;
        this.readerSecret = readerSecret;
        this.endpoint = URI.create(origin).resolve("/storage/v1/object/stardust-project-files");
    }

    private byte[] storage(String auth, String method, String path, byte[] bytes, String type, int max) {
        var request = HttpRequest.newBuilder(URI.create(endpoint+path)).timeout(Duration.ofSeconds(45))
                .header("apikey",store.db.publicKey()).header("Authorization",auth).header("Content-Type",type)
                .method(method,bytes == null ? HttpRequest.BodyPublishers.noBody() : HttpRequest.BodyPublishers.ofByteArray(bytes));
        try {
            var reply = http.send(request.build(),HttpResponse.BodyHandlers.ofInputStream());
            try (var in = reply.body()) {
                if (reply.statusCode()==404 && method.equals("GET")) throw missing();
                if (reply.statusCode()/100 != 2) throw SupabaseClient.unavailable();
                return DirectStorageClient.read(in,max);
            }
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw SupabaseClient.unavailable();
        } catch (IOException e) { throw SupabaseClient.unavailable(); }
    }

    private static String root(String id) {
        if (!id.matches("[A-Za-z0-9_-]{1,128}")) throw missing();
        return CloudIdentity.userId() + "/" + id + "/";
    }

    record Picture(byte[] bytes, String mime, String extension) {}

    static Picture picture(byte[] bytes) {
        if (bytes.length >= 8 && Arrays.equals(bytes,0,8,new byte[]{(byte)137,80,78,71,13,10,26,10},0,8))
            return new Picture(bytes,"image/png","png");
        if (bytes.length >= 3 && bytes[0]==(byte)255 && bytes[1]==(byte)216 && bytes[2]==(byte)255)
            return new Picture(bytes,"image/jpeg","jpg");
        if (bytes.length >= 12 && bytes[0]=='R' && bytes[1]=='I' && bytes[2]=='F' && bytes[3]=='F'
                && bytes[8]=='W' && bytes[9]=='E' && bytes[10]=='B' && bytes[11]=='P')
            return new Picture(bytes,"image/webp","webp");
        throw SupabaseClient.unavailable();
    }

    String uploadFigure(String auth, String id, Picture picture) {
        String path = root(id) + "_generated/diagram-" + newId() + "." + picture.extension();
        try {
            storage(auth,"POST","/" + path,picture.bytes(),picture.mime(),65536);
        } catch (org.springframework.web.server.ResponseStatusException failure) {
            // No project write has started, including after an ambiguous upload timeout.
            try { remove(auth,id,List.of(path)); } catch (RuntimeException cleanup) { failure.addSuppressed(cleanup); }
            throw failure;
        }
        return "storage://" + path;
    }

    void ensureGenerated(String auth,String id,String imageId,String preview,Picture file) {
        if (!imageId.matches("[0-9a-f]{32}")) throw SupabaseClient.unavailable();
        String path = root(id) + "_generated/diagram-" + imageId + "." + file.extension();
        if (!preview.equals("storage://" + path)) throw SupabaseClient.unavailable();
        try {
            storage(auth,"POST","/" + path,file.bytes(),file.mime(),65536);
        } catch (org.springframework.web.server.ResponseStatusException uncertain) {
            // Immutable create can return duplicate or lose its acknowledgement. Verify the existing bytes.
            try {
                if (Arrays.equals(file.bytes(), preview(auth,id,preview).bytes())) return;
            } catch (org.springframework.web.server.ResponseStatusException unavailable) {
                uncertain.addSuppressed(unavailable);
            }
            throw uncertain;
        }
    }

    void discardFigure(String auth, String id, String preview) {
        String prefix = "storage://" + root(id) + "_generated/diagram-";
        if (!preview.startsWith(prefix) || !preview.substring(prefix.length()).matches("[0-9a-f]{32}\\.(png|jpg|webp)")) return;
        remove(auth,id,List.of(preview.substring("storage://".length())));
    }

    Picture preview(String auth, String id, String stored) {
        String prefix = "storage://" + root(id) + "_generated/";
        if (!stored.startsWith(prefix) || !stored.substring(prefix.length()).matches("[A-Za-z0-9_-]+(?:\\.[a-zA-Z0-9]+)?"))
            throw missing();
        return picture(storage(auth,"GET","/"+stored.substring("storage://".length()),null,"application/octet-stream",50_000_000));
    }

    private void remove(String auth, String id, List<String> paths) {
        String prefix = root(id);
        if (paths.stream().anyMatch(p -> !p.startsWith(prefix) || Arrays.stream(p.substring(prefix.length()).split("/",-1))
                .anyMatch(s -> s.isBlank() || s.equals(".") || s.equals("..") || s.contains("\\")))) throw missing();
        for (int start=0; start<paths.size(); start+=500) {
            try {
                byte[] body = json.writeValueAsBytes(Map.of("prefixes",paths.subList(start,Math.min(paths.size(),start+500))));
                storage(auth,"DELETE","",body,"application/json",2_000_000);
            } catch (IOException e) { throw SupabaseClient.unavailable(); }
        }
    }

    private void addGenerated(Set<String> paths, String id, String value) {
        String path = value.startsWith("storage://") ? value.substring(10) : value;
        if (path.startsWith(root(id)+"_generated/")) paths.add(path);
    }

    private JsonNode jobs(String auth, String action, String id, int offset) {
        if (engine.brokerEnabled()) {
            return switch (action) {
                case "has_jobs" -> engine.compute(auth, "ops-material-has-jobs", obj().put("project_id", id));
                case "cleanup_paths" -> engine.compute(auth, "ops-material-cleanup", obj().put("project_id", id).put("offset", offset));
                default -> throw new IllegalArgumentException();
            };
        }
        var params = obj().put("p_action",action).put("p_secret",readerSecret);
        params.set("p_args",obj().put("project_id",id).put("offset",offset).put("limit",500));
        return store.db.rpc(token(auth),"material_jobs_api",params);
    }

    @DeleteMapping("/api/projects/{id}")
    Map<String,Boolean> delete(@RequestHeader("Authorization") String auth, @PathVariable String id,
                               @RequestParam(name="expected_revision",required=false) Long expected) {
        if (!id.matches("[A-Za-z0-9_-]{1,128}")) return Map.of("deleted",false);
        JsonNode row = store.cloud.get(auth,obj().put("project_id",id)).get("project");
        if (row == null || row.isNull()) return Map.of("deleted",false);
        var project = dto(row);
        if (!CloudIdentity.userId().equals(project.path("owner_id").textValue()) || !id.equals(project.path("id").asText())) throw missing();
        long revision = revision(project);
        JsonNode pending = project.path("state").path(PENDING_DELETE);
        if (expected != null && expected != revision && (!pending.isIntegralNumber() || expected != pending.longValue())) throw conflict();
        Set<String> paths = new LinkedHashSet<>();
        for (JsonNode doc : store.rows(auth,"documents",Map.of("select","storage_path","project_id","eq."+id,"order","id.asc")))
            paths.add(doc.required("storage_path").asText());
        addGenerated(paths,id,project.path("state").path("exported_docx_storage_path").asText(""));
        for (JsonNode retired : project.path("state").path("_retired_figure_files")) addGenerated(paths,id,retired.asText(""));
        for (JsonNode diagram : project.path("diagrams")) addGenerated(paths,id,diagram.path("preview").asText(""));
        JsonNode hasJobs = jobs(auth,"has_jobs",id,0);
        if (!hasJobs.isBoolean()) throw SupabaseClient.unavailable();
        if (hasJobs.booleanValue()) {
            for (int offset=0;;offset+=500) {
                JsonNode batch = jobs(auth,"cleanup_paths",id,offset);
                if (!batch.isArray()) throw SupabaseClient.unavailable();
                for (JsonNode item : batch) for (String field : List.of("output_path","image_path")) {
                    String path = item.path(field).asText("");
                    if (path.startsWith(root(id)+"_material/")) paths.add(path);
                }
                if (batch.size()<500) break;
            }
        }
        paths.removeIf(path -> !path.startsWith(root(id)));
        if (!paths.isEmpty()) {
            // Fence direct editors before touching storage. If cleanup is interrupted, the row and its paths
            // remain available to the owner's next DELETE. An earlier project revision cannot start cleanup.
            if (!pending.isIntegralNumber()) {
                var state = object(project,"state").deepCopy().put(PENDING_DELETE,revision);
                var command = obj().put("project_id",id).put("expected_revision",revision);
                command.set("fields",obj().set("state",state));
                revision = revision(dto(store.cloud.update(auth,command).get("project")));
            }
            remove(auth,id,List.copyOf(paths));
        }
        JsonNode removed = store.db.write(token(auth),"DELETE","projects",Map.of("select","id","id","eq."+id,
                "owner_id","eq."+CloudIdentity.userId(),"material_revision","eq."+revision),null);
        if (!removed.isArray()) throw SupabaseClient.unavailable();
        if (removed.isEmpty()) throw conflict();
        return Map.of("deleted",true);
    }
}
