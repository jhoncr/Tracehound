from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from tracehound.core.models import SparseVector


@dataclass(frozen=True)
class EmbeddingInput:
    title: str
    text: str


@dataclass(frozen=True)
class ModelHealthStatus:
    ok: bool
    provider: str
    model: str
    endpoint: str
    model_found: bool | None = None
    latency_ms: float | None = None
    detail: str = ""


@runtime_checkable
class EmbeddingProvider(Protocol):
    @property
    def dimensions(self) -> int: ...

    @property
    def model_name(self) -> str: ...

    def fingerprint(self) -> str:
        """Deterministic identifier verifying Qdrant collection vector compatibility."""
        ...

    async def embed_documents(self, items: list[EmbeddingInput]) -> list[list[float]]: ...

    async def embed_query(self, query: str) -> list[float]: ...

    async def health_check(self) -> ModelHealthStatus: ...

    async def close(self) -> None: ...


@runtime_checkable
class SparseEmbeddingProvider(Protocol):
    def embed_documents(self, texts: list[str]) -> list[SparseVector]: ...

    def embed_query(self, query: str) -> SparseVector: ...


@runtime_checkable
class LLMProvider(Protocol):
    @property
    def model_name(self) -> str: ...

    async def complete(self, system_prompt: str, user_prompt: str) -> str: ...

    def stream_complete(self, system_prompt: str, user_prompt: str) -> AsyncIterator[str]: ...

    async def health_check(self) -> ModelHealthStatus: ...

    async def close(self) -> None: ...


@runtime_checkable
class RerankerProvider(Protocol):
    async def rerank(
        self, query: str, documents: list[str], top_n: int
    ) -> list[tuple[int, float]]: ...

    async def health_check(self) -> ModelHealthStatus: ...

    async def close(self) -> None: ...
