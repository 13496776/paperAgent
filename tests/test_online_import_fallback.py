"""Exercise source selection, retry limits and user-scoped import as one workflow."""
import json

import httpx
import pytest

fakeredis = pytest.importorskip("fakeredis")
pytest.importorskip("chromadb")
pytest.importorskip("fastapi")

from corecoder import web
from corecoder.llm import LLMResponse, ToolCall
from corecoder.papers import ingestion
from corecoder.papers.storage import CorpusStore
from corecoder.persistent import SessionStore
from corecoder.workflow.engine import ResearchTools, Supervisor
from tests.test_ingestion import make_pdf
from tests.test_storage import Encoder

FEED = b'''<feed xmlns="http://www.w3.org/2005/Atom"><entry>
<id>http://arxiv.org/abs/2401.12345v1</id><title>Research Paper</title>
<summary>A research abstract</summary><author><name>Alice</name></author>
<published>2024-02-03T12:00:00Z</published></entry></feed>'''
EMPTY = b'<feed xmlns="http://www.w3.org/2005/Atom"/>'


@pytest.mark.parametrize("responses", [[503, 503, 200], [200, 200, 200], [503, 200, 200]])
def test_automatic_search_retries_at_most_three_and_preserves_fallback(monkeypatch, responses):
    attempts = []
    monkeypatch.setattr(ingestion, "_arxiv_operation", lambda operation, **kwargs: operation())
    monkeypatch.setattr(ingestion.time, "sleep", lambda _: None)

    def handler(request):
        status = responses[len(attempts)]
        attempts.append(status)
        # Only the error/error/success scenario returns a hit on the third request.
        content = FEED if responses == [503, 503, 200] and len(attempts) == 3 else EMPTY
        return httpx.Response(status, content=content)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        tools = ResearchTools(
            online_search=lambda q: ingestion.search_arxiv(q, client),
            auto_online_search=lambda q: ingestion.search_arxiv(q, client, retry_empty=True),
            paperlist_search=lambda q, cursor=None: {"papers": [{"id": "p1", "title": "Paper"}]},
        )
        result = tools.execute("retrieval", "search_online", {"query": "agents"})
    assert len(attempts) == 3
    assert result["source"] == ("arxiv" if responses == [503, 503, 200] else "paperlist")
    if result["source"] == "paperlist":
        assert "arXiv" in result["fallback_reason"]


@pytest.mark.parametrize("status,content,expected_attempts", [(200, b"invalid xml", 3), (403, b"forbidden", 1)])
def test_invalid_feed_retries_but_permanent_errors_fall_back_early(monkeypatch, status, content, expected_attempts):
    calls = []
    monkeypatch.setattr(ingestion, "_arxiv_operation", lambda operation, **kwargs: operation())
    monkeypatch.setattr(ingestion.time, "sleep", lambda _: None)

    def handler(request):
        calls.append(request)
        return httpx.Response(status, content=content)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        tools = ResearchTools(online_search=lambda q: ingestion.search_arxiv(q, client),
                              auto_online_search=lambda q: ingestion.search_arxiv(q, client, retry_empty=True),
                              paperlist_search=lambda q, cursor=None: {"papers": [{"id": "p1", "title": "Fallback"}]})
        result = tools.execute("retrieval", "search_online", {"query": "agents"})
    assert len(calls) == expected_attempts and result["source"] == "paperlist"
    assert "arXiv 搜索失败" in result["fallback_reason"]


@pytest.mark.parametrize("fallback", [False, True])
def test_search_and_save_fulltext_or_fallback_abstract(tmp_path, monkeypatch, fallback):
    requests = []
    monkeypatch.setattr(ingestion, "_arxiv_operation", lambda operation, **kwargs: operation())
    monkeypatch.setattr(ingestion.time, "sleep", lambda _: None)
    store = CorpusStore(tmp_path / "corpus.sqlite")
    monkeypatch.setattr(web, "corpus_store", lambda: store)
    monkeypatch.setattr(web, "get_models", lambda: (Encoder(), None))
    real_get = ingestion.get_arxiv_paper

    def handler(request):
        requests.append(str(request.url))
        if "export.arxiv.org" in request.url.host:
            if fallback:
                return httpx.Response(503)
            return httpx.Response(200, content=FEED)
        if request.url.host == "arxiv.org":
            return httpx.Response(200, content=make_pdf())
        pytest.fail("unexpected external host")

    paper = {"id": "conf-123", "title": "Fallback Paper", "authors": ["Alice"],
             "abstract": "A useful fallback abstract.", "conference": {"name": "CVPR", "year": 2025},
             "topics": ["agents"], "citation_count": 12, "acceptance_type": "poster"}

    class Model:
        step = 0

        def chat(self, messages, **kwargs):
            self.step += 1
            if self.step == 1:
                return LLMResponse(content=json.dumps({"tasks": [
                    {"id": "search", "worker": "retrieval", "goal": "search", "depends_on": []},
                    {"id": "save", "worker": "ingestion", "goal": "save", "depends_on": ["search"]},
                    {"id": "report", "worker": "delivery", "goal": "report", "depends_on": ["save"]}]}))
            if self.step == 2:
                return LLMResponse(tool_calls=[ToolCall("search", "search_online", {"query": "retrieval"})])
            if self.step == 4:
                result = json.loads(messages[1]["content"])["dependencies"]["search"]["evidence"][0]["result"]
                assert result["source"] == ("paperlist" if fallback else "arxiv")
                name = "import_paperlist" if fallback else "import_arxiv"
                return LLMResponse(tool_calls=[ToolCall("save", name, {"id": result["papers"][0]["id"]})])
            return LLMResponse(content="Done")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(ingestion, "get_arxiv_paper", lambda ident: real_get(ident, client))
        tools = ResearchTools(online_search=lambda q: ingestion.search_arxiv(q, client),
                              auto_online_search=lambda q: ingestion.search_arxiv(q, client, retry_empty=True),
                              online_import=lambda ident: web.import_arxiv("alice", ident),
                              paperlist_search=lambda q, cursor=None: {"papers": [paper], "next_cursor": None},
                              paperlist_import=lambda ident, record=None: web.import_paperlist("alice", ident, record=record))
        supervisor = Supervisor(Model(), SessionStore(fakeredis.FakeRedis(), tmp_path / "session.sqlite"), tools)
        supervisor.start("alice", "s1", "在线搜索并将相关论文存入我的文献库")
        result = supervisor.resume("alice", "s1")
    assert result["status"] == "completed"
    saved = store.papers("alice")
    assert len(saved) == 1 and store.papers("bob") == []
    assert saved[0]["status"] == "ready"
    assert store.vector_search("alice", [1, 0], 5)
    if fallback:
        assert len(requests) == 3
        assert saved[0]["content_scope"] == "abstract"
        assert saved[0]["paperlist_metadata"]["topics"] == ["agents"]
        assert saved[0]["paperlist_metadata"]["citation_count"] == 12
        assert saved[0]["paperlist_metadata"]["acceptance_type"] == "poster"
        assert store.chunks("alice")[0]["text"] == paper["abstract"]
    else:
        assert saved[0]["content_scope"] == "full_text"
        assert "retrieval" in store.chunks("alice")[0]["text"]
        assert any("/pdf/2401.12345v1" in request for request in requests)
