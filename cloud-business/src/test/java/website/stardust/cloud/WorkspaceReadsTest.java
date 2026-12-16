package website.stardust.cloud;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.io.*;
import java.net.*;
import java.nio.channels.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.time.Duration;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.*;
import org.junit.jupiter.api.io.TempDir;
import org.springframework.http.HttpStatus;
import org.springframework.web.server.ResponseStatusException;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.ArgumentMatchers.*;
import static org.mockito.Mockito.*;

class WorkspaceReadsTest {
    static final String USER="a0000000-0000-4000-8000-000000000001", PID="a".repeat(32);
    static final byte[] ROWS=("[{\"id\":\""+PID+"\",\"owner_id\":\""+USER+"\",\"title\":\"标题\"}]").getBytes(StandardCharsets.UTF_8);
    final ObjectMapper json=new ObjectMapper();
    final SupabaseClient db=mock(SupabaseClient.class);
    @TempDir Path temp;
    WorkspaceReads reader;
    ServerSocketChannel server;

    @BeforeEach void setup() throws IOException {
        var path=temp.resolve("r.sock");
        server=ServerSocketChannel.open(StandardProtocolFamily.UNIX);
        server.bind(UnixDomainSocketAddress.of(path));
        reader=new WorkspaceReads(db,json,path);
    }
    @AfterEach void stop() throws IOException {
        server.close();
        reader.close();
    }

    CompletableFuture<byte[]> run(byte[] response, boolean store) {
        return CompletableFuture.supplyAsync(()->{
            try {
                for (int i=0;i<(store?2:1);i++) {
                    try(var client=server.accept()){
                        var in=new DataInputStream(Channels.newInputStream(client));
                        int len=in.readInt(), n=in.readInt();
                        var head=json.readTree(in.readNBytes(len));
                        assertEquals(4,head.size());
                        assertEquals(USER,head.get("owner").textValue());
                        assertEquals("one",head.get("view").textValue());
                        assertEquals(PID,head.get("project").textValue());
                        assertEquals(0,head.get("size").intValue());
                        var out=new DataOutputStream(Channels.newOutputStream(client));
                        if(i==0){
                            assertEquals(-1,n);
                            out.writeInt(response.length);
                            out.write(response);
                        }else{
                            byte[] next=in.readNBytes(n);
                            out.writeInt(2);
                            out.writeBytes("ok");
                            return next;
                        }
                    }
                }
                return null;
            } catch(IOException ex){throw new UncheckedIOException(ex);}
        });
    }

    private ObjectNode proof() {
        return json.createObjectNode().put("owner",USER).put("digest",WorkspaceReads.digest(ROWS)).putNull("payload");
    }
    private void reply(ObjectNode value) {
        when(db.rpc(eq("test-token"),eq("ch_workspace_v1"),any(),eq(Duration.ofSeconds(6)))).thenReturn(value);
    }

    @Test void servesVerifiedLocalRowsOnly() throws Exception {
        var io=run(ROWS,false);
        reply(proof());
        assertEquals("标题",reader.fetch("test-token",USER,"one",PID,0).get(0).get("title").asText());
        verify(db).rpc(eq("test-token"),eq("ch_workspace_v1"),argThat(a->a.get("p_known").asText().equals(WorkspaceReads.digest(ROWS))),any());
        io.get(3,TimeUnit.SECONDS);
    }
    @Test void repairsStaleCopyFromValidatedReply() throws Exception {
        var io=run("[]".getBytes(),true);
        reply(proof().put("payload",new String(ROWS,StandardCharsets.UTF_8)));
        assertEquals(1,reader.fetch("test-token",USER,"one",PID,0).size());
        assertArrayEquals(ROWS,io.get(3,TimeUnit.SECONDS));
    }
    @Test void rejectsStaleAndWrongTenant() throws Exception {
        for (var bad : new ObjectNode[]{proof().put("owner","other"),proof().put("digest","0".repeat(64)),proof().put("payload","[]")}) {
            var io=run(ROWS,false);
            reply(bad);
            assertNull(reader.fetch("test-token",USER,"one",PID,0));
            io.get(3,TimeUnit.SECONDS);
        }
    }
    @Test void revokedAccessAlwaysWinsOverLocalCopy() throws Exception {
        var io=run(ROWS,false);
        when(db.rpc(any(),any(),any(),any())).thenThrow(new ResponseStatusException(HttpStatus.FORBIDDEN));
        assertThrows(ResponseStatusException.class,()->reader.fetch("test-token",USER,"one",PID,0));
        io.get(3,TimeUnit.SECONDS);
    }
    @Test void missingSocketReturnsToLegacyReads() throws Exception {
        server.close();
        assertNull(reader.fetch("test-token",USER,"one",PID,0));
        verifyNoInteractions(db);
    }
}
