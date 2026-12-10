package com.paperagent.backend;

import java.nio.charset.StandardCharsets;
import java.time.Instant;
import java.util.List;
import io.micrometer.core.instrument.MeterRegistry;
import javax.crypto.spec.SecretKeySpec;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.http.HttpStatus;
import org.springframework.security.authentication.AbstractAuthenticationToken;
import org.springframework.security.config.Customizer;
import org.springframework.security.config.annotation.web.builders.HttpSecurity;
import org.springframework.security.config.http.SessionCreationPolicy;
import org.springframework.security.core.authority.SimpleGrantedAuthority;
import org.springframework.security.oauth2.core.*;
import org.springframework.security.oauth2.jose.jws.MacAlgorithm;
import org.springframework.security.oauth2.jwt.*;
import org.springframework.security.oauth2.server.resource.authentication.JwtAuthenticationToken;
import org.springframework.security.web.SecurityFilterChain;
import org.springframework.security.crypto.bcrypt.BCryptPasswordEncoder;
import org.springframework.security.crypto.password.PasswordEncoder;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.data.redis.core.StringRedisTemplate;

@Configuration
class SecurityConfig {
    record AccountAccess(String role, long version) {}

    @Bean PasswordEncoder passwordEncoder() { return new BCryptPasswordEncoder(); }

    @Bean SecretKeySpec jwtSecret(@Value("${app.jwt-key}") String key) {
        byte[] bytes = key.getBytes(StandardCharsets.UTF_8);
        if (bytes.length < 32) throw new IllegalStateException("CORECODER_JWT_KEY must contain at least 32 UTF-8 bytes");
        return new SecretKeySpec(bytes, "HmacSHA256");
    }

    @Bean JwtEncoder jwtEncoder(SecretKeySpec key) {
        return new NimbusJwtEncoder(new com.nimbusds.jose.jwk.source.ImmutableSecret<>(key));
    }

    @Bean JwtDecoder jwtDecoder(SecretKeySpec key, @Value("${app.issuer}") String issuer,
            @Value("${app.audience}") String audience) {
        NimbusJwtDecoder decoder = NimbusJwtDecoder.withSecretKey(key).macAlgorithm(MacAlgorithm.HS256).build();
        OAuth2TokenValidator<Jwt> audienceValidator = token -> token.getAudience().contains(audience)
                ? OAuth2TokenValidatorResult.success()
                : OAuth2TokenValidatorResult.failure(new OAuth2Error("invalid_token"));
        decoder.setJwtValidator(new DelegatingOAuth2TokenValidator<>(JwtValidators.createDefaultWithIssuer(issuer), audienceValidator));
        return decoder;
    }

    @Bean SecurityFilterChain security(HttpSecurity http, JdbcTemplate db, StringRedisTemplate redis, MeterRegistry metrics,
            @Value("${app.rate-limit.global-per-window:1200}") int globalLimit,
            @Value("${app.rate-limit.user-per-window:120}") int userLimit,
            @Value("${app.rate-limit.auth-ip-per-window:20}") int authIpLimit,
            @Value("${app.auth-concurrency:8}") int authConcurrency,
            @Value("${app.rate-limit.window-millis:60000}") long windowMillis) throws Exception {
        http.csrf(csrf -> csrf.disable())
            .sessionManagement(s -> s.sessionCreationPolicy(SessionCreationPolicy.STATELESS))
            .authorizeHttpRequests(a -> a
                .dispatcherTypeMatchers(jakarta.servlet.DispatcherType.ERROR).permitAll()
                .requestMatchers("/api/auth/register", "/api/auth/login", "/actuator/health", "/actuator/health/liveness", "/actuator/health/readiness").permitAll()
                .requestMatchers("/api/admin/**").hasRole("ADMIN")
                .requestMatchers("/actuator/metrics/**").hasRole("ADMIN")
                .anyRequest().authenticated())
            .oauth2ResourceServer(o -> o.jwt(j -> j.jwtAuthenticationConverter(jwt -> {
                String id = jwt.getSubject();
                String jti = jwt.getId();
                if (id == null || jti == null || !Boolean.TRUE.equals(redis.hasKey("auth:token:" + jti))) throw new org.springframework.security.authentication.BadCredentialsException("Invalid or revoked token");
                List<AccountAccess> accounts;
                try {
                    accounts = db.query("SELECT role, auth_version FROM app_user WHERE id = ?::uuid AND enabled = TRUE",
                            (rs, row) -> new AccountAccess(rs.getString(1), rs.getLong(2)), id);
                } catch (org.springframework.dao.DataAccessException ex) {
                    throw new org.springframework.security.authentication.BadCredentialsException("Invalid or revoked token");
                }
                Object versionClaim = jwt.getClaim("auth_version");
                if (versionClaim != null && !(versionClaim instanceof Number))
                    throw new org.springframework.security.authentication.BadCredentialsException("Invalid token version");
                long tokenVersion = versionClaim == null ? 0 : ((Number) versionClaim).longValue();
                if (accounts.size() != 1 || accounts.getFirst().version() != tokenVersion)
                    throw new org.springframework.security.authentication.BadCredentialsException("Invalid or revoked token");
                return new JwtAuthenticationToken(jwt, List.of(new SimpleGrantedAuthority("ROLE_" + accounts.getFirst().role())), id);
            })));
        http.addFilterBefore(new RateLimitFilter(redis, globalLimit, userLimit, authIpLimit, windowMillis, authConcurrency, metrics),
                org.springframework.security.web.access.intercept.AuthorizationFilter.class);
        return http.build();
    }
}
