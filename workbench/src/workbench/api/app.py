from __future__ import annotations

import inspect
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import structlog
from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from workbench.agent.llm_client import build_llm_client
from workbench.agent.mcp_client import DefaultMCPClientManager
from workbench.agent.orchestrator import DefaultAgentOrchestrator
from workbench.agent.skills import DefaultSkillLoader
from workbench.api import admin as admin_router_mod
from workbench.api import artifacts as artifacts_router_mod
from workbench.api import auth as auth_router_mod
from workbench.api import chats as chats_router_mod
from workbench.api import mcp_servers as mcp_servers_router_mod
from workbench.api import rooms as rooms_router_mod
from workbench.api import search_proxy as search_proxy_router_mod
from workbench.api import skills as skills_router_mod
from workbench.auth.okta_bff import AuthProvider, DevNoAuthProvider, OktaBFFAuthProvider
from workbench.core.config import (
    WorkbenchSettings,
    load_settings,
    validate_production_readiness,
)
from workbench.core.crypto import EnvelopeCipher, build_cipher
from workbench.core.errors import ConfigurationError, WorkbenchError
from workbench.core.observability import (
    HTTP_REQUEST_LATENCY,
    HTTP_REQUESTS,
    REQUEST_ID_CTX,
    configure_logging,
)
from workbench.sandbox.factory import build_sandbox_manager
from workbench.storage.blob_store import BlobStore, build_blob_store
from workbench.storage.postgres import WorkbenchPostgresStore
from workbench.storage.room_vector_store import QdrantRoomVectorStore, RoomVectorStore

logger = structlog.get_logger(__name__)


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


def _normalize_metrics_path(scope: Scope) -> str:
    route = scope.get("route")
    route_path = getattr(route, "path", None)
    if isinstance(route_path, str) and route_path:
        return route_path
    return str(scope.get("path", "/"))


class _RequestContextAndSecurityMiddleware:
    """Pure ASGI middleware injecting X-Request-ID, security headers, and Prometheus metrics."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        headers = list(scope.get("headers", []))
        request_id = _sanitize_request_id(_get_header(headers, "x-request-id"))
        path = str(scope.get("path", ""))
        method = str(scope.get("method", "GET")).upper()
        scope.setdefault("state", {})["request_id"] = request_id
        token = REQUEST_ID_CTX.set(request_id)

        start = time.perf_counter()
        status_code = 500

        async def send_with_headers(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 200))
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
                    existing_cc = _get_header(raw_headers, "cache-control") or ""
                    if "no-store" not in existing_cc.lower():
                        _set_header(b"cache-control", b"no-store", overwrite=True)

                message = {**message, "headers": raw_headers}
            await send(message)

        try:
            await self._app(scope, receive, send_with_headers)
        finally:
            elapsed = time.perf_counter() - start
            metric_path = _normalize_metrics_path(scope)
            HTTP_REQUESTS.labels(method=method, path=metric_path, status=str(status_code)).inc()
            HTTP_REQUEST_LATENCY.labels(method=method, path=metric_path).observe(elapsed)
            REQUEST_ID_CTX.reset(token)


async def _close_resource(resource: Any, name: str) -> None:
    if resource is None:
        return
    for attr in ("aclose", "close"):
        closer = getattr(resource, attr, None)
        if callable(closer):
            try:
                res = closer()
                if inspect.isawaitable(res):
                    await res
            except Exception as exc:
                logger.warning("resource_close_failed", resource=name, error=str(exc))
            return


async def _ping_component(component: Any) -> bool:
    if component is None:
        return False
    ping_fn = getattr(component, "ping", None)
    if not callable(ping_fn):
        return True
    try:
        res = ping_fn()
        if inspect.isawaitable(res):
            res = await res
        return bool(res)
    except Exception:
        return False


def _configure_cors(app: FastAPI, cfg: WorkbenchSettings) -> None:
    origins: list[str] = []
    for raw in [cfg.app.public_origin, *cfg.app.allowed_origins]:
        cleaned = raw.strip().rstrip("/")
        if cleaned and cleaned not in origins:
            origins.append(cleaned)

    if not origins:
        return

    # Strict CORS (§2.4): allow_credentials=True ONLY with explicit non-wildcard origins.
    allow_credentials = "*" not in origins
    if not allow_credentials:
        logger.warning(
            "cors_wildcard_credentials_disabled",
            detail="Wildcard '*' origin cannot be combined with allow_credentials=True.",
        )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=allow_credentials,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "X-CSRF-Token", "X-Request-ID", "Accept"],
        expose_headers=["X-Request-ID"],
    )


def _security_error_headers(request_id: str, path: str) -> dict[str, str]:
    headers = {
        "X-Request-ID": request_id,
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
    }
    if path == "/v1" or path.startswith("/v1/"):
        headers["Cache-Control"] = "no-store"
    return headers


def _extract_request_id(request: Request) -> str:
    return (
        REQUEST_ID_CTX.get()
        or str(getattr(request.state, "request_id", ""))
        or _sanitize_request_id(request.headers.get("x-request-id"))
    )


def create_app(
    settings: WorkbenchSettings | None = None,
    *,
    store: Any | None = None,
    blob_store: BlobStore | None = None,
    vector_store: RoomVectorStore | None = None,
    cipher: EnvelopeCipher | None = None,
    auth_provider: AuthProvider | None = None,
    llm_client: Any | None = None,
    orchestrator: Any | None = None,
    mcp_manager: Any | None = None,
    sandbox_manager: Any | None = None,
    skill_loader: Any | None = None,
    tracehound_http_client: Any | None = None,
) -> FastAPI:
    """Create the Tracehound Workbench FastAPI BFF application."""
    cfg = settings or load_settings()
    configure_logging(cfg.app.log_level, cfg.app.log_json)

    owns_store = store is None
    owns_vector_store = vector_store is None
    owns_auth_provider = auth_provider is None
    owns_llm_client = False
    owns_sandbox_manager = False

    resolved_cipher: EnvelopeCipher = cipher or build_cipher(
        cfg.encryption,
        environment=cfg.app.environment,
    )
    resolved_store: Any = store or WorkbenchPostgresStore(
        cfg.postgres.api_dsn,
        min_size=cfg.postgres.pool_min_size,
        max_size=cfg.postgres.pool_max_size,
        connect_timeout=cfg.postgres.connect_timeout_seconds,
    )
    resolved_blob_store: BlobStore = blob_store or build_blob_store(cfg.storage)
    resolved_vector_store: RoomVectorStore = vector_store or QdrantRoomVectorStore(
        cfg.qdrant,
        dense_size=cfg.models.embedding.dimensions,
    )
    resolved_auth_provider: AuthProvider
    if auth_provider is not None:
        resolved_auth_provider = auth_provider
    elif cfg.auth.mode == "okta_bff":
        resolved_auth_provider = OktaBFFAuthProvider(cfg, resolved_store, resolved_cipher)
    else:
        resolved_auth_provider = DevNoAuthProvider(cfg, resolved_store)

    resolved_skill_loader: Any = skill_loader or DefaultSkillLoader()
    resolved_mcp_manager: Any = mcp_manager or DefaultMCPClientManager(
        cfg.mcp,
        ca_bundle_path=cfg.tracehound.ca_bundle_path,
    )

    resolved_sandbox_manager: Any = sandbox_manager
    if resolved_sandbox_manager is None and cfg.sandbox.enabled:
        try:
            resolved_sandbox_manager = build_sandbox_manager(
                cfg.sandbox,
                environment=cfg.app.environment,
            )
            owns_sandbox_manager = True
        except ValueError as exc:
            # Defer invalid prod sandbox config to validate_production_readiness() in lifespan.
            logger.warning("sandbox_manager_deferred", error=str(exc))

    resolved_llm_client: Any = llm_client
    if resolved_llm_client is None and orchestrator is None:
        try:
            resolved_llm_client = build_llm_client(cfg.models.llm)
            owns_llm_client = True
        except ConfigurationError as exc:
            logger.warning("llm_client_not_initialized", error=exc.message, code=exc.code)

    resolved_orchestrator: Any = orchestrator
    if resolved_orchestrator is None and resolved_llm_client is not None:
        resolved_orchestrator = DefaultAgentOrchestrator(
            settings=cfg,
            store=resolved_store,
            blob_store=resolved_blob_store,
            vector_store=resolved_vector_store,
            cipher=resolved_cipher,
            llm_client=resolved_llm_client,
            skill_loader=resolved_skill_loader,
            mcp_client=resolved_mcp_manager,
            sandbox_manager=resolved_sandbox_manager,
        )

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        nonlocal owns_sandbox_manager
        validate_production_readiness(cfg, raise_on_error=True)
        if owns_store and callable(getattr(resolved_store, "open", None)):
            await resolved_store.open()
        if cfg.sandbox.enabled and getattr(application.state, "sandbox_manager", None) is None:
            application.state.sandbox_manager = build_sandbox_manager(
                cfg.sandbox,
                environment=cfg.app.environment,
            )
            owns_sandbox_manager = True
        try:
            yield
        finally:
            if getattr(application.state, "_owns_tracehound_http_client", False):
                await _close_resource(
                    getattr(application.state, "tracehound_http_client", None),
                    "tracehound_http_client",
                )
            if owns_llm_client:
                await _close_resource(
                    getattr(application.state, "llm_client", None),
                    "llm_client",
                )
            if owns_sandbox_manager:
                await _close_resource(
                    getattr(application.state, "sandbox_manager", None),
                    "sandbox_manager",
                )
            if owns_auth_provider:
                await _close_resource(resolved_auth_provider, "auth_provider")
            if owns_vector_store:
                await _close_resource(resolved_vector_store, "vector_store")
            if owns_store:
                await _close_resource(resolved_store, "store")

    app = FastAPI(
        title="Tracehound Workbench API",
        version="0.1.0",
        description=(
            "Okta-authenticated AI workspace with Rooms, Artifacts, Skills, MCPs, and Sandboxes."
        ),
        lifespan=lifespan,
    )

    app.state.settings = cfg
    app.state.store = resolved_store
    app.state.blob_store = resolved_blob_store
    app.state.vector_store = resolved_vector_store
    app.state.cipher = resolved_cipher
    app.state.auth_provider = resolved_auth_provider
    app.state.llm_client = resolved_llm_client
    app.state.orchestrator = resolved_orchestrator
    app.state.mcp_manager = resolved_mcp_manager
    app.state.sandbox_manager = resolved_sandbox_manager
    app.state.skill_loader = resolved_skill_loader
    app.state.tracehound_http_client = tracehound_http_client
    app.state._owns_tracehound_http_client = False

    _configure_cors(app, cfg)
    app.add_middleware(_RequestContextAndSecurityMiddleware)

    @app.exception_handler(WorkbenchError)
    async def workbench_error_handler(request: Request, exc: WorkbenchError) -> JSONResponse:
        request_id = _extract_request_id(request)
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.to_dict(request_id=request_id),
            headers=_security_error_headers(request_id, request.url.path),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        request_id = _extract_request_id(request)
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "Request validation failed.",
                    "request_id": request_id,
                    "details": {"errors": exc.errors()},
                }
            },
            headers=_security_error_headers(request_id, request.url.path),
        )

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
        request_id = _extract_request_id(request)
        message = exc.detail if isinstance(exc.detail, str) else "HTTP error."
        details: dict[str, Any] = exc.detail if isinstance(exc.detail, dict) else {}
        headers = _security_error_headers(request_id, request.url.path)
        if exc.headers:
            headers.update(exc.headers)
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": f"HTTP_{exc.status_code}",
                    "message": message,
                    "request_id": request_id,
                    "details": details,
                }
            },
            headers=headers,
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        request_id = _extract_request_id(request)
        logger.exception(
            "unhandled_server_error",
            path=request.url.path,
            method=request.method,
            request_id=request_id,
            error_type=type(exc).__name__,
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "Internal server error.",
                    "request_id": request_id,
                    "details": {},
                }
            },
            headers=_security_error_headers(request_id, request.url.path),
        )

    # Mount all 8 Workbench routers (WS-2, WS-3, WS-4)
    app.include_router(auth_router_mod.router)
    app.include_router(search_proxy_router_mod.router)
    app.include_router(rooms_router_mod.router)
    app.include_router(artifacts_router_mod.router)
    app.include_router(chats_router_mod.router)
    app.include_router(skills_router_mod.router)
    app.include_router(mcp_servers_router_mod.router)
    app.include_router(admin_router_mod.router)

    # Public operational endpoints (§8.2)
    @app.get("/health/live", tags=["health"])
    async def health_live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready", tags=["health"])
    async def health_ready(request: Request) -> JSONResponse:
        pg_ok = await _ping_component(request.app.state.store)
        blob_ok = await _ping_component(request.app.state.blob_store)
        qdrant_ok = await _ping_component(request.app.state.vector_store)
        all_ok = pg_ok and blob_ok and qdrant_ok
        payload = {
            "status": "ready" if all_ok else "not_ready",
            "postgres": pg_ok,
            "blob_store": blob_ok,
            "qdrant": qdrant_ok,
        }
        return JSONResponse(
            status_code=status.HTTP_200_OK if all_ok else status.HTTP_503_SERVICE_UNAVAILABLE,
            content=payload,
        )

    @app.get("/metrics", tags=["health"])
    async def metrics() -> Response:
        if not cfg.app.metrics_enabled:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Metrics endpoint is disabled.",
            )
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return app
