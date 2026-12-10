package com.paperagent.backend;

import io.micrometer.core.instrument.MeterRegistry;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.atomic.AtomicLong;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.data.redis.core.script.DefaultRedisScript;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

/** Claim committed events in a short transaction; perform Redis I/O after the claim commits. */
@Component
class AccountEventPublisher {
    private static final Logger log = LoggerFactory.getLogger(AccountEventPublisher.class);
    private static final DefaultRedisScript<Long> PUBLISH = new DefaultRedisScript<>("""
        if redis.call('EXISTS', KEYS[1]) == 1 then return 0 end
        redis.call('XADD', KEYS[2], '*', 'event_id', ARGV[1], 'actor_id', ARGV[2],
                   'user_id', ARGV[3], 'enabled', ARGV[4], 'created_at', ARGV[5],
                   'event_sequence', ARGV[6], 'trace_id', ARGV[7])
        redis.call('SET', KEYS[1], '1')
        return 1
        """, Long.class);

    private final JdbcTemplate db;
    private final StringRedisTemplate redis;
    private final MeterRegistry metrics;
    private final int maxAttempts, batchSize, leaseSeconds;
    private final AtomicLong pending = new AtomicLong(), dead = new AtomicLong(), inFlight = new AtomicLong();
    private final AtomicLong oldestSeconds = new AtomicLong();

    AccountEventPublisher(JdbcTemplate db, StringRedisTemplate redis, MeterRegistry metrics,
            @Value("${app.account-events.max-attempts:8}") int maxAttempts,
            @Value("${app.account-events.batch-size:20}") int batchSize,
            @Value("${app.account-events.lease-seconds:60}") int leaseSeconds) {
        if (maxAttempts < 1 || batchSize < 1 || batchSize > 100 || leaseSeconds < 10)
            throw new IllegalArgumentException("Invalid account event dispatch configuration");
        this.db = db; this.redis = redis; this.metrics = metrics;
        this.maxAttempts = maxAttempts; this.batchSize = batchSize; this.leaseSeconds = leaseSeconds;
        metrics.gauge("paperagent.outbox.pending", pending);
        metrics.gauge("paperagent.outbox.dead", dead);
        metrics.gauge("paperagent.outbox.inflight", inFlight);
        metrics.gauge("paperagent.outbox.oldest_seconds", oldestSeconds);
    }

    record Event(UUID id, UUID actor, UUID user, boolean enabled, String createdAt, long sequence,
                 String traceId, int attempts, UUID token) {}

    @Scheduled(fixedDelayString = "${app.account-events.poll-millis:1000}", scheduler = "outboxScheduler")
    void publishPending() {
        try {
            // A process can die after claiming its final attempt. Expired claims must
            // exhaust the budget too, otherwise repeated crashes retry forever.
            int expired = db.update("""
                WITH exhausted AS (
                  SELECT id FROM account_events WHERE attempts >= ? AND
                    ((state='PENDING' AND next_attempt_at <= CURRENT_TIMESTAMP) OR
                     (state='IN_FLIGHT' AND lease_until <= CURRENT_TIMESTAMP))
                  ORDER BY event_sequence FOR UPDATE SKIP LOCKED LIMIT ?
                ) UPDATE account_events e SET state='DEAD',claim_token=NULL,lease_until=NULL,
                  last_error=COALESCE(e.last_error,'ClaimExpired')
                FROM exhausted x WHERE e.id=x.id
                """, maxAttempts, batchSize);
            if (expired > 0) metrics.counter("paperagent.outbox.publish", "outcome", "lease_exhausted").increment(expired);
            UUID token = UUID.randomUUID();
            // One outstanding event per account. A DEAD event blocks newer events until redriven.
            List<Event> events = db.query("""
                WITH candidates AS (
                  SELECT e.id FROM account_events e
                  WHERE ((e.state='PENDING' AND e.next_attempt_at <= CURRENT_TIMESTAMP)
                     OR (e.state='IN_FLIGHT' AND e.lease_until <= CURRENT_TIMESTAMP))
                    AND e.attempts < ?
                    AND NOT EXISTS (SELECT 1 FROM account_events older WHERE older.user_id=e.user_id
                      AND older.event_sequence < e.event_sequence AND older.state <> 'PUBLISHED')
                  ORDER BY e.event_sequence FOR UPDATE SKIP LOCKED LIMIT ?
                )
                UPDATE account_events e SET state='IN_FLIGHT', claim_token=?,
                  lease_until=CURRENT_TIMESTAMP + (? * INTERVAL '1 second'), attempts=e.attempts+1
                FROM candidates c WHERE e.id=c.id
                RETURNING e.id,e.actor_id,e.user_id,e.enabled,e.created_at::text,e.event_sequence,
                          e.trace_id,e.attempts,e.claim_token
                """, (rs, row) -> new Event(rs.getObject(1, UUID.class), rs.getObject(2, UUID.class),
                    rs.getObject(3, UUID.class), rs.getBoolean(4), rs.getString(5), rs.getLong(6),
                    rs.getString(7), rs.getInt(8), rs.getObject(9, UUID.class)), maxAttempts, batchSize, token, leaseSeconds);
            for (Event event : events) publishOne(event);
            refreshMetrics();
        } catch (RuntimeException ex) {
            metrics.counter("paperagent.outbox.poll", "outcome", "failure").increment();
            log.warn("Account event poll failed: {}", ex.getClass().getSimpleName());
        }
    }

    private void publishOne(Event event) {
        try {
            Long result = redis.execute(PUBLISH, List.of("account-events:{events}:published:" + event.id(),
                    "account-events:{events}:stream"), event.id().toString(), event.actor().toString(),
                    event.user().toString(), Boolean.toString(event.enabled()), event.createdAt(),
                    Long.toString(event.sequence()), event.traceId() == null ? "" : event.traceId());
            if (result == null) throw new IllegalStateException("Redis did not confirm event publication");
            int changed = db.update("""
                    UPDATE account_events SET state='PUBLISHED',published_at=CURRENT_TIMESTAMP,
                      claim_token=NULL,lease_until=NULL,last_error=NULL WHERE id=? AND state='IN_FLIGHT' AND claim_token=?
                    """, event.id(), event.token());
            metrics.counter("paperagent.outbox.publish", "outcome", changed == 1 ? "published" : "stale_claim").increment();
        } catch (RuntimeException ex) {
            boolean exhausted = event.attempts() >= maxAttempts;
            long base = Math.min(300, 1L << Math.min(8, Math.max(0, event.attempts() - 1)));
            long delay = Math.min(300, base + java.util.concurrent.ThreadLocalRandom.current().nextLong(base / 2 + 1));
            db.update("""
                UPDATE account_events SET state=?,next_attempt_at=CURRENT_TIMESTAMP + (? * INTERVAL '1 second'),
                  claim_token=NULL,lease_until=NULL,last_error=? WHERE id=? AND state='IN_FLIGHT' AND claim_token=?
                """, exhausted ? "DEAD" : "PENDING", delay, ex.getClass().getSimpleName(), event.id(), event.token());
            metrics.counter("paperagent.outbox.publish", "outcome", exhausted ? "dead" : "retry").increment();
            log.warn("Account event {} failed on attempt {}: {}", event.id(), event.attempts(), ex.getClass().getSimpleName());
        }
    }

    private void refreshMetrics() {
        db.query("""
                SELECT count(*) FILTER (WHERE state='PENDING'), count(*) FILTER (WHERE state='IN_FLIGHT'),
                       count(*) FILTER (WHERE state='DEAD'),
                       COALESCE(EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP - min(created_at))),0)
                FROM account_events WHERE state <> 'PUBLISHED'
                """, rs -> {
            pending.set(rs.getLong(1)); inFlight.set(rs.getLong(2)); dead.set(rs.getLong(3));
            oldestSeconds.set(Math.max(0, rs.getLong(4)));
        });
    }
}
