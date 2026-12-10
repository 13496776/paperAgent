package com.paperagent.backend;

import io.micrometer.core.instrument.MeterRegistry;
import java.time.Duration;
import java.util.function.LongSupplier;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;

/** Per-instance breaker for the Agent dependency. It never retries requests. */
@Component
class AgentCircuitBreaker {
    enum State { CLOSED, OPEN, HALF_OPEN }
    record Permit(boolean probe) {}
    private final int threshold;
    private final long cooldownNanos;
    private final LongSupplier clock;
    private final MeterRegistry metrics;
    private State state = State.CLOSED;
    private int failures;
    private long openedAt;

    @Autowired
    AgentCircuitBreaker(MeterRegistry metrics, @Value("${app.agent-breaker.failure-threshold:5}") int threshold,
                        @Value("${app.agent-breaker.cooldown-seconds:30}") long cooldownSeconds) {
        this(metrics, threshold, Duration.ofSeconds(cooldownSeconds), System::nanoTime);
    }

    AgentCircuitBreaker(MeterRegistry metrics, int threshold, Duration cooldown, LongSupplier clock) {
        if (threshold < 1 || cooldown.isNegative() || cooldown.isZero()) throw new IllegalArgumentException("Invalid breaker configuration");
        this.metrics = metrics; this.threshold = threshold; this.cooldownNanos = cooldown.toNanos(); this.clock = clock;
    }

    synchronized Permit acquire() {
        if (state == State.OPEN && clock.getAsLong() - openedAt >= cooldownNanos) {
            state = State.HALF_OPEN;
            return new Permit(true);
        }
        if (state != State.CLOSED) {
            metrics.counter("paperagent.agent.breaker", "outcome", "rejected").increment();
            return null;
        }
        return new Permit(false);
    }

    synchronized void complete(Permit permit, boolean success) {
        if (permit.probe()) {
            if (state != State.HALF_OPEN) return;
            if (success) { state = State.CLOSED; failures = 0; }
            else { state = State.OPEN; openedAt = clock.getAsLong(); }
        } else if (state == State.CLOSED) {
            if (success) failures = 0;
            else if (++failures >= threshold) { state = State.OPEN; openedAt = clock.getAsLong(); }
        }
        if (!success) metrics.counter("paperagent.agent.breaker", "outcome", "failure").increment();
    }
}
