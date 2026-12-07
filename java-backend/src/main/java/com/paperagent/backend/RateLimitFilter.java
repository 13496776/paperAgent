package com.paperagent.backend;

import jakarta.servlet.FilterChain;
import jakarta.servlet.ServletException;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.ArrayList;
import java.util.HexFormat;
import java.util.List;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.data.redis.core.script.DefaultRedisScript;
import org.springframework.security.core.Authentication;
import org.springframework.security.core.context.SecurityContextHolder;
import org.springframework.web.filter.OncePerRequestFilter;

/** Fixed windows are shared by backend instances. Forwarded IP headers are not trusted. */
class RateLimitFilter extends OncePerRequestFilter {
    private static final DefaultRedisScript<Long> LIMIT = new DefaultRedisScript<>("""
        for i, key in ipairs(KEYS) do
          local current = tonumber(redis.call('GET', key) or '0')
          if current >= tonumber(ARGV[i]) then
            local ttl = redis.call('PTTL', key)
            if ttl < 0 then
              redis.call('PEXPIRE', key, ARGV[#KEYS + 1])
              ttl = tonumber(ARGV[#KEYS + 1])
            end
            if ttl == 0 then ttl = 1 end
            return ttl
          end
        end
        for _, key in ipairs(KEYS) do
          local count = redis.call('INCR', key)
          if count == 1 then redis.call('PEXPIRE', key, ARGV[#KEYS + 1]) end
        end
        return 0
        """, Long.class);

    private final StringRedisTemplate redis;
    private final int globalLimit;
    private final int userLimit;
    private final int authIpLimit;
    private final long windowMillis;

    RateLimitFilter(StringRedisTemplate redis, int globalLimit, int userLimit, int authIpLimit, long windowMillis) {
        if (globalLimit < 1 || userLimit < 1 || authIpLimit < 1 || windowMillis < 1000) {
            throw new IllegalArgumentException("Rate limits and window must be positive");
        }
        this.redis = redis;
        this.globalLimit = globalLimit;
        this.userLimit = userLimit;
        this.authIpLimit = authIpLimit;
        this.windowMillis = windowMillis;
    }

    @Override
    protected boolean shouldNotFilter(HttpServletRequest request) {
        return !request.getRequestURI().startsWith("/api/");
    }

    @Override
    protected void doFilterInternal(HttpServletRequest request, HttpServletResponse response, FilterChain chain)
            throws ServletException, IOException {
        List<String> keys = new ArrayList<>();
        List<String> limits = new ArrayList<>();
        keys.add("rate:{paperagent}:global");
        limits.add(Integer.toString(globalLimit));

        String path = request.getRequestURI();
        if (path.equals("/api/auth/login") || path.equals("/api/auth/register")) {
            keys.add("rate:{paperagent}:auth:" + hash(request.getRemoteAddr()));
            limits.add(Integer.toString(authIpLimit));
        }
        Authentication authentication = SecurityContextHolder.getContext().getAuthentication();
        if (authentication != null && authentication.isAuthenticated()
                && !"anonymousUser".equals(authentication.getPrincipal())) {
            keys.add("rate:{paperagent}:user:" + hash(authentication.getName()));
            limits.add(Integer.toString(userLimit));
        }
        limits.add(Long.toString(windowMillis));

        try {
            Long retryMillis = redis.execute(LIMIT, keys, limits.toArray());
            if (retryMillis == null) {
                response.setStatus(503);
                return;
            }
            if (retryMillis > 0) {
                response.setHeader("Retry-After", Long.toString(Math.max(1, (retryMillis + 999) / 1000)));
                response.setStatus(429);
                return;
            }
        } catch (org.springframework.dao.DataAccessException ex) {
            response.setStatus(503);
            return;
        }
        chain.doFilter(request, response);
    }

    private static String hash(String value) {
        try {
            return HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(value.getBytes(StandardCharsets.UTF_8)));
        } catch (NoSuchAlgorithmException ex) {
            throw new IllegalStateException(ex);
        }
    }
}
