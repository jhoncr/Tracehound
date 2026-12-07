"""FastAPI application factory for standalone stateless workbench-gateway."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import structlog
from fastapi import FastAPI, Request, Response, status
from fastapi.responses import FileResponse, JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from workbench_gateway import __version__
from workbench_gateway.catalog import GatewayCatalogResponse, LoadedCatalog, load_catalog
from workbench_gateway.config import GatewayConfig, load_gateway_config
from workbench_gateway.errors import GatewayError
from workbench_gateway.metrics import GatewayMetrics
from workbench_gateway.proxy_llm import build_llm_httpx_client, create_llm_router
from workbench_gateway.proxy_mcp import build_mcp_catalog_httpx_client, create_mcp_router
from workbench_gateway.search.base import SearchBackendAdapter
from workbench_gateway.search.disabled_adapter import DisabledSearchAdapter
from workbench_gateway.search.router import create_search_router
from workbench_gateway.search.tracehound_adapter import TracehoundSearchAdapter
from workbench_gateway.security import (
    GatewayGuardMiddleware,
    GatewaySecurityHeadersMiddleware,
    SSEStreamLimiter,
    TokenBucketRateLimiter,
    configure_logging,
    sanitize_error_detail,
    sanitize_request_id,
)
from workbench_gateway.ssrf import build_ssrf_guarded_httpx_client

logger = structlog.get_logger(__name__)


def _build_search_adapter(
    config: GatewayConfig,
    *,
    metrics: GatewayMetrics,
) -> SearchBackendAdapter:
    if config.search.provider == "none":
        return DisabledSearchAdapter(display_name=config.search.display_name)
    return TracehoundSearchAdapter(
        config.search,
        ca_bundle_path=config.security.ca_bundle_path,
        metrics=metrics,
    )


def create_app(
    *,
    config: GatewayConfig | None = None,
    config_path: str | Path | None = None,
    catalog: LoadedCatalog | None = None,
    search_adapter: SearchBackendAdapter | None = None,
    llm_client: httpx.AsyncClient | None = None,
    mcp_catalog_client: httpx.AsyncClient | None = None,
    mcp_proxy_client: httpx.AsyncClient | None = None,
    metrics: GatewayMetrics | None = None,
    clock: Callable[[], float] | None = None,
    configure_structlog: bool = True,
) -> FastAPI:
    """Create the standalone stateless workbench-gateway FastAPI application."""
    cfg = config if config is not None else load_gateway_config(config_path)
    if configure_structlog:
        configure_logging(cfg.server.log_level, cfg.server.json_logs)

    active_metrics = metrics if metrics is not None else GatewayMetrics(clock=clock)
    active_catalog = (
        catalog if catalog is not None else load_catalog(gateway_config=cfg)
    )

    owns_search = search_adapter is None
    active_search: SearchBackendAdapter = (
        search_adapter
        if search_adapter is not None
        else _build_search_adapter(cfg, metrics=active_metrics)
    )

    owns_llm = llm_client is None
    active_llm_client = (
        llm_client
        if llm_client is not None
        else build_llm_httpx_client(
            cfg.llm,
            ca_bundle_path=cfg.security.ca_bundle_path,
        )
    )

    owns_mcp_catalog = mcp_catalog_client is None
    active_mcp_catalog_client = (
        mcp_catalog_client
        if mcp_catalog_client is not None
        else build_mcp_catalog_httpx_client(
            cfg.mcp,
            ca_bundle_path=cfg.security.ca_bundle_path,
        )
    )

    owns_mcp_proxy = mcp_proxy_client is None
    active_mcp_proxy_client = (
        mcp_proxy_client
        if mcp_proxy_client is not None
        else build_ssrf_guarded_httpx_client(
            cfg.mcp,
            ca_bundle_path=cfg.security.ca_bundle_path,
            metrics=active_metrics,
        )
    )

    rate_limiter = TokenBucketRateLimiter(
        rpm_per_ip=cfg.security.rate_limit_rpm_per_ip,
        rpm_per_client=cfg.security.rate_limit_rpm_per_client,
        clock=clock,
        metrics=active_metrics,
    )
    sse_limiter = SSEStreamLimiter(
        max_per_ip=cfg.security.max_concurrent_sse_per_ip,
        max_per_client=cfg.mcp.max_concurrent_sse_per_client,
        metrics=active_metrics,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if owns_search:
                await active_search.aclose()
            if owns_llm:
                await active_llm_client.aclose()
            if owns_mcp_catalog:
                await active_mcp_catalog_client.aclose()
            if owns_mcp_proxy:
                await active_mcp_proxy_client.aclose()

    app = FastAPI(
        title="AI Workbench Gateway",
        version=__version__,
        description=(
            "Stateless HTTPS gateway for AI Workbench (Local-First Edition): "
            "SPA serving, pluggable search proxy, allowlisted LLM streaming, "
            "and SSRF-guarded Streamable HTTP MCP proxying."
        ),
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    app.state.config = cfg
    app.state.catalog = active_catalog
    app.state.metrics = active_metrics
    app.state.rate_limiter = rate_limiter
    app.state.sse_limiter = sse_limiter
    app.state.search_adapter = active_search

    # Middleware registration order: last added runs outermost.
    # SecurityHeaders wraps Guard so 403/429/413/500 responses still carry CSP/security headers.
    app.add_middleware(
        GatewayGuardMiddleware,
        config=cfg,
        rate_limiter=rate_limiter,
        metrics=active_metrics,
    )
    app.add_middleware(
        GatewaySecurityHeadersMiddleware,
        config=cfg,
        metrics=active_metrics,
    )

    @app.exception_handler(GatewayError)
    async def gateway_error_handler(_request: Request, exc: GatewayError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "detail": sanitize_error_detail(exc.detail),
                "code": exc.code,
            },
            headers=exc.headers,
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        request_id = str(
            getattr(request.state, "request_id", "")
            or sanitize_request_id(request.headers.get("x-request-id"))
        )
        logger.error(
            "unhandled_gateway_error",
            path=request.url.path,
            method=request.method,
            request_id=request_id,
            error_type=type(exc).__name__,
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "detail": "Internal server error",
                "code": "INTERNAL_ERROR",
                "request_id": request_id,
            },
        )

    @app.get("/health/live")
    async def health_live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    async def health_ready() -> dict[str, Any]:
        reachable = await active_search.check_reachable()
        return {
            "status": "ready",
            "search_provider": cfg.search.provider,
            "search_reachable": reachable,
        }

    @app.get("/metrics")
    async def prometheus_metrics() -> Response:
        active_metrics.refresh_active_clients()
        return Response(
            content=generate_latest(active_metrics.registry),
            media_type=CONTENT_TYPE_LATEST,
        )

    @app.get("/gw/catalog", response_model=GatewayCatalogResponse)
    async def get_catalog() -> GatewayCatalogResponse:
        return active_catalog.to_public_response(cfg.mcp)

    @app.get("/gw/catalog/skills/{slug}/{path:path}")
    async def get_catalog_skill_file(
        slug: str,
        path: str,
        request: Request,
    ) -> Response:
        raw_path = request.scope.get("raw_path")
        data, media_type = active_catalog.get_skill_file(
            slug,
            path,
            raw_path=raw_path if isinstance(raw_path, bytes) else None,
        )
        return Response(
            content=data,
            media_type=media_type,
            headers={"Cache-Control": "no-store"},
        )

    app.include_router(
        create_search_router(
            adapter=active_search,
            config=cfg.search,
            sse_limiter=sse_limiter,
        )
    )
    app.include_router(
        create_llm_router(
            config=cfg.llm,
            client=active_llm_client,
            sse_limiter=sse_limiter,
            metrics=active_metrics,
        )
    )
    app.include_router(
        create_mcp_router(
            config=cfg.mcp,
            catalog=active_catalog,
            catalog_client=active_mcp_catalog_client,
            proxy_client=active_mcp_proxy_client,
            sse_limiter=sse_limiter,
            metrics=active_metrics,
        )
    )

    @app.api_route(
        "/gw/{unknown_path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        include_in_schema=False,
    )
    async def gateway_unknown_route(unknown_path: str) -> JSONResponse:
        del unknown_path
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"detail": "Not found", "code": "NOT_FOUND"},
        )

    static_root = cfg.resolve_path(cfg.server.static_dir).resolve()

    def _serve_static_or_spa(full_path: str) -> Response:
        cleaned = full_path.lstrip("/")
        if (
            cleaned == "gw"
            or cleaned.startswith("gw/")
            or cleaned == "health"
            or cleaned.startswith("health/")
            or cleaned == "metrics"
        ):
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={"detail": "Not found", "code": "NOT_FOUND"},
            )

        if not static_root.is_dir():
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={"detail": "Static SPA assets not found.", "code": "SPA_NOT_BUILT"},
            )

        if cleaned:
            try:
                candidate = (static_root / cleaned).resolve()
            except OSError:
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND,
                    content={"detail": "Not found", "code": "NOT_FOUND"},
                )
            if not candidate.is_relative_to(static_root):
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND,
                    content={"detail": "Not found", "code": "NOT_FOUND"},
                )
            if candidate.is_file():
                headers = {"Cache-Control": "no-cache"} if candidate.suffix.lower() == ".html" else {}
                return FileResponse(candidate, headers=headers)
            # Never fall back to index.html for missing versioned assets or sandbox helper.
            if cleaned.startswith("assets/") or cleaned == "pyodide-sandbox.html":
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND,
                    content={"detail": "Asset not found.", "code": "NOT_FOUND"},
                )

        index_file = static_root / "index.html"
        if index_file.is_file():
            return FileResponse(index_file, headers={"Cache-Control": "no-cache"})

        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"detail": "SPA index.html not found.", "code": "SPA_NOT_BUILT"},
        )

    pyodide_prefix = cfg.security.pyodide_asset_prefix

    @app.api_route(
        f"{pyodide_prefix}{{asset_path:path}}",
        methods=["GET", "HEAD", "OPTIONS"],
        include_in_schema=False,
    )
    async def serve_pyodide_asset(asset_path: str, request: Request) -> Response:
        if not static_root.is_dir():
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={"detail": "Static SPA assets not found.", "code": "SPA_NOT_BUILT"},
            )
        rel_prefix = pyodide_prefix.lstrip("/")
        cleaned_asset = asset_path.lstrip("/")
        if not cleaned_asset:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={"detail": "Asset not found.", "code": "NOT_FOUND"},
            )
        try:
            pyodide_root = (static_root / rel_prefix).resolve()
            candidate = (pyodide_root / cleaned_asset).resolve()
        except OSError:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={"detail": "Not found", "code": "NOT_FOUND"},
            )
        if not candidate.is_relative_to(static_root) or not candidate.is_relative_to(pyodide_root):
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={"detail": "Not found", "code": "NOT_FOUND"},
            )
        if not candidate.is_file():
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={"detail": "Asset not found.", "code": "NOT_FOUND"},
            )
        if request.method.upper() == "OPTIONS":
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        return FileResponse(candidate)

    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    async def serve_spa_root() -> Response:
        return _serve_static_or_spa("")

    @app.api_route("/{full_path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def serve_spa_fallback(full_path: str) -> Response:
        return _serve_static_or_spa(full_path)

    return app
