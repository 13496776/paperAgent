"""Redis sessions with PostgreSQL summaries and workflow archives."""
import json
import os
import time
import uuid
from pathlib import Path

from psycopg.types.json import Jsonb

from .persistent import SessionStore
from .postgres import connect, initialize


class PostgresSessionStore(SessionStore):
    def __init__(self, redis, dsn):
        self.redis = redis
        self.dsn = dsn
        self.results_path = Path(os.environ.get("PAPER_WORKFLOW_RESULTS_PATH", "workflow_results")).absolute()
        initialize(dsn)
        with connect(dsn) as db:
            rows = db.execute("SELECT owner,session,workflow_id,workflow FROM research_workflows").fetchall()
        for owner, session, workflow_id, workflow in rows:
            if not self._workflow_json_path(owner, session, workflow_id).exists():
                self.save_workflow_json(owner, session, workflow, only_if_missing=True)

    def load(self, user, session):
        self._key(user, session)
        with connect(self.dsn) as db:
            row = db.execute("SELECT state FROM research_sessions WHERE owner=%s AND session=%s",
                             (user, session)).fetchone()
        if row:
            # Keep the existing Redis expiry behavior for its cached checkpoint.
            self.redis.expire(self._key(user, session), 24 * 60 * 60)
            return row[0]
        # Sessions created before the PostgreSQL checkpoint upgrade may still be in Redis.
        return super().load(user, session)

    def save(self, user, session, state, lock):
        workflow = state.get("workflow") or {}
        title = workflow.get("question") or next(
            (item.get("content", "") for item in state.get("messages", [])
             if item.get("role") == "user" and isinstance(item.get("content"), str)), ""
        )
        identity = json.dumps([user, session], ensure_ascii=False)
        with connect(self.dsn) as db:
            # Serialize competing writers even if an old Redis lease expires during a save.
            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (identity,))
            if not lock.owned():
                raise RuntimeError("session lock lost; refusing to save")
            db.execute("""
                INSERT INTO research_sessions(owner,session,title,state,updated_at)
                VALUES (%s,%s,%s,%s,%s)
                ON CONFLICT(owner,session) DO UPDATE SET
                    title=CASE WHEN excluded.title='' THEN research_sessions.title ELSE excluded.title END,
                    state=excluded.state, updated_at=excluded.updated_at
            """, (user, session, title[:120], Jsonb(state), time.time()))
            if not lock.owned():
                raise RuntimeError("session lock lost; refusing to save")
        # PostgreSQL is authoritative if this cache update fails after the commit.
        super().save(user, session, state, lock)

    def list_sessions(self, user):
        with connect(self.dsn) as db:
            rows = db.execute("""
                SELECT session,title,updated_at FROM research_sessions WHERE owner=%s
                UNION ALL
                SELECT history.session, history.title, 0::double precision FROM (
                    SELECT DISTINCT ON (w.session) w.session, coalesce(w.workflow->>'question','') AS title
                    FROM research_workflows w WHERE w.owner=%s
                    AND NOT EXISTS (SELECT 1 FROM research_sessions s WHERE s.owner=w.owner AND s.session=w.session)
                    ORDER BY w.session,w.revision DESC
                ) AS history
            """, (user, user)).fetchall()
        sessions = {session: {"id": session, "title": title or "未命名会话", "updated_at": updated}
                    for session, title, updated in rows}
        # Older active sessions have no PostgreSQL catalog. Their exported workflow
        # files retain the owner and session needed to locate the still-live Redis key.
        if self.results_path.is_dir():
            for path in self.results_path.glob("*.json"):
                try:
                    item = json.loads(path.read_text(encoding="utf-8"))
                    session = item.get("session")
                    workflow = item.get("workflow")
                    if (item.get("user") != user or not isinstance(session, str) or not session.strip()
                            or not isinstance(workflow, dict) or session in sessions):
                        continue
                    if self.redis.exists(self._key(user, session)):
                        sessions[session] = {"id": session, "title": str(workflow.get("question") or "未命名会话"),
                                             "updated_at": path.stat().st_mtime}
                except (OSError, ValueError, TypeError, AttributeError):
                    continue
        return sorted(sessions.values(), key=lambda item: item["updated_at"], reverse=True)

    def archive(self, user, session, summary):
        ident = uuid.uuid4().hex
        with connect(self.dsn) as db:
            db.execute("INSERT INTO research_summaries VALUES (%s,%s,%s,%s,%s)",
                       (ident, user, session, summary, time.time()))
        return ident

    def save_completed_workflow(self, user, session, workflow):
        with connect(self.dsn) as db:
            db.execute("""INSERT INTO research_workflows(owner,session,workflow_id,revision,workflow)
                VALUES (%s,%s,%s,%s,%s) ON CONFLICT(owner,session,workflow_id) DO UPDATE
                SET revision=excluded.revision, workflow=excluded.workflow
                WHERE excluded.revision > research_workflows.revision""",
                       (user, session, workflow["id"], workflow["revision"], Jsonb(workflow)))

    def latest_completed_workflow(self, user, session):
        with connect(self.dsn) as db:
            row = db.execute("SELECT workflow FROM research_workflows WHERE owner=%s AND session=%s "
                             "ORDER BY revision DESC LIMIT 1", (user, session)).fetchone()
        return row[0] if row else None

    def archived_workflows(self, user, session):
        with connect(self.dsn) as db:
            rows = db.execute("SELECT workflow FROM research_workflows WHERE owner=%s AND session=%s "
                              "ORDER BY archived_order DESC", (user, session)).fetchall()
        yield from (row[0] for row in rows)

    def summary(self, user, session, snapshot):
        if not snapshot:
            return ""
        with connect(self.dsn) as db:
            row = db.execute("SELECT summary FROM research_summaries WHERE id=%s AND owner=%s AND session=%s",
                             (snapshot, user, session)).fetchone()
        if row is None:
            raise RuntimeError("session summary is missing")
        return row[0]
