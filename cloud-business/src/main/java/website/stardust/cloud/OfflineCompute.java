package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.io.EOFException;
import java.io.IOException;
import java.io.InputStream;
import java.io.DataOutputStream;
import java.nio.channels.Channels;
import java.net.StandardProtocolFamily;
import java.net.UnixDomainSocketAddress;
import java.nio.ByteBuffer;
import java.nio.channels.SocketChannel;
import java.nio.file.Path;
import java.time.Duration;
import java.util.Set;
import java.util.concurrent.ScheduledThreadPoolExecutor;
import java.util.concurrent.TimeUnit;

/** Only deterministic operations on a snapshot which Spring has already authorized. */
final class OfflineCompute {
    private static final int LIMIT = 16 * 1024 * 1024;
    private static final Set<String> ALLOWED = Set.of(
        "document-extract", "document-index", "figure-specs", "project-render-diagram",
        "project-recommend-outline", "project-preview-fact-update",
        "project-check-fact-update", "project-check-amendment");
    private static final ScheduledThreadPoolExecutor TIMER = new ScheduledThreadPoolExecutor(1, r -> {
        var thread = new Thread(r, "offline-compute-deadline");
        thread.setDaemon(true);
        return thread;
    });
    static { TIMER.setRemoveOnCancelPolicy(true); }

    private final UnixDomainSocketAddress endpoint;
    private final ObjectMapper json;

    OfflineCompute(Path socket, ObjectMapper json) {
        endpoint = UnixDomainSocketAddress.of(socket);
        this.json = json;
    }

    static boolean supports(String op, JsonNode body) {
        return ALLOWED.contains(op) && body != null && body.isObject()
            && (!op.equals("document-index") || !body.path("allow_private_embeddings").asBoolean());
    }

    record Result(int status, JsonNode body) {}

    Result invoke(String op, JsonNode body, Duration deadline) throws IOException {
        if (!supports(op, body)) throw new IllegalArgumentException("Unsupported offline operation");
        return exchange(op, body, null, deadline);
    }

    Result extract(String name, String kind, InputStream source, Duration deadline) throws IOException {
        if (source == null) throw new IllegalArgumentException("Missing source");
        // No path, owner, credential, or storage URL enters the worker.
        var body = json.createObjectNode().put("original_name", name).put("kind", kind);
        return exchange("document-stream", body, source, deadline);
    }

    private static void sendFile(SocketChannel channel, InputStream source) throws IOException {
        var out = new DataOutputStream(Channels.newOutputStream(channel));
        byte[] chunk = new byte[65536];
        int total = 0;
        for (int n; (n = source.read(chunk)) != -1;) {
            if (n == 0) continue;
            if (n > DirectStorageClient.MAX_BYTES - total) throw new IOException("Over document limit");
            total += n;
            out.writeInt(n);
            out.write(chunk, 0, n);
        }
        // Only an explicit end marker is accepted. A broken connection cannot commit partial text.
        out.writeInt(0);
    }

    private Result exchange(String op, JsonNode body, InputStream source, Duration deadline) throws IOException {
        byte[] encoded = json.writeValueAsBytes(json.createObjectNode().put("op", op).set("body", body));
        if (encoded.length > LIMIT) throw new IOException("Over local limit");
        try (var connection = SocketChannel.open(StandardProtocolFamily.UNIX)) {
            var timeout = TIMER.schedule(() -> {
                try { connection.close(); } catch (IOException ignored) {}
                if (source != null) {
                    var abort = new Thread(() -> {
                        try { source.close(); } catch (IOException ignored) {}
                    }, "offline-document-abort");
                    abort.setDaemon(true);
                    abort.start();
                }
            }, deadline.toMillis(), TimeUnit.MILLISECONDS);
            try {
                connection.connect(endpoint);
                var prefix = ByteBuffer.allocate(4).putInt(encoded.length).flip();
                while (prefix.hasRemaining()) connection.write(prefix);
                var data = ByteBuffer.wrap(encoded);
                while (data.hasRemaining()) connection.write(data);
                if (source != null) sendFile(connection, source);
                var header = read(connection, 8);
                int status = header.getInt();
                int length = header.getInt();
                if (length <= 0 || length > LIMIT) throw new IOException("Invalid local reply size");
                JsonNode response = json.readTree(read(connection, length).array());
                if (status == 200 && (response == null || !response.isContainerNode()))
                    throw new IOException("Missing local result");
                return new Result(status, response);
            } finally {
                timeout.cancel(false);
            }
        }
    }

    private static ByteBuffer read(SocketChannel channel, int length) throws IOException {
        var buffer = ByteBuffer.allocate(length);
        while (buffer.hasRemaining()) {
            if (channel.read(buffer) == -1) throw new EOFException();
        }
        return buffer.flip();
    }
}
