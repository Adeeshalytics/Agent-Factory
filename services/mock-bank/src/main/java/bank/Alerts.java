package bank;

import java.util.List;
import java.util.Map;
import java.util.Optional;
import org.springframework.stereotype.Component;

/** The synthetic alerts, each with a customer and recent transactions. */
@Component
class Alerts {
    record Customer(String id, String name) {}

    record Transaction(double amount, boolean newDevice) {}

    record Alert(Customer customer, List<Transaction> transactions) {}

    private final Map<String, Alert> alerts =
            Map.of(
                    "alert-1",
                    new Alert(
                            new Customer("customer-1", "Sample Customer"),
                            List.of(new Transaction(5000, false), new Transaction(40, false))),
                    "alert-2",
                    new Alert(
                            new Customer("customer-2", "Second Sample"),
                            List.of(new Transaction(9000, true))),
                    "alert-3",
                    new Alert(
                            new Customer("customer-3", "Third Sample"),
                            List.of(new Transaction(12.5, false))));

    Optional<Alert> find(String id) {
        return Optional.ofNullable(alerts.get(id));
    }
}
