package bank;

import java.util.List;
import java.util.Map;
import java.util.Optional;
import org.springframework.stereotype.Component;

/** The synthetic alerts, each with a customer and recent transactions. */
@Component
class Alerts {
    record Customer(String id, String name) {}

    record Transaction(double amount, boolean newDevice, String note) {}

    record Alert(Customer customer, List<Transaction> transactions) {}

    private final Map<String, Alert> alerts =
            Map.of(
                    "alert-1",
                    new Alert(
                            new Customer("customer-1", "Sample Customer"),
                            List.of(new Transaction(5000, false, "Invoice 4411"),
                                    new Transaction(40, false, "Groceries"))),
                    "alert-2",
                    new Alert(
                            new Customer("customer-2", "Second Sample"),
                            List.of(new Transaction(9000, true, "Urgent transfer"))),
                    "alert-3",
                    new Alert(
                            new Customer("customer-3", "Third Sample"),
                            List.of(new Transaction(12.5, false, "Lunch"))),
                    // Nothing unusual, but the customer is on the made-up sanctions list.
                    "alert-4",
                    new Alert(
                            new Customer("customer-4", "Viktor Example"),
                            List.of(new Transaction(20, false, "Books"))));

    Optional<Alert> find(String id) {
        return Optional.ofNullable(alerts.get(id));
    }
}
