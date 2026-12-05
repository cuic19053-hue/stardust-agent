package website.stardust.cloud;

import com.fasterxml.jackson.databind.JsonNode;
import java.net.Proxy;
import java.time.Duration;
import java.util.List;
import org.springframework.ai.deepseek.api.DeepSeekApi;
import org.springframework.ai.deepseek.api.DeepSeekApi.ChatCompletionMessage;
import org.springframework.ai.deepseek.api.DeepSeekApi.ChatCompletionRequest;
import org.springframework.ai.deepseek.api.ResponseFormat;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.HttpStatus;
import org.springframework.http.client.SimpleClientHttpRequestFactory;
import org.springframework.stereotype.Component;
import org.springframework.web.client.RestClient;
import org.springframework.web.server.ResponseStatusException;

/** The transport has no credentials. The authenticated owner's key exists only on the per-call API client. */
@Component
@ConditionalOnProperty(name = "stardust.direct-workbench", havingValue = "true")
class DeepSeekMaterialChat {
    private final RestClient.Builder transport;

    DeepSeekMaterialChat() {
        // Spring's simple factory disables redirects on POST and streams the request body without replay.
        var factory = new SimpleClientHttpRequestFactory();
        factory.setProxy(Proxy.NO_PROXY);
        factory.setConnectTimeout(Duration.ofSeconds(4));
        factory.setReadTimeout(Duration.ofSeconds(55));
        this.transport = RestClient.builder().requestFactory(factory);
    }

    DeepSeekMaterialChat(RestClient.Builder transport) {
        this.transport = transport;
    }

    record Answer(String text, DeepSeekApi.Usage usage) {}

    Answer answer(JsonNode config, String instruction, String evidence) {
        String model = config.path("model").asText("");
        String key = config.path("api_key").asText("");
        if (!"openai_compatible".equals(config.path("provider").asText())
                || !config.path("base_url").asText("").strip().matches("(?i:https://api\\.deepseek\\.com)(?::443)?(?:/v1)?/?")
                || !model.matches("deepseek-[A-Za-z0-9._-]{1,150}") || !key.matches("[!-~]{1,1000}"))
            throw new ResponseStatusException(HttpStatus.UNPROCESSABLE_ENTITY, "请在当前账号的模型设置中保存 DeepSeek 官方 API 地址、模型和 Key。");
        var messages = List.of(new ChatCompletionMessage(instruction, ChatCompletionMessage.Role.SYSTEM),
                new ChatCompletionMessage(evidence, ChatCompletionMessage.Role.USER));
        var format = ResponseFormat.builder().type(ResponseFormat.Type.JSON_OBJECT).build();
        var request = new ChatCompletionRequest(messages, model, null, 1024, null, format, null,
                false, 0.0, null, null, null, null, null);
        try {
            // Use the fixed official endpoint, with no SDK retry or tool-execution loop.
            var http = transport.clone().defaultStatusHandler(status -> !status.is2xxSuccessful(),
                    (req, res) -> { throw unavailable(); });
            var api = DeepSeekApi.builder().baseUrl("https://api.deepseek.com").apiKey(key).restClientBuilder(http).build();
            var response = api.chatCompletionEntity(request).getBody();
            return new Answer(response.choices().get(0).message().content(), response.usage());
        } catch (RuntimeException failure) {
            // Provider diagnostics can echo the Authorization header or private evidence.
            throw unavailable();
        }
    }

    private static ResponseStatusException unavailable() {
        return new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "DeepSeek 未返回可用结果，请查看本轮记录。");
    }
}
