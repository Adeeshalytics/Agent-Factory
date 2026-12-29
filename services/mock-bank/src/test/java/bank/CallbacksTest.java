package bank;

import static org.assertj.core.api.Assertions.assertThat;

import java.nio.charset.StandardCharsets;
import java.time.Clock;
import java.time.Instant;
import java.time.ZoneOffset;
import org.assertj.core.api.ThrowableAssert.ThrowingCallable;
import org.assertj.core.api.Assertions;
import org.junit.jupiter.api.Test;
import org.springframework.web.server.ResponseStatusException;
import tools.jackson.databind.json.JsonMapper;

class CallbacksTest {
    private static final String SECRET = "a-secret-with-more-than-32-characters";
    private static final String BODY = "{\"id\":\"e-1\",\"case\":\"c-1\"}";
    private static final long SENT_AT = 1_800_000_000L;
    // Made with Python: hmac.new(SECRET, f"{SENT_AT}." + BODY, sha256).hexdigest()
    private static final String SIGNED = "f5375eddf17d0d6f57bcca04bb409cda5294933a071bd8c362731a3a19699638";

    private Callbacks at(long seconds) {
        Clock clock = Clock.fixed(Instant.ofEpochSecond(seconds), ZoneOffset.UTC);
        return new Callbacks(SECRET, clock, new JsonMapper());
    }

    private static byte[] bytes(String text) {
        return text.getBytes(StandardCharsets.UTF_8);
    }

    private static void refused(ThrowingCallable call) {
        Assertions.assertThatThrownBy(call)
                .isInstanceOf(ResponseStatusException.class)
                .hasMessageContaining("bad signature");
    }

    @Test
    void believesWhatTheAgentSignedAndKeepsItOnce() {
        Callbacks callbacks = at(SENT_AT + 300);
        callbacks.receive("t=" + SENT_AT + ",v1=" + SIGNED, bytes(BODY));
        callbacks.receive("t=" + SENT_AT + ",v1=" + SIGNED, bytes(BODY));

        assertThat(callbacks.all()).hasSize(1);
        assertThat(callbacks.all().get(0).path("case").asString()).isEqualTo("c-1");
    }

    @Test
    void refusesAnythingElse() {
        Callbacks callbacks = at(SENT_AT);
        String signature = "t=" + SENT_AT + ",v1=" + SIGNED;

        refused(() -> callbacks.receive("", bytes(BODY)));
        refused(() -> callbacks.receive("t=" + SENT_AT + ",v1=" + "0".repeat(64), bytes(BODY)));
        refused(() -> callbacks.receive(signature, bytes(BODY.replace("c-1", "c-2"))));
        // A newer time does not make an old signature fresh.
        refused(() -> callbacks.receive("t=" + (SENT_AT + 1) + ",v1=" + SIGNED, bytes(BODY)));
        refused(() -> at(SENT_AT + 301).receive(signature, bytes(BODY)));
        assertThat(callbacks.all()).isEmpty();
    }
}
