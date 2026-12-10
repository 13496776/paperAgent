package com.paperagent.backend;

import jakarta.servlet.FilterChain;
import jakarta.servlet.ServletException;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import java.io.IOException;
import java.util.UUID;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.slf4j.MDC;
import org.springframework.core.Ordered;
import org.springframework.core.annotation.Order;
import org.springframework.stereotype.Component;
import org.springframework.web.filter.OncePerRequestFilter;

/** Correlates ingress, agent proxy and outbox without logging bodies or credentials. */
@Component
@Order(Ordered.HIGHEST_PRECEDENCE)
class TraceFilter extends OncePerRequestFilter {
    private static final Logger log = LoggerFactory.getLogger(TraceFilter.class);
    @Override protected void doFilterInternal(HttpServletRequest request, HttpServletResponse response, FilterChain chain)
            throws ServletException, IOException {
        String supplied = request.getHeader("X-Trace-Id");
        String traceId = supplied != null && supplied.matches("[0-9a-f]{32}") && !supplied.equals("0".repeat(32))
                ? supplied : UUID.randomUUID().toString().replace("-", "");
        response.setHeader("X-Trace-Id", traceId);
        request.setAttribute("paperagent.traceId", traceId);
        MDC.put("traceId", traceId);
        long start = System.nanoTime();
        try {
            chain.doFilter(request, response);
        } finally {
            log.info("request trace_id={} method={} status={} duration_ms={}", traceId, request.getMethod(),
                    response.getStatus(), (System.nanoTime() - start) / 1_000_000);
            MDC.remove("traceId");
        }
    }
}
