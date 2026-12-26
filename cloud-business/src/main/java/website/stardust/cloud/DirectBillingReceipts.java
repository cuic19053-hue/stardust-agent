package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.math.BigDecimal;
import java.math.BigInteger;
import java.math.RoundingMode;
import java.util.*;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.stereotype.Component;
import static com.fasterxml.jackson.databind.node.JsonNodeFactory.instance;

@Component
@ConditionalOnProperty(name="stardust.direct-workbench", havingValue="true")
class DirectBillingReceipts {
    static final String REQUEST_ID = "(?:o2x1_|o90v1_|m12_)?[a-f0-9]{32}";
    private static final List<String> FIELDS = List.of("input_tokens","output_tokens","cache_read_tokens","image_output_tokens",
            "image_input_tokens","image_count","input_cost","output_cost","cache_read_cost","total_cost","actual_cost");
    private final DirectBillingProvider provider;

    DirectBillingReceipts(DirectBillingProvider provider) { this.provider = provider; }

    ObjectNode inspect(String request, long key) {
        return inspect(request,key,5);
    }

    ObjectNode inspect(String request, long key, int maxPages) {
        if (!request.matches(REQUEST_ID) || key <= 0) throw new IllegalArgumentException();
        long started = System.nanoTime();
        int scanned = 0, total = -1;
        var rows = new ArrayList<JsonNode>();
        var ids = new HashSet<String>();
        BigInteger previous = BigInteger.ZERO;
        for (int pass = 0; pass < 2; pass++) {
            for (int page = 1; page == 1 || (page - 1) * 1000 < total; page++) {
                if (System.nanoTime() - started >= 20_000_000_000L) return incomplete(scanned);
                JsonNode data = provider.read("/api/v1/usage?page=" + page + "&page_size=1000&api_key_id=" + key + "&sort_by=id&sort_order=asc");
                scanned++;
                JsonNode items = data.path("items");
                if (!items.isArray()) throw DirectBillingProvider.unavailable();
                if (!data.path("total").isIntegralNumber() || !data.get("total").canConvertToInt()
                        || !data.path("page").isIntegralNumber() || data.get("page").longValue() != page
                        || !data.path("page_size").isIntegralNumber() || data.get("page_size").longValue() != 1000)
                    return incomplete(scanned);
                if (total < 0) total = data.get("total").intValue();
                int offset = (page - 1) * 1000;
                if (total != data.get("total").intValue() || total < 0 || total > 1000 * maxPages || items.size() != Math.min(1000,total-offset))
                    return incomplete(scanned);
                for (JsonNode item : items) {
                    String id = item.path("id").asText("");
                    if (pass == 1) {
                        if (!item.equals(rows.get(offset++))) return incomplete(scanned);
                        continue;
                    }
                    if (item.path("id").isBoolean() || !id.matches("[a-zA-Z0-9_-]{1,128}") || !ids.add(id))
                        return incomplete(scanned);
                    if (total > 1000) {
                        if (!id.matches("[0-9]+")) return incomplete(scanned);
                        BigInteger next = new BigInteger(id);
                        if (next.compareTo(previous) <= 0) return incomplete(scanned);
                        previous = next;
                    }
                    rows.add(item);
                }
            }
            if (total <= 1000) break;
        }
        var matches = rows.stream().filter(r -> ("StardustWorkbench/" + request).equals(r.path("user_agent").asText())).toList();
        if (matches.isEmpty()) return status("receipt_not_found").put("pages_scanned",scanned);
        if (matches.size() > 1) return status("ambiguous_receipts").put("match_count", matches.size());
        JsonNode row = matches.get(0);
        if (!row.path("api_key_id").isIntegralNumber() || !row.get("api_key_id").canConvertToLong()
                || row.get("api_key_id").longValue() != key) return status("ownership_mismatch");
        String model = row.path("model").asText("");
        if (!Set.of("deepseek-v4-flash", "deepseek-v4.1-flash", "gpt-image-2").contains(model)) return status("unsupported_model");
        ObjectNode result = instance.objectNode().put("model", model);
        ObjectNode sample = result.putObject("numeric_usage");
        for (String field : FIELDS) {
            try {
                BigDecimal value = number(row, field);
                if (value.compareTo(BigDecimal.TEN.pow(15)) <= 0) sample.put(field,value.toString());
            } catch (IllegalArgumentException ignored) { }
        }
        try {
            long micro = charge(row, model, request);
            return result.put("status","confirmed").put("actual_micro_cny",micro).put("provider_request_id",row.path("id").asText());
        } catch (IllegalArgumentException | ArithmeticException e) { return result.put("status","invalid_receipt_pricing"); }
    }

    private static ObjectNode incomplete(int pages) { return status("incomplete_scan").put("pages_scanned",pages); }
    private static ObjectNode status(String status) { return instance.objectNode().put("status",status); }

    private static BigDecimal number(JsonNode row, String field) {
        BigDecimal value = new BigDecimal(row.path(field).asText(""));
        if (value.signum() < 0 || value.precision() > 128 || Math.abs((long)value.scale()) > 128)
            throw new IllegalArgumentException();
        return value;
    }
    private static long count(JsonNode row, String field) {
        JsonNode n = row.path(field);
        if (!n.isIntegralNumber() || !n.canConvertToLong() || n.longValue() < 0) throw new IllegalArgumentException();
        return n.longValue();
    }

    static long charge(JsonNode row,String model,String request) {
        BigDecimal micro;
        if (request.startsWith("o2x1_") || request.startsWith("o90v1_")) {
            long input = count(row,"input_tokens"), output = count(row,"output_tokens");
            if ("gpt-image-2".equals(model)) {
                if (output <= 0 || count(row,"image_output_tokens") != output || count(row,"image_count") != 1
                        || row.has("image_input_tokens") && count(row,"image_input_tokens") != 0
                        || row.has("cache_read_tokens") && count(row,"cache_read_tokens") != 0) throw new IllegalArgumentException();
                micro = BigDecimal.valueOf(input).multiply(BigDecimal.valueOf(5))
                        .add(BigDecimal.valueOf(output).multiply(BigDecimal.valueOf(30))).multiply(new BigDecimal("6.705025"));
            } else if ("deepseek-v4-flash".equals(model) || "deepseek-v4.1-flash".equals(model)) {
                micro = flash(row, input, output, count(row,"cache_read_tokens"));
            } else throw new IllegalArgumentException();
            micro = micro.multiply(request.startsWith("o2x1_") ? BigDecimal.valueOf(2) : new BigDecimal("0.9"));
        } else {
            micro = number(row,"actual_cost").movePointRight(6).multiply(BigDecimal.valueOf(request.startsWith("m12_") ? 12 : 3));
        }
        return micro.setScale(0, RoundingMode.CEILING).longValueExact();
    }

    private static BigDecimal flash(JsonNode row,long input,long output,long cached) {
        List<String> fields = List.of("input_cost","output_cost","cache_read_cost","total_cost");
        for (int factor : List.of(1,2)) {
            var a = BigDecimal.valueOf(input).multiply(BigDecimal.valueOf(factor));
            var b = BigDecimal.valueOf(output).multiply(BigDecimal.valueOf(4L * factor));
            var c = BigDecimal.valueOf(cached).multiply(BigDecimal.valueOf(2L * factor,2));
            var total = a.add(b).add(c);
            var costs = List.of(a,b,c,total);
            boolean matches = true;
            for (int i=0; i<fields.size(); i++) {
                if (number(row,fields.get(i)).subtract(costs.get(i).movePointLeft(6)).abs().compareTo(new BigDecimal("0.0000000001")) > 0)
                    matches = false;
            }
            if (matches) return total;
        }
        throw new IllegalArgumentException();
    }
}
