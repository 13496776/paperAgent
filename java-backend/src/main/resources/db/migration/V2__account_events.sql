CREATE TABLE account_events (
    id UUID PRIMARY KEY,
    actor_id UUID NOT NULL REFERENCES app_user(id),
    user_id UUID NOT NULL REFERENCES app_user(id),
    enabled BOOLEAN NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    published_at TIMESTAMPTZ
);
CREATE INDEX account_events_pending ON account_events(created_at, id) WHERE published_at IS NULL;
