package website.stardust.cloud;

import com.fasterxml.jackson.databind.ObjectMapper;
import java.io.IOException;
import java.io.InputStream;
import java.nio.file.Files;
import java.nio.file.Path;
import org.springframework.core.io.InputStreamResource;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.util.List;
import java.util.Map;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.stereotype.Component;

import static website.stardust.cloud.DirectDocumentStore.error;

@Component
@ConditionalOnProperty(name="stardust.direct-workbench",havingValue="true")
class DirectStorageClient {
    static final String BUCKET = "stardust-project-files";
    static final int INLINE_BYTES = 1_048_576;
    static final int MAX_BYTES = 50_000_000;
    static final Map<String,String> TYPES = Map.of("txt", "text/plain", "md", "text/markdown", "pdf", "application/pdf",
            "docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "jpg", "image/jpeg", "jpeg", "image/jpeg", "png", "image/png", "webp", "image/webp");
    private final HttpClient http = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(5))
            .followRedirects(HttpClient.Redirect.NEVER).build();
    private final String endpoint;
    private final String key;
    private final ObjectMapper json;

    DirectStorageClient(SupabaseClient db, ObjectMapper json, @Value("${SUPABASE_URL}") String origin) {
        this.key = db.publicKey();
        this.json = json;
        this.endpoint = origin.replaceFirst("/$", "") + "/storage/v1/object/" + BUCKET;
    }

    static String extension(String name) {
        int dot = name.lastIndexOf('.');
        String ext = dot < 0 ? "" : name.substring(dot + 1).toLowerCase(java.util.Locale.ROOT);
        if (!TYPES.containsKey(ext)) throw error(415, "不支持该文件格式");
        return ext;
    }

    static String checkPath(String path) {
        String[] parts = path.split("/", -1);
        if (parts.length != 3 || !parts[0].equals(CloudIdentity.userId()) || !parts[1].matches("[0-9a-f]{32}")
                || !parts[2].matches("[0-9a-f]{32}\\.(txt|md|docx|pdf|jpg|jpeg|webp|png)")) {
            throw error(403, "上传路径与当前账号或项目不匹配");
        }
        return parts[1];
    }

    record Reply(int status, String type, byte[] body, long length) {
        Reply checked() {
            if (status < 200 || status >= 300) {
                throw error(status >= 400 && status <= 499 && org.springframework.http.HttpStatus.resolve(status) != null
                        ? status : 503, "材料存储操作未完成");
            }
            return this;
        }
    }

    Reply object(String token, String method, String path, String type, byte[] body, boolean upsert) {
        checkPath(path);
        return send(token, method, endpoint + "/" + path, type, body, upsert);
    }

    Reply upload(String token, String method, String key, String type, InputStream input, boolean upsert) throws IOException {
        checkPath(key);
        // A repeatable file publisher supplies Content-Length to object storage without
        // retaining incoming multipart data or chunked uploads in the small JVM heap.
        Path temp = Files.createTempFile("stardust-upload-", ".part");
        try {
            try (var out = Files.newOutputStream(temp)) {
                byte[] buffer = new byte[32768];
                long total = 0;
                for (int count; (count = input.read(buffer)) != -1;) {
                    if ((total += count) > MAX_BYTES) throw error(413, "材料大小超过限制");
                    out.write(buffer, 0, count);
                }
            }
            return exchange(token, method, endpoint + "/" + key, type, HttpRequest.BodyPublishers.ofFile(temp), upsert);
        } finally {
            Files.deleteIfExists(temp);
        }
    }

    InputStreamResource download(String token, String path) {
        checkPath(path);
        var request = request(token, endpoint + "/" + path).GET().build();
        try {
            var response = http.send(request, HttpResponse.BodyHandlers.ofInputStream());
            var body = response.body();
            if (response.statusCode() != 200 || response.headers().firstValueAsLong("content-length").orElse(0) > MAX_BYTES) {
                body.close();
                if (response.statusCode() == 404) throw error(404, "未找到材料原件");
                throw SupabaseClient.unavailable();
            }
            return new InputStreamResource(new InputStream() {
                long count;
                @Override public int read(byte[] buffer, int offset, int length) throws IOException {
                    int n = body.read(buffer, offset, length);
                    if (n > 0 && (count += n) > MAX_BYTES) throw new IOException("Oversized material");
                    return n;
                }
                @Override public int read() throws IOException {
                    int value = body.read();
                    if (value >= 0 && ++count > MAX_BYTES) throw new IOException("Oversized material");
                    return value;
                }
                @Override public void close() throws IOException { body.close(); }
            });
        } catch (IOException ex) {
            throw SupabaseClient.unavailable();
        } catch (InterruptedException ex) {
            Thread.currentThread().interrupt();
            throw SupabaseClient.unavailable();
        }
    }

    Reply remove(String token, List<String> paths) {
        paths.forEach(DirectStorageClient::checkPath);
        try {
            return send(token, "DELETE", endpoint, "application/json", json.writeValueAsBytes(Map.of("prefixes", paths)), false).checked();
        } catch (com.fasterxml.jackson.core.JsonProcessingException ex) {
            throw SupabaseClient.unavailable();
        }
    }

    private Reply send(String token, String method, String url, String type, byte[] body, boolean upsert) {
        return exchange(token, method, url, type, body == null ? HttpRequest.BodyPublishers.noBody()
                : HttpRequest.BodyPublishers.ofByteArray(body), upsert);
    }

    private HttpRequest.Builder request(String token, String url) {
        return HttpRequest.newBuilder(URI.create(url)).header("apikey", key)
                .header("Authorization", "Bearer " + token).timeout(Duration.ofSeconds(45));
    }

    private Reply exchange(String token, String method, String url, String type, HttpRequest.BodyPublisher body, boolean upsert) {
        var request = request(token, url);
        if (type != null) request.header("Content-Type", type);
        if ("POST".equals(method)) request.header("x-upsert", Boolean.toString(upsert));
        request.method(method, body);
        try {
            var response = http.send(request.build(), HttpResponse.BodyHandlers.ofInputStream());
            try (var stream = response.body()) {
                if (response.statusCode() >= 300 && response.statusCode() < 400) throw SupabaseClient.unavailable();
                boolean file = "GET".equals(method) && response.statusCode() == 200;
                byte[] bytes = read(stream, file ? MAX_BYTES : 64 * 1024);
                return new Reply(response.statusCode(), response.headers().firstValue("content-type").orElse("application/octet-stream"),
                        bytes, response.headers().firstValueAsLong("content-length").orElse(-1));
            }
        } catch (IOException ex) {
            throw SupabaseClient.unavailable();
        } catch (InterruptedException ex) {
            Thread.currentThread().interrupt();
            throw SupabaseClient.unavailable();
        }
    }

    static byte[] read(InputStream stream, int max) throws IOException {
        byte[] bytes = stream.readNBytes(max + 1);
        if (bytes.length > max) throw error(413, "材料大小超过限制");
        return bytes;
    }
}
