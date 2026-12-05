package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.Set;
import org.springframework.http.HttpStatus;
import org.springframework.web.server.ResponseStatusException;

final class CloudTasksInput {
    static final String ID = "[a-f0-9]{32}";
    private CloudTasksInput() {}

    static void require(boolean condition) {
        if (!condition) throw new ResponseStatusException(HttpStatus.UNPROCESSABLE_ENTITY, "Invalid task arguments");
    }

    static ObjectNode fields(JsonNode value, String... names) {
        require(value != null && value.isObject());
        var allowed = Set.of(names);
        value.fieldNames().forEachRemaining(k -> require(allowed.contains(k)));
        return (ObjectNode) value;
    }

    static String text(JsonNode value, String key, int min, int max) {
        JsonNode node = value.path(key);
        require(node.isTextual());
        String s = node.textValue();
        require(s.length() >= min && s.codePointCount(0, s.length()) <= max);
        return s;
    }

    static String match(JsonNode value, String key, String pattern) {
        String s = text(value, key, 1, 250);
        require(s.matches(pattern));
        return s;
    }

    static long number(JsonNode value, String key, long min) {
        JsonNode n = value.path(key);
        require(n.isIntegralNumber() && n.canConvertToLong() && n.longValue() >= min);
        return n.longValue();
    }
}
