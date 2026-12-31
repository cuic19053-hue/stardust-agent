package website.stardust.cloud;

import static website.stardust.cloud.DirectProjectStore.*;
import com.fasterxml.jackson.databind.*;
import com.fasterxml.jackson.databind.node.*;
import java.io.IOException;
import java.time.Instant;
import java.util.*;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.core.io.ClassPathResource;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.server.ResponseStatusException;

@RestController
@RequestMapping("/api/projects")
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectProjects {
    static final Map<String,Integer> METADATA = Map.of("title",160, "level",40, "discipline",100, "school",120);
    private final DirectProjectStore store;
    private final Map<String,JsonNode> skills = new HashMap<>();

    DirectProjects(DirectProjectStore store, ObjectMapper mapper) throws IOException {
        this.store = store;
        try (var stream = new ClassPathResource("workbench/index.json").getInputStream()) {
            for (JsonNode skill : mapper.readTree(stream).required("skills"))
                skills.put(skill.required("name").asText(), skill);
        }
    }

    static ObjectNode metadata(JsonNode body) {
        ObjectNode fields = obj();
        METADATA.forEach((k, max) -> {
            if (body.hasNonNull(k)) fields.put(k, text(body,k,0,max));
        });
        return fields;
    }

    private String select(ObjectNode state, String raw, String initial) {
        String id = raw.strip().replace('_','-').toLowerCase(Locale.ROOT);
        JsonNode skill = skills.get(id);
        if (skill == null) throw invalid("未找到该申报赛道。");
        String name = skill.get("display_name").asText();
        if (id.equals("outstanding-student")) {
            Set<String> variants = new HashSet<>();
            for (String clause : initial.split("[，,。;；!！?？]|或者|或是|还是|或")) {
                for (String alias : List.of("优秀团员","优秀共青团员","优秀学生","三好学生")) {
                    int i = clause.indexOf(alias);
                    if (i >= 0 && !clause.substring(Math.max(0,i-8), i).matches(".*(?:不要|不报|不申请|不想|不是|不考虑|不参加|别).{0,4}"))
                        variants.add(alias.endsWith("团员") ? "outstanding_youth_league" : "outstanding_student");
                }
            }
            if (variants.size() == 1 || !initial.matches("(?s).*(优秀团员|优秀共青团员).*") || !initial.matches("(?s).*(优秀学生|三好学生).*")) {
                String variant = variants.stream().findFirst().orElse("outstanding_student");
                state.put("skill_variant", variant);
                if (variant.equals("outstanding_youth_league")) name = "优秀团员";
            }
        }
        state.put("skill_id", id).put("skill_name", name).put("skill_category", skill.path("category").asText());
        return name;
    }

    @PostMapping
    ObjectNode create(@RequestHeader("Authorization") String auth, @RequestBody ObjectNode body) {
        ObjectNode fields = metadata(body), state = obj();
        String title = fields.path("title").asText("").strip();
        String initial = body.has("initial_request") ? text(body, "initial_request", 0, 4000).strip() : "";
        String skill = body.has("skill_id") ? text(body,"skill_id",0,100).strip() : "";
        String name = select(state, skill.isEmpty() ? MaterialSkills.INNOVATION : skill, initial);
        if (title.isEmpty()) fields.put("title", MaterialSkills.INNOVATION.equals(state.path("skill_id").asText())
                ? "我的大创项目" : "我的" + skills.get(state.get("skill_id").textValue()).get("display_name").asText() + "项目");
        else if (!title.equals("我的大创项目")) {
            state.put("project_name", title);
            state.putObject("confirmed_facts").put("project_name", title);
            state.putObject("fact_sources").put("project_name", "学生在新建项目表单中填写");
        }
        if (body.hasNonNull("has_template") && !body.path("has_template").isBoolean()) throw invalid("模板选项无效");
        String preference = !body.hasNonNull("has_template") ? "not_asked" :
                (body.get("has_template").booleanValue() ? "has_template" : "generic");
        state.put("template_preference", preference);
        String greeting;
        if (!initial.isEmpty()) {
            state.put("initial_request", initial);
            greeting = "已为你选择「" + name + "」赛道。接下来我会按该赛道要求收集信息并协助撰写；先从你刚才的需求开始。";
        } else greeting = switch (preference) {
            case "has_template" -> "好，我们按「" + name + "」赛道和学校模板来。请上传模板，再告诉我你目前准备到哪一步。";
            case "generic" -> "好，我们开始准备「" + name + "」。没有模板时先使用通用结构，并提醒你提交前核对学校要求。你可以先说说目前已有的材料或想法。";
            default -> "我们先一步一步准备「" + name + "」。你可以先说说目前的想法，或上传已有材料。";
        };
        return create(auth, fields, state, greeting, false);
    }

    @PostMapping("/conversation")
    ObjectNode conversation(@RequestHeader("Authorization") String auth) {
        return create(auth, obj().put("title","新对话"), obj().put("skill_id","").put("skill_name","")
                .put("skill_category","").put("template_preference","not_asked"),
                "你好！告诉我你想申请什么、需要准备什么材料，或者先说说你的想法。", true);
    }

    @PostMapping("/start")
    ObjectNode start(@RequestHeader("Authorization") String auth) {
        return create(auth, obj(), obj().put("template_preference","not_asked"),
                "你好！我们先一步一步来。首先想确认：你手头有学校下发的大创申报模板吗？有的话可以在聊天框下方点“添加材料”，选择“学校模板”上传；没有的话，我会使用通用模板并提醒你提交前核对。", true);
    }

    private ObjectNode create(String auth, ObjectNode fields, ObjectNode state, String greeting, boolean includeMessages) {
        ObjectNode project = dto(store.cloud.createWithState(auth, fields, state).get("project"));
        ObjectNode message = obj().put("role", "assistant").put("content", greeting);
        ObjectNode row = message.deepCopy().put("project_id",project.required("id").asText()).put("id",newId());
        try {
            store.db.write(token(auth),"POST","messages", Map.of(), row);
            if (includeMessages) project.putArray("messages").add(message);
        } catch (ResponseStatusException failure) {
            // Return the new project ID even if the secondary greeting write lost its acknowledgement.
            if (includeMessages) project.putArray("messages");
            project.put("notice","项目已创建，开场消息暂未确认，请刷新查看。");
        }
        try {
            return store.view(project);
        } catch (ResponseStatusException failure) {
            project.put("notice","项目已创建，请刷新加载材料状态。");
            return project;
        }
    }

    @GetMapping
    ObjectNode list(@RequestHeader("Authorization") String auth) {
        return obj().set("projects",store.list(auth));
    }

    @GetMapping(params="view=sidebar")
    ObjectNode sidebar(@RequestHeader("Authorization") String auth) {
        String token = token(auth), owner = CloudIdentity.userId();
        var rows = sidebarRows(token, owner, Map.of("select",
                "id,title,owner_id,updated_at,state_json->skill_name,state_json->skill_category"));
        rows.sort(Comparator.comparing((JsonNode row) -> Instant.parse(row.required("updated_at").asText())).reversed());
        Map<String, JsonNode> legacyStates = new HashMap<>();
        if (rows.stream().anyMatch(row -> !row.hasNonNull("skill_name") && !row.hasNonNull("skill_category"))) {
            // Historical rows can store a serialized state instead of a JSON object.
            for (JsonNode row : sidebarRows(token, owner, Map.of("select", "id,owner_id,state_json",
                    "state_json", "not.cs.{}"))) {
                legacyStates.put(row.required("id").asText(), dto(row).required("state"));
            }
        }
        ArrayNode summaries = arr();
        for (JsonNode row : rows) {
            ObjectNode project = obj().put("id", row.required("id").asText()).put("title", row.required("title").asText());
            ObjectNode state = project.putObject("state");
            JsonNode skill = legacyStates.getOrDefault(project.get("id").textValue(), row);
            for (String key : List.of("skill_name", "skill_category")) {
                if (skill.path(key).isTextual()) state.set(key, skill.get(key));
            }
            summaries.add(project);
        }
        return obj().set("projects", summaries);
    }

    private List<JsonNode> sidebarRows(String token, String owner, Map<String, String> filters) {
        Map<String, String> query = new HashMap<>(filters);
        query.put("owner_id", "eq." + owner);
        query.put("order", "id.asc");
        query.put("limit", "100");
        var rows = new ArrayList<JsonNode>();
        // Keep the immutable ID cursor even when the upstream returns a capped page.
        while (true) {
            JsonNode page = store.db.get(token, "projects", Map.copyOf(query));
            if (page == null || !page.isArray()) throw SupabaseClient.unavailable();
            if (page.isEmpty()) return rows;
            for (JsonNode row : page) {
                if (!owner.equals(row.path("owner_id").textValue())) throw SupabaseClient.unavailable();
                rows.add(row);
            }
            query.put("id", "gt." + page.get(page.size() - 1).required("id").asText());
        }
    }

    @GetMapping("/{id}")
    ObjectNode get(@RequestHeader("Authorization") String auth, @PathVariable String id,
                   @RequestParam(name="view", defaultValue="") String view) {
        ObjectNode project = store.view(store.find(auth,id));
        project.set("messages", store.messages(auth,id,80));
        if (!"workspace".equals(view)) project.set("documents", store.documents(auth,id));
        return project;
    }

    @GetMapping("/{id}/documents")
    ObjectNode documents(@RequestHeader("Authorization") String auth, @PathVariable String id) {
        // Apply the same owner and pending-deletion checks as for the full project.
        store.find(auth, id);
        return obj().set("documents", store.documents(auth,id));
    }

    @PostMapping("/{id}/skill")
    ObjectNode skill(@RequestHeader("Authorization") String auth, @PathVariable String id, @RequestBody ObjectNode body) {
        ObjectNode project = store.find(auth,id), state = object(project,"state").deepCopy();
        checkRevision(project,body);
        if (!"".equals(state.path("skill_id").textValue())) throw conflict();
        select(state,text(body,"skill_id",1,100),"");
        return store.view(store.save(auth,project,obj().set("state",state)));
    }

    @PatchMapping("/{id}")
    ObjectNode patch(@RequestHeader("Authorization") String auth, @PathVariable String id, @RequestBody ObjectNode body) {
        ObjectNode project = store.find(auth,id);
        checkRevision(project,body);
        return store.view(store.save(auth,project,metadata(body)));
    }
}
