package website.stardust.business;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.datasource.SingleConnectionDataSource;
import org.springframework.stereotype.Component;
import org.sqlite.SQLiteConfig;
import org.sqlite.SQLiteDataSource;

import java.nio.file.Files;
import java.nio.file.Path;
import java.sql.SQLException;
import java.util.function.Function;

@Component
final class ProjectDatabase {
    private final SQLiteDataSource source;
    final JdbcTemplate read;
    final ObjectMapper json;

    ProjectDatabase(@Value("${PROPOSAL_AGENT_DATA_DIR}") String folder, ObjectMapper json) {
        Path database = Path.of(folder, "agent.sqlite3").toAbsolutePath();
        if (!Files.isRegularFile(database)) throw new IllegalStateException("请先初始化本地项目数据库");
        var config = new SQLiteConfig();
        config.enforceForeignKeys(true);
        config.setBusyTimeout(15000);
        config.setTransactionMode(SQLiteConfig.TransactionMode.IMMEDIATE);
        source = new SQLiteDataSource(config);
        source.setUrl("jdbc:sqlite:" + database);
        read = new JdbcTemplate(source);
        this.json = json;
    }

    // BEGIN IMMEDIATE acquires the writer lock before quota and version checks.
    <T> T write(Function<JdbcTemplate, T> operation) {
        try (var connection = source.getConnection()) {
            connection.setAutoCommit(false);
            try {
                var jdbc = new JdbcTemplate(new SingleConnectionDataSource(connection, true));
                T result = operation.apply(jdbc);
                connection.commit();
                return result;
            } catch (RuntimeException ex) {
                connection.rollback();
                throw ex;
            }
        } catch (SQLException ex) {
            throw new IllegalStateException("本地项目数据库暂不可用", ex);
        }
    }

    ObjectNode object(String raw) {
        try {
            return (ObjectNode) json.readTree(raw);
        } catch (Exception ex) {
            throw new IllegalStateException("无法读取任务数据", ex);
        }
    }
}
