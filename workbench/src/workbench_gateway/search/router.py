"""FastAPI router for normalized /gw/search/* endpoints."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import TypeVar

from fastapi import APIRouter, Header, Query, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ValidationError

from workbench_gateway.config import SearchConfig
from workbench_gateway.errors import BadRequestError
from workbench_gateway.search.base import (
    DocumentContextResponse,
    SearchAnswerRequest,
    SearchAnswerResponse,
    SearchBackendAdapter,
    SearchCapabilitiesResponse,
    SearchFeedbackRequest,
    SearchFeedbackResponse,
    SearchQueryRequest,
    SearchQueryResponse,
    validate_safe_doc_id,
)
from workbench_gateway.security import SSEStreamLimiter, read_body_limited

_ModelT = TypeVar("_ModelT", bound=BaseModel)


async def _parse_limited_json_model(
    request: Request,
    max_bytes: int,
    model_cls: type[_ModelT],
) -> _ModelT:
    raw = await read_body_limited(request, max_bytes)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise BadRequestError("Request body must be valid UTF-8 JSON.") from exc
    try:
        return model_cls.model_validate(data)
    except ValidationError as exc:
        raise BadRequestError(f"Invalid request payload: {exc.errors()[0]['msg']}") from exc


def create_search_router(
    *,
    adapter: SearchBackendAdapter,
    config: SearchConfig,
    sse_limiter: SSEStreamLimiter,
) -> APIRouter:
    """Create the /gw/search/* router backed by the active SearchBackendAdapter."""
    router = APIRouter(prefix="/gw/search", tags=["search"])

    @router.get("/capabilities", response_model=SearchCapabilitiesResponse)
    async def search_capabilities(
        x_search_authorization: str | None = Header(default=None),
    ) -> SearchCapabilitiesResponse:
        return await adapter.capabilities(user_authorization=x_search_authorization)

    @router.post("/query", response_model=SearchQueryResponse)
    async def search_query(
        request: Request,
        x_search_authorization: str | None = Header(default=None),
    ) -> SearchQueryResponse:
        payload = await _parse_limited_json_model(
            request, config.max_body_bytes, SearchQueryRequest
        )
        return await adapter.search(payload, user_authorization=x_search_authorization)

    @router.get("/documents/{doc_id:path}", response_model=DocumentContextResponse)
    async def get_document(
        doc_id: str,
        request: Request,
        chunk_index: int | None = Query(default=None, ge=0),
        window: int = Query(default=2, ge=0, le=20),
        x_search_authorization: str | None = Header(default=None),
    ) -> DocumentContextResponse:
        raw_path = request.scope.get("raw_path")
        safe_id = validate_safe_doc_id(
            doc_id,
            raw_path=raw_path if isinstance(raw_path, bytes) else None,
        )
        return await adapter.get_document_context(
            safe_id,
            chunk_index=chunk_index,
            window=window,
            user_authorization=x_search_authorization,
        )

    @router.post("/answer", response_model=None)
    async def search_answer(
        request: Request,
        x_search_authorization: str | None = Header(default=None),
    ) -> SearchAnswerResponse | StreamingResponse:
        payload = await _parse_limited_json_model(
            request, config.max_body_bytes, SearchAnswerRequest
        )
        if not payload.stream:
            return await adapter.answer(payload, user_authorization=x_search_authorization)

        client_ip = str(getattr(request.state, "client_ip", "unknown"))
        client_id = getattr(request.state, "client_id", None)
        lease = sse_limiter.acquire(
            client_ip=client_ip,
            client_id=client_id if isinstance(client_id, str) else None,
            stream_type="search_answer",
        )
        try:
            handle = await adapter.start_answer_stream(
                payload,
                user_authorization=x_search_authorization,
            )
        except Exception:
            lease.release()
            raise

        async def _stream_body() -> AsyncIterator[str]:
            try:
                async for chunk in handle.iterator:
                    yield chunk
            finally:
                try:
                    await handle.aclose()
                finally:
                    lease.release()

        return StreamingResponse(
            _stream_body(),
            media_type="text/event-stream",
            headers={
                "X-Accel-Buffering": "no",
                "Cache-Control": "no-store",
            },
        )

    @router.post(
        "/feedback",
        status_code=status.HTTP_202_ACCEPTED,
        response_model=SearchFeedbackResponse,
    )
    async def search_feedback(
        request: Request,
        x_search_authorization: str | None = Header(default=None),
    ) -> SearchFeedbackResponse:
        payload = await _parse_limited_json_model(
            request, config.max_body_bytes, SearchFeedbackRequest
        )
        return await adapter.submit_feedback(payload, user_authorization=x_search_authorization)

    return router
