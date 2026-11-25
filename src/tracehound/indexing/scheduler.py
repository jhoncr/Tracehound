from __future__ import annotations

import asyncio
import time

import structlog

from tracehound.connectors.registry import build_connectors
from tracehound.core.config import Settings
from tracehound.indexing.pipeline import IngestionPipeline, ensure_collection_ready
from tracehound.providers.openai_compat import OpenAICompatEmbeddingProvider
from tracehound.providers.sparse_bm25 import FastEmbedBM25Provider
from tracehound.storage.postgres import PostgresStateStore
from tracehound.storage.qdrant_store import QdrantStore

logger = structlog.get_logger(__name__)


async def run_worker_loop(settings: Settings, once: bool = False) -> None:
    """Poll enabled connectors on their configured schedules using Postgres advisory locks."""
    state_store = PostgresStateStore(settings.storage.postgres_dsn)
    qdrant = QdrantStore(settings.storage, settings.search)
    embedder = OpenAICompatEmbeddingProvider(settings.models.embedding)
    sparse = FastEmbedBM25Provider(settings.models.sparse.model)
    connectors = build_connectors(settings.sources)
    intervals = {s.name: s.schedule_interval_seconds for s in settings.sources if s.enabled}

    collection_name = ensure_collection_ready(settings, state_store, qdrant, embedder)
    pipeline = IngestionPipeline(settings, state_store, qdrant, embedder, sparse)
    last_run: dict[str, float] = {}

    try:
        while True:
            now = time.monotonic()
            for name, connector in connectors.items():
                due = once or (now - last_run.get(name, 0.0) >= intervals.get(name, 3600))
                if not due:
                    continue
                try:
                    await pipeline.sync_source(connector, collection_name=collection_name)
                except Exception:
                    logger.exception("scheduled_sync_error", source=name)
                last_run[name] = time.monotonic()

            if once:
                break
            await asyncio.sleep(10)
    finally:
        await embedder.close()
