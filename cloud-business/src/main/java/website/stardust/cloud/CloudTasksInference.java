package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import java.util.List;
import java.util.Map;
import java.util.Locale;

/** Classify frozen material inputs for admission. The actual call still needs its own atomic hold. */
final class CloudTasksInference {
    private static final Map<String,List<String>> REQUIRED = Map.ofEntries(
        Map.entry("abstract", List.of("problem","target_user","method")),
        Map.entry("background", List.of("problem")), Map.entry("research_content", List.of("problem","method")),
        Map.entry("research_route", List.of("method")), Map.entry("method", List.of("method")),
        Map.entry("schedule", List.of("duration","constraints")), Map.entry("budget", List.of("budget")),
        Map.entry("foundation", List.of("foundation","team")), Map.entry("team", List.of("team")),
        Map.entry("references", List.of("references")), Map.entry("expected_output", List.of("expected_output")));

    private static final List<String> SECTION_KEYS = List.of("abstract", "background", "research_content",
        "research_route", "method", "schedule", "budget", "foundation", "team", "references", "expected_output");
    private static final List<List<String>> TITLE_KEYS = List.of(
        List.of("abstract","摘要","简介"), List.of("background","背景","立项依据","问题"),
        List.of("research_content","研究内容","内容与"), List.of("research_route","方法","路线","方案"),
        List.of("schedule","进度","实施计划","时间安排"), List.of("budget","预算","经费"),
        List.of("foundation","团队","前期基础","实施条件"), List.of("references","文献","参考","资料来源"),
        List.of("expected_output","预期目标","预期成果","预期产出"));

    private CloudTasksInference() {}

    static long required(String skill, JsonNode project, String kind, String target, JsonNode payload,
                         boolean evidence, boolean personalNeedsModel) {
        return switch (kind) {
            case "figure" -> "gpt".equals(payload.path("spec").path("renderer").asText()) ? 2_000_000 : 0;
            case "outline" -> 200_000;
            case "section" -> {
                boolean calls;
                if (MaterialSkills.PERSONAL.contains(skill)) calls = personalNeedsModel;
                else if (MaterialSkills.INNOVATION.equals(skill)) calls = innovationSectionCalls(project, target, evidence);
                else calls = true;
                yield calls ? 200_000 : 0;
            }
            case "plan" -> planCalls(project, payload) ? 200_000 : 0;
            default -> 0;
        };
    }

    private static boolean basic(JsonNode section) {
        String title = section.path("title").asText();
        return "project_info".equals(section.path("id").asText()) || title.contains("基本信息") || title.contains("项目概况");
    }

    private static boolean innovationSectionCalls(JsonNode project, String target, boolean evidence) {
        JsonNode section = CloudTasks.item(project.path("outline"), target);
        if (section == null || basic(section)) return false;
        JsonNode state = project.path("state");
        if (evidence) return true;
        String id = target.toLowerCase(Locale.ROOT);
        String key = SECTION_KEYS.stream().filter(id::contains).findFirst().orElse("");
        if (key.isEmpty()) {
            String title = section.path("title").asText();
            for (List<String> rule : TITLE_KEYS) {
                if (rule.subList(1, rule.size()).stream().anyMatch(title::contains)) {
                    key = rule.get(0);
                    break;
                }
            }
        }
        List<String> required = REQUIRED.getOrDefault(key, List.of("problem", "method"));
        for (String field : required) {
            JsonNode value = state.path("confirmed_facts").path(field);
            if (value.isMissingNode() && !field.equals("references")) value = state.path(field);
            if (value.isMissingNode() || value.isNull() || value.isTextual() && value.asText().isBlank()) return false;
        }
        return true;
    }

    private static boolean planCalls(JsonNode project, JsonNode payload) {
        JsonNode state = project.path("state");
        for (String field : List.of("problem","target_user","method","foundation","goal")) {
            if (state.path(field).isTextual() && !state.path(field).asText().isBlank()) return true;
        }
        for (JsonNode section : project.path("outline")) {
            String draft = project.path("sections").path(section.path("id").asText()).asText().strip();
            if (!basic(section) && !draft.isEmpty() && !draft.startsWith("待补充：")) return true;
        }
        // A confirmed chunk from a non-template document survives worker hydration.
        for (JsonNode chunk : payload.path("chunks")) {
            JsonNode doc = CloudTasks.item(payload.path("documents"), chunk.path("document_id").asText());
            if (doc != null && doc.path("confirmed").asBoolean() && "user".equals(doc.path("confirmation_origin").asText())
                && !"template".equals(doc.path("kind").asText())) return true;
        }
        return false;
    }
}
