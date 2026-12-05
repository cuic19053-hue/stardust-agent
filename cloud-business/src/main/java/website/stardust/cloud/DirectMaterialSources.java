package website.stardust.cloud;

import com.fasterxml.jackson.core.io.NumberOutput;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.JsonNodeFactory;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.math.BigDecimal;
import java.math.MathContext;
import java.math.RoundingMode;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.HexFormat;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Set;
import java.util.regex.Pattern;

/** Local equivalents of proposal.materials' source fingerprints and requirement resolution. */
public final class DirectMaterialSources {
    private DirectMaterialSources() {}

    private static final JsonNodeFactory JSON = JsonNodeFactory.instance;
    private static final List<String> PRIORITY = List.of("official", "user", "material", "example", "default");
    private static final List<String> LABELS = List.of("适用的正式要求", "用户明确要求", "材料类型规则", "参考示例", "默认样式");
    private static final Set<String> PLAN_KEYS = Set.of("problem", "target_user", "method", "goal", "expected_output", "duration", "constraints");
    // Iteration order matches sorted(FACT_KEYS | PLAN_KEYS), including for JSON consumers displaying these fields.
    private static final List<String> CONTEXT_KEYS = List.of("advisor_name", "budget", "constraints", "duration",
            "expected_output", "foundation", "goal", "leader_name", "method", "problem", "project_name", "target_user", "team");
    private static final Set<String> RULE_FIELDS = Set.of("key", "value", "source_kind", "source", "scope", "confirmed", "applicable");
    private static final Pattern RULE_KEY = Pattern.compile("(?U)[\\w.-]+");
    private static final Pattern STRIP = Pattern.compile("(?U)\\A[\\s\\x1c-\\x1f]+|[\\s\\x1c-\\x1f]+\\z");

    /** First ten digest bytes of Python json.dumps(value, ensure_ascii=False, sort_keys=True). */
    public static String digest(JsonNode value) {
        StringBuilder json = new StringBuilder();
        appendJson(json, value);
        try {
            byte[] hash = MessageDigest.getInstance("SHA-256").digest(json.toString().getBytes(StandardCharsets.UTF_8));
            return HexFormat.of().formatHex(hash, 0, 10);
        } catch (NoSuchAlgorithmException impossible) {
            throw new IllegalStateException(impossible);
        }
    }

    private static int compareCodePoints(String left, String right) {
        int i = 0, j = 0;
        while (i < left.length() && j < right.length()) {
            int a = left.codePointAt(i), b = right.codePointAt(j);
            if (a != b) return Integer.compare(a, b);
            i += Character.charCount(a);
            j += Character.charCount(b);
        }
        return Integer.compare(left.length() - i, right.length() - j);
    }

    private static void appendJson(StringBuilder out, JsonNode value) {
        if (value == null || value.isNull() || value.isMissingNode()) {
            out.append("null");
        } else if (value.isObject()) {
            out.append('{');
            var keys = new ArrayList<String>(value.size());
            value.fieldNames().forEachRemaining(keys::add);
            keys.sort(DirectMaterialSources::compareCodePoints);
            for (int i = 0; i < keys.size(); i++) {
                if (i > 0) out.append(", ");
                String key = keys.get(i);
                quote(out, key);
                out.append(": ");
                appendJson(out, value.get(key));
            }
            out.append('}');
        } else if (value.isArray()) {
            out.append('[');
            for (int i = 0; i < value.size(); i++) {
                if (i > 0) out.append(", ");
                appendJson(out, value.get(i));
            }
            out.append(']');
        } else if (value.isTextual()) {
            quote(out, value.textValue());
        } else if (value.isFloatingPointNumber()) {
            out.append(pythonFloat(value.doubleValue()));
        } else if (value.isIntegralNumber() || value.isBoolean()) {
            out.append(value.asText());
        } else {
            throw new IllegalArgumentException("Expected a JSON value");
        }
    }

    private static void quote(StringBuilder out, String text) {
        out.append('"');
        for (int i = 0; i < text.length();) {
            int c = text.codePointAt(i);
            i += Character.charCount(c);
            switch (c) {
                case '"' -> out.append("\\\"");
                case '\\' -> out.append("\\\\");
                case '\b' -> out.append("\\b");
                case '\f' -> out.append("\\f");
                case '\n' -> out.append("\\n");
                case '\r' -> out.append("\\r");
                case '\t' -> out.append("\\t");
                default -> {
                    if (c < 32) out.append("\\u").append(HexFormat.of().toHexDigits((short) c));
                    else if (c >= Character.MIN_SURROGATE && c <= Character.MAX_SURROGATE)
                        throw new IllegalArgumentException("Unpaired surrogate cannot be encoded as UTF-8");
                    else out.appendCodePoint(c);
                }
            }
        }
        out.append('"');
    }

    private static String pythonFloat(double value) {
        if (value == 0 || !Double.isFinite(value)) return Double.toString(value);
        // Schubfach supplies shortest round-tripping digits on Java 17 as well as newer JDKs.
        BigDecimal digits = new BigDecimal(NumberOutput.toString(value, true)).stripTrailingZeros();
        if (digits.precision() == 2 && Math.abs(value) < Double.MIN_NORMAL) {
            // Java prefers at least two significant digits for tiny subnormals (4.9E-324);
            // Python uses one digit when it already round-trips (5e-324).
            BigDecimal one = new BigDecimal(value).round(new MathContext(1, RoundingMode.HALF_EVEN));
            if (one.doubleValue() == value) digits = one.stripTrailingZeros();
        }
        int exponent = digits.precision() - digits.scale() - 1;
        if (exponent >= -4 && exponent < 16)
            return digits.toPlainString() + (digits.scale() <= 0 ? ".0" : "");
        int magnitude = Math.abs(exponent);
        return digits.movePointLeft(exponent).stripTrailingZeros().toPlainString()
                + (exponent < 0 ? "e-" : "e+") + (magnitude < 10 ? "0" : "") + magnitude;
    }

    private static String field(JsonNode row, String name, int min, int max) {
        String text = row.path(name).textValue();
        if (text == null) return null;
        int length = text.codePointCount(0, text.length());
        return length >= min && length <= max ? text : null;
    }

    /** Pydantic bool accepts 0/1 and these strings in stored rules. Missing flags default to false. */
    private static Boolean flag(JsonNode value) {
        if (value == null) return false;
        if (value.isBoolean()) return value.booleanValue();
        if (value.isNumber()) {
            if (value.doubleValue() == 0) return false;
            if (value.doubleValue() == 1) return true;
        }
        if (!value.isTextual()) return null;
        return switch (value.textValue().toLowerCase(Locale.ROOT)) {
            case "0", "off", "f", "false", "n", "no" -> false;
            case "1", "on", "t", "true", "y", "yes" -> true;
            default -> null;
        };
    }

    static ObjectNode storedRule(JsonNode row) {
        if (!row.isObject()) return null;
        for (var entry : row.properties())
            if (!RULE_FIELDS.contains(entry.getKey())) return null;
        String key = field(row, "key", 1, 80);
        String value = field(row, "value", 1, 1000);
        String source = field(row, "source", 1, 500);
        String kind = row.path("source_kind").asText("");
        String scope = row.has("scope") ? field(row, "scope", 0, 300) : "";
        Boolean confirmed = flag(row.get("confirmed")), applicable = flag(row.get("applicable"));
        if (key == null || !RULE_KEY.matcher(key).matches() || value == null || source == null
                || !PRIORITY.contains(kind) || scope == null || confirmed == null || applicable == null) return null;
        return JSON.objectNode().put("key", key).put("value", value).put("source_kind", kind).put("source", source)
                .put("scope", scope).put("confirmed", confirmed).put("applicable", applicable);
    }

    private static String stripped(JsonNode text) {
        return STRIP.matcher(text.textValue()).replaceAll("");
    }

    public static ObjectNode requirements(JsonNode project) {
        ObjectNode result = JSON.objectNode();
        LABELS.forEach(result.putArray("priority")::add);
        ObjectNode effective = result.putObject("effective");
        ArrayNode conflicts = result.putArray("conflicts"), pending = result.putArray("pending");
        var groups = new LinkedHashMap<String, List<ObjectNode>>();
        for (JsonNode raw : project.at("/state/_material_requirements")) {
            ObjectNode rule = storedRule(raw);
            if (rule == null) {
                pending.addObject().put("invalid", true).put("message", "旧要求格式需重新确认");
            } else if (!rule.get("confirmed").booleanValue() || !rule.get("applicable").booleanValue()
                    || ("official".equals(rule.get("source_kind").textValue()) && stripped(rule.get("scope")).isEmpty())) {
                pending.add(rule);
            } else {
                groups.computeIfAbsent(rule.get("key").textValue(), unused -> new ArrayList<>()).add(rule);
            }
        }
        groups.forEach((key, items) -> {
            items.sort(Comparator.comparingInt(rule -> PRIORITY.indexOf(rule.get("source_kind").textValue())));
            ObjectNode first = items.get(0);
            String selected = stripped(first.get("value"));
            boolean conflict = false, tied = false;
            for (ObjectNode candidate : items) {
                if (!stripped(candidate.get("value")).equals(selected)) {
                    conflict = true;
                    if (candidate.get("source_kind").equals(first.get("source_kind"))) tied = true;
                }
            }
            if (!tied) effective.set(key, first);
            if (conflict) {
                ObjectNode entry = conflicts.addObject().put("key", key).put("status", tied ? "needs_confirmation" : "priority_applied");
                entry.putArray("candidates").addAll(items);
                entry.set("selected", tied ? JSON.nullNode() : first);
            }
        });
        return result;
    }

    private static ObjectNode values(JsonNode state) {
        ObjectNode result = JSON.objectNode();
        for (String key : CONTEXT_KEYS) {
            JsonNode value = state.get(key);
            if (value != null && !value.isNull() && !"".equals(value.textValue())) result.set(key, value);
        }
        if (state.get("confirmed_facts") instanceof ObjectNode confirmed) result.setAll(confirmed);
        return result;
    }

    private static ObjectNode planned(JsonNode state, ObjectNode values) {
        ObjectNode result = JSON.objectNode();
        values.properties().forEach(e -> {
            if (PLAN_KEYS.contains(e.getKey())) result.set(e.getKey(), e.getValue());
        });
        if (state.get("planned_items") instanceof ObjectNode plans) result.setAll(plans);
        return result;
    }

    public static ObjectNode planned(JsonNode project) {
        JsonNode state = project.path("state");
        return planned(state, values(state));
    }

    private static boolean truthy(JsonNode value) {
        if (value == null || value.isNull()) return false;
        if (value.isBoolean()) return value.booleanValue();
        if (value.isNumber()) return value.doubleValue() != 0;
        if (value.isTextual()) return !value.textValue().isEmpty();
        return !value.isEmpty();
    }

    private static ObjectNode facts(JsonNode project, ObjectNode values, ObjectNode plans) {
        ObjectNode facts = values.deepCopy();
        plans.fieldNames().forEachRemaining(facts::remove);
        for (String key : List.of("title", "school", "level", "discipline")) {
            JsonNode value = project.get(key);
            if (truthy(value)) facts.set(key, value);
        }
        return facts;
    }

    public static ObjectNode facts(JsonNode project) {
        JsonNode state = project.path("state");
        ObjectNode values = values(state);
        return facts(project, values, planned(state, values));
    }

    public static ObjectNode sources(JsonNode project) {
        JsonNode state = project.path("state");
        ObjectNode values = values(state), plans = planned(state, values);
        ObjectNode all = facts(project, values, plans).setAll(plans);
        ObjectNode result = JSON.objectNode();
        all.properties().forEach(e -> result.put("fact:" + e.getKey(), digest(e.getValue())));

        ObjectNode resolved = requirements(project);
        ObjectNode inputs = JSON.objectNode().set("effective", resolved.get("effective"));
        ArrayNode unresolved = inputs.putArray("unresolved");
        for (JsonNode conflict : resolved.get("conflicts"))
            if ("needs_confirmation".equals(conflict.get("status").textValue())) unresolved.add(conflict);
        result.put("requirements", digest(inputs));
        result.put("outline", digest(project.path("outline").isMissingNode() ? JSON.arrayNode() : project.get("outline")));
        result.put("template", digest(project.get("template_document_id")));
        for (String key : List.of("references", "official_sources", "skill_id", "_material_sources"))
            result.put(key, digest(state.get(key)));
        project.path("sections").properties().forEach(e -> result.put("section:" + e.getKey(), digest(e.getValue())));
        for (JsonNode diagram : project.path("diagrams")) {
            ObjectNode content = diagram.deepCopy();
            content.remove("preview_url");
            result.put("diagram:" + diagram.required("id").asText(), digest(content));
        }
        for (JsonNode plan : state.path("_material_plans"))
            result.put("plan:" + plan.required("id").asText(), digest(plan));
        return result;
    }
}
