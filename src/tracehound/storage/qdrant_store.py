from __future__ import annotations

import math
import ssl
import uuid
from datetime import datetime
from typing import Any

from qdrant_client import QdrantClient, models

from tracehound.core.config import SearchConfig, StorageConfig
from tracehound.core.models import (
    Chunk,
    MatchedSnippet,
    SearchHitGroup,
    SearchRequest,
    SparseVector,
)

_POINT_NAMESPACE = uuid.UUID("6f7f5f4e-7b2f-4c28-9214-2c2e0f679201")


class QdrantStore:
    """Manages Qdrant collections, aliases, versioned swaps, and hybrid RRF queries."""

    def __init__(self, storage_config: StorageConfig, search_config: SearchConfig) -> None:
        self._storage = storage_config
        self._search = search_config
        client_kwargs: dict[str, Any] = {
            "url": storage_config.qdrant_url,
            "api_key": storage_config.qdrant_api_key or None,
            "timeout": max(1, int(math.ceil(storage_config.qdrant_timeout_seconds))),
            "prefer_grpc": storage_config.qdrant_prefer_grpc,
        }
        if storage_config.qdrant_ca_bundle_path:
            client_kwargs["verify"] = ssl.create_default_context(
                cafile=storage_config.qdrant_ca_bundle_path
            )
        self._client = QdrantClient(**client_kwargs)

    @property
    def alias_name(self) -> str:
        return self._storage.qdrant_alias

    def close(self) -> None:
        self._client.close()

    def ping(self) -> bool:
        try:
            self._client.get_collections()
            return True
        except Exception:
            return False

    def list_collections(self) -> list[str]:
        response = self._client.get_collections()
        return [c.name for c in response.collections]

    def delete_collection(self, collection_name: str) -> None:
        self._client.delete_collection(collection_name=collection_name)

    def count_points(self, collection_name: str) -> int:
        result = self._client.count(collection_name=collection_name, exact=True)
        return int(result.count)

    def ensure_collection(self, collection_name: str, dense_size: int) -> None:
        """Create a physical collection with int8 quantization, BM25 IDF, and payload indexes."""
        if not self._client.collection_exists(collection_name):
            self._client.create_collection(
                collection_name=collection_name,
                vectors_config={
                    "dense": models.VectorParams(
                        size=dense_size,
                        distance=models.Distance.COSINE,
                        on_disk=True,
                        quantization_config=models.ScalarQuantization(
                            scalar=models.ScalarQuantizationConfig(
                                type=models.ScalarType.INT8,
                                quantile=0.99,
                                always_ram=True,
                            )
                        ),
                    )
                },
                sparse_vectors_config={
                    "sparse": models.SparseVectorParams(
                        modifier=models.Modifier.IDF,
                    )
                },
            )

        payload_indexes: list[tuple[str, Any]] = [
            ("parent_doc_id", models.PayloadSchemaType.KEYWORD),
            ("sync_version", models.PayloadSchemaType.INTEGER),
            ("source_type", models.PayloadSchemaType.KEYWORD),
            ("external_id", models.PayloadSchemaType.KEYWORD),
            ("exact_tokens", models.PayloadSchemaType.KEYWORD),
            ("acl_principals", models.PayloadSchemaType.KEYWORD),
            ("chunk_type", models.PayloadSchemaType.KEYWORD),
            ("chunk_index", models.PayloadSchemaType.INTEGER),
            ("updated_at", models.PayloadSchemaType.DATETIME),
            ("metadata.component", models.PayloadSchemaType.KEYWORD),
            ("metadata.status", models.PayloadSchemaType.KEYWORD),
            ("metadata.author", models.PayloadSchemaType.KEYWORD),
            (
                "text",
                models.TextIndexParams(
                    type=models.TextIndexType.TEXT,
                    tokenizer=models.TokenizerType.WORD,
                    lowercase=True,
                ),
            ),
        ]
        for field_name, schema in payload_indexes:
            self._client.create_payload_index(
                collection_name=collection_name,
                field_name=field_name,
                field_schema=schema,
            )

    def swap_alias(self, collection_name: str, alias_name: str | None = None) -> None:
        """Atomically point the active alias to a physical collection."""
        target_alias = alias_name or self.alias_name
        existing_aliases = self._client.get_aliases()
        alias_exists = any(
            alias.alias_name == target_alias for alias in (existing_aliases.aliases or [])
        )

        operations: list[Any] = []
        if alias_exists:
            operations.append(
                models.DeleteAliasOperation(
                    delete_alias=models.DeleteAlias(alias_name=target_alias)
                )
            )
        operations.append(
            models.CreateAliasOperation(
                create_alias=models.CreateAlias(
                    collection_name=collection_name,
                    alias_name=target_alias,
                )
            )
        )
        self._client.update_collection_aliases(change_aliases_operations=operations)

    def upsert_versioned_chunks(
        self,
        collection_name: str,
        chunks: list[Chunk],
        dense_vectors: list[list[float]],
        sparse_vectors: list[SparseVector],
        sync_version: int,
    ) -> None:
        """Upsert new versioned chunks then delete stale chunks for the same parent_doc_id."""
        if not chunks:
            return
        parent_doc_id = chunks[0].parent_doc_id
        points: list[models.PointStruct] = []
        for chunk, dense, sparse in zip(chunks, dense_vectors, sparse_vectors, strict=True):
            point_id = str(
                uuid.uuid5(
                    _POINT_NAMESPACE,
                    f"{chunk.parent_doc_id}:{sync_version}:{chunk.chunk_index}",
                )
            )
            points.append(
                models.PointStruct(
                    id=point_id,
                    vector={
                        "dense": dense,
                        "sparse": models.SparseVector(
                            indices=sparse.indices,
                            values=sparse.values,
                        ),
                    },
                    payload={
                        "parent_doc_id": chunk.parent_doc_id,
                        "sync_version": sync_version,
                        "source_type": chunk.source_type,
                        "external_id": chunk.external_id,
                        "title": chunk.title,
                        "chunk_index": chunk.chunk_index,
                        "total_chunks": chunk.total_chunks,
                        "chunk_type": chunk.chunk_type,
                        "text": chunk.text,
                        "exact_tokens": chunk.exact_tokens,
                        "updated_at": chunk.updated_at.isoformat(),
                        "url": chunk.url,
                        "acl_principals": chunk.acl_principals,
                        "metadata": chunk.metadata,
                    },
                )
            )

        self._client.upsert(collection_name=collection_name, points=points, wait=True)
        self.delete_stale_chunks(collection_name, parent_doc_id, keep_sync_version=sync_version)

    def delete_stale_chunks(
        self,
        collection_name: str,
        parent_doc_id: str,
        keep_sync_version: int,
    ) -> None:
        self._client.delete(
            collection_name=collection_name,
            points_selector=models.FilterSelector(
                filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="parent_doc_id",
                            match=models.MatchValue(value=parent_doc_id),
                        )
                    ],
                    must_not=[
                        models.FieldCondition(
                            key="sync_version",
                            match=models.MatchValue(value=keep_sync_version),
                        )
                    ],
                )
            ),
            wait=True,
        )

    def delete_document(self, collection_name: str, parent_doc_id: str) -> None:
        self._client.delete(
            collection_name=collection_name,
            points_selector=models.FilterSelector(
                filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="parent_doc_id",
                            match=models.MatchValue(value=parent_doc_id),
                        )
                    ]
                )
            ),
            wait=True,
        )

    def update_document_payload(
        self,
        collection_name: str,
        parent_doc_id: str,
        payload_updates: dict[str, Any],
    ) -> None:
        """Metadata-only fast path: updates payload without re-embedding vectors."""
        self._client.set_payload(
            collection_name=collection_name,
            payload=payload_updates,
            points=models.Filter(
                must=[
                    models.FieldCondition(
                        key="parent_doc_id",
                        match=models.MatchValue(value=parent_doc_id),
                    )
                ]
            ),
            wait=True,
        )

    def _build_filter(
        self,
        request: SearchRequest,
        acl_principals: list[str] | None,
    ) -> models.Filter | None:
        must: list[models.Condition] = []

        if acl_principals:
            must.append(
                models.FieldCondition(
                    key="acl_principals",
                    match=models.MatchAny(any=acl_principals),
                )
            )

        if request.source_types:
            must.append(
                models.FieldCondition(
                    key="source_type",
                    match=models.MatchAny(any=request.source_types),
                )
            )

        if request.date_from or request.date_to:
            must.append(
                models.FieldCondition(
                    key="updated_at",
                    range=models.DatetimeRange(
                        gte=request.date_from,
                        lte=request.date_to,
                    ),
                )
            )

        for key, value in request.filters.items():
            payload_key = key if key.startswith("metadata.") else f"metadata.{key}"
            if isinstance(value, list):
                must.append(
                    models.FieldCondition(key=payload_key, match=models.MatchAny(any=value))
                )
            else:
                must.append(
                    models.FieldCondition(key=payload_key, match=models.MatchValue(value=value))
                )

        return models.Filter(must=must) if must else None

    def hybrid_search(
        self,
        request: SearchRequest,
        dense_vector: list[float],
        sparse_vector: SparseVector,
        exact_tokens: list[str],
        acl_principals: list[str] | None = None,
        collection_name: str | None = None,
    ) -> list[SearchHitGroup]:
        target = collection_name or self.alias_name
        query_filter = self._build_filter(request, acl_principals)

        prefetches: list[models.Prefetch] = [
            models.Prefetch(
                query=dense_vector,
                using="dense",
                limit=self._search.prefetch_limit,
                filter=query_filter,
                params=models.SearchParams(
                    quantization=models.QuantizationSearchParams(
                        rescore=self._search.dense_rescore,
                        oversampling=self._search.dense_oversampling,
                    )
                ),
            ),
            models.Prefetch(
                query=models.SparseVector(
                    indices=sparse_vector.indices,
                    values=sparse_vector.values,
                ),
                using="sparse",
                limit=self._search.prefetch_limit,
                filter=query_filter,
            ),
        ]

        # Exact error-code / ticket-ID boost branch so stemmers never bury exact matches.
        if exact_tokens:
            exact_conditions: list[models.Condition] = []
            if query_filter and query_filter.must:
                if isinstance(query_filter.must, list):
                    exact_conditions.extend(query_filter.must)
                else:
                    exact_conditions.append(query_filter.must)
            exact_conditions.append(
                models.FieldCondition(
                    key="exact_tokens",
                    match=models.MatchAny(any=exact_tokens),
                )
            )
            prefetches.append(
                models.Prefetch(
                    query=dense_vector,
                    using="dense",
                    limit=min(25, self._search.prefetch_limit),
                    filter=models.Filter(must=exact_conditions),
                )
            )

        if request.group_by_doc:
            grouped = self._client.query_points_groups(
                collection_name=target,
                prefetch=prefetches,
                query=models.FusionQuery(fusion=models.Fusion.RRF),
                group_by="parent_doc_id",
                limit=request.limit,
                group_size=request.group_size,
                with_payload=True,
            )
            return [self._group_to_hit(group.hits) for group in grouped.groups if group.hits]

        flat = self._client.query_points(
            collection_name=target,
            prefetch=prefetches,
            query=models.FusionQuery(fusion=models.Fusion.RRF),
            limit=request.limit,
            with_payload=True,
        )
        return [self._group_to_hit([point]) for point in flat.points]

    def get_document_chunks(
        self,
        parent_doc_id: str,
        chunk_index: int | None = None,
        window: int = 2,
        acl_principals: list[str] | None = None,
        collection_name: str | None = None,
    ) -> list[dict[str, Any]]:
        target = collection_name or self.alias_name
        must: list[models.Condition] = [
            models.FieldCondition(
                key="parent_doc_id",
                match=models.MatchValue(value=parent_doc_id),
            )
        ]
        if acl_principals:
            must.append(
                models.FieldCondition(
                    key="acl_principals",
                    match=models.MatchAny(any=acl_principals),
                )
            )
        if chunk_index is not None:
            must.append(
                models.FieldCondition(
                    key="chunk_index",
                    range=models.Range(
                        gte=max(0, chunk_index - window),
                        lte=chunk_index + window,
                    ),
                )
            )

        points, _ = self._client.scroll(
            collection_name=target,
            scroll_filter=models.Filter(must=must),
            limit=100,
            with_payload=True,
            with_vectors=False,
        )
        payloads = [p.payload for p in points if p.payload]
        payloads.sort(key=lambda p: int(p.get("chunk_index", 0)))
        return payloads

    @staticmethod
    def _group_to_hit(hits: list[models.ScoredPoint]) -> SearchHitGroup:
        top = hits[0]
        payload = top.payload or {}
        updated_raw = payload.get("updated_at")
        updated_at = (
            datetime.fromisoformat(updated_raw)
            if isinstance(updated_raw, str)
            else datetime.now()
        )
        snippets = [
            MatchedSnippet(
                chunk_index=int((h.payload or {}).get("chunk_index", 0)),
                total_chunks=int((h.payload or {}).get("total_chunks", 1)),
                chunk_type=(h.payload or {}).get("chunk_type", "prose"),
                text=str((h.payload or {}).get("text", "")),
                score=float(h.score),
            )
            for h in hits
        ]
        return SearchHitGroup(
            parent_doc_id=str(payload.get("parent_doc_id", "")),
            source_type=str(payload.get("source_type", "")),
            external_id=str(payload.get("external_id", "")),
            title=str(payload.get("title", "")),
            url=str(payload.get("url", "")),
            updated_at=updated_at,
            score=float(top.score),
            metadata=dict(payload.get("metadata", {})),
            snippets=snippets,
        )
