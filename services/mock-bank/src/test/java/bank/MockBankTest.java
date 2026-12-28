package bank;

import static org.assertj.core.api.Assertions.assertThat;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import java.util.Set;
import java.util.concurrent.Callable;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.Executors;
import java.util.stream.IntStream;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.http.MediaType;
import org.springframework.test.annotation.DirtiesContext;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.ResultActions;

@SpringBootTest
@AutoConfigureMockMvc
@DirtiesContext(classMode = DirtiesContext.ClassMode.BEFORE_EACH_TEST_METHOD)
class MockBankTest {
    @Autowired MockMvc web;
    @Autowired Cases cases;

    private ResultActions open(String key, String alert, String risk) throws Exception {
        return web.perform(
                post("/cases")
                        .header("Idempotency-Key", key)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(
                                "{\"alertId\": \"%s\", \"risk\": \"%s\"}".formatted(alert, risk)));
    }

    @Test
    void servesTheCustomerAndTransactionsOfAnAlert() throws Exception {
        web.perform(get("/alerts/alert-1/customer"))
                .andExpect(jsonPath("$.id").value("customer-1"));
        web.perform(get("/alerts/alert-1/transactions"))
                .andExpect(jsonPath("$[0].amount").value(5000.0))
                .andExpect(jsonPath("$[0].newDevice").value(false));
        web.perform(get("/alerts/nope/customer")).andExpect(status().isNotFound());
    }

    @Test
    void aRepeatedKeyOpensOneCase() throws Exception {
        open("key-1", "alert-1", "medium").andExpect(jsonPath("$.reference").value("case-1"));
        open("key-1", "alert-1", "medium").andExpect(jsonPath("$.reference").value("case-1"));
        open("key-2", "alert-1", "medium").andExpect(jsonPath("$.reference").value("case-2"));

        assertThat(cases.all()).hasSize(2);
    }

    @Test
    void aKeyCannotBeReusedForAnotherCase() throws Exception {
        open("key-1", "alert-1", "medium").andExpect(status().isOk());
        open("key-1", "alert-1", "high").andExpect(status().isConflict());

        assertThat(cases.all()).hasSize(1);
    }

    @Test
    void badRequestsOpenNothing() throws Exception {
        open(" ", "alert-1", "medium").andExpect(status().isBadRequest());
        open("key-1", "alert-1", "enormous").andExpect(status().isBadRequest());
        open("key-1", "nope", "medium").andExpect(status().isNotFound());
        web.perform(
                        post("/cases")
                                .contentType(MediaType.APPLICATION_JSON)
                                .content("{\"alertId\": \"alert-1\", \"risk\": \"low\"}"))
                .andExpect(status().isBadRequest());

        assertThat(cases.all()).isEmpty();
    }

    @Test
    void simultaneousRepeatsOpenOneCase() throws Exception {
        Set<String> references = ConcurrentHashMap.newKeySet();
        try (var pool = Executors.newFixedThreadPool(16)) {
            Callable<Boolean> repeat =
                    () ->
                            references.add(
                                    cases.open("key-1", new Cases.Request("alert-1", "low"))
                                            .reference());
            for (var done : pool.invokeAll(IntStream.range(0, 200).mapToObj(i -> repeat).toList())) {
                done.get();
            }
        }

        assertThat(references).containsExactly("case-1");
        assertThat(cases.all()).hasSize(1);
    }
}
