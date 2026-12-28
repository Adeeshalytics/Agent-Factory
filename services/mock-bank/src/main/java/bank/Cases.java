package bank;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import org.springframework.stereotype.Component;

/** Opened cases, kept in memory. A repeated key returns the first case and opens nothing. */
@Component
class Cases {
    record Request(String alertId, String risk) {}

    record Case(String reference, String alertId, String risk) {}

    static class KeyReused extends RuntimeException {}

    private record Saved(Request request, Case opened) {}

    private final Map<String, Saved> byKey = new HashMap<>();
    private final List<Case> opened = new ArrayList<>();

    synchronized Case open(String key, Request request) {
        Saved saved = byKey.get(key);
        if (saved != null) {
            if (!saved.request().equals(request)) {
                throw new KeyReused();
            }
            return saved.opened();
        }
        Case added =
                new Case("case-" + (opened.size() + 1), request.alertId(), request.risk());
        opened.add(added);
        byKey.put(key, new Saved(request, added));
        return added;
    }

    synchronized List<Case> all() {
        return List.copyOf(opened);
    }
}
