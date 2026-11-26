from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import inspect
import json
import re
import secrets
from typing import Annotated, Any

import structlog
import typer
import uvicorn

from tracehound.core.config import Settings, load_settings, validate_production_readiness
from tracehound.core.observability import configure_logging
from tracehound.indexing.pipeline import ensure_collection_ready, run_blue_green_reindex
from tracehound.indexing.scheduler import run_worker_loop
from tracehound.providers.factory import (
    build_embedding_provider,
    build_llm_provider,
    build_reranker_provider,
    build_sparse_provider,
)
from tracehound.storage.postgres import PostgresStateStore
from tracehound.storage.qdrant_store import QdrantStore

logger = structlog.get_logger(__name__)

app = typer.Typer(help="Tracehound hybrid knowledge & log search CLI.")
api_key_app = typer.Typer(help="Manage PostgreSQL-backed API keys.")
app.add_typer(api_key_app, name="api-key")

_COLLECTION_FP_RE = re.compile(r"^tracehound_emb_(.+)_v\d+$")
_COLLECTION_DIM_RE = re.compile(r"_(\d+)d_")


def _build_state_store(settings: Settings) -> PostgresStateStore:
    return PostgresStateStore(
        settings.storage.postgres_dsn,
        min_size=settings.storage.postgres_pool_min_size,
        max_size=settings.storage.postgres_pool_max_size,
        connect_timeout=settings.storage.postgres_connect_timeout_seconds,
    )


def _log_readiness_warnings(settings: Settings) -> list[str]:
    warnings = validate_production_readiness(settings)
    for warning in warnings:
        logger.warning("production_readiness_warning", detail=warning)
        typer.echo(f"WARNING: {warning}", err=True)
    return warnings


async def _probe_provider(provider: Any, role: str) -> dict[str, Any]:
    health_fn = getattr(provider, "health_check", None)
    if not callable(health_fn):
        return {
            "role": role,
            "ok": True,
            "detail": "Provider does not expose health_check(); skipped active probe.",
        }
    try:
        result = health_fn()
        if inspect.isawaitable(result):
            result = await result
        if dataclasses.is_dataclass(result) and not isinstance(result, type):
            data = dataclasses.asdict(result)
            data["role"] = role
            return data
        if isinstance(result, dict):
            return {"role": role, **result}
        ok = bool(getattr(result, "ok", False))
        detail = str(getattr(result, "detail", ""))
        return {"role": role, "ok": ok, "detail": detail}
    except Exception as exc:
        return {"role": role, "ok": False, "detail": str(exc)}


@app.command("migrate")
def migrate(config_dir: str | None = None) -> None:
    """Run Postgres migrations and bootstrap/verify Qdrant collection alias."""
    settings = load_settings(config_dir)
    configure_logging(settings.app.log_level, settings.app.json_logs)
    _log_readiness_warnings(settings)

    state_store = _build_state_store(settings)
    qdrant = QdrantStore(settings.storage, settings.search)
    embedder = build_embedding_provider(settings.models)
    try:
        state_store.migrate()
        collection = ensure_collection_ready(settings, state_store, qdrant, embedder)
        typer.echo(f"Migrations complete. Active collection: {collection}")
    finally:
        asyncio.run(embedder.close())
        qdrant.close()
        state_store.close()


@app.command("serve-api")
def serve_api(
    host: str = "0.0.0.0",
    port: int = 8000,
    reload: bool = False,
) -> None:
    """Serve the FastAPI REST API and Streamable HTTP MCP endpoint (/mcp)."""
    uvicorn.run(
        "tracehound.api.app:create_app",
        factory=True,
        host=host,
        port=port,
        reload=reload,
    )


@app.command("serve-mcp")
def serve_mcp(host: str = "0.0.0.0", port: int = 8001) -> None:
    """Serve a dedicated Streamable HTTP MCP process (optional K8s split mode)."""
    uvicorn.run(
        "tracehound.api.app:create_mcp_only_app",
        factory=True,
        host=host,
        port=port,
    )


@app.command("run-worker")
def run_worker(
    config_dir: str | None = None,
    once: bool = typer.Option(False, "--once", help="Run one sync pass and exit."),
) -> None:
    """Run the connector sync scheduler and ingestion pipeline."""
    settings = load_settings(config_dir)
    configure_logging(settings.app.log_level, settings.app.json_logs)
    _log_readiness_warnings(settings)
    asyncio.run(run_worker_loop(settings, once=once))


@app.command("reindex")
def reindex(
    config_dir: str | None = None,
    swap: bool = typer.Option(
        True,
        "--swap/--no-swap",
        help="Atomically swap the active Qdrant alias after shadow backfill completes.",
    ),
    drop_old: bool = typer.Option(
        False,
        "--drop-old",
        help="Delete the previous physical Qdrant collection after a successful swap.",
    ),
) -> None:
    """Blue/green shadow backfill into a new Qdrant collection for embedding model swaps."""
    settings = load_settings(config_dir)
    configure_logging(settings.app.log_level, settings.app.json_logs)
    _log_readiness_warnings(settings)

    state_store = _build_state_store(settings)
    qdrant = QdrantStore(settings.storage, settings.search)
    embedder = build_embedding_provider(settings.models)
    sparse = build_sparse_provider(settings.models)

    async def _run() -> dict[str, Any]:
        try:
            return await run_blue_green_reindex(
                settings=settings,
                state_store=state_store,
                qdrant=qdrant,
                embedder=embedder,
                sparse=sparse,
                swap=swap,
                drop_old=drop_old,
            )
        finally:
            await embedder.close()
            qdrant.close()
            state_store.close()

    summary = asyncio.run(_run())
    typer.echo(json.dumps(summary, indent=2, default=str))


@app.command("rollback")
def rollback(
    collection: str = typer.Option(
        ...,
        "--collection",
        help="Previous Qdrant physical collection name to restore.",
    ),
    fingerprint: str | None = typer.Option(
        None,
        "--fingerprint",
        help="Embedding fingerprint for the target collection (inferred from name if omitted).",
    ),
    model: str | None = typer.Option(
        None,
        "--model",
        help="Embedding model name for metadata (defaults to configured model).",
    ),
    dimensions: int | None = typer.Option(
        None,
        "--dimensions",
        help="Embedding vector dimensions for metadata (inferred from name/config if omitted).",
    ),
    config_dir: str | None = None,
) -> None:
    """Roll back the active Qdrant alias and Postgres metadata to a previous collection."""
    settings = load_settings(config_dir)
    configure_logging(settings.app.log_level, settings.app.json_logs)

    state_store = _build_state_store(settings)
    qdrant = QdrantStore(settings.storage, settings.search)
    try:
        existing = qdrant.list_collections()
        if collection not in existing:
            typer.echo(
                f"Error: Qdrant collection '{collection}' not found. "
                f"Available collections: {', '.join(existing) or '(none)'}",
                err=True,
            )
            raise typer.Exit(code=1)

        active = state_store.get_active_collection(settings.storage.qdrant_alias)
        inferred_fp = fingerprint
        if not inferred_fp:
            fp_match = _COLLECTION_FP_RE.match(collection)
            if fp_match:
                inferred_fp = fp_match.group(1)
            elif active and active.get("embedding_fingerprint"):
                inferred_fp = str(active["embedding_fingerprint"])
            else:
                embedder = build_embedding_provider(settings.models)
                try:
                    inferred_fp = embedder.fingerprint()
                finally:
                    asyncio.run(embedder.close())

        inferred_dims = dimensions
        if inferred_dims is None:
            dim_match = _COLLECTION_DIM_RE.search(collection)
            if dim_match:
                inferred_dims = int(dim_match.group(1))
            elif active and active.get("embedding_dimensions"):
                inferred_dims = int(active["embedding_dimensions"])
            else:
                inferred_dims = settings.models.embedding.dimensions

        inferred_model = model or settings.models.embedding.model

        qdrant.swap_alias(collection, alias_name=settings.storage.qdrant_alias)
        state_store.upsert_active_collection(
            alias_name=settings.storage.qdrant_alias,
            collection_name=collection,
            embedding_fingerprint=inferred_fp,
            embedding_model=inferred_model,
            embedding_dimensions=inferred_dims,
        )
        result = {
            "alias": settings.storage.qdrant_alias,
            "collection": collection,
            "embedding_fingerprint": inferred_fp,
            "embedding_model": inferred_model,
            "embedding_dimensions": inferred_dims,
        }
        typer.echo(json.dumps(result, indent=2))
    finally:
        qdrant.close()
        state_store.close()


@app.command("check-models")
def check_models(config_dir: str | None = None) -> None:
    """Preflight check probing Postgres, Qdrant, and configured vLLM model endpoints."""
    settings = load_settings(config_dir)
    configure_logging(settings.app.log_level, settings.app.json_logs)

    state_store = _build_state_store(settings)
    qdrant = QdrantStore(settings.storage, settings.search)
    embedder = build_embedding_provider(settings.models)
    llm = build_llm_provider(settings.models)
    reranker = build_reranker_provider(settings.models)

    async def _run() -> dict[str, Any]:
        try:
            pg_ok = state_store.ping()
            qdrant_ok = qdrant.ping()
            embedding_status = await _probe_provider(embedder, "embedding")
            llm_status = (
                await _probe_provider(llm, "llm")
                if llm is not None
                else {"role": "llm", "enabled": False, "ok": True, "detail": "disabled"}
            )
            reranker_status = (
                await _probe_provider(reranker, "reranker")
                if reranker is not None
                else {"role": "reranker", "enabled": False, "ok": True, "detail": "disabled"}
            )
            overall_ok = all(
                [
                    pg_ok,
                    qdrant_ok,
                    bool(embedding_status.get("ok")),
                    bool(llm_status.get("ok")),
                    bool(reranker_status.get("ok")),
                ]
            )
            return {
                "ok": overall_ok,
                "postgres": {"ok": pg_ok},
                "qdrant": {"ok": qdrant_ok},
                "embedding": embedding_status,
                "llm": llm_status,
                "reranker": reranker_status,
            }
        finally:
            await embedder.close()
            if llm is not None:
                await llm.close()
            if reranker is not None:
                await reranker.close()
            qdrant.close()
            state_store.close()

    report = asyncio.run(_run())
    typer.echo(json.dumps(report, indent=2, default=str))
    if not report["ok"]:
        raise typer.Exit(code=1)


@api_key_app.command("create")
def api_key_create(
    name: Annotated[
        str,
        typer.Option("--name", help="Human-readable label for the API key."),
    ],
    admin: Annotated[
        bool,
        typer.Option("--admin", help="Grant admin privileges to this API key."),
    ] = False,
    principal: Annotated[
        list[str] | None,
        typer.Option(
            "--principal",
            help="ACL principal to associate with the key (repeatable).",
        ),
    ] = None,
    config_dir: str | None = None,
) -> None:
    """Generate a new API key and store its SHA-256 hash in PostgreSQL."""
    settings = load_settings(config_dir)
    configure_logging(settings.app.log_level, settings.app.json_logs)

    token = f"th_live_{secrets.token_urlsafe(32)}"
    key_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    principals = list(principal) if principal else list(settings.auth.default_principals)

    state_store = _build_state_store(settings)
    try:
        key_id = state_store.create_api_key(
            name=name,
            key_hash=key_hash,
            is_admin=admin,
            principals=principals,
        )
    finally:
        state_store.close()

    typer.echo(
        json.dumps(
            {
                "id": key_id,
                "name": name,
                "is_admin": admin,
                "principals": principals,
                "token": token,
            },
            indent=2,
        )
    )
    typer.echo("Store this token securely now; it will not be shown again.", err=True)


@api_key_app.command("list")
def api_key_list(config_dir: str | None = None) -> None:
    """List PostgreSQL-backed API keys (without secret hashes)."""
    settings = load_settings(config_dir)
    configure_logging(settings.app.log_level, settings.app.json_logs)

    state_store = _build_state_store(settings)
    try:
        keys = state_store.list_api_keys()
    finally:
        state_store.close()

    typer.echo(json.dumps(keys, indent=2, default=str))


@api_key_app.command("revoke")
def api_key_revoke(
    key_id: int = typer.Argument(..., help="Numeric ID of the API key to revoke."),
    config_dir: str | None = None,
) -> None:
    """Revoke an active API key by ID."""
    settings = load_settings(config_dir)
    configure_logging(settings.app.log_level, settings.app.json_logs)

    state_store = _build_state_store(settings)
    try:
        revoked = state_store.revoke_api_key(key_id)
    finally:
        state_store.close()

    if not revoked:
        typer.echo(f"API key {key_id} was not found or is already revoked.", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"Revoked API key {key_id}.")


if __name__ == "__main__":
    app()
