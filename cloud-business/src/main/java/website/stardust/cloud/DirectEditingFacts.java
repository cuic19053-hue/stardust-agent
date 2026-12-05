package website.stardust.cloud;

import static website.stardust.cloud.DirectProjectStore.*;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.*;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.server.ResponseStatusException;

@RestController
@RequestMapping("/api/projects/{id}/facts")
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectEditingFacts {
    private static final Set<String> RESERVED = Set.of("confirmed_facts","fact_sources","references","official_sources",
            "initial_request","outline_confirmed","template_answer","template_preference","planned_items",
            "material_revision","material","notice_amendments","exported_docx_storage_path","exported_docx_path");
    private static final Set<String> CLEARABLE = Set.of("application_year","education_level","college","political_stage");
    private final DirectProjectStore store;
    DirectEditingFacts(DirectProjectStore store) { this.store = store; }

    private static boolean allowed(String key) {
        return key.matches("[a-z][a-z0-9_]{1,63}") && !RESERVED.contains(key) &&
                !key.matches("(?:skill|template|confirmed|fact)_.*");
    }

    @PutMapping
    ObjectNode facts(@RequestHeader("Authorization") String auth, @PathVariable String id, @RequestBody ObjectNode facts) {
        return save(auth,store.find(auth,id),facts,obj(),false,false);
    }

    @PutMapping("/form")
    ObjectNode form(@RequestHeader("Authorization") String auth, @PathVariable String id, @RequestBody ObjectNode form) {
        ObjectNode project = store.find(auth,id);
        if (!form.hasNonNull("expected_revision")) throw invalid("缺少项目版本。");
        checkRevision(project,form);
        ObjectNode facts = object(form,"facts"), fields = DirectProjects.metadata(object(form,"project"));
        if (form.hasNonNull("base")) {
            ObjectNode base = object(form,"base"), originals = object(base,"facts"), metadata = object(base,"project");
            JsonNode confirmed = project.path("state").path("confirmed_facts");
            facts.fieldNames().forEachRemaining(k -> compare(confirmed,originals,k));
            Set<String> keys = new HashSet<>(fields.properties().stream().map(Map.Entry::getKey).toList());
            String name = facts.path("project_name").asText("").strip();
            if (!name.isEmpty() && !name.equals(confirmed.path("project_name").asText(""))) keys.add("title");
            keys.forEach(k -> compare(project,metadata,k));
        }
        return save(auth,project,facts,fields,true,form.path("supersedes_pending_save").asBoolean(false));
    }

    private static void compare(JsonNode actual, ObjectNode base, String key) {
        if (!base.path(key).isTextual()) throw invalid("缺少本次编辑的原始值，请重新打开表单。");
        String current = actual.path(key).asText("").replace("\r\n","\n").replace('\r','\n').strip();
        if (!current.equals(base.get(key).textValue())) throw conflict();
    }

    private ObjectNode save(String auth, ObjectNode project, ObjectNode facts, ObjectNode fields, boolean form, boolean fence) {
        if (facts.size() > 100) throw new ResponseStatusException(HttpStatus.PAYLOAD_TOO_LARGE,"一次最多保存 100 个信息字段");
        ObjectNode state = object(project,"state").deepCopy(), oldState = state.deepCopy();
        ObjectNode confirmed = state.withObjectProperty("confirmed_facts"), sources = state.withObjectProperty("fact_sources");
        fields.properties().removeIf(e -> e.getValue().equals(project.get(e.getKey())));
        boolean changed = false;
        for (var field : facts.properties()) {
            String key = field.getKey();
            if (!allowed(key)) {
                if (form) throw invalid("表单含无效字段，请核对后重新保存。");
                continue;
            }
            if (form && !field.getValue().isTextual()) throw invalid("事实须为文本。");
            String value = field.getValue().asText("").strip();
            switch (key) {
                case "application_year" -> {
                    if (!value.isEmpty() && !value.matches("(?:19|20|21)[0-9]{2}")) throw invalid("申报年度须为四位年份，或留空。");
                }
                case "education_level" -> {
                    if (!Set.of("","本科","硕士","博士").contains(value)) throw invalid("学历阶段须为本科、硕士、博士，或留空。");
                }
                case "political_stage" -> {
                    if (!Set.of("","入党积极分子","预备党员").contains(value)) throw invalid("党组织考察阶段无效。");
                }
            }
            if (form && value.equals(confirmed.path(key).asText(""))) continue;
            if (!value.isEmpty()) {
                if (form && value.codePointCount(0,value.length()) > 2000) throw invalid("单项事实最多可保存 2000 字。");
                value = clip(value,2000);
                confirmed.put(key,value);
                state.put(key,value);
                sources.put(key,"学生在网页中手动确认");
                if (key.equals("project_name")) fields.put("title",value);
            } else if ((form && confirmed.has(key)) || CLEARABLE.contains(key)) {
                confirmed.remove(key);
                state.remove(key);
                sources.remove(key);
            } else continue;
            changed = true;
        }
        if (changed) fields.set("state",state);
        else if (fence && fields.isEmpty()) fields.set("state",oldState);
        ObjectNode saved = store.save(auth,project,fields);
        ObjectNode result = obj().put("material_revision",revision(saved));
        result.set("confirmed_facts",confirmed);
        result.set("fact_sources",sources);
        ObjectNode meta = result.putObject("project");
        DirectProjects.METADATA.keySet().forEach(k -> meta.set(k,saved.path(k)));
        return result;
    }

    @PostMapping("/confirm")
    ObjectNode confirm(@RequestHeader("Authorization") String auth, @PathVariable String id, @RequestBody ObjectNode body) {
        ObjectNode project = store.find(auth,id);
        String key = text(body,"key",1,80), value = text(body,"value",1,2000), quote = text(body,"source_quote",4,600);
        if (!allowed(key)) throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"事实字段标识无效");
        if (!value.equals(quote)) throw invalid("候选事实必须与原文保持一致。");
        boolean supported = store.messages(auth,id,40).valueStream().anyMatch(m ->
                "user".equals(m.path("role").asText()) && m.path("content").asText("").contains(quote));
        if (!supported) supported = store.documents(auth,id).valueStream().anyMatch(d ->
                d.path("confirmed").asBoolean() && d.path("extracted_text").asText("").contains(quote));
        if (!supported) throw invalid("来源原文已找不到，请重新提取或手动填写事实");
        ObjectNode state = object(project,"state").deepCopy().put(key,value.strip());
        state.withObjectProperty("confirmed_facts").put(key,value.strip());
        state.withObjectProperty("fact_sources").put(key,quote);
        store.save(auth,project,obj().set("state",state));
        return obj().put("confirmed",true).put("key",key).put("value",value.strip()).put("source_quote",quote);
    }
}
