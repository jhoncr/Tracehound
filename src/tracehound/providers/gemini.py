from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from collections.abc import AsyncIterator
from typing import Any

from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from tracehound.core.config import EmbeddingModelConfig, LLMModelConfig
from tracehound.providers.base import EmbeddingInput, ModelHealthStatus
from tracehound.providers.openai_compat import _build_http_client, _is_retryable_http_error

DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"


def _resolve_gemini_api_key(configured: str) -> str:
    cleaned = configured.strip()
    if cleaned and cleaned not in {"none", "EMPTY"}:
        return cleaned
    for env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        val = os.environ.get(env_name, "").strip()
        if val:
            return val
    raise ValueError(
        "Gemini AI Studio API key is not configured. Set GEMINI_API_KEY (or GOOGLE_API_KEY) "
        "in your environment or api_key in config/models.yaml."
    )


def _normalize_model_resource(model: str) -> str:
    return model if model.startswith("models/") else f"models/{model}"


class GeminiAIStudioEmbeddingProvider:
    """Native Google AI Studio REST embedding client (gemini-embedding-2 & MRL dimensions)."""

    def __init__(self, config: EmbeddingModelConfig) -> None:
        self._config = config
        api_key = _resolve_gemini_api_key(config.api_key)
        base_url = config.base_url or DEFAULT_GEMINI_BASE_URL
        self._client = _build_http_client(
            base_url=base_url,
            api_key=api_key,
            timeout_seconds=config.timeout_seconds,
            ca_bundle_path=config.ca_bundle_path,
            auth_header="x-goog-api-key",
            auth_prefix="",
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
                "provider": self._config.provider,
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

    async def _post_batch(self, texts: list[str]) -> list[list[float]]:
        model_resource = _normalize_model_resource(self._config.model)

        @retry(
            retry=retry_if_exception(_is_retryable_http_error),
            wait=wait_exponential(multiplier=0.5, min=0.5, max=20),
            stop=stop_after_attempt(max(1, self._config.max_retries)),
            reraise=True,
        )
        async def _call() -> list[list[float]]:
            requests_payload: list[dict[str, Any]] = []
            for text in texts:
                req: dict[str, Any] = {
                    "model": model_resource,
                    "content": {"parts": [{"text": text}]},
                }
                if self._config.dimensions and self._config.dimensions > 0:
                    req["outputDimensionality"] = self._config.dimensions
                requests_payload.append(req)

            async with self._sem:
                resp = await self._client.post(
                    f"{model_resource}:batchEmbedContents",
                    json={"requests": requests_payload},
                )
            resp.raise_for_status()
            embeddings = resp.json().get("embeddings", [])
            vectors = [row["values"] for row in embeddings]
            if self._config.dimensions and self._config.dimensions > 0:
                return [vec[: self._config.dimensions] for vec in vectors]
            return vectors

        return await _call()

    async def embed_documents(self, items: list[EmbeddingInput]) -> list[list[float]]:
        if not items:
            return []
        formatted = [
            f"{self._config.document_prefix_template.format(title=item.title)}{item.text}"
            for item in items
        ]
        # Gemini batchEmbedContents supports up to 100 requests per batch.
        batch_size = max(1, min(self._config.batch_size, 100))
        batches = [formatted[i : i + batch_size] for i in range(0, len(formatted), batch_size)]
        results = await asyncio.gather(*(self._post_batch(b) for b in batches))
        return [vec for batch in results for vec in batch]

    async def embed_query(self, query: str) -> list[float]:
        prefixed = f"{self._config.query_prefix}{query}"
        vectors = await self._post_batch([prefixed])
        return vectors[0]

    async def health_check(self) -> ModelHealthStatus:
        endpoint = self._config.base_url or DEFAULT_GEMINI_BASE_URL
        model_resource = _normalize_model_resource(self._config.model)
        start = time.perf_counter()
        try:
            resp = await self._client.get(
                model_resource,
                timeout=self._config.health_check_timeout_seconds,
            )
            latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
            if resp.is_success:
                return ModelHealthStatus(
                    ok=True,
                    provider=self._config.provider,
                    model=self._config.model,
                    endpoint=endpoint,
                    model_found=True,
                    latency_ms=latency_ms,
                    detail="ok",
                )
            return ModelHealthStatus(
                ok=False,
                provider=self._config.provider,
                model=self._config.model,
                endpoint=endpoint,
                model_found=False if resp.status_code == 404 else None,
                latency_ms=latency_ms,
                detail=f"HTTP {resp.status_code}",
            )
        except Exception as exc:
            latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
            return ModelHealthStatus(
                ok=False,
                provider=self._config.provider,
                model=self._config.model,
                endpoint=endpoint,
                model_found=None,
                latency_ms=latency_ms,
                detail=str(exc),
            )

    async def close(self) -> None:
        await self._client.aclose()


class GeminiAIStudioLLMProvider:
    """Native Google AI Studio REST chat client (gemini-4-hydrogen and other Gemini models)."""

    def __init__(self, config: LLMModelConfig) -> None:
        self._config = config
        api_key = _resolve_gemini_api_key(config.api_key)
        base_url = config.base_url or DEFAULT_GEMINI_BASE_URL
        self._client = _build_http_client(
            base_url=base_url,
            api_key=api_key,
            timeout_seconds=config.timeout_seconds,
            ca_bundle_path=config.ca_bundle_path,
            auth_header="x-goog-api-key",
            auth_prefix="",
        )

    @property
    def model_name(self) -> str:
        return self._config.model

    def _build_payload(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": self._config.temperature,
                "maxOutputTokens": self._config.max_tokens,
            },
        }
        if system_prompt:
            payload["system_instruction"] = {"parts": [{"text": system_prompt}]}
        return payload

    @staticmethod
    def _extract_text(body: dict[str, Any]) -> str:
        candidates = body.get("candidates") or []
        if not candidates:
            return ""
        parts = candidates[0].get("content", {}).get("parts") or []
        return "".join(str(p.get("text", "")) for p in parts if "text" in p)

    async def complete(self, system_prompt: str, user_prompt: str) -> str:
        model_resource = _normalize_model_resource(self._config.model)

        @retry(
            retry=retry_if_exception(_is_retryable_http_error),
            wait=wait_exponential(multiplier=0.5, min=0.5, max=16),
            stop=stop_after_attempt(max(1, self._config.max_retries)),
            reraise=True,
        )
        async def _call() -> str:
            resp = await self._client.post(
                f"{model_resource}:generateContent",
                json=self._build_payload(system_prompt, user_prompt),
            )
            resp.raise_for_status()
            return self._extract_text(resp.json())

        return await _call()

    async def stream_complete(self, system_prompt: str, user_prompt: str) -> AsyncIterator[str]:
        model_resource = _normalize_model_resource(self._config.model)
        async with self._client.stream(
            "POST",
            f"{model_resource}:streamGenerateContent",
            params={"alt": "sse"},
            json=self._build_payload(system_prompt, user_prompt),
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line.startswith("data: "):
                    continue
                raw = line[6:].strip()
                if not raw:
                    continue
                text = self._extract_text(json.loads(raw))
                if text:
                    yield text

    async def health_check(self) -> ModelHealthStatus:
        endpoint = self._config.base_url or DEFAULT_GEMINI_BASE_URL
        model_resource = _normalize_model_resource(self._config.model)
        start = time.perf_counter()
        try:
            resp = await self._client.get(
                model_resource,
                timeout=self._config.health_check_timeout_seconds,
            )
            latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
            if resp.is_success:
                return ModelHealthStatus(
                    ok=True,
                    provider=self._config.provider,
                    model=self._config.model,
                    endpoint=endpoint,
                    model_found=True,
                    latency_ms=latency_ms,
                    detail="ok",
                )
            return ModelHealthStatus(
                ok=False,
                provider=self._config.provider,
                model=self._config.model,
                endpoint=endpoint,
                model_found=False if resp.status_code == 404 else None,
                latency_ms=latency_ms,
                detail=f"HTTP {resp.status_code}",
            )
        except Exception as exc:
            latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
            return ModelHealthStatus(
                ok=False,
                provider=self._config.provider,
                model=self._config.model,
                endpoint=endpoint,
                model_found=None,
                latency_ms=latency_ms,
                detail=str(exc),
            )

    async def close(self) -> None:
        await self._client.aclose()
