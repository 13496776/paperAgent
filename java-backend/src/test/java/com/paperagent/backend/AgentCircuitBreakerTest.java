package com.paperagent.backend;

import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import java.time.Duration;
import java.util.concurrent.atomic.AtomicLong;
import org.junit.jupiter.api.Test;
import static org.junit.jupiter.api.Assertions.*;

class AgentCircuitBreakerTest {
    @Test void opensAndAllowsOnlyOneRecoveryProbe() {
        AtomicLong now = new AtomicLong();
        var breaker = new AgentCircuitBreaker(new SimpleMeterRegistry(), 2, Duration.ofSeconds(10), now::get);
        var earlier = breaker.acquire();
        breaker.complete(breaker.acquire(), false);
        breaker.complete(breaker.acquire(), false);
        assertNull(breaker.acquire());
        // An old, slow request cannot close a newly opened circuit.
        breaker.complete(earlier, true);
        assertNull(breaker.acquire());
        now.set(Duration.ofSeconds(10).toNanos());
        var probe = breaker.acquire();
        assertNotNull(probe);
        assertTrue(probe.probe());
        assertNull(breaker.acquire());
        breaker.complete(probe, true);
        assertNotNull(breaker.acquire());
    }
}
