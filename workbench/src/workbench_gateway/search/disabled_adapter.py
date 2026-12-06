"""Graceful no-op SearchBackendAdapter when search.provider == 'none'."""

from __future__ import annotations

from workbench_gateway.errors import SearchUnsupportedError
from workbench_gateway.search.base import (
    AnswerStreamHandle,
    DocumentContextResponse,
    SearchAnswerRequest,
    SearchAnswerResponse,
    SearchCapabilitiesResponse,
    SearchFeedbackRequest,
    SearchFeedbackResponse,
    SearchQueryRequest,
    SearchQueryResponse,
    validate_safe_doc_id,
)


class DisabledSearchAdapter:
    """Clean no-op search adapter when enterprise search is disabled."""

    def __init__(self, *, display_name: str = "Enterprise Search") -> None:
        self._display_name = display_name

    @property
    def provider_name(self) -> str:
        return "none"

    async def capabilities(
        self,
        *,
        user_authorization: str | None = None,
    ) -> SearchCapabilitiesResponse:
        del user_authorization
        return SearchCapabilitiesResponse(
            enabled=False,
            provider="none",
            display_name=self._display_name,
            requires_user_token=False,
            supports_answer=False,
            supports_feedback=False,
            sources=[],
        )

    async def search(
        self,
        req: SearchQueryRequest,
        *,
        user_authorization: str | None = None,
    ) -> SearchQueryResponse:
        del user_authorization
        return SearchQueryResponse(
            provider="none",
            query=req.query,
            took_ms=0.0,
            total_returned=0,
            results=[],
        )

    async def get_document_context(
        self,
        external_doc_id: str,
        *,
        chunk_index: int | None = None,
        window: int = 2,
        user_authorization: str | None = None,
    ) -> DocumentContextResponse:
        del chunk_index, window, user_authorization
        validate_safe_doc_id(external_doc_id)
        raise SearchUnsupportedError("Enterprise search is disabled (search.provider=none).")

    async def answer(
        self,
        req: SearchAnswerRequest,
        *,
        user_authorization: str | None = None,
    ) -> SearchAnswerResponse:
        del req, user_authorization
        raise SearchUnsupportedError("Enterprise search answer synthesis is disabled.")

    async def start_answer_stream(
        self,
        req: SearchAnswerRequest,
        *,
        user_authorization: str | None = None,
    ) -> AnswerStreamHandle:
        del req, user_authorization
        raise SearchUnsupportedError("Enterprise search answer synthesis is disabled.")

    async def submit_feedback(
        self,
        req: SearchFeedbackRequest,
        *,
        user_authorization: str | None = None,
    ) -> SearchFeedbackResponse:
        del req, user_authorization
        return SearchFeedbackResponse(status="ignored")

    async def check_reachable(self) -> bool | None:
        return None

    async def aclose(self) -> None:
        return None
