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
}
