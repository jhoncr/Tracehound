"""Pluggable enterprise search backend adapters and /gw/search/* router."""

from __future__ import annotations

from workbench_gateway.search.base import (
    AnswerStreamHandle,
    DocumentChunk,
    DocumentContextResponse,
    SearchAnswerCitation,
    SearchAnswerRequest,
    SearchAnswerResponse,
    SearchBackendAdapter,
    SearchCapabilitiesResponse,
    SearchFeedbackRequest,
    SearchFeedbackResponse,
    SearchHit,
    SearchQueryRequest,
    SearchQueryResponse,
    SearchSnippet,
    SearchSourceInfo,
    validate_safe_doc_id,
)
from workbench_gateway.search.disabled_adapter import DisabledSearchAdapter
from workbench_gateway.search.router import create_search_router
from workbench_gateway.search.tracehound_adapter import TracehoundSearchAdapter

__all__ = [
    "AnswerStreamHandle",
    "DisabledSearchAdapter",
    "DocumentChunk",
    "DocumentContextResponse",
    "SearchAnswerCitation",
    "SearchAnswerRequest",
    "SearchAnswerResponse",
    "SearchBackendAdapter",
    "SearchCapabilitiesResponse",
    "SearchFeedbackRequest",
    "SearchFeedbackResponse",
    "SearchHit",
    "SearchQueryRequest",
    "SearchQueryResponse",
    "SearchSnippet",
    "SearchSourceInfo",
    "TracehoundSearchAdapter",
    "create_search_router",
    "validate_safe_doc_id",
]
