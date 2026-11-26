from __future__ import annotations

import asyncio
import dataclasses
import inspect
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import structlog
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from tracehound.core.auth import CURRENT_PRINCIPAL_CTX, AuthVerifier, PrincipalContext
from tracehound.core.config import Settings, load_settings, validate_production_readiness
from tracehound.core.models import AnswerRequest, AnswerResponse, SearchRequest, SearchResponse
from tracehound.core.observability import (
    ANSWER_REQUESTS,
    REQUEST_ID_CTX,
    SEARCH_LATENCY,
    SEARCH_REQUESTS,
    configure_logging,
)
from tracehound.indexing.pipeline import ensure_collection_ready
from tracehound.mcp.server import create_mcp_server
from tracehound.providers.factory import (
    build_embedding_provider,
    build_llm_provider,
    build_reranker_provider,
    build_sparse_provider,
)
from tracehound.search.rag import RAGService
from tracehound.search.service import SearchService
from tracehound.storage.postgres import PostgresStateStore
from tracehound.storage.qdrant_store import QdrantStore

logger = structlog.get_logger(__name__)

_DEFAULT_DEV_CORS_ORIGINS = ["http://localhost:5173", "http://localhost:8080"]


class FeedbackRequest(BaseModel):
    query: str
    signal: str
    parent_doc_id: str | None = None
    comment: str | None = None


class SyncTriggerRequest(BaseModel):
    full_backfill: bool = False


class DLQRetryRequest(BaseModel):
    source: str | None = None
    parent_doc_ids: list[str] | None = None


@dataclass
class _ReadinessState:
    collection_ready: bool = False
    collection_name: str = ""
    startup_error: str = ""


@dataclass
class _AppComponents:
    cfg: Settings
    state_store: PostgresStateStore
    qdrant: QdrantStore
    embedder: Any
    sparse: Any
    llm: Any
    reranker: Any
    search_service: SearchService
    rag_service: RAGService
    auth: AuthVerifier
    mcp_server: Any
    readiness: _ReadinessState


def _get_header(headers: list[tuple[bytes, bytes]], name: str) -> str | None:
    target = name.lower().encode("latin-1")
    for k, v in headers:
        if k.lower() == target:
            return v.decode("latin-1")
    return None


def _sanitize_request_id(raw: str | None) -> str:
    if not raw:
        return uuid.uuid4().hex
    cleaned = raw.replace("\r", "").replace("\n", "").strip()
    if not cleaned:
        return uuid.uuid4().hex
    return cleaned[:128]


class _RequestContextAndSecurityMiddleware:
    """Pure ASGI middleware injecting X-Request-ID, ContextVar, and security headers."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        # Normalize bare /mcp to /mcp/ so mounted MCP auth middleware runs directly
        # without Starlette's 307 trailing-slash redirect bypassing auth or dropping headers.
        if scope.get("path") == "/mcp":
            scope = dict(scope)
            scope["path"] = "/mcp/"

        headers = list(scope.get("headers", []))
        request_id = _sanitize_request_id(_get_header(headers, "x-request-id"))
        path = str(scope.get("path", ""))
        scope.setdefault("state", {})["request_id"] = request_id
        token = REQUEST_ID_CTX.set(request_id)

        async def send_with_security_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                raw_headers = list(message.get("headers", []))
                existing_keys = {k.lower() for k, _ in raw_headers}

                def _set_header(name: bytes, value: bytes, *, overwrite: bool = False) -> None:
                    lower = name.lower()
                    if overwrite and lower in existing_keys:
                        raw_headers[:] = [(k, v) for k, v in raw_headers if k.lower() != lower]
                        existing_keys.discard(lower)
                    if lower not in existing_keys:
                        raw_headers.append((name, value))
                        existing_keys.add(lower)

                _set_header(b"x-request-id", request_id.encode("latin-1"), overwrite=True)
                _set_header(b"x-content-type-options", b"nosniff")
                _set_header(b"x-frame-options", b"DENY")
                _set_header(b"referrer-policy", b"no-referrer")
                if path == "/v1" or path.startswith("/v1/"):
                    _set_header(b"cache-control", b"no-store", overwrite=True)

                message = {**message, "headers": raw_headers}
            await send(message)

        try:
            await self._app(scope, receive, send_with_security_headers)
        finally:
            REQUEST_ID_CTX.reset(token)


class _MCPAuthMiddleware:
    """ASGI auth guard wrapping the mounted Streamable HTTP MCP application."""

    def __init__(self, app: ASGIApp, auth: AuthVerifier) -> None:
        self._app = app
        self._auth = auth

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        authorization = _get_header(list(scope.get("headers", [])), "authorization")
        try:
            caller = self._auth.verify_authorization_header(authorization)
        except HTTPException as exc:
            resp = JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail},
                headers=exc.headers,
            )
            await resp(scope, receive, send)
            return

        token = CURRENT_PRINCIPAL_CTX.set(caller)
        try:
            await self._app(scope, receive, send)
        finally:
            CURRENT_PRINCIPAL_CTX.reset(token)


def _build_state_store(cfg: Settings) -> PostgresStateStore:
    try:
        return PostgresStateStore(
            cfg.storage.postgres_dsn,
            min_size=cfg.storage.postgres_pool_min_size,
            max_size=cfg.storage.postgres_pool_max_size,
            connect_timeout=cfg.storage.postgres_connect_timeout_seconds,
        )
    except TypeError:
        return PostgresStateStore(cfg.storage.postgres_dsn)


async def _close_resource(resource: Any, name: str) -> None:
    if resource is None:
        return
    closer = getattr(resource, "close", None)
    if not callable(closer):
        return
    try:
        result = closer()
        if inspect.isawaitable(result):
            await result
    except Exception as exc:
        logger.warning("resource_close_failed", resource=name, error=str(exc))


def _serialize_model_health(role: str, provider: Any, result: Any) -> dict[str, Any]:
    if isinstance(result, BaseException):
        return {
            "ok": False,
            "provider": role,
            "model": str(getattr(provider, "model_name", "")),
            "endpoint": "",
            "model_found": None,
            "latency_ms": None,
            "detail": str(result),
        }
    if dataclasses.is_dataclass(result) and not isinstance(result, type):
        return dataclasses.asdict(result)
    if isinstance(result, dict):
        return dict(result)
    if hasattr(result, "model_dump"):
        return dict(result.model_dump())
    return {
        "ok": bool(getattr(result, "ok", False)),
        "provider": str(getattr(result, "provider", role)),
        "model": str(getattr(result, "model", getattr(provider, "model_name", ""))),
        "endpoint": str(getattr(result, "endpoint", "")),
        "model_found": getattr(result, "model_found", None),
        "latency_ms": getattr(result, "latency_ms", None),
        "detail": str(getattr(result, "detail", "")),
    }


async def _probe_provider_health(role: str, provider: Any) -> dict[str, Any]:
    checker = getattr(provider, "health_check", None)
    if not callable(checker):
        return {
            "ok": True,
            "provider": role,
            "model": str(getattr(provider, "model_name", "")),
            "endpoint": "",
            "model_found": None,
            "latency_ms": None,
            "detail": "health_check not implemented by provider",
        }
    try:
        raw = checker()
        if inspect.isawaitable(raw):
            raw = await raw
        return _serialize_model_health(role, provider, raw)
    except Exception as exc:
        return _serialize_model_health(role, provider, exc)


def _configure_cors(app: FastAPI, cfg: Settings) -> None:
    origins = [o.strip() for o in cfg.app.cors_origins if o.strip()]
    is_prod = cfg.app.environment.lower() == "production"

    if not origins:
        if is_prod:
            return
        origins = list(_DEFAULT_DEV_CORS_ORIGINS)

    allow_credentials = cfg.app.cors_allow_credentials
    if "*" in origins and allow_credentials:
        logger.warning(
            "cors_wildcard_credentials_disabled",
            detail=(
                "Wildcard '*' origin cannot be combined with allow_credentials=True; "
                "disabling credentials."
            ),
        )
        allow_credentials = False

    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=allow_credentials,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID", "Mcp-Session-Id", "Accept"],
        expose_headers=["X-Request-ID", "Mcp-Session-Id"],
    )


def _init_components(settings: Settings | None = None) -> _AppComponents:
    cfg = settings or load_settings()
    configure_logging(cfg.app.log_level, cfg.app.json_logs)
    for warning in validate_production_readiness(cfg):
        logger.warning("production_readiness_warning", detail=warning)

    state_store = _build_state_store(cfg)
    qdrant = QdrantStore(cfg.storage, cfg.search)
    embedder = build_embedding_provider(cfg.models)
    sparse = build_sparse_provider(cfg.models)
    llm = build_llm_provider(cfg.models)
    reranker = build_reranker_provider(cfg.models)

    search_service = SearchService(cfg, qdrant, embedder, sparse, reranker)
    rag_service = RAGService(search_service, llm)
    auth = AuthVerifier(cfg.auth, state_store=state_store)
    mcp_server = create_mcp_server(cfg, search_service, rag_service, state_store)

    return _AppComponents(
        cfg=cfg,
        state_store=state_store,
        qdrant=qdrant,
        embedder=embedder,
        sparse=sparse,
        llm=llm,
        reranker=reranker,
        search_service=search_service,
        rag_service=rag_service,
        auth=auth,
        mcp_server=mcp_server,
        readiness=_ReadinessState(),
    )


def _create_base_app(components: _AppComponents, *, title: str, description: str) -> FastAPI:
    cfg = components.cfg
    state_store = components.state_store
    qdrant = components.qdrant
    embedder = components.embedder
    llm = components.llm
    reranker = components.reranker
    rag_service = components.rag_service
    auth = components.auth
    mcp_server = components.mcp_server
    readiness = components.readiness

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            readiness.collection_name = ensure_collection_ready(cfg, state_store, qdrant, embedder)
            readiness.collection_ready = True
            readiness.startup_error = ""
        except Exception as exc:
            # Allow startup in degraded state so /health/ready reports exact cause in K8s.
            readiness.collection_ready = False
            readiness.startup_error = str(exc)
            logger.error("collection_readiness_failed", error=str(exc))

        async with mcp_server.session_manager.run():
            try:
                yield
            finally:
                await _close_resource(embedder, "embedder")
                await _close_resource(llm, "llm")
                await _close_resource(reranker, "reranker")
                await _close_resource(qdrant, "qdrant")
                await _close_resource(state_store, "state_store")

    app = FastAPI(
        title=title,
        version="0.1.0",
        description=description,
        lifespan=lifespan,
    )

    _configure_cors(app, cfg)
    app.add_middleware(_RequestContextAndSecurityMiddleware)

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        request_id = (
            REQUEST_ID_CTX.get()
            or str(getattr(request.state, "request_id", ""))
            or _sanitize_request_id(request.headers.get("x-request-id"))
        )
        logger.exception(
            "unhandled_server_error",
            path=request.url.path,
            method=request.method,
            request_id=request_id,
            error_type=type(exc).__name__,
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": "Internal server error", "request_id": request_id},
            headers={
                "X-Request-ID": request_id,
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
                "Referrer-Policy": "no-referrer",
            },
        )

    # Mount authenticated Streamable HTTP MCP endpoint at /mcp
    mcp_http_app = mcp_server.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        host=cfg.app.host,
    )
    app.mount("/mcp", _MCPAuthMiddleware(mcp_http_app, auth))

    @app.get("/health/live")
    async def health_live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    async def health_ready(check_models: bool = Query(default=False)) -> dict[str, Any]:
        pg_ok = state_store.ping()
        qdrant_ok = qdrant.ping()

        if not readiness.collection_ready and pg_ok and qdrant_ok:
            try:
                readiness.collection_name = ensure_collection_ready(
                    cfg, state_store, qdrant, embedder
                )
                readiness.collection_ready = True
                readiness.startup_error = ""
            except Exception as exc:
                readiness.collection_ready = False
                readiness.startup_error = str(exc)

        if not (pg_ok and qdrant_ok and readiness.collection_ready):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "status": "not_ready",
                    "postgres": pg_ok,
                    "qdrant": qdrant_ok,
                    "collection_ready": readiness.collection_ready,
                    "error": readiness.startup_error or "Dependent storage services unavailable.",
                },
            )

        response_payload: dict[str, Any] = {
            "status": "ready",
            "postgres": pg_ok,
            "qdrant": qdrant_ok,
            "collection_ready": readiness.collection_ready,
            "active_collection": readiness.collection_name or cfg.storage.qdrant_alias,
            "embedding_model": embedder.model_name,
            "embedding_fingerprint": embedder.fingerprint(),
            "llm_enabled": rag_service.enabled,
            "reranker_enabled": reranker is not None,
        }

        if check_models:
            embed_health = await _probe_provider_health("embedding", embedder)
            response_payload["embedding_health"] = embed_health
            if not embed_health.get("ok", False):
                embed_error = (
                    embed_health.get("detail") or "Embedding model endpoint unhealthy."
                )
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail={
                        "status": "not_ready",
                        "postgres": pg_ok,
                        "qdrant": qdrant_ok,
                        "collection_ready": readiness.collection_ready,
                        "embedding_health": embed_health,
                        "error": embed_error,
                    },
                )

        return response_payload

    @app.get("/metrics")
    async def metrics(authorization: str | None = Header(default=None)) -> Response:
        if not cfg.app.metrics_enabled:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Metrics endpoint is disabled.",
            )
        if cfg.app.metrics_require_auth:
            auth.verify_authorization_header(authorization)
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return app


def create_mcp_only_app(settings: Settings | None = None) -> FastAPI:
    """Create a dedicated Streamable HTTP MCP application for `tracehound serve-mcp`."""
    components = _init_components(settings)
    return _create_base_app(
        components,
        title="Tracehound MCP Server",
        description="Dedicated authenticated Streamable HTTP MCP server for Tracehound.",
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create the full Tracehound REST API + Streamable HTTP MCP application."""
    components = _init_components(settings)
    cfg = components.cfg
    state_store = components.state_store
    embedder = components.embedder
    llm = components.llm
    reranker = components.reranker
    search_service = components.search_service
    rag_service = components.rag_service
    auth = components.auth

    app = _create_base_app(
        components,
        title="Tracehound Search API",
        description="Hybrid knowledge and log search platform with REST API & MCP server.",
    )

    auth_dep = Depends(auth.authenticate)
    admin_dep = Depends(auth.require_admin)
    optional_body = Body(default=None)

    def _active_collection_name() -> str:
        active = state_store.get_active_collection(cfg.storage.qdrant_alias)
        if active and active.get("collection_name"):
            return str(active["collection_name"])
        return cfg.storage.qdrant_alias

    @app.post("/v1/search", response_model=SearchResponse)
    async def search(
        request: SearchRequest,
        caller: PrincipalContext = auth_dep,
    ) -> SearchResponse:
        start = time.perf_counter()
        try:
            result = await search_service.search(request, principals=caller.principals)
        except Exception:
            SEARCH_REQUESTS.labels(interface="api", status="error").inc()
            raise
        else:
            SEARCH_REQUESTS.labels(interface="api", status="ok").inc()
            return result
        finally:
            SEARCH_LATENCY.observe(time.perf_counter() - start)

    @app.post("/v1/answer", response_model=None)
    async def answer(
        request: AnswerRequest,
        caller: PrincipalContext = auth_dep,
    ) -> AnswerResponse | StreamingResponse:
        stream_label = "true" if request.stream else "false"
        if not rag_service.enabled:
            ANSWER_REQUESTS.labels(interface="api", stream=stream_label, status="disabled").inc()
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="LLM answer synthesis is disabled in config/models.yaml.",
            )
        if request.stream:
            async def _tracked_stream() -> AsyncIterator[str]:
                try:
                    async for chunk in rag_service.stream_answer_sse(
                        request, principals=caller.principals
                    ):
                        yield chunk
                except Exception:
                    ANSWER_REQUESTS.labels(interface="api", stream="true", status="error").inc()
                    raise
                else:
                    ANSWER_REQUESTS.labels(interface="api", stream="true", status="ok").inc()

            return StreamingResponse(_tracked_stream(), media_type="text/event-stream")

        try:
            resp = await rag_service.answer(request, principals=caller.principals)
        except Exception:
            ANSWER_REQUESTS.labels(interface="api", stream="false", status="error").inc()
            raise
        else:
            ANSWER_REQUESTS.labels(interface="api", stream="false", status="ok").inc()
            return resp

    @app.get("/v1/documents/{parent_doc_id:path}")
    async def get_document(
        parent_doc_id: str,
        chunk_index: int | None = Query(default=None, ge=0),
        window: int = Query(default=2, ge=0, le=20),
        caller: PrincipalContext = auth_dep,
    ) -> dict[str, Any]:
        chunks = await search_service.get_document_context(
            parent_doc_id=parent_doc_id,
            chunk_index=chunk_index,
            window=window,
            principals=caller.principals,
        )
        if not chunks:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found.")
        return {"parent_doc_id": parent_doc_id, "chunks": chunks}

    @app.get("/v1/sources")
    async def list_sources(
        _caller: PrincipalContext = auth_dep,
    ) -> dict[str, Any]:
        collection = _active_collection_name()
        return {
            "active_collection": collection,
            "embedding_model": cfg.models.embedding.model,
            "llm_enabled": rag_service.enabled,
            "reranker_enabled": reranker is not None,
            "sources": state_store.list_source_statuses(collection),
        }

    @app.post("/v1/feedback", status_code=status.HTTP_202_ACCEPTED)
    async def submit_feedback(
        payload: FeedbackRequest,
        caller: PrincipalContext = auth_dep,
    ) -> dict[str, str]:
        state_store.record_feedback(
            query=payload.query,
            signal=payload.signal,
            parent_doc_id=payload.parent_doc_id,
            subject=caller.subject,
            comment=payload.comment,
        )
        return {"status": "recorded"}

    @app.post("/v1/admin/sync/{source}", status_code=status.HTTP_202_ACCEPTED)
    async def admin_trigger_sync(
        source: str,
        payload: SyncTriggerRequest | None = optional_body,
        caller: PrincipalContext = admin_dep,
    ) -> dict[str, Any]:
        configured_sources = {s.name for s in cfg.sources}
        if source not in configured_sources:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Source '{source}' is not configured.",
            )
        req = payload or SyncTriggerRequest()
        sync_request_id = state_store.enqueue_sync_request(
            source_name=source,
            full_backfill=req.full_backfill,
            requested_by=caller.subject,
        )
        return {
            "status": "queued",
            "sync_request_id": sync_request_id,
            "source": source,
            "full_backfill": req.full_backfill,
        }

    @app.get("/v1/admin/dlq")
    async def admin_list_dlq(
        source: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        _caller: PrincipalContext = admin_dep,
    ) -> dict[str, Any]:
        collection = _active_collection_name()
        items = state_store.list_dlq(
            collection_name=collection,
            source_name=source,
            limit=limit,
            offset=offset,
        )
        return {"collection": collection, "items": items}

    @app.post("/v1/admin/dlq/retry")
    async def admin_retry_dlq(
        payload: DLQRetryRequest | None = optional_body,
        _caller: PrincipalContext = admin_dep,
    ) -> dict[str, int]:
        req = payload or DLQRetryRequest()
        collection = _active_collection_name()
        retried = state_store.retry_dlq(
            collection_name=collection,
            source_name=req.source,
            parent_doc_ids=req.parent_doc_ids,
        )
        return {"retried": int(retried)}

    @app.get("/v1/admin/models/health")
    async def admin_models_health(
        _caller: PrincipalContext = admin_dep,
    ) -> dict[str, Any]:
        tasks: list[tuple[str, Any]] = [("embedding", embedder)]
        if llm is not None:
            tasks.append(("llm", llm))
        if reranker is not None:
            tasks.append(("reranker", reranker))

        results = await asyncio.gather(
            *(_probe_provider_health(role, prov) for role, prov in tasks),
            return_exceptions=False,
        )
        by_role = {role: status_dict for (role, _), status_dict in zip(tasks, results, strict=True)}

        embedding_status = by_role["embedding"]
        llm_status = by_role.get("llm")
        reranker_status = by_role.get("reranker")
        overall_ok = (
            bool(embedding_status.get("ok", False))
            and (llm_status is None or bool(llm_status.get("ok", False)))
            and (reranker_status is None or bool(reranker_status.get("ok", False)))
        )

        return {
            "ok": overall_ok,
            "embedding": embedding_status,
            "llm": llm_status,
            "reranker": reranker_status,
        }

    return app
