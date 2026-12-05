package website.stardust.cloud;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;
import static website.stardust.cloud.DirectMaterialData.JSON;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.sun.net.httpserver.HttpServer;
import java.io.ByteArrayOutputStream;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.util.Map;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.zip.ZipEntry;
import java.util.zip.ZipOutputStream;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.web.server.ResponseStatusException;

class DirectMaterialStorageTest {
    private static final String PID = "a".repeat(32), JOB = "b".repeat(32);
    private static final String PATH = "owner/" + PID + "/_material/" + JOB + ".zip";
    private final ObjectMapper json = new ObjectMapper();
    private HttpServer server;
    private DirectMaterialStorage storage;
    @org.junit.jupiter.api.io.TempDir java.nio.file.Path tempRoot;
    private String address;
    private String signedUrl;
    private byte[] archive;
    private final AtomicInteger calls = new AtomicInteger();

    @BeforeEach void start() throws Exception {
        server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        address = "http://127.0.0.1:" + server.getAddress().getPort();
        server.createContext("/", exchange -> {
            calls.incrementAndGet();
            byte[] body;
            int status = 200;
            if (!"Bearer jwt".equals(exchange.getRequestHeaders().getFirst("Authorization"))
                    || !"anon".equals(exchange.getRequestHeaders().getFirst("apikey"))) {
                body = new byte[0]; status = 403;
            } else if ("POST".equals(exchange.getRequestMethod())) {
                body = json.writeValueAsBytes(Map.of("signedUrl", signedUrl));
            } else body = archive;
            exchange.sendResponseHeaders(status, body.length);
            try (var out = exchange.getResponseBody()) { out.write(body); }
        });
        server.start();
        var db = mock(SupabaseClient.class);
        when(db.publicKey()).thenReturn("anon");
        storage = new DirectMaterialStorage(address, json, db, tempRoot);
    }

    @AfterEach void stop() { server.stop(0); }

    @Test void signedUrlsMustMatchTheScopedStorageCommand() {
        String object = "/object/upload/sign/stardust-project-files/" + PATH;
        signedUrl = object + "?token=ticket";
        assertEquals(address + "/storage/v1" + signedUrl, storage.sign("Bearer jwt", PATH, true));
        for (String bad : new String[]{"https://elsewhere.invalid/storage/v1" + signedUrl,
                object.replace(PID, JOB) + "?token=x", object + "#token=ticket"}) {
            signedUrl = bad;
            assertThrows(ResponseStatusException.class, () -> storage.sign("Bearer jwt", PATH, true));
        }
    }

    private static byte[] zip(Map<String,String> files) throws Exception {
        var buf = new ByteArrayOutputStream();
        try (var zip = new ZipOutputStream(buf)) {
            for (var file : files.entrySet()) {
                zip.putNextEntry(new ZipEntry(file.getKey()));
                zip.write(file.getValue().getBytes(StandardCharsets.UTF_8));
                zip.closeEntry();
            }
        }
        return buf.toByteArray();
    }

    @Test void onlyFlatWorkerBundlesAndListedFilenamesCanBeDownloaded() throws Exception {
        archive = zip(Map.of("proposal.docx","word", "page-001.png","page"));
        var selected = storage.artifact("Bearer jwt",PATH,"page-001.png",true);
        assertArrayEquals("page".getBytes(StandardCharsets.UTF_8),selected.file());
        assertEquals(DirectMaterialJobs.hex("word".getBytes(StandardCharsets.UTF_8)),selected.wordHash());
        assertThrows(ResponseStatusException.class, () -> storage.artifact("Bearer jwt",PATH,"../../file",true));
        assertEquals(1,calls.get());
        archive = zip(Map.of("proposal.docx","word", "../outside.png","blocked"));
        assertThrows(ResponseStatusException.class, () -> storage.artifact("Bearer jwt",PATH,"proposal.docx",true));
    }

    @Test void largeExpandedFilesStayOnDiskForOverlappingDownloads() throws Exception {
        var compressed = new ByteArrayOutputStream();
        int length = 32 * 1024 * 1024;
        try (var zip = new ZipOutputStream(compressed)) {
            zip.putNextEntry(new ZipEntry("proposal.docx"));
            byte[] block = new byte[32 * 1024];
            for (int offset = 0; offset < length; offset += block.length) zip.write(block);
            zip.closeEntry();
        }
        archive = compressed.toByteArray();
        var workers = java.util.concurrent.Executors.newFixedThreadPool(3);
        var ready = new java.util.concurrent.CountDownLatch(3);
        java.util.concurrent.Callable<String> transfer = () -> {
            try (var file = storage.stage("Bearer jwt",PATH,"proposal.docx",true)) {
                assertEquals(length, java.nio.file.Files.size(file.path()));
                ready.countDown();
                assertTrue(ready.await(15, java.util.concurrent.TimeUnit.SECONDS));
                file.copyTo(java.io.OutputStream.nullOutputStream());
                return file.wordHash();
            }
        };
        try {
            var results = workers.invokeAll(java.util.List.of(transfer,transfer,transfer));
            String hash = results.get(0).get();
            for (var result : results) assertEquals(hash, result.get());
        } finally {
            workers.shutdownNow();
        }
        assertEquals(413, assertThrows(ResponseStatusException.class,
                () -> storage.artifact("Bearer jwt",PATH,"proposal.docx",true)).getStatusCode().value());
        try (var paths = java.nio.file.Files.list(tempRoot)) { assertEquals(0, paths.count()); }
    }

    @Test void invalidArchiveIsRemovedEvenWhenExtractionFails() throws Exception {
        archive = new byte[]{1,2,3};
        assertThrows(ResponseStatusException.class, () -> storage.stage("Bearer jwt",PATH,"figure.png",false));
        try (var paths = java.nio.file.Files.list(tempRoot)) { assertEquals(0, paths.count()); }
    }

    @Test void documentStoragePathMustBelongToTheExactRecordAndProject() {
        var doc = JSON.objectNode().put("id",JOB).put("storage_path","owner/" + PID + "/" + JOB + ".png");
        assertEquals(doc.get("storage_path").textValue(), DirectMaterialStorage.documentPath("owner", PID, doc));
        for (String bad : new String[]{"other/"+PID+"/"+JOB+".png", "owner/"+JOB+"/"+JOB+".png",
                "owner/"+PID+"/"+JOB+"/../image.png", "owner/"+PID+"/"+PID+".png"}) {
            doc.put("storage_path",bad);
            assertThrows(ResponseStatusException.class, () -> DirectMaterialStorage.documentPath("owner",PID,doc));
        }
    }
}
