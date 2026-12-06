"""Crash-safe 30-day soft-delete garbage collector (S3 -> Qdrant -> Postgres, §5.4)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

import structlog

from workbench.core.config import WorkbenchSettings
from workbench.core.models import ArtifactVersionRecord
from workbench.storage.blob_store import BlobStore, build_blob_store
from workbench.storage.postgres import InMemoryWorkbenchStore, WorkbenchPostgresStore
from workbench.storage.room_vector_store import QdrantRoomVectorStore, RoomVectorStore

logger = structlog.get_logger(__name__)

GC_ADVISORY_LOCK_KEY = "workbench_gc"


@dataclass(slots=True)
class GCStats:
    """Summary counters produced by one SoftDeleteGC pass."""

    lock_acquired: bool = True
    expired_pending_reaped: int = 0
    artifacts_deleted: int = 0
    rooms_deleted: int = 0
    objects_deleted: int = 0
    bytes_reclaimed: int = 0
    errors: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class SoftDeleteGC:
    """Advisory-locked soft-delete garbage collector enforcing S3-first deletion (§5.4).

    Ordering per expired artifact (idempotent & crash-safe):
    1. Delete all S3 objects (`raw`, `extracted.gz`, `thumb.webp`, `pending_key`).
    2. Delete Qdrant vectors for `(room_id, artifact_id)`.
    3. Hard-delete Postgres rows and decrement `rooms.storage_used_bytes`.

    If step 1 or step 2 fails, step 3 is skipped so the next GC cycle retries cleanly
    without leaking orphaned S3 objects or vectors.
    """

    def __init__(
        self,
        store: WorkbenchPostgresStore | InMemoryWorkbenchStore,
        blob_store: BlobStore,
        vector_store: RoomVectorStore,
        *,
        retention_days: int = 30,
        batch_size: int = 100,
        lock_key: str = GC_ADVISORY_LOCK_KEY,
    ) -> None:
        self._store = store
        self._blob_store = blob_store
        self._vector_store = vector_store
        self._retention_days = retention_days
        self._batch_size = batch_size
        self._lock_key = lock_key

    async def _list_all_versions_for_gc(self, artifact_id: UUID) -> list[ArtifactVersionRecord]:
        """Return ALL versions (uploaded, failed, expired, pending) for complete S3 cleanup."""
        if isinstance(self._store, InMemoryWorkbenchStore):
            return [
                v for v in self._store.artifact_versions.values() if v.artifact_id == artifact_id
            ]
        if isinstance(self._store, WorkbenchPostgresStore):
            async with self._store.connection() as conn:
                cur = await conn.execute(
                    "SELECT * FROM room_artifact_versions WHERE artifact_id = %s",
                    (artifact_id,),
                )
                rows = await cur.fetchall()
            return [ArtifactVersionRecord.model_validate(r) for r in rows]
        return await self._store.list_artifact_versions(artifact_id)

    async def _list_expired_empty_rooms(self, *, cutoff: datetime) -> list[UUID]:
        """Find soft-deleted rooms past retention with no remaining artifacts."""
        if isinstance(self._store, InMemoryWorkbenchStore):
            room_ids_with_artifacts = {a.room_id for a in self._store.artifacts.values()}
            return [
                r.id
                for r in self._store.rooms.values()
                if r.deleted_at is not None
                and r.deleted_at < cutoff
                and r.id not in room_ids_with_artifacts
            ][: self._batch_size]
        if isinstance(self._store, WorkbenchPostgresStore):
            async with self._store.connection() as conn:
                cur = await conn.execute(
                    """
                    SELECT r.id
                    FROM rooms r
                    WHERE r.deleted_at IS NOT NULL
                      AND r.deleted_at < %s
                      AND NOT EXISTS (
                          SELECT 1 FROM room_artifacts a WHERE a.room_id = r.id
                      )
                    ORDER BY r.deleted_at ASC
                    LIMIT %s
                    """,
                    (cutoff, self._batch_size),
                )
                rows = await cur.fetchall()
            return [UUID(str(row["id"])) for row in rows]
        return []

    async def _hard_delete_room(self, room_id: UUID) -> None:
        if isinstance(self._store, InMemoryWorkbenchStore):
            self._store.rooms.pop(room_id, None)
            for mk in [k for k in self._store.room_members if k[0] == room_id]:
                self._store.room_members.pop(mk, None)
            for gk in [k for k in self._store.room_group_grants if k[0] == room_id]:
                self._store.room_group_grants.pop(gk, None)
            return
        if isinstance(self._store, WorkbenchPostgresStore):
            async with self._store.connection() as conn:
                await conn.execute("DELETE FROM rooms WHERE id = %s", (room_id,))
                await conn.commit()

    async def run_once(self) -> GCStats:
        """Execute one advisory-locked GC pass (reap pending uploads + purge expired records)."""
        stats = GCStats()
        async with self._store.advisory_lock(self._lock_key) as acquired:
            if not acquired:
                stats.lock_acquired = False
                logger.info("soft_delete_gc_lock_held", lock_key=self._lock_key)
                return stats

            stats.expired_pending_reaped = await self._store.reap_expired_pending_uploads()

            eligible = await self._store.list_gc_eligible_artifacts(
                retention_days=self._retention_days,
                limit=self._batch_size,
            )

            for artifact in eligible:
                versions = await self._list_all_versions_for_gc(artifact.id)
                total_bytes = sum(v.size_bytes for v in versions if v.upload_status == "uploaded")

                # Collect all unique S3 keys across all versions.
                s3_keys: list[str] = []
                seen_keys: set[str] = set()
                for ver in versions:
                    for key in (ver.storage_key, ver.extracted_key, ver.thumb_key, ver.pending_key):
                        if key and key not in seen_keys:
                            seen_keys.add(key)
                            s3_keys.append(key)

                # Step 1: Delete S3 objects FIRST (idempotent).
                s3_ok = True
                deleted_here = 0
                for key in s3_keys:
                    try:
                        await self._blob_store.delete_object(key)
                        deleted_here += 1
                    except Exception as exc:
                        s3_ok = False
                        stats.errors += 1
                        logger.warning(
                            "gc_s3_delete_failed",
                            artifact_id=str(artifact.id),
                            room_id=str(artifact.room_id),
                            key=key,
                            error=str(exc),
                        )
                        break

                stats.objects_deleted += deleted_here
                if not s3_ok:
                    # Crash-safe: do NOT delete Qdrant or Postgres rows when S3 deletion failed.
                    continue

                # Step 2: Delete Qdrant vectors SECOND (idempotent backstop).
                try:
                    await self._vector_store.delete_artifact_vectors(artifact.room_id, artifact.id)
                except Exception as exc:
                    stats.errors += 1
                    logger.warning(
                        "gc_vector_delete_failed",
                        artifact_id=str(artifact.id),
                        room_id=str(artifact.room_id),
                        error=str(exc),
                    )
                    continue

                # Step 3: Hard-delete Postgres rows LAST.
                await self._store.hard_delete_artifact(
                    artifact.id,
                    decrement_room_bytes=total_bytes,
                )
                stats.artifacts_deleted += 1
                stats.bytes_reclaimed += total_bytes

            # Step 4: Purge expired soft-deleted rooms once all their artifacts are gone.
            cutoff = datetime.now(timezone.utc) - timedelta(days=self._retention_days)
            expired_rooms = await self._list_expired_empty_rooms(cutoff=cutoff)
            for room_id in expired_rooms:
                try:
                    await self._vector_store.delete_room_vectors(room_id)
                except Exception as exc:
                    stats.errors += 1
                    logger.warning(
                        "gc_room_vector_delete_failed",
                        room_id=str(room_id),
                        error=str(exc),
                    )
                    continue
                await self._hard_delete_room(room_id)
                stats.rooms_deleted += 1

        logger.info("soft_delete_gc_completed", **stats.to_dict())
        return stats


async def run_gc_once(
    settings: WorkbenchSettings,
    *,
    store: WorkbenchPostgresStore | InMemoryWorkbenchStore | None = None,
    blob_store: BlobStore | None = None,
    vector_store: RoomVectorStore | None = None,
) -> dict[str, Any]:
    """CLI entrypoint for `workbench gc --once` (§2.3, §5.4)."""
    owned_store = store is None
    pg: WorkbenchPostgresStore | InMemoryWorkbenchStore = store or WorkbenchPostgresStore(
        settings.postgres.worker_dsn,
        min_size=1,
        max_size=4,
        connect_timeout=settings.postgres.connect_timeout_seconds,
    )
    blobs = blob_store or build_blob_store(settings.storage)
    owned_qdrant = vector_store is None
    vectors: RoomVectorStore = vector_store or QdrantRoomVectorStore(
        settings.qdrant,
        dense_size=settings.models.embedding.dimensions,
    )

    try:
        gc = SoftDeleteGC(
            store=pg,
            blob_store=blobs,
            vector_store=vectors,
            retention_days=settings.storage.soft_delete_retention_days,
        )
        stats = await gc.run_once()
        return stats.to_dict()
    finally:
        if owned_qdrant and isinstance(vectors, QdrantRoomVectorStore):
            vectors.close()
        if owned_store and isinstance(pg, WorkbenchPostgresStore):
            await pg.close()
