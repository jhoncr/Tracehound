from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import BaseModel

from tracehound.core.auth import AuthVerifier, PrincipalContext
from tracehound.core.config import Settings, load_settings
from tracehound.core.models import AnswerRequest, AnswerResponse, SearchRequest, SearchResponse
from tracehound.indexing.pipeline import ensure_collection_ready
from tracehound.mcp.server import create_mcp_server
from tracehound.providers.openai_compat import (
    OpenAICompatEmbeddingProvider,
    OpenAICompatLLMProvider,
    OpenAICompatRerankerProvider,
)
from tracehound.providers.sparse_bm25 import FastEmbedBM25Provider
from tracehound.search.rag import RAGService
from tracehound.search.service import SearchService
from tracehound.storage.postgres import PostgresStateStore
from tracehound.storage.qdrant_store import QdrantStore

SEARCH_REQUESTS = Counter("tracehound_search_requests_total", "Total hybrid search requests")
SEARCH_LATENCY = Histogram("tracehound_search_latency_seconds", "Hybrid search latency seconds")


class FeedbackRequest(BaseModel):
    query: str
    signal: str
    parent_doc_id: str | None = None
    comment: str | None = None


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or load_settings()
    state_store = PostgresStateStore(cfg.storage.postgres_dsn)
    qdrant = QdrantStore(cfg.storage, cfg.search)
    embedder = OpenAICompatEmbeddingProvider(cfg.models.embedding)
    sparse = FastEmbedBM25Provider(cfg.models.sparse.model)
    llm = OpenAICompatLLMProvider(cfg.models.llm) if cfg.models.llm.enabled else None
    reranker = (
        OpenAICompatRerankerProvider(cfg.models.reranker)
        if cfg.models.reranker.enabled and cfg.models.reranker.base_url
        else None
    )

    search_service = SearchService(cfg, qdrant, embedder, sparse, reranker)
    rag_service = RAGService(search_service, llm)
    auth = AuthVerifier(cfg.auth)
    mcp_server = create_mcp_server(cfg, search_service, rag_service, state_store)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            ensure_collection_ready(cfg, state_store, qdrant, embedder)
        except Exception:
            # Allow startup in degraded state so /health/ready reports exact cause in K8s.
            pass
        yield
        await embedder.close()
        if llm is not None:
            await llm.close()
        if reranker is not None:
            await reranker.close()

    app = FastAPI(
        title="Tracehound Search API",
        version="0.1.0",
        description="Hybrid knowledge and log search platform with REST API & MCP server.",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Mount Streamable HTTP MCP endpoint at /mcp
    app.mount("/mcp", mcp_server.streamable_http_app())

    @app.get("/health/live")
    async def health_live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    async def health_ready() -> dict[str, Any]:
        pg_ok = state_store.ping()
        qdrant_ok = qdrant.ping()
        if not (pg_ok and qdrant_ok):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"postgres": pg_ok, "qdrant": qdrant_ok},
            )
        return {
            "status": "ready",
            "postgres": pg_ok,
            "qdrant": qdrant_ok,
            "embedding_model": embedder.model_name,
            "embedding_fingerprint": embedder.fingerprint(),
            "llm_enabled": rag_service.enabled,
        }

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.post("/v1/search", response_model=SearchResponse)
    async def search(
        request: SearchRequest,
        caller: PrincipalContext = Depends(auth.authenticate),
    ) -> SearchResponse:
        SEARCH_REQUESTS.inc()
        with SEARCH_LATENCY.time():
            return await search_service.search(request, principals=caller.principals)

    @app.post("/v1/answer", response_model=None)
    async def answer(
        request: AnswerRequest,
        caller: PrincipalContext = Depends(auth.authenticate),
    ) -> AnswerResponse | StreamingResponse:
        if not rag_service.enabled:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="LLM answer synthesis is disabled in config/models.yaml.",
            )
        if request.stream:
            return StreamingResponse(
                rag_service.stream_answer_sse(request, principals=caller.principals),
                media_type="text/event-stream",
            )
        return await rag_service.answer(request, principals=caller.principals)

    @app.get("/v1/documents/{parent_doc_id:path}")
    async def get_document(
        parent_doc_id: str,
        chunk_index: int | None = Query(default=None, ge=0),
        window: int = Query(default=2, ge=0, le=20),
        caller: PrincipalContext = Depends(auth.authenticate),
    ) -> dict[str, Any]:
        chunks = await search_service.get_document_context(
            parent_doc_id=parent_doc_id,
            chunk_index=chunk_index,
            window=window,
            principals=caller.principals,
        )
        if not chunks:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found.")
        return {"parent_doc_id": parent_doc_id, "chunks": chunks}

    @app.get("/v1/sources")
    async def list_sources(
        _caller: PrincipalContext = Depends(auth.authenticate),
    ) -> dict[str, Any]:
        active = state_store.get_active_collection(cfg.storage.qdrant_alias)
        collection = active["collection_name"] if active else cfg.storage.qdrant_alias
        return {
            "active_collection": collection,
            "embedding_model": cfg.models.embedding.model,
            "llm_enabled": rag_service.enabled,
            "sources": state_store.list_source_statuses(collection),
        }

    @app.post("/v1/feedback", status_code=status.HTTP_202_ACCEPTED)
    async def submit_feedback(
        payload: FeedbackRequest,
        caller: PrincipalContext = Depends(auth.authenticate),
    ) -> dict[str, str]:
        state_store.record_feedback(
            query=payload.query,
            signal=payload.signal,
            parent_doc_id=payload.parent_doc_id,
            subject=caller.subject,
            comment=payload.comment,
        )
        return {"status": "recorded"}

    return app
