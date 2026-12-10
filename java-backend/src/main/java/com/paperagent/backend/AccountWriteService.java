package com.paperagent.backend;

import io.micrometer.core.instrument.MeterRegistry;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.HexFormat;
import java.util.List;
import java.util.UUID;
import org.slf4j.MDC;
import org.springframework.http.HttpStatus;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.web.server.ResponseStatusException;

@Service
class AccountWriteService {
    private final JdbcTemplate db;
    private final MeterRegistry metrics;
    private final long maxOutstanding;
    AccountWriteService(JdbcTemplate db, MeterRegistry metrics,
                        @Value("${app.account-events.max-outstanding:10000}") long maxOutstanding) {
        if (maxOutstanding < 1) throw new IllegalArgumentException("Invalid outbox capacity");
        this.db = db; this.metrics = metrics; this.maxOutstanding = maxOutstanding;
    }

    @Transactional
    public void setEnabled(UUID actor, UUID id, boolean enabled, String key) {
        if (id.equals(actor) && !enabled)
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "Cannot disable your own account");
        if (key != null) {
            if (!key.matches("[A-Za-z0-9._~-]{8,128}"))
                throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "Invalid Idempotency-Key");
            String hash = hash(id + ":" + enabled);
            int inserted = db.update("""
                INSERT INTO request_idempotency(actor_id,operation,idempotency_key,request_hash)
                VALUES (?, 'account-status', ?, ?) ON CONFLICT DO NOTHING
                """, actor, key, hash);
            if (inserted == 0) {
                String previous = db.queryForObject("""
                    SELECT request_hash FROM request_idempotency
                    WHERE actor_id=? AND operation='account-status' AND idempotency_key=?
                    """, String.class, actor, key);
                if (!hash.equals(previous)) {
                    metrics.counter("paperagent.idempotency", "outcome", "conflict").increment();
                    throw new ResponseStatusException(HttpStatus.CONFLICT, "Idempotency-Key reused for different request");
                }
                metrics.counter("paperagent.idempotency", "outcome", "replay").increment();
                return;
            }
        }
        List<Boolean> previous = db.query("SELECT enabled FROM app_user WHERE id = ? FOR UPDATE",
                (rs, row) -> rs.getBoolean(1), id);
        if (previous.isEmpty()) throw new ResponseStatusException(HttpStatus.NOT_FOUND);
        if (previous.getFirst() == enabled) return;
        int admitted = db.update("UPDATE account_outbox_capacity SET outstanding=outstanding+1 WHERE singleton=TRUE AND outstanding < ?", maxOutstanding);
        if (admitted != 1) {
            metrics.counter("paperagent.outbox.admission", "outcome", "rejected").increment();
            throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Account event backlog is full");
        }
        db.update("UPDATE app_user SET enabled = ? WHERE id = ?", enabled, id);
        db.update("INSERT INTO account_events(id, actor_id, user_id, enabled, trace_id) VALUES (?, ?, ?, ?, ?)",
                UUID.randomUUID(), actor, id, enabled, MDC.get("traceId"));
    }

    private static String hash(String value) {
        try {
            return HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(value.getBytes(StandardCharsets.UTF_8)));
        } catch (NoSuchAlgorithmException e) { throw new IllegalStateException(e); }
    }
}
