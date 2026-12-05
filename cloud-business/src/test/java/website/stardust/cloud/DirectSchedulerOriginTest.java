package website.stardust.cloud;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.web.server.ResponseStatusException;
import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

class DirectSchedulerOriginTest {
    @Test void canonicalizesTheConfiguredHttpsOrigin() {
        assertThat(DirectSchedulerOrigin.require("HTTPS://Candidate.Example.Org:8443/"))
                .isEqualTo("https://candidate.example.org:8443");
        assertThat(DirectSchedulerOrigin.require("https://workbench.example.org")).isEqualTo("https://workbench.example.org");
    }

    @ParameterizedTest
    @ValueSource(strings={"", "http://workbench.example.org", "https://localhost", "https://worker.internal",
            "https://127.0.0.1", "https://[::1]", "https://0x7f.0x1", "https://user@workbench.example.org",
            "https://workbench.example.org/path", "https://workbench.example.org?q=1",
            "https://workbench.example.org#x", "https://workbench.example.org:", "https://workbench.example.org:65536"})
    void refusesUnusableOrigins(String value) {
        assertThatThrownBy(() -> DirectSchedulerOrigin.require(value))
                .isInstanceOfSatisfying(ResponseStatusException.class, ex -> {
                    assertThat(ex.getStatusCode().value()).isEqualTo(503);
                    assertThat(ex.getReason()).contains(DirectSchedulerOrigin.SETTING);
                });
    }
}
