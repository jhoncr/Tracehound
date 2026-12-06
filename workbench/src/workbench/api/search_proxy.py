from __future__ import annotations

import ssl
from collections.abc import AsyncIterator
from typing import Annotated, Any
from urllib.parse import quote

import httpx
import structlog
from fastapi import APIRouter, Body, Depends, Query, Request, Response, status
from fastapi.responses import StreamingResponse

from workbench.auth.dependencies import (
    get_auth_provider,
    get_current_session,
    get_current_user,
    get_request_id,
    get_settings,
    require_csrf,
)
from workbench.auth.okta_bff import AuthProvider
from workbench.core.config import WorkbenchSettings
from workbench.core.errors import AuthError, UpstreamError, ValidationError
from workbench.core.models import AuthenticatedUser, SessionRecord

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/v1", tags=["search-proxy"])


def encode_document_path(parent_doc_id: str) -> str:
    """Encode parent_doc_id per path segment matching Tracehound web/src/api.ts:141-146."""
    if not parent_doc_id or "\x00" in parent_doc_id:
        raise ValidationError("Invalid parent_doc_id.", code="INVALID_DOCUMENT_ID")
    segments = parent_doc_id.split("/")
    if any(seg in (".", "..") for seg in segments):
        raise ValidationError("Invalid parent_doc_id path segment.", code="INVALID_DOCUMENT_ID")
    return "/".join(quote(segment, safe="") for segment in segments)


def _get_tracehound_client(request: Request, settings: WorkbenchSettings) -> httpx.AsyncClient:
    existing: httpx.AsyncClient | None = getattr(request.app.state, "tracehound_http_client", None)
    if existing is not None:
        return existing

    verify: ssl.SSLContext | bool = True
    ca_path = settings.tracehound.ca_bundle_path.strip()
    if ca_path:
        verify = ssl.create_default_context(cafile=ca_path)

    client = httpx.AsyncClient(
        base_url=settings.tracehound.base_url.rstrip("/"),
        timeout=settings.tracehound.timeout_seconds,
        verify=verify,
        follow_redirects=False,
    )
    request.app.state.tracehound_http_client = client
    request.app.state._owns_tracehound_http_client = True
    return client


async def _build_upstream_headers(
    request: Request,
    settings: WorkbenchSettings,
    auth_provider: AuthProvider,
    session: SessionRecord | None,
) -> dict[str, str]:
    headers: dict[str, str] = {"Accept": "application/json"}
    req_id = get_request_id(request)
    if req_id:
        headers["X-Request-ID"] = req_id

    auth_mode = settings.tracehound.auth_mode
    if auth_mode == "okta_passthrough":
        if session is None:
            raise AuthError(
                "An active Okta BFF session is required for Tracehound JWT forwarding.",
                code="OKTA_SESSION_REQUIRED",
            )
        access_token = await auth_provider.get_valid_access_token(session)
        headers["Authorization"] = f"Bearer {access_token}"
    elif auth_mode == "api_key":
        if settings.tracehound.api_key:
            headers["Authorization"] = f"Bearer {settings.tracehound.api_key}"
    return headers


def _passthrough_response(upstream: httpx.Response) -> Response:
    media_type = upstream.headers.get("content-type", "application/json")
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        media_type=media_type,
    )


async def _forward_request(
    request: Request,
    settings: WorkbenchSettings,
    auth_provider: AuthProvider,
    session: SessionRecord | None,
    *,
    method: str,
    path: str,
    json_body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> Response:
    client = _get_tracehound_client(request, settings)
    headers = await _build_upstream_headers(request, settings, auth_provider, session)
    try:
        upstream = await client.request(
            method=method,
            url=path,
            json=json_body,
            params=params,
            headers=headers,
        )
    except httpx.HTTPError as exc:
        logger.error("tracehound_proxy_error", path=path, error=str(exc))
        raise UpstreamError(
            "Unable to reach upstream Tracehound service.",
            code="TRACEHOUND_UNAVAILABLE",
        ) from exc
    return _passthrough_response(upstream)


@router.post("/search", dependencies=[Depends(require_csrf)])
async def proxy_search(
    request: Request,
    payload: Annotated[dict[str, Any], Body(...)],
    _user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    session: Annotated[SessionRecord | None, Depends(get_current_session)],
    settings: Annotated[WorkbenchSettings, Depends(get_settings)],
    auth_provider: Annotated[AuthProvider, Depends(get_auth_provider)],
) -> Response:
    """Proxy POST /v1/search to Tracehound (§3.1)."""
    return await _forward_request(
        request,
        settings,
        auth_provider,
        session,
        method="POST",
        path="/v1/search",
        json_body=payload,
    )


@router.get("/documents/{parent_doc_id:path}")
async def proxy_get_document(
    parent_doc_id: str,
    request: Request,
    _user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    session: Annotated[SessionRecord | None, Depends(get_current_session)],
    settings: Annotated[WorkbenchSettings, Depends(get_settings)],
    auth_provider: Annotated[AuthProvider, Depends(get_auth_provider)],
    chunk_index: Annotated[int | None, Query(ge=0)] = None,
    window: Annotated[int, Query(ge=0, le=20)] = 2,
) -> Response:
    """Proxy GET /v1/documents/{parent_doc_id:path} preserving per-segment encoding (§3.1)."""
    encoded = encode_document_path(parent_doc_id)
    params: dict[str, Any] = {"window": window}
    if chunk_index is not None:
        params["chunk_index"] = chunk_index
    return await _forward_request(
        request,
        settings,
        auth_provider,
        session,
        method="GET",
        path=f"/v1/documents/{encoded}",
        params=params,
    )


@router.get("/sources")
async def proxy_sources(
    request: Request,
    _user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    session: Annotated[SessionRecord | None, Depends(get_current_session)],
    settings: Annotated[WorkbenchSettings, Depends(get_settings)],
    auth_provider: Annotated[AuthProvider, Depends(get_auth_provider)],
) -> Response:
    """Proxy GET /v1/sources to Tracehound (§3.1)."""
    return await _forward_request(
        request,
        settings,
        auth_provider,
        session,
        method="GET",
        path="/v1/sources",
    )


@router.post(
    "/feedback",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_csrf)],
)
async def proxy_feedback(
    request: Request,
    payload: Annotated[dict[str, Any], Body(...)],
    _user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    session: Annotated[SessionRecord | None, Depends(get_current_session)],
    settings: Annotated[WorkbenchSettings, Depends(get_settings)],
    auth_provider: Annotated[AuthProvider, Depends(get_auth_provider)],
) -> Response:
    """Proxy POST /v1/feedback to Tracehound (§3.1)."""
    return await _forward_request(
        request,
        settings,
        auth_provider,
        session,
        method="POST",
        path="/v1/feedback",
        json_body=payload,
    )


@router.post("/answer", dependencies=[Depends(require_csrf)])
async def proxy_answer(
    request: Request,
    payload: Annotated[dict[str, Any], Body(...)],
    _user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    session: Annotated[SessionRecord | None, Depends(get_current_session)],
    settings: Annotated[WorkbenchSettings, Depends(get_settings)],
    auth_provider: Annotated[AuthProvider, Depends(get_auth_provider)],
) -> Response:
    """Proxy POST /v1/answer with SSE streaming passthrough and graceful 503 passthrough (§3.1)."""
    want_stream = bool(payload.get("stream", False))
    if not want_stream:
        return await _forward_request(
            request,
            settings,
            auth_provider,
            session,
            method="POST",
            path="/v1/answer",
            json_body=payload,
        )

    client = _get_tracehound_client(request, settings)
    headers = await _build_upstream_headers(request, settings, auth_provider, session)
    headers["Accept"] = "text/event-stream"

    try:
        upstream_req = client.build_request(
            "POST",
            "/v1/answer",
            json=payload,
            headers=headers,
        )
        upstream_resp = await client.send(upstream_req, stream=True)
    except httpx.HTTPError as exc:
        logger.error("tracehound_answer_stream_error", error=str(exc))
        raise UpstreamError(
            "Unable to reach upstream Tracehound answer endpoint.",
            code="TRACEHOUND_UNAVAILABLE",
        ) from exc

    # Gracefully pass through 503 (LLM disabled) or other upstream error statuses.
    if upstream_resp.status_code >= 400:
        try:
            body = await upstream_resp.aread()
        finally:
            await upstream_resp.aclose()
        return Response(
            content=body,
            status_code=upstream_resp.status_code,
            media_type=upstream_resp.headers.get("content-type", "application/json"),
        )

    async def _stream_chunks() -> AsyncIterator[bytes]:
        try:
            async for chunk in upstream_resp.aiter_bytes():
                if chunk:
                    yield chunk
        finally:
            await upstream_resp.aclose()

    return StreamingResponse(
        _stream_chunks(),
        status_code=upstream_resp.status_code,
        media_type=upstream_resp.headers.get("content-type", "text/event-stream"),
        headers={
            "Cache-Control": "no-cache, no-store",
            "X-Accel-Buffering": "no",
        },
    )
