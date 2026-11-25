from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from tracehound.core.config import EmbeddingModelConfig, LLMModelConfig, RerankerModelConfig
from tracehound.providers.base import EmbeddingInput


def _build_http_client(
    base_url: str,
    api_key: str,
    timeout_seconds: float,
    ca_bundle_path: str = "",
) -> httpx.AsyncClient:
    headers = {"Content-Type": "application/json"}
    if api_key and api_key != "none":
        headers["Authorization"] = f"Bearer {api_key}"

    verify: bool | str = ca_bundle_path if ca_bundle_path else True
    return httpx.AsyncClient(
        base_url=base_url.rstrip("/"),
        headers=headers,
        timeout=httpx.Timeout(timeout_seconds),
        verify=verify,
        limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
    )


class OpenAICompatEmbeddingProvider:
    """Embedding client targeting OpenAI-compatible endpoints (vLLM default)."""

    def __init__(self, config: EmbeddingModelConfig) -> None:
        self._config = config
        self._client = _build_http_client(
            base_url=config.base_url,
            api_key=config.api_key,
            timeout_seconds=config.timeout_seconds,
            ca_bundle_path=config.ca_bundle_path,
        )
        self._sem = asyncio.Semaphore(config.max_concurrency)

    @property
    def dimensions(self) -> int:
        return self._config.dimensions

    @property
    def model_name(self) -> str:
        return self._config.model

    def fingerprint(self) -> str:
        raw = json.dumps(
            {
                "model": self._config.model,
                "dimensions": self._config.dimensions,
                "query_prefix": self._config.query_prefix,
                "document_prefix_template": self._config.document_prefix_template,
            },
            sort_keys=True,
        )
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
        slug = "".join(c if c.isalnum() else "_" for c in self._config.model.lower()).strip("_")
        return f"{slug}_{self._config.dimensions}d_{digest}"

    async def _post_embeddings(self, inputs: list[str]) -> list[list[float]]:
        @retry(
            retry=retry_if_exception_type((httpx.TransportError, httpx.HTTPStatusError)),
            wait=wait_exponential(multiplier=0.5, min=0.5, max=8),
            stop=stop_after_attempt(max(1, self._config.max_retries)),
            reraise=True,
        )
        async def _call() -> list[list[float]]:
            payload: dict[str, Any] = {
                "model": self._config.model,
                "input": inputs,
            }
            if self._config.dimensions:
                payload["dimensions"] = self._config.dimensions

            async with self._sem:
                resp = await self._client.post("/embeddings", json=payload)
            if resp.status_code in {429, 502, 503, 504}:
                resp.raise_for_status()
            resp.raise_for_status()
            data = resp.json()["data"]
            data.sort(key=lambda row: row["index"])
            return [row["embedding"][: self._config.dimensions] for row in data]

        return await _call()

    async def embed_documents(self, items: list[EmbeddingInput]) -> list[list[float]]:
        if not items:
            return []
        formatted = [
            f"{self._config.document_prefix_template.format(title=item.title)}{item.text}"
            for item in items
        ]
        batch_size = max(1, self._config.batch_size)
        batches = [formatted[i : i + batch_size] for i in range(0, len(formatted), batch_size)]
        results = await asyncio.gather(*(self._post_embeddings(b) for b in batches))
        return [vec for batch in results for vec in batch]

    async def embed_query(self, query: str) -> list[float]:
        prefixed = f"{self._config.query_prefix}{query}"
        vectors = await self._post_embeddings([prefixed])
        return vectors[0]

    async def close(self) -> None:
        await self._client.aclose()


class OpenAICompatLLMProvider:
    """Chat completion client targeting OpenAI-compatible endpoints (vLLM default)."""

    def __init__(self, config: LLMModelConfig) -> None:
        self._config = config
        self._client = _build_http_client(
            base_url=config.base_url,
            api_key=config.api_key,
            timeout_seconds=config.timeout_seconds,
            ca_bundle_path=config.ca_bundle_path,
        )

    @property
    def model_name(self) -> str:
        return self._config.model

    async def complete(self, system_prompt: str, user_prompt: str) -> str:
        payload = {
            "model": self._config.model,
            "temperature": self._config.temperature,
            "max_tokens": self._config.max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        resp = await self._client.post("/chat/completions", json=payload)
        resp.raise_for_status()
        return str(resp.json()["choices"][0]["message"]["content"])

    async def stream_complete(self, system_prompt: str, user_prompt: str) -> AsyncIterator[str]:
        payload = {
            "model": self._config.model,
            "temperature": self._config.temperature,
            "max_tokens": self._config.max_tokens,
            "stream": True,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        async with self._client.stream("POST", "/chat/completions", json=payload) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line.startswith("data: "):
                    continue
                chunk = line[6:].strip()
                if chunk == "[DONE]":
                    break
                event = json.loads(chunk)
                delta = event["choices"][0].get("delta", {}).get("content")
                if delta:
                    yield delta

    async def close(self) -> None:
        await self._client.aclose()


class OpenAICompatRerankerProvider:
    """Optional cross-encoder reranker compatible with vLLM /v1/rerank and Cohere/TEI APIs."""

    def __init__(self, config: RerankerModelConfig) -> None:
        self._config = config
        self._client = _build_http_client(
            base_url=config.base_url,
            api_key=config.api_key,
            timeout_seconds=config.timeout_seconds,
        )

    async def rerank(self, query: str, documents: list[str], top_n: int) -> list[tuple[int, float]]:
        payload = {
            "model": self._config.model,
            "query": query,
            "documents": documents,
            "top_n": min(top_n, len(documents)),
        }
        resp = await self._client.post("/rerank", json=payload)
        resp.raise_for_status()
        rows = resp.json().get("results", [])
        return [(int(r["index"]), float(r["relevance_score"])) for r in rows]

    async def close(self) -> None:
        await self._client.aclose()
