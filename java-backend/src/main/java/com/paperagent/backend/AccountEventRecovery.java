package com.paperagent.backend;

import io.micrometer.core.instrument.MeterRegistry;
import java.util.List;
import java.util.UUID;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.data.redis.core.script.DefaultRedisScript;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

/** Re-publish missing projections independently of the original Redis publication marker. */
@Component
class AccountEventRecovery {
    private static final Logger log = LoggerFactory.getLogger(AccountEventRecovery.class);
    private static final DefaultRedisScript<Long> RECOVER = new DefaultRedisScript<>("""
        if redis.call('EXISTS', KEYS[1]) == 1 then return 0 end
        redis.call('XADD', KEYS[2], '*', 'event_id', ARGV[1], 'actor_id', ARGV[2],
          'user_id', ARGV[3], 'enabled', ARGV[4], 'created_at', ARGV[5],
          'event_sequence', ARGV[6], 'trace_id', ARGV[7])
        redis.call('SET', KEYS[1], '1', 'EX', 300)
        return 1
        """, Long.class);
    private final JdbcTemplate db;
    private final StringRedisTemplate redis;
    private final MeterRegistry metrics;
    AccountEventRecovery(JdbcTemplate db, StringRedisTemplate redis, MeterRegistry metrics) {
        this.db = db; this.redis = redis; this.metrics = metrics;
    }
    record Event(UUID id, UUID actor, UUID user, boolean enabled, String created, long sequence, String trace) {}

    @Scheduled(fixedDelayString = "${app.account-events.recovery-millis:60000}", scheduler = "reconciliationScheduler")
    void recover() {
        try {
            List<Event> events = db.query("""
                SELECT e.id,e.actor_id,e.user_id,e.enabled,e.created_at::text,e.event_sequence,e.trace_id
                FROM account_events e WHERE e.state='PUBLISHED'
                  AND e.published_at < CURRENT_TIMESTAMP - INTERVAL '5 minutes'
                  AND NOT EXISTS (SELECT 1 FROM account_event_consumed c WHERE c.event_id=e.id AND c.consumer_name=?)
                  AND NOT EXISTS (SELECT 1 FROM account_consumer_dead_letters d WHERE d.event_id=e.id AND d.state IN ('DEAD','REDRIVE'))
                ORDER BY e.event_sequence LIMIT 20
                """, (rs, row) -> new Event(rs.getObject(1, UUID.class), rs.getObject(2, UUID.class),
                    rs.getObject(3, UUID.class), rs.getBoolean(4), rs.getString(5), rs.getLong(6), rs.getString(7)),
                AccountEventConsumer.GROUP);
            for (Event event : events) {
                Long sent = redis.execute(RECOVER, List.of("account-events:{events}:recovery:" + event.id(),
                    "account-events:{events}:stream"), event.id().toString(), event.actor().toString(),
                    event.user().toString(), Boolean.toString(event.enabled()), event.created(),
                    Long.toString(event.sequence()), event.trace() == null ? "" : event.trace());
                if (sent == null) throw new IllegalStateException("Redis did not confirm recovery");
                if (sent == 1) metrics.counter("paperagent.reconciliation.republished").increment();
            }
        } catch (RuntimeException ex) {
            metrics.counter("paperagent.reconciliation.republish_failures").increment();
            log.warn("Account event recovery failed: {}", ex.getClass().getSimpleName());
        }
    }
}
