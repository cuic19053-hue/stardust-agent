package website.stardust.cloud;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.condition.EnabledIfSystemProperty;
import org.junit.jupiter.api.io.TempDir;

class DirectMaterialSourcesTest {
    private static final ObjectMapper JSON = new ObjectMapper();

    private static JsonNode fixtures() throws IOException {
        try (var in = DirectMaterialSourcesTest.class.getResourceAsStream("material-sources.json")) {
            return JSON.readTree(in);
        }
    }

    private static ObjectNode evaluate(JsonNode project) {
        ObjectNode result = JSON.createObjectNode();
        result.set("requirements", DirectMaterialSources.requirements(project));
        result.set("facts", DirectMaterialSources.facts(project));
        result.set("planned", DirectMaterialSources.planned(project));
        ObjectNode sources = DirectMaterialSources.sources(project);
        result.set("sources", sources);
        result.put("snapshot", DirectMaterialSources.digest(sources));
        return result;
    }

    @Test
    void reproducesPythonMaterialSnapshotsWithoutPython() throws IOException {
        for (JsonNode fixture : fixtures().required("projects")) {
            JsonNode project = fixture.required("input");
            JsonNode original = project.deepCopy();
            assertThat(evaluate(project)).as(fixture.required("name").asText()).isEqualTo(fixture.required("expected"));
            assertThat(project).isEqualTo(original);
        }
    }

    private static ArrayNode floatSample() {
        ArrayNode numbers = JSON.createArrayNode();
        long bits = 13;
        for (int i = 0; i < 4096; i++) {
            bits = bits * 6364136223846793005L + 1442695040888963407L;
            double value = Double.longBitsToDouble(bits);
            if (Double.isFinite(value)) numbers.add(value);
        }
        return numbers;
    }

    @Test
    void reproducesPythonJsonEncodingAndBinary64RoundTrips() throws IOException {
        JsonNode fixtures = fixtures();
        for (JsonNode fixture : fixtures.required("digests")) {
            JsonNode value = fixture.required("value");
            assertThat(DirectMaterialSources.digest(value)).as("digest(%s)", value).isEqualTo(fixture.get("hash").asText());
        }
        assertThat(DirectMaterialSources.digest(floatSample())).isEqualTo(fixtures.required("floatSampleHash").asText());
        assertThatThrownBy(() -> DirectMaterialSources.digest(JSON.getNodeFactory().textNode("\ud800")))
                .isInstanceOf(IllegalArgumentException.class);
    }

    @Test
    void changingOnlyPreviewUrlAndPendingRulesPreservesSources() throws IOException {
        ObjectNode project = fixtures().at("/projects/1/input").deepCopy();
        ObjectNode before = DirectMaterialSources.sources(project);
        ((ObjectNode) project.at("/diagrams/0")).put("preview_url", "/new/preview");
        ((ArrayNode) project.at("/state/_material_requirements")).add("invalid historical rule");
        assertThat(DirectMaterialSources.sources(project)).isEqualTo(before);
        ((ObjectNode) project.at("/sections")).put("𐀀", "新正文");
        ObjectNode after = DirectMaterialSources.sources(project);
        assertThat(after.remove("section:𐀀")).isNotEqualTo(before.remove("section:𐀀"));
        assertThat(after).isEqualTo(before);
    }

    // Optional live oracle: mvn test -Dtest=DirectMaterialSourcesTest -DmaterialSources.python=/path/to/python
    // Maven's normal tests consume the checked-in oracle even on Java-only hosts.
    @Test
    @EnabledIfSystemProperty(named = "materialSources.python", matches = ".+")
    void comparesJavaResultsDirectlyWithTheOriginalModule(@TempDir Path temp) throws Exception {
        JsonNode fixtures = fixtures();
        ObjectNode input = JSON.createObjectNode();
        ArrayNode projects = input.putArray("projects");
        ArrayNode values = input.putArray("values");
        fixtures.required("projects").forEach(row -> projects.add(row.get("input")));
        fixtures.required("digests").forEach(row -> values.add(row.get("value")));
        values.add(floatSample());
        Path data = temp.resolve("inputs.json");
        JSON.writeValue(data.toFile(), input);
        Path answer = temp.resolve("python.json");
        String oracle = """
                import json, sys
                from proposal import materials
                with open(sys.argv[1], encoding="utf-8") as f:
                    inputs = json.load(f)
                def evaluate(project):
                    facts, planned = materials.context_values(project)
                    sources = materials.sources(project)
                    return dict(requirements=materials.requirements(project), facts=facts, planned=planned,
                                sources=sources, snapshot=materials.digest(sources))
                print(json.dumps(dict(projects=[evaluate(p) for p in inputs["projects"]],
                                      digests=[materials.digest(v) for v in inputs["values"]])))
                """;
        ProcessBuilder command = new ProcessBuilder(System.getProperty("materialSources.python"), "-c", oracle, data.toString());
        command.environment().put("PYTHONPATH", Path.of("../server").toAbsolutePath().normalize().toString());
        Path errors = temp.resolve("python-errors");
        Process reference = command.redirectOutput(answer.toFile()).redirectError(errors.toFile()).start();
        try {
            assertThat(reference.waitFor(30, TimeUnit.SECONDS)).as("Python fixture generation").isTrue();
            assertThat(reference.exitValue()).as(Files.readString(errors, StandardCharsets.UTF_8)).isZero();
        } finally {
            reference.destroyForcibly();
        }
        JsonNode expected = JSON.readTree(answer.toFile());
        for (int i = 0; i < projects.size(); i++)
            assertThat(evaluate(projects.get(i))).isEqualTo(expected.required("projects").required(i));
        for (int i = 0; i < values.size(); i++)
            assertThat(DirectMaterialSources.digest(values.get(i))).isEqualTo(expected.required("digests").required(i).asText());
    }
}
