package website.stardust.business;

import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.cfg.JsonNodeFeature;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.dao.DataAccessException;
import org.springframework.http.HttpStatus;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;
import org.springframework.web.server.ResponseStatusException;
import org.sqlite.SQLiteException;

import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.HexFormat;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.function.Supplier;

@Service
final class ChapterJobs {
    private final ProjectDatabase db;
    private final int limit;
    private static final String PILOT = "coalesce(json_extract(state_json,'$.skill_id'),'innovation-research')='innovation-research'";
    private static final String ACTIVE = "('pending','running','needs_review')";

    private static final String EXPIRED_LEASE = "status='running' AND deadline < unixepoch()";
    private static final String EXPIRED_MESSAGE = "执行回执待核对，未重新调用模型";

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
                  attempt TEXT, deadline INTEGER, receipt TEXT, receipt_hash TEXT)
                """);
            if (!sql.queryForObject("""
                    SELECT EXISTS(SELECT 1 FROM pragma_table_info('java_chapter_jobs') WHERE name='receipt_hash')
                    """, Boolean.class)) {
                sql.execute("ALTER TABLE java_chapter_jobs ADD COLUMN receipt_hash TEXT");
            }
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
        String requestedModel = model.strip();
        return db.write(sql -> {
            var prior = sql.queryForList("""
                SELECT j.id,j.section_id,j.model FROM java_chapter_requests r
                JOIN java_chapter_jobs j ON j.id=r.job_id WHERE r.project_id=? AND r.request_key=?
                """, project, key);
            if (!prior.isEmpty()) {
                String id = matchingJob(prior.getFirst(), section, requestedModel);
                return status(sql, project, section, id);
            }
            var rows = sql.queryForList("SELECT material_revision FROM projects WHERE id=? AND " + PILOT, project);
            if (rows.isEmpty()) throw fail(404, "项目不存在");
            if (!sql.queryForObject("""
                    SELECT EXISTS(SELECT 1 FROM projects p,json_each(p.outline_json) chapter
                    WHERE p.id=? AND json_extract(p.state_json,'$.outline_confirmed')=1
                    AND json_extract(chapter.value,'$.id')=?)""", Boolean.class, project, section))
                throw fail(422, "请先确认目录并选择有效章节");
            var active = sql.queryForList("SELECT id,section_id,model FROM java_chapter_jobs WHERE project_id=? AND section_id=? AND status IN " + ACTIVE, project, section);
            String job;
            if (active.isEmpty()) {
                int used = sql.queryForObject("SELECT count(*) FROM java_chapter_quota WHERE state IN ('held','spent')", Integer.class);
                if (used >= limit) throw fail(402, "本地章节生成次数已用完或正在预留中");
                job = "j" + UUID.randomUUID().toString().replace("-", "");
                String snapshot = snapshot(sql, project);
                sql.update("INSERT INTO java_chapter_jobs(id,project_id,section_id,base_revision,model,snapshot) VALUES(?,?,?,?,?,?)",
                    job, project, section, rows.getFirst().get("material_revision"), requestedModel, snapshot);
                sql.update("INSERT INTO java_chapter_quota VALUES(?,'held')", job);
            } else {
                job = matchingJob(active.getFirst(), section, requestedModel);
            }
            sql.update("INSERT INTO java_chapter_requests VALUES(?,?,?)", project, key, job);
            return status(sql, project, section, job);
        });
    }

    private static String matchingJob(Map<String,Object> job, String section, String model) {
        if (!section.equals(job.get("section_id")) || !model.equals(((String) job.get("model")).strip()))
            throw fail(409, "已有任务的章节或模型与本次提交不同");
        return (String) job.get("id");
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
            SELECT id,original_name,kind,content_type,extraction_status,extraction_warning,
                   CASE WHEN kind='template' OR (confirmed=1 AND confirmation_origin='user')
                        THEN extracted_text ELSE '' END AS extracted_text,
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
            sql.update("UPDATE java_chapter_jobs SET status='running',attempt=?,deadline=unixepoch()+300 WHERE id=?", attempt, id);
            var row = sql.queryForMap("SELECT id,project_id,section_id,model,snapshot FROM java_chapter_jobs WHERE id=?", id);
            ObjectNode task = db.json.valueToTree(row);
            task.set("payload", db.object(task.remove("snapshot").asText()));
            task.put("attempt", attempt);
            return task;
        });
    }

    void heartbeat(String id, String attempt) {
        int updated = db.read.update("""
            UPDATE java_chapter_jobs SET deadline=unixepoch()+300
            WHERE id=? AND attempt=? AND status='running' AND deadline >= unixepoch()
            """, id, attempt);
        if (updated != 1) throw fail(409, "任务已结束或执行凭据失效");
    }

    private static void expire(JdbcTemplate sql) {
        sql.update("UPDATE java_chapter_jobs SET status='needs_review',error=? WHERE " + EXPIRED_LEASE, EXPIRED_MESSAGE);
    }

    ObjectNode cancel(String project, String section, String job, boolean releaseUncertain) {
        return db.write(sql -> {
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

    List<Map<String,Object>> active(String project) {
        return readJobStatus(() -> db.read.queryForList("""
            SELECT id,section_id,CASE WHEN %s THEN 'needs_review' ELSE status END AS status
            FROM java_chapter_jobs WHERE project_id=? AND status IN %s ORDER BY rowid
            """.formatted(EXPIRED_LEASE, ACTIVE), project));
    }

    ObjectNode get(String project, String section, String job) {
        return readJobStatus(() -> status(db.read, project, section, job));
    }

    private static <T> T readJobStatus(Supplier<T> query) {
        try {
            return query.get();
        } catch (DataAccessException ex) {
            if (ex.getMostSpecificCause() instanceof SQLiteException sqlite) {
                switch (sqlite.getResultCode()) {
                    case SQLITE_BUSY, SQLITE_BUSY_RECOVERY, SQLITE_BUSY_SNAPSHOT, SQLITE_BUSY_TIMEOUT,
                         SQLITE_LOCKED, SQLITE_LOCKED_SHAREDCACHE, SQLITE_LOCKED_VTAB ->
                        throw fail(503, "数据库正忙，请稍后重新查询章节任务");
                }
            }
            throw ex;
        }
    }

    private ObjectNode status(JdbcTemplate sql, String project, String section, String job) {
        var rows = sql.queryForList("""
            SELECT id,project_id,section_id,status,result,error AS error_message,
                   (%s) AS expired
            FROM java_chapter_jobs
            WHERE id=? AND project_id=? AND section_id=?""".formatted(EXPIRED_LEASE), job, project, section);
        if (rows.isEmpty()) throw fail(404, "章节任务不存在");
        ObjectNode value = db.json.valueToTree(rows.getFirst());
        // Polling observes a lease without taking a writer lock. Claim persists expired leases.
        if (value.remove("expired").asInt() == 1) {
            value.put("status", "needs_review");
            value.put("error_message", EXPIRED_MESSAGE);
        }
        value.set("result", db.object(value.path("result").asText()));
        value.put("step", value.path("status").asText());
        return value;
    }

    void finish(String id, String attempt, String receipt, String outcome, ObjectNode payload) {
        db.write(sql -> {
            var rows = sql.queryForList("SELECT id,project_id,section_id,status,receipt,receipt_hash,result,base_revision FROM java_chapter_jobs WHERE id=? AND attempt=?", id, attempt);
            if (rows.isEmpty()) throw fail(404, "任务不存在");
            var row = rows.getFirst();
            if ("cancelled".equals(row.get("status"))) return null;
            if (row.get("receipt") != null) {
                if (!receipt.equals(row.get("receipt")) || !outcome.equals(row.get("status")))
                    throw fail(409, "任务已收到其他回执");
                boolean samePayload = row.get("receipt_hash") == null
                    ? matchesLegacyReceipt(outcome, (String) row.get("result"), payload)
                    : receiptHash(payload).equals(row.get("receipt_hash"));
                if (!samePayload) throw fail(409, "相同回执编号对应的结果不同");
                return null;
            }
            if (!List.of("running","needs_review").contains(row.get("status"))) throw fail(409, "任务状态已变化");
            ObjectNode result = payload.deepCopy();
            String message = "";
            String quota = "held";
            switch (outcome) {
                case "completed" -> {
                    if (!result.path("content").isTextual() || result.path("content").asText().isBlank())
                        throw fail(422, "完成回执缺少正文");
                    boolean interrupted = result.path("generation_interrupted").booleanValue();
                    apply(sql, row, result, interrupted);
                    recordUsage(sql, (String) row.get("project_id"), result);
                    quota = interrupted || result.path("requires_student_input").asBoolean() ? "released" : "spent";
                }
                case "failed" -> {
                    quota = "released";
                    message = "生成未开始，本次预留次数已退回";
                }
                case "needs_review" -> {
                    recordUsage(sql, (String) row.get("project_id"), result);
                    message = "模型执行结果待核对，未重新生成";
                }
                default -> throw fail(422, "无效的回执状态");
            }
            sql.update("UPDATE java_chapter_quota SET state=? WHERE job_id=? AND state='held'", quota, id);
            sql.update("UPDATE java_chapter_jobs SET status=?,result=?,error=?,receipt=?,receipt_hash=?,snapshot='{}' WHERE id=?",
                outcome, result.toString(), message, receipt, receiptHash(payload), id);
            return null;
        });
    }

    private String receiptHash(ObjectNode payload) {
        try {
            byte[] bytes = db.json.writer().with(JsonNodeFeature.WRITE_PROPERTIES_SORTED).writeValueAsBytes(payload);
            return HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(bytes));
        } catch (JsonProcessingException | NoSuchAlgorithmException ex) {
            throw new IllegalStateException("无法校验任务回执", ex);
        }
    }

    private boolean matchesLegacyReceipt(String outcome, String raw, ObjectNode payload) {
        ObjectNode saved = db.object(raw);
        if (!"completed".equals(outcome)) return saved.equals(payload);
        // Older settlements kept only the public result. Compare the fields they retained verbatim.
        ObjectNode incoming = payload.deepCopy();
        incoming.remove("usage_events");
        var derived = saved.has("alternative_version_id")
            ? List.of("alternative_version_id", "conflict_status", "notice")
            : List.of("material_applied", "material_revision");
        saved.remove(derived);
        incoming.remove(derived);
        return saved.equals(incoming);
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

    private boolean generationInputsChanged(JdbcTemplate sql, String project, String job) {
        // Material reviews and the student's chat instructions can change without bumping material_revision.
        return sql.queryForObject("""
            WITH task AS (SELECT snapshot FROM java_chapter_jobs WHERE id=?), frozen AS (
                SELECT doc.value ->> '$.id' AS id, doc.value ->> '$.review_revision' AS revision
                FROM task, json_each(task.snapshot,'$.documents') doc WHERE doc.value ->> '$.confirmed'=1
            ), current AS (
                SELECT id,review_revision FROM documents WHERE project_id=? AND confirmed=1
                  AND (confirmation_origin='user' OR kind='template')
            ), recent AS (
                SELECT rowid AS seq,role,content FROM messages WHERE project_id=? ORDER BY rowid DESC LIMIT 200
            )
            SELECT EXISTS(SELECT * FROM frozen EXCEPT SELECT * FROM current)
                OR EXISTS(SELECT * FROM current EXCEPT SELECT * FROM frozen)
                OR (SELECT json_group_array(msg.value ->> '$.content' ORDER BY msg.key)
                    FROM task, json_each(task.snapshot,'$.messages') msg WHERE msg.value ->> '$.role'='user')
                   <> (SELECT json_group_array(content ORDER BY seq) FROM recent WHERE role='user')
            """, Boolean.class, job, project, project);
    }

    private void apply(JdbcTemplate sql, Map<String,Object> job, ObjectNode result, boolean interrupted) {
        String project = (String) job.get("project_id");
        String section = (String) job.get("section_id");
        var row = sql.queryForMap("SELECT material_revision,sections_json FROM projects WHERE id=?", project);
        int revision = ((Number)row.get("material_revision")).intValue();
        var sections = db.object((String) row.get("sections_json"));
        boolean conflict = revision != ((Number) job.get("base_revision")).intValue()
            || generationInputsChanged(sql, project, (String) job.get("id"));
        if (!interrupted && result.path("requires_student_input").asBoolean() && !sections.path(section).asText("").isBlank() && !conflict) return;
        String content = result.path("content").asText();
        // Store uses UTC timestamps at second precision for both versions and project listings.
        String savedAt = sql.queryForObject("SELECT strftime('%Y-%m-%dT%H:%M:%S+00:00','now')", String.class);
        String source = "ai_generated";
        if (interrupted || conflict || result.path("review_incomplete").asBoolean()) {
            result.put("alternative_version_id", (String)job.get("id"));
            result.put("conflict_status", "user_edit_preserved");
            if (interrupted) {
                source = "ai_generation_interrupted";
                result.put("notice", "起草中断，残稿已存入历史版本，本次预留已释放");
            } else {
                source = "ai_generated_alternative";
                result.put("notice", conflict ? "生成期间项目、材料或写作要求已更新，草稿已保存为备选版本。" : "草稿仍需核对，已保存为备选版本。");
            }
        } else {
            sections.put(section, content);
            sql.update("UPDATE projects SET sections_json=?,material_revision=material_revision+1,updated_at=? WHERE id=?",
                sections.toString(), savedAt, project);
            result.put("material_applied", true);
            result.put("material_revision", revision+1);
        }
        // The project update archives any unversioned prior text first, including same-second saves.
        sql.update("INSERT INTO section_versions(id,project_id,section_id,source,content,review_card_json,created_at) VALUES(?,?,?,?,?,?,?)",
            job.get("id"), project, section, source,
            content, result.path("review_card").isObject() ? result.get("review_card").toString() : "{}", savedAt);
    }

    static ResponseStatusException fail(int status, String message) {
        return new ResponseStatusException(HttpStatus.valueOf(status), message);
    }
}
