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
    private final String issuer, audience, adminUser, adminPassword;
    private final String dummyPasswordHash;

    AccountController(JdbcTemplate db, PasswordEncoder passwords, JwtEncoder encoder, StringRedisTemplate redis,
        @Value("${app.issuer}") String issuer, @Value("${app.audience}") String audience,
        @Value("${app.admin-user}") String adminUser, @Value("${app.admin-password}") String adminPassword) {
        this.db = db; this.passwords = passwords; this.encoder = encoder; this.redis = redis;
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
    Map<String, String> register(@Valid @RequestBody Credentials input) {
        UUID id = UUID.randomUUID();
        try {
            db.update("INSERT INTO app_user(id, username, password_hash, role) VALUES (?, ?, ?, 'USER')",
                    id, input.username(), passwords.encode(input.password()));
        } catch (DuplicateKeyException ex) {
            throw new ResponseStatusException(HttpStatus.CONFLICT, "Username already exists");
        }
        return Map.of("id", id.toString(), "username", input.username());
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
    @Transactional
    @ResponseStatus(HttpStatus.NO_CONTENT)
    void changePassword(@Valid @RequestBody PasswordChange request, @AuthenticationPrincipal Jwt jwt) {
        List<String> hashes = db.query("SELECT password_hash FROM app_user WHERE id = ?::uuid AND enabled = TRUE FOR UPDATE",
                (rs, row) -> rs.getString(1), jwt.getSubject());
        if (hashes.isEmpty() || !passwords.matches(request.currentPassword(), hashes.getFirst()))
            throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "Invalid credentials");
        db.update("UPDATE app_user SET password_hash = ?, auth_version = auth_version + 1 WHERE id = ?::uuid",
                passwords.encode(request.newPassword()), jwt.getSubject());
    }

    @GetMapping("/api/admin/users")
    List<Map<String, Object>> users(@RequestParam(defaultValue = "0") int page) {
        if (page < 0 || page > 100000) throw new ResponseStatusException(HttpStatus.BAD_REQUEST);
        return db.queryForList("SELECT id, username, role, enabled, created_at FROM app_user ORDER BY created_at DESC LIMIT 50 OFFSET ?", page * 50);
    }

    record UserStatus(@NotNull Boolean enabled) {}
    @PatchMapping("/api/admin/users/{id}")
    @Transactional
    @ResponseStatus(HttpStatus.NO_CONTENT)
    void setEnabled(@PathVariable UUID id, @Valid @RequestBody UserStatus status, @AuthenticationPrincipal Jwt actor) {
        if (id.toString().equals(actor.getSubject()) && !status.enabled())
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "Cannot disable your own account");
        List<Boolean> previous = db.query("SELECT enabled FROM app_user WHERE id = ? FOR UPDATE",
                (rs, row) -> rs.getBoolean(1), id);
        if (previous.isEmpty()) throw new ResponseStatusException(HttpStatus.NOT_FOUND);
        if (previous.getFirst() == status.enabled()) return;
        db.update("UPDATE app_user SET enabled = ? WHERE id = ?", status.enabled(), id);
        db.update("INSERT INTO account_events(id, actor_id, user_id, enabled) VALUES (?, ?::uuid, ?, ?)",
                UUID.randomUUID(), actor.getSubject(), id, status.enabled());
    }

    @GetMapping("/api/admin/account-events")
    List<Map<String, Object>> accountEvents(@RequestParam(defaultValue = "0") int page) {
        if (page < 0 || page > 100000) throw new ResponseStatusException(HttpStatus.BAD_REQUEST);
        return db.queryForList("""
                SELECT e.id, e.actor_id, actor.username AS actor_username, e.user_id, target.username AS username,
                       e.enabled, e.created_at, e.published_at
                FROM account_events e
                JOIN app_user actor ON actor.id = e.actor_id
                JOIN app_user target ON target.id = e.user_id
                ORDER BY e.created_at DESC, e.id DESC LIMIT 50 OFFSET ?
                """, page * 50);
    }
}
