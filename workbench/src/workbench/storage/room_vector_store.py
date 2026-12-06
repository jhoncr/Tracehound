from __future__ import annotations

import asyncio
import math
import re
import ssl
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from qdrant_client import QdrantClient, models

from workbench.core.config import QdrantConfig
from workbench.core.errors import ValidationError
from workbench.core.models import ArtifactChunk, RoomSearchHit

WORKBENCH_VECTOR_NAMESPACE = uuid.UUID("a4b9e6c1-8d3e-4f19-9f72-6b3e12d4019a")

DenseEmbedFn = Callable[[list[str]], Awaitable[list[list[float]]]]
SparseEmbedFn = Callable[[list[str]], Awaitable[list[tuple[list[int], list[float]]]]]

_TOKEN_RE = re.compile(r"[a-z0-9_]+")


@runtime_checkable
class RoomVectorStore(Protocol):
    """Room-isolated hybrid vector store protocol (§5.4, §10.1)."""

    async def ensure_collection(self) -> None: ...

    async def upsert_artifact_chunks(
        self,
        room_id: UUID,
        artifact_id: UUID,
        version: int,
        chunks: list[ArtifactChunk],
    ) -> None: ...

    async def delete_artifact_vectors(self, room_id: UUID, artifact_id: UUID) -> None: ...

    async def delete_room_vectors(self, room_id: UUID) -> None: ...

    async def search(
        self,
        room_id: UUID,
        query: str,
        *,
        artifact_ids: list[UUID] | None = None,
        limit: int = 8,
    ) -> list[RoomSearchHit]: ...

    async def ping(self) -> bool: ...


def point_id_for_chunk(artifact_id: UUID, version: int, chunk_index: int) -> str:
    """Deterministic UUIDv5 point ID for version-safe upserts (§5.4)."""
    return str(
        uuid.uuid5(
            WORKBENCH_VECTOR_NAMESPACE,
            f"{artifact_id}:{version}:{chunk_index}",
        )
    )


def _require_room_id(room_id: UUID | None) -> str:
    if room_id is None:
        raise ValidationError(
            "room_id is strictly required for all room vector operations.",
            code="ROOM_ID_REQUIRED",
        )
    return str(room_id)


def _build_room_filter(
    room_id: UUID,
    *,
    artifact_ids: list[UUID] | None = None,
) -> models.Filter:
    must: list[models.Condition] = [
        models.FieldCondition(
            key="room_id",
            match=models.MatchValue(value=_require_room_id(room_id)),
        )
    ]
    if artifact_ids:
        must.append(
            models.FieldCondition(
                key="artifact_id",
                match=models.MatchAny(any=[str(aid) for aid in artifact_ids]),
            )
        )
    return models.Filter(must=must)


class QdrantRoomVectorStore:
    """Qdrant-backed room-isolated hybrid vector store (`workbench_room_artifacts`, §5.4).

    - Named 'dense' vector: 768d COSINE, on_disk=True, int8 scalar quantization.
    - Named 'sparse' vector: Modifier.IDF (FastEmbed Qdrant/bm25).
    - `room_id` payload index configured with `is_tenant=True`.
    - Mandatory `room_id` filter injected on every search and delete.
    - Version-safe upsert with `wait=True` followed by stale-version deletion.
    """

    def __init__(
        self,
        config: QdrantConfig,
        *,
        dense_size: int = 768,
        client: Any | None = None,
        dense_embed_fn: DenseEmbedFn | None = None,
        sparse_embed_fn: SparseEmbedFn | None = None,
    ) -> None:
        self._config = config
        self._collection = config.collection_name
        self._dense_size = dense_size
        self._dense_embed_fn = dense_embed_fn
        self._sparse_embed_fn = sparse_embed_fn
        self._bm25_model: Any | None = None

        if client is not None:
            self._client = client
        else:
            client_kwargs: dict[str, Any] = {
                "url": config.url,
                "api_key": config.api_key or None,
                "timeout": max(1, int(math.ceil(config.timeout_seconds))),
                "prefer_grpc": config.prefer_grpc,
            }
            if config.ca_bundle_path:
                client_kwargs["verify"] = ssl.create_default_context(
                    cafile=config.ca_bundle_path
                )
            self._client = QdrantClient(**client_kwargs)

    @property
    def collection_name(self) -> str:
        return str(self._collection)

    def close(self) -> None:
        close_fn = getattr(self._client, "close", None)
        if callable(close_fn):
            close_fn()

    async def ping(self) -> bool:
        def _ping() -> bool:
            try:
                self._client.get_collections()
                return True
            except Exception:
                return False

        return await asyncio.to_thread(_ping)

    async def ensure_collection(self) -> None:
        """Create workbench_room_artifacts with int8 dense + IDF sparse + tenant room_id index."""

        def _ensure() -> None:
            if not self._client.collection_exists(self._collection):
                self._client.create_collection(
                    collection_name=self._collection,
                    vectors_config={
                        "dense": models.VectorParams(
                            size=self._dense_size,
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
                (
                    "room_id",
                    models.KeywordIndexParams(
                        type=models.KeywordIndexType.KEYWORD,
                        is_tenant=True,
                    ),
                ),
                ("artifact_id", models.PayloadSchemaType.KEYWORD),
                ("version", models.PayloadSchemaType.INTEGER),
                ("page_number", models.PayloadSchemaType.INTEGER),
                ("chunk_index", models.PayloadSchemaType.INTEGER),
            ]
            for field_name, field_schema in payload_indexes:
                self._client.create_payload_index(
                    collection_name=self._collection,
                    field_name=field_name,
                    field_schema=field_schema,
                )

        await asyncio.to_thread(_ensure)

    async def _compute_sparse(self, texts: list[str]) -> list[tuple[list[int], list[float]]]:
        if self._sparse_embed_fn is not None:
            return await self._sparse_embed_fn(texts)

        def _run_bm25() -> list[tuple[list[int], list[float]]]:
            if self._bm25_model is None:
                from fastembed import SparseTextEmbedding

                self._bm25_model = SparseTextEmbedding(model_name="Qdrant/bm25")
            out: list[tuple[list[int], list[float]]] = []
            for emb in self._bm25_model.embed(texts):
                out.append((emb.indices.tolist(), emb.values.tolist()))
            return out

        return await asyncio.to_thread(_run_bm25)

    async def upsert_artifact_chunks(
        self,
        room_id: UUID,
        artifact_id: UUID,
        version: int,
        chunks: list[ArtifactChunk],
    ) -> None:
        """Version-safe upsert (`wait=True`) followed by deletion of stale version vectors."""
        room_str = _require_room_id(room_id)
        if not chunks:
            return

        texts = [c.text for c in chunks]
        dense_vectors: list[list[float] | None] = [c.dense_vector for c in chunks]
        if any(v is None for v in dense_vectors) and self._dense_embed_fn is not None:
            computed_dense = await self._dense_embed_fn(texts)
            dense_vectors = [
                c.dense_vector if c.dense_vector is not None else d
                for c, d in zip(chunks, computed_dense, strict=True)
            ]

        sparse_vectors: list[tuple[list[int], list[float]] | None] = [
            (c.sparse_indices, c.sparse_values)
            if c.sparse_indices is not None and c.sparse_values is not None
            else None
            for c in chunks
        ]
        if any(s is None for s in sparse_vectors):
            computed_sparse = await self._compute_sparse(texts)
            sparse_vectors = [
                existing if existing is not None else comp
                for existing, comp in zip(sparse_vectors, computed_sparse, strict=True)
            ]

        points: list[models.PointStruct] = []
        for chunk, dense, sparse in zip(chunks, dense_vectors, sparse_vectors, strict=True):
            vector_map: dict[str, Any] = {}
            if dense is not None:
                vector_map["dense"] = dense
            if sparse is not None:
                vector_map["sparse"] = models.SparseVector(
                    indices=sparse[0],
                    values=sparse[1],
                )
            points.append(
                models.PointStruct(
                    id=point_id_for_chunk(artifact_id, version, chunk.chunk_index),
                    vector=vector_map,
                    payload={
                        "room_id": room_str,
                        "artifact_id": str(artifact_id),
                        "version": version,
                        "chunk_index": chunk.chunk_index,
                        "page_number": chunk.page_number,
                        "artifact_name": chunk.artifact_name,
                        "kind": chunk.kind,
                        "text": chunk.text,
                    },
                )
            )

        def _upsert_and_swap() -> None:
            self._client.upsert(collection_name=self._collection, points=points, wait=True)
            self._client.delete(
                collection_name=self._collection,
                points_selector=models.FilterSelector(
                    filter=models.Filter(
                        must=[
                            models.FieldCondition(
                                key="room_id",
                                match=models.MatchValue(value=room_str),
                            ),
                            models.FieldCondition(
                                key="artifact_id",
                                match=models.MatchValue(value=str(artifact_id)),
                            ),
                        ],
                        must_not=[
                            models.FieldCondition(
                                key="version",
                                match=models.MatchValue(value=version),
                            )
                        ],
                    )
                ),
                wait=True,
            )

        await asyncio.to_thread(_upsert_and_swap)

    async def delete_artifact_vectors(self, room_id: UUID, artifact_id: UUID) -> None:
        room_str = _require_room_id(room_id)

        def _delete() -> None:
            self._client.delete(
                collection_name=self._collection,
                points_selector=models.FilterSelector(
                    filter=models.Filter(
                        must=[
                            models.FieldCondition(
                                key="room_id",
                                match=models.MatchValue(value=room_str),
                            ),
                            models.FieldCondition(
                                key="artifact_id",
                                match=models.MatchValue(value=str(artifact_id)),
                            ),
                        ]
                    )
                ),
                wait=True,
            )

        await asyncio.to_thread(_delete)

    async def delete_room_vectors(self, room_id: UUID) -> None:
        room_str = _require_room_id(room_id)

        def _delete() -> None:
            self._client.delete(
                collection_name=self._collection,
                points_selector=models.FilterSelector(
                    filter=models.Filter(
                        must=[
                            models.FieldCondition(
                                key="room_id",
                                match=models.MatchValue(value=room_str),
                            )
                        ]
                    )
                ),
                wait=True,
            )

        await asyncio.to_thread(_delete)

    async def search(
        self,
        room_id: UUID,
        query: str,
        *,
        artifact_ids: list[UUID] | None = None,
        limit: int = 8,
        query_dense: list[float] | None = None,
        query_sparse: tuple[list[int], list[float]] | None = None,
    ) -> list[RoomSearchHit]:
        """Hybrid RRF search strictly scoped to a single room_id (§5.4)."""
        query_filter = _build_room_filter(room_id, artifact_ids=artifact_ids)

        dense_vec = query_dense
        if dense_vec is None and self._dense_embed_fn is not None:
            dense_vec = (await self._dense_embed_fn([query]))[0]

        sparse_vec = query_sparse
        if sparse_vec is None:
            sparse_vec = (await self._compute_sparse([query]))[0]

        prefetch_limit = max(limit * 4, 24)
        prefetches: list[models.Prefetch] = []
        if dense_vec is not None:
            prefetches.append(
                models.Prefetch(
                    query=dense_vec,
                    using="dense",
                    limit=prefetch_limit,
                    filter=query_filter,
                    params=models.SearchParams(
                        quantization=models.QuantizationSearchParams(
                            rescore=True,
                            oversampling=2.0,
                        )
                    ),
                )
            )
        if sparse_vec is not None:
            prefetches.append(
                models.Prefetch(
                    query=models.SparseVector(indices=sparse_vec[0], values=sparse_vec[1]),
                    using="sparse",
                    limit=prefetch_limit,
                    filter=query_filter,
                )
            )

        def _query() -> list[Any]:
            if len(prefetches) >= 2:
                res = self._client.query_points(
                    collection_name=self._collection,
                    prefetch=prefetches,
                    query=models.FusionQuery(fusion=models.Fusion.RRF),
                    query_filter=query_filter,
                    limit=limit,
                    with_payload=True,
                )
                return list(res.points)
            if dense_vec is not None:
                res = self._client.query_points(
                    collection_name=self._collection,
                    query=dense_vec,
                    using="dense",
                    query_filter=query_filter,
                    limit=limit,
                    with_payload=True,
                )
                return list(res.points)
            res = self._client.query_points(
                collection_name=self._collection,
                query=models.SparseVector(indices=sparse_vec[0], values=sparse_vec[1]),
                using="sparse",
                query_filter=query_filter,
                limit=limit,
                with_payload=True,
            )
            return list(res.points)

        points = await asyncio.to_thread(_query)
        hits: list[RoomSearchHit] = []
        for point in points:
            payload = point.payload or {}
            # Defense in depth: verify tenant room_id matches.
            if str(payload.get("room_id")) != str(room_id):
                continue
            hits.append(
                RoomSearchHit(
                    room_id=UUID(str(payload["room_id"])),
                    artifact_id=UUID(str(payload["artifact_id"])),
                    version=int(payload.get("version", 1)),
                    chunk_index=int(payload.get("chunk_index", 0)),
                    page_number=payload.get("page_number"),
                    artifact_name=str(payload.get("artifact_name", "")),
                    text=str(payload.get("text", "")),
                    score=float(point.score),
                )
            )
        return hits


class InMemoryRoomVectorStore:
    """In-memory RoomVectorStore enforcing strict room isolation and version swaps for tests."""

    def __init__(self) -> None:
        self._collection_ready = False
        self._points: dict[str, dict[str, Any]] = {}

    async def ensure_collection(self) -> None:
        self._collection_ready = True

    async def ping(self) -> bool:
        return True

    async def upsert_artifact_chunks(
        self,
        room_id: UUID,
        artifact_id: UUID,
        version: int,
        chunks: list[ArtifactChunk],
    ) -> None:
        room_str = _require_room_id(room_id)
        art_str = str(artifact_id)
        for chunk in chunks:
            pid = point_id_for_chunk(artifact_id, version, chunk.chunk_index)
            self._points[pid] = {
                "room_id": room_str,
                "artifact_id": art_str,
                "version": version,
                "chunk_index": chunk.chunk_index,
                "page_number": chunk.page_number,
                "artifact_name": chunk.artifact_name,
                "kind": chunk.kind,
                "text": chunk.text,
                "dense_vector": chunk.dense_vector,
            }
        # Delete stale versions for the same (room_id, artifact_id)
        stale_ids = [
            pid
            for pid, p in self._points.items()
            if p["room_id"] == room_str
            and p["artifact_id"] == art_str
            and p["version"] != version
        ]
        for pid in stale_ids:
            del self._points[pid]

    async def delete_artifact_vectors(self, room_id: UUID, artifact_id: UUID) -> None:
        room_str = _require_room_id(room_id)
        art_str = str(artifact_id)
        to_delete = [
            pid
            for pid, p in self._points.items()
            if p["room_id"] == room_str and p["artifact_id"] == art_str
        ]
        for pid in to_delete:
            del self._points[pid]

    async def delete_room_vectors(self, room_id: UUID) -> None:
        room_str = _require_room_id(room_id)
        to_delete = [pid for pid, p in self._points.items() if p["room_id"] == room_str]
        for pid in to_delete:
            del self._points[pid]

    async def search(
        self,
        room_id: UUID,
        query: str,
        *,
        artifact_ids: list[UUID] | None = None,
        limit: int = 8,
    ) -> list[RoomSearchHit]:
        room_str = _require_room_id(room_id)
        allowed_artifacts = {str(aid) for aid in artifact_ids} if artifact_ids else None
        q_tokens = set(_TOKEN_RE.findall(query.lower()))

        scored: list[tuple[float, dict[str, Any]]] = []
        for point in self._points.values():
            if point["room_id"] != room_str:
                continue
            if allowed_artifacts is not None and point["artifact_id"] not in allowed_artifacts:
                continue
            doc_tokens = set(_TOKEN_RE.findall(point["text"].lower()))
            overlap = len(q_tokens & doc_tokens)
            if q_tokens and overlap == 0:
                continue
            score = overlap / max(len(q_tokens), 1)
            scored.append((score, point))

        scored.sort(key=lambda item: (-item[0], item[1]["chunk_index"]))
        return [
            RoomSearchHit(
                room_id=UUID(p["room_id"]),
                artifact_id=UUID(p["artifact_id"]),
                version=int(p["version"]),
                chunk_index=int(p["chunk_index"]),
                page_number=p["page_number"],
                artifact_name=str(p["artifact_name"]),
                text=str(p["text"]),
                score=float(score),
            )
            for score, p in scored[:limit]
        ]
