package com.paperagent.backend;

import jakarta.validation.Valid;
import jakarta.validation.constraints.AssertTrue;
import java.nio.charset.StandardCharsets;
import jakarta.validation.constraints.Pattern;
import jakarta.validation.constraints.NotNull;
import jakarta.validation.constraints.Size;
import java.time.Duration;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.ApplicationArguments;
import org.springframework.boot.ApplicationRunner;
import org.springframework.dao.DuplicateKeyException;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.http.HttpStatus;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.security.core.annotation.AuthenticationPrincipal;
import org.springframework.security.crypto.password.PasswordEncoder;
import org.springframework.security.oauth2.jose.jws.MacAlgorithm;
import org.springframework.security.oauth2.jwt.*;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.server.ResponseStatusException;

@RestController
class AccountController implements ApplicationRunner {
    private final JdbcTemplate db;
    private final PasswordEncoder passwords;
    private final JwtEncoder encoder;
    private final StringRedisTemplate redis;
    private final AccountWriteService accountWrites;
    private final RegistrationService registrations;
    private final String issuer, audience, adminUser, adminPassword;
    private final String dummyPasswordHash;

    AccountController(JdbcTemplate db, PasswordEncoder passwords, JwtEncoder encoder, StringRedisTemplate redis, AccountWriteService accountWrites, RegistrationService registrations,
        @Value("${app.issuer}") String issuer, @Value("${app.audience}") String audience,
        @Value("${app.admin-user}") String adminUser, @Value("${app.admin-password}") String adminPassword) {
        this.db = db; this.passwords = passwords; this.encoder = encoder; this.redis = redis; this.accountWrites = accountWrites; this.registrations = registrations;
        this.issuer = issuer; this.audience = audience; this.adminUser = adminUser; this.adminPassword = adminPassword;
        this.dummyPasswordHash = passwords.encode(UUID.randomUUID().toString());
    }

    record Credentials(@NotNull @Pattern(regexp = "[A-Za-z0-9_.-]{3,64}") String username,
                       @NotNull @Size(min = 8, max = 72)
                       @Pattern(regexp = "(?s)(?=.*[A-Za-z])(?=.*[0-9]).*") String password) {
        @AssertTrue
        public boolean isPasswordByteLengthValid() {
            return password == null || password.getBytes(StandardCharsets.UTF_8).length <= 72;
        }
    }
    record LoginCredentials(@NotNull @Pattern(regexp = "[A-Za-z0-9_.-]{3,64}") String username,
                            @NotNull @Size(min = 1, max = 72) String password) {
        @AssertTrue
        public boolean isPasswordByteLengthValid() {
            return password == null || password.getBytes(StandardCharsets.UTF_8).length <= 72;
        }
    }
    record User(String id, String username, String hash, String role, boolean enabled, long authVersion) {}

    @Override public void run(ApplicationArguments args) {
        if (adminUser.isBlank() && adminPassword.isBlank()) return;
        if (!adminUser.matches("[A-Za-z0-9_.-]{3,64}") || adminPassword.length() < 8 || adminPassword.length() > 72
                || adminPassword.getBytes(StandardCharsets.UTF_8).length > 72
                || !adminPassword.matches("(?s)(?=.*[A-Za-z])(?=.*[0-9]).*"))
            throw new IllegalStateException("Invalid bootstrap administrator credentials");
        db.update("INSERT INTO app_user(id, username, password_hash, role) VALUES (?, ?, ?, 'ADMIN') ON CONFLICT (username) DO NOTHING",
                UUID.randomUUID(), adminUser, passwords.encode(adminPassword));
    }

    @PostMapping("/api/auth/register")
    @ResponseStatus(HttpStatus.CREATED)
    Map<String, String> register(@Valid @RequestBody Credentials input,
            @RequestHeader(value = "Idempotency-Key", required = false) String key) {
        return registrations.register(input.username(), input.password(), key);
    }

    @PostMapping("/api/auth/login")
    Map<String, Object> login(@Valid @RequestBody LoginCredentials input) {
        List<User> users = db.query("SELECT id, username, password_hash, role, enabled, auth_version FROM app_user WHERE username = ?",
            (rs, n) -> new User(rs.getString(1), rs.getString(2), rs.getString(3), rs.getString(4), rs.getBoolean(5), rs.getLong(6)), input.username());
        String hash = users.isEmpty() ? dummyPasswordHash : users.getFirst().hash();
        boolean matches = passwords.matches(input.password(), hash);
        if (users.isEmpty() || !users.getFirst().enabled() || !matches)
            throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "Invalid credentials");
        User user = users.getFirst();
        Instant now = Instant.now();
        String jti = UUID.randomUUID().toString();
        JwtClaimsSet claims = JwtClaimsSet.builder().issuer(issuer).audience(List.of(audience)).subject(user.id())
                .issuedAt(now).expiresAt(now.plusSeconds(3600)).id(jti).claim("auth_version", user.authVersion()).build();
        String token = encoder.encode(JwtEncoderParameters.from(JwsHeader.with(MacAlgorithm.HS256).build(), claims)).getTokenValue();
        redis.opsForValue().set("auth:token:" + jti, user.id(), Duration.ofHours(1));
        return Map.of("accessToken", token, "expiresIn", 3600, "role", user.role());
    }

    @PostMapping("/api/auth/logout")
    @ResponseStatus(HttpStatus.NO_CONTENT)
    void logout(@AuthenticationPrincipal Jwt jwt) { redis.delete("auth:token:" + jwt.getId()); }

    @GetMapping("/api/auth/me")
    Map<String, Object> me(@AuthenticationPrincipal Jwt jwt) {
        return db.queryForMap("SELECT id, username, role, enabled, created_at FROM app_user WHERE id = ?::uuid", jwt.getSubject());
    }

    record PasswordChange(@NotNull @Size(min = 1, max = 72) String currentPassword,
            @NotNull @Size(min = 8, max = 72)
            @Pattern(regexp = "(?s)(?=.*[A-Za-z])(?=.*[0-9]).*") String newPassword) {
        @AssertTrue
        public boolean isPasswordByteLengthValid() {
            return newPassword == null || newPassword.getBytes(StandardCharsets.UTF_8).length <= 72;
        }
    }

    @PutMapping("/api/auth/password")
    @ResponseStatus(HttpStatus.NO_CONTENT)
    void changePassword(@Valid @RequestBody PasswordChange request, @AuthenticationPrincipal Jwt jwt,
                        @RequestHeader(value = "Idempotency-Key", required = false) String key) {
        registrations.changePassword(UUID.fromString(jwt.getSubject()), request.currentPassword(), request.newPassword(), key);
    }

    @GetMapping("/api/admin/users")
    List<Map<String, Object>> users(@RequestParam(defaultValue = "0") int page) {
        if (page < 0 || page > 100000) throw new ResponseStatusException(HttpStatus.BAD_REQUEST);
        return db.queryForList("SELECT id, username, role, enabled, created_at FROM app_user ORDER BY created_at DESC LIMIT 50 OFFSET ?", page * 50);
    }

    record UserStatus(@NotNull Boolean enabled) {}
    @PatchMapping("/api/admin/users/{id}")
    @ResponseStatus(HttpStatus.NO_CONTENT)
    void setEnabled(@PathVariable UUID id, @Valid @RequestBody UserStatus status, @AuthenticationPrincipal Jwt actor,
                    @RequestHeader(value = "Idempotency-Key", required = false) String key) {
        accountWrites.setEnabled(UUID.fromString(actor.getSubject()), id, status.enabled(), key);
    }

    @GetMapping("/api/admin/account-events")
    List<Map<String, Object>> accountEvents(@RequestParam(defaultValue = "0") int page) {
        if (page < 0 || page > 100000) throw new ResponseStatusException(HttpStatus.BAD_REQUEST);
        return db.queryForList("""
                SELECT e.id, e.actor_id, actor.username AS actor_username, e.user_id, target.username AS username,
                       e.enabled, e.created_at, e.published_at, e.event_sequence, e.state, e.attempts, e.last_error, e.trace_id
                FROM account_events e
                JOIN app_user actor ON actor.id = e.actor_id
                JOIN app_user target ON target.id = e.user_id
                ORDER BY e.created_at DESC, e.id DESC LIMIT 50 OFFSET ?
                """, page * 50);
    }

    @GetMapping("/api/admin/account-events/dead")
    List<Map<String, Object>> deadEvents(@RequestParam(defaultValue = "0") int page) {
        if (page < 0 || page > 100000) throw new ResponseStatusException(HttpStatus.BAD_REQUEST);
        return db.queryForList("""
                SELECT id,user_id,event_sequence,attempts,last_error,created_at,trace_id FROM account_events
                WHERE state='DEAD' ORDER BY event_sequence LIMIT 50 OFFSET ?
                """, page * 50);
    }

    @PostMapping("/api/admin/account-events/{id}/redrive")
    @Transactional
    @ResponseStatus(HttpStatus.NO_CONTENT)
    void redrive(@PathVariable UUID id, @AuthenticationPrincipal Jwt actor) {
        int changed = db.update("""
                UPDATE account_events SET state='PENDING', attempts=0,next_attempt_at=CURRENT_TIMESTAMP,
                  claim_token=NULL,lease_until=NULL,last_error=NULL WHERE id=? AND state='DEAD'
                """, id);
        if (changed != 1) throw new ResponseStatusException(HttpStatus.CONFLICT, "Event is not dead");
        db.update("INSERT INTO account_event_redrives(id,event_id,actor_id) VALUES (?,?,?::uuid)",
                UUID.randomUUID(), id, actor.getSubject());
    }

    @GetMapping("/api/admin/consumer-dead-letters")
    List<Map<String, Object>> consumerDeadLetters(@RequestParam(defaultValue = "0") int page) {
        if (page < 0 || page > 100000) throw new ResponseStatusException(HttpStatus.BAD_REQUEST);
        return db.queryForList("""
                SELECT id,stream_id,event_id,error,deliveries,state,redrive_attempts,redrive_error,created_at,updated_at FROM account_consumer_dead_letters
                ORDER BY created_at DESC LIMIT 50 OFFSET ?
                """, page * 50);
    }

    @PostMapping("/api/admin/consumer-dead-letters/{id}/redrive")
    @Transactional
    @ResponseStatus(HttpStatus.ACCEPTED)
    void redriveConsumer(@PathVariable UUID id, @AuthenticationPrincipal Jwt actor) {
        UUID redriveId = UUID.randomUUID();
        int changed = db.update("""
                UPDATE account_consumer_dead_letters SET state='REDRIVE',redrive_id=?,redrive_attempts=0,
                  redrive_next_at=CURRENT_TIMESTAMP,redrive_error=NULL,updated_at=CURRENT_TIMESTAMP
                WHERE id=? AND state='DEAD'
                """, redriveId, id);
        if (changed != 1) throw new ResponseStatusException(HttpStatus.CONFLICT, "Dead letter cannot be redriven");
        db.update("INSERT INTO account_consumer_redrives(id,dead_letter_id,actor_id) VALUES (?,?,?::uuid)",
                redriveId, id, actor.getSubject());
    }

    @GetMapping("/api/admin/reconciliation-issues")
    List<Map<String, Object>> reconciliationIssues(@RequestParam(defaultValue = "0") int page) {
        if (page < 0 || page > 100000) throw new ResponseStatusException(HttpStatus.BAD_REQUEST);
        return db.queryForList("""
                SELECT issue_type,target_id,state,first_seen,last_seen FROM account_reconciliation_issues
                WHERE state='OPEN' ORDER BY last_seen DESC LIMIT 50 OFFSET ?
                """, page * 50);
    }

    @GetMapping("/api/admin/uncertain-agent-requests")
    List<Map<String, Object>> uncertainAgentRequests(@RequestParam(defaultValue = "0") int page) {
        if (page < 0 || page > 100000) throw new ResponseStatusException(HttpStatus.BAD_REQUEST);
        return db.queryForList("""
                SELECT actor_id,idempotency_key,state,created_at,updated_at FROM agent_request_idempotency
                WHERE state='UNKNOWN' OR (state='IN_FLIGHT' AND created_at < CURRENT_TIMESTAMP - INTERVAL '15 minutes')
                ORDER BY created_at LIMIT 50 OFFSET ?
                """, page * 50);
    }
}
