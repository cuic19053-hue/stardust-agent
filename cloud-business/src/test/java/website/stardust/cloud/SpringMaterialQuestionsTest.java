package website.stardust.cloud;

import static org.junit.jupiter.api.Assertions.*;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.util.List;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

class SpringMaterialQuestionsTest {
    private final ObjectMapper json = new ObjectMapper();
    private final SpringMaterialQuestions qa = new SpringMaterialQuestions(null, json, "", 11434);
    private final List<SpringMaterialQuestions.Sentence> choices =
            List.of(new SpringMaterialQuestions.Sentence(2, "经费尚未到账。"));

    @Test void restoresTheOriginalSentenceAndDocumentNumber() {
        var result = qa.selection("{\"answer\":\"尚未到账\",\"coverage\":\"partial\",\"ids\":[1]}", choices);
        assertEquals("partial", result.path("coverage").asText());
        var quote = result.path("quotes").get(0);
        assertEquals(2, quote.path("source").asInt());
        assertEquals("经费尚未到账。", quote.path("text").asText());
    }

    @ParameterizedTest
    @ValueSource(strings = {"", "not JSON", "{\"answer\":\"尚未到账\",\"coverage\":\"full\",\"ids\":[1]} {}",
            "{\"answer\":\"尚未到账\",\"coverage\":\"full\",\"ids\":[1],\"text\":\"替换引文\"}",
            "{\"answer\":\"尚未到账\",\"coverage\":\"full\",\"ids\":[2]}", "{\"answer\":\"尚未到账\",\"coverage\":\"full\",\"ids\":[1,1]}",
            "{\"answer\":\"尚未到账\",\"coverage\":\"full\",\"ids\":[1.0]}", "{\"answer\":\"已到账\",\"coverage\":\"full\",\"ids\":[1]}",
            "{\"answer\":\"尚未到账\",\"coverage\":\"full\",\"ids\":[]}"})
    void rejectsMalformedOrUnknownSelections(String result) {
        assertTrue(qa.selection(result, choices).isEmpty());
    }

    @Test void insufficientEvidenceHasNoCitations() {
        var result = qa.selection("{\"answer\":\"尚未到账\",\"coverage\":\"none\",\"ids\":[]}", choices);
        assertEquals("none", result.path("coverage").asText());
        assertTrue(result.path("quotes").isArray() && result.path("quotes").isEmpty());
        assertTrue(qa.selection("{\"answer\":\"\",\"coverage\":\"none\",\"ids\":[1]}", choices).path("quotes").isEmpty());
    }

    @Test void skipsOversizedSentencesWithoutDroppingNegationsOrChangingSourceIds() {
        var sources = json.createArrayNode().add("甲".repeat(420) + "。").add("尚未获奖。\n申报已提交！");
        var actual = SpringMaterialQuestions.sentences(sources);
        assertEquals(List.of(new SpringMaterialQuestions.Sentence(2, "尚未获奖。"),
                             new SpringMaterialQuestions.Sentence(2, "申报已提交！")), actual);
    }
}
