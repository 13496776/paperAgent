package com.paperagent.backend;

import io.micrometer.core.instrument.MeterRegistry;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.HexFormat;
import java.util.List;
import java.util.UUID;
import org.springframework.http.HttpStatus;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ResponseStatusException;

/** Durable gateway receipt; an uncertain upstream write is never automatically replayed. */
@Component
class AgentIdempotency {
    static final int LIMIT = 1024 * 1024;
    private final JdbcTemplate db;
    private final MeterRegistry metrics;
    AgentIdempotency(JdbcTemplate db, MeterRegistry metrics) { this.db = db; this.metrics = metrics; }
    record Receipt(String hash, String state, Integer status, String contentType, byte[] body) {}

    Receipt reserve(UUID actor, String key, String method, String path, String contentType, byte[] body) {
        if (!key.matches("[A-Za-z0-9._~-]{8,128}"))
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "Invalid Idempotency-Key");
        String hash = hash(method, path, contentType, body);
        int inserted = db.update("""
                INSERT INTO agent_request_idempotency(actor_id,idempotency_key,request_hash,state)
                VALUES (?,?,?,'IN_FLIGHT') ON CONFLICT DO NOTHING
                """, actor, key, hash);
        if (inserted == 1) return null;
        List<Receipt> records = db.query("""
                SELECT request_hash,state,status_code,content_type,response_body FROM agent_request_idempotency
                WHERE actor_id=? AND idempotency_key=?
                """, (rs, row) -> new Receipt(rs.getString(1), rs.getString(2), (Integer) rs.getObject(3), rs.getString(4), rs.getBytes(5)), actor, key);
        if (records.size() != 1) throw new IllegalStateException("Idempotency receipt missing");
        Receipt receipt = records.getFirst();
        if (!receipt.hash().equals(hash)) {
            metrics.counter("paperagent.agent.idempotency", "outcome", "conflict").increment();
            throw new ResponseStatusException(HttpStatus.CONFLICT, "Idempotency-Key reused for different request");
        }
        if (!receipt.state().equals("COMPLETED")) {
            metrics.counter("paperagent.agent.idempotency", "outcome", "uncertain").increment();
            throw new ResponseStatusException(HttpStatus.CONFLICT, "Request in progress or outcome unknown; inspect session or corpus before retrying");
        }
        metrics.counter("paperagent.agent.idempotency", "outcome", "replay").increment();
        return receipt;
    }

    void complete(UUID actor, String key, int status, String contentType, byte[] body) {
        int changed = db.update("""
                UPDATE agent_request_idempotency SET state='COMPLETED',status_code=?,content_type=?,response_body=?,updated_at=CURRENT_TIMESTAMP
                WHERE actor_id=? AND idempotency_key=? AND state='IN_FLIGHT'
                """, status, contentType, body, actor, key);
        if (changed != 1) throw new IllegalStateException("Idempotency receipt changed unexpectedly");
    }

    void unknown(UUID actor, String key) {
        db.update("UPDATE agent_request_idempotency SET state='UNKNOWN',updated_at=CURRENT_TIMESTAMP WHERE actor_id=? AND idempotency_key=? AND state='IN_FLIGHT'", actor, key);
        metrics.counter("paperagent.agent.idempotency", "outcome", "unknown").increment();
    }

    void abandonBeforeSend(UUID actor, String key) {
        db.update("DELETE FROM agent_request_idempotency WHERE actor_id=? AND idempotency_key=? AND state='IN_FLIGHT'", actor, key);
    }

    private static String hash(String method, String path, String contentType, byte[] body) {
        try {
            MessageDigest hash = MessageDigest.getInstance("SHA-256");
            hash.update(method.getBytes(StandardCharsets.UTF_8)); hash.update((byte) 0);
            hash.update(path.getBytes(StandardCharsets.UTF_8)); hash.update((byte) 0);
            hash.update((contentType == null ? "" : contentType).getBytes(StandardCharsets.UTF_8)); hash.update((byte) 0);
            hash.update(body);
            return HexFormat.of().formatHex(hash.digest());
        } catch (NoSuchAlgorithmException ex) { throw new IllegalStateException(ex); }
    }
}
