"""Redis sessions with PostgreSQL summaries and workflow archives."""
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
