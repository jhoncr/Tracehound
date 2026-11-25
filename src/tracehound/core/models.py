from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, computed_field


class SyncCursor(BaseModel):
    """Serializable watermark for keyset/cursor incremental sync."""

    updated_at: datetime | None = None
    last_id: str | None = None
    extra: dict[str, Any] = Field(default_factory=dict)


class CanonicalDocument(BaseModel):
    """Unified normalized document yielded by all connectors."""

    parent_doc_id: str
    source_type: str
    external_id: str
    title: str
    content: str
    log_snippets: list[str] = Field(default_factory=list)
    created_at: datetime | None = None
    updated_at: datetime
    url: str
    acl_principals: list[str] = Field(default_factory=lambda: ["public:internal"])
    metadata: dict[str, str | int | float | bool | list[str]] = Field(default_factory=dict)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def content_hash(self) -> str:
        payload = json.dumps(
            {
                "title": self.title,
                "content": self.content,
                "log_snippets": self.log_snippets,
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @computed_field  # type: ignore[prop-decorator]
    @property
    def metadata_hash(self) -> str:
        payload = json.dumps(
            {
                "url": self.url,
                "acl_principals": sorted(self.acl_principals),
                "metadata": self.metadata,
                "updated_at": self.updated_at.isoformat(),
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class Chunk(BaseModel):
    """Individual prose or log chunk derived from a CanonicalDocument."""

    parent_doc_id: str
    source_type: str
    external_id: str
    title: str
    chunk_index: int
    total_chunks: int
    chunk_type: Literal["prose", "log"]
    text: str
    embedding_text: str
    exact_tokens: list[str] = Field(default_factory=list)
    updated_at: datetime
    url: str
    acl_principals: list[str] = Field(default_factory=lambda: ["public:internal"])
    metadata: dict[str, Any] = Field(default_factory=dict)


class SparseVector(BaseModel):
    indices: list[int]
    values: list[float]


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    source_types: list[str] | None = None
    filters: dict[str, str | list[str]] = Field(default_factory=dict)
    date_from: datetime | None = None
    date_to: datetime | None = None
    limit: int = Field(default=10, ge=1, le=50)
    group_by_doc: bool = True
    group_size: int = Field(default=3, ge=1, le=10)
    use_reranker: bool | None = None


class MatchedSnippet(BaseModel):
    chunk_index: int
    total_chunks: int
    chunk_type: Literal["prose", "log"]
    text: str
    score: float


class SearchHitGroup(BaseModel):
    parent_doc_id: str
    source_type: str
    external_id: str
    title: str
    url: str
    updated_at: datetime
    score: float
    metadata: dict[str, Any] = Field(default_factory=dict)
    snippets: list[MatchedSnippet] = Field(default_factory=list)


class SearchResponse(BaseModel):
    query: str
    took_ms: float
    total_returned: int
    results: list[SearchHitGroup]


class AnswerRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    source_types: list[str] | None = None
    filters: dict[str, str | list[str]] = Field(default_factory=dict)
    date_from: datetime | None = None
    date_to: datetime | None = None
    limit: int = Field(default=8, ge=1, le=20)
    stream: bool = False


class AnswerCitation(BaseModel):
    index: int
    parent_doc_id: str
    title: str
    url: str
    source_type: str
    chunk_index: int


class AnswerResponse(BaseModel):
    query: str
    answer: str
    citations: list[AnswerCitation]
    model: str
    took_ms: float


class HealthStatus(BaseModel):
    ok: bool
    detail: str = ""
