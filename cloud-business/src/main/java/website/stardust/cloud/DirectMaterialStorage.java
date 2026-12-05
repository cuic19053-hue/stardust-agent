package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.io.*;
import java.net.URI;
import java.net.http.*;
import java.nio.file.*;
import java.time.Duration;
import java.util.HashSet;
import java.util.zip.ZipFile;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.stereotype.Component;

@Component
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectMaterialStorage {
    static final String FILE = "(proposal\\.(docx|pdf)|figure\\.png|base\\.png|source\\.(svg|html)|spec\\.json|report\\.json|page-[0-9]{3}\\.png)";
    private static final String STORAGE = "/storage/v1/object/";
    private static final String BUCKET = "stardust-project-files/";
    private final HttpClient http = HttpClient.newBuilder().followRedirects(HttpClient.Redirect.NEVER)
            .connectTimeout(Duration.ofSeconds(5)).build();
    private final ObjectMapper json;
    private final URI origin;
    private final SupabaseClient db;

    private final Path tempRoot;

    DirectMaterialStorage(@Value("${SUPABASE_URL}") String origin, ObjectMapper json, SupabaseClient db,
            @Value("${java.io.tmpdir}") Path tempRoot) {
        this.tempRoot = tempRoot;
        this.origin = URI.create(origin);
        this.json = json;
        this.db = db;
    }

    static String documentPath(String owner, String pid, JsonNode doc) {
        String id = doc.path("id").asText();
        String path = doc.path("storage_path").asText();
        String prefix = owner + "/" + pid + "/";
        if (!id.matches(CloudTasksInput.ID) || !path.startsWith(prefix)
                || !path.substring(prefix.length()).matches(id + "(\\.[a-z0-9]{1,12})?"))
            throw DirectMaterialData.missing();
        return path;
    }

    static String root(String owner, String pid, String id) {
        if (!pid.matches(CloudTasksInput.ID) || !id.matches(CloudTasksInput.ID)) throw DirectMaterialData.missing();
        return owner + "/" + pid + "/_material/" + id;
    }

    private HttpResponse<InputStream> send(String auth, String path, boolean sign) throws IOException, InterruptedException {
        var request = HttpRequest.newBuilder(origin.resolve(STORAGE + path)).timeout(Duration.ofSeconds(45))
                .header("apikey", db.publicKey()).header("Authorization", "Bearer " + CloudIdentity.token(auth));
        if (sign) request.header("Content-Type", "application/json")
                .POST(HttpRequest.BodyPublishers.ofString("{\"expiresIn\":7200}"));
        var response = http.send(request.build(), HttpResponse.BodyHandlers.ofInputStream());
        if (response.statusCode() / 100 != 2) {
            response.body().close();
            if (response.statusCode() == 404) throw DirectMaterialData.missing();
            throw SupabaseClient.unavailable();
        }
        return response;
    }

    String sign(String auth, String path, boolean upload) {
        String action = upload ? "upload/sign/" : "sign/";
        try (var body = send(auth, action + BUCKET + path, true).body()) {
            byte[] bytes = body.readNBytes(16385);
            if (bytes.length > 16384) throw SupabaseClient.unavailable();
            JsonNode result = json.readTree(bytes);
            if (result == null || !result.isObject()) throw SupabaseClient.unavailable();
            String url = result.path("signedURL").asText(result.path("signedUrl").asText(result.path("url").asText("")));
            if (url.startsWith("/object/")) url = "/storage/v1" + url;
            URI signed = origin.resolve(url);
            if (!origin.getScheme().equals(signed.getScheme()) || !origin.getRawAuthority().equals(signed.getRawAuthority())
                    || !(STORAGE + action + BUCKET + path).equals(signed.getRawPath())
                    || signed.getRawQuery() == null || signed.getRawFragment() != null)
                throw SupabaseClient.unavailable();
            return signed.toString();
        } catch (IOException | IllegalArgumentException e) {
            throw SupabaseClient.unavailable();
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw SupabaseClient.unavailable();
        }
    }

    // The legacy figure helper remains source-compatible while callers migrate to fileSha256.
    record Artifact(byte[] file, String wordHash) {}
    private static final int MAX_IN_MEMORY = 4 * 1024 * 1024;
    private static final long MAX_ARCHIVE = 100_000_000;
    private static final long MAX_EXPANDED = 350_000_000;

    record StagedFile(Path path, long size, byte[] digest, String wordHash) implements AutoCloseable {
        void copyTo(OutputStream destination) throws IOException {
            try (var input = Files.newInputStream(path)) {
                input.transferTo(destination);
            }
        }
        @Override public void close() { delete(path); }
    }

    Artifact artifact(String auth, String path, String name, boolean export) {
        try (var staged = stage(auth, path, name, export)) {
            if (staged.size() > MAX_IN_MEMORY)
                throw new org.springframework.web.server.ResponseStatusException(
                        org.springframework.http.HttpStatus.PAYLOAD_TOO_LARGE, "图表已超过内存读取上限");
            return new Artifact(Files.readAllBytes(staged.path()), staged.wordHash());
        } catch (IOException e) {
            throw SupabaseClient.unavailable();
        }
    }

    String fileSha256(String auth, String path, String name) {
        try (var staged = stage(auth, path, name, false)) {
            return java.util.HexFormat.of().formatHex(staged.digest());
        }
    }

    StagedFile stage(String auth, String path, String name, boolean export) {
        if (!name.matches(FILE)) throw DirectMaterialData.missing();
        Path selected = null;
        boolean handedOff = false;
        try {
            Path archive = Files.createTempFile(tempRoot, "stardust-material-", ".zip");
            StagedFile staged;
            try {
                try (var input = send(auth, BUCKET + path, false).body();
                     var out = Files.newOutputStream(archive)) {
                    copyBounded(input, out, MAX_ARCHIVE);
                }
                try (var zip = new ZipFile(archive.toFile())) {
                    validateBundle(zip);
                    var entry = zip.getEntry(name);
                    if (entry == null) throw DirectMaterialData.missing();
                    selected = Files.createTempFile(tempRoot, "stardust-material-", ".part");
                    byte[] digest;
                    try (var out = Files.newOutputStream(selected)) {
                        digest = extract(zip, entry, out);
                    }
                    String wordHash = "";
                    var word = zip.getEntry("proposal.docx");
                    if (export && word != null) {
                        byte[] wordDigest = name.equals("proposal.docx") ? digest
                                : extract(zip, word, OutputStream.nullOutputStream());
                        wordHash = java.util.HexFormat.of().formatHex(wordDigest);
                    }
                    staged = new StagedFile(selected, entry.getSize(), digest, wordHash);
                }
            } finally {
                delete(archive);
            }
            handedOff = true;
            return staged;
        } catch (IOException e) {
            throw SupabaseClient.unavailable();
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw SupabaseClient.unavailable();
        } finally {
            if (!handedOff && selected != null) delete(selected);
        }
    }

    private static void delete(Path path) {
        try { Files.deleteIfExists(path); }
        catch (IOException e) { throw SupabaseClient.unavailable(); }
    }

    private static void validateBundle(ZipFile zip) {
        if (zip.size() > 170) throw SupabaseClient.unavailable();
        long size = 0;
        var names = new HashSet<String>();
        for (var it = zip.entries(); it.hasMoreElements();) {
            var entry = it.nextElement();
            if (entry.getSize() < 0 || entry.getSize() > MAX_EXPANDED ||
                    (size += entry.getSize()) > MAX_EXPANDED || !names.add(entry.getName())
                    || !entry.getName().matches("[a-zA-Z0-9_-]+\\.(png|pdf|docx|json|html|svg)"))
                throw SupabaseClient.unavailable();
        }
    }

    private static byte[] extract(ZipFile zip, java.util.zip.ZipEntry entry, OutputStream output) throws IOException {
        var digest = DirectMaterialJobs.sha256();
        var crc = new java.util.zip.CRC32();
        try (var checked = new java.util.zip.CheckedInputStream(zip.getInputStream(entry), crc);
             var input = new java.security.DigestInputStream(checked, digest)) {
            if (copyBounded(input, output, entry.getSize()) != entry.getSize() || crc.getValue() != entry.getCrc())
                throw SupabaseClient.unavailable();
        }
        return digest.digest();
    }

    private static long copyBounded(InputStream input, OutputStream output, long max) throws IOException {
        byte[] buffer = new byte[32 * 1024];
        long bytes = 0;
        for (int n; (n = input.read(buffer)) != -1;) {
            bytes += n;
            if (bytes > max) throw SupabaseClient.unavailable();
            output.write(buffer, 0, n);
        }
        return bytes;
    }
}
