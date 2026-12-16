package website.stardust.cloud;

import com.fasterxml.jackson.databind.ObjectMapper;
import java.io.*;
import java.net.*;
import java.nio.channels.*;
import java.nio.file.Path;
import java.time.Duration;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import static org.assertj.core.api.Assertions.*;

class OfflineComputeTest {
    private final ObjectMapper json = new ObjectMapper();
    @TempDir Path tmp;

    @Test void onlyPureCalculations() {
        var body = json.createObjectNode();
        assertThat(OfflineCompute.supports("document-extract", body)).isTrue();
        assertThat(OfflineCompute.supports("document-index", body)).isTrue();
        assertThat(OfflineCompute.supports("document-index", body.put("allow_private_embeddings", true))).isFalse();
        for (var op : new String[]{"project-check-intake", "ops-message-append", "project-image", "document-official-preview",
                "chapter-model-params", "document-extract-stored", "billing-redeem", "review-tick"})
            assertThat(OfflineCompute.supports(op, body)).isFalse();
    }

    @Test void localFrameAndFragmentedResponse() throws Exception {
        var path = tmp.resolve("engine.sock");
        try (var server = ServerSocketChannel.open(StandardProtocolFamily.UNIX)) {
            server.bind(UnixDomainSocketAddress.of(path));
            var received = CompletableFuture.supplyAsync(() -> {
                try (var client = server.accept()) {
                    var input = new DataInputStream(Channels.newInputStream(client));
                    var req = json.readTree(input.readNBytes(input.readInt()));
                    var out = new DataOutputStream(Channels.newOutputStream(client));
                    out.writeInt(200);
                    out.writeInt(2);
                    out.writeByte('[');
                    out.writeByte(']');
                    return req;
                } catch (IOException e) { throw new UncheckedIOException(e); }
            });
            var value = new OfflineCompute(path, json).invoke("figure-specs",
                    json.readTree("{\"items\":[]}"),
                    Duration.ofSeconds(3));
            assertThat(value.status()).isEqualTo(200);
            assertThat(value.body().isArray()).isTrue();
            assertThat(received.get(3, TimeUnit.SECONDS)).isEqualTo(
                json.readTree("{\"op\":\"figure-specs\",\"body\":{\"items\":[]}}"));
        }
    }

    @Test void stalledSocketTimesOut() throws Exception {
        var path = tmp.resolve("stall.sock");
        try (var server = ServerSocketChannel.open(StandardProtocolFamily.UNIX)) {
            server.bind(UnixDomainSocketAddress.of(path));
            var local = new OfflineCompute(path, json);
            assertThatThrownBy(() -> local.invoke("document-extract", json.createObjectNode(),
                    Duration.ofMillis(100))).isInstanceOf(IOException.class);
        }
    }

    @Test void streamHasBoundedChunksAndExplicitEnd() throws Exception {
        var path = tmp.resolve("stream.sock");
        byte[] payload = new byte[1024 * 1024 + 31];
        new java.util.Random(42).nextBytes(payload);
        try (var server = ServerSocketChannel.open(StandardProtocolFamily.UNIX)) {
            server.bind(UnixDomainSocketAddress.of(path));
            var received = CompletableFuture.supplyAsync(() -> {
                try (var client = server.accept()) {
                    var input = new DataInputStream(Channels.newInputStream(client));
                    var req = json.readTree(input.readNBytes(input.readInt()));
                    assertThat(req).isEqualTo(json.readTree("""
                      {"op":"document-stream","body":{"original_name":"资料.md","kind":"source"}}
                      """));
                    var data = new ByteArrayOutputStream();
                    for (int n; (n = input.readInt()) != 0;) {
                        assertThat(n).isBetween(1, 65536);
                        data.write(input.readNBytes(n));
                    }
                    var out = new DataOutputStream(Channels.newOutputStream(client));
                    out.writeInt(200);
                    out.writeInt(2);
                    out.writeBytes("{}");
                    return data.toByteArray();
                } catch (IOException e) { throw new UncheckedIOException(e); }
            });
            var r = new OfflineCompute(path, json).extract("资料.md", "source",
                    new ByteArrayInputStream(payload), Duration.ofSeconds(5));
            assertThat(r.status()).isEqualTo(200);
            assertThat(received.get(4,TimeUnit.SECONDS)).isEqualTo(payload);
        }
    }

    @Test void unavailableLocalParserNeverContactsRemoteEngine() throws Exception {
        var requests = new java.util.concurrent.atomic.AtomicInteger();
        var server = com.sun.net.httpserver.HttpServer.create(new InetSocketAddress("127.0.0.1",0),0);
        server.createContext("/", req -> {
            requests.incrementAndGet();
            req.sendResponseHeaders(503, -1);
            req.close();
        });
        server.start();
        try {
            var engine = new DirectEngine("http://127.0.0.1:" + server.getAddress().getPort(), "fixture", json, "");
            org.springframework.test.util.ReflectionTestUtils.setField(engine, "offline",
                    new OfflineCompute(tmp.resolve("missing.sock"), json));
            assertThatThrownBy(() -> engine.compute("Bearer demo","document-extract",json.createObjectNode()))
                    .isInstanceOf(org.springframework.web.server.ResponseStatusException.class);
            assertThatThrownBy(() -> engine.extractLocal("demo.txt","source",InputStream.nullInputStream()))
                    .isInstanceOf(org.springframework.web.server.ResponseStatusException.class);
            assertThat(requests.get()).isZero();
        } finally { server.stop(0); }
    }
}
