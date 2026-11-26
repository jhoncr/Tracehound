from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import structlog

from tracehound.connectors.base import BaseConnector
from tracehound.connectors.registry import build_connectors
from tracehound.core.chunker import DocumentChunker
from tracehound.core.config import Settings
from tracehound.core.models import CanonicalDocument, Chunk, SyncCursor
from tracehound.core.observability import SYNC_DLQ_DEPTH, SYNC_DOCS, SYNC_LAG_SECONDS
from tracehound.providers.base import EmbeddingInput, EmbeddingProvider, SparseEmbeddingProvider
from tracehound.storage.postgres import PostgresStateStore
from tracehound.storage.qdrant_store import QdrantStore

logger = structlog.get_logger(__name__)


class EmbeddingFingerprintMismatchError(RuntimeError):
    """Raised when configured embedding model differs from active Qdrant collection."""


@dataclass
class SyncStats:
    source_name: str
    seen: int = 0
    indexed: int = 0
    metadata_only: int = 0
    skipped: int = 0
    deleted: int = 0
    failed: int = 0


def ensure_collection_ready(
    settings: Settings,
    state_store: PostgresStateStore,
    qdrant: QdrantStore,
    embedder: EmbeddingProvider,
) -> str:
    """Bootstrap Qdrant collection and alias on fresh installs; enforce fingerprint guard."""
    alias = settings.storage.qdrant_alias
    fingerprint = embedder.fingerprint()
    active = state_store.get_active_collection(alias)

    if active is None:
        collection_name = f"tracehound_emb_{fingerprint}_v1"
        qdrant.ensure_collection(collection_name, dense_size=embedder.dimensions)
        qdrant.swap_alias(collection_name, alias_name=alias)
        state_store.upsert_active_collection(
            alias_name=alias,
            collection_name=collection_name,
            embedding_fingerprint=fingerprint,
            embedding_model=embedder.model_name,
            embedding_dimensions=embedder.dimensions,
        )
        logger.info(
            "collection_bootstrapped",
            alias=alias,
            collection=collection_name,
            fingerprint=fingerprint,
        )
        return collection_name

    if active["embedding_fingerprint"] != fingerprint:
        raise EmbeddingFingerprintMismatchError(
            f"Active alias '{alias}' ({active['collection_name']}) uses embedding fingerprint "
            f"'{active['embedding_fingerprint']}', but current config produces '{fingerprint}'. "
            "Run 'tracehound reindex' to build and swap a new collection safely."
        )

    return str(active["collection_name"])


def _next_versioned_collection_name(
    fingerprint: str,
    existing_collections: list[str],
    old_collection: str | None = None,
) -> str:
    """Choose the next unused tracehound_emb_<fingerprint>_v<N> physical collection name."""
    prefix = f"tracehound_emb_{fingerprint}_v"
    pattern = re.compile(rf"^{re.escape(prefix)}(\d+)$")
    taken = set(existing_collections)
    if old_collection:
        taken.add(old_collection)

    max_version = 0
    for name in taken:
        match = pattern.match(name)
        if match:
            max_version = max(max_version, int(match.group(1)))

    candidate_version = max_version + 1
    candidate = f"{prefix}{candidate_version}"
    while candidate in taken:
        candidate_version += 1
        candidate = f"{prefix}{candidate_version}"
    return candidate


def _advance_cursor(current: SyncCursor | None, doc: CanonicalDocument) -> SyncCursor:
    if current is None or current.updated_at is None:
        return SyncCursor(updated_at=doc.updated_at, last_id=doc.external_id)
    if (doc.updated_at, doc.external_id) >= (current.updated_at, current.last_id or ""):
        return SyncCursor(updated_at=doc.updated_at, last_id=doc.external_id)
    return current


class IngestionPipeline:
    """Runs incremental fetch -> hash diff -> batched chunk/embed -> hardened versioned swap."""

    def __init__(
        self,
        settings: Settings,
        state_store: PostgresStateStore,
        qdrant: QdrantStore,
        embedder: EmbeddingProvider,
        sparse: SparseEmbeddingProvider,
    ) -> None:
        self._settings = settings
        self._state = state_store
        self._qdrant = qdrant
        self._embedder = embedder
        self._sparse = sparse
        self._chunker = DocumentChunker(settings.chunking)

    async def sync_source(
        self,
        connector: BaseConnector,
        collection_name: str,
        full_backfill: bool = False,
    ) -> SyncStats:
        stats = SyncStats(source_name=connector.source_name)
        batch_size = max(1, int(self._settings.sync.batch_size))

        with self._state.source_lock(connector.source_name) as acquired:
            if not acquired:
                logger.info("sync_skipped_locked", source=connector.source_name)
                return stats

            cursor = (
                None
                if full_backfill
                else self._state.get_sync_cursor(connector.source_name, collection_name)
            )
            query_cursor = self._apply_overlap(cursor)
            latest_cursor = cursor

            self._state.update_sync_state(
                source_name=connector.source_name,
                collection_name=collection_name,
                cursor=cursor,
                status="running",
            )

            pending_batch: list[CanonicalDocument] = []
            try:
                for doc in connector.fetch_updates(query_cursor):
                    stats.seen += 1
                    try:
                        needs_embed = self._handle_unchanged_or_metadata(
                            doc=doc,
                            source_name=connector.source_name,
                            collection_name=collection_name,
                            stats=stats,
                        )
                    except Exception as exc:
                        self._record_doc_failure(
                            source_name=connector.source_name,
                            collection_name=collection_name,
                            doc=doc,
                            exc=exc,
                            stats=stats,
                        )
                        continue

                    if not needs_embed:
                        latest_cursor = _advance_cursor(latest_cursor, doc)
                        continue

                    pending_batch.append(doc)
                    if len(pending_batch) >= batch_size:
                        succeeded = await self._flush_batch(
                            docs=pending_batch,
                            source_name=connector.source_name,
                            collection_name=collection_name,
                            stats=stats,
                        )
                        for ok_doc in succeeded:
                            latest_cursor = _advance_cursor(latest_cursor, ok_doc)
                        pending_batch.clear()

                if pending_batch:
                    succeeded = await self._flush_batch(
                        docs=pending_batch,
                        source_name=connector.source_name,
                        collection_name=collection_name,
                        stats=stats,
                    )
                    for ok_doc in succeeded:
                        latest_cursor = _advance_cursor(latest_cursor, ok_doc)
                    pending_batch.clear()

                for deleted_external_id in connector.fetch_deleted_ids(query_cursor):
                    parent_doc_id = f"{connector.source_name}:{deleted_external_id}"
                    self._qdrant.delete_document(collection_name, parent_doc_id)
                    self._state.delete_document_record(collection_name, parent_doc_id)
                    stats.deleted += 1
                    SYNC_DOCS.labels(source=connector.source_name, outcome="deleted").inc()

                self._state.update_sync_state(
                    source_name=connector.source_name,
                    collection_name=collection_name,
                    cursor=latest_cursor,
                    status="ok",
                )
                SYNC_LAG_SECONDS.labels(source=connector.source_name).set(0.0)
            except Exception as exc:
                self._state.update_sync_state(
                    source_name=connector.source_name,
                    collection_name=collection_name,
                    cursor=latest_cursor,
                    status="error",
                    error=str(exc),
                )
                raise
            finally:
                self._refresh_dlq_metric(connector.source_name, collection_name)

        logger.info("sync_completed", **stats.__dict__)
        return stats

    def _apply_overlap(self, cursor: SyncCursor | None) -> SyncCursor | None:
        if cursor is None or cursor.updated_at is None:
            return cursor
        overlap = timedelta(seconds=self._settings.sync.overlap_window_seconds)
        return SyncCursor(
            updated_at=cursor.updated_at - overlap,
            last_id="",
            extra=cursor.extra,
        )

    def _handle_unchanged_or_metadata(
        self,
        doc: CanonicalDocument,
        source_name: str,
        collection_name: str,
        stats: SyncStats,
    ) -> bool:
        """Return True if the document requires full chunking and embedding."""
        existing = self._state.get_document_record(collection_name, doc.parent_doc_id)
        if not existing or existing.content_hash != doc.content_hash:
            return True

        if existing.metadata_hash == doc.metadata_hash:
            stats.skipped += 1
            SYNC_DOCS.labels(source=source_name, outcome="skipped").inc()
            return False

        self._qdrant.update_document_payload(
            collection_name=collection_name,
            parent_doc_id=doc.parent_doc_id,
            payload_updates={
                "updated_at": doc.updated_at.isoformat(),
                "url": doc.url,
                "acl_principals": doc.acl_principals,
                "metadata": doc.metadata,
            },
        )
        self._state.upsert_document_record(
            collection_name=collection_name,
            parent_doc_id=doc.parent_doc_id,
            source_name=doc.source_type,
            content_hash=doc.content_hash,
            metadata_hash=doc.metadata_hash,
            sync_version=existing.sync_version,
            chunk_count=existing.chunk_count,
            updated_at=doc.updated_at,
        )
        self._clear_dlq_if_supported(source_name, collection_name, doc.parent_doc_id)
        stats.metadata_only += 1
        SYNC_DOCS.labels(source=source_name, outcome="metadata_only").inc()
        return False

    async def _flush_batch(
        self,
        docs: list[CanonicalDocument],
        source_name: str,
        collection_name: str,
        stats: SyncStats,
    ) -> list[CanonicalDocument]:
        """Chunk and embed a batch of documents together; fall back per-doc on batch failure."""
        chunked_docs: list[tuple[CanonicalDocument, list[Chunk]]] = []
        succeeded: list[CanonicalDocument] = []

        for doc in docs:
            try:
                chunks = self._chunker.chunk(doc)
            except Exception as exc:
                self._record_doc_failure(
                    source_name=source_name,
                    collection_name=collection_name,
                    doc=doc,
                    exc=exc,
                    stats=stats,
                )
                continue
            chunked_docs.append((doc, chunks))

        if not chunked_docs:
            return succeeded

        flat_chunks: list[Chunk] = []
        for _, chunks in chunked_docs:
            flat_chunks.extend(chunks)

        if not flat_chunks:
            for doc, _ in chunked_docs:
                try:
                    sync_version = time.time_ns() // 1_000
                    self._state.upsert_document_record(
                        collection_name=collection_name,
                        parent_doc_id=doc.parent_doc_id,
                        source_name=doc.source_type,
                        content_hash=doc.content_hash,
                        metadata_hash=doc.metadata_hash,
                        sync_version=sync_version,
                        chunk_count=0,
                        updated_at=doc.updated_at,
                    )
                    self._clear_dlq_if_supported(source_name, collection_name, doc.parent_doc_id)
                    stats.indexed += 1
                    SYNC_DOCS.labels(source=source_name, outcome="indexed").inc()
                    succeeded.append(doc)
                except Exception as exc:
                    self._record_doc_failure(
                        source_name=source_name,
                        collection_name=collection_name,
                        doc=doc,
                        exc=exc,
                        stats=stats,
                    )
            return succeeded

        try:
            dense_all = await self._embedder.embed_documents(
                [EmbeddingInput(title=c.title, text=c.embedding_text) for c in flat_chunks]
            )
            sparse_all = self._sparse.embed_documents([c.embedding_text for c in flat_chunks])
            if len(dense_all) != len(flat_chunks) or len(sparse_all) != len(flat_chunks):
                raise ValueError(
                    f"Embedding batch size mismatch: expected {len(flat_chunks)}, "
                    f"got dense={len(dense_all)}, sparse={len(sparse_all)}"
                )
        except Exception:
            logger.warning(
                "batch_embed_failed_falling_back_to_single_doc",
                source=source_name,
                batch_docs=len(chunked_docs),
                batch_chunks=len(flat_chunks),
            )
            for doc, chunks in chunked_docs:
                ok = await self._index_single_document(
                    doc=doc,
                    chunks=chunks,
                    source_name=source_name,
                    collection_name=collection_name,
                    stats=stats,
                )
                if ok:
                    succeeded.append(doc)
            return succeeded

        offset = 0
        for doc, chunks in chunked_docs:
            count = len(chunks)
            doc_dense = dense_all[offset : offset + count]
            doc_sparse = sparse_all[offset : offset + count]
            offset += count
            try:
                self._commit_indexed_document(
                    doc=doc,
                    chunks=chunks,
                    dense_vectors=doc_dense,
                    sparse_vectors=doc_sparse,
                    source_name=source_name,
                    collection_name=collection_name,
                    stats=stats,
                )
                succeeded.append(doc)
            except Exception as exc:
                self._record_doc_failure(
                    source_name=source_name,
                    collection_name=collection_name,
                    doc=doc,
                    exc=exc,
                    stats=stats,
                )

        return succeeded

    async def _index_single_document(
        self,
        doc: CanonicalDocument,
        chunks: list[Chunk],
        source_name: str,
        collection_name: str,
        stats: SyncStats,
    ) -> bool:
        try:
            dense_vectors = (
                await self._embedder.embed_documents(
                    [EmbeddingInput(title=c.title, text=c.embedding_text) for c in chunks]
                )
                if chunks
                else []
            )
            sparse_vectors = (
                self._sparse.embed_documents([c.embedding_text for c in chunks])
                if chunks
                else []
            )
            self._commit_indexed_document(
                doc=doc,
                chunks=chunks,
                dense_vectors=dense_vectors,
                sparse_vectors=sparse_vectors,
                source_name=source_name,
                collection_name=collection_name,
                stats=stats,
            )
            return True
        except Exception as exc:
            self._record_doc_failure(
                source_name=source_name,
                collection_name=collection_name,
                doc=doc,
                exc=exc,
                stats=stats,
            )
            return False

    def _commit_indexed_document(
        self,
        doc: CanonicalDocument,
        chunks: list[Chunk],
        dense_vectors: list[list[float]],
        sparse_vectors: list[Any],
        source_name: str,
        collection_name: str,
        stats: SyncStats,
    ) -> None:
        sync_version = time.time_ns() // 1_000
        if chunks:
            self._qdrant.upsert_versioned_chunks(
                collection_name=collection_name,
                chunks=chunks,
                dense_vectors=dense_vectors,
                sparse_vectors=sparse_vectors,
                sync_version=sync_version,
            )
        self._state.upsert_document_record(
            collection_name=collection_name,
            parent_doc_id=doc.parent_doc_id,
            source_name=doc.source_type,
            content_hash=doc.content_hash,
            metadata_hash=doc.metadata_hash,
            sync_version=sync_version,
            chunk_count=len(chunks),
            updated_at=doc.updated_at,
        )
        self._clear_dlq_if_supported(source_name, collection_name, doc.parent_doc_id)
        stats.indexed += 1
        SYNC_DOCS.labels(source=source_name, outcome="indexed").inc()

    def _clear_dlq_if_supported(
        self,
        source_name: str,
        collection_name: str,
        parent_doc_id: str,
    ) -> None:
        clear_fn = getattr(self._state, "clear_dlq_entry", None)
        if callable(clear_fn):
            clear_fn(source_name, collection_name, parent_doc_id)

    def _record_doc_failure(
        self,
        source_name: str,
        collection_name: str,
        doc: CanonicalDocument,
        exc: Exception,
        stats: SyncStats,
    ) -> None:
        stats.failed += 1
        SYNC_DOCS.labels(source=source_name, outcome="failed").inc()
        logger.exception(
            "document_sync_failed",
            source=source_name,
            parent_doc_id=doc.parent_doc_id,
        )
        self._state.record_dlq(
            source_name=source_name,
            collection_name=collection_name,
            parent_doc_id=doc.parent_doc_id,
            error_message=str(exc),
        )

    def _refresh_dlq_metric(self, source_name: str, collection_name: str) -> None:
        get_counts = getattr(self._state, "get_dlq_counts", None)
        if not callable(get_counts):
            return
        try:
            counts = get_counts(collection_name)
            SYNC_DLQ_DEPTH.labels(source=source_name).set(float(counts.get(source_name, 0)))
        except Exception:
            logger.debug("dlq_metric_refresh_failed", source=source_name)


async def run_blue_green_reindex(
    settings: Settings,
    state_store: PostgresStateStore,
    qdrant: QdrantStore,
    embedder: EmbeddingProvider,
    sparse: SparseEmbeddingProvider,
    swap: bool = True,
    drop_old: bool = False,
) -> dict[str, Any]:
    """Execute TRD Section 3.2 blue/green shadow backfill and optional atomic alias swap."""
    alias = settings.storage.qdrant_alias
    fingerprint = embedder.fingerprint()
    previous_active = state_store.get_active_collection(alias)
    old_collection = str(previous_active["collection_name"]) if previous_active else None

    existing_collections = qdrant.list_collections()
    new_collection = _next_versioned_collection_name(
        fingerprint=fingerprint,
        existing_collections=existing_collections,
        old_collection=old_collection,
    )

    logger.info(
        "blue_green_reindex_started",
        alias=alias,
        previous_collection=old_collection,
        new_collection=new_collection,
        embedding_model=embedder.model_name,
        fingerprint=fingerprint,
        swap=swap,
        drop_old=drop_old,
    )

    qdrant.ensure_collection(new_collection, dense_size=embedder.dimensions)
    connectors = build_connectors(settings.sources)
    pipeline = IngestionPipeline(settings, state_store, qdrant, embedder, sparse)

    source_results: dict[str, dict[str, Any]] = {}
    for name, connector in connectors.items():
        stats = await pipeline.sync_source(
            connector,
            collection_name=new_collection,
            full_backfill=True,
        )
        source_results[name] = {
            "seen": stats.seen,
            "indexed": stats.indexed,
            "metadata_only": stats.metadata_only,
            "skipped": stats.skipped,
            "deleted": stats.deleted,
            "failed": stats.failed,
        }

    point_count = qdrant.count_points(new_collection)
    swapped = False
    dropped_old = False

    if swap:
        qdrant.swap_alias(new_collection, alias_name=alias)
        state_store.upsert_active_collection(
            alias_name=alias,
            collection_name=new_collection,
            embedding_fingerprint=fingerprint,
            embedding_model=embedder.model_name,
            embedding_dimensions=embedder.dimensions,
        )
        swapped = True
        logger.info(
            "blue_green_alias_swapped",
            alias=alias,
            previous_collection=old_collection,
            new_collection=new_collection,
            point_count=point_count,
        )

        if drop_old and old_collection and old_collection != new_collection:
            qdrant.delete_collection(old_collection)
            dropped_old = True
            logger.info("blue_green_old_collection_dropped", collection=old_collection)

    return {
        "alias": alias,
        "previous_collection": old_collection,
        "new_collection": new_collection,
        "embedding_model": embedder.model_name,
        "embedding_fingerprint": fingerprint,
        "embedding_dimensions": embedder.dimensions,
        "swapped": swapped,
        "dropped_old": dropped_old,
        "point_count": point_count,
        "sources": source_results,
    }
