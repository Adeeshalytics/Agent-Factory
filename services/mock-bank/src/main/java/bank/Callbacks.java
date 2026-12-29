package bank;

import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.time.Clock;
import java.util.ArrayList;
import java.util.HexFormat;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.HttpStatus;
import org.springframework.stereotype.Component;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.ResponseStatus;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.server.ResponseStatusException;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;

/** Hears from the agent when a case changes, and believes only what is signed and fresh. */
@RestController
class Callbacks {
    private static final Pattern SIGNATURE = Pattern.compile("t=(\\d{1,12}),v1=([0-9a-f]{64})");
    private static final long TOLERANCE_SECONDS = 300;

    private final byte[] secret;
    private final Clock clock;
    private final JsonMapper json;
    private final Map<String, JsonNode> received = new LinkedHashMap<>();

    Callbacks(@Value("${callback.secret}") String secret, Clock clock, JsonMapper json) {
        if (secret.length() < 32) {
            throw new IllegalArgumentException("CALLBACK_SECRET needs at least 32 characters");
        }
        this.secret = secret.getBytes(StandardCharsets.UTF_8);
        this.clock = clock;
        this.json = json;
    }

    @PostMapping("/callbacks")
    @ResponseStatus(HttpStatus.NO_CONTENT)
    void receive(
            @RequestHeader(name = "Agent-Signature", defaultValue = "") String signature,
            @RequestBody byte[] body) {
        if (!isGenuine(signature, body)) {
            throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "bad signature");
        }
        JsonNode event = json.readTree(body);
        synchronized (received) {
            // The agent delivers at least once, so the same event may come again.
            received.putIfAbsent(event.path("id").asString(), event);
        }
    }

    @GetMapping("/callbacks")
    List<JsonNode> all() {
        synchronized (received) {
            return new ArrayList<>(received.values());
        }
    }

    private boolean isGenuine(String signature, byte[] body) {
        Matcher parts = SIGNATURE.matcher(signature);
        if (!parts.matches()) {
            return false;
        }
        long sentAt = Long.parseLong(parts.group(1));
        if (Math.abs(clock.instant().getEpochSecond() - sentAt) > TOLERANCE_SECONDS) {
            return false;
        }
        // Takes the same time wherever the first difference is, so it cannot be guessed bit by bit.
        return MessageDigest.isEqual(
                sign(sentAt, body), HexFormat.of().parseHex(parts.group(2)));
    }

    private byte[] sign(long sentAt, byte[] body) {
        try {
            Mac mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(secret, "HmacSHA256"));
            mac.update((sentAt + ".").getBytes(StandardCharsets.UTF_8));
            return mac.doFinal(body);
        } catch (GeneralSecurityException error) {
            throw new IllegalStateException(error);
        }
    }
}
