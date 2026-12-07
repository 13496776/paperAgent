CREATE TABLE IF NOT EXISTS research_sessions (
    owner TEXT NOT NULL,
    session TEXT NOT NULL,
    title TEXT NOT NULL,
    state JSONB NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY(owner, session)
);
CREATE INDEX IF NOT EXISTS research_sessions_recent ON research_sessions(owner, updated_at DESC);
