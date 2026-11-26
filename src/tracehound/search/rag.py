from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from typing import Any

import structlog

from tracehound.core.models import (
    AnswerCitation,
    AnswerRequest,
    AnswerResponse,
    SearchHitGroup,
    SearchRequest,
)
from tracehound.providers.base import LLMProvider
from tracehound.search.service import SearchService

logger = structlog.get_logger(__name__)

_SYSTEM_PROMPT = (
    "You are Tracehound, an internal engineering search assistant. "
    "Answer the user's question concisely using ONLY the provided context passages. "
    "Cite supporting sources inline using [1], [2], etc. "
    "If the context does not contain enough information, state clearly what is missing."
)

_NO_RESULTS_MESSAGE = (
    "No matching documents were found for your query. "
    "Try broadening your search terms or adjusting active filters."
)


def _format_context(hits: list[SearchHitGroup]) -> tuple[str, list[AnswerCitation]]:
    blocks: list[str] = []
    citations: list[AnswerCitation] = []
    for idx, hit in enumerate(hits, start=1):
        snippet = hit.snippets[0] if hit.snippets else None
        text = snippet.text if snippet else ""
        chunk_index = snippet.chunk_index if snippet else 0
        citations.append(
            AnswerCitation(
                index=idx,
                parent_doc_id=hit.parent_doc_id,
                title=hit.title,
                url=hit.url,
                source_type=hit.source_type,
                chunk_index=chunk_index,
            )
        )
        blocks.append(
            f"[{idx}] Title: {hit.title} ({hit.source_type} | {hit.parent_doc_id})\n"
            f"URL: {hit.url}\n"
            f"Content:\n{text}"
        )
    return "\n\n---\n\n".join(blocks), citations


class RAGService:
    """Optional single-turn grounded answer synthesis over hybrid search results."""

    def __init__(self, search_service: SearchService, llm: LLMProvider | None) -> None:
        self._search = search_service
        self._llm = llm

    @property
    def enabled(self) -> bool:
        return self._llm is not None

    async def answer(
        self,
        request: AnswerRequest,
        principals: list[str] | None = None,
    ) -> AnswerResponse:
        if self._llm is None:
            raise RuntimeError("LLM answer synthesis is disabled in config/models.yaml.")

        start = time.perf_counter()
        search_resp = await self._search.search(
            SearchRequest(
                query=request.query,
                source_types=request.source_types,
                filters=request.filters,
                date_from=request.date_from,
                date_to=request.date_to,
                limit=request.limit,
                group_by_doc=True,
                group_size=1,
            ),
            principals=principals,
        )
        if not search_resp.results:
            took_ms = round((time.perf_counter() - start) * 1000.0, 2)
            return AnswerResponse(
                query=request.query,
                answer=_NO_RESULTS_MESSAGE,
                citations=[],
                model=self._llm.model_name,
                took_ms=took_ms,
            )

        context_text, citations = _format_context(search_resp.results)
        user_prompt = f"Question: {request.query}\n\nContext:\n{context_text}"
        answer_text = await self._llm.complete(_SYSTEM_PROMPT, user_prompt)
        took_ms = round((time.perf_counter() - start) * 1000.0, 2)

        return AnswerResponse(
            query=request.query,
            answer=answer_text,
            citations=citations,
            model=self._llm.model_name,
            took_ms=took_ms,
        )

    async def stream_answer_sse(
        self,
        request: AnswerRequest,
        principals: list[str] | None = None,
    ) -> AsyncIterator[str]:
        if self._llm is None:
            raise RuntimeError("LLM answer synthesis is disabled in config/models.yaml.")

        search_resp = await self._search.search(
            SearchRequest(
                query=request.query,
                source_types=request.source_types,
                filters=request.filters,
                date_from=request.date_from,
                date_to=request.date_to,
                limit=request.limit,
                group_by_doc=True,
                group_size=1,
            ),
            principals=principals,
        )
        if not search_resp.results:
            empty_meta_event: dict[str, Any] = {
                "type": "citations",
                "model": self._llm.model_name,
                "citations": [],
            }
            yield f"data: {json.dumps(empty_meta_event)}\n\n"
            yield f"data: {json.dumps({'type': 'delta', 'text': _NO_RESULTS_MESSAGE})}\n\n"
            yield f"data: {json.dumps({'type': 'done'})}\n\n"
            return

        context_text, citations = _format_context(search_resp.results)
        meta_event: dict[str, Any] = {
            "type": "citations",
            "model": self._llm.model_name,
            "citations": [c.model_dump(mode="json") for c in citations],
        }
        yield f"data: {json.dumps(meta_event)}\n\n"

        user_prompt = f"Question: {request.query}\n\nContext:\n{context_text}"
        try:
            async for token in self._llm.stream_complete(_SYSTEM_PROMPT, user_prompt):
                yield f"data: {json.dumps({'type': 'delta', 'text': token})}\n\n"
        except Exception as exc:
            logger.error(
                "rag_stream_llm_error",
                error=str(exc),
                model=self._llm.model_name,
            )
            yield f"data: {json.dumps({'type': 'error', 'message': str(exc)})}\n\n"
            return

        yield f"data: {json.dumps({'type': 'done'})}\n\n"
