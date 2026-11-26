from __future__ import annotations

import asyncio
import time
from typing import Any

import structlog

from tracehound.core.chunker import extract_exact_tokens
from tracehound.core.config import Settings
from tracehound.core.models import SearchHitGroup, SearchRequest, SearchResponse
from tracehound.core.observability import QDRANT_QUERY_DURATION
from tracehound.providers.base import (
    EmbeddingProvider,
    RerankerProvider,
    SparseEmbeddingProvider,
)
from tracehound.storage.qdrant_store import QdrantStore

logger = structlog.get_logger(__name__)


class SearchService:
    """Shared retrieval service consumed by REST API, MCP server, and optional RAG."""

    def __init__(
        self,
        settings: Settings,
        qdrant: QdrantStore,
        embedder: EmbeddingProvider,
        sparse: SparseEmbeddingProvider,
        reranker: RerankerProvider | None = None,
    ) -> None:
        self._settings = settings
        self._qdrant = qdrant
        self._embedder = embedder
        self._sparse = sparse
        self._reranker = reranker

    async def search(
        self,
        request: SearchRequest,
        principals: list[str] | None = None,
    ) -> SearchResponse:
        start = time.perf_counter()

        effective_limit = min(request.limit, self._settings.search.max_limit)
        effective_request = (
            request
            if effective_limit == request.limit
            else request.model_copy(update={"limit": effective_limit})
        )

        dense_task = asyncio.create_task(self._embedder.embed_query(effective_request.query))
        try:
            sparse_vec = await asyncio.to_thread(self._sparse.embed_query, effective_request.query)
            dense_vec = await dense_task
        except BaseException:
            dense_task.cancel()
            raise
        exact_tokens = extract_exact_tokens(effective_request.query)

        acl_filter = principals if self._settings.auth.acl_enforcement else None
        qdrant_start = time.perf_counter()
        try:
            results: list[SearchHitGroup] = await asyncio.to_thread(
                self._qdrant.hybrid_search,
                effective_request,
                dense_vec,
                sparse_vec,
                exact_tokens,
                acl_filter,
            )
        finally:
            QDRANT_QUERY_DURATION.labels(operation="hybrid_search").observe(
                time.perf_counter() - qdrant_start
            )

        should_rerank = (
            effective_request.use_reranker
            if effective_request.use_reranker is not None
            else self._settings.models.reranker.enabled
        )
        if should_rerank and self._reranker is not None and len(results) > 1:
            candidate_texts = [
                f"{r.title}\n{r.snippets[0].text if r.snippets else ''}" for r in results
            ]
            try:
                reranked = await self._reranker.rerank(
                    query=effective_request.query,
                    documents=candidate_texts,
                    top_n=min(effective_limit, self._settings.models.reranker.top_n),
                )
                reordered: list[SearchHitGroup] = []
                for idx, score in reranked:
                    if 0 <= idx < len(results):
                        item = results[idx].model_copy(update={"score": score})
                        reordered.append(item)
                if reordered:
                    results = reordered
            except Exception as exc:
                logger.warning(
                    "reranker_failed_falling_back_to_rrf",
                    error=str(exc),
                    candidate_count=len(results),
                )

        took_ms = round((time.perf_counter() - start) * 1000.0, 2)
        return SearchResponse(
            query=effective_request.query,
            took_ms=took_ms,
            total_returned=len(results),
            results=results,
        )

    async def get_document_context(
        self,
        parent_doc_id: str,
        chunk_index: int | None = None,
        window: int = 2,
        principals: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        acl_filter = principals if self._settings.auth.acl_enforcement else None
        qdrant_start = time.perf_counter()
        try:
            return await asyncio.to_thread(
                self._qdrant.get_document_chunks,
                parent_doc_id,
                chunk_index,
                window,
                acl_filter,
            )
        finally:
            QDRANT_QUERY_DURATION.labels(operation="get_document_chunks").observe(
                time.perf_counter() - qdrant_start
            )
