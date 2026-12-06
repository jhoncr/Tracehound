"""Allowlisted streaming LLM passthrough proxy (/gw/llm/v1/models & /v1/chat/completions).

Strict security guarantees:
- NEVER registers a wildcard `{path:path}` route.
- Forwards caller `Authorization` strictly in memory with zero logging.
- Scrubs caller credentials from any error response.
- Enforces streaming body-size cap (default 20 MiB) and concurrent SSE stream caps.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import structlog
from fastapi import APIRouter, Request, Response
from fastapi.responses import StreamingResponse

from workbench_gateway.config import LLMConfig
from workbench_gateway.errors import UpstreamError
from workbench_gateway.metrics import GatewayMetrics
from workbench_gateway.security import (
    SSEStreamLimiter,
    build_ssl_context,
    read_body_limited,
    sanitize_error_detail,
)

logger = structlog.get_logger(__name__)


def _llm_target_url(base_url: str, v1_path: str) -> str:
    base = base_url.strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    return f"{base}{v1_path}"


def build_llm_httpx_client(
    config: LLMConfig,
    *,
    ca_bundle_path: str = "",
) -> httpx.AsyncClient:
    """Build pooled httpx.AsyncClient tuned for long-running vLLM/OpenAI SSE streaming."""
    limits = httpx.Limits(
        max_connections=config.max_connections,
        max_keepalive_connections=config.max_keepalive_connections,
    )
    timeout = httpx.Timeout(
        connect=config.connect_timeout_seconds,
        read=config.read_timeout_seconds,
        write=30.0,
        pool=10.0,
    )
    return httpx.AsyncClient(
        limits=limits,
        timeout=timeout,
        verify=build_ssl_context(ca_bundle_path),
        follow_redirects=False,
        trust_env=False,
    )


def _sanitize_error_body(raw_body: bytes, secret_auth: str | None) -> bytes:
    if not raw_body or not secret_auth:
        return raw_body
    try:
        text = raw_body.decode("utf-8")
    except UnicodeDecodeError:
        return raw_body
    cleaned = sanitize_error_detail(text, secrets=(secret_auth,))
    return cleaned.encode("utf-8")


def create_llm_router(
    *,
    config: LLMConfig,
    client: httpx.AsyncClient,
    sse_limiter: SSEStreamLimiter,
    metrics: GatewayMetrics,
) -> APIRouter:
    """Create allowlisted /gw/llm/v1/* router (models + chat/completions ONLY)."""
    router = APIRouter(prefix="/gw/llm/v1", tags=["llm"])

    @router.get("/models")
    async def list_models(request: Request) -> Response:
        auth_header = request.headers.get("authorization")
        outbound_headers: dict[str, str] = {"Accept": "application/json"}
        if auth_header:
            outbound_headers["Authorization"] = auth_header

        url = _llm_target_url(config.base_url, "/v1/models")
        try:
            resp = await client.get(url, headers=outbound_headers)
        except httpx.TimeoutException as exc:
            metrics.record_upstream_error("llm", "timeout")
            raise UpstreamError("LLM upstream timed out.", status_code=504) from exc
        except httpx.HTTPError as exc:
            metrics.record_upstream_error("llm", "connect")
            raise UpstreamError(
                sanitize_error_detail(
                    f"LLM upstream connection failed: {type(exc).__name__}",
                    secrets=(auth_header,) if auth_header else (),
                ),
                status_code=502,
            ) from exc

        body = resp.content
        if resp.status_code >= 500:
            metrics.record_upstream_error("llm", "http_5xx")
            body = _sanitize_error_body(body, auth_header)
        elif resp.status_code >= 400:
            metrics.record_upstream_error("llm", "http_4xx")
            body = _sanitize_error_body(body, auth_header)

        media_type = resp.headers.get("content-type", "application/json")
        return Response(
            content=body,
            status_code=resp.status_code,
            media_type=media_type,
            headers={"Cache-Control": "no-store"},
        )

    @router.post("/chat/completions", response_model=None)
    async def chat_completions(request: Request) -> Response | StreamingResponse:
        raw_body = await read_body_limited(request, config.max_body_bytes)
        auth_header = request.headers.get("authorization")

        outbound_headers: dict[str, str] = {
            "Content-Type": request.headers.get("content-type", "application/json"),
            "Accept": request.headers.get("accept", "application/json, text/event-stream"),
        }
        if auth_header:
            outbound_headers["Authorization"] = auth_header

        url = _llm_target_url(config.base_url, "/v1/chat/completions")
        upstream_req = client.build_request(
            "POST",
            url,
            headers=outbound_headers,
            content=raw_body,
        )
        try:
            upstream_resp = await client.send(upstream_req, stream=True)
        except httpx.TimeoutException as exc:
            metrics.record_upstream_error("llm", "timeout")
            raise UpstreamError("LLM upstream timed out.", status_code=504) from exc
        except httpx.HTTPError as exc:
            metrics.record_upstream_error("llm", "connect")
            raise UpstreamError(
                sanitize_error_detail(
                    f"LLM upstream connection failed: {type(exc).__name__}",
                    secrets=(auth_header,) if auth_header else (),
                ),
                status_code=502,
            ) from exc

        content_type = upstream_resp.headers.get("content-type", "application/json")
        is_sse = (
            upstream_resp.status_code < 400
            and "text/event-stream" in content_type.lower()
        )

        if is_sse:
            client_ip = str(getattr(request.state, "client_ip", "unknown"))
            client_id = getattr(request.state, "client_id", None)
            try:
                lease = sse_limiter.acquire(
                    client_ip=client_ip,
                    client_id=client_id if isinstance(client_id, str) else None,
                    stream_type="llm",
                )
            except Exception:
                await upstream_resp.aclose()
                raise

            async def _stream_sse() -> AsyncIterator[bytes]:
                try:
                    async for chunk in upstream_resp.aiter_bytes():
                        yield chunk
                except httpx.TimeoutException:
                    metrics.record_upstream_error("llm", "timeout")
                    logger.warning("llm_sse_stream_timeout")
                except httpx.HTTPError as exc:
                    metrics.record_upstream_error("llm", "connect")
                    logger.warning("llm_sse_stream_error", error_type=type(exc).__name__)
                finally:
                    try:
                        await upstream_resp.aclose()
                    finally:
                        lease.release()

            return StreamingResponse(
                _stream_sse(),
                status_code=upstream_resp.status_code,
                media_type=content_type,
                headers={
                    "X-Accel-Buffering": "no",
                    "Cache-Control": "no-store",
                },
            )

        try:
            resp_body = await upstream_resp.aread()
        finally:
            await upstream_resp.aclose()

        if upstream_resp.status_code >= 500:
            metrics.record_upstream_error("llm", "http_5xx")
            resp_body = _sanitize_error_body(resp_body, auth_header)
        elif upstream_resp.status_code >= 400:
            metrics.record_upstream_error("llm", "http_4xx")
            resp_body = _sanitize_error_body(resp_body, auth_header)

        return Response(
            content=resp_body,
            status_code=upstream_resp.status_code,
            media_type=content_type,
            headers={"Cache-Control": "no-store"},
        )

    return router
