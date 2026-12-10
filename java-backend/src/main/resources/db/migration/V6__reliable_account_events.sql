-- Backfill legacy rows in their prior chronological order, then allocate new
-- sequences while holding the account row lock in the business transaction.
CREATE SEQUENCE account_event_sequence_seq;
ALTER TABLE account_events ADD COLUMN event_sequence BIGINT;
WITH ordered AS (SELECT id,row_number() OVER (ORDER BY created_at,id) AS sequence FROM account_events)
UPDATE account_events e SET event_sequence=ordered.sequence FROM ordered WHERE e.id=ordered.id;
SELECT setval('account_event_sequence_seq',COALESCE(max(event_sequence),0)+1,FALSE) FROM account_events;
ALTER TABLE account_events ALTER COLUMN event_sequence SET DEFAULT nextval('account_event_sequence_seq');
ALTER TABLE account_events ALTER COLUMN event_sequence SET NOT NULL;
ALTER SEQUENCE account_event_sequence_seq OWNED BY account_events.event_sequence;
ALTER TABLE account_events ADD COLUMN state VARCHAR(16) NOT NULL DEFAULT 'PENDING';
ALTER TABLE account_events ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE account_events ADD COLUMN next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP;
ALTER TABLE account_events ADD COLUMN claim_token UUID;
ALTER TABLE account_events ADD COLUMN lease_until TIMESTAMPTZ;
ALTER TABLE account_events ADD COLUMN last_error VARCHAR(256);
ALTER TABLE account_events ADD COLUMN trace_id VARCHAR(32);
ALTER TABLE account_events ADD COLUMN capacity_held BOOLEAN NOT NULL DEFAULT TRUE;
UPDATE account_events SET state = 'PUBLISHED' WHERE published_at IS NOT NULL;
UPDATE account_events SET capacity_held = FALSE WHERE published_at IS NOT NULL;
ALTER TABLE account_events ADD CONSTRAINT account_event_state_check CHECK (state IN ('PENDING','IN_FLIGHT','PUBLISHED','DEAD'));
CREATE UNIQUE INDEX account_event_sequence ON account_events(event_sequence);
CREATE INDEX account_events_dispatch ON account_events(state, next_attempt_at, event_sequence) WHERE state <> 'PUBLISHED';
CREATE INDEX account_events_user_order ON account_events(user_id, event_sequence) WHERE state <> 'PUBLISHED';
CREATE TABLE account_outbox_capacity (
    singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
    outstanding BIGINT NOT NULL CHECK (outstanding >= 0)
);
INSERT INTO account_outbox_capacity(singleton,outstanding)
SELECT TRUE,count(*) FROM account_events WHERE capacity_held=TRUE;
CREATE TABLE account_event_redrives (
    id UUID PRIMARY KEY,
    event_id UUID NOT NULL REFERENCES account_events(id),
    actor_id UUID NOT NULL REFERENCES app_user(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE request_idempotency (
    actor_id UUID NOT NULL REFERENCES app_user(id),
    operation VARCHAR(64) NOT NULL,
    idempotency_key VARCHAR(128) NOT NULL,
    request_hash CHAR(64) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(actor_id, operation, idempotency_key)
);
CREATE TABLE account_event_consumed (
    consumer_name VARCHAR(64) NOT NULL,
    event_id UUID NOT NULL REFERENCES account_events(id),
    consumed_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(consumer_name, event_id)
);
CREATE TABLE account_event_projection (
    user_id UUID PRIMARY KEY REFERENCES app_user(id),
    enabled BOOLEAN NOT NULL,
    last_sequence BIGINT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE account_consumer_dead_letters (
    id UUID PRIMARY KEY,
    stream_id VARCHAR(64) NOT NULL UNIQUE,
    event_id UUID,
    payload JSONB NOT NULL,
    error VARCHAR(256) NOT NULL,
    deliveries INTEGER NOT NULL,
    state VARCHAR(16) NOT NULL DEFAULT 'DEAD' CHECK (state IN ('DEAD','REDRIVE','REDRIVEN')),
    redrive_id UUID,
    redrive_attempts INTEGER NOT NULL DEFAULT 0,
    redrive_next_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    redrive_error VARCHAR(256),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX account_consumer_dead_redrive ON account_consumer_dead_letters(created_at) WHERE state='REDRIVE';
CREATE INDEX account_consumer_dead_open ON account_consumer_dead_letters(created_at) WHERE state='DEAD';
CREATE TABLE account_consumer_redrives (
    id UUID PRIMARY KEY,
    dead_letter_id UUID NOT NULL REFERENCES account_consumer_dead_letters(id),
    actor_id UUID NOT NULL REFERENCES app_user(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE agent_request_idempotency (
    actor_id UUID NOT NULL REFERENCES app_user(id),
    idempotency_key VARCHAR(128) NOT NULL,
    request_hash CHAR(64) NOT NULL,
    state VARCHAR(16) NOT NULL CHECK (state IN ('IN_FLIGHT','COMPLETED','UNKNOWN')),
    status_code INTEGER,
    content_type VARCHAR(255),
    response_body BYTEA,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(actor_id,idempotency_key)
);
CREATE INDEX agent_request_unknown ON agent_request_idempotency(updated_at) WHERE state <> 'COMPLETED';
CREATE TABLE account_reconciliation_issues (
    issue_type VARCHAR(32) NOT NULL CHECK (issue_type IN ('MISSING_CONSUMER','PROJECTION_MISMATCH','OUTBOX_CAPACITY_MISMATCH')),
    target_id UUID NOT NULL,
    state VARCHAR(16) NOT NULL CHECK (state IN ('OPEN','RESOLVED')),
    first_seen TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_seen TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(issue_type,target_id)
);
CREATE INDEX account_reconciliation_open ON account_reconciliation_issues(last_seen) WHERE state='OPEN';
CREATE INDEX account_events_published_at ON account_events(published_at) WHERE state='PUBLISHED';
