package website.stardust.cloud;

import static website.stardust.cloud.DirectProjectStore.*;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.*;
import java.time.Instant;
import java.util.Map;
import java.util.Set;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.web.bind.annotation.*;

@RestController
@RequestMapping("/api/projects/{id}")
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectEditingConfirmations {
    private final DirectProjectStore store;
    private final DirectEngine engine;
    DirectEditingConfirmations(DirectProjectStore store, DirectEngine engine) { this.store=store; this.engine=engine; }

    @GetMapping("/outline/recommend")
    JsonNode outline(@RequestHeader("Authorization") String auth, @PathVariable String id) {
        return engine.compute(auth,"project-recommend-outline",obj().set("project",store.find(auth,id)));
    }

    @GetMapping("/fact-update")
    JsonNode plan(@RequestHeader("Authorization") String auth, @PathVariable String id) {
        ObjectNode project = store.find(auth,id);
        if (!project.path("state").hasNonNull("_pending_fact_update")) return obj().putNull("plan");
        return engine.compute(auth,"project-preview-fact-update",obj().set("project",project));
    }

    @PostMapping("/fact-update")
    JsonNode applyPlan(@RequestHeader("Authorization") String auth, @PathVariable String id, @RequestBody ObjectNode body) {
        ObjectNode project = store.find(auth,id);
        ObjectNode input = obj().put("token",text(body,"token",64,64)).set("project",project);
        JsonNode checked = engine.compute(auth,"project-check-fact-update",input);
        ObjectNode fields = object(checked,"fields");
        if (!fields.isEmpty()) {
            ObjectNode patch = obj();
            patch.set("state",object(fields,"state"));
            patch.set("sections",object(fields,"sections"));
            store.save(auth,project,patch);
        }
        return checked.required("receipt");
    }

    @PostMapping("/intake/confirm")
    JsonNode intake(@RequestHeader("Authorization") String auth, @PathVariable String id, @RequestBody ObjectNode body) {
        ObjectNode project = store.find(auth,id), input = obj();
        input.set("project",project);
        input.set("messages",store.messages(auth,id,41));
        input.set("selection",body);
        JsonNode checked = engine.compute(auth,"project-check-intake",input);
        JsonNode record = checked.required("record");
        if (checked.required("changed").asBoolean()) {
            ObjectNode state = object(project,"state").deepCopy();
            state.withArrayProperty("_student_intake_confirmed").add(record);
            store.save(auth,project,obj().set("state",state));
        }
        return obj().put("confirmed",true).set("record",record);
    }

    @PostMapping("/amendments/apply")
    JsonNode amendment(@RequestHeader("Authorization") String auth, @PathVariable String id, @RequestBody ObjectNode body) {
        ObjectNode project = store.find(auth,id), input = obj();
        if (!body.path("revision").isIntegralNumber() || !body.path("revision").canConvertToLong()) throw invalid("缺少项目版本");
        if (body.get("revision").asLong() != revision(project)) throw conflict();
        String older = text(body,"previous_document_id",1,100), newer = text(body,"current_document_id",1,100);
        if (older.equals(newer)) throw invalid("请选择不同的旧通知和新通知。");
        ArrayNode documents = input.putArray("documents");
        ObjectNode versions = obj();
        for (String did : Set.of(older,newer)) {
            if (!did.matches("[A-Za-z0-9_-]+")) throw invalid("无效的通知编号");
            JsonNode rows = store.db.get(token(auth),"documents",Map.of("project_id","eq."+id,"id","eq."+did,"limit","1",
                    "select","id,project_id,confirmed,confirmation_origin,kind,original_name,extracted_text,extraction_status,review_revision"));
            if (!rows.isArray() || rows.size()!=1) throw conflict();
            JsonNode doc = rows.get(0);
            if (!id.equals(doc.path("project_id").textValue()) || !did.equals(doc.path("id").textValue())) throw conflict();
            versions.set(did,doc.required("review_revision"));
            documents.add(doc);
        }
        input.set("project",project);
        input.set("selection",body);
        JsonNode checked = engine.compute(auth,"project-check-amendment",input);
        if (!versions.equals(checked.required("document_versions"))) throw conflict();
        ObjectNode state = object(project,"state").deepCopy();
        ArrayNode history = state.withArrayProperty("notice_amendments");
        while (history.size() > 15) history.remove(0);
        history.add(object(checked,"receipt").deepCopy().put("saved_at",Instant.now().toString()));
        ObjectNode fields = obj().set("sections",object(checked,"sections"));
        fields.set("state",state);
        ObjectNode command = obj().put("project_id",id).put("expected_revision",revision(project));
        command.set("fields",store.prepare(project,fields));
        command.set("document_versions",versions);
        ObjectNode saved = dto(store.cloud.amend(auth,command).get("project"));
        ObjectNode result = obj().put("material_revision",revision(saved)).set("applied",body.required("selected_ids"));
        return result.set("verification",checked.required("verification"));
    }
}
