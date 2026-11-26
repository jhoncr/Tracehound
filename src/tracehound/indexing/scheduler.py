from __future__ import annotations

import asyncio
import signal
import time
from datetime import datetime, timezone

import structlog

from tracehound.connectors.base import BaseConnector
from tracehound.connectors.registry import build_connectors
from tracehound.core.config import Settings
from tracehound.core.observability import SYNC_DLQ_DEPTH, SYNC_LAG_SECONDS
from tracehound.indexing.pipeline import IngestionPipeline, ensure_collection_ready
from tracehound.providers.factory import build_embedding_provider, build_sparse_provider
from tracehound.storage.postgres import PostgresStateStore
from tracehound.storage.qdrant_store import QdrantStore

logger = structlog.get_logger(__name__)


def _is_source_due(
    name: str,
    now: float,
    last_run: dict[str, float],
    interval_seconds: int,
    once: bool,
) -> bool:
    if once or name not in last_run:
        return True
    return (now - last_run[name]) >= interval_seconds


async def _process_pending_sync_requests(
    state_store: PostgresStateStore,
    pipeline: IngestionPipeline,
    connectors: dict[str, BaseConnector],
    collection_name: str,
    last_run: dict[str, float],
    stop_event: asyncio.Event | None = None,
) -> int:
    """Claim and execute any queued on-demand Admin API sync requests."""
    requests = state_store.claim_pending_sync_requests()
    processed = 0
    for req in requests:
        req_id = int(req["id"])
        source_name = str(req["source_name"])
        full_backfill = bool(req.get("full_backfill", False))

        connector = connectors.get(source_name)
        if connector is None:
            state_store.complete_sync_request(
                req_id,
                status="error",
                error=f"Unknown or disabled source '{source_name}'.",
            )
            logger.warning(
                "sync_request_unknown_source",
                request_id=req_id,
                source=source_name,
            )
            processed += 1
            continue

        try:
            await pipeline.sync_source(
                connector,
                collection_name=collection_name,
                full_backfill=full_backfill,
            )
            last_run[source_name] = time.monotonic()
            state_store.complete_sync_request(req_id, status="ok")
            logger.info(
                "sync_request_completed",
                request_id=req_id,
                source=source_name,
                full_backfill=full_backfill,
            )
        except Exception as exc:
            logger.exception(
                "sync_request_failed",
                request_id=req_id,
                source=source_name,
            )
            state_store.complete_sync_request(req_id, status="error", error=str(exc))
        processed += 1
        if stop_event is not None and stop_event.is_set():
            break
    return processed


def _refresh_sync_metrics(state_store: PostgresStateStore, collection_name: str) -> None:
    try:
        statuses = state_store.list_source_statuses(collection_name)
    except Exception:
        logger.debug("sync_metrics_refresh_failed", collection=collection_name)
        return

    now = datetime.now(timezone.utc)
    for row in statuses:
        source_name = str(row["source_name"])
        dlq_count = int(row.get("dlq_count") or 0)
        SYNC_DLQ_DEPTH.labels(source=source_name).set(float(dlq_count))
        last_success = row.get("last_success_at")
        if isinstance(last_success, datetime):
            if last_success.tzinfo is None:
                last_success = last_success.replace(tzinfo=timezone.utc)
            lag = max(0.0, (now - last_success).total_seconds())
            SYNC_LAG_SECONDS.labels(source=source_name).set(lag)


async def run_worker_loop(settings: Settings, once: bool = False) -> None:
    """Poll enabled connectors and Admin sync requests using Postgres advisory locks."""
    state_store = PostgresStateStore(
        settings.storage.postgres_dsn,
        min_size=settings.storage.postgres_pool_min_size,
        max_size=settings.storage.postgres_pool_max_size,
        connect_timeout=settings.storage.postgres_connect_timeout_seconds,
    )
    qdrant = QdrantStore(settings.storage, settings.search)
    embedder = build_embedding_provider(settings.models)
    sparse = build_sparse_provider(settings.models)
    connectors = build_connectors(settings.sources)
    intervals = {s.name: s.schedule_interval_seconds for s in settings.sources if s.enabled}

    stop_event = asyncio.Event()
    registered_signals: list[signal.Signals] = []
    loop = asyncio.get_running_loop()

    def _handle_shutdown(sig_name: str) -> None:
        logger.info("worker_shutdown_requested", signal=sig_name)
        stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _handle_shutdown, sig.name)
            registered_signals.append(sig)
        except (NotImplementedError, RuntimeError):
            pass

    try:
        collection_name = ensure_collection_ready(settings, state_store, qdrant, embedder)
        pipeline = IngestionPipeline(settings, state_store, qdrant, embedder, sparse)
        last_run: dict[str, float] = {}
        poll_interval = max(1, int(settings.sync.poll_interval_seconds))

        while not stop_event.is_set():
            try:
                await _process_pending_sync_requests(
                    state_store=state_store,
                    pipeline=pipeline,
                    connectors=connectors,
                    collection_name=collection_name,
                    last_run=last_run,
                    stop_event=stop_event,
                )
            except Exception:
                logger.exception("sync_request_poll_error")

            if stop_event.is_set():
                break

            now = time.monotonic()
            for name, connector in connectors.items():
                if stop_event.is_set():
                    break
                due = _is_source_due(
                    name=name,
                    now=now,
                    last_run=last_run,
                    interval_seconds=intervals.get(name, 3600),
                    once=once,
                )
                if not due:
                    continue
                try:
                    await pipeline.sync_source(connector, collection_name=collection_name)
                except Exception:
                    logger.exception("scheduled_sync_error", source=name)
                last_run[name] = time.monotonic()

            _refresh_sync_metrics(state_store, collection_name)

            if once or stop_event.is_set():
                break

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=poll_interval)
            except asyncio.TimeoutError:
                pass
    finally:
        for sig in registered_signals:
            try:
                loop.remove_signal_handler(sig)
            except (NotImplementedError, RuntimeError):
                pass
        await embedder.close()
        qdrant.close()
        state_store.close()
        logger.info("worker_stopped")
