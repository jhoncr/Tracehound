"""SearchBackendAdapter protocol, normalized search models, and doc_id safety checks."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import unquote

from pydantic import BaseModel, Field

from workbench_gateway.errors import BadRequestError


class SearchSourceInfo(BaseModel):
    name: str
    source_type: str
    status: str
    document_count: int | None = None
    last_synced_at: str | None = None


class SearchCapabilitiesResponse(BaseModel):
    enabled: bool
    provider: str
    display_name: str
    requires_user_token: bool
    supports_answer: bool
    supports_feedback: bool
    sources: list[SearchSourceInfo] = Field(default_factory=list)


class SearchQueryRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    source_types: list[str] | None = None
    filters: dict[str, str | list[str]] = Field(default_factory=dict)
    date_from: str | None = None
    date_to: str | None = None
    limit: int = Field(default=10, ge=1, le=50)
    group_by_doc: bool = True
    group_size: int = Field(default=3, ge=1, le=10)


class SearchSnippet(BaseModel):
    chunk_index: int
    total_chunks: int
    chunk_type: Literal["prose", "log"] = "prose"
    text: str
    score: float


class SearchHit(BaseModel):
    provider: str
    external_doc_id: str
    source_type: str
    external_id: str
    title: str
    canonical_url: str
    updated_at: str | None = None
    score: float
    excerpt_snapshot: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    snippets: list[SearchSnippet] = Field(default_factory=list)


class SearchQueryResponse(BaseModel):
    provider: str
    query: str
    took_ms: float
    total_returned: int
    results: list[SearchHit] = Field(default_factory=list)


class DocumentChunk(BaseModel):
    chunk_index: int
    total_chunks: int
    chunk_type: Literal["prose", "log"] = "prose"
    text: str
    title: str | None = None
    url: str | None = None
    source_type: str | None = None
    metadata: dict[str, Any] | None = None


class DocumentContextResponse(BaseModel):
    provider: str
    external_doc_id: str
    title: str | None = None
    canonical_url: str | None = None
    source_type: str | None = None
    chunks: list[DocumentChunk] = Field(default_factory=list)


class SearchAnswerRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    source_types: list[str] | None = None
    filters: dict[str, str | list[str]] = Field(default_factory=dict)
    date_from: str | None = None
    date_to: str | None = None
    limit: int = Field(default=8, ge=1, le=20)
    stream: bool = False


class SearchAnswerCitation(BaseModel):
    index: int
    provider: str
    external_doc_id: str
    title: str
    canonical_url: str
    source_type: str
    chunk_index: int


class SearchAnswerResponse(BaseModel):
    provider: str
    query: str
    answer: str
    citations: list[SearchAnswerCitation] = Field(default_factory=list)
    model: str | None = None
    took_ms: float | None = None


class SearchFeedbackRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    signal: Literal["positive", "negative", "helpful", "not_helpful"]
    external_doc_id: str | None = None
    comment: str | None = Field(default=None, max_length=2000)


class SearchFeedbackResponse(BaseModel):
    status: Literal["recorded", "ignored"]


@dataclass(slots=True)
class AnswerStreamHandle:
    """Open SSE answer stream returned by a SearchBackendAdapter."""

    iterator: AsyncIterator[str]
    aclose: Callable[[], Awaitable[None]]


@runtime_checkable
class SearchBackendAdapter(Protocol):
    """Pluggable enterprise search backend interface decoupled from Tracehound internals."""

    @property
    def provider_name(self) -> str: ...

    async def capabilities(
        self,
        *,
        user_authorization: str | None = None,
    ) -> SearchCapabilitiesResponse: ...

    async def search(
        self,
        req: SearchQueryRequest,
        *,
        user_authorization: str | None = None,
    ) -> SearchQueryResponse: ...

    async def get_document_context(
        self,
        external_doc_id: str,
        *,
        chunk_index: int | None = None,
        window: int = 2,
        user_authorization: str | None = None,
    ) -> DocumentContextResponse: ...

    async def answer(
        self,
        req: SearchAnswerRequest,
        *,
        user_authorization: str | None = None,
    ) -> SearchAnswerResponse: ...

    async def start_answer_stream(
        self,
        req: SearchAnswerRequest,
        *,
        user_authorization: str | None = None,
    ) -> AnswerStreamHandle: ...

    async def submit_feedback(
        self,
        req: SearchFeedbackRequest,
        *,
        user_authorization: str | None = None,
    ) -> SearchFeedbackResponse: ...

    async def check_reachable(self) -> bool | None: ...

    async def aclose(self) -> None: ...


_FORBIDDEN_RAW_TOKENS = ("%2e", "%5c", "%00", "..", "\\")


def validate_safe_doc_id(doc_id: str, *, raw_path: bytes | None = None) -> str:
    """Validate an external_doc_id against path traversal and admin/metrics path smuggling."""
    if raw_path is not None:
        raw_str = raw_path.decode("latin-1", errors="replace")
        marker = "/gw/search/documents/"
        idx = raw_str.lower().find(marker)
        if idx != -1:
            raw_suffix = raw_str[idx + len(marker) :]
            lower_raw = raw_suffix.lower()
            if any(tok in lower_raw for tok in _FORBIDDEN_RAW_TOKENS):
                raise BadRequestError(
                    "Invalid document ID: path traversal or encoded separator rejected.",
                    code="INVALID_DOC_ID",
                )
            if "/v1/admin" in lower_raw or "/metrics" in lower_raw:
                raise BadRequestError(
                    "Invalid document ID: forbidden target path.",
                    code="INVALID_DOC_ID",
                )

    if not doc_id or not doc_id.strip():
        raise BadRequestError("Document ID must not be empty.", code="INVALID_DOC_ID")
    if len(doc_id) > 512:
        raise BadRequestError("Document ID exceeds maximum length.", code="INVALID_DOC_ID")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in doc_id):
        raise BadRequestError(
            "Document ID contains forbidden control characters.",
            code="INVALID_DOC_ID",
        )
    if any(ch in doc_id for ch in ("\\", "?", "#")):
        raise BadRequestError(
            "Document ID contains forbidden path or query characters.",
            code="INVALID_DOC_ID",
        )

    # Check both raw and double-decoded forms to prevent double-encoding bypasses.
    decoded_once = unquote(doc_id)
    decoded_twice = unquote(decoded_once)
    for candidate in (doc_id, decoded_once, decoded_twice):
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate):
            raise BadRequestError("Invalid document ID.", code="INVALID_DOC_ID")
        if candidate.startswith("/") or candidate.startswith("\\") or "\\" in candidate:
            raise BadRequestError(
                "Invalid document ID: leading slash or backslash rejected.",
                code="INVALID_DOC_ID",
            )
        if "?" in candidate or "#" in candidate:
            raise BadRequestError(
                "Invalid document ID: query/fragment injection rejected.",
                code="INVALID_DOC_ID",
            )
        segments = candidate.split("/")
        if any(seg in ("", ".", "..") for seg in segments):
            raise BadRequestError(
                "Invalid document ID: path traversal segment rejected.",
                code="INVALID_DOC_ID",
            )
        lower = candidate.lower().strip("/")
        if (
            lower == "metrics"
            or lower.startswith("metrics/")
            or lower == "v1/admin"
            or lower.startswith("v1/admin/")
            or lower == "admin"
            or lower.startswith("admin/")
            or "/v1/admin" in lower
            or "/metrics" in lower
        ):
            raise BadRequestError(
                "Invalid document ID: access to admin or metrics paths is forbidden.",
                code="INVALID_DOC_ID",
            )

    return doc_id
