package com.paperagent.backend;

import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.springframework.dao.DuplicateKeyException;
import org.springframework.http.HttpStatus;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.security.crypto.password.PasswordEncoder;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.web.server.ResponseStatusException;

@Service
class RegistrationService {
    private final JdbcTemplate db;
    private final PasswordEncoder passwords;
    RegistrationService(JdbcTemplate db, PasswordEncoder passwords) { this.db = db; this.passwords = passwords; }
    record Receipt(String username, String passwordHash, UUID userId) {}
    record PasswordReceipt(String previousHash, String newHash) {}

    @Transactional
    public void changePassword(UUID user, String current, String replacement, String key) {
        if (key != null && !key.matches("[A-Za-z0-9._~-]{8,128}"))
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "Invalid Idempotency-Key");
        List<String> hashes = db.query("SELECT password_hash FROM app_user WHERE id=? AND enabled=TRUE FOR UPDATE",
                (rs, row) -> rs.getString(1), user);
        if (hashes.isEmpty()) throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "Invalid credentials");
        if (key != null) {
            List<PasswordReceipt> receipts = db.query("SELECT previous_hash,new_hash FROM password_change_receipts WHERE user_id=? AND idempotency_key=?",
                    (rs, row) -> new PasswordReceipt(rs.getString(1), rs.getString(2)), user, key);
            if (!receipts.isEmpty()) {
                PasswordReceipt receipt = receipts.getFirst();
                if (!passwords.matches(current, receipt.previousHash()) || !passwords.matches(replacement, receipt.newHash()))
                    throw new ResponseStatusException(HttpStatus.CONFLICT, "Idempotency-Key reused for different request");
                return;
            }
        }
        if (!passwords.matches(current, hashes.getFirst()))
            throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "Invalid credentials");
        String newHash = passwords.encode(replacement);
        db.update("UPDATE app_user SET password_hash=?,auth_version=auth_version+1 WHERE id=?", newHash, user);
        if (key != null) db.update("INSERT INTO password_change_receipts(user_id,idempotency_key,previous_hash,new_hash) VALUES (?,?,?,?)",
                user, key, hashes.getFirst(), newHash);
    }

    @Transactional
    public Map<String, String> register(String username, String password, String key) {
        if (key != null && !key.matches("[A-Za-z0-9._~-]{8,128}"))
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "Invalid Idempotency-Key");
        UUID id = UUID.randomUUID();
        String hash = passwords.encode(password);
        if (key != null) {
            int inserted = db.update("""
                INSERT INTO registration_receipts(idempotency_key,username,password_hash,user_id)
                VALUES (?,?,?,?) ON CONFLICT DO NOTHING
                """, key, username, hash, id);
            if (inserted == 0) {
                List<Receipt> receipts = db.query("SELECT username,password_hash,user_id FROM registration_receipts WHERE idempotency_key=?",
                    (rs, row) -> new Receipt(rs.getString(1),rs.getString(2),rs.getObject(3,UUID.class)), key);
                if (receipts.size() != 1 || !receipts.getFirst().username().equals(username)
                        || !passwords.matches(password, receipts.getFirst().passwordHash()))
                    throw new ResponseStatusException(HttpStatus.CONFLICT, "Idempotency-Key reused for different request");
                return Map.of("id", receipts.getFirst().userId().toString(), "username", username);
            }
        }
        try {
            db.update("INSERT INTO app_user(id, username, password_hash, role) VALUES (?, ?, ?, 'USER')", id, username, hash);
        } catch (DuplicateKeyException ex) {
            throw new ResponseStatusException(HttpStatus.CONFLICT, "Username already exists");
        }
        return Map.of("id", id.toString(), "username", username);
    }
}
