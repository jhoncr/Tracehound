"""Stateless Streamable HTTP MCP proxy (/gw/mcp/catalog/{server_id} & /gw/mcp/proxy).

Security guarantees:
- Catalog MCPs resolve target URL strictly server-side from catalog.yaml.
- Custom MCP proxy (/gw/mcp/proxy) returns 403 when allow_custom_urls is False,
  and enforces full DNS-pinned SSRF protection (ssrf.py) when enabled.
- Forwards optional X-MCP-Authorization -> upstream Authorization strictly in memory
  (never forwards the user's LLM Authorization header, zero credential logging).
- Bidirectionally preserves Mcp-Session-Id, MCP-Protocol-Version, Accept, Last-Event-ID.
- Enforces request and streaming response byte caps (default 2 MiB) and SSE caps.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import structlog
from fastapi import APIRouter, Request, Response
from fastapi.responses import StreamingResponse

from workbench_gateway.catalog import LoadedCatalog
from workbench_gateway.config import MCPConfig
from workbench_gateway.errors import (
    BadRequestError,
    GatewayError,
    PayloadTooLargeError,
    SSRFBlockedError,
    UpstreamError,
)
from workbench_gateway.metrics import GatewayMetrics
from workbench_gateway.security import (
    SSEStreamLimiter,
    build_ssl_context,
    read_body_limited,
    sanitize_error_detail,
)
from workbench_gateway.ssrf import validate_mcp_url

logger = structlog.get_logger(__name__)

_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})


def build_mcp_catalog_httpx_client(
    config: MCPConfig,
    *,
    ca_bundle_path: str = "",
) -> httpx.AsyncClient:
    """Build pooled httpx.AsyncClient for admin-curated catalog MCP endpoints."""
    timeout = httpx.Timeout(
        config.timeout_seconds,
        connect=min(10.0, config.timeout_seconds),
    )
    return httpx.AsyncClient(
        timeout=timeout,
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=25),
        verify=build_ssl_context(ca_bundle_path),
        follow_redirects=False,
        trust_env=False,
    )


def _sanitize_body(raw_body: bytes, mcp_auth: str | None) -> bytes:
    if not raw_body or not mcp_auth:
        return raw_body
    try:
        text = raw_body.decode("utf-8")
    except UnicodeDecodeError:
        return raw_body
    return sanitize_error_detail(text, secrets=(mcp_auth,)).encode("utf-8")


async def _read_bounded_response(
    resp: httpx.Response,
    *,
    max_bytes: int,
    upstream_label: str,
    metrics: GatewayMetrics,
) -> bytes:
    chunks: list[bytes] = []
    total = 0
    async for chunk in resp.aiter_bytes():
        total += len(chunk)
        if total > max_bytes:
            metrics.record_upstream_error(upstream_label, "too_large")
            raise PayloadTooLargeError(
                f"MCP upstream response exceeded {max_bytes} bytes.",
                max_bytes=max_bytes,
            )
        chunks.append(chunk)
    return b"".join(chunks)


def create_mcp_router(
    *,
    config: MCPConfig,
    catalog: LoadedCatalog,
    catalog_client: httpx.AsyncClient,
    proxy_client: httpx.AsyncClient,
    sse_limiter: SSEStreamLimiter,
    metrics: GatewayMetrics,
) -> APIRouter:
    """Create /gw/mcp/catalog/{server_id} and /gw/mcp/proxy Streamable HTTP routes."""
    router = APIRouter(prefix="/gw/mcp", tags=["mcp"])

    async def _forward_mcp(
        *,
        request: Request,
        target_url: str,
        client: httpx.AsyncClient,
        upstream_label: str,
    ) -> Response | StreamingResponse:
        method = request.method.upper()
        body = (
            await read_body_limited(request, config.max_request_bytes)
            if method == "POST"
            else b""
        )

        mcp_auth = request.headers.get("x-mcp-authorization")
        outbound_headers: dict[str, str] = {
            "Accept": request.headers.get("accept", "application/json, text/event-stream"),
        }
        if mcp_auth and mcp_auth.strip():
            raw_auth = mcp_auth.strip()
            outbound_headers["Authorization"] = (
                raw_auth if " " in raw_auth else f"Bearer {raw_auth}"
            )
        if method == "POST":
            outbound_headers["Content-Type"] = request.headers.get(
                "content-type", "application/json"
            )
        for passthrough_header in (
            "Mcp-Session-Id",
            "MCP-Protocol-Version",
            "Last-Event-ID",
        ):
            val = request.headers.get(passthrough_header)
            if val:
                outbound_headers[passthrough_header] = val

        upstream_req = client.build_request(
            method,
            target_url,
            headers=outbound_headers,
            content=body if method == "POST" else None,
        )

        secrets = (mcp_auth,) if mcp_auth else ()
        try:
            upstream_resp = await client.send(upstream_req, stream=True)
        except SSRFBlockedError:
            raise
        except httpx.TimeoutException as exc:
            metrics.record_upstream_error(upstream_label, "timeout")
            raise UpstreamError("MCP upstream request timed out.", status_code=504) from exc
        except httpx.HTTPError as exc:
            metrics.record_upstream_error(upstream_label, "connect")
            raise UpstreamError(
                sanitize_error_detail(
                    f"MCP upstream connection failed: {type(exc).__name__}",
                    secrets=secrets,
                ),
                status_code=502,
            ) from exc

        # Defense-in-depth redirect rejection on both catalog and custom MCP calls.
        if upstream_resp.status_code in _REDIRECT_STATUS_CODES or (
            300 <= upstream_resp.status_code < 400
            and "location" in upstream_resp.headers
        ):
            await upstream_resp.aclose()
            metrics.record_ssrf_block("redirect_blocked")
            raise SSRFBlockedError(
                f"HTTP redirect ({upstream_resp.status_code}) is forbidden for MCP requests.",
                reason="redirect_blocked",
            )

        cl_raw = upstream_resp.headers.get("content-length")
        if cl_raw is not None:
            try:
                if int(cl_raw) > config.max_response_bytes:
                    await upstream_resp.aclose()
                    metrics.record_upstream_error(upstream_label, "too_large")
                    raise PayloadTooLargeError(
                        f"MCP response Content-Length exceeds {config.max_response_bytes} bytes.",
                        max_bytes=config.max_response_bytes,
                    )
            except ValueError:
                pass

        out_headers: dict[str, str] = {"Cache-Control": "no-store"}
        for resp_header in ("Mcp-Session-Id", "MCP-Protocol-Version"):
            val = upstream_resp.headers.get(resp_header)
            if val:
                out_headers[resp_header] = val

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
                    stream_type="mcp",
                )
            except Exception:
                await upstream_resp.aclose()
                raise

            out_headers["X-Accel-Buffering"] = "no"
            max_resp_bytes = config.max_response_bytes

            async def _stream_mcp_sse() -> AsyncIterator[bytes]:
                total = 0
                try:
                    async for chunk in upstream_resp.aiter_bytes():
                        total += len(chunk)
                        if total > max_resp_bytes:
                            metrics.record_upstream_error(upstream_label, "too_large")
                            logger.warning(
                                "mcp_sse_response_cap_exceeded",
                                upstream=upstream_label,
                                max_bytes=max_resp_bytes,
                            )
                            break
                        yield chunk
                except SSRFBlockedError as exc:
                    metrics.record_upstream_error(upstream_label, "too_large")
                    logger.warning(
                        "mcp_sse_stream_ssrf_aborted",
                        upstream=upstream_label,
                        reason=exc.reason,
                    )
                except httpx.TimeoutException:
                    metrics.record_upstream_error(upstream_label, "timeout")
                    logger.warning("mcp_sse_stream_timeout", upstream=upstream_label)
                except httpx.HTTPError as exc:
                    metrics.record_upstream_error(upstream_label, "connect")
                    logger.warning(
                        "mcp_sse_stream_error",
                        upstream=upstream_label,
                        error_type=type(exc).__name__,
                    )
                finally:
                    try:
                        await upstream_resp.aclose()
                    finally:
                        lease.release()

            return StreamingResponse(
                _stream_mcp_sse(),
                status_code=upstream_resp.status_code,
                media_type=content_type,
                headers=out_headers,
            )

        try:
            resp_body = await _read_bounded_response(
                upstream_resp,
                max_bytes=config.max_response_bytes,
                upstream_label=upstream_label,
                metrics=metrics,
            )
        finally:
            await upstream_resp.aclose()

        if upstream_resp.status_code >= 500:
            metrics.record_upstream_error(upstream_label, "http_5xx")
            resp_body = _sanitize_body(resp_body, mcp_auth)
        elif upstream_resp.status_code >= 400:
            metrics.record_upstream_error(upstream_label, "http_4xx")
            resp_body = _sanitize_body(resp_body, mcp_auth)

        return Response(
            content=resp_body,
            status_code=upstream_resp.status_code,
            media_type=content_type if upstream_resp.status_code != 204 else None,
            headers=out_headers,
        )

    @router.api_route(
        "/catalog/{server_id}",
        methods=["POST", "GET", "DELETE"],
        response_model=None,
    )
    async def catalog_mcp(server_id: str, request: Request) -> Response | StreamingResponse:
        server = catalog.get_mcp_server(server_id)
        if server is None:
            raise GatewayError(
                f"Unknown catalog MCP server '{server_id}'.",
                status_code=404,
                code="MCP_SERVER_NOT_FOUND",
            )
        return await _forward_mcp(
            request=request,
            target_url=server.url,
            client=catalog_client,
            upstream_label="mcp_catalog",
        )

    @router.api_route(
        "/proxy",
        methods=["POST", "GET", "DELETE"],
        response_model=None,
    )
    async def custom_mcp_proxy(request: Request) -> Response | StreamingResponse:
        if not config.allow_custom_urls:
            raise GatewayError(
                "Custom MCP server proxying is disabled (mcp.allow_custom_urls=false).",
                status_code=403,
                code="CUSTOM_MCP_DISABLED",
            )
        target_url = (request.headers.get("x-mcp-target-url") or "").strip()
        if not target_url:
            raise BadRequestError(
                "Missing required X-MCP-Target-Url header.",
                code="MISSING_TARGET_URL",
            )
        # Validate URL policy eagerly before constructing any outbound request.
        validate_mcp_url(target_url, config, metrics=metrics)
        return await _forward_mcp(
            request=request,
            target_url=target_url,
            client=proxy_client,
            upstream_label="mcp_proxy",
        )

    return router
