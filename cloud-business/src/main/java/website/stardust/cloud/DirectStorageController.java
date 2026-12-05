package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import jakarta.servlet.ServletException;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.Part;
import java.io.IOException;
import java.util.ArrayList;
import java.util.HashSet;

import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.HttpHeaders;
import org.springframework.http.MediaType;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.*;

import static website.stardust.cloud.DirectDocumentStore.error;
import static website.stardust.cloud.DirectStorageClient.*;

@RestController
@ConditionalOnProperty(name="stardust.direct-workbench",havingValue="true")
@RequestMapping("/api/storage/proxy/object")
class DirectStorageController {
    private final DirectStorageClient storage;
    private final DirectDocumentStore store;

    DirectStorageController(DirectStorageClient storage, DirectDocumentStore store) {
        this.storage = storage;
        this.store = store;
    }

    @RequestMapping(value={"/" + BUCKET + "/{*path}","/authenticated/" + BUCKET + "/{*path}"},
            method={RequestMethod.GET,RequestMethod.POST,RequestMethod.PUT,RequestMethod.DELETE})
    ResponseEntity<?> object(@RequestHeader("Authorization") String authorization, @PathVariable String path,
                                  HttpServletRequest request) throws IOException, ServletException {
        String token = CloudIdentity.token(authorization);
        String key = path.substring(1);
        store.project(token, checkPath(key));
        String method = request.getMethod();
        String mime = TYPES.get(extension(key));
        if (method.equals("GET"))
            return ResponseEntity.ok().header(HttpHeaders.CONTENT_DISPOSITION, "attachment")
                    .header("X-Content-Type-Options", "nosniff").header(HttpHeaders.CACHE_CONTROL, "private, no-store")
                    .contentType(MediaType.parseMediaType(mime)).body(storage.download(token, key));
        Reply result;
        if (method.equals("POST") || method.equals("PUT")) {
            java.io.InputStream input;
            if (request.getContentType() != null && request.getContentType().startsWith("multipart/form-data")) {
                Part file = null;
                for (Part part : request.getParts()) {
                    if (part.getSubmittedFileName() != null) {
                        if (file != null) throw error(400, "请选择一个材料文件");
                        file = part;
                    }
                }
                if (file == null) throw error(400, "缺少材料文件");
                input = file.getInputStream();
            } else {
                input = request.getInputStream();
            }
            try (input) { result = storage.upload(token, method, key, mime, input, "true".equals(request.getHeader("x-upsert"))); }
        } else {
            result = storage.object(token, method, key, null, null, false);
        }
        var response = ResponseEntity.status(result.status()).header("X-Content-Type-Options", "nosniff")
                .header(HttpHeaders.CACHE_CONTROL, "private, no-store");
        return response.contentType(MediaType.APPLICATION_JSON).body(result.body());
    }

    @DeleteMapping("/" + BUCKET)
    ResponseEntity<byte[]> remove(@RequestHeader("Authorization") String authorization, @RequestBody JsonNode input) {
        String token = CloudIdentity.token(authorization);
        JsonNode prefixes = input.path("prefixes");
        if (!prefixes.isArray() || prefixes.isEmpty() || prefixes.size() > 1000) throw error(422, "文件清单无效");
        var paths = new ArrayList<String>();
        var projects = new HashSet<String>();
        for (JsonNode item : prefixes) {
            projects.add(checkPath(item.asText("")));
            paths.add(item.asText());
        }
        projects.forEach(pid -> store.project(token, pid));
        var reply = storage.remove(token, paths);
        return ResponseEntity.status(reply.status()).contentType(MediaType.APPLICATION_JSON).body(reply.body());
    }
}
