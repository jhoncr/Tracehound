"""Async media & indexing job worker (`FOR UPDATE SKIP LOCKED`, retries/DLQ, reaper, GC)."""

from __future__ import annotations

import asyncio
import os
import socket
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

import structlog

from workbench.core.config import WorkbenchSettings
from workbench.core.models import JobType, ProcessingJobRecord
from workbench.core.observability import JOB_DLQ_DEPTH, JOB_QUEUE_LAG_SECONDS
from workbench.media.gc import SoftDeleteGC
from workbench.media.image_processor import process_image_async
from workbench.media.pdf_extractor import extract_pdf_async
from workbench.media.text_indexer import prepare_text_artifact_for_indexing
from workbench.storage.blob_store import BlobStore, build_blob_store
from workbench.storage.postgres import InMemoryWorkbenchStore, WorkbenchPostgresStore
from workbench.storage.room_vector_store import QdrantRoomVectorStore, RoomVectorStore

logger = structlog.get_logger(__name__)

ALL_JOB_TYPES: tuple[JobType, ...] = (
    "extract_pdf",
    "generate_thumb",
    "index_text",
    "delete_vectors",
)


def default_worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}"


def artifact_extracted_key(room_id: UUID, artifact_id: UUID, version: int) -> str:
    return f"rooms/{room_id}/artifacts/{artifact_id}/v{version}/extracted.gz"


def artifact_thumb_key(room_id: UUID, artifact_id: UUID, version: int) -> str:
    return f"rooms/{room_id}/artifacts/{artifact_id}/v{version}/thumb.webp"


@dataclass(slots=True)
class WorkerPassStats:
    """Summary counters for a single worker poll/drain pass."""

    jobs_claimed: int = 0
    jobs_completed: int = 0
    jobs_failed: int = 0
    stale_leases_reclaimed: int = 0
    expired_uploads_reaped: int = 0
    gc_artifacts_deleted: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class MediaWorker:
    """Async background worker polling `artifact_processing_jobs` via SKIP LOCKED (§5.3, §9.2)."""

    def __init__(
        self,
        store: WorkbenchPostgresStore | InMemoryWorkbenchStore,
        blob_store: BlobStore,
        vector_store: RoomVectorStore,
        settings: WorkbenchSettings,
        *,
        worker_id: str | None = None,
        lease_seconds: int = 300,
        poll_interval_seconds: float = 1.0,
        maintenance_interval_seconds: float = 60.0,
        gc_interval_seconds: float = 3600.0,
        gc: SoftDeleteGC | None = None,
        sandbox_reaper: Any | None = None,
        pdf_timeout_seconds: float = 60.0,
        pdf_max_pages: int = 500,
    ) -> None:
        self._store = store
        self._blob_store = blob_store
        self._vector_store = vector_store
        self._settings = settings
        self._worker_id = worker_id or default_worker_id()
        self._lease_seconds = lease_seconds
        self._poll_interval = poll_interval_seconds
        self._maintenance_interval = maintenance_interval_seconds
        self._gc_interval = gc_interval_seconds
        self._gc = gc or SoftDeleteGC(
            store=store,
            blob_store=blob_store,
            vector_store=vector_store,
            retention_days=settings.storage.soft_delete_retention_days,
        )
        self._sandbox_reaper = sandbox_reaper
        self._pdf_timeout_seconds = pdf_timeout_seconds
        self._pdf_max_pages = pdf_max_pages
        self._stop_event = asyncio.Event()

    @property
    def worker_id(self) -> str:
        return self._worker_id

    def stop(self) -> None:
        """Signal the worker loop to exit cleanly after the current job."""
        self._stop_event.set()

    async def process_next_job(self) -> bool:
        """Claim and execute at most one ready job. Returns True if a job was claimed."""
        job = await self._store.claim_next_processing_job(
            self._worker_id,
            lease_seconds=self._lease_seconds,
        )
        if job is None:
            return False

        logger.info(
            "processing_job_claimed",
            job_id=job.id,
            job_type=job.job_type,
            room_id=str(job.room_id),
            artifact_id=str(job.artifact_id),
            attempt=job.attempts,
            max_attempts=job.max_attempts,
            worker_id=self._worker_id,
        )
        try:
            await self._dispatch_job(job)
        except Exception as exc:
            logger.warning(
                "processing_job_failed",
                job_id=job.id,
                job_type=job.job_type,
                attempt=job.attempts,
                max_attempts=job.max_attempts,
                error=str(exc),
            )
            await self._store.fail_processing_job(job.id, str(exc))
            if job.attempts >= job.max_attempts and job.artifact_version_id is not None:
                await self._store.update_artifact_version_processing(
                    job.artifact_version_id,
                    processing_status="failed",
                )
            await self.update_queue_metrics()
            raise

        await self._store.complete_processing_job(job.id)
        logger.info(
            "processing_job_completed",
            job_id=job.id,
            job_type=job.job_type,
            artifact_id=str(job.artifact_id),
        )
        await self.update_queue_metrics()
        return True

    async def _dispatch_job(self, job: ProcessingJobRecord) -> None:
        if job.job_type == "extract_pdf":
            await self._handle_extract_pdf(job)
        elif job.job_type == "generate_thumb":
            await self._handle_generate_thumb(job)
        elif job.job_type == "index_text":
            await self._handle_index_text(job)
        elif job.job_type == "delete_vectors":
            await self._handle_delete_vectors(job)
        else:  # pragma: no cover - guarded by DB CHECK constraint
            raise ValueError(f"Unsupported job_type: {job.job_type}")

    async def _load_active_artifact_and_version(
        self, job: ProcessingJobRecord
    ) -> tuple[Any, Any] | None:
        artifact = await self._store.get_artifact(job.artifact_id)
        if artifact is None:
            return None
        if job.artifact_version_id is None:
            return None
        version = await self._store.get_artifact_version_by_id(job.artifact_version_id)
        if version is None or version.upload_status != "uploaded" or not version.storage_key:
            return None
        return artifact, version

    async def _handle_extract_pdf(self, job: ProcessingJobRecord) -> None:
        loaded = await self._load_active_artifact_and_version(job)
        if loaded is None:
            return
        artifact, version = loaded

        await self._store.update_artifact_version_processing(
            version.id,
            processing_status="processing",
        )
        raw_pdf = await self._blob_store.get_bytes(
            version.storage_key,
            max_bytes=self._settings.storage.max_pdf_bytes,
        )
        extracted = await extract_pdf_async(
            raw_pdf,
            artifact_name=artifact.name,
            timeout_seconds=self._pdf_timeout_seconds,
            max_pages=self._pdf_max_pages,
        )

        ext_key = artifact_extracted_key(artifact.room_id, artifact.id, version.version)
        await self._blob_store.put_bytes(
            ext_key,
            extracted.extracted_gzip_bytes,
            content_type="application/gzip",
        )
        if extracted.chunks:
            await self._vector_store.upsert_artifact_chunks(
                artifact.room_id,
                artifact.id,
                version.version,
                extracted.chunks,
            )

        await self._store.update_artifact_version_processing(
            version.id,
            processing_status="ready",
            extracted_key=ext_key,
            page_count=extracted.page_count,
            extraction_truncated=extracted.extraction_truncated,
            search_text=extracted.fts_text,
        )

    async def _handle_generate_thumb(self, job: ProcessingJobRecord) -> None:
        loaded = await self._load_active_artifact_and_version(job)
        if loaded is None:
            return
        artifact, version = loaded

        await self._store.update_artifact_version_processing(
            version.id,
            processing_status="processing",
        )
        raw_img = await self._blob_store.get_bytes(
            version.storage_key,
            max_bytes=self._settings.storage.max_image_bytes,
        )
        processed = await process_image_async(raw_img)
        t_key = artifact_thumb_key(artifact.room_id, artifact.id, version.version)
        await self._blob_store.put_bytes(
            t_key,
            processed.thumb_bytes,
            content_type=processed.thumb_content_type,
        )
        await self._store.update_artifact_version_processing(
            version.id,
            processing_status="ready",
            thumb_key=t_key,
        )

    async def _handle_index_text(self, job: ProcessingJobRecord) -> None:
        loaded = await self._load_active_artifact_and_version(job)
        if loaded is None:
            return
        artifact, version = loaded

        await self._store.update_artifact_version_processing(
            version.id,
            processing_status="processing",
        )
        raw_bytes = await self._blob_store.get_bytes(
            version.storage_key,
            max_bytes=self._settings.storage.max_text_bytes,
        )
        indexed = prepare_text_artifact_for_indexing(
            raw_bytes,
            artifact_name=artifact.name,
            kind=artifact.kind,
        )
        if indexed.chunks:
            await self._vector_store.upsert_artifact_chunks(
                artifact.room_id,
                artifact.id,
                version.version,
                indexed.chunks,
            )

        await self._store.update_artifact_version_processing(
            version.id,
            processing_status="ready",
            search_text=indexed.fts_text,
        )

    async def _handle_delete_vectors(self, job: ProcessingJobRecord) -> None:
        await self._vector_store.delete_artifact_vectors(job.room_id, job.artifact_id)
        room = await self._store.get_room(job.room_id, include_deleted=True)
        if room is not None and room.deleted_at is not None:
            await self._vector_store.delete_room_vectors(job.room_id)

    async def update_queue_metrics(self) -> None:
        """Refresh Prometheus JOB_QUEUE_LAG_SECONDS and JOB_DLQ_DEPTH gauges (§10.4)."""
        now = datetime.now(timezone.utc)
        lag_by_type: dict[str, float] = {jt: 0.0 for jt in ALL_JOB_TYPES}
        dlq_by_type: dict[str, int] = {jt: 0 for jt in ALL_JOB_TYPES}

        if isinstance(self._store, InMemoryWorkbenchStore):
            for job in self._store.jobs.values():
                if job.status == "queued" and job.run_after <= now:
                    age = max(0.0, (now - job.run_after).total_seconds())
                    lag_by_type[job.job_type] = max(lag_by_type.get(job.job_type, 0.0), age)
                elif job.status == "dead_letter":
                    dlq_by_type[job.job_type] = dlq_by_type.get(job.job_type, 0) + 1
        elif isinstance(self._store, WorkbenchPostgresStore):
            async with self._store.connection() as conn:
                cur_lag = await conn.execute(
                    """
                    SELECT job_type,
                           EXTRACT(EPOCH FROM (now() - MIN(run_after))) AS max_lag_seconds
                    FROM artifact_processing_jobs
                    WHERE status = 'queued' AND run_after <= now()
                    GROUP BY job_type
                    """
                )
                for row in await cur_lag.fetchall():
                    jt = str(row["job_type"])
                    lag_by_type[jt] = max(0.0, float(row["max_lag_seconds"] or 0.0))

                cur_dlq = await conn.execute(
                    """
                    SELECT job_type, COUNT(*) AS cnt
                    FROM artifact_processing_jobs
                    WHERE status = 'dead_letter'
                    GROUP BY job_type
                    """
                )
                for row in await cur_dlq.fetchall():
                    jt = str(row["job_type"])
                    dlq_by_type[jt] = int(row["cnt"] or 0)

        for jt in ALL_JOB_TYPES:
            JOB_QUEUE_LAG_SECONDS.labels(job_type=jt).set(lag_by_type.get(jt, 0.0))
            JOB_DLQ_DEPTH.labels(job_type=jt).set(dlq_by_type.get(jt, 0))

    async def run_maintenance(self, *, run_gc: bool = False) -> tuple[int, int, int]:
        """Reclaim stale leases, reap expired pending uploads, and optionally run GC."""
        reclaimed = await self._store.reclaim_stale_processing_jobs()
        expired_reaped = await self._store.reap_expired_pending_uploads()
        gc_deleted = 0

        if self._sandbox_reaper is not None:
            try:
                await self._sandbox_reaper.run_once()
            except Exception as exc:
                logger.warning("sandbox_reaper_pass_failed", error=str(exc))

        if run_gc:
            gc_stats = await self._gc.run_once()
            gc_deleted = gc_stats.artifacts_deleted

        await self.update_queue_metrics()
        return reclaimed, expired_reaped, gc_deleted

    async def run_once(self, *, max_jobs: int = 100, run_gc: bool = False) -> WorkerPassStats:
        """Run one maintenance pass and drain up to `max_jobs` ready jobs."""
        stats = WorkerPassStats()
        reclaimed, reaped, gc_deleted = await self.run_maintenance(run_gc=run_gc)
        stats.stale_leases_reclaimed = reclaimed
        stats.expired_uploads_reaped = reaped
        stats.gc_artifacts_deleted = gc_deleted

        for _ in range(max_jobs):
            try:
                claimed = await self.process_next_job()
            except Exception:
                stats.jobs_claimed += 1
                stats.jobs_failed += 1
                continue
            if not claimed:
                break
            stats.jobs_claimed += 1
            stats.jobs_completed += 1

        return stats

    async def run_forever(self) -> None:
        """Continuous worker polling loop with periodic lease reclaim, upload reaper, and GC."""
        last_maintenance = 0.0
        last_gc = 0.0
        logger.info("media_worker_started", worker_id=self._worker_id)

        while not self._stop_event.is_set():
            now_mono = time.monotonic()
            if now_mono - last_maintenance >= self._maintenance_interval:
                due_gc = (now_mono - last_gc) >= self._gc_interval
                try:
                    await self.run_maintenance(run_gc=due_gc)
                except Exception as exc:
                    logger.warning("worker_maintenance_failed", error=str(exc))
                last_maintenance = now_mono
                if due_gc:
                    last_gc = now_mono

            try:
                claimed = await self.process_next_job()
            except Exception:
                claimed = True  # Continue polling immediately for other jobs

            if not claimed:
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self._poll_interval)
                except asyncio.TimeoutError:
                    pass

        logger.info("media_worker_stopped", worker_id=self._worker_id)


async def run_worker_loop(
    settings: WorkbenchSettings,
    *,
    once: bool = False,
) -> WorkerPassStats | None:
    """CLI entrypoint called by `workbench run-worker` (§2.3)."""
    store = WorkbenchPostgresStore(
        settings.postgres.worker_dsn,
        min_size=1,
        max_size=8,
        connect_timeout=settings.postgres.connect_timeout_seconds,
    )
    blob_store = build_blob_store(settings.storage)
    vector_store = QdrantRoomVectorStore(
        settings.qdrant,
        dense_size=settings.models.embedding.dimensions,
    )
    worker = MediaWorker(
        store=store,
        blob_store=blob_store,
        vector_store=vector_store,
        settings=settings,
    )
    try:
        if once:
            return await worker.run_once(run_gc=True)
        await worker.run_forever()
        return None
    finally:
        vector_store.close()
        await store.close()
