package website.stardust.cloud;

import static website.stardust.cloud.DirectProjectStore.obj;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeSet;

/** Project revision tracking and the material state displayed by the existing workbench. */
final class DirectMaterialViews {
    private DirectMaterialViews() {}
    private static final String TRACKING = "_material_tracking";
    private record Group(String id, String... titles) {}

    // Ordering matters for a section whose title contains several keywords.
    private static final List<Group> GROUPS = List.of(
            new Group("abstract", "摘要", "简介"), new Group("background", "背景", "立项依据"),
            new Group("research_content", "研究内容", "研究目标"), new Group("research_route", "技术路线", "研究方法", "研究方案"),
            new Group("schedule", "进度", "计划"), new Group("budget", "预算", "经费"),
            new Group("foundation", "基础", "团队"), new Group("expected_output", "预期", "成果"),
            new Group("project_info", "基本信息", "项目概况"), new Group("references", "参考文献"));
    private static final Map<String, Set<String>> FACT_GROUPS = Map.of(
            "method", Set.of("abstract", "research_content", "research_route", "schedule", "budget", "expected_output"),
            "budget", Set.of("abstract", "project_info", "budget", "schedule"),
            "duration", Set.of("abstract", "project_info", "schedule", "budget"),
            "team", Set.of("project_info", "foundation", "schedule"),
            "advisor_name", Set.of("project_info", "foundation"), "leader_name", Set.of("project_info", "foundation"));

    static ObjectNode view(ObjectNode project, JsonNode documents) {
        ObjectNode state = copyObject(project.get("state"));
        String skill = MaterialSkills.registered(state);
        ObjectNode view = obj().put("schema_version", 1).put("material_type", skill).put("enabled", true)
                .put("pipeline", MaterialSkills.INNOVATION.equals(skill) ? "innovation-research-v1" : "material-v1")
                .put("snapshot", DirectMaterialSources.digest(DirectMaterialSources.sources(project)))
                .put("revision", DirectProjectStore.revision(project));
        ObjectNode facts = view.putObject("facts");
        DirectMaterialSources.facts(project).properties().forEach(field -> {
            String key = field.getKey();
            ObjectNode fact = facts.putObject(key).put("verification", "user_provided_not_externally_verified");
            JsonNode source = state.path("fact_sources").get(key);
            if (source == null) fact.put("source", "用户填写/确认"); else fact.set("source", source);
            fact.set("value", field.getValue());
            fact.set("confirmed_at", state.path("_material_fact_meta").path(key).get("confirmed_at"));
        });
        view.set("planned_items", DirectMaterialSources.planned(project));
        view.set("diagrams", project.get("diagrams"));
        view.set("requirements", DirectMaterialSources.requirements(project));
        view.set("stale", copyObject(state.path(TRACKING).get("stale")));
        ArrayNode sections = view.putArray("sections");
        project.path("sections").properties().forEach(field -> {
            ObjectNode section = sections.addObject().put("id", field.getKey())
                    .put("version", DirectMaterialSources.digest(field.getValue()));
            section.set("content", field.getValue());
        });
        ArrayNode candidates = view.putArray("candidates");
        ArrayNode sources = view.putArray("sources");
        if (documents != null) for (JsonNode doc : documents) {
            String id = doc.path("id").asText();
            boolean confirmed = doc.path("confirmed").asBoolean();
            sources.addObject().put("id", id).put("name", doc.path("original_name").asText(""))
                    .put("kind", doc.path("kind").asText()).put("confirmed", confirmed)
                    .put("low_confidence", doc.path("low_confidence_count").asInt());
            if (!confirmed && !"template".equals(doc.path("kind").asText()))
                candidates.addObject().put("source_id", id).put("notice", "材料提取信息待核对，不作为已确认事实");
        }
        return view;
    }

    static ObjectNode prepare(ObjectNode previous, ObjectNode fields) {
        ObjectNode updated = previous.deepCopy().setAll(fields);
        ObjectNode before = DirectMaterialSources.sources(previous);
        ObjectNode after = DirectMaterialSources.sources(updated);
        Set<String> changed = new TreeSet<>();
        before.fieldNames().forEachRemaining(changed::add);
        after.fieldNames().forEachRemaining(changed::add);
        changed.removeIf(key -> before.path(key).equals(after.path(key)));

        ObjectNode prevState = copyObject(previous.get("state"));
        ObjectNode state = copyObject(updated.get("state"));
        ObjectNode tracking = copyObject(prevState.get(TRACKING));
        ObjectNode stale = copyObject(tracking.get("stale"));
        JsonNode ack = state.path("_material_ack");
        if (changed.isEmpty() && DirectMaterialSources.digest(before).equals(ack.path("snapshot").asText()))
            ack.path("nodes").forEach(node -> stale.remove(node.asText()));

        Set<String> nodes = new TreeSet<>();
        updated.path("sections").properties().forEach(field -> {
            if (!field.getValue().asText("").isBlank()) nodes.add("section:" + field.getKey());
        });
        updated.path("diagrams").forEach(figure -> nodes.add("diagram:" + figure.path("id").asText()));
        stale.retain(nodes);
        for (String node : nodes) {
            if (!before.has(node) || node.startsWith("section:") &&
                    previous.path("sections").path(node.substring(8)).asText("").isEmpty()) continue;
            Set<String> reasons = new TreeSet<>();
            for (String change : changed) if (affected(updated, node, change)) reasons.add(change);
            if (!reasons.isEmpty()) {
                stale.path(node).forEach(reason -> reasons.add(reason.asText()));
                ArrayNode warnings = stale.putArray(node);
                reasons.forEach(warnings::add);
            }
        }
        tracking.put("revision", tracking.path("revision").asLong() + (changed.isEmpty() ? 0 : 1));
        tracking.set("stale", stale);
        state.set(TRACKING, tracking);
        ObjectNode oldValues = DirectMaterialSources.facts(previous).setAll(DirectMaterialSources.planned(previous));
        ObjectNode newValues = DirectMaterialSources.facts(updated).setAll(DirectMaterialSources.planned(updated));
        ObjectNode metadata = copyObject(prevState.get("_material_fact_meta"));
        newValues.properties().forEach(field -> {
            if (!field.getValue().equals(oldValues.get(field.getKey())))
                metadata.putObject(field.getKey()).put("confirmed_at", Instant.now().toString())
                        .put("status", "user_provided_not_externally_verified");
        });
        state.set("_material_fact_meta", metadata);
        return fields.deepCopy().set("state", state);
    }

    private static ObjectNode copyObject(JsonNode value) {
        return value instanceof ObjectNode object ? object.deepCopy() : obj();
    }

    private static String group(JsonNode project, String sid) {
        for (Group group : GROUPS) if (group.id.equals(sid)) return sid;
        JsonNode entry = CloudTasks.item(project.path("outline"), sid);
        String title = entry == null ? "" : entry.path("title").asText();
        for (Group group : GROUPS) for (String word : group.titles) if (title.contains(word)) return group.id;
        return "";
    }

    private static boolean affected(JsonNode project, String node, String changed) {
        if (node.equals(changed)) return false;
        if (changed.startsWith("plan:")) return node.equals("diagram:" + changed.substring(5));
        if (node.startsWith("diagram:")) return true;
        if (!MaterialSkills.INNOVATION.equals(MaterialSkills.registered(project.path("state"))))
            return !changed.startsWith("diagram:");
        String target = group(project, node.substring(8));
        if (target.isEmpty()) return true;
        if (changed.startsWith("fact:")) {
            Set<String> groups = FACT_GROUPS.get(changed.substring(5));
            return groups == null || groups.contains(target);
        }
        if (changed.startsWith("section:")) {
            return switch (group(project, changed.substring(8))) {
                case "research_route" -> FACT_GROUPS.get("method").contains(target);
                case "budget" -> FACT_GROUPS.get("budget").contains(target);
                default -> true;
            };
        }
        return !changed.startsWith("diagram:");
    }
}
