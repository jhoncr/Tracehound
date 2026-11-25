from __future__ import annotations

import asyncio

import typer
import uvicorn

from tracehound.core.config import load_settings
from tracehound.indexing.pipeline import ensure_collection_ready
from tracehound.indexing.scheduler import run_worker_loop
from tracehound.providers.factory import build_embedding_provider
from tracehound.storage.postgres import PostgresStateStore
from tracehound.storage.qdrant_store import QdrantStore

app = typer.Typer(help="Tracehound hybrid knowledge & log search CLI.")


@app.command("migrate")
def migrate(config_dir: str | None = None) -> None:
    """Run Postgres migrations and bootstrap/verify Qdrant collection alias."""
    settings = load_settings(config_dir)
    state_store = PostgresStateStore(settings.storage.postgres_dsn)
    state_store.migrate()

    qdrant = QdrantStore(settings.storage, settings.search)
    embedder = build_embedding_provider(settings.models)
    collection = ensure_collection_ready(settings, state_store, qdrant, embedder)
    asyncio.run(embedder.close())
    typer.echo(f"Migrations complete. Active collection: {collection}")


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
        "tracehound.api.app:create_app",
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
    asyncio.run(run_worker_loop(settings, once=once))


@app.command("reindex")
def reindex(config_dir: str | None = None) -> None:
    """Blue/green shadow backfill into a new Qdrant collection for embedding model swaps."""
    resolved = config_dir or "TRACEHOUND_CONFIG_DIR/config"
    typer.echo(
        f"Blue/green reindex workflow (config={resolved}) is scheduled for Phase 4. "
        "See docs/TRD.md Section 3.2."
    )
    raise typer.Exit(code=0)


if __name__ == "__main__":
    app()
