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
    monkeypatch.setenv("GEMINI_API_KEY", "test-ai-studio-key")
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
