package website.stardust.cloud;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.ArgumentMatchers.*;
import static org.mockito.Mockito.*;
import static website.stardust.cloud.DirectProjectStore.*;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.sun.net.httpserver.HttpServer;
import java.net.InetSocketAddress;
import java.util.Base64;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import org.junit.jupiter.api.*;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.http.HttpStatus;
import org.springframework.mock.web.MockHttpServletRequest;
import org.springframework.web.context.request.*;
import org.springframework.web.server.ResponseStatusException;

class DirectEditingImagesTest {
    private final ObjectMapper json=new ObjectMapper();
    private static final String OWNER="10000000-0000-4000-8000-000000000001";
    private static final String ID="1".repeat(32), AUTH="Bearer browser";
    private static final String PREFIX="/storage/v1/object/stardust-project-files/";
    private static final byte[] JPEG=Base64.getDecoder().decode("/9j/4AAQSkZJRgAB");
    private final Map<String,byte[]> blobs=new ConcurrentHashMap<>();
    private final SupabaseClient db=mock(SupabaseClient.class);
    private final DirectProjectStore store=spy(new DirectProjectStore(mock(CloudProjects.class),db,
            new org.springframework.mock.env.MockEnvironment()));
    private static final String DID="a".repeat(32);
    private static final String PREVIEW="storage://"+OWNER+"/"+ID+"/_generated/diagram-"+DID+".jpg";
    private final ObjectNode staged=obj().put("id",DID).put("status","staged").put("mime","image/jpeg").put("preview",PREVIEW);
    private final DirectEngine engine=mock(DirectEngine.class);
    private final ObjectNode project=obj().put("id",ID).put("owner_id",OWNER).put("material_revision",2);
    private DirectEditingDiagrams figures;
    private HttpServer http;

    @BeforeEach
    void setup() throws Exception {
        var request=new MockHttpServletRequest();
        request.setAttribute("stardust.verified.user",OWNER);
        RequestContextHolder.setRequestAttributes(new ServletRequestAttributes(request));
        project.putArray("diagrams");
        project.putObject("state");
        http=HttpServer.create(new InetSocketAddress("127.0.0.1",0),0);
        var storageStore=new DirectProjectStore(mock(CloudProjects.class),db,new org.springframework.mock.env.MockEnvironment());
        when(db.publicKey()).thenReturn("public");
        http.createContext("/storage/v1/object/",exchange -> {
            byte[] body=exchange.getRequestBody().readAllBytes(), reply="{}".getBytes();
            String path=exchange.getRequestURI().getPath();
            assertEquals(AUTH,exchange.getRequestHeaders().getFirst("Authorization"));
            assertEquals("public",exchange.getRequestHeaders().getFirst("apikey"));
            switch(exchange.getRequestMethod()) {
                case "POST" -> {
                    assertTrue(path.startsWith(PREFIX+OWNER+"/"+ID+"/_generated/diagram-"));
                    assertTrue(path.endsWith(".jpg"));
                    assertEquals("image/jpeg",exchange.getRequestHeaders().getFirst("Content-Type"));
                    blobs.put(path,body);
                }
                case "DELETE" -> {
                    for (JsonNode key : json.readTree(body).required("prefixes")) blobs.remove(PREFIX+key.asText());
                }
                case "GET" -> reply=blobs.get(path);
                default -> throw new AssertionError();
            }
            exchange.sendResponseHeaders(200,reply.length);
            exchange.getResponseBody().write(reply);
            exchange.close();
        });
        http.start();
        var files=new DirectProjectFiles(storageStore,json,engine,"http://127.0.0.1:"+http.getAddress().getPort(),"unused");
        figures=new DirectEditingDiagrams(store,files,engine,"fixture");
        doAnswer(inv -> project.deepCopy()).when(store).find(AUTH,ID);
    }

    @AfterEach
    void cleanup() {
        http.stop(0);
        RequestContextHolder.resetRequestAttributes();
    }

    private ObjectNode fixture(String mime) {
        ObjectNode body=obj().put("prompt","绘制实验室示意图");
        body.putObject("llm_config").put("provider","openai_compatible").put("api_key","fixture-only");
        when(db.rpc(eq("browser"),eq("direct_project_image"),any())).thenAnswer(inv -> {
            JsonNode request=inv.getArgument(2);
            return switch (request.path("p_action").asText()) {
                case "claim" -> obj().put("id",DID).put("status","invoke");
                case "stage" -> {
                    project.put("material_revision",3);
                    yield staged;
                }
                case "uncertain" -> obj().put("status","uncertain");
                case "ready" -> staged.deepCopy().put("status","ready");
                case "apply" -> {
                    project.set("diagrams",request.at("/p_args/fields/diagrams").deepCopy());
                    yield obj().put("status","applied").set("diagram",project.at("/diagrams/0"));
                }
                default -> throw new AssertionError(request.path("p_action").asText());
            };
        });
        ObjectNode input=obj().put("project_id",ID).set("request",body);
        when(engine.compute(AUTH,"project-image",input)).thenReturn(obj().put("mime",mime)
                .put("content_base64",Base64.getEncoder().encodeToString(JPEG)));
        return body;
    }

    @Test
    void generatedJpegHasPrivateUniqueKeyAndOwnedPreview() {
        ObjectNode body=fixture("image/jpeg");
        JsonNode saved=figures.generate(AUTH,ID,body).get("diagram");
        assertEquals(1,blobs.size());
        assertEquals("generated_image",saved.path("kind").textValue());
        assertFalse(saved.toString().contains("fixture-only"));
        var preview=figures.preview(AUTH,ID,saved.path("id").textValue());
        assertEquals("image/jpeg",preview.getHeaders().getContentType().toString());
        assertArrayEquals(JPEG,preview.getBody());
    }

    @Test
    void replayOfAppliedIntentDoesNotRepeatInferenceOrUpload() {
        var previous=obj().put("id",DID).put("preview",PREVIEW).put("kind","generated_image");
        when(db.rpc(eq("browser"),eq("direct_project_image"),any())).thenReturn(obj().put("status","applied").set("diagram",previous));
        ObjectNode body=obj().put("prompt","绘制实验室示意图").put("idempotency_key","previous").put("expected_revision",0);
        assertEquals(DID,figures.generate(AUTH,ID,body).at("/diagram/id").textValue());
        verifyNoInteractions(engine);
        assertTrue(blobs.isEmpty());
    }

    @Test
    void unavailableRendererSavesEditableNodesWithWarningAndNoPreview() {
        when(engine.compute(eq(AUTH),eq("project-render-diagram"),any())).thenThrow(SupabaseClient.unavailable());
        doAnswer(inv -> project.setAll((ObjectNode)inv.getArgument(2))).when(store).save(eq(AUTH),any(),any());
        ObjectNode body=obj().put("title","手绘流程图").put("diagram_id","plan");
        body.putArray("nodes").add("第一步").add("第二步");
        var result=figures.save(AUTH,ID,body);
        assertEquals(body.get("nodes"),project.at("/diagrams/0/nodes"));
        assertEquals("",result.at("/diagram/preview").textValue());
        assertFalse(result.path("warning").asText().isEmpty());
        assertTrue(blobs.isEmpty());
    }

    @ParameterizedTest @ValueSource(strings={"image/png","text/html"})
    void mismatchedBytesAreRejectedBeforeUpload(String mime) {
        ObjectNode body=fixture(mime);
        assertEquals(HttpStatus.SERVICE_UNAVAILABLE,
                assertThrows(ResponseStatusException.class,()->figures.generate(AUTH,ID,body)).getStatusCode());
        assertTrue(blobs.isEmpty());
        verify(store,never()).save(any(),any(),any());
    }
}
