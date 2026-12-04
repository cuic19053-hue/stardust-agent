package website.stardust.cloud;

import java.util.Map;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.web.bind.annotation.*;

@SpringBootApplication
@RestController
public class CloudApplication {
    public static void main(String[] args) {
        SpringApplication.run(CloudApplication.class, args);
    }

    @GetMapping("/health")
    public Map<String, String> health(@Value("${STARDUST_SOURCE_COMMIT:development}") String commit) {
        return Map.of("status", "ok", "service", "stardust-cloud-business", "commit", commit);
    }

    @PostMapping("/v1/session")
    public Map<String, String> session() {
        return Map.of("id", CloudIdentity.userId(), "created_at", CloudIdentity.registeredAt());
    }
}
