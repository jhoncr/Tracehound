from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import timedelta

import structlog

from tracehound.connectors.base import BaseConnector
from tracehound.core.chunker import DocumentChunker
from tracehound.core.config import Settings
from tracehound.core.models import CanonicalDocument, SyncCursor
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
    """Bootstrap Qdrant collection & alias on fresh installs; enforce fingerprint guard thereafter."""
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


class IngestionPipeline:
    """Runs incremental fetch -> hash diff -> chunk -> embed -> hardened versioned swap."""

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
        with self._state.source_lock(connector.source_name) as acquired:
            if not acquired:
                logger.info("sync_skipped_locked", source=connector.source_name)
                return stats

            cursor = None if full_backfill else self._state.get_sync_cursor(
                connector.source_name, collection_name
            )
            query_cursor = self._apply_overlap(cursor)
            latest_cursor = cursor

            try:
                for doc in connector.fetch_updates(query_cursor):
                    stats.seen += 1
                    try:
                        await self._process_document(doc, collection_name, stats)
                        latest_cursor = SyncCursor(
                            updated_at=doc.updated_at,
                            last_id=doc.external_id,
                        )
                    except Exception as exc:
                        stats.failed += 1
                        logger.exception(
                            "document_sync_failed",
                            source=connector.source_name,
                            parent_doc_id=doc.parent_doc_id,
                        )
                        self._state.record_dlq(
                            source_name=connector.source_name,
                            collection_name=collection_name,
                            parent_doc_id=doc.parent_doc_id,
                            error_message=str(exc),
                        )

                for deleted_external_id in connector.fetch_deleted_ids(query_cursor):
                    parent_doc_id = f"{connector.source_name}:{deleted_external_id}"
                    self._qdrant.delete_document(collection_name, parent_doc_id)
                    self._state.delete_document_record(collection_name, parent_doc_id)
                    stats.deleted += 1

                self._state.update_sync_state(
                    source_name=connector.source_name,
                    collection_name=collection_name,
                    cursor=latest_cursor,
                    status="ok",
                )
            except Exception as exc:
                self._state.update_sync_state(
                    source_name=connector.source_name,
                    collection_name=collection_name,
                    cursor=latest_cursor,
                    status="error",
                    error=str(exc),
                )
                raise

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

    async def _process_document(
        self,
        doc: CanonicalDocument,
        collection_name: str,
        stats: SyncStats,
    ) -> None:
        existing = self._state.get_document_record(collection_name, doc.parent_doc_id)

        if existing and existing.content_hash == doc.content_hash:
            if existing.metadata_hash == doc.metadata_hash:
                stats.skipped += 1
                return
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
            stats.metadata_only += 1
            return

        sync_version = time.time_ns() // 1_000
        chunks = self._chunker.chunk(doc)
        dense_vectors = await self._embedder.embed_documents(
            [EmbeddingInput(title=c.title, text=c.embedding_text) for c in chunks]
        )
        sparse_vectors = self._sparse.embed_documents([c.embedding_text for c in chunks])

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
        stats.indexed += 1
