package com.paperagent.backend;

import io.micrometer.core.instrument.MeterRegistry;
import java.util.concurrent.atomic.AtomicLong;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

/** Detects, but never guesses how to repair, missing delivery and stale account projections. */
@Component
class AccountReconciliation {
    private static final Logger log = LoggerFactory.getLogger(AccountReconciliation.class);
    private final JdbcTemplate db;
    private final MeterRegistry metrics;
    private final AtomicLong open = new AtomicLong();
    AccountReconciliation(JdbcTemplate db, MeterRegistry metrics) {
        this.db = db; this.metrics = metrics;
        metrics.gauge("paperagent.reconciliation.open", open);
    }

    @Scheduled(fixedDelayString = "${app.account-events.reconcile-millis:60000}", scheduler = "reconciliationScheduler")
    void reconcile() {
        try {
            db.update("""
                INSERT INTO account_reconciliation_issues(issue_type,target_id,state)
                SELECT 'MISSING_CONSUMER',e.id,'OPEN' FROM account_events e
                WHERE e.state='PUBLISHED' AND e.published_at < CURRENT_TIMESTAMP - INTERVAL '2 minutes'
                  AND NOT EXISTS (SELECT 1 FROM account_event_consumed c WHERE c.event_id=e.id AND c.consumer_name=?)
                  AND NOT EXISTS (SELECT 1 FROM account_reconciliation_issues i
                    WHERE i.issue_type='MISSING_CONSUMER' AND i.target_id=e.id AND i.state='OPEN')
                ORDER BY e.event_sequence LIMIT 100
                ON CONFLICT(issue_type,target_id) DO UPDATE SET state='OPEN',last_seen=CURRENT_TIMESTAMP
                """, AccountEventConsumer.GROUP);
            db.update("""
                INSERT INTO account_reconciliation_issues(issue_type,target_id,state)
                SELECT 'PROJECTION_MISMATCH',u.id,'OPEN' FROM app_user u JOIN account_event_projection p ON p.user_id=u.id
                WHERE u.enabled <> p.enabled AND NOT EXISTS (SELECT 1 FROM account_reconciliation_issues i
                  WHERE i.issue_type='PROJECTION_MISMATCH' AND i.target_id=u.id AND i.state='OPEN') LIMIT 100
                ON CONFLICT(issue_type,target_id) DO UPDATE SET state='OPEN',last_seen=CURRENT_TIMESTAMP
                """);
            db.update("""
                INSERT INTO account_reconciliation_issues(issue_type,target_id,state)
                SELECT 'OUTBOX_CAPACITY_MISMATCH','00000000-0000-0000-0000-000000000000'::uuid,'OPEN'
                FROM account_outbox_capacity c WHERE c.singleton=TRUE
                  AND c.outstanding <> (SELECT count(*) FROM account_events WHERE capacity_held=TRUE)
                ON CONFLICT(issue_type,target_id) DO UPDATE SET state='OPEN',last_seen=CURRENT_TIMESTAMP
                """);
            db.update("""
                WITH resolved AS (SELECT i.issue_type,i.target_id FROM account_reconciliation_issues i
                  WHERE i.state='OPEN' AND i.issue_type='MISSING_CONSUMER'
                    AND EXISTS (SELECT 1 FROM account_event_consumed c WHERE c.event_id=i.target_id AND c.consumer_name=?)
                  LIMIT 100)
                UPDATE account_reconciliation_issues i SET state='RESOLVED',last_seen=CURRENT_TIMESTAMP
                FROM resolved r WHERE i.issue_type=r.issue_type AND i.target_id=r.target_id
                """, AccountEventConsumer.GROUP);
            db.update("""
                WITH resolved AS (SELECT i.issue_type,i.target_id FROM account_reconciliation_issues i
                  WHERE i.state='OPEN' AND i.issue_type='PROJECTION_MISMATCH'
                    AND EXISTS (SELECT 1 FROM app_user u JOIN account_event_projection p ON p.user_id=u.id
                                WHERE u.id=i.target_id AND u.enabled=p.enabled) LIMIT 100)
                UPDATE account_reconciliation_issues i SET state='RESOLVED',last_seen=CURRENT_TIMESTAMP
                FROM resolved r WHERE i.issue_type=r.issue_type AND i.target_id=r.target_id
                """);
            db.update("""
                UPDATE account_reconciliation_issues i SET state='RESOLVED',last_seen=CURRENT_TIMESTAMP
                WHERE i.issue_type='OUTBOX_CAPACITY_MISMATCH' AND i.state='OPEN' AND EXISTS (
                  SELECT 1 FROM account_outbox_capacity c WHERE c.singleton=TRUE
                    AND c.outstanding = (SELECT count(*) FROM account_events WHERE capacity_held=TRUE))
                """);
            Long count = db.queryForObject("SELECT count(*) FROM account_reconciliation_issues WHERE state='OPEN'", Long.class);
            open.set(count == null ? 0 : count);
            metrics.counter("paperagent.reconciliation", "outcome", "success").increment();
        } catch (RuntimeException ex) {
            metrics.counter("paperagent.reconciliation", "outcome", "failure").increment();
            log.warn("Account reconciliation failed: {}", ex.getClass().getSimpleName());
        }
    }
}
