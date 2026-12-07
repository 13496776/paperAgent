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
import java.util.concurrent.Semaphore;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.server.ResponseStatusException;

@RestController
class AgentProxy {
    private static final long MAX_BODY = 31L * 1024 * 1024;
    private final HttpClient client = HttpClient.newBuilder().version(HttpClient.Version.HTTP_1_1).connectTimeout(Duration.ofSeconds(5)).build();
    private final Semaphore slots = new Semaphore(64);
    private final URI upstream;

    AgentProxy(@Value("${app.agent-url}") URI upstream) {
        if (!Set.of("http", "https").contains(upstream.getScheme()) || upstream.getHost() == null)
            throw new IllegalArgumentException("Invalid AGENT_URL");
        this.upstream = upstream;
    }

    @RequestMapping({"/api/sessions", "/api/sessions/**", "/api/corpus", "/api/corpus/**", "/api/settings", "/api/health"})
    void proxy(HttpServletRequest request, HttpServletResponse response) throws IOException, InterruptedException {
        if (!Set.of("GET", "POST", "DELETE").contains(request.getMethod()))
            throw new ResponseStatusException(HttpStatus.METHOD_NOT_ALLOWED);
        long length = request.getContentLengthLong();
        if (length > MAX_BODY || (length < 0 && !request.getMethod().equals("GET") && !request.getMethod().equals("DELETE")))
            throw new ResponseStatusException(HttpStatus.PAYLOAD_TOO_LARGE);
        if (!slots.tryAcquire()) throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Agent is busy");
        try {
            String path = request.getRequestURI();
            String query = request.getQueryString();
            URI destination = URI.create(upstream.toString().replaceAll("/+$", "") + path + (query == null ? "" : "?" + query));
            HttpRequest.Builder builder = HttpRequest.newBuilder(destination).timeout(Duration.ofMinutes(10));
            String authorization = request.getHeader("Authorization");
            if (authorization != null) builder.header("Authorization", authorization);
            String contentType = request.getContentType();
            if (contentType != null) builder.header("Content-Type", contentType);
            HttpRequest.BodyPublisher body = length > 0
                    ? HttpRequest.BodyPublishers.ofInputStream(() -> {
                        try { return request.getInputStream(); }
                        catch (IOException e) { throw new java.io.UncheckedIOException(e); }
                    }) : HttpRequest.BodyPublishers.noBody();
            HttpResponse<java.io.InputStream> result = client.send(builder.method(request.getMethod(), body).build(),
                    HttpResponse.BodyHandlers.ofInputStream());
            response.setStatus(result.statusCode());
            result.headers().firstValue("content-type").ifPresent(response::setContentType);
            try (var stream = result.body()) { stream.transferTo(response.getOutputStream()); }
        } catch (java.net.http.HttpTimeoutException e) {
            throw new ResponseStatusException(HttpStatus.GATEWAY_TIMEOUT, "Agent timed out");
        } catch (java.net.ConnectException e) {
            throw new ResponseStatusException(HttpStatus.BAD_GATEWAY, "Agent unavailable");
        } finally {
            slots.release();
        }
    }
}
