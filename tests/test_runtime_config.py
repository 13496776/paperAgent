import json
import os
import sys
from pathlib import Path

import pytest

from corecoder.papers.corpus import chunks_for_paper
from corecoder.papers.retrieval import Retriever
from corecoder.runtime_config import apply_runtime_config
from run_paperagent import compose_config_override


def test_config_applies_to_chunks_and_respects_environment(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "environ", os.environ.copy())
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"chunk_size": 100, "chunk_overlap": 10, "embedding_model": "local-model",
                                  "deepseek_api_key": "private", "arxiv_search_interval_seconds": 20}), encoding="utf-8")
    for name in ("PAPER_CHUNK_SIZE", "PAPER_CHUNK_OVERLAP", "PAPER_EMBED_MODEL", "DEEPSEEK_API_KEY", "PAPER_ARXIV_SEARCH_INTERVAL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PAPER_CHUNK_SIZE", "80")
    apply_runtime_config(config)
    assert os.environ["PAPER_EMBED_MODEL"] == "local-model"
    assert os.environ["PAPER_ARXIV_SEARCH_INTERVAL"] == "20"
    chunks = chunks_for_paper({"title": "Test", "text": "a" * 120})
    assert [len(chunk["text"]) for chunk in chunks] == [80, 50]
    assert os.environ["DEEPSEEK_API_KEY"] == "private"


def test_config_rejects_unknown_field(tmp_path):
    config = tmp_path / "config.json"
    config.write_text('{"unexpected": 1}', encoding="utf-8")
    with pytest.raises(ValueError, match="unexpected"):
        apply_runtime_config(config)


def test_compose_forwards_config_and_mounts_local_models_without_storing_secrets(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "environ", os.environ.copy())
    embed = tmp_path / "embedding model"
    rerank = tmp_path / "reranker"
    embed.mkdir()
    rerank.mkdir()
    config = tmp_path / "paperagent.config.json"
    config.write_text(json.dumps({"paperlist_api_key": "private-test-key", "embedding_model": str(embed),
                                  "reranker_model": str(rerank), "chunk_size": 512}), encoding="utf-8")
    for key in ("PAPERLIST_API_KEY", "PAPER_EMBED_MODEL", "PAPER_RERANK_MODEL", "PAPER_CHUNK_SIZE"):
        monkeypatch.delenv(key, raising=False)
    apply_runtime_config(config)
    with compose_config_override(tmp_path) as override:
        raw = Path(override).read_text(encoding="utf-8")
        assert "private-test-key" not in raw
        agent = json.loads(raw)["services"]["agent"]
        assert agent["environment"]["PAPERLIST_API_KEY"] is None
        assert agent["environment"]["PAPER_CHUNK_SIZE"] is None
        assert agent["environment"]["PAPER_EMBED_MODEL"] == "/paperagent-models/embedding"
        assert agent["environment"]["PAPER_RERANK_MODEL"] == "/paperagent-models/reranker"
        assert {v["source"] for v in agent["volumes"]} == {str(embed), str(rerank)}
        assert all(v["read_only"] for v in agent["volumes"])
    assert not Path(override).exists()


def test_compose_preserves_environment_override_and_huggingface_id(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "environ", os.environ.copy())
    config = tmp_path / "config.json"
    config.write_text('{"paperlist_api_key":"json-key","embedding_model":"BAAI/bge-m3"}', encoding="utf-8")
    monkeypatch.setenv("PAPERLIST_API_KEY", "environment-key")
    monkeypatch.delenv("PAPER_EMBED_MODEL", raising=False)
    monkeypatch.delenv("PAPER_RERANK_MODEL", raising=False)
    apply_runtime_config(config)
    with compose_config_override(tmp_path) as override:
        agent = json.loads(Path(override).read_text(encoding="utf-8"))["services"]["agent"]
        assert os.environ["PAPERLIST_API_KEY"] == "environment-key"
        assert agent["environment"]["PAPER_EMBED_MODEL"] is None
        assert agent["volumes"] == []


def test_compose_fails_fast_for_missing_explicit_model_path(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPER_EMBED_MODEL", str(tmp_path / "missing"))
    with pytest.raises(ValueError, match="local model directory"), compose_config_override(tmp_path):
        pass


def test_stop_works_without_a_jwt_key_and_preserves_volumes(tmp_path, monkeypatch):
    import run_paperagent

    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setattr(sys, "argv", ["run_paperagent.py", "--stop"])
    monkeypatch.setattr(run_paperagent, "ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(run_paperagent.shutil, "which", lambda _: "/fake/docker")
    monkeypatch.setenv("DATABASE_PASSWORD", "test-database-password")
    monkeypatch.delenv("CORECODER_JWT_KEY", raising=False)
    called = []
    monkeypatch.setattr(run_paperagent.subprocess, "run", lambda command, **kwargs: called.append(command))
    run_paperagent.main()
    assert called[0][-1] == "down"
    assert "-v" not in called[0] and "--volumes" not in called[0]
    assert os.environ["CORECODER_JWT_KEY"] == "compose-stop-placeholder-not-used-by-containers"


def test_configured_rerank_threshold(monkeypatch):
    class Embedding:
        def encode(self, texts, normalize_embeddings=True):
            return [[1.0] for _ in texts]

    class Ranker:
        def predict(self, pairs, activation_fn):
            return [0.6]

    monkeypatch.setenv("PAPER_RERANK_THRESHOLD", "0.7")
    chunk = {"title": "Paper", "text": "research"}
    assert Retriever([chunk], Embedding(), Ranker()).retrieve("research") == []
    monkeypatch.setenv("PAPER_RERANK_THRESHOLD", "0.5")
    assert len(Retriever([chunk], Embedding(), Ranker()).retrieve("research")) == 1


def test_cli_prefers_deepseek_and_preserves_explicit_overrides(monkeypatch):
    from corecoder.config import Config

    monkeypatch.setattr("corecoder.config._load_dotenv", lambda: None)
    for name in ("CORECODER_API_KEY", "CORECODER_MODEL", "CORECODER_PROVIDER", "CORECODER_BASE_URL",
                 "OPENAI_BASE_URL", "DEEPSEEK_BASE_URL", "DEEPSEEK_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-key")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    config = Config.from_env()
    assert (config.api_key, config.model, config.base_url) == ("deepseek-key", "deepseek-chat", "https://api.deepseek.com")
    config = Config.from_env(prefer_deepseek=False)
    assert (config.api_key, config.model) == ("openai-key", "gpt-5.5")
    monkeypatch.setenv("CORECODER_API_KEY", "custom-key")
    monkeypatch.setenv("CORECODER_MODEL", "custom-model")
    monkeypatch.setenv("CORECODER_BASE_URL", "https://custom.example/v1")
    config = Config.from_env()
    assert (config.api_key, config.model, config.base_url) == ("custom-key", "custom-model", "https://custom.example/v1")
