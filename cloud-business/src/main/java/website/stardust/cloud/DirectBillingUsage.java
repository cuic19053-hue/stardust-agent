package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.*;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.web.bind.annotation.*;
import static com.fasterxml.jackson.databind.node.JsonNodeFactory.instance;

@RestController
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectBillingUsage {
    private final SupabaseClient db;
    private final DirectProjectStore projects;

    DirectBillingUsage(SupabaseClient db, DirectProjectStore projects) {
        this.db = db;
        this.projects = projects;
    }

    @GetMapping("/api/projects/{id}/usage")
    ObjectNode projectUsage(@RequestHeader("Authorization") String auth, @PathVariable String id,
            @RequestParam(defaultValue="50") int limit) {
        projects.find(auth,id);
        return report(CloudIdentity.token(auth),id,limit,0,false).put("project_id",id);
    }

    @GetMapping("/api/projects/{id}/token-stats")
    ObjectNode projectStats(@RequestHeader("Authorization") String auth, @PathVariable String id) {
        JsonNode project = projects.find(auth,id);
        ObjectNode result = instance.objectNode().put("project_id",id).put("title",project.path("title").asText(""));
        return result.set("stats",stats(CloudIdentity.token(auth),id));
    }

    @GetMapping("/api/token-stats")
    ObjectNode globalStats(@RequestHeader("Authorization") String auth) {
        return instance.objectNode().set("stats",stats(CloudIdentity.token(auth),null));
    }

    @GetMapping("/api/projects/{id}/model-interactions")
    ObjectNode interactions(@RequestHeader("Authorization") String auth,@PathVariable String id,
            @RequestParam(defaultValue="50") int limit) {
        projects.find(auth,id);
        JsonNode rows = db.get(CloudIdentity.token(auth),"workbench_model_interactions", Map.of(
                "user_id","eq." + CloudIdentity.userId(), "project_id","eq." + id,
                "order","created_at.desc", "limit",Integer.toString(Math.max(1,Math.min(limit,100))),
                "select","request_id,model,input_text,output_text,status,error_code,created_at,updated_at"));
        if (!rows.isArray()) throw SupabaseClient.unavailable();
        return instance.objectNode().set("items",rows);
    }

    private Map<String,String> projectQuery(String project) {
        Map<String,String> query = new HashMap<>();
        if (project != null && !project.isEmpty()) query.put("project_id","eq." + project);
        return query;
    }

    private ObjectNode stats(String jwt, String project) {
        Map<String,String> query = projectQuery(project);
        query.put("select","id,task_type,model,prompt_tokens,completion_tokens,total_tokens,latency_ms");
        query.put("order","id.asc");
        query.put("limit","500");
        ObjectNode stats = instance.objectNode();
        long prompt = 0, completion = 0, tokens = 0, latency = 0, count = 0;
        Map<String,long[]> tasks = new LinkedHashMap<>(), models = new LinkedHashMap<>();
        while (true) {
            JsonNode rows = db.get(jwt,"token_usages",Map.copyOf(query));
            if (!rows.isArray()) throw SupabaseClient.unavailable();
            if (rows.isEmpty()) break;
            for (JsonNode row : rows) {
                long total = DirectBilling.units(row,"total_tokens");
                prompt += DirectBilling.units(row,"prompt_tokens");
                completion += DirectBilling.units(row,"completion_tokens");
                tokens += total;
                latency += DirectBilling.units(row,"latency_ms");
                group(tasks, row.path("task_type").asText(), total);
                String model = row.path("model").asText("");
                group(models, model.isEmpty() ? "未知" : model, total);
            }
            count += rows.size();
            String last = rows.get(rows.size()-1).path("id").asText("");
            String cursor = "gt." + last;
            if (last.isEmpty() || cursor.equals(query.get("id"))) throw SupabaseClient.unavailable();
            query.put("id",cursor);
        }
        stats.put("call_count",count).put("total_prompt_tokens",prompt).put("total_completion_tokens",completion)
                .put("grand_total_tokens",tokens).put("avg_latency_ms",count == 0 ? 0 : (double)latency / count);
        groups(stats, "by_task", "task_type", tasks);
        groups(stats, "by_model", "model", models);
        return stats;
    }

    ObjectNode report(String jwt,String project,int limit,int offset,boolean admin) {
        ObjectNode result = instance.objectNode();
        result.set("stats",stats(jwt,project));
        Map<String,String> query = projectQuery(project);
        query.put("select","*,projects(title)");
        query.put("order","created_at.desc");
        query.put("limit",Integer.toString(Math.max(1,Math.min(200,limit))));
        query.put("offset",Integer.toString(Math.max(0,offset)));
        JsonNode logs = db.get(jwt,"token_usages",query);
        if (!logs.isArray()) throw SupabaseClient.unavailable();
        for (JsonNode item : logs) {
            if (!(item instanceof ObjectNode log)) throw SupabaseClient.unavailable();
            log.put("project_title",log.path("projects").path("title").asText(""));
            log.remove("projects");
            if (!admin) log.remove("key_fingerprint");
        }
        return result.set("logs",logs);
    }

    private static void group(Map<String,long[]> groups,String name,long tokens) {
        long[] value = groups.computeIfAbsent(name, k -> new long[2]);
        value[0]++;
        value[1] += tokens;
    }
    private static void groups(ObjectNode stats,String field,String key,Map<String,long[]> groups) {
        var array = stats.putArray(field);
        groups.forEach((name,value) -> array.addObject().put(key,name).put("count",value[0]).put("tokens",value[1]));
    }

}
