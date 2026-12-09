"""Regression tests for importing from a retrieval-only plan."""
import json

import pytest

fakeredis = pytest.importorskip("fakeredis")
pytest.importorskip("chromadb")
pytest.importorskip("fastapi")

from corecoder import web
from corecoder.llm import LLMResponse, ToolCall
from corecoder.papers.storage import CorpusStore
from corecoder.persistent import SessionStore
from corecoder.workflow.engine import ResearchTools, Supervisor, import_requested
from tests.test_storage import Encoder


@pytest.mark.parametrize("question,expected", [
    ("在线搜索这些论文并存入文献库", True),
    ("把刚才搜索的论文保存下来", True),
    ("请将它们放到我的文献库", True),
    ("save the papers to my library", True),
    ("import 2401.00001", True),
    ("请保存 https://arxiv.org/abs/2401.12345v1", True),
    ("只搜索论文，不要导入文献库", False),
    ("不需要将这些论文保存到文献库", False),
    ("禁止入库", False),
    ("不要保存 2401.12345", False),
    ("search for papers, do not import them", False),
    ("如何导入论文？", False),
    ("how to import papers", False),
    ("搜索、比较论文并给我一份报告", False),
])
def test_import_requested_is_explicit_and_respects_negation(question, expected):
    assert import_requested(question) is expected


@pytest.mark.parametrize("source", ["arxiv", "paperlist"])
def test_retrieval_only_plan_can_search_then_import_real_corpus(tmp_path, monkeypatch, source):
    store = CorpusStore(tmp_path / "papers.sqlite")
    monkeypatch.setattr(web, "corpus_store", lambda: store)
    monkeypatch.setattr(web, "get_models", lambda: (Encoder(), None))
    monkeypatch.setattr("corecoder.papers.ingestion.get_arxiv_paper", lambda ident: {
        "id": "arxiv-local", "title": "arXiv paper", "authors": ["A"], "text": "Full text for research."})
    record = {"id": "cvpr-001", "title": "Conference paper", "authors": ["B"],
              "abstract": "An abstract about research.", "conference": {"name": "CVPR", "year": 2025}}
    tools = ResearchTools(online_search=lambda query: [{"id": "2401.12345", "title": "arXiv paper"}] if source == "arxiv" else [],
                          paperlist_search=lambda query, cursor=None: {"papers": [record], "next_cursor": None},
                          online_import=lambda ident: web.import_arxiv("alice", ident),
                          paperlist_import=lambda ident, record=None: web.import_paperlist("alice", ident, record=record))

    class Model:
        step = 0

        def chat(self, messages, **kwargs):
            self.step += 1
            if self.step == 1:
                # The actual failure case: no ingestion task in the planner output.
                return LLMResponse(content=json.dumps({"tasks": [
                    {"id": "r", "worker": "retrieval", "goal": "search and save", "depends_on": []},
                    {"id": "d", "worker": "delivery", "goal": "report", "depends_on": ["r"]}]}))
            if self.step == 2:
                names = {s["function"]["name"] for s in kwargs["tools"]}
                assert {"search_online", "import_arxiv", "import_paperlist"} <= names
                return LLMResponse(tool_calls=[ToolCall("search", "search_online", {"query": "research"})])
            if self.step == 3:
                result = json.loads(messages[-1]["content"])
                name = "import_arxiv" if result["source"] == "arxiv" else "import_paperlist"
                return LLMResponse(tool_calls=[ToolCall("save", name, {"id": result["papers"][0]["id"]})])
            if self.step == 5:
                evidence = json.loads(messages[1]["content"])["dependencies"]["r"]["evidence"]
                assert any(e.get("tool", "").startswith("import_") and e["status"] == "completed" for e in evidence)
            return LLMResponse(content="done")

    supervisor = Supervisor(Model(), SessionStore(fakeredis.FakeRedis(), tmp_path / "session.sqlite"), tools)
    supervisor.start("alice", "s", "在线检索论文并存入文献库")
    result = supervisor.resume("alice", "s")
    assert result["status"] == "completed"
    assert [c["status"] for c in result["tasks"][0]["calls"]] == ["completed", "completed"]
    papers = store.papers("alice")
    assert len(papers) == 1 and papers[0]["status"] == "ready"
    assert papers[0]["content_scope"] == ("full_text" if source == "arxiv" else "abstract")
    assert store.chunks("alice") and store.vector_search("alice", [1, 0], 5)
    assert store.papers("bob") == []


def test_search_only_never_exposes_import_tools(tmp_path):
    class Model:
        step = 0

        def chat(self, messages, **kwargs):
            self.step += 1
            if self.step == 1:
                return LLMResponse(content=json.dumps({"tasks": [
                    {"id": "r", "worker": "retrieval", "goal": "search", "depends_on": []}]}))
            names = {s["function"]["name"] for s in kwargs["tools"]}
            assert "import_arxiv" not in names and "import_paperlist" not in names
            return LLMResponse(content="Only searched")

    tools = ResearchTools(online_search=lambda q: [], online_import=lambda ident: pytest.fail("unexpected write"),
                          paperlist_search=lambda q, cursor=None: {"papers": []},
                          paperlist_import=lambda ident, **kw: pytest.fail("unexpected write"))
    supervisor = Supervisor(Model(), SessionStore(fakeredis.FakeRedis(), tmp_path / "session.sqlite"), tools)
    supervisor.start("alice", "s", "只搜索论文，不要导入文献库")
    assert supervisor.resume("alice", "s")["status"] == "completed"


def test_previous_results_are_scoped_by_session_and_latest_search(tmp_path):
    store = SessionStore(fakeredis.FakeRedis(), tmp_path / "session.sqlite")
    def archived(ident, source, papers, status="completed"):
        return {"id": ident, "revision": 1, "tasks": [{"calls": [
            {"name": "search_online", "status": status, "result": {"source": source, "papers": papers}}]}]}
    store.save_completed_workflow("alice", "s", archived("old", "paperlist", [{"id": "p1", "title": "Old"}]))
    store.save_completed_workflow("alice", "s", archived("new", "arxiv", [{"id": "2401.12345", "title": "New"}]))
    supervisor = Supervisor(None, store)
    result = supervisor._previous_online_results("alice", "s", {})
    assert result["papers"] == [{"id": "2401.12345", "title": "New", "source": "arxiv"}]
    assert supervisor._previous_online_results("bob", "s", {})["papers"] == []
    assert supervisor._previous_online_results("alice", "other", {})["papers"] == []
    supervisor._validate_arxiv_import("alice", "s", {"question": "保存论文", "tasks": []}, "2401.12345")
    with pytest.raises(ValueError, match="未出现在本会话"):
        supervisor._validate_arxiv_import("bob", "s", {"question": "保存论文", "tasks": []}, "2401.12345")
    store.save_completed_workflow("alice", "s", archived("latest", "arxiv", []))
    assert supervisor._previous_online_results("alice", "s", {})["papers"] == []
    with pytest.raises(ValueError, match="未出现在本会话"):
        supervisor._validate_arxiv_import("alice", "s", {"question": "保存论文", "tasks": []}, "2401.12345")
    supervisor._validate_arxiv_import("alice", "s", {"question": "保存 https://arxiv.org/abs/2401.12345", "tasks": []}, "2401.12345")


@pytest.mark.parametrize("source", ["arxiv", "paperlist"])
def test_followup_can_import_previous_results_without_researching(tmp_path, monkeypatch, source):
    corpus = CorpusStore(tmp_path / "papers.sqlite")
    monkeypatch.setattr(web, "corpus_store", lambda: corpus)
    monkeypatch.setattr(web, "get_models", lambda: (Encoder(), None))
    monkeypatch.setattr("corecoder.papers.ingestion.get_arxiv_paper", lambda ident: {
        "id": "previous-arxiv", "title": "Prior arXiv paper", "authors": ["A"], "text": "Full text."})
    paper = ({"id": "2401.12345", "title": "Prior arXiv paper"} if source == "arxiv" else
             {"id": "cvpr-001", "title": "Prior conference paper", "authors": ["B"], "abstract": "Prior abstract."})
    store = SessionStore(fakeredis.FakeRedis(), tmp_path / "session.sqlite")
    store.save_completed_workflow("alice", "s", {"id": "old", "revision": 1, "tasks": [{"calls": [
        {"status": "completed", "name": "search_online", "result": {"source": source, "papers": [paper]}}]}]})
    tools = ResearchTools(online_search=lambda q: pytest.fail("do not search again"),
                          paperlist_search=lambda q, cursor=None: pytest.fail("do not search again"),
                          online_import=lambda ident: web.import_arxiv("alice", ident),
                          paperlist_import=lambda ident, record=None: web.import_paperlist("alice", ident, record=record))

    class Model:
        step = 0

        def chat(self, messages, **kwargs):
            self.step += 1
            if self.step == 1:
                return LLMResponse(content=json.dumps({"tasks": [
                    {"id": "r", "worker": "retrieval", "goal": "save earlier papers", "depends_on": []}]}))
            if self.step == 2:
                names = {item["function"]["name"] for item in kwargs["tools"]}
                assert {"list_previous_online_results", "import_arxiv", "import_paperlist"} <= names
                return LLMResponse(tool_calls=[ToolCall("history", "list_previous_online_results", {})])
            if self.step == 3:
                item = json.loads(messages[-1]["content"])["papers"][0]
                name = "import_arxiv" if item["source"] == "arxiv" else "import_paperlist"
                return LLMResponse(tool_calls=[ToolCall("save", name, {"id": item["id"]})])
            return LLMResponse(content="done")

    supervisor = Supervisor(Model(), store, tools)
    supervisor.start("alice", "s", "把刚才搜索的论文保存到文献库")
    result = supervisor.resume("alice", "s")
    assert result["status"] == "completed" and "新增 1 条" in result["result"]
    assert corpus.papers("alice")[0]["content_scope"] == ("full_text" if source == "arxiv" else "abstract")


def test_model_cannot_write_when_user_says_not_to(tmp_path):
    attempted = []
    tools = ResearchTools(online_import=lambda ident: attempted.append(ident))
    plan = {"tasks": [{"id": "i", "worker": "ingestion", "goal": "import", "depends_on": []}]}
    class Model:
        step = 0
        def chat(self, **kwargs):
            self.step += 1
            if self.step == 1:
                return LLMResponse(content=json.dumps(plan))
            return LLMResponse(tool_calls=[ToolCall("c", "import_arxiv", {"id": "2401.12345"})])
    supervisor = Supervisor(Model(), SessionStore(fakeredis.FakeRedis(), tmp_path / "session.sqlite"), tools)
    supervisor.start("alice", "s", "搜索这些论文，不要导入 2401.12345")
    with pytest.raises(ValueError, match="not available"):
        supervisor.resume("alice", "s")
    assert attempted == []
