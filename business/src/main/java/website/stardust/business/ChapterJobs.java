package website.stardust.business;

import com.fasterxml.jackson.databind.node.ObjectNode;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.HttpStatus;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;
import org.springframework.web.server.ResponseStatusException;

import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.UUID;

@Service
final class ChapterJobs {
    private final ProjectDatabase db;
    private final int limit;
    private static final String PILOT = "coalesce(json_extract(state_json,'$.skill_id'),'innovation-research')='innovation-research'";
    private static final String ACTIVE = "('pending','running','needs_review')";

    ChapterJobs(ProjectDatabase db, @Value("${STARDUST_CHAPTER_LIMIT:50}") int limit) {
        this.db = db;
        if (limit < 0) throw new IllegalArgumentException("章节额度不能是负数");
        this.limit = limit;
        db.write(sql -> {
            sql.execute("""
                CREATE TABLE IF NOT EXISTS java_chapter_jobs (
                  id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                  section_id TEXT NOT NULL, base_revision INTEGER NOT NULL, model TEXT NOT NULL,
                  snapshot TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                  result TEXT NOT NULL DEFAULT '{}', error TEXT NOT NULL DEFAULT '',
                  attempt TEXT, deadline INTEGER, receipt TEXT)
                """);
            sql.execute("CREATE UNIQUE INDEX IF NOT EXISTS java_chapter_active ON java_chapter_jobs(project_id,section_id) WHERE status IN " + ACTIVE);
            sql.execute("""
                CREATE TABLE IF NOT EXISTS java_chapter_requests (
                  project_id TEXT NOT NULL, request_key TEXT NOT NULL,
                  job_id TEXT NOT NULL REFERENCES java_chapter_jobs(id) ON DELETE CASCADE,
                  PRIMARY KEY(project_id,request_key))
                """);
            // Keep settled counts after project deletion, without retaining project content.
            sql.execute("""
                CREATE TABLE IF NOT EXISTS java_chapter_quota (
                  job_id TEXT PRIMARY KEY, state TEXT NOT NULL CHECK(state IN ('held','spent','released')))
                """);
            sql.execute("""
                CREATE TRIGGER IF NOT EXISTS java_chapter_deleted AFTER DELETE ON java_chapter_jobs
                BEGIN UPDATE java_chapter_quota SET state='released' WHERE job_id=OLD.id AND state='held'; END
                """);
            return null;
        });
    }

    boolean supports(String project) {
        return db.read.queryForObject("SELECT EXISTS(SELECT 1 FROM projects WHERE id=? AND " + PILOT + ")", Boolean.class, project);
    }

    Map<String,Object> quota() {
        return db.read.queryForMap("""
            SELECT ? AS "limit", count(*) FILTER (WHERE state='held') AS held,
              count(*) FILTER (WHERE state='spent') AS spent FROM java_chapter_quota""", limit);
    }

    private static String first(JdbcTemplate sql, String query, Object... args) {
        var rows = sql.queryForList(query, String.class, args);
        return rows.isEmpty() ? null : rows.getFirst();
    }

    ObjectNode submit(String project, String section, String key, String model) {
        return db.write(sql -> {
            String job = first(sql, "SELECT job_id FROM java_chapter_requests WHERE project_id=? AND request_key=?", project, key);
            if (job != null) return status(sql, project, section, job);
            var rows = sql.queryForList("SELECT material_revision FROM projects WHERE id=? AND " + PILOT, project);
            if (rows.isEmpty()) throw fail(404, "项目不存在");
            if (!sql.queryForObject("""
                    SELECT EXISTS(SELECT 1 FROM projects p,json_each(p.outline_json) chapter
                    WHERE p.id=? AND json_extract(p.state_json,'$.outline_confirmed')=1
                    AND json_extract(chapter.value,'$.id')=?)""", Boolean.class, project, section))
                throw fail(422, "请先确认目录并选择有效章节");
            job = first(sql, "SELECT id FROM java_chapter_jobs WHERE project_id=? AND section_id=? AND status IN " + ACTIVE, project, section);
            if (job == null) {
                int used = sql.queryForObject("SELECT count(*) FROM java_chapter_quota WHERE state IN ('held','spent')", Integer.class);
                if (used >= limit) throw fail(402, "本地章节生成次数已用完或正在预留中");
                job = "j" + UUID.randomUUID().toString().replace("-", "");
                String snapshot = snapshot(sql, project);
                sql.update("INSERT INTO java_chapter_jobs(id,project_id,section_id,base_revision,model,snapshot) VALUES(?,?,?,?,?,?)",
                    job, project, section, rows.getFirst().get("material_revision"), model, snapshot);
                sql.update("INSERT INTO java_chapter_quota VALUES(?,'held')", job);
            }
            sql.update("INSERT INTO java_chapter_requests VALUES(?,?,?)", project, key, job);
            return status(sql, project, section, job);
        });
    }

    // The transaction freezes the inputs before a worker can see the job.
    private String snapshot(JdbcTemplate sql, String project) {
        var snapshot = db.json.createObjectNode();
        var row = sql.queryForMap("SELECT id,title,level,discipline,school,state_json,sections_json,outline_json,diagrams_json,template_document_id,material_revision FROM projects WHERE id=?", project);
        ObjectNode header = db.json.valueToTree(row);
        for (String name : List.of("state","sections","outline","diagrams")) {
            String raw = header.remove(name + "_json").asText();
            try { header.set(name, db.json.readTree(raw)); }
            catch (Exception ex) { throw new IllegalStateException("无法读取项目", ex); }
        }
        snapshot.set("project", header);
        snapshot.set("documents", db.json.valueToTree(sql.queryForList("""
            SELECT id,original_name,kind,content_type,extracted_text,extraction_status,extraction_warning,
                   low_confidence_count,review_revision,confirmation_origin,
                   CASE WHEN confirmation_origin='user' OR kind='template' THEN confirmed ELSE 0 END AS confirmed
            FROM documents WHERE project_id=? ORDER BY created_at,id""", project)));
        snapshot.set("chunks", db.json.valueToTree(sql.queryForList("""
            SELECT c.document_id,c.content,c.source_ref FROM chunks c JOIN documents d ON d.id=c.document_id
            WHERE c.project_id=? AND d.project_id=c.project_id AND d.confirmed=1
              AND d.confirmation_origin='user' AND d.kind!='template' ORDER BY c.rowid""", project)));
        snapshot.set("messages", db.json.valueToTree(sql.queryForList("""
            SELECT role,content FROM (SELECT rowid,role,content FROM messages WHERE project_id=?
              ORDER BY rowid DESC LIMIT 200) ORDER BY rowid""", project)));
        String raw = snapshot.toString();
        if (raw.length() > 4_000_000) throw fail(413, "本地章节任务材料超过大小限制");
        return raw;
    }

    ObjectNode claim() {
        return db.write(sql -> {
            expire(sql);
            String id = first(sql, "SELECT id FROM java_chapter_jobs WHERE status='pending' ORDER BY rowid LIMIT 1");
            if (id == null) return null;
            String attempt = UUID.randomUUID().toString();
            sql.update("UPDATE java_chapter_jobs SET status='running',attempt=?,deadline=? WHERE id=?", attempt, now()+300, id);
            var row = sql.queryForMap("SELECT id,project_id,section_id,model,snapshot FROM java_chapter_jobs WHERE id=?", id);
            ObjectNode task = db.json.valueToTree(row);
            task.set("payload", db.object(task.remove("snapshot").asText()));
            task.put("attempt", attempt);
            return task;
        });
    }

    void heartbeat(String id, String attempt) {
        int updated = db.read.update("""
            UPDATE java_chapter_jobs SET deadline=? WHERE id=? AND attempt=? AND status='running'
            """, now()+300, id, attempt);
        if (updated != 1) throw fail(409, "任务已结束或执行凭据失效");
    }

    private static void expire(JdbcTemplate sql) {
        sql.update("""
            UPDATE java_chapter_jobs SET status='needs_review',error='执行回执待核对，未重新调用模型'
            WHERE status='running' AND deadline < ?""", now());
    }

    ObjectNode cancel(String project, String section, String job, boolean releaseUncertain) {
        return db.write(sql -> {
            expire(sql);
            var current = status(sql, project, section, job);
            String state = current.path("status").asText();
            if ("cancelled".equals(state)) return current;
            if (!("pending".equals(state) || ("needs_review".equals(state) && releaseUncertain)))
                throw fail(409, "只能取消排队任务，待核对任务须明确确认释放次数");
            sql.update("UPDATE java_chapter_jobs SET status='cancelled',snapshot='{}',error='任务已关闭并释放次数' WHERE id=?", job);
            sql.update("UPDATE java_chapter_quota SET state='released' WHERE job_id=? AND state='held'", job);
            return status(sql, project, section, job);
        });
    }

    ObjectNode get(String project, String section, String job) {
        return db.write(sql -> {
            expire(sql);
            return status(sql, project, section, job);
        });
    }

    private ObjectNode status(JdbcTemplate sql, String project, String section, String job) {
        var rows = sql.queryForList("""
            SELECT id,project_id,section_id,status,result,error AS error_message FROM java_chapter_jobs
            WHERE id=? AND project_id=? AND section_id=?""", job, project, section);
        if (rows.isEmpty()) throw fail(404, "章节任务不存在");
        ObjectNode value = db.json.valueToTree(rows.getFirst());
        value.set("result", db.object(value.path("result").asText()));
        value.put("step", value.path("status").asText());
        return value;
    }

    void finish(String id, String attempt, String receipt, String outcome, ObjectNode result) {
        db.write(sql -> {
            var rows = sql.queryForList("SELECT id,project_id,section_id,status,receipt,base_revision FROM java_chapter_jobs WHERE id=? AND attempt=?", id, attempt);
            if (rows.isEmpty()) throw fail(404, "任务不存在");
            var row = rows.getFirst();
            if ("cancelled".equals(row.get("status"))) return null;
            if (row.get("receipt") != null) {
                if (receipt.equals(row.get("receipt"))) return null;
                throw fail(409, "任务已收到其他回执");
            }
            if (!List.of("running","needs_review").contains(row.get("status"))) throw fail(409, "任务状态已变化");
            String message = "";
            String quota = "held";
            switch (outcome) {
                case "completed" -> {
                    if (!result.path("content").isTextual() || result.path("content").asText().isBlank())
                        throw fail(422, "完成回执缺少正文");
                    apply(sql, row, result);
                    recordUsage(sql, (String) row.get("project_id"), result);
                    quota = result.path("requires_student_input").asBoolean() ? "released" : "spent";
                }
                case "failed" -> {
                    quota = "released";
                    message = "生成未开始，本次预留次数已退回";
                }
                case "needs_review" -> message = "模型执行结果待核对，未重新生成";
                default -> throw fail(422, "无效的回执状态");
            }
            sql.update("UPDATE java_chapter_quota SET state=? WHERE job_id=? AND state='held'", quota, id);
            sql.update("UPDATE java_chapter_jobs SET status=?,result=?,error=?,receipt=?,snapshot='{}' WHERE id=?",
                outcome, result.toString(), message, receipt, id);
            return null;
        });
    }

    private void recordUsage(JdbcTemplate sql, String project, ObjectNode result) {
        var events = result.remove("usage_events");
        if (events == null) return;
        for (var event : events) {
            sql.update("""
                INSERT INTO token_usages(id,project_id,task_type,model,prompt_tokens,completion_tokens,
                                         total_tokens,latency_ms,key_fingerprint,created_at)
                VALUES(?,?,?,?,?,?,?,?,'local',?)""",
                UUID.randomUUID().toString(), project, event.path("task_type").asText(), event.path("model").asText(),
                event.path("prompt_tokens").asInt(), event.path("completion_tokens").asInt(),
                event.path("total_tokens").asInt(), event.path("latency_ms").asInt(), event.path("created_at").asText());
        }
    }

    private void apply(JdbcTemplate sql, Map<String,Object> job, ObjectNode result) {
        String project = (String) job.get("project_id");
        String section = (String) job.get("section_id");
        var row = sql.queryForMap("SELECT material_revision,sections_json FROM projects WHERE id=?", project);
        int revision = ((Number)row.get("material_revision")).intValue();
        var sections = db.object((String) row.get("sections_json"));
        boolean conflict = revision != ((Number) job.get("base_revision")).intValue();
        if (result.path("requires_student_input").asBoolean() && !sections.path(section).asText("").isBlank() && !conflict) return;
        boolean alternative = conflict || result.path("review_incomplete").asBoolean();
        String content = result.path("content").asText();
        sql.update("INSERT INTO section_versions(id,project_id,section_id,source,content,review_card_json,created_at) VALUES(?,?,?,?,?,?,?)",
            job.get("id"), project, section, alternative ? "ai_generated_alternative" : "ai_generated",
            content, result.path("review_card").isObject() ? result.get("review_card").toString() : "{}", Instant.now().toString());
        if (alternative) {
            result.put("alternative_version_id", (String)job.get("id"));
            result.put("conflict_status", "user_edit_preserved");
            result.put("notice", conflict ? "生成期间项目已编辑，草稿已保存为备选版本。" : "草稿仍需核对，已保存为备选版本。");
        } else {
            sections.put(section, content);
            sql.update("UPDATE projects SET sections_json=?,material_revision=material_revision+1,updated_at=? WHERE id=?",
                sections.toString(), Instant.now().toString(), project);
            result.put("material_applied", true);
            result.put("material_revision", revision+1);
        }
    }

    private static long now() { return Instant.now().getEpochSecond(); }
    static ResponseStatusException fail(int status, String message) {
        return new ResponseStatusException(HttpStatus.valueOf(status), message);
    }
}
