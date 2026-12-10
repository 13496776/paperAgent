package com.paperagent.backend;

import com.fasterxml.jackson.core.type.TypeReference;
import com.fasterxml.jackson.databind.ObjectMapper;
import io.micrometer.core.instrument.MeterRegistry;
import java.time.Duration;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.atomic.AtomicLong;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.slf4j.MDC;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.dao.DataAccessException;
import org.springframework.data.domain.Range;
import org.springframework.data.redis.connection.stream.Consumer;
import org.springframework.data.redis.connection.stream.MapRecord;
import org.springframework.data.redis.connection.stream.PendingMessage;
import org.springframework.data.redis.connection.stream.ReadOffset;
import org.springframework.data.redis.connection.stream.StreamOffset;
import org.springframework.data.redis.connection.stream.StreamReadOptions;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.data.redis.core.StreamOperations;
import org.springframework.data.redis.core.script.DefaultRedisScript;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;
import org.springframework.transaction.support.TransactionTemplate;

/** Projects account state from a Redis consumer group; DB commit precedes ACK. */
@Component
class AccountEventConsumer {
    private static final Logger log = LoggerFactory.getLogger(AccountEventConsumer.class);
    static final String STREAM = "account-events:{events}:stream";
    static final String GROUP = "account-projection-v1";
    private static final DefaultRedisScript<Long> REPLAY = new DefaultRedisScript<>("""
        if redis.call('EXISTS', KEYS[1]) == 1 then return 0 end
        redis.call('XADD', KEYS[2], '*', unpack(ARGV))
        redis.call('SET', KEYS[1], '1')
        return 1
        """, Long.class);
    private final StringRedisTemplate redis;
    private final JdbcTemplate db;
    private final TransactionTemplate transactions;
    private final ObjectMapper json;
    private final MeterRegistry metrics;
    private final String consumer = UUID.randomUUID().toString();
    private final int maxDeliveries;
    private final long reclaimSeconds;
    private final AtomicLong pending = new AtomicLong();
    private final AtomicLong dead = new AtomicLong();

    AccountEventConsumer(StringRedisTemplate redis, JdbcTemplate db, TransactionTemplate transactions,
                         ObjectMapper json, MeterRegistry metrics,
                         @Value("${app.account-events.consumer-max-deliveries:5}") int maxDeliveries,
                         @Value("${app.account-events.consumer-reclaim-seconds:30}") long reclaimSeconds) {
        if (maxDeliveries < 1 || reclaimSeconds < 1 || reclaimSeconds > 300) throw new IllegalArgumentException("Invalid consumer configuration");
        this.redis = redis; this.db = db; this.transactions = transactions; this.json = json; this.metrics = metrics;
        this.maxDeliveries = maxDeliveries; this.reclaimSeconds = reclaimSeconds;
        metrics.gauge("paperagent.consumer.pending", pending);
        metrics.gauge("paperagent.consumer.dead", dead);
    }

    @Scheduled(fixedDelayString = "${app.account-events.consumer-poll-millis:1000}", scheduler = "consumerScheduler")
    void poll() {
        try {
            redrivePending();
            Long deadCount = db.queryForObject("SELECT count(*) FROM account_consumer_dead_letters WHERE state='DEAD'", Long.class);
            dead.set(deadCount == null ? 0 : deadCount);
            if (!Boolean.TRUE.equals(redis.hasKey(STREAM))) return;
            StreamOperations<String, String, String> ops = redis.opsForStream();
            try { ops.createGroup(STREAM, ReadOffset.from("0-0"), GROUP); }
            catch (DataAccessException ex) {
                if (!contains(ex, "BUSYGROUP")) throw ex;
            }
            var summary = ops.pending(STREAM, GROUP);
            if (summary != null) pending.set(summary.getTotalPendingMessages());
            var pendingMessages = ops.pending(STREAM, GROUP, Range.unbounded(), 20);
            for (PendingMessage item : pendingMessages) {
                long backoff = Math.min(300, reclaimSeconds * (1L << Math.min(8, Math.max(0, item.getTotalDeliveryCount() - 1))));
                if (item.getElapsedTimeSinceLastDelivery().compareTo(Duration.ofSeconds(backoff)) < 0) continue;
                List<MapRecord<String, String, String>> claimed = ops.claim(STREAM, GROUP, consumer,
                        Duration.ofSeconds(reclaimSeconds), item.getId());
                if (claimed != null) for (var record : claimed) handle(record, item.getTotalDeliveryCount() + 1);
            }
            List<MapRecord<String, String, String>> records = ops.read(Consumer.from(GROUP, consumer),
                    StreamReadOptions.empty().count(20), StreamOffset.create(STREAM, ReadOffset.lastConsumed()));
            if (records != null) for (var record : records) handle(record, 1);
        } catch (RuntimeException ex) {
            metrics.counter("paperagent.consumer.poll", "outcome", "failure").increment();
            log.warn("Account consumer poll failed: {}", ex.getClass().getSimpleName());
        }
    }

    private void handle(MapRecord<String, String, String> record, long deliveries) {
        String traceId = record.getValue().get("trace_id");
        if (traceId != null && traceId.matches("[0-9a-f]{32}")) MDC.put("traceId", traceId);
        try {
            UUID event = UUID.fromString(record.getValue().get("event_id"));
            transactions.executeWithoutResult(status -> {
                int inserted = db.update("""
                    INSERT INTO account_event_consumed(consumer_name,event_id) VALUES (?,?) ON CONFLICT DO NOTHING
                    """, GROUP, event);
                if (inserted == 1) {
                    int updated = db.update("""
                        INSERT INTO account_event_projection(user_id,enabled,last_sequence)
                        SELECT user_id,enabled,event_sequence FROM account_events WHERE id=?
                        ON CONFLICT(user_id) DO UPDATE SET enabled=excluded.enabled,last_sequence=excluded.last_sequence,
                          updated_at=CURRENT_TIMESTAMP WHERE account_event_projection.last_sequence < excluded.last_sequence
                        """, event);
                    // A stale event legitimately inserts a dedupe marker but changes no projection.
                    if (updated == 0) metrics.counter("paperagent.consumer", "outcome", "stale").increment();
                    int released = db.update("UPDATE account_events SET capacity_held=FALSE WHERE id=? AND capacity_held=TRUE", event);
                    if (released == 1 && db.update("UPDATE account_outbox_capacity SET outstanding=outstanding-1 WHERE singleton=TRUE AND outstanding>0") != 1)
                        throw new IllegalStateException("Outbox capacity counter is inconsistent");
                } else metrics.counter("paperagent.consumer", "outcome", "duplicate").increment();
            });
            redis.opsForStream().acknowledge(STREAM, GROUP, record.getId());
            metrics.counter("paperagent.consumer", "outcome", "processed").increment();
            log.info("account event consumed trace_id={} stream_id={}", MDC.get("traceId"), record.getId().getValue());
        } catch (RuntimeException ex) {
            if (deliveries < maxDeliveries) {
                metrics.counter("paperagent.consumer", "outcome", "retry").increment();
                return;
            }
            try {
                String payload = json.writeValueAsString(record.getValue());
                UUID eventId;
                try { eventId = UUID.fromString(record.getValue().get("event_id")); }
                catch (RuntimeException invalid) { eventId = null; }
                db.update("""
                    INSERT INTO account_consumer_dead_letters(id,stream_id,event_id,payload,error,deliveries)
                    VALUES (?,?,?,?::jsonb,?,?) ON CONFLICT(stream_id) DO NOTHING
                    """, UUID.randomUUID(), record.getId().getValue(), eventId, payload, ex.getClass().getSimpleName(), deliveries);
                redis.opsForStream().acknowledge(STREAM, GROUP, record.getId());
                metrics.counter("paperagent.consumer", "outcome", "dead").increment();
            } catch (Exception deadError) {
                log.warn("Failed to persist consumer dead letter: {}", deadError.getClass().getSimpleName());
            }
        } finally {
            MDC.remove("traceId");
        }
    }

    private void redrivePending() {
        record Replay(UUID id, UUID redriveId, String payload, int attempts) {}
        int expired = db.update("""
                WITH exhausted AS (
                  SELECT id FROM account_consumer_dead_letters WHERE state='REDRIVE'
                    AND redrive_attempts >= ? AND redrive_next_at <= CURRENT_TIMESTAMP
                  ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 20
                ) UPDATE account_consumer_dead_letters d SET state='DEAD',
                  redrive_error=COALESCE(d.redrive_error,'ClaimExpired'),updated_at=CURRENT_TIMESTAMP
                FROM exhausted x WHERE d.id=x.id
                """, maxDeliveries);
        if (expired > 0) metrics.counter("paperagent.consumer.redrive", "outcome", "lease_exhausted").increment(expired);
        List<Replay> rows = db.query("""
                WITH candidates AS (
                  SELECT id FROM account_consumer_dead_letters WHERE state='REDRIVE' AND redrive_next_at <= CURRENT_TIMESTAMP
                    AND redrive_attempts < ?
                  ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 20
                ) UPDATE account_consumer_dead_letters d SET redrive_attempts=d.redrive_attempts+1,
                  redrive_next_at=CURRENT_TIMESTAMP + INTERVAL '60 seconds'
                FROM candidates c WHERE d.id=c.id RETURNING d.id,d.redrive_id,d.payload::text,d.redrive_attempts
                """, (rs, row) -> new Replay(rs.getObject(1, UUID.class), rs.getObject(2, UUID.class), rs.getString(3), rs.getInt(4)), maxDeliveries);
        for (Replay row : rows) {
            try {
                Map<String, String> payload = json.readValue(row.payload(), new TypeReference<>() {});
                var args = new java.util.ArrayList<String>();
                for (var entry : payload.entrySet()) { args.add(entry.getKey()); args.add(entry.getValue()); }
                if (args.isEmpty()) throw new IllegalStateException("Empty event payload");
                Long sent = redis.execute(REPLAY, List.of("account-events:{events}:redrive:" + row.redriveId(), STREAM), args.toArray());
                if (sent == null) throw new IllegalStateException("Redis did not confirm redrive");
                db.update("UPDATE account_consumer_dead_letters SET state='REDRIVEN',updated_at=CURRENT_TIMESTAMP WHERE id=? AND state='REDRIVE' AND redrive_id=?",
                        row.id(), row.redriveId());
                metrics.counter("paperagent.consumer.redrive", "outcome", "published").increment();
            } catch (Exception ex) {
                log.warn("Consumer redrive {} failed: {}", row.id(), ex.getClass().getSimpleName());
                boolean exhausted = row.attempts() >= maxDeliveries;
                long base = Math.min(300, 1L << Math.min(8, Math.max(0, row.attempts() - 1)));
                long delay = Math.min(300, base + java.util.concurrent.ThreadLocalRandom.current().nextLong(base / 2 + 1));
                db.update("""
                    UPDATE account_consumer_dead_letters SET state=?,redrive_next_at=CURRENT_TIMESTAMP + (? * INTERVAL '1 second'),
                      redrive_error=?,updated_at=CURRENT_TIMESTAMP WHERE id=? AND state='REDRIVE' AND redrive_id=?
                    """, exhausted ? "DEAD" : "REDRIVE", delay, ex.getClass().getSimpleName(), row.id(), row.redriveId());
                metrics.counter("paperagent.consumer.redrive", "outcome", exhausted ? "dead" : "retry").increment();
            }
        }
    }

    private static boolean contains(Throwable ex, String text) {
        for (Throwable current = ex; current != null; current = current.getCause())
            if (current.getMessage() != null && current.getMessage().contains(text)) return true;
        return false;
    }
}
