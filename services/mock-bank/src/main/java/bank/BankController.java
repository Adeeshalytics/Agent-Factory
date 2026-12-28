package bank;

import java.util.List;
import java.util.Optional;
import java.util.Set;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.server.ResponseStatusException;

@RestController
class BankController {
    private static final Set<String> RISKS = Set.of("low", "medium", "high");

    private final Alerts alerts;
    private final Cases cases;

    BankController(Alerts alerts, Cases cases) {
        this.alerts = alerts;
        this.cases = cases;
    }

    @GetMapping("/health")
    String health() {
        return "ok";
    }

    @GetMapping("/alerts/{id}/customer")
    Alerts.Customer customer(@PathVariable String id) {
        return alert(id).customer();
    }

    @GetMapping("/alerts/{id}/transactions")
    List<Alerts.Transaction> transactions(@PathVariable String id) {
        return alert(id).transactions();
    }

    @GetMapping("/cases")
    List<Cases.Case> cases() {
        return cases.all();
    }

    @PostMapping("/cases")
    Cases.Case open(
            @RequestHeader("Idempotency-Key") String key, @RequestBody Cases.Request request) {
        if (key.isBlank()) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "empty Idempotency-Key");
        }
        if (request.risk() == null || !RISKS.contains(request.risk())) {
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "unknown risk");
        }
        alert(request.alertId());
        try {
            return cases.open(key, request);
        } catch (Cases.KeyReused reused) {
            throw new ResponseStatusException(
                    HttpStatus.CONFLICT, "this key was used for a different case");
        }
    }

    private Alerts.Alert alert(String id) {
        return (id == null ? Optional.<Alerts.Alert>empty() : alerts.find(id))
                .orElseThrow(
                        () -> new ResponseStatusException(HttpStatus.NOT_FOUND, "unknown alert"));
    }
}
