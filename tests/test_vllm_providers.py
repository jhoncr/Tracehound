from __future__ import annotations

import asyncio
import json
import math
import ssl
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from typing import Any

import httpx
import pytest

from tracehound.core.config import (
    EmbeddingModelConfig,
    LLMModelConfig,
    RerankerModelConfig,
    SearchConfig,
    Settings,
)
from tracehound.core.models import (
    AnswerRequest,
    MatchedSnippet,
    SearchHitGroup,
    SearchRequest,
    SparseVector,
)
from tracehound.core.observability import (
    LLM_TTFT,
    MODEL_REQUEST_DURATION,
    MODEL_RETRIES,
    QDRANT_QUERY_DURATION,
)
from tracehound.providers.base import (
    EmbeddingInput,
    EmbeddingProvider,
    LLMProvider,
    ModelHealthStatus,
    RerankerProvider,
)
from tracehound.providers.gemini import (
    GeminiAIStudioEmbeddingProvider,
    GeminiAIStudioLLMProvider,
)
from tracehound.providers.openai_compat import (
    OpenAICompatEmbeddingProvider,
    OpenAICompatLLMProvider,
    OpenAICompatRerankerProvider,
    _build_http_client,
    _build_ssl_verify,
    _parse_retry_after,
)
from tracehound.search.rag import RAGService
from tracehound.search.service import SearchService


def _make_hit(doc_id: str, title: str, score: float) -> SearchHitGroup:
    return SearchHitGroup(
        parent_doc_id=doc_id,
        source_type="kb",
        external_id=doc_id,
        title=title,
        url=f"https://kb.internal/{doc_id}",
        updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        score=score,
        snippets=[
            MatchedSnippet(
                chunk_index=0,
                total_chunks=1,
                chunk_type="prose",
                text=f"Body for {title}",
                score=score,
            )
        ],
    )


def _metric_sample_value(metric: Any, name_suffix: str, labels: dict[str, str]) -> float:
    for family in metric.collect():
        for sample in family.samples:
            if sample.name.endswith(name_suffix) and sample.labels == labels:
                return float(sample.value)
    return 0.0


# ---------------------------------------------------------------------------
# Auth header hygiene, TLS / CA / mTLS, timeouts, limits, Retry-After parser
# ---------------------------------------------------------------------------


def test_openai_compat_never_leaks_gemini_key_and_omits_empty_auth(monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "super-secret-gemini-key")

    for sentinel in ("EMPTY", "empty", "none", "NONE", "", "   "):
        emb = OpenAICompatEmbeddingProvider(EmbeddingModelConfig(api_key=sentinel))
        llm = OpenAICompatLLMProvider(LLMModelConfig(api_key=sentinel))
        rerank = OpenAICompatRerankerProvider(
            RerankerModelConfig(base_url="http://rerank.internal:8000/v1", api_key=sentinel)
        )
        assert "authorization" not in {k.lower() for k in emb._client.headers}
        assert "authorization" not in {k.lower() for k in llm._client.headers}
        assert "authorization" not in {k.lower() for k in rerank._client.headers}

    emb_auth = OpenAICompatEmbeddingProvider(EmbeddingModelConfig(api_key="vllm-token-123"))
    assert emb_auth._client.headers["Authorization"] == "Bearer vllm-token-123"


def test_build_ssl_verify_ca_bundle_and_mtls(monkeypatch) -> None:
    assert _build_ssl_verify(
        verify_ssl=True, ca_bundle_path="", client_cert_path="", client_key_path=""
    ) is True
    assert _build_ssl_verify(
        verify_ssl=False, ca_bundle_path="", client_cert_path="", client_key_path=""
    ) is False

    created_calls: list[dict[str, Any]] = []
    cert_calls: list[tuple[str, str]] = []

    class FakeSSLContext:
        def __init__(self) -> None:
            self.check_hostname = True
            self.verify_mode = ssl.CERT_REQUIRED

        def load_cert_chain(self, certfile: str, keyfile: str) -> None:
            cert_calls.append((certfile, keyfile))

    def fake_create_default_context(*, cafile: str | None = None) -> FakeSSLContext:
        created_calls.append({"cafile": cafile})
        return FakeSSLContext()

    monkeypatch.setattr(ssl, "create_default_context", fake_create_default_context)

    ctx = _build_ssl_verify(
        verify_ssl=True,
        ca_bundle_path="/etc/ssl/corp-ca.pem",
        client_cert_path="/etc/ssl/client.crt",
        client_key_path="/etc/ssl/client.key",
    )
    assert isinstance(ctx, FakeSSLContext)
    assert created_calls == [{"cafile": "/etc/ssl/corp-ca.pem"}]
    assert cert_calls == [("/etc/ssl/client.crt", "/etc/ssl/client.key")]
    assert ctx.verify_mode == ssl.CERT_REQUIRED


def test_build_http_client_timeout_and_limits() -> None:
    client = _build_http_client(
        base_url="http://vllm.internal:8000/v1",
        api_key="EMPTY",
        timeout_seconds=45.0,
        max_connections=24,
    )
    assert client.timeout.read == 45.0
    assert client.timeout.connect == 10.0

    short_client = _build_http_client(
        base_url="http://vllm.internal:8000/v1",
        api_key="EMPTY",
        timeout_seconds=3.5,
        max_connections=10,
    )
    assert short_client.timeout.connect == 3.5


def test_parse_retry_after_numeric_and_http_date() -> None:
    assert _parse_retry_after("2.5") == 2.5
    assert _parse_retry_after("0") == 0.0
    assert _parse_retry_after("-3") == 0.0
    assert _parse_retry_after(None) is None
    assert _parse_retry_after("not-a-date") is None

    future = datetime.now(timezone.utc) + timedelta(seconds=10)
    parsed = _parse_retry_after(format_datetime(future, usegmt=True))
    assert parsed is not None
    assert 5.0 <= parsed <= 11.0


def test_providers_conform_to_protocols(monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    assert isinstance(OpenAICompatEmbeddingProvider(EmbeddingModelConfig()), EmbeddingProvider)
    assert isinstance(OpenAICompatLLMProvider(LLMModelConfig()), LLMProvider)
    assert isinstance(
        OpenAICompatRerankerProvider(RerankerModelConfig(base_url="http://r.internal/v1")),
        RerankerProvider,
    )
    assert isinstance(
        GeminiAIStudioEmbeddingProvider(EmbeddingModelConfig(provider="gemini_ai_studio")),
        EmbeddingProvider,
    )
    assert isinstance(
        GeminiAIStudioLLMProvider(LLMModelConfig(provider="gemini_ai_studio")),
        LLMProvider,
    )


# ---------------------------------------------------------------------------
# OpenAICompatEmbeddingProvider
# ---------------------------------------------------------------------------


async def test_vllm_embedding_payload_mrl_truncation_and_l2_normalization() -> None:
    seen_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/embeddings"
        assert "authorization" not in {k.lower() for k in request.headers}
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        # Return out-of-order rows with 4 dims that will be truncated to 2 and L2-normalized.
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [0.0, 5.0, 9.0, 9.0]},
                    {"index": 0, "embedding": [3.0, 4.0, 99.0, 99.0]},
                ]
            },
        )

    cfg = EmbeddingModelConfig(
        base_url="http://vllm-embed.internal:8000/v1",
        api_key="EMPTY",
        model="google/embeddinggemma-2",
        dimensions=2,
        send_dimensions=False,
        truncate_dimensions=True,
        normalize_embeddings=True,
        encoding_format="float",
        truncate_prompt_tokens=512,
        extra_body={"add_special_tokens": True},
    )
    provider = OpenAICompatEmbeddingProvider(cfg, transport=httpx.MockTransport(handler))
    try:
        vectors = await provider.embed_documents(
            [
                EmbeddingInput(title="Doc A", text="alpha"),
                EmbeddingInput(title="Doc B", text="beta"),
            ]
        )
    finally:
        await provider.close()

    assert len(seen_payloads) == 1
    sent = seen_payloads[0]
    assert "dimensions" not in sent
    assert sent["encoding_format"] == "float"
    assert sent["truncate_prompt_tokens"] == 512
    assert sent["add_special_tokens"] is True

    assert len(vectors) == 2
    assert len(vectors[0]) == 2
    # [3.0, 4.0] -> L2 norm = 5.0 -> [0.6, 0.8]
    assert math.isclose(vectors[0][0], 0.6, rel_tol=1e-6)
    assert math.isclose(vectors[0][1], 0.8, rel_tol=1e-6)
    assert math.isclose(math.hypot(*vectors[0]), 1.0, rel_tol=1e-6)
    # [0.0, 5.0] -> [0.0, 1.0]
    assert math.isclose(vectors[1][0], 0.0, abs_tol=1e-6)
    assert math.isclose(vectors[1][1], 1.0, rel_tol=1e-6)


async def test_vllm_embedding_send_dimensions_and_validation_errors() -> None:
    seen: list[dict[str, Any]] = []

    def handler_ok(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen.append(body)
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [3.0, 4.0, 5.0]}]})

    cfg = EmbeddingModelConfig(
        dimensions=2,
        send_dimensions=True,
        truncate_dimensions=True,
        normalize_embeddings=False,
    )
    provider = OpenAICompatEmbeddingProvider(cfg, transport=httpx.MockTransport(handler_ok))
    try:
        vec = await provider.embed_query("test")
    finally:
        await provider.close()

    assert seen[0]["dimensions"] == 2
    assert vec == [3.0, 4.0]

    # Too short -> ValueError
    short_provider = OpenAICompatEmbeddingProvider(
        EmbeddingModelConfig(dimensions=4, max_retries=1),
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 2.0]}]})
        ),
    )
    with pytest.raises(ValueError, match="expected at least 4"):
        await short_provider.embed_query("x")
    await short_provider.close()

    # Too long with truncate_dimensions=False -> ValueError
    no_trunc_provider = OpenAICompatEmbeddingProvider(
        EmbeddingModelConfig(dimensions=2, truncate_dimensions=False, max_retries=1),
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200, json={"data": [{"index": 0, "embedding": [1.0, 2.0, 3.0]}]}
            )
        ),
    )
    with pytest.raises(ValueError, match="truncate_dimensions is disabled"):
        await no_trunc_provider.embed_query("x")
    await no_trunc_provider.close()

    # Vector count mismatch -> ValueError
    mismatch_provider = OpenAICompatEmbeddingProvider(
        EmbeddingModelConfig(dimensions=2, max_retries=1),
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 2.0]}]})
        ),
    )
    with pytest.raises(ValueError, match="returned 1 vectors for 2 inputs"):
        await mismatch_provider.embed_documents(
            [EmbeddingInput("A", "a"), EmbeddingInput("B", "b")]
        )
    await mismatch_provider.close()


async def test_vllm_embedding_retries_with_retry_after_and_metrics() -> None:
    attempts = 0
    retries_before = _metric_sample_value(MODEL_RETRIES, "_total", {"role": "embedding"})
    dur_before = _metric_sample_value(
        MODEL_REQUEST_DURATION,
        "_count",
        {"role": "embedding", "operation": "embeddings", "status": "ok"},
    )

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "0.01"}, json={"error": "busy"})
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1, 0.2]}]})

    provider = OpenAICompatEmbeddingProvider(
        EmbeddingModelConfig(dimensions=2, max_retries=3),
        transport=httpx.MockTransport(handler),
    )
    try:
        vec = await provider.embed_query("oom error")
    finally:
        await provider.close()

    assert attempts == 2
    assert vec == [0.1, 0.2]
    assert (
        _metric_sample_value(MODEL_RETRIES, "_total", {"role": "embedding"})
        >= retries_before + 1
    )
    assert (
        _metric_sample_value(
            MODEL_REQUEST_DURATION,
            "_count",
            {"role": "embedding", "operation": "embeddings", "status": "ok"},
        )
        >= dur_before + 1
    )


async def test_vllm_embedding_health_check_states() -> None:
    cfg = EmbeddingModelConfig(model="google/embeddinggemma-2")

    # Model found -> ok=True
    p_ok = OpenAICompatEmbeddingProvider(
        cfg,
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200, json={"data": [{"id": "google/embeddinggemma-2"}, {"id": "other"}]}
            )
            if req.url.path == "/v1/models"
            else httpx.Response(404)
        ),
    )
    status = await p_ok.health_check()
    await p_ok.close()
    assert status.ok is True
    assert status.model_found is True
    assert status.latency_ms is not None

    # Model missing -> ok=False, model_found=False
    p_missing = OpenAICompatEmbeddingProvider(
        cfg,
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"data": [{"id": "different-model"}]})
        ),
    )
    status = await p_missing.health_check()
    await p_missing.close()
    assert status.ok is False
    assert status.model_found is False

    # Transport error -> ok=False, model_found=None
    def fail_connect(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    p_down = OpenAICompatEmbeddingProvider(cfg, transport=httpx.MockTransport(fail_connect))
    status = await p_down.health_check()
    await p_down.close()
    assert status.ok is False
    assert status.model_found is None
    assert "connection refused" in status.detail


# ---------------------------------------------------------------------------
# OpenAICompatLLMProvider
# ---------------------------------------------------------------------------


async def test_vllm_llm_complete_extra_body_and_empty_choices() -> None:
    seen_payloads: list[dict[str, Any]] = []
    call_idx = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        seen_payloads.append(json.loads(request.content.decode("utf-8")))
        if call_idx == 1:
            return httpx.Response(200, json={"choices": [{"message": {"content": "Answer [1]"}}]})
        if call_idx == 2:
            return httpx.Response(200, json={"choices": [{"message": {"content": None}}]})
        return httpx.Response(200, json={"choices": []})

    cfg = LLMModelConfig(
        model="Qwen/Qwen2.5-14B-Instruct",
        extra_body={"repetition_penalty": 1.05, "chat_template_kwargs": {"enable_thinking": False}},
    )
    llm = OpenAICompatLLMProvider(cfg, transport=httpx.MockTransport(handler))
    try:
        assert await llm.complete("sys", "q1") == "Answer [1]"
        assert await llm.complete("sys", "q2") == ""
        assert await llm.complete("sys", "q3") == ""
    finally:
        await llm.close()

    assert seen_payloads[0]["repetition_penalty"] == 1.05
    assert seen_payloads[0]["chat_template_kwargs"] == {"enable_thinking": False}


async def test_vllm_llm_stream_retries_connection_parses_sse_and_records_metrics() -> None:
    attempts = 0
    retries_before = _metric_sample_value(MODEL_RETRIES, "_total", {"role": "llm"})
    ttft_before = _metric_sample_value(LLM_TTFT, "_count", {})

    sse_body = (
        b": keepalive ping\n"
        b"\n"
        b"data: not-valid-json\n"
        b'data:{"choices":[]}\n'
        b'data:{"choices":[{"delta":{"content":null}}]}\n'
        b'data:{"choices":[{"delta":{"content":"Hello"}}]}\n'
        b'data: {"choices":[{"delta":{"content":" world"}}]}\n'
        b"data:[DONE]\n"
    )

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(503, headers={"Retry-After": "0.01"}, text="loading model")
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse_body)

    llm = OpenAICompatLLMProvider(
        LLMModelConfig(model="Qwen/Qwen2.5-14B-Instruct", max_retries=2, max_concurrency=1),
        transport=httpx.MockTransport(handler),
    )
    try:
        tokens = [tok async for tok in llm.stream_complete("sys", "user")]
        health_check_sem_free = not llm._sem.locked()
    finally:
        await llm.close()

    assert attempts == 2
    assert tokens == ["Hello", " world"]
    assert health_check_sem_free is True
    assert _metric_sample_value(MODEL_RETRIES, "_total", {"role": "llm"}) >= retries_before + 1
    assert _metric_sample_value(LLM_TTFT, "_count", {}) >= ttft_before + 1


async def test_vllm_llm_health_check() -> None:
    llm = OpenAICompatLLMProvider(
        LLMModelConfig(model="Qwen/Qwen2.5-14B-Instruct"),
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200, json={"data": [{"id": "Qwen/Qwen2.5-14B-Instruct"}]}
            )
        ),
    )
    status = await llm.health_check()
    await llm.close()
    assert status.ok is True
    assert status.model_found is True


# ---------------------------------------------------------------------------
# OpenAICompatRerankerProvider
# ---------------------------------------------------------------------------


async def test_vllm_reranker_empty_docs_score_keys_retry_and_health_check() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.url.path == "/v1/models":
            return httpx.Response(404)
        if request.url.path == "/v1/health":
            return httpx.Response(200, text="ok")
        body = json.loads(request.content.decode("utf-8"))
        assert body["truncate"] is True
        if calls == 1:
            return httpx.Response(503, headers={"Retry-After": "0.01"})
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 1, "relevance_score": 0.92},
                    {"index": 0, "score": 0.41},
                ]
            },
        )

    reranker = OpenAICompatRerankerProvider(
        RerankerModelConfig(
            enabled=True,
            base_url="http://vllm-rerank.internal:8000/v1",
            model="BAAI/bge-reranker-v2-m3",
            max_retries=2,
            extra_body={"truncate": True},
        ),
        transport=httpx.MockTransport(handler),
    )
    try:
        # Empty docs makes zero network calls
        assert await reranker.rerank("query", [], top_n=5) == []
        assert calls == 0

        ranked = await reranker.rerank("query", ["doc0", "doc1"], top_n=2)
        assert ranked == [(1, 0.92), (0, 0.41)]
        assert calls == 2

        # Fallback from /models (404) to /health (200)
        health = await reranker.health_check()
        assert health.ok is True
        assert health.model_found is None
    finally:
        await reranker.close()


# ---------------------------------------------------------------------------
# Gemini health_check
# ---------------------------------------------------------------------------


async def test_gemini_providers_health_check(monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    emb = GeminiAIStudioEmbeddingProvider(
        EmbeddingModelConfig(provider="gemini_ai_studio", model="gemini-embedding-2")
    )
    llm = GeminiAIStudioLLMProvider(
        LLMModelConfig(provider="gemini_ai_studio", model="gemini-4-hydrogen")
    )
    emb._client = httpx.AsyncClient(
        base_url="https://generativelanguage.googleapis.com/v1beta/",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={"name": "models/ok"})),
    )
    llm._client = httpx.AsyncClient(
        base_url="https://generativelanguage.googleapis.com/v1beta/",
        transport=httpx.MockTransport(lambda _req: httpx.Response(404, json={"error": "missing"})),
    )
    try:
        emb_status = await emb.health_check()
        llm_status = await llm.health_check()
    finally:
        await emb.close()
        await llm.close()

    assert emb_status.ok is True
    assert emb_status.model_found is True
    assert llm_status.ok is False
    assert llm_status.model_found is False


# ---------------------------------------------------------------------------
# SearchService: limit clamping, Qdrant metrics, reranker fallback
# ---------------------------------------------------------------------------


class _FakeEmbedder:
    dimensions = 2
    model_name = "fake-embed"

    def fingerprint(self) -> str:
        return "fake_2d"

    async def embed_documents(self, items: list[EmbeddingInput]) -> list[list[float]]:
        return [[0.1, 0.2] for _ in items]

    async def embed_query(self, query: str) -> list[float]:
        return [0.1, 0.2]

    async def health_check(self) -> ModelHealthStatus:
        return ModelHealthStatus(ok=True, provider="fake", model="fake", endpoint="local")

    async def close(self) -> None:
        return None


class _FakeSparse:
    def embed_documents(self, texts: list[str]) -> list[SparseVector]:
        return [SparseVector(indices=[1], values=[1.0]) for _ in texts]

    def embed_query(self, query: str) -> SparseVector:
        return SparseVector(indices=[1], values=[1.0])


class _FakeQdrant:
    def __init__(self, hits: list[SearchHitGroup]) -> None:
        self.hits = hits
        self.seen_requests: list[SearchRequest] = []

    def hybrid_search(
        self,
        request: SearchRequest,
        dense_vec: list[float],
        sparse_vec: SparseVector,
        exact_tokens: list[str],
        acl_filter: list[str] | None,
    ) -> list[SearchHitGroup]:
        self.seen_requests.append(request)
        return list(self.hits)

    def get_document_chunks(
        self,
        parent_doc_id: str,
        chunk_index: int | None,
        window: int,
        acl_filter: list[str] | None,
    ) -> list[dict[str, Any]]:
        return [{"parent_doc_id": parent_doc_id, "chunk_index": chunk_index or 0}]


class _FailingReranker:
    async def rerank(self, query: str, documents: list[str], top_n: int) -> list[tuple[int, float]]:
        raise httpx.ReadTimeout("reranker timed out")

    async def health_check(self) -> ModelHealthStatus:
        return ModelHealthStatus(ok=False, provider="fake", model="fake", endpoint="local")

    async def close(self) -> None:
        return None


async def test_search_service_clamps_limit_records_metrics_and_reranker_fallback() -> None:
    hits = [_make_hit("doc-1", "First", 0.9), _make_hit("doc-2", "Second", 0.8)]
    qdrant = _FakeQdrant(hits)
    settings = Settings(search=SearchConfig(max_limit=5))
    settings.models.reranker.enabled = True

    hybrid_before = _metric_sample_value(
        QDRANT_QUERY_DURATION, "_count", {"operation": "hybrid_search"}
    )
    chunks_before = _metric_sample_value(
        QDRANT_QUERY_DURATION, "_count", {"operation": "get_document_chunks"}
    )

    service = SearchService(
        settings=settings,
        qdrant=qdrant,  # type: ignore[arg-type]
        embedder=_FakeEmbedder(),
        sparse=_FakeSparse(),
        reranker=_FailingReranker(),
    )

    resp = await service.search(SearchRequest(query="redis failover", limit=25))
    assert qdrant.seen_requests[0].limit == 5
    # Gracefully fell back to original RRF order
    assert [r.parent_doc_id for r in resp.results] == ["doc-1", "doc-2"]
    assert (
        _metric_sample_value(QDRANT_QUERY_DURATION, "_count", {"operation": "hybrid_search"})
        >= hybrid_before + 1
    )

    chunks = await service.get_document_context("doc-1", chunk_index=0)
    assert chunks == [{"parent_doc_id": "doc-1", "chunk_index": 0}]
    assert (
        _metric_sample_value(QDRANT_QUERY_DURATION, "_count", {"operation": "get_document_chunks"})
        >= chunks_before + 1
    )


# ---------------------------------------------------------------------------
# RAGService: zero-hit short-circuit and SSE error handling
# ---------------------------------------------------------------------------


class _SpyLLM:
    def __init__(self, *, fail_stream: bool = False) -> None:
        self.complete_calls = 0
        self.stream_calls = 0
        self.fail_stream = fail_stream

    @property
    def model_name(self) -> str:
        return "Qwen/Qwen2.5-14B-Instruct"

    async def complete(self, system_prompt: str, user_prompt: str) -> str:
        self.complete_calls += 1
        return "Synthesized [1]"

    async def stream_complete(self, system_prompt: str, user_prompt: str) -> AsyncIterator[str]:
        self.stream_calls += 1
        yield "partial "
        if self.fail_stream:
            raise httpx.RemoteProtocolError("vLLM stream dropped")
        yield "answer"

    async def health_check(self) -> ModelHealthStatus:
        return ModelHealthStatus(ok=True, provider="fake", model=self.model_name, endpoint="local")

    async def close(self) -> None:
        return None


async def test_rag_zero_hits_skips_llm_in_answer_and_stream() -> None:
    qdrant = _FakeQdrant([])
    search_service = SearchService(
        settings=Settings(),
        qdrant=qdrant,  # type: ignore[arg-type]
        embedder=_FakeEmbedder(),
        sparse=_FakeSparse(),
    )
    llm = _SpyLLM()
    rag = RAGService(search_service, llm)

    ans = await rag.answer(AnswerRequest(query="nonexistent topic"))
    assert llm.complete_calls == 0
    assert ans.citations == []
    assert "No matching documents were found" in ans.answer

    frames = [frame async for frame in rag.stream_answer_sse(AnswerRequest(query="nonexistent"))]
    assert llm.stream_calls == 0
    events = [json.loads(f.removeprefix("data: ").strip()) for f in frames]
    assert [e["type"] for e in events] == ["citations", "delta", "done"]
    assert events[0]["citations"] == []
    assert "No matching documents were found" in events[1]["text"]


async def test_rag_stream_emits_error_event_and_terminates_cleanly() -> None:
    qdrant = _FakeQdrant([_make_hit("doc-1", "Runbook", 0.95)])
    search_service = SearchService(
        settings=Settings(),
        qdrant=qdrant,  # type: ignore[arg-type]
        embedder=_FakeEmbedder(),
        sparse=_FakeSparse(),
    )
    llm = _SpyLLM(fail_stream=True)
    rag = RAGService(search_service, llm)

    frames = [frame async for frame in rag.stream_answer_sse(AnswerRequest(query="how to restart"))]
    events = [json.loads(f.removeprefix("data: ").strip()) for f in frames]
    assert [e["type"] for e in events] == ["citations", "delta", "error"]
    assert events[1]["text"] == "partial "
    assert "vLLM stream dropped" in events[2]["message"]
    assert asyncio.get_running_loop().is_running()
