package com.paperagent.backend;

import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import java.io.IOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.Semaphore;
import java.util.concurrent.ScheduledThreadPoolExecutor;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import jakarta.annotation.PreDestroy;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.server.ResponseStatusException;
import io.micrometer.core.instrument.MeterRegistry;

@RestController
class AgentProxy {
    private static final long MAX_BODY = 31L * 1024 * 1024;
    private final HttpClient client = HttpClient.newBuilder().version(HttpClient.Version.HTTP_1_1).connectTimeout(Duration.ofSeconds(5)).build();
    private final Semaphore slots = new Semaphore(64);
    private final URI upstream;
    private final AgentIdempotency idempotency;
    private final MeterRegistry metrics;
    private final AgentCircuitBreaker breaker;
    private final long readTimeoutSeconds;
    private final ScheduledThreadPoolExecutor deadlines = new ScheduledThreadPoolExecutor(1, task -> {
        Thread thread = new Thread(task, "agent-read-deadline"); thread.setDaemon(true); return thread;
    });

    AgentProxy(@Value("${app.agent-url}") URI upstream, AgentIdempotency idempotency, MeterRegistry metrics, AgentCircuitBreaker breaker,
               @Value("${app.agent-read-timeout-seconds:600}") long readTimeoutSeconds) {
        if (!Set.of("http", "https").contains(upstream.getScheme()) || upstream.getHost() == null)
            throw new IllegalArgumentException("Invalid AGENT_URL");
        if (readTimeoutSeconds < 1) throw new IllegalArgumentException("Invalid Agent response read timeout");
        this.upstream = upstream;
        this.idempotency = idempotency; this.metrics = metrics; this.breaker = breaker;
        this.readTimeoutSeconds = readTimeoutSeconds;
        deadlines.setRemoveOnCancelPolicy(true);
        metrics.gauge("paperagent.agent.available_slots", slots, Semaphore::availablePermits);
    }

    @PreDestroy void shutdownDeadlines() { deadlines.shutdownNow(); }

    @RequestMapping({"/api/sessions", "/api/sessions/**", "/api/corpus", "/api/corpus/**", "/api/settings", "/api/health"})
    void proxy(HttpServletRequest request, HttpServletResponse response) throws IOException, InterruptedException {
        if (!Set.of("GET", "POST", "DELETE").contains(request.getMethod()))
            throw new ResponseStatusException(HttpStatus.METHOD_NOT_ALLOWED);
        long length = request.getContentLengthLong();
        if (length > MAX_BODY || (length < 0 && !request.getMethod().equals("GET") && !request.getMethod().equals("DELETE")))
            throw new ResponseStatusException(HttpStatus.PAYLOAD_TOO_LARGE);
        if (!slots.tryAcquire()) {
            metrics.counter("paperagent.agent.overload").increment();
            throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Agent is busy");
        }
        UUID actor = null;
        String idempotencyKey = request.getHeader("Idempotency-Key");
        boolean reserved = false;
        AgentCircuitBreaker.Permit permit = null;
        boolean recorded = false;
        try {
            String path = request.getRequestURI();
            String query = request.getQueryString();
            URI destination = URI.create(upstream.toString().replaceAll("/+$", "") + path + (query == null ? "" : "?" + query));
            byte[] buffered = null;
            if (idempotencyKey != null && Set.of("POST", "DELETE").contains(request.getMethod())) {
                if (length > AgentIdempotency.LIMIT || (request.getContentType() != null
                        && request.getContentType().toLowerCase(java.util.Locale.ROOT).startsWith("multipart/")))
                    throw new ResponseStatusException(HttpStatus.PAYLOAD_TOO_LARGE, "Idempotent requests require a non-multipart body up to 1 MiB");
                buffered = request.getInputStream().readNBytes(AgentIdempotency.LIMIT + 1);
                if (buffered.length > AgentIdempotency.LIMIT) throw new ResponseStatusException(HttpStatus.PAYLOAD_TOO_LARGE);
                actor = UUID.fromString(request.getUserPrincipal().getName());
                AgentIdempotency.Receipt receipt = idempotency.reserve(actor, idempotencyKey, request.getMethod(),
                        path + (query == null ? "" : "?" + query), request.getContentType(), buffered);
                if (receipt != null) {
                    response.setStatus(receipt.status());
                    if (receipt.contentType() != null) response.setContentType(receipt.contentType());
                    response.setHeader("Idempotency-Replayed", "true");
                    if (receipt.body() != null) response.getOutputStream().write(receipt.body());
                    return;
                }
                reserved = true;
            }
            permit = breaker.acquire();
            if (permit == null) {
                if (reserved) { idempotency.abandonBeforeSend(actor, idempotencyKey); reserved = false; }
                throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Agent circuit is open");
            }
            HttpRequest.Builder builder = HttpRequest.newBuilder(destination).timeout(Duration.ofMinutes(10));
            Object traceId = request.getAttribute("paperagent.traceId");
            if (traceId instanceof String id) builder.header("X-Trace-Id", id);
            String authorization = request.getHeader("Authorization");
            if (authorization != null) builder.header("Authorization", authorization);
            String contentType = request.getContentType();
            if (contentType != null) builder.header("Content-Type", contentType);
            HttpRequest.BodyPublisher body = buffered != null ? HttpRequest.BodyPublishers.ofByteArray(buffered) : length > 0
                    ? HttpRequest.BodyPublishers.ofInputStream(() -> {
                        try { return request.getInputStream(); }
                        catch (IOException e) { throw new java.io.UncheckedIOException(e); }
                    }) : HttpRequest.BodyPublishers.noBody();
            HttpResponse<java.io.InputStream> result = client.send(builder.method(request.getMethod(), body).build(),
                    HttpResponse.BodyHandlers.ofInputStream());
            String resultType = result.headers().firstValue("content-type").orElse(null);
            try (var stream = result.body()) {
                AtomicBoolean timedOut = new AtomicBoolean();
                var deadline = deadlines.schedule(() -> {
                    timedOut.set(true);
                    Thread.ofVirtual().start(() -> { try { stream.close(); } catch (IOException ignored) { } });
                }, readTimeoutSeconds, TimeUnit.SECONDS);
                try {
                if (reserved) {
                    byte[] head = stream.readNBytes(AgentIdempotency.LIMIT + 1);
                    if (timedOut.get()) throw new java.net.http.HttpTimeoutException("Agent response read timed out");
                    if (head.length <= AgentIdempotency.LIMIT) deadline.cancel(false); // EOF already reached.
                    if (result.statusCode() >= 500 || head.length > AgentIdempotency.LIMIT) {
                        idempotency.unknown(actor, idempotencyKey);
                    } else {
                        idempotency.complete(actor, idempotencyKey, result.statusCode(), resultType, head);
                    }
                    reserved = false;
                    response.setStatus(result.statusCode());
                    if (resultType != null) response.setContentType(resultType);
                    response.getOutputStream().write(head);
                    if (head.length > AgentIdempotency.LIMIT) stream.transferTo(response.getOutputStream());
                } else {
                    response.setStatus(result.statusCode());
                    if (resultType != null) response.setContentType(resultType);
                    stream.transferTo(response.getOutputStream());
                }
                if (timedOut.get()) throw new java.net.http.HttpTimeoutException("Agent response read timed out");
                } catch (IOException ex) {
                    if (timedOut.get()) throw new java.net.http.HttpTimeoutException("Agent response read timed out");
                    throw ex;
                } finally { deadline.cancel(false); }
            }
            breaker.complete(permit, result.statusCode() < 500);
            recorded = true;
        } catch (java.net.http.HttpTimeoutException e) {
            throw new ResponseStatusException(HttpStatus.GATEWAY_TIMEOUT, "Agent timed out");
        } catch (java.net.ConnectException e) {
            throw new ResponseStatusException(HttpStatus.BAD_GATEWAY, "Agent unavailable");
        } finally {
            if (permit != null && !recorded) breaker.complete(permit, false);
            if (reserved) {
                try { idempotency.unknown(actor, idempotencyKey); }
                catch (RuntimeException ex) { metrics.counter("paperagent.agent.idempotency", "outcome", "record_error").increment(); }
            }
            slots.release();
        }
    }
}
