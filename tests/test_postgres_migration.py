"""Integration tests against a PostgreSQL instance with pgvector.

Set PAPER_TEST_POSTGRES_DSN to a disposable database whose account may create schemas and extensions.
"""
import os
import threading
import uuid

import fakeredis
import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from corecoder.papers.postgres_storage import PostgresCorpusStore
from corecoder.papers.storage import CorpusStore
from corecoder.persistent import SessionStore
from corecoder.postgres_session import PostgresSessionStore
from scripts.migrate_sqlite_postgres import migrate

pytestmark = pytest.mark.skipif(not os.environ.get("PAPER_TEST_POSTGRES_DSN"), reason="PostgreSQL integration is opt-in")


@pytest.fixture
def dsn():
    base = os.environ["PAPER_TEST_POSTGRES_DSN"]
    schema = "paper_test_" + uuid.uuid4().hex
    with psycopg.connect(base, autocommit=True) as db:
        db.execute("CREATE EXTENSION IF NOT EXISTS vector")
        db.execute(f"CREATE SCHEMA {schema}")
    try:
        yield make_conninfo(base, options=f"-c search_path={schema},public")
    finally:
        with psycopg.connect(base, autocommit=True) as db:
            db.execute(f"DROP SCHEMA {schema} CASCADE")


class Encoder:
    def encode(self, texts, normalize_embeddings=True):
        return [[1.0, 0.0] for _ in texts]


def test_paperlist_fallback_preserves_metadata_and_vectors_in_postgres(dsn, monkeypatch):
    from corecoder import web

    monkeypatch.setenv("PAPER_DATABASE_URL", dsn)
    monkeypatch.setattr(web, "get_models", lambda: (Encoder(), None))
    record = {"id": "cvpr-123", "title": "A paper", "authors": ["Alice"],
              "abstract": "Abstract about agents.", "conference": {"name": "CVPR", "year": 2025},
              "topics": ["agents"], "citation_count": 12, "acceptance_type": "poster", "custom_field": "extra"}
    result = web.import_paperlist("alice", record["id"], record=record)
    store = PostgresCorpusStore(dsn)
    paper = store.papers("alice")[0]
    assert result["status"] == "ready" and paper["content_scope"] == "abstract"
    assert paper["venue"] == "CVPR" and paper["authors"] == ["Alice"]
    assert paper["paperlist_metadata"]["topics"] == ["agents"]
    assert paper["paperlist_metadata"]["citation_count"] == 12
    assert paper["paperlist_metadata"]["acceptance_type"] == "poster"
    assert paper["paperlist_metadata"]["custom_field"] == "extra"
    assert store.chunks("alice")[0]["text"] == record["abstract"]
    assert store.vector_search("alice", [1, 0], 5)
    assert store.papers("bob") == []


def test_arxiv_pdf_text_and_vectors_are_saved_in_postgres(dsn, monkeypatch):
    from corecoder import web
    from corecoder.papers.ingestion import extract_pdf
    from tests.test_ingestion import make_pdf

    monkeypatch.setenv("PAPER_DATABASE_URL", dsn)
    monkeypatch.setattr(web, "get_models", lambda: (Encoder(), None))
    monkeypatch.setattr("corecoder.papers.ingestion.get_arxiv_paper",
                        lambda ident: extract_pdf(make_pdf(), ident + ".pdf"))
    result = web.import_arxiv("alice", "2401.12345")
    store = PostgresCorpusStore(dsn)
    assert result["status"] == "ready" and result["content_scope"] == "full_text"
    assert "retrieval" in store.chunks("alice", result["id"])[0]["text"]
    assert store.vector_search("alice", [1, 0], 5)
    assert store.papers("bob") == []


@pytest.mark.parametrize("source", ["arxiv", "paperlist"])
def test_retrieval_only_plan_imports_into_postgres(dsn, tmp_path, monkeypatch, source):
    import json

    from corecoder import web
    from corecoder.llm import LLMResponse, ToolCall
    from corecoder.workflow.engine import ResearchTools, Supervisor

    monkeypatch.setenv("PAPER_DATABASE_URL", dsn)
    monkeypatch.setenv("PAPER_WORKFLOW_RESULTS_PATH", str(tmp_path / "exports"))
    monkeypatch.setattr(web, "get_models", lambda: (Encoder(), None))
    monkeypatch.setattr("corecoder.papers.ingestion.get_arxiv_paper", lambda ident: {
        "id": "pdf-123", "title": "Paper", "authors": ["Alice"], "text": "PDF text about retrieval"})
    paper = {"id": "cvpr-123", "title": "Conference paper", "authors": ["Bob"],
             "abstract": "Abstract about retrieval", "topics": ["agents"]}
    tools = ResearchTools(online_search=lambda query: [{"id": "2401.12345", "title": "Paper"}] if source == "arxiv" else [],
                          paperlist_search=lambda query, cursor=None: {"papers": [paper]},
                          online_import=lambda ident: web.import_arxiv("alice", ident),
                          paperlist_import=lambda ident, record=None: web.import_paperlist("alice", ident, record=record))

    class Model:
        step = 0
        def chat(self, messages, **kwargs):
            self.step += 1
            if self.step == 1:
                return LLMResponse(content=json.dumps({"tasks": [
                    {"id": "r", "worker": "retrieval", "goal": "search and import", "depends_on": []}]}))
            if self.step == 2:
                return LLMResponse(tool_calls=[ToolCall("search", "search_online", {"query": "agents"})])
            if self.step == 3:
                found = json.loads(messages[-1]["content"])
                name = "import_arxiv" if found["source"] == "arxiv" else "import_paperlist"
                return LLMResponse(tool_calls=[ToolCall("import", name, {"id": found["papers"][0]["id"]})])
            return LLMResponse(content="done")

    supervisor = Supervisor(Model(), PostgresSessionStore(fakeredis.FakeRedis(), dsn), tools)
    supervisor.start("alice", "s", "在线检索论文并存入文献库")
    result = supervisor.resume("alice", "s")
    store = PostgresCorpusStore(dsn)
    assert result["status"] == "completed" and "新增 1 条" in result["result"]
    assert len(store.papers("alice")) == 1 and store.papers("bob") == []
    assert store.papers("alice")[0]["content_scope"] == ("full_text" if source == "arxiv" else "abstract")
    assert store.vector_search("alice", [1, 0], 5)


def test_migration_and_new_store(tmp_path, dsn, monkeypatch):
    monkeypatch.setenv("PAPER_WORKFLOW_RESULTS_PATH", str(tmp_path / "exports"))
    path = tmp_path / "source.sqlite"
    old = CorpusStore(path)
    old.add("alice", {"id": "p1", "title": "机器学习", "authors": "甲", "text": "机器学习与训练"}, Encoder())
    old.add_metadata("bob", {"id": "meta", "title": "只有元数据", "authors": ""})
    sessions = SessionStore(fakeredis.FakeRedis(), path)
    snapshot = sessions.archive("alice", "session", "摘要")
    sessions.save_completed_workflow("alice", "session", {"id": "w", "revision": 1, "result": "完成"})

    result = migrate(path, dsn, {"alice": "new-alice"}, vector_paths={old.chroma_path: old.chroma_path})
    assert result == {"papers": 2, "chunks": 1, "vectors": 1, "summaries": 1, "workflows": 1}
    store = PostgresCorpusStore(dsn)
    assert store.papers("new-alice")[0]["id"] == "p1"
    assert store.papers("alice") == []
    assert store.papers("bob")[0]["status"] == "metadata_only"
    assert store.lexical_search("new-alice", "机器学习", 5)
    assert store.vector_search("new-alice", [1, 0], 5)
    assert not store.vector_search("bob", [1, 0], 5)
    assert store.paper_vectors_complete("new-alice", "p1")
    assert store.index_states("new-alice")[0]["vector_ready"]
    shared = [{"id": "shared1", "title": "公共论文", "text": "共享语料"}]
    assert store.shared_vector_search(shared, [1, 0], Encoder(), 5, build=False) is None
    assert store.shared_vector_search(shared, [1, 0], Encoder(), 5) == [0]
    assert PostgresCorpusStore(dsn).shared_vector_search(shared, [1, 0], Encoder(), 5, build=False) == [0]
    sessions = PostgresSessionStore(fakeredis.FakeRedis(), dsn)
    assert sessions.summary("new-alice", "session", snapshot) == "摘要"
    assert sessions.latest_completed_workflow("new-alice", "session")["result"] == "完成"
    with pytest.raises(RuntimeError, match="not empty"):
        migrate(path, dsn, {})

    # A concurrent delete and reinsert invalidates the old generation's in-flight embeddings.
    started, resume = threading.Event(), threading.Event()

    class PausingEncoder(Encoder):
        def encode(self, texts, normalize_embeddings=True):
            started.set()
            assert resume.wait(10)
            return super().encode(texts, normalize_embeddings)

    errors = []
    def index():
        try:
            store.ensure_indexed("new-alice", PausingEncoder(), "p1", force=True)
        except Exception as exc:  # noqa: BLE001 - Surface failures from the worker thread.
            errors.append(exc)
    thread = threading.Thread(target=index)
    thread.start()
    assert started.wait(10)
    assert store.delete("new-alice", "p1")
    store.add("new-alice", {"id": "p1", "title": "新论文", "authors": "", "text": "新的内容"}, Encoder())
    resume.set()
    thread.join(10)
    assert not thread.is_alive()
    assert not errors
    assert store.papers("new-alice")[0]["title"] == "新论文"
    assert store.paper_vectors_complete("new-alice", "p1")


def test_web_retrieval_uses_postgres(tmp_path, dsn, monkeypatch):
    from corecoder import web

    monkeypatch.setenv("PAPER_DATABASE_URL", dsn)
    monkeypatch.setenv("PAPER_WORKFLOW_RESULTS_PATH", str(tmp_path / "exports"))
    monkeypatch.setenv("PAPER_RERANK_THRESHOLD", "0")
    monkeypatch.delenv("PAPER_CORPUS_PATH", raising=False)

    class Reranker:
        def predict(self, pairs, activation_fn):
            return [0.9] * len(pairs)

    monkeypatch.setattr(web, "get_models", lambda: (Encoder(), Reranker()))
    store = web.corpus_store()
    store.add("alice", {"id": "p1", "title": "机器学习", "authors": "甲", "text": "机器学习与训练", "year": 2020}, Encoder())
    store.add("bob", {"id": "p2", "title": "私有文献", "authors": "乙", "text": "机器学习"}, Encoder())
    result = web.UserRetriever("alice").retrieve_with_progress("机器学习")
    assert result["hits"]
    assert all(hit["paper_id"] == "p1" for hit in result["hits"])
    assert web.UserRetriever("alice").list_papers(year=2020)["count"] == 1


def test_migration_rolls_back_on_owner_collision(tmp_path, dsn):
    from corecoder.postgres import connect

    path = tmp_path / "collision.sqlite"
    store = CorpusStore(path)
    for owner in ("alice", "bob"):
        store.add(owner, {"id": "same", "title": "论文", "authors": "", "text": "内容"}, Encoder())
    with pytest.raises(psycopg.errors.UniqueViolation):
        migrate(path, dsn, {"alice": "same-user", "bob": "same-user"})
    with connect(dsn) as db:
        assert db.execute("SELECT count(*) FROM research_papers").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM research_chunks").fetchone()[0] == 0


def test_rebuild_vector_mode_and_resume(tmp_path, dsn):
    path = tmp_path / "rebuild.sqlite"
    old = CorpusStore(path)
    old.add("alice", {"id": "p", "title": "向量检索", "authors": "", "text": "文本内容"}, Encoder())
    counts = migrate(path, dsn, {}, rebuild_vectors=True)
    assert counts["vectors"] == 0
    store = PostgresCorpusStore(dsn)
    assert store.papers("alice")[0]["status"] == "indexing"
    assert not store.vector_search("alice", [1, 0], 10)
    store.ensure_indexed("alice", Encoder(), paper_id="p")
    assert store.papers("alice")[0]["status"] == "ready"
    assert store.vector_search("alice", [1, 0], 10)


def test_web_api_auth_and_postgres_session(tmp_path, dsn, monkeypatch):
    import time

    import jwt
    from fastapi.testclient import TestClient

    from corecoder import web

    key = "postgres-integration-key-123456789"
    monkeypatch.setenv("PAPER_DATABASE_URL", dsn)
    monkeypatch.setenv("PAPER_WORKFLOW_RESULTS_PATH", str(tmp_path / "exports"))
    monkeypatch.setenv("CORECODER_JWT_KEY", key)
    monkeypatch.setenv("CORECODER_JWT_ISSUER", "test")
    monkeypatch.setenv("CORECODER_JWT_AUDIENCE", "test")
    store = PostgresSessionStore(fakeredis.FakeRedis(), dsn)
    monkeypatch.setattr(web, "get_store", lambda: store)
    PostgresCorpusStore(dsn).add("alice", {"id": "p1", "title": "paper", "authors": "", "text": "contents"}, Encoder())
    now = int(time.time())
    token = jwt.encode({"sub": "alice", "iss": "test", "aud": "test", "iat": now, "exp": now + 60}, key, algorithm="HS256")
    client = TestClient(web.app)
    headers = {"Authorization": "Bearer " + token}
    response = client.get("/api/corpus", headers=headers)
    assert response.status_code == 200
    assert response.json()[0]["id"] == "p1"
    response = client.get("/api/sessions/s", headers=headers)
    assert response.status_code == 200
    assert response.json()["messages"] == []


def test_web_requires_explicit_legacy_opt_in(tmp_path, monkeypatch):
    from corecoder import web

    monkeypatch.delenv("PAPER_DATABASE_URL", raising=False)
    monkeypatch.delenv("PAPER_LEGACY_SQLITE", raising=False)
    path = tmp_path / "must-not-be-created.sqlite"
    monkeypatch.setenv("CORECODER_SQLITE_PATH", str(path))
    with pytest.raises(RuntimeError, match="PAPER_DATABASE_URL is required"):
        web.corpus_store()
    assert not path.exists()


def test_flyway_schema_matches_agent_schema():
    from pathlib import Path

    from corecoder.postgres import SCHEMA

    migration = Path(__file__).resolve().parents[1] / "java-backend/src/main/resources/db/migration/V3__research_postgres.sql"
    assert migration.read_text(encoding="utf-8").strip() == SCHEMA.strip()


def test_saved_sessions_survive_redis_expiry_and_are_isolated(tmp_path, dsn, monkeypatch):
    monkeypatch.setenv("PAPER_WORKFLOW_RESULTS_PATH", str(tmp_path / "exports"))
    cache = fakeredis.FakeRedis()
    store = PostgresSessionStore(cache, dsn)
    state = {"messages": [{"role": "user", "content": "研究问题"}], "summary_id": None, "status": "completed",
             "workflow": {"id": "w1", "revision": 1, "question": "研究问题", "status": "completed"}}
    lock = cache.lock(store._key("alice", "s1") + ":lock")
    assert lock.acquire()
    try:
        store.save("alice", "s1", state, lock)
    finally:
        lock.release()
    store.save_completed_workflow("bob", "old", {"id": "w2", "revision": 1, "question": "历史问题"})
    cache.delete(store._key("alice", "s1"))
    assert store.load("alice", "s1") == state
    assert store.load("bob", "s1")["messages"] == []
    assert store.list_sessions("alice")[0]["title"] == "研究问题"
    assert store.list_sessions("bob")[0]["title"] == "历史问题"
    assert store.list_sessions("other") == []


def test_postgres_checkpoint_survives_cache_write_failure_and_lost_lock(tmp_path, dsn, monkeypatch):
    monkeypatch.setenv("PAPER_WORKFLOW_RESULTS_PATH", str(tmp_path / "exports"))
    cache = fakeredis.FakeRedis()
    store = PostgresSessionStore(cache, dsn)
    state = {"messages": [{"role": "user", "content": "first"}], "summary_id": None, "status": "running"}
    lock = cache.lock(store._key("alice", "s") + ":lock")
    assert lock.acquire()
    original_save = SessionStore.save

    def failed_cache(*args, **kwargs):
        raise RuntimeError("cache write failed")

    try:
        monkeypatch.setattr(SessionStore, "save", failed_cache)
        with pytest.raises(RuntimeError, match="cache write failed"):
            store.save("alice", "s", state, lock)
        assert store.load("alice", "s") == state
        monkeypatch.setattr(SessionStore, "save", original_save)

        class LostLock:
            calls = 0

            def owned(self):
                self.calls += 1
                return self.calls == 1

        newer = {"messages": [{"role": "user", "content": "must roll back"}]}
        with pytest.raises(RuntimeError, match="lock lost"):
            store.save("alice", "s", newer, LostLock())
        assert store.load("alice", "s") == state
    finally:
        lock.release()


def test_active_legacy_session_can_be_discovered_from_export(tmp_path, dsn, monkeypatch):
    import json

    monkeypatch.setenv("PAPER_WORKFLOW_RESULTS_PATH", str(tmp_path / "exports"))
    cache = fakeredis.FakeRedis()
    store = PostgresSessionStore(cache, dsn)
    workflow = {"id": "old-workflow", "revision": 1, "question": "早期会话", "status": "paused"}
    store.save_workflow_json("alice", "old-session", workflow)
    cache.set(store._key("alice", "old-session"),
              json.dumps({"messages": [{"role": "user", "content": "早期消息"}], "workflow": workflow}))
    assert store.list_sessions("alice")[0]["id"] == "old-session"
    assert store.list_sessions("bob") == []
    assert store.load("alice", "old-session")["messages"][0]["content"] == "早期消息"


def test_new_empty_session_is_durable_and_listed(tmp_path, dsn, monkeypatch):
    monkeypatch.setenv("PAPER_WORKFLOW_RESULTS_PATH", str(tmp_path / "exports"))
    cache = fakeredis.FakeRedis()
    store = PostgresSessionStore(cache, dsn)
    created = store.create_session("alice")
    assert created["id"]
    assert store.list_sessions("alice")[0]["id"] == created["id"]
    cache.delete(store._key("alice", created["id"]))
    assert store.load("alice", created["id"])["status"] == "idle"
    assert store.list_sessions("bob") == []
