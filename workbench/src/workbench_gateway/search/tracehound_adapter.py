"""Tracehound HTTP search backend adapter (decoupled — zero src/tracehound imports).

Calls the admin-configured search.base_url (explicitly permitting plain http://
and VPN IP literals) and maps Tracehound's REST API onto the normalized
/gw/search/* Workbench contract.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any, Literal
from urllib.parse import quote

import httpx
import structlog

from workbench_gateway.config import SearchConfig
from workbench_gateway.errors import (
    GatewayError,
    SearchUnsupportedError,
    UpstreamError,
)
from workbench_gateway.metrics import GatewayMetrics
from workbench_gateway.search.base import (
    AnswerStreamHandle,
    DocumentChunk,
    DocumentContextResponse,
    SearchAnswerCitation,
    SearchAnswerRequest,
    SearchAnswerResponse,
    SearchCapabilitiesResponse,
    SearchFeedbackRequest,
    SearchFeedbackResponse,
    SearchHit,
    SearchQueryRequest,
    SearchQueryResponse,
    SearchSnippet,
    SearchSourceInfo,
    validate_safe_doc_id,
)
from workbench_gateway.security import build_ssl_context, sanitize_error_detail

logger = structlog.get_logger(__name__)

_EXCERPT_MAX_CHARS = 600


def _format_bearer(raw_token: str) -> str:
    cleaned = raw_token.strip()
    if " " in cleaned:
        return cleaned
    return f"Bearer {cleaned}"


def _coerce_chunk_type(raw: Any) -> Literal["prose", "log"]:
    return "log" if str(raw).lower() == "log" else "prose"


def _normalize_citation(raw: dict[str, Any], *, provider: str) -> SearchAnswerCitation:
    return SearchAnswerCitation(
        index=int(raw.get("index", 0)),
        provider=provider,
        external_doc_id=str(raw.get("external_doc_id") or raw.get("parent_doc_id") or ""),
        title=str(raw.get("title") or ""),
        canonical_url=str(raw.get("canonical_url") or raw.get("url") or ""),
        source_type=str(raw.get("source_type") or ""),
        chunk_index=int(raw.get("chunk_index", 0)),
    )


def _normalize_source_info(raw: dict[str, Any]) -> SearchSourceInfo:
    name = str(raw.get("name") or raw.get("source_name") or "")
    source_type = str(raw.get("source_type") or name)
    status_val = str(raw.get("status") or raw.get("last_run_status") or "unknown")
    doc_count_raw = raw.get("document_count")
    if doc_count_raw is None:
        doc_count_raw = raw.get("doc_count")
    doc_count = int(doc_count_raw) if doc_count_raw is not None else None
    last_synced = raw.get("last_synced_at") or raw.get("last_success_at")
    return SearchSourceInfo(
        name=name,
        source_type=source_type,
        status=status_val,
        document_count=doc_count,
        last_synced_at=str(last_synced) if last_synced is not None else None,
    )


class TracehoundSearchAdapter:
    """Adapter translating normalized /gw/search/* calls to a separate Tracehound HTTP service."""

    def __init__(
        self,
        config: SearchConfig,
        *,
        ca_bundle_path: str = "",
        metrics: GatewayMetrics | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._config = config
        self._metrics = metrics
        self._owns_client = client is None
        if client is not None:
            self._client = client
        else:
            timeout = httpx.Timeout(
                connect=min(10.0, config.timeout_seconds),
                read=config.timeout_seconds,
                write=min(15.0, config.timeout_seconds),
                pool=10.0,
            )
            self._client = httpx.AsyncClient(
                base_url=config.base_url,
                timeout=timeout,
                limits=httpx.Limits(max_connections=100, max_keepalive_connections=25),
                verify=build_ssl_context(ca_bundle_path),
                follow_redirects=False,
                trust_env=False,
            )

    @property
    def provider_name(self) -> str:
        return "tracehound"

    def _secrets(self, user_authorization: str | None) -> list[str]:
        items: list[str] = []
        if self._config.auth.api_key:
            items.append(self._config.auth.api_key)
        if user_authorization:
            items.append(user_authorization)
        return items

    def _build_auth_headers(
        self,
        user_authorization: str | None,
        *,
        allow_missing_user_token: bool = False,
    ) -> dict[str, str]:
        mode = self._config.auth.mode
        if mode == "none":
            return {}
        if mode == "static_api_key":
            key = self._config.auth.api_key.strip()
            if not key:
                raise UpstreamError(
                    "Search backend static_api_key mode configured without api_key.",
                    status_code=500,
                )
            return {"Authorization": _format_bearer(key)}
        if mode == "user_bearer_passthrough":
            if not user_authorization or not user_authorization.strip():
                if allow_missing_user_token:
                    return {}
                raise GatewayError(
                    "Search backend requires X-Search-Authorization credentials.",
                    status_code=401,
                    code="SEARCH_AUTH_REQUIRED",
                )
            return {"Authorization": _format_bearer(user_authorization)}
        return {}

    def _handle_upstream_http_error(
        self,
        resp: httpx.Response,
        *,
        secrets: list[str],
        not_found_detail: str = "Resource not found in search backend.",
    ) -> GatewayError:
        status_code = resp.status_code
        if status_code == 404:
            return GatewayError(not_found_detail, status_code=404, code="NOT_FOUND")
        if status_code in (401, 403):
            if self._metrics is not None:
                self._metrics.record_upstream_error("search", "http_4xx")
            return GatewayError(
                "Search backend rejected credentials.",
                status_code=status_code,
                code="SEARCH_AUTH_REJECTED",
            )
        if 400 <= status_code < 500:
            if self._metrics is not None:
                self._metrics.record_upstream_error("search", "http_4xx")
            detail = sanitize_error_detail(
                f"Search backend rejected request (HTTP {status_code}).",
                secrets=secrets,
            )
            return GatewayError(detail, status_code=status_code, code="SEARCH_BAD_REQUEST")

        if self._metrics is not None:
            self._metrics.record_upstream_error("search", "http_5xx")
        return UpstreamError(
            f"Search backend returned HTTP {status_code}.",
            status_code=502,
        )

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        user_authorization: str | None = None,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        request_timeout: float | None = None,
        allow_missing_user_token: bool = False,
        translate_503_to_501: bool = False,
        not_found_detail: str = "Resource not found in search backend.",
    ) -> dict[str, Any]:
        headers = self._build_auth_headers(
            user_authorization,
            allow_missing_user_token=allow_missing_user_token,
        )
        secrets = self._secrets(user_authorization)
        try:
            resp = await self._client.request(
                method,
                path,
                headers=headers,
                json=json_body,
                params=params,
                timeout=request_timeout,
            )
        except httpx.TimeoutException as exc:
            if self._metrics is not None:
                self._metrics.record_upstream_error("search", "timeout")
            raise UpstreamError(
                sanitize_error_detail("Search backend request timed out.", secrets=secrets),
                status_code=504,
            ) from exc
        except httpx.HTTPError as exc:
            if self._metrics is not None:
                self._metrics.record_upstream_error("search", "connect")
            raise UpstreamError(
                sanitize_error_detail(
                    f"Search backend connection failed: {type(exc).__name__}",
                    secrets=secrets,
                ),
                status_code=502,
            ) from exc

        if translate_503_to_501 and resp.status_code == 503:
            raise SearchUnsupportedError(
                "Grounded answer synthesis is disabled on the configured search backend."
            )
        if resp.status_code >= 400:
            raise self._handle_upstream_http_error(
                resp,
                secrets=secrets,
                not_found_detail=not_found_detail,
            )

        try:
            payload = resp.json()
        except ValueError as exc:
            if self._metrics is not None:
                self._metrics.record_upstream_error("search", "protocol")
            raise UpstreamError("Search backend returned invalid JSON.", status_code=502) from exc

        if not isinstance(payload, dict):
            raise UpstreamError("Unexpected payload shape from search backend.", status_code=502)
        return payload

    async def capabilities(
        self,
        *,
        user_authorization: str | None = None,
    ) -> SearchCapabilitiesResponse:
        requires_user_token = self._config.auth.mode == "user_bearer_passthrough"
        if requires_user_token and (not user_authorization or not user_authorization.strip()):
            # Let the UI discover requires_user_token=True before the user enters a token.
            return SearchCapabilitiesResponse(
                enabled=True,
                provider=self.provider_name,
                display_name=self._config.display_name,
                requires_user_token=True,
                supports_answer=True,
                supports_feedback=True,
                sources=[],
            )

        try:
            data = await self._request_json(
                "GET",
                "/v1/sources",
                user_authorization=user_authorization,
            )
        except GatewayError as exc:
            if requires_user_token and exc.status_code in (401, 403):
                return SearchCapabilitiesResponse(
                    enabled=True,
                    provider=self.provider_name,
                    display_name=self._config.display_name,
                    requires_user_token=True,
                    supports_answer=True,
                    supports_feedback=True,
                    sources=[],
                )
            raise

        raw_sources = data.get("sources")
        sources = (
            [_normalize_source_info(item) for item in raw_sources if isinstance(item, dict)]
            if isinstance(raw_sources, list)
            else []
        )
        return SearchCapabilitiesResponse(
            enabled=True,
            provider=self.provider_name,
            display_name=self._config.display_name,
            requires_user_token=requires_user_token,
            supports_answer=bool(data.get("llm_enabled", False)),
            supports_feedback=True,
            sources=sources,
        )

    async def search(
        self,
        req: SearchQueryRequest,
        *,
        user_authorization: str | None = None,
    ) -> SearchQueryResponse:
        body: dict[str, Any] = {
            "query": req.query,
            "filters": req.filters,
            "limit": req.limit,
            "group_by_doc": req.group_by_doc,
            "group_size": req.group_size,
        }
        if req.source_types is not None:
            body["source_types"] = req.source_types
        if req.date_from is not None:
            body["date_from"] = req.date_from
        if req.date_to is not None:
            body["date_to"] = req.date_to

        data = await self._request_json(
            "POST",
            "/v1/search",
            user_authorization=user_authorization,
            json_body=body,
        )

        hits: list[SearchHit] = []
        for raw_hit in data.get("results", []):
            if not isinstance(raw_hit, dict):
                continue
            snippets: list[SearchSnippet] = []
            for raw_snip in raw_hit.get("snippets", []):
                if not isinstance(raw_snip, dict):
                    continue
                snippets.append(
                    SearchSnippet(
                        chunk_index=int(raw_snip.get("chunk_index", 0)),
                        total_chunks=int(raw_snip.get("total_chunks", 1)),
                        chunk_type=_coerce_chunk_type(raw_snip.get("chunk_type", "prose")),
                        text=str(raw_snip.get("text", "")),
                        score=float(raw_snip.get("score", 0.0)),
                    )
                )
            excerpt = snippets[0].text[:_EXCERPT_MAX_CHARS] if snippets else ""
            updated_raw = raw_hit.get("updated_at")
            hits.append(
                SearchHit(
                    provider=self.provider_name,
                    external_doc_id=str(raw_hit.get("parent_doc_id", "")),
                    source_type=str(raw_hit.get("source_type", "")),
                    external_id=str(raw_hit.get("external_id", "")),
                    title=str(raw_hit.get("title", "")),
                    canonical_url=str(raw_hit.get("url", "")),
                    updated_at=str(updated_raw) if updated_raw is not None else None,
                    score=float(raw_hit.get("score", 0.0)),
                    excerpt_snapshot=excerpt,
                    metadata=dict(raw_hit.get("metadata") or {}),
                    snippets=snippets,
                )
            )

        return SearchQueryResponse(
            provider=self.provider_name,
            query=str(data.get("query", req.query)),
            took_ms=float(data.get("took_ms", 0.0)),
            total_returned=int(data.get("total_returned", len(hits))),
            results=hits,
        )

    async def get_document_context(
        self,
        external_doc_id: str,
        *,
        chunk_index: int | None = None,
        window: int = 2,
        user_authorization: str | None = None,
    ) -> DocumentContextResponse:
        safe_id = validate_safe_doc_id(external_doc_id)
        encoded_segments = "/".join(
            quote(seg, safe=":@-._~") for seg in safe_id.split("/")
        )
        params: dict[str, Any] = {"window": window}
        if chunk_index is not None:
            params["chunk_index"] = chunk_index

        data = await self._request_json(
            "GET",
            f"/v1/documents/{encoded_segments}",
            user_authorization=user_authorization,
            params=params,
            not_found_detail="Document not found.",
        )

        raw_chunks = data.get("chunks", [])
        chunks: list[DocumentChunk] = []
        doc_title: str | None = None
        doc_url: str | None = None
        doc_source_type: str | None = None

        if isinstance(raw_chunks, list):
            for raw_chunk in raw_chunks:
                if not isinstance(raw_chunk, dict):
                    continue
                c_title = raw_chunk.get("title")
                c_url = raw_chunk.get("url")
                c_source = raw_chunk.get("source_type")
                if doc_title is None and c_title is not None:
                    doc_title = str(c_title)
                if doc_url is None and c_url is not None:
                    doc_url = str(c_url)
                if doc_source_type is None and c_source is not None:
                    doc_source_type = str(c_source)
                chunks.append(
                    DocumentChunk(
                        chunk_index=int(raw_chunk.get("chunk_index", 0)),
                        total_chunks=int(raw_chunk.get("total_chunks", 1)),
                        chunk_type=_coerce_chunk_type(raw_chunk.get("chunk_type", "prose")),
                        text=str(raw_chunk.get("text", "")),
                        title=str(c_title) if c_title is not None else None,
                        url=str(c_url) if c_url is not None else None,
                        source_type=str(c_source) if c_source is not None else None,
                        metadata=(
                            dict(raw_chunk["metadata"])
                            if isinstance(raw_chunk.get("metadata"), dict)
                            else None
                        ),
                    )
                )

        return DocumentContextResponse(
            provider=self.provider_name,
            external_doc_id=str(data.get("parent_doc_id", safe_id)),
            title=doc_title,
            canonical_url=doc_url,
            source_type=doc_source_type,
            chunks=chunks,
        )

    def _build_answer_body(self, req: SearchAnswerRequest) -> dict[str, Any]:
        body: dict[str, Any] = {
            "query": req.query,
            "filters": req.filters,
            "limit": req.limit,
            "stream": req.stream,
        }
        if req.source_types is not None:
            body["source_types"] = req.source_types
        if req.date_from is not None:
            body["date_from"] = req.date_from
        if req.date_to is not None:
            body["date_to"] = req.date_to
        return body

    async def answer(
        self,
        req: SearchAnswerRequest,
        *,
        user_authorization: str | None = None,
    ) -> SearchAnswerResponse:
        non_stream_req = req.model_copy(update={"stream": False})
        data = await self._request_json(
            "POST",
            "/v1/answer",
            user_authorization=user_authorization,
            json_body=self._build_answer_body(non_stream_req),
            request_timeout=self._config.answer_timeout_seconds,
            translate_503_to_501=True,
        )
        raw_citations = data.get("citations", [])
        citations = (
            [
                _normalize_citation(c, provider=self.provider_name)
                for c in raw_citations
                if isinstance(c, dict)
            ]
            if isinstance(raw_citations, list)
            else []
        )
        took_ms_raw = data.get("took_ms")
        return SearchAnswerResponse(
            provider=self.provider_name,
            query=str(data.get("query", req.query)),
            answer=str(data.get("answer", "")),
            citations=citations,
            model=str(data["model"]) if data.get("model") is not None else None,
            took_ms=float(took_ms_raw) if took_ms_raw is not None else None,
        )

    async def start_answer_stream(
        self,
        req: SearchAnswerRequest,
        *,
        user_authorization: str | None = None,
    ) -> AnswerStreamHandle:
        stream_req = req.model_copy(update={"stream": True})
        headers = self._build_auth_headers(user_authorization)
        headers["Accept"] = "text/event-stream"
        secrets = self._secrets(user_authorization)

        upstream_req = self._client.build_request(
            "POST",
            "/v1/answer",
            headers=headers,
            json=self._build_answer_body(stream_req),
            timeout=httpx.Timeout(
                connect=min(10.0, self._config.timeout_seconds),
                read=self._config.answer_timeout_seconds,
                write=15.0,
                pool=10.0,
            ),
        )
        try:
            resp = await self._client.send(upstream_req, stream=True)
        except httpx.TimeoutException as exc:
            if self._metrics is not None:
                self._metrics.record_upstream_error("search", "timeout")
            raise UpstreamError("Search answer stream timed out.", status_code=504) from exc
        except httpx.HTTPError as exc:
            if self._metrics is not None:
                self._metrics.record_upstream_error("search", "connect")
            raise UpstreamError(
                sanitize_error_detail(
                    f"Search backend connection failed: {type(exc).__name__}",
                    secrets=secrets,
                ),
                status_code=502,
            ) from exc

        if resp.status_code == 503:
            await resp.aclose()
            raise SearchUnsupportedError(
                "Grounded answer synthesis is disabled on the configured search backend."
            )
        if resp.status_code >= 400:
            await resp.aread()
            await resp.aclose()
            raise self._handle_upstream_http_error(resp, secrets=secrets)

        provider = self.provider_name

        async def _normalized_sse() -> AsyncIterator[str]:
            async for line in resp.aiter_lines():
                if not line:
                    continue
                if line.startswith("data:"):
                    raw_data = line[5:].strip()
                    if not raw_data:
                        continue
                    try:
                        event = json.loads(raw_data)
                    except ValueError:
                        yield f"data: {raw_data}\n\n"
                        continue
                    if isinstance(event, dict) and event.get("type") == "citations":
                        raw_cits = event.get("citations", [])
                        norm_cits = (
                            [
                                _normalize_citation(c, provider=provider).model_dump(mode="json")
                                for c in raw_cits
                                if isinstance(c, dict)
                            ]
                            if isinstance(raw_cits, list)
                            else []
                        )
                        normalized_event = {
                            **event,
                            "provider": provider,
                            "citations": norm_cits,
                        }
                        yield f"data: {json.dumps(normalized_event)}\n\n"
                    else:
                        yield f"data: {json.dumps(event)}\n\n"
                else:
                    yield f"{line}\n"

        return AnswerStreamHandle(iterator=_normalized_sse(), aclose=resp.aclose)

    async def submit_feedback(
        self,
        req: SearchFeedbackRequest,
        *,
        user_authorization: str | None = None,
    ) -> SearchFeedbackResponse:
        body: dict[str, Any] = {
            "query": req.query,
            "signal": req.signal,
            "parent_doc_id": req.external_doc_id,
            "comment": req.comment,
        }
        data = await self._request_json(
            "POST",
            "/v1/feedback",
            user_authorization=user_authorization,
            json_body=body,
        )
        status_val: Literal["recorded", "ignored"] = (
            "ignored" if data.get("status") == "ignored" else "recorded"
        )
        return SearchFeedbackResponse(status=status_val)

    async def check_reachable(self) -> bool | None:
        try:
            resp = await self._client.get("/health/live", timeout=2.0)
            return 200 <= resp.status_code < 300
        except httpx.HTTPError:
            return False

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
