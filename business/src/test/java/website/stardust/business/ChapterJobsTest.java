package website.stardust.business;

import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

import java.nio.file.Path;
import java.sql.DriverManager;

import static org.junit.jupiter.api.Assertions.*;

class ChapterJobsTest {
    @TempDir Path folder;

    @Test
    void aFailedVersionWriteRollsBackSettlementAndTheSameReceiptSurvivesRestart() throws Exception {
        String url = "jdbc:sqlite:" + folder.resolve("agent.sqlite3");
        try (var connection = DriverManager.getConnection(url); var sql = connection.createStatement()) {
            sql.execute("""
                CREATE TABLE projects(id TEXT PRIMARY KEY,title,level,discipline,school,state_json,
                  sections_json,outline_json,diagrams_json,template_document_id,material_revision,updated_at)
                """);
            sql.execute("""
                INSERT INTO projects VALUES('project','试点','','','','{"outline_confirmed":true}',
                  '{}','[{"id":"six"}]','[]',NULL,1,'')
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
                CREATE TRIGGER interrupted_commit BEFORE INSERT ON section_versions
                BEGIN SELECT RAISE(ABORT,'simulated failure'); END
                """);
        }
        var mapper = new ObjectMapper();
        var jobs = new ChapterJobs(new ProjectDatabase(folder.toString(), mapper), 1);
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
}
