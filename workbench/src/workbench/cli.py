from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

import structlog
import typer
import uvicorn

from workbench.core.config import (
    WorkbenchSettings,
    load_settings,
    validate_production_readiness,
)
from workbench.core.crypto import EnvelopeCipher, build_cipher, sandbox_token_aad
from workbench.core.errors import ConfigurationError
from workbench.core.models import SandboxSessionRecord
from workbench.core.observability import configure_logging
from workbench.media.gc import SoftDeleteGC, run_gc_once
from workbench.media.worker import MediaWorker, WorkerPassStats
from workbench.sandbox.factory import build_sandbox_manager
from workbench.sandbox.protocol import (
    SandboxConfig as RuntimeSandboxConfig,
)
from workbench.sandbox.protocol import (
    SandboxHandle as RuntimeSandboxHandle,
)
from workbench.sandbox.protocol import (
    SandboxManager,
)
from workbench.sandbox.reaper import SandboxReaper
from workbench.storage.blob_store import BlobStore, build_blob_store
from workbench.storage.postgres import InMemoryWorkbenchStore, WorkbenchPostgresStore
from workbench.storage.room_vector_store import QdrantRoomVectorStore, RoomVectorStore

logger = structlog.get_logger(__name__)

app = typer.Typer(help="Tracehound Workbench CLI (API, worker, migrations, rekey, GC).")

EMBEDDING_FINGERPRINT_META_KEY = "room_vector_embedding_fingerprint"


class _StoreSandboxSessionAdapter:
    """Adapt WorkbenchPostgresStore / InMemoryWorkbenchStore to SandboxSessionStore."""

    def __init__(
        self,
        store: WorkbenchPostgresStore | InMemoryWorkbenchStore,
        cipher: EnvelopeCipher,
    ) -> None:
        self._store = store
        self._cipher = cipher

    def _record_to_handle(self, rec: SandboxSessionRecord) -> RuntimeSandboxHandle:
        runner_token = self._cipher.decrypt(
            rec.key_id,
            rec.encrypted_runner_token,
            aad=sandbox_token_aad(rec.id, rec.user_subject),
        ).decode("utf-8")
        return RuntimeSandboxHandle(
            sandbox_id=rec.id,
            room_id=rec.room_id,
            chat_id=rec.chat_id,
            user_subject=rec.user_subject,
            session_id=rec.session_id,
            backend=rec.backend,
            pod_or_container_id=rec.pod_or_container_id,
            runner_endpoint=rec.runner_endpoint,
            runner_token=runner_token,
            created_at=rec.created_at,
            last_active_at=rec.last_active_at,
            idle_expires_at=rec.idle_expires_at,
            max_expires_at=rec.max_expires_at,
            status=rec.status,
        )

    async def save(self, handle: RuntimeSandboxHandle) -> None:
        key_id, encrypted = self._cipher.encrypt(
            handle.runner_token.encode("utf-8"),
            aad=sandbox_token_aad(handle.sandbox_id, handle.user_subject),
        )
        record = SandboxSessionRecord(
            id=handle.sandbox_id,
            room_id=handle.room_id,
            chat_id=handle.chat_id,
            user_subject=handle.user_subject,
            session_id=handle.session_id,
            backend=handle.backend,
            pod_or_container_id=handle.pod_or_container_id,
            runner_endpoint=handle.runner_endpoint,
            encrypted_runner_token=encrypted,
            key_id=key_id,
            status=handle.status,
            last_active_at=handle.last_active_at,
            idle_expires_at=handle.idle_expires_at,
            max_expires_at=handle.max_expires_at,
            created_at=handle.created_at,
        )
        await self._store.create_sandbox_session(record)

    async def get(self, sandbox_id: UUID) -> RuntimeSandboxHandle | None:
        active = await self._store.list_active_sandbox_sessions()
        for rec in active:
            if rec.id == sandbox_id:
                return self._record_to_handle(rec)
        return None

    async def list_active(self) -> list[RuntimeSandboxHandle]:
        records = await self._store.list_active_sandbox_sessions()
        return [self._record_to_handle(rec) for rec in records]

    async def count_active_for_user(self, user_subject: str) -> int:
        return await self._store.count_active_sandboxes(user_subject=user_subject)

    async def count_active_global(self) -> int:
        return await self._store.count_active_sandboxes()

    async def touch(
        self,
        sandbox_id: UUID,
        last_active_at: datetime,
        idle_expires_at: datetime,
    ) -> None:
        del last_active_at
        await self._store.touch_sandbox_session(sandbox_id, idle_expires_at=idle_expires_at)

    async def mark_terminated(self, sandbox_id: UUID) -> None:
        await self._store.update_sandbox_status(sandbox_id, "terminated")


def _load_and_validate(
    config: str | None = None,
    *,
    enforce_prod: bool = True,
) -> WorkbenchSettings:
    settings = load_settings(config)
    configure_logging(settings.app.log_level, settings.app.log_json)
    if enforce_prod:
        try:
            validate_production_readiness(settings, raise_on_error=True)
        except ConfigurationError as exc:
            logger.error("production_readiness_failed", error=exc.message, details=exc.details)
            typer.echo(f"ERROR: {exc.message}", err=True)
            raise typer.Exit(code=1) from exc
    return settings


async def run_migrations(
    settings: WorkbenchSettings,
    *,
    store: WorkbenchPostgresStore | InMemoryWorkbenchStore | None = None,
    vector_store: RoomVectorStore | None = None,
    skip_qdrant: bool = False,
) -> dict[str, Any]:
    """Apply Postgres DDL, verify embedding fingerprint, ensure Qdrant collection, and seed MCP."""
    owned_store = store is None
    pg: WorkbenchPostgresStore | InMemoryWorkbenchStore = store or WorkbenchPostgresStore(
        settings.postgres.worker_dsn,
        min_size=1,
        max_size=4,
        connect_timeout=settings.postgres.connect_timeout_seconds,
    )
    owned_qdrant = vector_store is None and not skip_qdrant
    qdrant: RoomVectorStore | None = vector_store
    if qdrant is None and not skip_qdrant:
        qdrant = QdrantRoomVectorStore(
            settings.qdrant,
            dense_size=settings.models.embedding.dimensions,
        )

    try:
        await pg.migrate()

        current_fp = settings.models.embedding.fingerprint()
        existing_meta = await pg.get_system_metadata(EMBEDDING_FINGERPRINT_META_KEY)
        if existing_meta is not None:
            stored_fp = str(existing_meta.value.get("fingerprint", ""))
            if stored_fp and stored_fp != current_fp:
                raise ConfigurationError(
                    f"Embedding fingerprint mismatch: stored='{stored_fp}', "
                    f"configured='{current_fp}'. Reindex room vectors before switching models.",
                    code="EMBEDDING_FINGERPRINT_MISMATCH",
                    details={"stored": stored_fp, "configured": current_fp},
                )
        else:
            await pg.upsert_system_metadata(
                EMBEDDING_FINGERPRINT_META_KEY,
                {
                    "fingerprint": current_fp,
                    "model": settings.models.embedding.model,
                    "dimensions": settings.models.embedding.dimensions,
                },
            )

        if qdrant is not None:
            await qdrant.ensure_collection()

        seeded_mcp = await pg.seed_builtin_tracehound_mcp(
            mcp_url=settings.tracehound.mcp_url,
            tracehound_auth_mode=settings.tracehound.auth_mode,
        )
        return {
            "status": "ok",
            "embedding_fingerprint": current_fp,
            "qdrant_collection": settings.qdrant.collection_name if qdrant is not None else None,
            "builtin_mcp_id": str(seeded_mcp.id),
            "builtin_mcp_slug": seeded_mcp.slug,
        }
    finally:
        if owned_qdrant and isinstance(qdrant, QdrantRoomVectorStore):
            qdrant.close()
        if owned_store:
            await pg.close()


async def run_soft_delete_gc_once(
    settings: WorkbenchSettings,
    *,
    store: WorkbenchPostgresStore | InMemoryWorkbenchStore | None = None,
    blob_store: BlobStore | None = None,
    vector_store: RoomVectorStore | None = None,
) -> dict[str, Any]:
    """Execute one 30-day soft-delete GC pass (S3 -> Qdrant -> Postgres) via SoftDeleteGC."""
    return await run_gc_once(
        settings,
        store=store,
        blob_store=blob_store,
        vector_store=vector_store,
    )


async def run_worker_service(
    settings: WorkbenchSettings,
    *,
    once: bool = False,
    store: WorkbenchPostgresStore | InMemoryWorkbenchStore | None = None,
    blob_store: BlobStore | None = None,
    vector_store: RoomVectorStore | None = None,
    cipher: EnvelopeCipher | None = None,
    sandbox_manager: SandboxManager | None = None,
) -> WorkerPassStats | None:
    """Run MediaWorker wired with SoftDeleteGC and SandboxReaper (§2.3, §5.3, §7.4)."""
    owned_store = store is None
    pg: WorkbenchPostgresStore | InMemoryWorkbenchStore = store or WorkbenchPostgresStore(
        settings.postgres.worker_dsn,
        min_size=1,
        max_size=8,
        connect_timeout=settings.postgres.connect_timeout_seconds,
    )
    blobs = blob_store or build_blob_store(settings.storage)
    owned_qdrant = vector_store is None
    vectors: RoomVectorStore = vector_store or QdrantRoomVectorStore(
        settings.qdrant,
        dense_size=settings.models.embedding.dimensions,
    )
    resolved_cipher = cipher or build_cipher(
        settings.encryption,
        environment=settings.app.environment,
    )

    owned_sandbox_manager = False
    resolved_sandbox_manager: SandboxManager | None = sandbox_manager
    sandbox_reaper: SandboxReaper | None = None
    if settings.sandbox.enabled:
        session_adapter = _StoreSandboxSessionAdapter(pg, resolved_cipher)
        if resolved_sandbox_manager is None:
            resolved_sandbox_manager = build_sandbox_manager(
                settings.sandbox,
                environment=settings.app.environment,
                session_store=session_adapter,
            )
            owned_sandbox_manager = True
        sandbox_reaper = SandboxReaper(
            manager=resolved_sandbox_manager,
            session_store=session_adapter,
            config=RuntimeSandboxConfig.from_obj(settings.sandbox),
        )

    gc = SoftDeleteGC(
        store=pg,
        blob_store=blobs,
        vector_store=vectors,
        retention_days=settings.storage.soft_delete_retention_days,
    )
    worker = MediaWorker(
        store=pg,
        blob_store=blobs,
        vector_store=vectors,
        settings=settings,
        gc=gc,
        sandbox_reaper=sandbox_reaper,
    )
    try:
        if once:
            return await worker.run_once(run_gc=True)
        await worker.run_forever()
        return None
    finally:
        if owned_sandbox_manager and resolved_sandbox_manager is not None:
            aclose = getattr(resolved_sandbox_manager, "aclose", None)
            if callable(aclose):
                await aclose()
        if owned_qdrant and isinstance(vectors, QdrantRoomVectorStore):
            vectors.close()
        if owned_store and isinstance(pg, WorkbenchPostgresStore):
            await pg.close()


@app.command("serve-api")
def serve_api(
    host: Annotated[str | None, typer.Option("--host", help="Bind address.")] = None,
    port: Annotated[int | None, typer.Option("--port", help="Bind port.")] = None,
    reload: Annotated[bool, typer.Option("--reload", help="Enable auto-reload in dev.")] = False,
    config: Annotated[
        str | None, typer.Option("--config", help="Path to workbench.yaml or config dir.")
    ] = None,
) -> None:
    """Serve the FastAPI BFF, Search proxy, Rooms/Artifacts/Skills/MCP API, and SSE orchestrator."""
    settings = _load_and_validate(config, enforce_prod=True)
    if config is not None:
        os.environ["WORKBENCH_CONFIG_PATH"] = config
    uvicorn.run(
        "workbench.api.app:create_app",
        factory=True,
        host=host or settings.app.host,
        port=port or settings.app.port,
        reload=reload,
    )


@app.command("run-worker")
def run_worker(
    once: Annotated[bool, typer.Option("--once", help="Run one worker pass and exit.")] = False,
    config: Annotated[
        str | None, typer.Option("--config", help="Path to workbench.yaml or config dir.")
    ] = None,
) -> None:
    """Run async media/indexing worker, sandbox reaper, and soft-delete GC loop."""
    settings = _load_and_validate(config, enforce_prod=True)
    stats = asyncio.run(run_worker_service(settings, once=once))
    if stats is not None:
        typer.echo(json.dumps(stats.to_dict(), indent=2, default=str))


@app.command("migrate")
def migrate(
    config: Annotated[
        str | None, typer.Option("--config", help="Path to workbench.yaml or config dir.")
    ] = None,
    skip_qdrant: Annotated[
        bool, typer.Option("--skip-qdrant", help="Skip Qdrant collection bootstrap.")
    ] = False,
) -> None:
    """Apply Postgres DDL, bootstrap Qdrant workbench_room_artifacts, and seed Tracehound MCP."""
    settings = _load_and_validate(config, enforce_prod=False)
    try:
        summary = asyncio.run(run_migrations(settings, skip_qdrant=skip_qdrant))
    except ConfigurationError as exc:
        typer.echo(f"ERROR: {exc.message}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(json.dumps(summary, indent=2))


@app.command("rekey")
def rekey(
    target_key_id: Annotated[
        str, typer.Option("--target-key-id", help="Target encryption key ID in encryption.keys.")
    ],
    batch_size: Annotated[int, typer.Option("--batch-size", help="Rows per commit batch.")] = 200,
    config: Annotated[
        str | None, typer.Option("--config", help="Path to workbench.yaml or config dir.")
    ] = None,
) -> None:
    """Zero-downtime batch re-encryption of sessions, MCP credentials, OIDC states, sandboxes."""
    settings = _load_and_validate(config, enforce_prod=False)
    cipher = build_cipher(settings.encryption, environment=settings.app.environment)
    if target_key_id not in cipher.key_ids:
        typer.echo(
            f"ERROR: target_key_id '{target_key_id}' is not present in encryption.keys.",
            err=True,
        )
        raise typer.Exit(code=1)

    async def _run() -> dict[str, int]:
        pg = WorkbenchPostgresStore(
            settings.postgres.worker_dsn,
            min_size=1,
            max_size=4,
            connect_timeout=settings.postgres.connect_timeout_seconds,
        )
        try:
            rekeyed: dict[str, int] = await pg.rekey_all_secrets(
                cipher,
                target_key_id=target_key_id,
                batch_size=batch_size,
            )
            return rekeyed
        finally:
            await pg.close()

    counts = asyncio.run(_run())
    typer.echo(json.dumps({"target_key_id": target_key_id, "rekeyed": counts}, indent=2))


@app.command("gc")
def gc(
    once: Annotated[bool, typer.Option("--once", help="Run one GC pass and exit.")] = True,
    config: Annotated[
        str | None, typer.Option("--config", help="Path to workbench.yaml or config dir.")
    ] = None,
) -> None:
    """Run soft-delete garbage collection (S3 -> Qdrant -> Postgres) and pending upload reaper."""
    settings = _load_and_validate(config, enforce_prod=False)
    if not once:
        typer.echo("Use 'workbench run-worker' for continuous background GC.", err=True)
        raise typer.Exit(code=1)

    summary = asyncio.run(run_gc_once(settings))
    typer.echo(json.dumps(summary, indent=2, default=str))


if __name__ == "__main__":
    app()
