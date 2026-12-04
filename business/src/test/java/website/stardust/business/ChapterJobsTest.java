package website.stardust.business;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.web.server.ResponseStatusException;
import org.sqlite.SQLiteDataSource;
import org.junit.jupiter.api.io.TempDir;

import java.nio.file.Path;
import java.sql.DriverManager;
import java.time.Duration;

import static org.junit.jupiter.api.Assertions.*;

class ChapterJobsTest {
    @TempDir Path folder;

    private final ObjectMapper mapper = new ObjectMapper();
    private String url;
    private ProjectDatabase db;
    private ChapterJobs jobs;

    @BeforeEach
    void createWorkspace() throws Exception {
        url = "jdbc:sqlite:" + folder.resolve("agent.sqlite3");
        try (var connection = DriverManager.getConnection(url); var sql = connection.createStatement()) {
            sql.execute("""
                CREATE TABLE projects(id TEXT PRIMARY KEY,title,level,discipline,school,state_json,
                  sections_json,outline_json,diagrams_json,template_document_id,material_revision,updated_at)
                """);
            sql.execute("""
                INSERT INTO projects VALUES('project','试点','','','','{"outline_confirmed":true}',
                  '{}','[{"id":"six"},{"id":"seven"}]','[]',NULL,1,'')
                """);
            sql.execute("""
                CREATE TABLE documents(id,project_id,original_name,kind,content_type,extracted_text,extraction_status,
                  extraction_warning,low_confidence_count,review_revision,confirmation_origin,confirmed,created_at)
                """);
            sql.execute("CREATE TABLE chunks(project_id,document_id,content,source_ref)");
            sql.execute("CREATE TABLE messages(project_id,role,content)");
            sql.execute("""
                CREATE TABLE section_versions(id TEXT PRIMARY KEY,project_id,section_id,source,content,
                    review_card_json,created_at)
                """);
            sql.execute("""
                CREATE TABLE token_usages(id,project_id,task_type,model,prompt_tokens,completion_tokens,
                    total_tokens,latency_ms,key_fingerprint,created_at)
                """);
        }
        db = new ProjectDatabase(folder.toString(), mapper);
        jobs = new ChapterJobs(db, 2);
    }

    @Test
    void aFailedVersionWriteRollsBackSettlementAndTheSameReceiptSurvivesRestart() throws Exception {
        try (var connection = DriverManager.getConnection(url); var sql = connection.createStatement()) {
            sql.execute("""
                CREATE TRIGGER interrupted_commit BEFORE INSERT ON section_versions
                BEGIN SELECT RAISE(ABORT,'simulated failure'); END
                """);
        }
        String id = jobs.submit("project","six","click","local").path("id").asText();
        String attempt = jobs.claim().path("attempt").asText();
        var draft = mapper.createObjectNode().put("content","章节正文");
        assertThrows(org.springframework.dao.DataAccessException.class,
            () -> jobs.finish(id, attempt, "ack", "completed", draft.deepCopy()));
        assertEquals(1, jobs.quota().get("held"));
        assertEquals("running", jobs.get("project","six",id).path("status").asText());

        try (var connection = DriverManager.getConnection(url); var sql = connection.createStatement()) {
            sql.execute("DROP TRIGGER interrupted_commit");
        }
        var recovered = new ChapterJobs(new ProjectDatabase(folder.toString(), mapper), 1);
        recovered.finish(id, attempt, "ack", "completed", draft.deepCopy());
        recovered.finish(id, attempt, "ack", "completed", draft.deepCopy());
        assertEquals(1, recovered.quota().get("spent"));
        assertEquals(0, recovered.quota().get("held"));
        assertEquals(2, recovered.get("project","six",id).path("result").path("material_revision").asInt());
    }

    private static void assertConflict(Runnable operation) {
        var error = assertThrows(ResponseStatusException.class, operation::run);
        assertEquals(409, error.getStatusCode().value());
    }

    @Test
    void requestKeysBindTheChapterAndModelEvenAfterTheJobEnds() {
        String id = jobs.submit("project", "six", "click", " local ").get("id").asText();
        assertEquals(id, jobs.submit("project", "six", "alias", "local").get("id").asText());
        assertConflict(() -> jobs.submit("project", "six", "click", "different"));
        assertConflict(() -> jobs.submit("project", "seven", "click", "local"));
        assertConflict(() -> jobs.submit("project", "six", "other", "different"));
        assertEquals(1, jobs.quota().get("held"));
        jobs.cancel("project", "six", id, false);
        assertEquals("cancelled", jobs.submit("project", "six", "alias", "local").get("status").asText());
        assertNotEquals(id, jobs.submit("project", "six", "other", "different").get("id").asText());
    }

    @Test
    void expiredHeartbeatCannotReviveTheJobBeforeOrAfterAPoll() {
        String id = jobs.submit("project", "six", "click", "local").get("id").asText();
        String attempt = jobs.claim().get("attempt").asText();
        jobs.heartbeat(id, attempt);
        db.read.update("UPDATE java_chapter_jobs SET deadline=0 WHERE id=?", id);
        assertConflict(() -> jobs.heartbeat(id, attempt));
        assertEquals("needs_review", jobs.get("project", "six", id).get("step").asText());
        assertConflict(() -> jobs.heartbeat(id, attempt));
        assertConflict(() -> jobs.cancel("project", "six", id, false));
        assertEquals("cancelled", jobs.cancel("project", "six", id, true).get("status").asText());

        jobs.finish(id, attempt, "late", "completed", mapper.createObjectNode().put("content", "晚到正文"));
        assertEquals(0, jobs.quota().get("spent"));
        assertEquals(0, jobs.quota().get("held"));
    }

    @Test
    void originalWorkerCanDeliverAfterLeaseExpires() {
        String id = jobs.submit("project", "six", "click", "local").get("id").asText();
        String attempt = jobs.claim().get("attempt").asText();
        db.read.update("UPDATE java_chapter_jobs SET deadline=0 WHERE id=?", id);
        assertNull(jobs.claim());
        assertEquals("needs_review", db.read.queryForObject("SELECT status FROM java_chapter_jobs", String.class));
        jobs.finish(id, attempt, "late", "completed", mapper.createObjectNode().put("content", "恢复正文"));
        assertEquals("completed", jobs.get("project", "six", id).get("status").asText());
        assertEquals(1, jobs.quota().get("spent"));
    }

    @Test
    void pollsCanReadPendingAndExpiredJobsWhileAnotherConnectionOwnsTheWriteLock() throws Exception {
        String running = jobs.submit("project", "six", "first", "local").get("id").asText();
        String pending = jobs.submit("project", "seven", "second", "local").get("id").asText();
        jobs.claim();
        db.read.update("UPDATE java_chapter_jobs SET deadline=0 WHERE id=?", running);
        try (var connection = DriverManager.getConnection(url); var sql = connection.createStatement()) {
            sql.execute("BEGIN IMMEDIATE");
            assertTimeoutPreemptively(Duration.ofSeconds(3), () -> {
                assertEquals("pending", jobs.get("project", "seven", pending).get("status").asText());
                var expired = jobs.get("project", "six", running);
                assertEquals("needs_review", expired.get("status").asText());
                assertFalse(expired.get("error_message").asText().isBlank());
                assertFalse(expired.has("expired"));
                var missing = assertThrows(ResponseStatusException.class, () -> jobs.get("project", "seven", running));
                assertEquals(404, missing.getStatusCode().value());
            });
        }
        assertEquals(2, jobs.quota().get("held"));
    }

    @Test
    void anExclusiveDatabaseLockReturnsARetryableStatus() throws Exception {
        String job = jobs.submit("project", "six", "click", "local").get("id").asText();
        ((SQLiteDataSource) db.read.getDataSource()).setBusyTimeout(50);
        try (var connection = DriverManager.getConnection(url); var sql = connection.createStatement()) {
            sql.execute("BEGIN EXCLUSIVE");
            var error = assertThrows(ResponseStatusException.class, () -> jobs.get("project", "six", job));
            assertEquals(503, error.getStatusCode().value());
        }
        assertEquals("pending", jobs.get("project", "six", job).get("status").asText());
    }

    @Test
    void receiptsBindOriginalOutcomeAndPayloadIncludingUsageAcrossRestarts() throws Exception {
        String id = jobs.submit("project", "six", "click", "local").get("id").asText();
        String attempt = jobs.claim().get("attempt").asText();
        ObjectNode draft = (ObjectNode) mapper.readTree("""
            {"content":"正文","usage_events":[{"model":"local","total_tokens":7}],"review_card":{"a":1,"b":2}}
            """);
        jobs.finish(id, attempt, "ack", "completed", draft);
        ChapterJobs restarted = new ChapterJobs(new ProjectDatabase(folder.toString(), mapper), 2);
        ObjectNode reordered = (ObjectNode) mapper.readTree("""
            {"review_card":{"b":2,"a":1},"usage_events":[{"total_tokens":7,"model":"local"}],"content":"正文"}
            """);
        restarted.finish(id, attempt, "ack", "completed", reordered);
        assertConflict(() -> restarted.finish(id, attempt, "ack", "failed", draft));
        assertConflict(() -> restarted.finish(id, attempt, "ack", "completed", draft.deepCopy().put("content", "不同正文")));
        ((ObjectNode) draft.get("usage_events").get(0)).put("total_tokens", 8);
        assertConflict(() -> restarted.finish(id, attempt, "ack", "completed", draft));
        assertEquals(7, db.read.queryForObject("SELECT sum(total_tokens) FROM token_usages", Integer.class));
        assertEquals(1, db.read.queryForObject("SELECT count(*) FROM section_versions", Integer.class));
        assertEquals(1, restarted.quota().get("spent"));
    }

    @Test
    void needsReviewRecordsKnownUsageAtomicallyAndKeepsTheQuotaHeldOnReplay() throws Exception {
        String id = jobs.submit("project", "six", "click", "local").get("id").asText();
        String attempt = jobs.claim().get("attempt").asText();
        ObjectNode payload = (ObjectNode) mapper.readTree("""
            {"content":"","usage":{"grand_total_tokens":13},"usage_events":[
              {"task_type":"draft","model":"local","prompt_tokens":8,"completion_tokens":5,"total_tokens":13,
               "latency_ms":24,"created_at":"2026-12-04T09:00:00+00:00"}]}
            """);
        db.read.execute("""
            CREATE TRIGGER interrupt_receipt BEFORE UPDATE OF receipt ON java_chapter_jobs
            BEGIN SELECT RAISE(ABORT,'simulated receipt failure'); END
            """);
        assertThrows(org.springframework.dao.DataAccessException.class,
            () -> jobs.finish(id, attempt, "ack", "needs_review", payload));
        assertEquals(0, db.read.queryForObject("SELECT count(*) FROM token_usages", Integer.class));
        assertEquals("running", jobs.get("project", "six", id).get("status").asText());
        db.read.execute("DROP TRIGGER interrupt_receipt");

        jobs.finish(id, attempt, "ack", "needs_review", payload);
        var restarted = new ChapterJobs(new ProjectDatabase(folder.toString(), mapper), 2);
        restarted.finish(id, attempt, "ack", "needs_review", payload);
        var job = restarted.get("project", "six", id);
        assertEquals("needs_review", job.get("status").asText());
        assertEquals(1, restarted.quota().get("held"));
        assertEquals(0, restarted.quota().get("spent"));
        assertEquals(0, db.read.queryForObject("SELECT count(*) FROM section_versions", Integer.class));
        var usage = db.read.queryForMap("SELECT project_id,task_type,total_tokens FROM token_usages");
        assertEquals("project", usage.get("project_id"));
        assertEquals("draft", usage.get("task_type"));
        assertEquals(13, usage.get("total_tokens"));
        assertEquals(13, job.path("result").path("usage").path("grand_total_tokens").asInt());
        assertFalse(job.path("result").has("usage_events"));
    }

    @Test
    void preUpgradeReceiptCanBeRedeliveredAndVerifiableConflictsAreRejected() {
        String id = jobs.submit("project", "six", "click", "local").get("id").asText();
        String attempt = jobs.claim().get("attempt").asText();
        var draft = mapper.createObjectNode().put("content", "旧版本草稿");
        draft.putArray("usage_events");
        jobs.finish(id, attempt, "old", "completed", draft);
        db.read.execute("ALTER TABLE java_chapter_jobs DROP COLUMN receipt_hash");
        var upgraded = new ChapterJobs(new ProjectDatabase(folder.toString(), mapper), 2);
        upgraded.finish(id, attempt, "old", "completed", draft);
        assertConflict(() -> upgraded.finish(id, attempt, "old", "failed", draft));
        assertConflict(() -> upgraded.finish(id, attempt, "old", "completed", draft.deepCopy().put("content", "不同正文")));
        assertEquals(id, upgraded.submit("project", "six", "click", "local").get("id").asText());
        assertEquals(1, upgraded.quota().get("spent"));
    }
}
