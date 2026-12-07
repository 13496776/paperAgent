package com.paperagent.backend;

import java.util.List;
import java.util.UUID;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.data.redis.core.script.DefaultRedisScript;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;
import org.springframework.transaction.support.TransactionTemplate;

/** Publish committed account changes. A Redis marker makes a retried publication idempotent. */
@Component
class AccountEventPublisher {
    private static final Logger log = LoggerFactory.getLogger(AccountEventPublisher.class);
    private static final DefaultRedisScript<Long> PUBLISH = new DefaultRedisScript<>("""
        if redis.call('EXISTS', KEYS[1]) == 1 then return 0 end
        redis.call('XADD', KEYS[2], '*', 'event_id', ARGV[1], 'actor_id', ARGV[2],
                   'user_id', ARGV[3], 'enabled', ARGV[4], 'created_at', ARGV[5])
        redis.call('SET', KEYS[1], '1')
        return 1
        """, Long.class);

    private final JdbcTemplate db;
    private final StringRedisTemplate redis;
    private final TransactionTemplate transactions;

    AccountEventPublisher(JdbcTemplate db, StringRedisTemplate redis, TransactionTemplate transactions) {
        this.db = db;
        this.redis = redis;
        this.transactions = transactions;
    }

    record Event(UUID id, UUID actor, UUID user, boolean enabled, String createdAt) {}

    @Scheduled(fixedDelayString = "${app.account-events.poll-millis:1000}")
    void publishPending() {
        for (int i = 0; i < 50; i++) {
            try {
                Boolean published = transactions.execute(status -> publishOne());
                if (!Boolean.TRUE.equals(published)) return;
            } catch (RuntimeException ex) {
                log.warn("Account event publication failed; will retry", ex);
                return;
            }
        }
    }

    private boolean publishOne() {
        List<Event> events = db.query("""
                SELECT id, actor_id, user_id, enabled, created_at::text
                FROM account_events WHERE published_at IS NULL
                ORDER BY created_at, id FOR UPDATE SKIP LOCKED LIMIT 1
                """, (rs, row) -> new Event(rs.getObject(1, UUID.class), rs.getObject(2, UUID.class),
                        rs.getObject(3, UUID.class), rs.getBoolean(4), rs.getString(5)));
        if (events.isEmpty()) return false;
        Event event = events.getFirst();
        Long result = redis.execute(PUBLISH, List.of("account-events:{events}:published:" + event.id(),
                "account-events:{events}:stream"), event.id().toString(), event.actor().toString(),
                event.user().toString(), Boolean.toString(event.enabled()), event.createdAt());
        if (result == null) throw new IllegalStateException("Redis did not confirm event publication");
        db.update("UPDATE account_events SET published_at = CURRENT_TIMESTAMP WHERE id = ?", event.id());
        return true;
    }
}
