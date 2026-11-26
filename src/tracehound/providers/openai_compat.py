from __future__ import annotations

import asyncio
import hashlib
import json
import math
import ssl
import time
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
import structlog
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)
from tenacity.wait import wait_base

from tracehound.core.config import EmbeddingModelConfig, LLMModelConfig, RerankerModelConfig
from tracehound.core.observability import LLM_TTFT, MODEL_REQUEST_DURATION, MODEL_RETRIES
from tracehound.providers.base import EmbeddingInput, ModelHealthStatus

logger = structlog.get_logger(__name__)

_RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}
_EMPTY_KEY_SENTINELS = {"none", "empty"}


def _is_retryable_http_error(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in _RETRYABLE_STATUS_CODES
    return False


def _resolve_api_key(configured: str) -> str:
    cleaned = configured.strip()
    if not cleaned or cleaned.lower() in _EMPTY_KEY_SENTINELS:
        return ""
    return cleaned


def _parse_retry_after(raw_value: str | None) -> float | None:
    if not raw_value:
        return None
    stripped = raw_value.strip()
    if not stripped:
        return None
    try:
        seconds = float(stripped)
        return max(0.0, seconds)
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(stripped)
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        delta = (target - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError):
        return None


class _RetryAfterOrExponential(wait_base):
    """Honor HTTP Retry-After header when present, else exponential backoff."""

    def __init__(
        self,
        multiplier: float = 0.5,
        min_wait: float = 0.5,
        max_wait: float = 16.0,
    ) -> None:
        self._exp = wait_exponential(multiplier=multiplier, min=min_wait, max=max_wait)
        self._max_wait = max_wait

    def __call__(self, retry_state: RetryCallState) -> float:
        exc = retry_state.outcome.exception() if retry_state.outcome else None
        if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
            retry_after = _parse_retry_after(exc.response.headers.get("Retry-After"))
            if retry_after is not None:
                return min(retry_after, self._max_wait)
        return float(self._exp(retry_state))


def _make_before_sleep(role: str) -> Callable[[RetryCallState], None]:
    def _on_retry(retry_state: RetryCallState) -> None:
        MODEL_RETRIES.labels(role=role).inc()
        exc = retry_state.outcome.exception() if retry_state.outcome else None
        logger.warning(
            "model_request_retry",
            role=role,
            attempt=retry_state.attempt_number,
            error=str(exc) if exc else "",
        )

    return _on_retry


def _build_ssl_verify(
    *,
    verify_ssl: bool,
    ca_bundle_path: str,
    client_cert_path: str,
    client_key_path: str,
) -> bool | ssl.SSLContext:
    has_ca = bool(ca_bundle_path.strip())
    has_mtls = bool(client_cert_path.strip() and client_key_path.strip())
    if not has_ca and not has_mtls:
        return verify_ssl

    ssl_context = ssl.create_default_context(cafile=ca_bundle_path.strip() or None)
    if not verify_ssl:
        ssl_context.check_hostname = False
        ssl_context.verify_mode = ssl.CERT_NONE
    if has_mtls:
        ssl_context.load_cert_chain(
            certfile=client_cert_path.strip(),
            keyfile=client_key_path.strip(),
        )
    return ssl_context


def _build_http_client(
    base_url: str,
    api_key: str,
    timeout_seconds: float,
    verify_ssl: bool = True,
    ca_bundle_path: str = "",
    client_cert_path: str = "",
    client_key_path: str = "",
    max_connections: int = 32,
    auth_header: str = "Authorization",
    auth_prefix: str = "Bearer ",
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    headers = {"Content-Type": "application/json"}
    cleaned_key = _resolve_api_key(api_key)
    if cleaned_key:
        headers[auth_header] = f"{auth_prefix}{cleaned_key}"

    verify = _build_ssl_verify(
        verify_ssl=verify_ssl,
        ca_bundle_path=ca_bundle_path,
        client_cert_path=client_cert_path,
        client_key_path=client_key_path,
    )
    # Trailing slash is required by httpx so relative paths ("embeddings", "chat/completions")
    # preserve base_url path prefixes like /v1 or /v1beta/openai/.
    normalized_base = base_url.rstrip("/") + "/"
    timeout = httpx.Timeout(timeout_seconds, connect=min(10.0, timeout_seconds))
    limits = httpx.Limits(
        max_connections=max_connections,
        max_keepalive_connections=max(8, max_connections // 2),
    )
    client_kwargs: dict[str, Any] = {
        "base_url": normalized_base,
        "headers": headers,
        "timeout": timeout,
        "verify": verify,
        "limits": limits,
    }
    if transport is not None:
        client_kwargs["transport"] = transport
    return httpx.AsyncClient(**client_kwargs)


def _l2_normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    if norm <= 0.0:
        return vec
    return [x / norm for x in vec]


async def _check_openai_models_health(
    client: httpx.AsyncClient,
    *,
    role: str,
    provider: str,
    model: str,
    endpoint: str,
    timeout_seconds: float,
    allow_health_fallback: bool = False,
) -> ModelHealthStatus:
    start = time.perf_counter()
    status_label = "error"
    try:
        resp = await client.get("models", timeout=timeout_seconds)
        if allow_health_fallback and resp.status_code in {404, 405}:
            fallback_resp = await client.get("health", timeout=timeout_seconds)
            elapsed = time.perf_counter() - start
            latency_ms = round(elapsed * 1000.0, 2)
            if fallback_resp.is_success:
                status_label = "ok"
                return ModelHealthStatus(
                    ok=True,
                    provider=provider,
                    model=model,
                    endpoint=endpoint,
                    model_found=None,
                    latency_ms=latency_ms,
                    detail="ok (via /health)",
                )
            return ModelHealthStatus(
                ok=False,
                provider=provider,
                model=model,
                endpoint=endpoint,
                model_found=None,
                latency_ms=latency_ms,
                detail=f"HTTP {fallback_resp.status_code}",
            )

        elapsed = time.perf_counter() - start
        latency_ms = round(elapsed * 1000.0, 2)
        if not resp.is_success:
            return ModelHealthStatus(
                ok=False,
                provider=provider,
                model=model,
                endpoint=endpoint,
                model_found=None,
                latency_ms=latency_ms,
                detail=f"HTTP {resp.status_code}",
            )

        body = resp.json()
        data = body.get("data") if isinstance(body, dict) else None
        if isinstance(data, list):
            model_ids = {str(item.get("id", "")) for item in data if isinstance(item, dict)}
            model_found = model in model_ids
            if model_found:
                status_label = "ok"
                return ModelHealthStatus(
                    ok=True,
                    provider=provider,
                    model=model,
                    endpoint=endpoint,
                    model_found=True,
                    latency_ms=latency_ms,
                    detail="ok",
                )
            return ModelHealthStatus(
                ok=False,
                provider=provider,
                model=model,
                endpoint=endpoint,
                model_found=False,
                latency_ms=latency_ms,
                detail=f"Model '{model}' not listed by /models",
            )

        status_label = "ok"
        return ModelHealthStatus(
            ok=True,
            provider=provider,
            model=model,
            endpoint=endpoint,
            model_found=None,
            latency_ms=latency_ms,
            detail="Endpoint reachable",
        )
    except Exception as exc:
        elapsed = time.perf_counter() - start
        return ModelHealthStatus(
            ok=False,
            provider=provider,
            model=model,
            endpoint=endpoint,
            model_found=None,
            latency_ms=round(elapsed * 1000.0, 2),
            detail=str(exc),
        )
    finally:
        MODEL_REQUEST_DURATION.labels(
            role=role,
            operation="health_check",
            status=status_label,
        ).observe(time.perf_counter() - start)


class OpenAICompatEmbeddingProvider:
    """Embedding client targeting OpenAI-compatible endpoints (vLLM, TEI, etc.)."""

    def __init__(
        self,
        config: EmbeddingModelConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._config = config
        api_key = _resolve_api_key(config.api_key)
        self._client = _build_http_client(
            base_url=config.base_url,
            api_key=api_key,
            timeout_seconds=config.timeout_seconds,
            verify_ssl=config.verify_ssl,
            ca_bundle_path=config.ca_bundle_path,
            client_cert_path=config.client_cert_path,
            client_key_path=config.client_key_path,
            max_connections=config.max_connections,
            transport=transport,
        )
        self._sem = asyncio.Semaphore(max(1, config.max_concurrency))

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

    def _build_payload(self, inputs: list[str]) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self._config.model,
            "input": inputs,
        }
        if self._config.send_dimensions and self._config.dimensions > 0:
            payload["dimensions"] = self._config.dimensions
        if self._config.encoding_format:
            payload["encoding_format"] = self._config.encoding_format
        if self._config.truncate_prompt_tokens is not None:
            payload["truncate_prompt_tokens"] = self._config.truncate_prompt_tokens
        if self._config.extra_body:
            payload.update(self._config.extra_body)
        return payload

    def _process_vectors(
        self, vectors: list[list[float]], expected_count: int
    ) -> list[list[float]]:
        if len(vectors) != expected_count:
            raise ValueError(
                f"Embedding provider returned {len(vectors)} vectors for {expected_count} inputs."
            )
        target_dims = self._config.dimensions
        if not target_dims or target_dims <= 0:
            return vectors

        processed: list[list[float]] = []
        for vec in vectors:
            if len(vec) < target_dims:
                raise ValueError(
                    "Embedding dimension mismatch: "
                    f"expected at least {target_dims}, got {len(vec)}."
                )
            if len(vec) > target_dims:
                if not self._config.truncate_dimensions:
                    raise ValueError(
                        f"Embedding dimension mismatch: expected {target_dims}, got {len(vec)} "
                        "(truncate_dimensions is disabled)."
                    )
                vec = vec[:target_dims]
                if self._config.normalize_embeddings:
                    vec = _l2_normalize(vec)
            processed.append(vec)
        return processed

    async def _post_embeddings(self, inputs: list[str]) -> list[list[float]]:
        start = time.perf_counter()
        status_label = "error"
        payload = self._build_payload(inputs)
        retrying = AsyncRetrying(
            retry=retry_if_exception(_is_retryable_http_error),
            wait=_RetryAfterOrExponential(multiplier=0.5, min_wait=0.5, max_wait=16.0),
            stop=stop_after_attempt(max(1, self._config.max_retries)),
            before_sleep=_make_before_sleep("embedding"),
            reraise=True,
        )
        try:
            async for attempt in retrying:
                with attempt:
                    async with self._sem:
                        resp = await self._client.post("embeddings", json=payload)
                    resp.raise_for_status()
                    data = resp.json().get("data", [])
                    if data and "index" in data[0]:
                        data.sort(key=lambda row: row["index"])
                    vectors = [[float(x) for x in row["embedding"]] for row in data]
                    result = self._process_vectors(vectors, len(inputs))
                    status_label = "ok"
                    return result
        finally:
            MODEL_REQUEST_DURATION.labels(
                role="embedding",
                operation="embeddings",
                status=status_label,
            ).observe(time.perf_counter() - start)
        raise RuntimeError("Unreachable retry state")  # pragma: no cover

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

    async def health_check(self) -> ModelHealthStatus:
        return await _check_openai_models_health(
            self._client,
            role="embedding",
            provider=self._config.provider,
            model=self._config.model,
            endpoint=self._config.base_url,
            timeout_seconds=self._config.health_check_timeout_seconds,
        )

    async def close(self) -> None:
        await self._client.aclose()


class OpenAICompatLLMProvider:
    """Chat completion client targeting OpenAI-compatible endpoints (vLLM, etc.)."""

    def __init__(
        self,
        config: LLMModelConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._config = config
        api_key = _resolve_api_key(config.api_key)
        self._client = _build_http_client(
            base_url=config.base_url,
            api_key=api_key,
            timeout_seconds=config.timeout_seconds,
            verify_ssl=config.verify_ssl,
            ca_bundle_path=config.ca_bundle_path,
            client_cert_path=config.client_cert_path,
            client_key_path=config.client_key_path,
            max_connections=config.max_connections,
            transport=transport,
        )
        self._sem = asyncio.Semaphore(max(1, config.max_concurrency))

    @property
    def model_name(self) -> str:
        return self._config.model

    def _build_payload(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        stream: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self._config.model,
            "temperature": self._config.temperature,
            "max_tokens": self._config.max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if stream:
            payload["stream"] = True
        if self._config.extra_body:
            payload.update(self._config.extra_body)
        return payload

    async def complete(self, system_prompt: str, user_prompt: str) -> str:
        start = time.perf_counter()
        status_label = "error"
        payload = self._build_payload(system_prompt, user_prompt, stream=False)
        retrying = AsyncRetrying(
            retry=retry_if_exception(_is_retryable_http_error),
            wait=_RetryAfterOrExponential(multiplier=0.5, min_wait=0.5, max_wait=16.0),
            stop=stop_after_attempt(max(1, self._config.max_retries)),
            before_sleep=_make_before_sleep("llm"),
            reraise=True,
        )
        try:
            async for attempt in retrying:
                with attempt:
                    async with self._sem:
                        resp = await self._client.post("chat/completions", json=payload)
                    resp.raise_for_status()
                    body = resp.json()
                    choices = body.get("choices") or []
                    if not choices:
                        status_label = "ok"
                        return ""
                    message = choices[0].get("message") or {}
                    content = message.get("content")
                    status_label = "ok"
                    return "" if content is None else str(content)
        finally:
            MODEL_REQUEST_DURATION.labels(
                role="llm",
                operation="chat_completions",
                status=status_label,
            ).observe(time.perf_counter() - start)
        raise RuntimeError("Unreachable retry state")  # pragma: no cover

    async def _open_stream(self, payload: dict[str, Any]) -> httpx.Response:
        retrying = AsyncRetrying(
            retry=retry_if_exception(_is_retryable_http_error),
            wait=_RetryAfterOrExponential(multiplier=0.5, min_wait=0.5, max_wait=16.0),
            stop=stop_after_attempt(max(1, self._config.max_retries)),
            before_sleep=_make_before_sleep("llm"),
            reraise=True,
        )
        async for attempt in retrying:
            with attempt:
                req = self._client.build_request("POST", "chat/completions", json=payload)
                resp = await self._client.send(req, stream=True)
                try:
                    resp.raise_for_status()
                except BaseException:
                    await resp.aread()
                    await resp.aclose()
                    raise
                return resp
        raise RuntimeError("Unreachable retry state")  # pragma: no cover

    async def stream_complete(self, system_prompt: str, user_prompt: str) -> AsyncIterator[str]:
        start = time.perf_counter()
        status_label = "error"
        first_token_recorded = False
        payload = self._build_payload(system_prompt, user_prompt, stream=True)

        async with self._sem:
            resp: httpx.Response | None = None
            try:
                resp = await self._open_stream(payload)
                async for line in resp.aiter_lines():
                    stripped = line.strip()
                    if not stripped or stripped.startswith(":"):
                        continue
                    if not stripped.startswith("data:"):
                        continue
                    chunk = stripped[5:].strip()
                    if not chunk:
                        continue
                    if chunk == "[DONE]":
                        break
                    try:
                        event = json.loads(chunk)
                    except json.JSONDecodeError:
                        logger.warning("llm_stream_malformed_chunk", chunk=chunk[:200])
                        continue
                    if not isinstance(event, dict):
                        continue
                    choices = event.get("choices") or []
                    if not choices or not isinstance(choices[0], dict):
                        continue
                    delta_obj = choices[0].get("delta") or {}
                    if not isinstance(delta_obj, dict):
                        continue
                    delta = delta_obj.get("content")
                    if delta:
                        if not first_token_recorded:
                            LLM_TTFT.observe(time.perf_counter() - start)
                            first_token_recorded = True
                        yield str(delta)
                status_label = "ok"
            finally:
                if resp is not None:
                    await resp.aclose()
                MODEL_REQUEST_DURATION.labels(
                    role="llm",
                    operation="stream_chat_completions",
                    status=status_label,
                ).observe(time.perf_counter() - start)

    async def health_check(self) -> ModelHealthStatus:
        return await _check_openai_models_health(
            self._client,
            role="llm",
            provider=self._config.provider,
            model=self._config.model,
            endpoint=self._config.base_url,
            timeout_seconds=self._config.health_check_timeout_seconds,
        )

    async def close(self) -> None:
        await self._client.aclose()


class OpenAICompatRerankerProvider:
    """Optional cross-encoder reranker compatible with vLLM /v1/rerank and Cohere/TEI APIs."""

    def __init__(
        self,
        config: RerankerModelConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._config = config
        api_key = _resolve_api_key(config.api_key)
        self._client = _build_http_client(
            base_url=config.base_url,
            api_key=api_key,
            timeout_seconds=config.timeout_seconds,
            verify_ssl=config.verify_ssl,
            ca_bundle_path=config.ca_bundle_path,
            client_cert_path=config.client_cert_path,
            client_key_path=config.client_key_path,
            max_connections=config.max_connections,
            transport=transport,
        )
        self._sem = asyncio.Semaphore(max(1, config.max_concurrency))

    async def rerank(self, query: str, documents: list[str], top_n: int) -> list[tuple[int, float]]:
        if not documents or top_n <= 0:
            return []

        start = time.perf_counter()
        status_label = "error"
        payload: dict[str, Any] = {
            "model": self._config.model,
            "query": query,
            "documents": documents,
            "top_n": min(top_n, len(documents)),
        }
        if self._config.extra_body:
            payload.update(self._config.extra_body)

        retrying = AsyncRetrying(
            retry=retry_if_exception(_is_retryable_http_error),
            wait=_RetryAfterOrExponential(multiplier=0.5, min_wait=0.5, max_wait=16.0),
            stop=stop_after_attempt(max(1, self._config.max_retries)),
            before_sleep=_make_before_sleep("reranker"),
            reraise=True,
        )
        try:
            async for attempt in retrying:
                with attempt:
                    async with self._sem:
                        resp = await self._client.post("rerank", json=payload)
                    resp.raise_for_status()
                    body = resp.json()
                    rows = body.get("results")
                    if rows is None:
                        rows = body.get("data", [])
                    parsed: list[tuple[int, float]] = []
                    for row in rows:
                        score_val = row.get("relevance_score")
                        if score_val is None:
                            score_val = row.get("score")
                        if score_val is None:
                            raise ValueError(f"Reranker response row missing score: {row}")
                        parsed.append((int(row["index"]), float(score_val)))
                    status_label = "ok"
                    return parsed
        finally:
            MODEL_REQUEST_DURATION.labels(
                role="reranker",
                operation="rerank",
                status=status_label,
            ).observe(time.perf_counter() - start)
        raise RuntimeError("Unreachable retry state")  # pragma: no cover

    async def health_check(self) -> ModelHealthStatus:
        return await _check_openai_models_health(
            self._client,
            role="reranker",
            provider=self._config.provider,
            model=self._config.model,
            endpoint=self._config.base_url,
            timeout_seconds=self._config.health_check_timeout_seconds,
            allow_health_fallback=True,
        )

    async def close(self) -> None:
        await self._client.aclose()
