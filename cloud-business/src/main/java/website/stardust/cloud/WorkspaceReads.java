package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import jakarta.annotation.PreDestroy;
import java.io.DataInputStream;
import java.io.DataOutputStream;
import java.io.IOException;
import java.net.StandardProtocolFamily;
import java.net.UnixDomainSocketAddress;
import java.nio.channels.Channels;
import java.nio.channels.SocketChannel;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.time.Duration;
import java.util.Arrays;
import java.util.HexFormat;
import java.util.Set;
import java.util.concurrent.ScheduledThreadPoolExecutor;
import java.util.concurrent.Semaphore;
import java.util.concurrent.TimeUnit;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ResponseStatusException;

/**
 * Never serve a snapshot until the origin has checked this request's current
 * bearer, RLS scope and content digest. No token crosses the local socket.
 */
@Component
@ConditionalOnProperty(name="stardust.ch.reads",havingValue="true")
final class WorkspaceReads {
    private static final Logger LOG = LoggerFactory.getLogger(WorkspaceReads.class);
    private static final int MAX = 6 * 1024 * 1024;
    private final ObjectMapper json;
    private final SupabaseClient source;
    private final UnixDomainSocketAddress address;
    private final Semaphore slots = new Semaphore(4);
    private final ScheduledThreadPoolExecutor timer = new ScheduledThreadPoolExecutor(1, r -> {
        Thread t = new Thread(r,"workspace-read-deadline");
        t.setDaemon(true);
        return t;
    });

    @Autowired WorkspaceReads(SupabaseClient db, ObjectMapper json) {
        this(db,json,Path.of("/opt/stardust-reads/run/reads.sock"));
        try {
            if (Arrays.equals(call(json.createObjectNode().put("probe",true),null),
                    "ready".getBytes(StandardCharsets.US_ASCII))) {
                LOG.info("CH PostgreSQL read socket ready");
                return;
            }
        } catch (IOException unavailable) {
            // PostgreSQL may still be starting. Each request can use the original path.
        }
        LOG.warn("CH read socket unavailable at startup");
    }

    WorkspaceReads(SupabaseClient db, ObjectMapper json, Path socket) {
        this.json = json;
        source = db;
        address = UnixDomainSocketAddress.of(socket);
        timer.setRemoveOnCancelPolicy(true);
    }

    @PreDestroy void close() { timer.shutdownNow(); }

    private byte[] call(ObjectNode key, byte[] value) throws IOException {
        byte[] command = json.writeValueAsBytes(key);
        try (var ch = SocketChannel.open(StandardProtocolFamily.UNIX)) {
            var deadline = timer.schedule(() -> {
                try { ch.close(); } catch (IOException ignored) {}
            }, 1800, TimeUnit.MILLISECONDS);
            try {
                ch.connect(address);
                var out = new DataOutputStream(Channels.newOutputStream(ch));
                out.writeInt(command.length);
                out.writeInt(value == null ? -1 : value.length);
                out.write(command);
                if (value != null) out.write(value);
                var in = new DataInputStream(Channels.newInputStream(ch));
                int n = in.readInt();
                if (n < 0 || n > MAX) throw new IOException("Invalid workspace reply");
                byte[] bytes = new byte[n];
                in.readFully(bytes);
                return bytes;
            } finally {
                deadline.cancel(false);
            }
        }
    }

    static String digest(byte[] bytes) {
        try {
            return HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(bytes));
        } catch (NoSuchAlgorithmException impossible) {
            throw new IllegalStateException(impossible);
        }
    }

    /** Null hands the read back to the original, fully authenticated request. */
    ArrayNode fetch(String token, String owner, String view, String id, int count) {
        if (!Set.of("list","one","documents","messages").contains(view)
                || (!view.equals("list") && !id.matches("[a-f0-9]{32}")) || !slots.tryAcquire()) return null;
        try {
            var key = json.createObjectNode().put("owner",owner).put("view",view)
                    .put("project",id).put("size",count);
            byte[] local = call(key,null);
            String known = local.length == 0 ? "" : digest(local);
            var args = json.createObjectNode().put("p_view",view).put("p_project",id)
                    .put("p_size",count).put("p_known",known);
            JsonNode proof = source.rpc(token,"ch_workspace_v1",args,Duration.ofSeconds(6));
            if (proof == null || !owner.equals(proof.path("owner").textValue())) return null;
            String hash = proof.path("digest").asText("");
            if (!hash.matches("[0-9a-f]{64}")) return null;
            boolean hit = proof.path("payload").isNull();
            if (hit && !hash.equals(known)) return null;
            if (!hit && !proof.path("payload").isTextual()) return null;
            byte[] bytes = hit ? local : proof.get("payload").textValue().getBytes(StandardCharsets.UTF_8);
            if (bytes.length > MAX || (!hit && !hash.equals(digest(bytes)))) return null;
            if (!(json.readTree(bytes) instanceof ArrayNode rows)) return null;
            if (view.equals("one") && rows.size()>1) return null;
            for (JsonNode row : rows) {
                if (!row.isObject()) return null;
                if ((view.equals("one") || view.equals("list")) && !owner.equals(row.path("owner_id").textValue())) return null;
                if (view.equals("one") && !id.equals(row.path("id").textValue())) return null;
            }
            if (!hit && (rows.size()>0 || local.length>0 || view.equals("list"))) {
                try { call(key,bytes); }
                catch (IOException unavailable) { LOG.warn("CH snapshot refresh deferred"); }
            }
            return rows;
        } catch (ResponseStatusException e) {
            int status = e.getStatusCode().value();
            if (status == 401 || status == 403 || status == 429) throw e;
            return null;
        } catch (IOException unavailable) {
            return null;
        } finally {
            slots.release();
        }
    }
}
