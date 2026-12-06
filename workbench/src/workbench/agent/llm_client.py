from __future__ import annotations

import asyncio
import json
import os
import ssl
import time
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Literal, Protocol, runtime_checkable

import httpx
import structlog
from pydantic import BaseModel, Field
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)
from tenacity.wait import wait_base

from workbench.core.config import LLMModelConfig
from workbench.core.errors import ConfigurationError, UpstreamError
from workbench.core.observability import LLM_TOKENS_TOTAL, LLM_TTFT

logger = structlog.get_logger(__name__)

DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
_EMPTY_KEY_SENTINELS = frozenset({"none", "empty"})


class LLMImagePart(BaseModel):
    """Image attachment for multimodal vision-capable LLM turns."""

    mime_type: str = "image/png"
    data_b64: str | None = None
    url: str | None = None
    alt_text: str = ""


class LLMToolCall(BaseModel):
    """Normalized tool/function call emitted by an LLM."""

    id: str = Field(default_factory=lambda: f"call_{uuid.uuid4().hex[:12]}")
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class LLMToolDefinition(BaseModel):
    """Tool schema advertised to the LLM."""

    name: str
    description: str = ""
    parameters: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )


class LLMMessage(BaseModel):
    """Multi-turn message exchanged with an LLM provider."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    tool_calls: list[LLMToolCall] = Field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None
    images: list[LLMImagePart] = Field(default_factory=list)


class LLMUsage(BaseModel):
    """Token consumption accounting for an LLM call."""

    prompt_tokens: int = 0
    completion_tokens: int = 0


class LLMStreamChunk(BaseModel):
    """Incremental event yielded from LLMClient.stream_chat()."""

    type: Literal["text_delta", "thinking_delta", "tool_call", "usage", "done"]
    delta: str = ""
    tool_call: LLMToolCall | None = None
    usage: LLMUsage | None = None
    finish_reason: str | None = None


class LLMResponse(BaseModel):
    """Aggregated response from a single LLM chat turn."""

    content: str = ""
    thinking: str = ""
    tool_calls: list[LLMToolCall] = Field(default_factory=list)
    usage: LLMUsage = Field(default_factory=LLMUsage)
    finish_reason: str | None = None


@runtime_checkable
class LLMClient(Protocol):
    """Multi-turn tool-calling + vision LLM client contract (§6.1)."""

    @property
    def model_name(self) -> str: ...

    @property
    def provider_name(self) -> str: ...

    @property
    def supports_vision(self) -> bool: ...

    def stream_chat(
        self,
        messages: list[LLMMessage],
        *,
        tools: list[LLMToolDefinition] | None = None,
        model_override: str | None = None,
    ) -> AsyncIterator[LLMStreamChunk]: ...

    async def chat(
        self,
        messages: list[LLMMessage],
        *,
        tools: list[LLMToolDefinition] | None = None,
        model_override: str | None = None,
    ) -> LLMResponse: ...

    async def close(self) -> None: ...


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


def _resolve_gemini_api_key(configured: str) -> str:
    cleaned = _resolve_api_key(configured)
    if cleaned:
        return cleaned
    for env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        val = os.environ.get(env_name, "").strip()
        if val:
            return val
    raise ConfigurationError(
        "Gemini AI Studio API key is not configured. Set GEMINI_API_KEY (or GOOGLE_API_KEY) "
        "or models.llm.api_key.",
        code="GEMINI_API_KEY_MISSING",
    )


def _parse_retry_after(raw_value: str | None) -> float | None:
    if not raw_value:
        return None
    stripped = raw_value.strip()
    if not stripped:
        return None
    try:
        return max(0.0, float(stripped))
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(stripped)
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        return max(0.0, (target - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None


class _RetryAfterOrExponential(wait_base):
    """Honor HTTP Retry-After header when present, else exponential backoff."""

    def __init__(
        self,
        multiplier: float = 0.5,
        min_wait: float = 0.25,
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
    *,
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
    normalized_base = base_url.rstrip("/") + "/"
    timeout = httpx.Timeout(timeout_seconds, connect=min(10.0, timeout_seconds))
    limits = httpx.Limits(
        max_connections=max_connections,
        max_keepalive_connections=max(8, max_connections // 2),
    )
    kwargs: dict[str, Any] = {
        "base_url": normalized_base,
        "headers": headers,
        "timeout": timeout,
        "verify": verify,
        "limits": limits,
    }
    if transport is not None:
        kwargs["transport"] = transport
    return httpx.AsyncClient(**kwargs)


def _safe_parse_tool_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return {}
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                return parsed
            return {"value": parsed}
        except json.JSONDecodeError:
            return {"_raw": stripped}
    return {}


def _normalize_gemini_model(model: str) -> str:
    return model if model.startswith("models/") else f"models/{model}"


def _record_usage_metrics(provider: str, model: str, usage: LLMUsage) -> None:
    if usage.prompt_tokens > 0:
        LLM_TOKENS_TOTAL.labels(
            provider=provider,
            model=model,
            direction="prompt",
        ).inc(usage.prompt_tokens)
    if usage.completion_tokens > 0:
        LLM_TOKENS_TOTAL.labels(
            provider=provider,
            model=model,
            direction="completion",
        ).inc(usage.completion_tokens)


class OpenAICompatibleLLMClient:
    """Multi-turn streaming + tool-calling + vision client for OpenAI/vLLM endpoints."""

    def __init__(
        self,
        config: LLMModelConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._config = config
        self._client = _build_http_client(
            base_url=config.base_url,
            api_key=config.api_key,
            timeout_seconds=config.timeout_seconds,
            verify_ssl=config.verify_ssl,
            ca_bundle_path=config.ca_bundle_path,
            client_cert_path=config.client_cert_path,
            client_key_path=config.client_key_path,
            max_connections=max(16, config.max_concurrency * 2),
            transport=transport,
        )
        self._sem = asyncio.Semaphore(max(1, config.max_concurrency))

    @property
    def model_name(self) -> str:
        return self._config.model

    @property
    def provider_name(self) -> str:
        return self._config.provider

    @property
    def supports_vision(self) -> bool:
        return self._config.supports_vision

    def _serialize_message(self, msg: LLMMessage) -> dict[str, Any]:
        if msg.role == "tool":
            return {
                "role": "tool",
                "tool_call_id": msg.tool_call_id or "",
                "content": msg.content,
            }
        if msg.role == "assistant":
            out: dict[str, Any] = {"role": "assistant", "content": msg.content or ""}
            if msg.tool_calls:
                out["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                        },
                    }
                    for tc in msg.tool_calls
                ]
            return out

        if msg.role == "user" and msg.images:
            if self._config.supports_vision:
                parts: list[dict[str, Any]] = []
                if msg.content:
                    parts.append({"type": "text", "text": msg.content})
                for img in msg.images:
                    if img.data_b64:
                        data_uri = f"data:{img.mime_type};base64,{img.data_b64}"
                        parts.append({"type": "image_url", "image_url": {"url": data_uri}})
                    elif img.url:
                        parts.append({"type": "image_url", "image_url": {"url": img.url}})
                return {"role": "user", "content": parts}

            # Vision disabled: drop image bytes cleanly and note attachments in text.
            names = ", ".join(img.alt_text or img.mime_type for img in msg.images)
            note = f"\n[Attached images omitted because model vision is disabled: {names}]"
            return {"role": "user", "content": f"{msg.content}{note}".strip()}

        return {"role": msg.role, "content": msg.content}

    def _build_payload(
        self,
        messages: list[LLMMessage],
        *,
        tools: list[LLMToolDefinition] | None,
        stream: bool,
        model_override: str | None,
    ) -> dict[str, Any]:
        model = model_override or self._config.model
        payload: dict[str, Any] = {
            "model": model,
            "messages": [self._serialize_message(m) for m in messages],
            "temperature": self._config.temperature,
            "max_tokens": self._config.max_tokens,
            "stream": stream,
        }
        if stream:
            payload["stream_options"] = {"include_usage": True}
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    },
                }
                for t in tools
            ]
            payload["tool_choice"] = "auto"
        if self._config.extra_body:
            payload.update(self._config.extra_body)
        return payload

    async def stream_chat(
        self,
        messages: list[LLMMessage],
        *,
        tools: list[LLMToolDefinition] | None = None,
        model_override: str | None = None,
    ) -> AsyncIterator[LLMStreamChunk]:
        model = model_override or self._config.model
        payload = self._build_payload(
            messages, tools=tools, stream=True, model_override=model
        )
        attempts = max(1, self._config.max_retries + 1)
        start_ts = time.perf_counter()
        ttft_recorded = False
        accumulated_tools: dict[int, dict[str, str]] = {}
        finish_reason: str | None = None
        final_usage: LLMUsage | None = None

        async for attempt in AsyncRetrying(
            retry=retry_if_exception(_is_retryable_http_error),
            wait=_RetryAfterOrExponential(),
            stop=stop_after_attempt(attempts),
            reraise=True,
        ):
            with attempt:
                emitted_any = False
                try:
                    async with self._sem:
                        async with self._client.stream(
                            "POST", "chat/completions", json=payload
                        ) as resp:
                            resp.raise_for_status()
                            async for raw_line in resp.aiter_lines():
                                line = raw_line.strip()
                                if not line or not line.startswith("data:"):
                                    continue
                                data_str = line[5:].strip()
                                if data_str == "[DONE]":
                                    break
                                try:
                                    chunk_obj = json.loads(data_str)
                                except json.JSONDecodeError:
                                    continue

                                usage_obj = chunk_obj.get("usage")
                                if isinstance(usage_obj, dict):
                                    final_usage = LLMUsage(
                                        prompt_tokens=int(usage_obj.get("prompt_tokens", 0) or 0),
                                        completion_tokens=int(
                                            usage_obj.get("completion_tokens", 0) or 0
                                        ),
                                    )

                                choices = chunk_obj.get("choices") or []
                                if not choices:
                                    continue
                                choice = choices[0]
                                if choice.get("finish_reason"):
                                    finish_reason = str(choice["finish_reason"])
                                delta = choice.get("delta") or {}

                                reasoning = delta.get("reasoning_content")
                                if isinstance(reasoning, str) and reasoning:
                                    if not ttft_recorded:
                                        LLM_TTFT.labels(
                                            provider=self.provider_name, model=model
                                        ).observe(time.perf_counter() - start_ts)
                                        ttft_recorded = True
                                    emitted_any = True
                                    yield LLMStreamChunk(type="thinking_delta", delta=reasoning)

                                content = delta.get("content")
                                if isinstance(content, str) and content:
                                    if not ttft_recorded:
                                        LLM_TTFT.labels(
                                            provider=self.provider_name, model=model
                                        ).observe(time.perf_counter() - start_ts)
                                        ttft_recorded = True
                                    emitted_any = True
                                    yield LLMStreamChunk(type="text_delta", delta=content)

                                tc_deltas = delta.get("tool_calls") or []
                                for tc_delta in tc_deltas:
                                    if not isinstance(tc_delta, dict):
                                        continue
                                    idx = int(tc_delta.get("index", 0))
                                    entry = accumulated_tools.setdefault(
                                        idx, {"id": "", "name": "", "arguments": ""}
                                    )
                                    if tc_delta.get("id"):
                                        entry["id"] = str(tc_delta["id"])
                                    fn = tc_delta.get("function") or {}
                                    if isinstance(fn, dict):
                                        if fn.get("name"):
                                            entry["name"] += str(fn["name"])
                                        if fn.get("arguments"):
                                            entry["arguments"] += str(fn["arguments"])
                except httpx.HTTPStatusError as exc:
                    if emitted_any or not _is_retryable_http_error(exc):
                        raise UpstreamError(
                            f"LLM request failed with HTTP {exc.response.status_code}.",
                            code="LLM_UPSTREAM_ERROR",
                            details={"status_code": exc.response.status_code},
                        ) from exc
                    raise
                except httpx.TransportError as exc:
                    if emitted_any:
                        raise UpstreamError(
                            f"LLM stream interrupted: {exc}",
                            code="LLM_STREAM_ERROR",
                        ) from exc
                    raise

        for idx in sorted(accumulated_tools):
            entry = accumulated_tools[idx]
            if not entry["name"]:
                continue
            call = LLMToolCall(
                id=entry["id"] or f"call_{uuid.uuid4().hex[:12]}",
                name=entry["name"],
                arguments=_safe_parse_tool_args(entry["arguments"]),
            )
            yield LLMStreamChunk(type="tool_call", tool_call=call)

        if final_usage is not None:
            _record_usage_metrics(self.provider_name, model, final_usage)
            yield LLMStreamChunk(type="usage", usage=final_usage)

        yield LLMStreamChunk(type="done", finish_reason=finish_reason or "stop")

    async def chat(
        self,
        messages: list[LLMMessage],
        *,
        tools: list[LLMToolDefinition] | None = None,
        model_override: str | None = None,
    ) -> LLMResponse:
        model = model_override or self._config.model
        payload = self._build_payload(
            messages, tools=tools, stream=False, model_override=model
        )
        attempts = max(1, self._config.max_retries + 1)
        start_ts = time.perf_counter()

        async for attempt in AsyncRetrying(
            retry=retry_if_exception(_is_retryable_http_error),
            wait=_RetryAfterOrExponential(),
            stop=stop_after_attempt(attempts),
            reraise=True,
        ):
            with attempt:
                try:
                    async with self._sem:
                        resp = await self._client.post("chat/completions", json=payload)
                    resp.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    if not _is_retryable_http_error(exc):
                        raise UpstreamError(
                            f"LLM request failed with HTTP {exc.response.status_code}.",
                            code="LLM_UPSTREAM_ERROR",
                            details={"status_code": exc.response.status_code},
                        ) from exc
                    raise

                LLM_TTFT.labels(provider=self.provider_name, model=model).observe(
                    time.perf_counter() - start_ts
                )
                body = resp.json()
                choices = body.get("choices") or []
                choice = choices[0] if choices else {}
                msg = choice.get("message") or {}
                content = str(msg.get("content") or "")
                thinking = str(msg.get("reasoning_content") or "")
                tool_calls: list[LLMToolCall] = []
                for tc in msg.get("tool_calls") or []:
                    fn = tc.get("function") or {}
                    tool_calls.append(
                        LLMToolCall(
                            id=str(tc.get("id") or f"call_{uuid.uuid4().hex[:12]}"),
                            name=str(fn.get("name") or ""),
                            arguments=_safe_parse_tool_args(fn.get("arguments")),
                        )
                    )
                usage_obj = body.get("usage") or {}
                usage = LLMUsage(
                    prompt_tokens=int(usage_obj.get("prompt_tokens", 0) or 0),
                    completion_tokens=int(usage_obj.get("completion_tokens", 0) or 0),
                )
                _record_usage_metrics(self.provider_name, model, usage)
                return LLMResponse(
                    content=content,
                    thinking=thinking,
                    tool_calls=tool_calls,
                    usage=usage,
                    finish_reason=choice.get("finish_reason"),
                )

        raise UpstreamError("LLM chat request failed after retries.", code="LLM_UPSTREAM_ERROR")

    async def close(self) -> None:
        await self._client.aclose()


class GeminiAIStudioLLMClient:
    """Native Google AI Studio REST multi-turn + tool-calling + vision LLM client."""

    def __init__(
        self,
        config: LLMModelConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._config = config
        api_key = _resolve_gemini_api_key(config.api_key)
        base_url = config.base_url or DEFAULT_GEMINI_BASE_URL
        self._client = _build_http_client(
            base_url=base_url,
            api_key=api_key,
            timeout_seconds=config.timeout_seconds,
            verify_ssl=config.verify_ssl,
            ca_bundle_path=config.ca_bundle_path,
            client_cert_path=config.client_cert_path,
            client_key_path=config.client_key_path,
            max_connections=max(16, config.max_concurrency * 2),
            auth_header="x-goog-api-key",
            auth_prefix="",
            transport=transport,
        )
        self._sem = asyncio.Semaphore(max(1, config.max_concurrency))

    @property
    def model_name(self) -> str:
        return self._config.model

    @property
    def provider_name(self) -> str:
        return self._config.provider

    @property
    def supports_vision(self) -> bool:
        return self._config.supports_vision

    def _build_payload(
        self,
        messages: list[LLMMessage],
        *,
        tools: list[LLMToolDefinition] | None,
    ) -> dict[str, Any]:
        system_chunks: list[str] = []
        contents: list[dict[str, Any]] = []

        for msg in messages:
            if msg.role == "system":
                if msg.content:
                    system_chunks.append(msg.content)
                continue

            if msg.role == "user":
                parts: list[dict[str, Any]] = []
                text = msg.content
                if msg.images:
                    if self._config.supports_vision:
                        if text:
                            parts.append({"text": text})
                        for img in msg.images:
                            if img.data_b64:
                                parts.append(
                                    {
                                        "inlineData": {
                                            "mimeType": img.mime_type,
                                            "data": img.data_b64,
                                        }
                                    }
                                )
                            elif img.url:
                                parts.append(
                                    {
                                        "fileData": {
                                            "mimeType": img.mime_type,
                                            "fileUri": img.url,
                                        }
                                    }
                                )
                    else:
                        names = ", ".join(img.alt_text or img.mime_type for img in msg.images)
                        note = (
                            f"\n[Attached images omitted because model vision is disabled: {names}]"
                        )
                        parts.append({"text": f"{text}{note}".strip()})
                else:
                    parts.append({"text": text})
                contents.append({"role": "user", "parts": parts})
                continue

            if msg.role == "assistant":
                parts = []
                if msg.content:
                    parts.append({"text": msg.content})
                for tc in msg.tool_calls:
                    parts.append(
                        {
                            "functionCall": {
                                "name": tc.name,
                                "args": tc.arguments,
                            }
                        }
                    )
                if parts:
                    contents.append({"role": "model", "parts": parts})
                continue

            if msg.role == "tool":
                response_obj: dict[str, Any]
                try:
                    parsed = json.loads(msg.content)
                    response_obj = parsed if isinstance(parsed, dict) else {"result": parsed}
                except json.JSONDecodeError:
                    response_obj = {"result": msg.content}
                contents.append(
                    {
                        "role": "user",
                        "parts": [
                            {
                                "functionResponse": {
                                    "name": msg.name or msg.tool_call_id or "tool",
                                    "response": response_obj,
                                }
                            }
                        ],
                    }
                )

        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {
                "temperature": self._config.temperature,
                "maxOutputTokens": self._config.max_tokens,
            },
        }
        if system_chunks:
            payload["system_instruction"] = {
                "parts": [{"text": "\n\n".join(system_chunks)}]
            }
        if tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t.name,
                            "description": t.description,
                            "parameters": t.parameters,
                        }
                        for t in tools
                    ]
                }
            ]
        return payload

    @staticmethod
    def _extract_chunks_from_body(body: dict[str, Any]) -> tuple[
        list[LLMStreamChunk], LLMUsage | None, str | None
    ]:
        chunks: list[LLMStreamChunk] = []
        finish_reason: str | None = None
        candidates = body.get("candidates") or []
        if candidates:
            cand = candidates[0]
            if cand.get("finishReason"):
                finish_reason = str(cand["finishReason"])
            parts = cand.get("content", {}).get("parts") or []
            for part in parts:
                if not isinstance(part, dict):
                    continue
                if part.get("thought") and isinstance(part.get("text"), str):
                    chunks.append(LLMStreamChunk(type="thinking_delta", delta=part["text"]))
                elif isinstance(part.get("text"), str) and part["text"]:
                    chunks.append(LLMStreamChunk(type="text_delta", delta=part["text"]))
                elif isinstance(part.get("functionCall"), dict):
                    fc = part["functionCall"]
                    call = LLMToolCall(
                        id=str(fc.get("id") or f"call_{uuid.uuid4().hex[:12]}"),
                        name=str(fc.get("name") or ""),
                        arguments=_safe_parse_tool_args(fc.get("args")),
                    )
                    chunks.append(LLMStreamChunk(type="tool_call", tool_call=call))

        usage: LLMUsage | None = None
        usage_meta = body.get("usageMetadata")
        if isinstance(usage_meta, dict):
            usage = LLMUsage(
                prompt_tokens=int(usage_meta.get("promptTokenCount", 0) or 0),
                completion_tokens=int(usage_meta.get("candidatesTokenCount", 0) or 0),
            )
        return chunks, usage, finish_reason

    async def stream_chat(
        self,
        messages: list[LLMMessage],
        *,
        tools: list[LLMToolDefinition] | None = None,
        model_override: str | None = None,
    ) -> AsyncIterator[LLMStreamChunk]:
        model = model_override or self._config.model
        model_resource = _normalize_gemini_model(model)
        payload = self._build_payload(messages, tools=tools)
        attempts = max(1, self._config.max_retries + 1)
        start_ts = time.perf_counter()
        ttft_recorded = False
        final_usage: LLMUsage | None = None
        finish_reason: str | None = None

        async for attempt in AsyncRetrying(
            retry=retry_if_exception(_is_retryable_http_error),
            wait=_RetryAfterOrExponential(),
            stop=stop_after_attempt(attempts),
            reraise=True,
        ):
            with attempt:
                emitted_any = False
                try:
                    async with self._sem:
                        async with self._client.stream(
                            "POST",
                            f"{model_resource}:streamGenerateContent",
                            params={"alt": "sse"},
                            json=payload,
                        ) as resp:
                            resp.raise_for_status()
                            async for raw_line in resp.aiter_lines():
                                line = raw_line.strip()
                                if not line.startswith("data:"):
                                    continue
                                data_str = line[5:].strip()
                                if not data_str or data_str == "[DONE]":
                                    continue
                                try:
                                    body = json.loads(data_str)
                                except json.JSONDecodeError:
                                    continue
                                chunks, usage, reason = self._extract_chunks_from_body(body)
                                if usage is not None:
                                    final_usage = usage
                                if reason is not None:
                                    finish_reason = reason
                                for ch in chunks:
                                    if not ttft_recorded:
                                        LLM_TTFT.labels(
                                            provider=self.provider_name, model=model
                                        ).observe(time.perf_counter() - start_ts)
                                        ttft_recorded = True
                                    emitted_any = True
                                    yield ch
                except httpx.HTTPStatusError as exc:
                    if emitted_any or not _is_retryable_http_error(exc):
                        raise UpstreamError(
                            f"Gemini request failed with HTTP {exc.response.status_code}.",
                            code="LLM_UPSTREAM_ERROR",
                            details={"status_code": exc.response.status_code},
                        ) from exc
                    raise
                except httpx.TransportError as exc:
                    if emitted_any:
                        raise UpstreamError(
                            f"Gemini stream interrupted: {exc}",
                            code="LLM_STREAM_ERROR",
                        ) from exc
                    raise

        if final_usage is not None:
            _record_usage_metrics(self.provider_name, model, final_usage)
            yield LLMStreamChunk(type="usage", usage=final_usage)
        yield LLMStreamChunk(type="done", finish_reason=finish_reason or "STOP")

    async def chat(
        self,
        messages: list[LLMMessage],
        *,
        tools: list[LLMToolDefinition] | None = None,
        model_override: str | None = None,
    ) -> LLMResponse:
        model = model_override or self._config.model
        model_resource = _normalize_gemini_model(model)
        payload = self._build_payload(messages, tools=tools)
        attempts = max(1, self._config.max_retries + 1)
        start_ts = time.perf_counter()

        async for attempt in AsyncRetrying(
            retry=retry_if_exception(_is_retryable_http_error),
            wait=_RetryAfterOrExponential(),
            stop=stop_after_attempt(attempts),
            reraise=True,
        ):
            with attempt:
                try:
                    async with self._sem:
                        resp = await self._client.post(
                            f"{model_resource}:generateContent",
                            json=payload,
                        )
                    resp.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    if not _is_retryable_http_error(exc):
                        raise UpstreamError(
                            f"Gemini request failed with HTTP {exc.response.status_code}.",
                            code="LLM_UPSTREAM_ERROR",
                            details={"status_code": exc.response.status_code},
                        ) from exc
                    raise

                LLM_TTFT.labels(provider=self.provider_name, model=model).observe(
                    time.perf_counter() - start_ts
                )
                chunks, usage, reason = self._extract_chunks_from_body(resp.json())
                content_parts: list[str] = []
                thinking_parts: list[str] = []
                tool_calls: list[LLMToolCall] = []
                for ch in chunks:
                    if ch.type == "text_delta":
                        content_parts.append(ch.delta)
                    elif ch.type == "thinking_delta":
                        thinking_parts.append(ch.delta)
                    elif ch.type == "tool_call" and ch.tool_call is not None:
                        tool_calls.append(ch.tool_call)
                resolved_usage = usage or LLMUsage()
                _record_usage_metrics(self.provider_name, model, resolved_usage)
                return LLMResponse(
                    content="".join(content_parts),
                    thinking="".join(thinking_parts),
                    tool_calls=tool_calls,
                    usage=resolved_usage,
                    finish_reason=reason,
                )

        raise UpstreamError("Gemini chat request failed after retries.", code="LLM_UPSTREAM_ERROR")

    async def close(self) -> None:
        await self._client.aclose()


def build_llm_client(
    config: LLMModelConfig,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> LLMClient:
    """Factory constructing the configured multi-turn LLMClient."""
    if config.provider == "openai_compatible":
        return OpenAICompatibleLLMClient(config, transport=transport)
    if config.provider == "gemini_ai_studio":
        return GeminiAIStudioLLMClient(config, transport=transport)
    raise ConfigurationError(
        f"Unsupported LLM provider '{config.provider}'.",
        code="UNSUPPORTED_LLM_PROVIDER",
    )
