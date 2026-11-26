from __future__ import annotations

from pathlib import Path

from tracehound.connectors.registry import CONNECTOR_TYPES, build_connectors
from tracehound.connectors.swebench_retrieval import (
    SWEBenchRetrievalConnector,
    parse_swebench_doc_id,
)
from tracehound.core.config import load_settings
from tracehound.providers.factory import build_embedding_provider, build_llm_provider
from tracehound.providers.gemini import (
    GeminiAIStudioEmbeddingProvider,
    GeminiAIStudioLLMProvider,
)


def test_local_gemini_profile_loads_correctly(monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-ai-studio-key    ")
    settings = load_settings(Path("config/local-gemini"))

    assert settings.models.embedding.provider == "gemini_ai_studio"
    assert settings.models.embedding.model == "gemini-embedding-2"
    assert settings.models.embedding.dimensions == 768

    assert settings.models.llm.enabled is True
    assert settings.models.llm.provider == "gemini_ai_studio"
    assert settings.models.llm.model == "gemini-4-hydrogen"

    embedder = build_embedding_provider(settings.models)
    llm = build_llm_provider(settings.models)
    assert isinstance(embedder, GeminiAIStudioEmbeddingProvider)
    assert isinstance(llm, GeminiAIStudioLLMProvider)
    assert embedder._client.headers["x-goog-api-key"] == "test-ai-studio-key"
    assert llm._client.headers["x-goog-api-key"] == "test-ai-studio-key"
    assert embedder.fingerprint().startswith("gemini_embedding_2_768d_")


def test_swebench_connector_registered_and_parses_ids() -> None:
    assert "swebench_retrieval" in CONNECTOR_TYPES
    repo, commit, path = parse_swebench_doc_id("pallets/flask:abc1234:src/flask/app.py")
    assert repo == "pallets/flask"
    assert commit == "abc1234"
    assert path == "src/flask/app.py"

    settings = load_settings(Path("config/local-gemini"))
    connectors = build_connectors(settings.sources)
    assert "swebench_retrieval" in connectors
    assert isinstance(connectors["swebench_retrieval"], SWEBenchRetrievalConnector)


def test_scheduler_runs_initial_sync_when_uptime_below_interval() -> None:
    from tracehound.indexing.scheduler import _is_source_due

    last_run: dict[str, float] = {}
    assert _is_source_due(
        "swebench_retrieval", now=100.0, last_run=last_run, interval_seconds=86400, once=False
    )
    last_run["swebench_retrieval"] = 100.0
    assert not _is_source_due(
        "swebench_retrieval", now=200.0, last_run=last_run, interval_seconds=86400, once=False
    )
    assert _is_source_due(
        "swebench_retrieval", now=86500.0, last_run=last_run, interval_seconds=86400, once=False
    )
