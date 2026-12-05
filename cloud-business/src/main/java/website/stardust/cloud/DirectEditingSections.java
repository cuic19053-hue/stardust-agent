package website.stardust.cloud;

import static website.stardust.cloud.DirectProjectStore.*;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.*;
import java.time.OffsetDateTime;
import java.util.*;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.server.ResponseStatusException;

@RestController
@RequestMapping("/api/projects/{id}")
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectEditingSections {
    private final DirectProjectStore store;
    DirectEditingSections(DirectProjectStore store) { this.store = store; }

    @PutMapping("/outline")
    ObjectNode outline(@RequestHeader("Authorization") String auth, @PathVariable String id, @RequestBody ObjectNode body) {
        ObjectNode project = store.find(auth,id);
        checkRevision(project,body);
        JsonNode input = body.path("outline");
        if (!input.isArray() || input.isEmpty() || input.size() > 20) throw bad("章节数须为 1–20");
        ArrayNode outline = arr();
        Set<String> active = new HashSet<>();
        ObjectNode sections = object(project,"sections").deepCopy();
        for (JsonNode item : input) {
            String sid = clip(item.path("id").asText("").replaceAll("[^a-zA-Z0-9_-]","_"),80);
            if (sid.isEmpty()) sid = "section_" + (outline.size()+1);
            if (!active.add(sid)) throw bad("章节标识不能重复");
            String title = text(item,"title",1,Integer.MAX_VALUE).strip();
            if (title.isEmpty()) throw bad("章节标题不能为空");
            outline.addObject().put("id",sid).put("title",clip(title,100));
            if (!sections.has(sid)) sections.put(sid,"");
        }
        ArrayNode before = arr();
        project.path("outline").forEach(item -> before.addObject().put("id",item.path("id").asText())
                .put("title",item.path("title").asText()));
        if (body.hasNonNull("base_outline") && !before.equals(body.get("base_outline")) && !before.equals(outline))
            throw conflict();
        ObjectNode state = object(project,"state").deepCopy().put("outline_confirmed",true);
        Map<String,JsonNode> retired = new LinkedHashMap<>();
        for (JsonNode source : List.of(state.path("_archived_outline"),project.path("outline")))
            for (JsonNode item : source) if (!active.contains(item.path("id").asText()))
                retired.put(item.path("id").asText(), item);
        ArrayNode archive = arr();
        retired.values().forEach(archive::add);
        if (!archive.isEmpty() || state.has("_archived_outline")) state.set("_archived_outline",archive);
        if (body.hasNonNull("expected_revision") || !outline.equals(project.path("outline")) || !state.equals(project.path("state"))) {
            ObjectNode fields = obj();
            fields.set("state",state);
            fields.set("sections",sections);
            fields.set("outline",outline);
            project = store.save(auth,project,fields);
        }
        ObjectNode result = obj().put("material_revision", revision(project));
        result.set("archived_outline",archive);
        return result.set("outline",outline);
    }

    @PutMapping("/sections/{sid}")
    ObjectNode edit(@RequestHeader("Authorization") String auth, @PathVariable String id,
                    @PathVariable String sid, @RequestBody ObjectNode body) {
        ObjectNode project = store.find(auth,id);
        if (sid.isBlank() || sid.codePointCount(0,sid.length()) > 80) throw bad("章节标识无效");
        if ((body.hasNonNull("expected_revision") || body.hasNonNull("base_content")) &&
                !project.path("outline").valueStream().anyMatch(i -> sid.equals(i.path("id").asText())))
            throw invalid("章节不存在");
        base(project,sid,body);
        String value = text(body,"content",0,30000);
        return obj().put("success",true).put("section_id",sid).put("character_count",value.codePointCount(0,value.length()))
                .put("material_revision", write(auth,project,sid,value));
    }

    private long write(String auth, ObjectNode project, String sid, String value) {
        return revision(store.save(auth,project,obj().set("sections",object(project,"sections").deepCopy().put(sid,value))));
    }
    private static void base(ObjectNode project, String sid, ObjectNode body) {
        checkRevision(project,body);
        if (body.hasNonNull("base_content") && !project.path("sections").path(sid).asText("").equals(body.get("base_content").textValue()))
            throw conflict();
    }

    private JsonNode version(String auth, String id, String sid, String vid) {
        if (!vid.matches("[1-9][0-9]{0,18}")) return null;
        try { Long.parseLong(vid); } catch (NumberFormatException e) { return null; }
        JsonNode rows = store.db.get(token(auth),"material_revisions", Map.of("project_id","eq."+id,
                "section_id","eq."+sid,"id","eq."+vid,"limit","1"));
        if (!rows.isArray()) throw SupabaseClient.unavailable();
        return rows.get(0);
    }

    @GetMapping("/sections/{sid}/versions")
    ObjectNode versions(@RequestHeader("Authorization") String auth, @PathVariable String id, @PathVariable String sid,
                        @RequestParam(defaultValue="10") int limit, @RequestParam(required=false) String before) {
        store.find(auth,id);
        int size = Math.max(1,Math.min(100,limit));
        Map<String,String> query = new HashMap<>(Map.of("project_id","eq."+id,"section_id","eq."+sid,
                "order","created_at.desc,id.desc"));
        ObjectNode result = obj().putNull("next_cursor");
        ArrayNode versions = result.putArray("versions");
        JsonNode cursor = before == null ? null : version(auth,id,sid,before);
        if (before != null && cursor == null) return result;
        while (versions.size() <= size) {
            if (cursor != null) {
                String time = OffsetDateTime.parse(cursor.required("created_at").asText()).toString();
                query.put("or","(created_at.lt.\"" + time + "\",and(created_at.eq.\"" + time
                        + "\",id.lt." + cursor.required("id").asLong() + "))");
            }
            query.put("limit",String.valueOf(size+1-versions.size()));
            JsonNode page = store.db.get(token(auth),"material_revisions",query);
            if (!page.isArray()) throw SupabaseClient.unavailable();
            if (page.isEmpty()) break;
            for (JsonNode item : page) {
                if (cursor != null && cursor.path("id").asText().equals(item.path("id").asText())) throw SupabaseClient.unavailable();
                if (versions.size() == size) return result.put("next_cursor",cursor.required("id").asText());
                cursor = item;
                ObjectNode version = ((ObjectNode)item).deepCopy();
                if (version.path("id").asLong() >= (1L<<53)) version.put("id",version.get("id").asText());
                versions.add(version);
            }
        }
        return result;
    }

    @PostMapping("/sections/{sid}/versions/{vid}/restore")
    ObjectNode restore(@RequestHeader("Authorization") String auth, @PathVariable String id, @PathVariable String sid,
            @PathVariable String vid, @RequestBody(required=false) ObjectNode body) {
        ObjectNode project = store.find(auth,id);
        JsonNode row = version(auth,id,sid,vid);
        if (row == null || !sid.equals(row.path("section_id").textValue()) || !id.equals(row.path("project_id").textValue())) throw missing();
        String value = row.required("content").textValue();
        ObjectNode result = obj().put("restored",true).put("version_id",vid).put("content",value)
                .put("material_revision",revision(project));
        if (value.equals(project.path("sections").path(sid).textValue())) return result;
        if (body != null) base(project,sid,body);
        // retain_replaced_section_text archives the displaced text atomically with material_patch.
        result.put("material_revision",write(auth,project,sid,value));
        try {
            store.db.write(token(auth),"POST","material_revisions",Map.of(),obj().put("project_id",id)
                    .put("section_id",sid).put("source","restore").put("content",value));
        } catch (ResponseStatusException e) {
            result.put("notice","正文已恢复，恢复记录暂未写入历史版本。");
        }
        return result;
    }
    private static ResponseStatusException bad(String reason) { return new ResponseStatusException(HttpStatus.BAD_REQUEST,reason); }
}
