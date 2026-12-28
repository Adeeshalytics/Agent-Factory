package bank;

import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;

/** Plays the bank's own system. All data is synthetic. */
@SpringBootApplication
public class MockBank {
    public static void main(String[] args) {
        SpringApplication.run(MockBank.class, args);
    }
}
