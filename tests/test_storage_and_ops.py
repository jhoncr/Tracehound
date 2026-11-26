from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from qdrant_client import models as qmodels
from typer.testing import CliRunner

from tracehound.cli import app as cli_app
from tracehound.connectors.base import BaseConnector
from tracehound.connectors.jira import JiraConnector
from tracehound.connectors.postgres_kb import PostgresKBConnector
from tracehound.connectors.slack import SlackConnector
from tracehound.core.config import (
    AppSection,
    AuthConfig,
    SearchConfig,
    Settings,
    SourceEntryConfig,
    StorageConfig,
    SyncConfig,
)
from tracehound.core.models import CanonicalDocument, HealthStatus, SparseVector, SyncCursor
from tracehound.core.observability import SYNC_DLQ_DEPTH, SYNC_DOCS, SYNC_LAG_SECONDS
from tracehound.indexing.pipeline import (
    IngestionPipeline,
    run_blue_green_reindex,
)
from tracehound.indexing.scheduler import _process_pending_sync_requests, run_worker_loop
from tracehound.providers.base import EmbeddingInput
from tracehound.storage.postgres import SCHEMA_SQL, DocumentRecord, PostgresStateStore
from tracehound.storage.qdrant_store import QdrantStore

runner = CliRunner()


# ---------------------------------------------------------------------------
# Helpers & Fakes
# ---------------------------------------------------------------------------


def _make_doc(
    external_id: str,
    *,
    source: str = "kb_postgres",
    title: str = "Runbook",
    content: str = "Restart service when ERR_CONN_REFUSED happens.",
    metadata: dict[str, Any] | None = None,
    updated_at: datetime | None = None,
) -> CanonicalDocument:
    return CanonicalDocument(
        parent_doc_id=f"{source}:{external_id}",
        source_type=source,
        external_id=external_id,
        title=title,
        content=content,
        updated_at=updated_at or datetime(2026, 11, 20, 12, 0, 0, tzinfo=timezone.utc),
        url=f"https://kb.internal/articles/{external_id}",
        metadata=metadata or {"component": "search"},
    )


class FakeConnector(BaseConnector):
    source_type = "fake"

    def __init__(
        self,
        source_name: str,
        docs: list[CanonicalDocument],
        deleted: list[str] | None = None,
    ) -> None:
        super().__init__(source_name, {})
        self._docs = docs
        self._deleted = deleted or []
        self.cursors_seen: list[SyncCursor | None] = []

    def fetch_updates(self, since: SyncCursor | None) -> Iterator[CanonicalDocument]:
        self.cursors_seen.append(since)
        yield from self._docs

    def fetch_deleted_ids(self, since: SyncCursor | None) -> Iterator[str]:
        yield from self._deleted

    def health_check(self) -> HealthStatus:
        return HealthStatus(ok=True, detail="ok")


class FakeEmbedder:
    def __init__(self, fail_substring: str | None = None) -> None:
        self._fail_substring = fail_substring
        self.calls: list[list[EmbeddingInput]] = []
        self.closed = False

    @property
    def dimensions(self) -> int:
        return 4

    @property
    def model_name(self) -> str:
        return "test-embed-v1"

    def fingerprint(self) -> str:
        return "test_embed_v1_4d_abcd1234"

    async def embed_documents(self, items: list[EmbeddingInput]) -> list[list[float]]:
        self.calls.append(list(items))
        if self._fail_substring:
            for item in items:
                if self._fail_substring in item.text or self._fail_substring in item.title:
                    raise RuntimeError(f"Upstream 400 bad input: {self._fail_substring}")
        return [[0.1, 0.2, 0.3, 0.4] for _ in items]

    async def embed_query(self, query: str) -> list[float]:
        return [0.1, 0.2, 0.3, 0.4]

    async def close(self) -> None:
        self.closed = True


class FakeSparse:
    def embed_documents(self, texts: list[str]) -> list[SparseVector]:
        return [SparseVector(indices=[1, 2], values=[0.5, 0.5]) for _ in texts]

    def embed_query(self, query: str) -> SparseVector:
        return SparseVector(indices=[1], values=[1.0])


class InMemoryStateStore:
    """In-memory stand-in matching PostgresStateStore contract for pipeline & reindex tests."""

    def __init__(self) -> None:
        self.active: dict[str, dict[str, Any]] = {}
        self.cursors: dict[tuple[str, str], SyncCursor | None] = {}
        self.sync_states: dict[tuple[str, str], dict[str, Any]] = {}
        self.docs: dict[tuple[str, str], DocumentRecord] = {}
        self.dlq: dict[tuple[str, str, str], str] = {}
        self.cleared_dlq: list[tuple[str, str, str]] = []
        self.pending_requests: list[dict[str, Any]] = []
        self.completed_requests: list[tuple[int, str, str | None]] = []
        self.closed = False

    def close(self) -> None:
        self.closed = True

    @contextmanager
    def source_lock(self, source_name: str) -> Iterator[bool]:
        yield True

    def get_active_collection(self, alias_name: str) -> dict[str, Any] | None:
        return self.active.get(alias_name)

    def upsert_active_collection(
        self,
        alias_name: str,
        collection_name: str,
        embedding_fingerprint: str,
        embedding_model: str,
        embedding_dimensions: int,
    ) -> None:
        self.active[alias_name] = {
            "alias_name": alias_name,
            "collection_name": collection_name,
            "embedding_fingerprint": embedding_fingerprint,
            "embedding_model": embedding_model,
            "embedding_dimensions": embedding_dimensions,
        }

    def get_sync_cursor(self, source_name: str, collection_name: str) -> SyncCursor | None:
        return self.cursors.get((source_name, collection_name))

    def update_sync_state(
        self,
        source_name: str,
        collection_name: str,
        cursor: SyncCursor | None,
        status: str,
        error: str | None = None,
    ) -> None:
        if status == "ok":
            self.cursors[(source_name, collection_name)] = cursor
        self.sync_states[(source_name, collection_name)] = {
            "status": status,
            "error": error,
            "cursor": cursor,
        }

    def get_document_record(
        self, collection_name: str, parent_doc_id: str
    ) -> DocumentRecord | None:
        return self.docs.get((collection_name, parent_doc_id))

    def upsert_document_record(
        self,
        collection_name: str,
        parent_doc_id: str,
        source_name: str,
        content_hash: str,
        metadata_hash: str,
        sync_version: int,
        chunk_count: int,
        updated_at: datetime,
    ) -> None:
        self.docs[(collection_name, parent_doc_id)] = DocumentRecord(
            content_hash=content_hash,
            metadata_hash=metadata_hash,
            sync_version=sync_version,
            chunk_count=chunk_count,
        )

    def delete_document_record(self, collection_name: str, parent_doc_id: str) -> None:
        self.docs.pop((collection_name, parent_doc_id), None)

    def record_dlq(
        self,
        source_name: str,
        collection_name: str,
        parent_doc_id: str,
        error_message: str,
    ) -> None:
        self.dlq[(source_name, collection_name, parent_doc_id)] = error_message

    def clear_dlq_entry(
        self,
        source_name: str,
        collection_name: str,
        parent_doc_id: str,
    ) -> None:
        self.cleared_dlq.append((source_name, collection_name, parent_doc_id))
        self.dlq.pop((source_name, collection_name, parent_doc_id), None)

    def get_dlq_counts(self, collection_name: str) -> dict[str, int]:
        counts: dict[str, int] = {}
        for src, coll, _ in self.dlq:
            if coll == collection_name:
                counts[src] = counts.get(src, 0) + 1
        return counts

    def claim_pending_sync_requests(self) -> list[dict[str, Any]]:
        claimed = list(self.pending_requests)
        self.pending_requests.clear()
        return claimed

    def complete_sync_request(
        self, request_id: int, status: str, error: str | None = None
    ) -> None:
        self.completed_requests.append((request_id, status, error))

    def list_source_statuses(self, collection_name: str) -> list[dict[str, Any]]:
        return []


class InMemoryQdrant:
    def __init__(self, initial_collections: list[str] | None = None) -> None:
        self.collections: dict[str, int] = {name: 0 for name in (initial_collections or [])}
        self.aliases: dict[str, str] = {}
        self.upserts: list[tuple[str, str, int]] = []
        self.payload_updates: list[tuple[str, str, dict[str, Any]]] = []
        self.deleted_docs: list[tuple[str, str]] = []
        self.deleted_collections: list[str] = []
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def list_collections(self) -> list[str]:
        return list(self.collections.keys())

    def ensure_collection(self, collection_name: str, dense_size: int) -> None:
        self.collections.setdefault(collection_name, 0)

    def swap_alias(self, collection_name: str, alias_name: str | None = None) -> None:
        self.aliases[alias_name or "tracehound_active"] = collection_name

    def delete_collection(self, collection_name: str) -> None:
        self.collections.pop(collection_name, None)
        self.deleted_collections.append(collection_name)

    def count_points(self, collection_name: str) -> int:
        return self.collections.get(collection_name, 0)

    def upsert_versioned_chunks(
        self,
        collection_name: str,
        chunks: list[Any],
        dense_vectors: list[list[float]],
        sparse_vectors: list[SparseVector],
        sync_version: int,
    ) -> None:
        self.collections[collection_name] = self.collections.get(collection_name, 0) + len(chunks)
        self.upserts.append((collection_name, chunks[0].parent_doc_id, len(chunks)))

    def update_document_payload(
        self,
        collection_name: str,
        parent_doc_id: str,
        payload_updates: dict[str, Any],
    ) -> None:
        self.payload_updates.append((collection_name, parent_doc_id, payload_updates))

    def delete_document(self, collection_name: str, parent_doc_id: str) -> None:
        self.deleted_docs.append((collection_name, parent_doc_id))


# ---------------------------------------------------------------------------
# 1. PostgresStateStore tests (lazy pooling, schema, API keys, sync queue, DLQ)
# ---------------------------------------------------------------------------


def test_postgres_state_store_lazy_pool_and_methods(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "CREATE TABLE IF NOT EXISTS api_keys" in SCHEMA_SQL
    assert "CREATE TABLE IF NOT EXISTS sync_requests" in SCHEMA_SQL

    # Constructing without a live DB must NOT initialize the pool eagerly.
    pool_calls: list[dict[str, Any]] = []
    executed_sql: list[tuple[str, Any]] = []

    class FakeCursor:
        def __init__(self, row: Any = None, rows: list[Any] | None = None, rowcount: int = 1):
            self._row = row
            self._rows = rows if rows is not None else []
            self.rowcount = rowcount

        def fetchone(self) -> Any:
            return self._row

        def fetchall(self) -> list[Any]:
            return list(self._rows)

    class FakeConn:
        def __init__(self) -> None:
            self.committed = 0

        def execute(self, query: str, params: Any = None) -> FakeCursor:
            executed_sql.append((query.strip(), params))
            q = " ".join(query.split())
            if "INSERT INTO api_keys" in q:
                return FakeCursor(row={"id": 42})
            if "SELECT id, name, is_admin, principals, revoked_at FROM api_keys" in q:
                return FakeCursor(
                    row={
                        "id": 42,
                        "name": "ci",
                        "is_admin": True,
                        "principals": ["public:internal"],
                        "revoked_at": None,
                    }
                )
            if "SELECT id, name, is_admin, principals, revoked_at, last_used_at, created_at" in q:
                return FakeCursor(rows=[{"id": 42, "name": "ci", "is_admin": True}])
            if "UPDATE api_keys SET revoked_at" in q:
                return FakeCursor(row={"id": 42})
            if "INSERT INTO sync_requests" in q:
                return FakeCursor(row={"id": 7})
            if "FOR UPDATE SKIP LOCKED" in q:
                return FakeCursor(
                    rows=[
                        {
                            "id": 7,
                            "source_name": "jira",
                            "full_backfill": True,
                            "status": "running",
                        }
                    ]
                )
            if "UPDATE sync_dlq" in q:
                return FakeCursor(rowcount=3)
            if "SELECT source_name, COUNT(*) AS cnt FROM sync_dlq" in q:
                return FakeCursor(rows=[{"source_name": "jira", "cnt": 2}])
            if "FROM sync_dlq" in q:
                return FakeCursor(
                    rows=[{"id": 1, "source_name": "jira", "parent_doc_id": "jira:ENG-1"}]
                )
            return FakeCursor()

        def commit(self) -> None:
            self.committed += 1

        def rollback(self) -> None:
            pass

    class FakePool:
        def __init__(self, **kwargs: Any) -> None:
            pool_calls.append(kwargs)
            self.closed = False
            self._conn = FakeConn()

        @contextmanager
        def connection(self) -> Iterator[FakeConn]:
            yield self._conn

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr("tracehound.storage.postgres.ConnectionPool", FakePool)

    store = PostgresStateStore(
        "postgresql://user:pass@nonexistent-host:5432/db",
        min_size=3,
        max_size=12,
        connect_timeout=7.5,
    )
    assert pool_calls == []

    key_id = store.create_api_key("ci", "hash123", is_admin=True)
    assert key_id == 42
    assert len(pool_calls) == 1
    assert pool_calls[0]["min_size"] == 3
    assert pool_calls[0]["max_size"] == 12
    assert pool_calls[0]["open"] is True
    assert pool_calls[0]["kwargs"]["connect_timeout"] == 7.5

    found = store.lookup_api_key("hash123")
    assert found is not None and found["id"] == 42 and found["is_admin"] is True
    assert any("UPDATE api_keys SET last_used_at" in q for q, _ in executed_sql)

    assert len(store.list_api_keys()) == 1
    assert store.revoke_api_key(42) is True

    req_id = store.enqueue_sync_request("jira", full_backfill=True, requested_by="admin")
    assert req_id == 7
    claimed = store.claim_pending_sync_requests()
    assert len(claimed) == 1 and claimed[0]["source_name"] == "jira"
    store.complete_sync_request(7, "ok")

    assert len(store.list_dlq("coll_v1", source_name="jira")) == 1
    assert store.retry_dlq("coll_v1", source_name="jira", parent_doc_ids=["jira:ENG-1"]) == 3
    store.clear_dlq_entry("jira", "coll_v1", "jira:ENG-1")
    assert store.get_dlq_counts("coll_v1") == {"jira": 2}

    pool_ref = store._pool
    store.close()
    assert pool_ref is not None and pool_ref.closed is True
    assert store._pool is None


# ---------------------------------------------------------------------------
# 2. QdrantStore tests (alias swap existing vs new, config kwargs, ops)
# ---------------------------------------------------------------------------


def test_qdrant_store_config_and_alias_swap(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_kwargs: dict[str, Any] = {}
    mock_client = MagicMock()

    def _fake_qdrant_client(**kwargs: Any) -> MagicMock:
        captured_kwargs.update(kwargs)
        return mock_client

    fake_ssl_ctx = object()
    monkeypatch.setattr("tracehound.storage.qdrant_store.QdrantClient", _fake_qdrant_client)
    monkeypatch.setattr(
        "tracehound.storage.qdrant_store.ssl.create_default_context",
        lambda cafile=None: fake_ssl_ctx,
    )

    storage_cfg = StorageConfig(
        qdrant_url="https://qdrant.internal:6333",
        qdrant_api_key="secret",
        qdrant_alias="tracehound_active",
        qdrant_timeout_seconds=12.5,
        qdrant_prefer_grpc=True,
        qdrant_ca_bundle_path="/etc/certs/ca.crt",
    )
    store = QdrantStore(storage_cfg, SearchConfig())

    assert captured_kwargs["timeout"] == 13
    assert captured_kwargs["prefer_grpc"] is True
    assert captured_kwargs["verify"] is fake_ssl_ctx

    # Case 1: alias does NOT exist yet -> only CreateAliasOperation
    mock_client.get_aliases.return_value = qmodels.CollectionsAliasesResponse(aliases=[])
    store.swap_alias("tracehound_emb_fp_v1")
    ops = mock_client.update_collection_aliases.call_args.kwargs["change_aliases_operations"]
    assert len(ops) == 1
    assert isinstance(ops[0], qmodels.CreateAliasOperation)
    assert ops[0].create_alias.collection_name == "tracehound_emb_fp_v1"

    # Case 2: alias ALREADY exists -> DeleteAliasOperation + CreateAliasOperation atomically
    mock_client.get_aliases.return_value = qmodels.CollectionsAliasesResponse(
        aliases=[
            qmodels.AliasDescription(
                alias_name="tracehound_active",
                collection_name="tracehound_emb_fp_v1",
            )
        ]
    )
    store.swap_alias("tracehound_emb_fp_v2")
    ops = mock_client.update_collection_aliases.call_args.kwargs["change_aliases_operations"]
    assert len(ops) == 2
    assert isinstance(ops[0], qmodels.DeleteAliasOperation)
    assert isinstance(ops[1], qmodels.CreateAliasOperation)
    assert ops[1].create_alias.collection_name == "tracehound_emb_fp_v2"

    # Helper methods: list_collections, count_points, delete_collection, close
    mock_client.get_collections.return_value = MagicMock(
        collections=[MagicMock(name="c1"), MagicMock(name="c2")]
    )
    mock_client.get_collections.return_value.collections[0].name = "coll_a"
    mock_client.get_collections.return_value.collections[1].name = "coll_b"
    assert store.list_collections() == ["coll_a", "coll_b"]

    mock_client.count.return_value = MagicMock(count=123)
    assert store.count_points("coll_a") == 123

    store.delete_collection("coll_a")
    mock_client.delete_collection.assert_called_once_with(collection_name="coll_a")

    store.close()
    mock_client.close.assert_called_once()


# ---------------------------------------------------------------------------
# 3. IngestionPipeline tests (batching, metadata fast path, DLQ fallback & clear)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pipeline_batches_embeddings_and_clears_dlq() -> None:
    settings = Settings(sync=SyncConfig(batch_size=3))
    state = InMemoryStateStore()
    qdrant = InMemoryQdrant(["coll_v1"])
    embedder = FakeEmbedder()
    sparse = FakeSparse()

    doc1 = _make_doc("KB-1", title="First")
    doc2 = _make_doc("KB-2", title="Second")
    doc3 = _make_doc("KB-3", title="Third")
    doc_unchanged = _make_doc("KB-0", title="Unchanged")
    doc_meta_only = _make_doc("KB-M", title="MetaOnly", metadata={"status": "resolved"})

    # Seed existing unchanged & metadata-changed docs and a stale DLQ entry for KB-1
    state.upsert_document_record(
        "coll_v1",
        doc_unchanged.parent_doc_id,
        "kb_postgres",
        doc_unchanged.content_hash,
        doc_unchanged.metadata_hash,
        10,
        1,
        doc_unchanged.updated_at,
    )
    state.upsert_document_record(
        "coll_v1",
        doc_meta_only.parent_doc_id,
        "kb_postgres",
        doc_meta_only.content_hash,
        "old-meta-hash",
        10,
        1,
        doc_meta_only.updated_at,
    )
    state.record_dlq("kb_postgres", "coll_v1", doc1.parent_doc_id, "previous transient error")

    connector = FakeConnector(
        "kb_postgres",
        [doc_unchanged, doc_meta_only, doc1, doc2, doc3],
        deleted=["KB-DEL"],
    )
    pipeline = IngestionPipeline(settings, state, qdrant, embedder, sparse)

    before_indexed = SYNC_DOCS.labels(source="kb_postgres", outcome="indexed")._value.get()
    stats = await pipeline.sync_source(connector, collection_name="coll_v1")

    assert stats.seen == 5
    assert stats.skipped == 1
    assert stats.metadata_only == 1
    assert stats.indexed == 3
    assert stats.deleted == 1
    assert stats.failed == 0
    # All 3 changed docs were embedded in a SINGLE batched embed_documents call!
    assert len(embedder.calls) == 1
    assert len(embedder.calls[0]) == 3
    # Stale DLQ entry for KB-1 was cleared upon successful indexing
    assert ("kb_postgres", "coll_v1", doc1.parent_doc_id) in state.cleared_dlq
    assert state.get_dlq_counts("coll_v1") == {}
    indexed_metric = SYNC_DOCS.labels(source="kb_postgres", outcome="indexed")._value.get()
    assert indexed_metric == before_indexed + 3
    assert SYNC_DLQ_DEPTH.labels(source="kb_postgres")._value.get() == 0.0
    assert SYNC_LAG_SECONDS.labels(source="kb_postgres")._value.get() == 0.0


@pytest.mark.asyncio
async def test_pipeline_batch_failure_isolates_bad_doc_to_dlq() -> None:
    settings = Settings(sync=SyncConfig(batch_size=10))
    state = InMemoryStateStore()
    qdrant = InMemoryQdrant(["coll_v1"])
    embedder = FakeEmbedder(fail_substring="POISON_TOKEN")
    sparse = FakeSparse()

    good1 = _make_doc("KB-G1", content="Normal document one.")
    bad = _make_doc("KB-BAD", content="Contains POISON_TOKEN that triggers 400.")
    good2 = _make_doc("KB-G2", content="Normal document two.")

    connector = FakeConnector("kb_postgres", [good1, bad, good2])
    pipeline = IngestionPipeline(settings, state, qdrant, embedder, sparse)

    stats = await pipeline.sync_source(connector, collection_name="coll_v1")
    assert stats.seen == 3
    assert stats.indexed == 2
    assert stats.failed == 1
    # Batch call failed, then per-doc fallback ran 3 times (1 + 3 = 4 total calls)
    assert len(embedder.calls) == 4
    assert ("kb_postgres", "coll_v1", bad.parent_doc_id) in state.dlq
    assert ("coll_v1", good1.parent_doc_id) in state.docs
    assert ("coll_v1", good2.parent_doc_id) in state.docs
    assert ("coll_v1", bad.parent_doc_id) not in state.docs
    assert SYNC_DLQ_DEPTH.labels(source="kb_postgres")._value.get() == 1.0


# ---------------------------------------------------------------------------
# 4. Blue/green reindex tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_blue_green_reindex_shadow_backfill_swap_and_drop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    embedder = FakeEmbedder()
    fp = embedder.fingerprint()
    old_coll = f"tracehound_emb_{fp}_v1"

    state = InMemoryStateStore()
    state.upsert_active_collection("tracehound_active", old_coll, fp, "old-model", 4)
    qdrant = InMemoryQdrant([old_coll])
    qdrant.aliases["tracehound_active"] = old_coll
    sparse = FakeSparse()

    settings = Settings(
        sources=[SourceEntryConfig(name="kb_postgres", type="postgres_kb", enabled=True)]
    )
    fake_conn = FakeConnector("kb_postgres", [_make_doc("KB-1"), _make_doc("KB-2")])
    monkeypatch.setattr(
        "tracehound.indexing.pipeline.build_connectors",
        lambda _sources: {"kb_postgres": fake_conn},
    )

    # First test --no-swap with drop_old=True: must NOT swap or drop old collection
    res_no_swap = await run_blue_green_reindex(
        settings=settings,
        state_store=state,
        qdrant=qdrant,
        embedder=embedder,
        sparse=sparse,
        swap=False,
        drop_old=True,
    )
    assert res_no_swap["new_collection"] == f"tracehound_emb_{fp}_v2"
    assert res_no_swap["swapped"] is False
    assert res_no_swap["dropped_old"] is False
    assert qdrant.aliases["tracehound_active"] == old_coll
    assert old_coll in qdrant.collections

    # Now run with swap=True and drop_old=True -> picks v3, swaps alias, drops old_coll (v1)
    res_swap = await run_blue_green_reindex(
        settings=settings,
        state_store=state,
        qdrant=qdrant,
        embedder=embedder,
        sparse=sparse,
        swap=True,
        drop_old=True,
    )
    assert res_swap["new_collection"] == f"tracehound_emb_{fp}_v3"
    assert res_swap["swapped"] is True
    assert res_swap["dropped_old"] is True
    assert qdrant.aliases["tracehound_active"] == f"tracehound_emb_{fp}_v3"
    active_meta = state.get_active_collection("tracehound_active")
    assert active_meta is not None
    assert active_meta["collection_name"] == f"tracehound_emb_{fp}_v3"
    assert old_coll in qdrant.deleted_collections


# ---------------------------------------------------------------------------
# 5. Scheduler tests (sync_requests queue + graceful cleanup)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scheduler_claims_sync_requests_and_closes_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = InMemoryStateStore()
    state.pending_requests = [
        {"id": 101, "source_name": "kb_postgres", "full_backfill": True},
        {"id": 102, "source_name": "missing_source", "full_backfill": False},
    ]
    qdrant = InMemoryQdrant(["coll_v1"])
    embedder = FakeEmbedder()
    sparse = FakeSparse()
    settings = Settings(
        sources=[SourceEntryConfig(name="kb_postgres", type="postgres_kb", enabled=True)]
    )
    connector = FakeConnector("kb_postgres", [_make_doc("KB-1")])
    pipeline = IngestionPipeline(settings, state, qdrant, embedder, sparse)

    last_run: dict[str, float] = {}
    processed = await _process_pending_sync_requests(
        state_store=state,
        pipeline=pipeline,
        connectors={"kb_postgres": connector},
        collection_name="coll_v1",
        last_run=last_run,
    )
    assert processed == 2
    assert connector.cursors_seen == [None]  # full_backfill=True ignored stored cursor
    assert state.completed_requests[0] == (101, "ok", None)
    assert state.completed_requests[1][0] == 102
    assert state.completed_requests[1][1] == "error"

    # Full run_worker_loop(once=True) closes embedder, qdrant, and state_store cleanly
    monkeypatch.setattr("tracehound.indexing.scheduler.PostgresStateStore", lambda *a, **kw: state)
    monkeypatch.setattr("tracehound.indexing.scheduler.QdrantStore", lambda *a, **kw: qdrant)
    monkeypatch.setattr(
        "tracehound.indexing.scheduler.build_embedding_provider",
        lambda _m: embedder,
    )
    monkeypatch.setattr("tracehound.indexing.scheduler.build_sparse_provider", lambda _m: sparse)
    monkeypatch.setattr(
        "tracehound.indexing.scheduler.build_connectors",
        lambda _s: {"kb_postgres": connector},
    )
    monkeypatch.setattr(
        "tracehound.indexing.scheduler.ensure_collection_ready",
        lambda *a, **kw: "coll_v1",
    )

    await run_worker_loop(settings, once=True)
    assert embedder.closed is True
    assert qdrant.closed is True
    assert state.closed is True


# ---------------------------------------------------------------------------
# 6. JiraConnector tests (MockTransport, auth modes, pagination, retries, health)
# ---------------------------------------------------------------------------


def test_jira_connector_pagination_retries_and_health() -> None:
    attempts = {"search_page1": 0}
    seen_requests: list[httpx.Request] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if request.url.path == "/rest/api/2/myself":
            return httpx.Response(200, json={"displayName": "Tracehound Bot"})
        if request.url.path == "/rest/api/2/search":
            start_at = int(request.url.params.get("startAt", "0"))
            if start_at == 0:
                attempts["search_page1"] += 1
                if attempts["search_page1"] == 1:
                    return httpx.Response(429, headers={"Retry-After": "1.5"})
                return httpx.Response(
                    200,
                    json={
                        "startAt": 0,
                        "maxResults": 1,
                        "total": 2,
                        "issues": [
                            {
                                "key": "ENG-101",
                                "fields": {
                                    "summary": "Redis failover timeout",
                                    "description": (
                                        "Hit error during failover.\n"
                                        "```log\nERROR ERR_REDIS_TIMEOUT at 0x00ff\n```"
                                    ),
                                    "comment": {
                                        "comments": [
                                            {
                                                "author": {"displayName": "Alice"},
                                                "created": "2026-11-20T12:10:00.000+0000",
                                                "body": (
                                                    "{code}\nTraceback (most recent call last):\n"
                                                    "  File \"app.py\", line 10\n"
                                                    "TimeoutError: timed out\n{code}"
                                                ),
                                            }
                                        ]
                                    },
                                    "created": "2026-11-20T12:00:00.000+0000",
                                    "updated": "2026-11-20T12:15:00.000+0000",
                                    "status": {"name": "Open"},
                                    "priority": {"name": "High"},
                                    "issuetype": {"name": "Bug"},
                                    "project": {"key": "ENG"},
                                    "reporter": {"displayName": "Bob"},
                                    "components": [{"name": "cache"}],
                                    "labels": ["redis", "p1"],
                                },
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "startAt": 1,
                    "maxResults": 1,
                    "total": 2,
                    "issues": [
                        {
                            "key": "ENG-102",
                            "fields": {
                                "summary": "Cloud ADF ticket",
                                "description": {
                                    "type": "doc",
                                    "content": [
                                        {
                                            "type": "paragraph",
                                            "content": [{"type": "text", "text": "ADF body text"}],
                                        }
                                    ],
                                },
                                "updated": "2026-11-20T13:00:00Z",
                                "status": {"name": "Done"},
                            },
                        }
                    ],
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    connector = JiraConnector(
        "jira",
        {
            "base_url": "https://jira.internal",
            "api_token": "pat-secret",
            "jql_filter": "project in (ENG, OPS)",
            "page_size": 1,
        },
        transport=transport,
        sleep_fn=sleeps.append,
    )

    health = connector.health_check()
    assert health.ok is True
    assert "Tracehound Bot" in health.detail

    since = SyncCursor(updated_at=datetime(2026, 11, 20, 11, 0, tzinfo=timezone.utc))
    docs = list(connector.fetch_updates(since))

    assert len(docs) == 2
    assert sleeps == [1.5]
    assert docs[0].parent_doc_id == "jira:ENG-101"
    assert docs[0].metadata["component"] == "cache"
    assert docs[0].metadata["author"] == "Bob"
    assert any("ERR_REDIS_TIMEOUT" in s for s in docs[0].log_snippets)
    assert any("TimeoutError" in s for s in docs[0].log_snippets)
    assert "ADF body text" in docs[1].content

    # Verify Bearer auth header and incremental JQL query
    search_req = [r for r in seen_requests if r.url.path == "/rest/api/2/search"][0]
    assert search_req.headers["Authorization"] == "Bearer pat-secret"
    assert 'updated >= "2026-11-20 11:00"' in search_req.url.params["jql"]

    # Verify Basic Auth when email + api_token are provided
    basic_headers: list[str] = []

    def basic_handler(request: httpx.Request) -> httpx.Response:
        basic_headers.append(request.headers.get("Authorization", ""))
        return httpx.Response(200, json={"displayName": "Cloud User"})

    cloud_connector = JiraConnector(
        "jira",
        {
            "base_url": "https://org.atlassian.net",
            "email": "bot@org.com",
            "api_token": "cloud-tok",
            "api_version": "3",
        },
        transport=httpx.MockTransport(basic_handler),
    )
    assert cloud_connector.health_check().ok is True
    expected_b64 = base64.b64encode(b"bot@org.com:cloud-tok").decode("ascii")
    assert basic_headers == [f"Basic {expected_b64}"]


# ---------------------------------------------------------------------------
# 7. SlackConnector tests (MockTransport, thread grouping, cursor pagination, retries)
# ---------------------------------------------------------------------------


def test_slack_connector_threads_pagination_retries_and_health() -> None:
    calls = {"history": 0}
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer xoxb-test"
        if request.url.path == "/api/auth.test":
            return httpx.Response(200, json={"ok": True, "team": "AcmeEng", "user": "tracehound"})

        if request.url.path == "/api/conversations.history":
            calls["history"] += 1
            if calls["history"] == 1:
                return httpx.Response(429, headers={"Retry-After": "2"})
            cursor = request.url.params.get("cursor", "")
            if not cursor:
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "messages": [
                            {
                                "ts": "1732100000.000100",
                                "user": "U1",
                                "text": (
                                    "Seeing pod crashloop on payments\n"
                                    "```\nOOMKilled exit 137\n```"
                                ),
                                "reply_count": 1,
                            }
                        ],
                        "response_metadata": {"next_cursor": "cursor-page-2"},
                    },
                )
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "messages": [
                        {
                            "ts": "1732100500.000200",
                            "user": "U3",
                            "text": "Standalone announcement",
                        }
                    ],
                    "response_metadata": {"next_cursor": ""},
                },
            )

        if request.url.path == "/api/conversations.replies":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "messages": [
                        {
                            "ts": "1732100000.000100",
                            "thread_ts": "1732100000.000100",
                            "user": "U1",
                            "text": (
                                "Seeing pod crashloop on payments\n"
                                "```\nOOMKilled exit 137\n```"
                            ),
                        },
                        {
                            "ts": "1732100120.000300",
                            "thread_ts": "1732100000.000100",
                            "user": "U2",
                            "text": "Bumped memory limit to 4Gi and issue resolved.",
                        },
                    ],
                },
            )
        return httpx.Response(404)

    connector = SlackConnector(
        "slack",
        {
            "base_url": "https://slack.com/api",
            "bot_token": "xoxb-test",
            "channel_ids": ["C01ENG"],
            "workspace_url": "https://acme.slack.com",
        },
        transport=httpx.MockTransport(handler),
        sleep_fn=sleeps.append,
    )

    health = connector.health_check()
    assert health.ok is True
    assert "AcmeEng" in health.detail

    docs = list(
        connector.fetch_updates(
            SyncCursor(updated_at=datetime(2026, 11, 20, 0, 0, tzinfo=timezone.utc))
        )
    )
    assert sleeps == [2.0]
    assert len(docs) == 2

    thread_doc = docs[0]
    assert thread_doc.parent_doc_id == "slack:C01ENG:1732100000.000100"
    assert thread_doc.url == "https://acme.slack.com/archives/C01ENG/p1732100000000100"
    assert thread_doc.metadata["channel"] == "C01ENG"
    assert thread_doc.metadata["reply_count"] == 1
    assert "U2" in thread_doc.metadata["participants"]
    assert "Bumped memory limit to 4Gi" in thread_doc.content
    assert "OOMKilled exit 137" in thread_doc.log_snippets

    assert docs[1].parent_doc_id == "slack:C01ENG:1732100500.000200"


# ---------------------------------------------------------------------------
# 8. PostgresKBConnector SQL identifier quoting & connect_timeout tests
# ---------------------------------------------------------------------------


def test_postgres_kb_connector_identifier_quoting_and_injection_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connector = PostgresKBConnector(
        "kb_postgres",
        {
            "dsn": "postgresql://ro:pw@localhost:5432/kb",
            "table": "public.kb_articles",
            "id_column": "id",
            "title_column": "title",
            "content_column": "body_markdown",
            "updated_at_column": "updated_at",
            "metadata_columns": ["component", "status"],
            "connect_timeout_seconds": 6.0,
        },
    )
    query, cols = connector._build_query()
    rendered = query.as_string()
    assert '"public"."kb_articles"' in rendered
    assert 'ORDER BY "updated_at" ASC, "id"::text ASC' in rendered
    assert cols["id_col"] == "id"

    # Reject SQL injection attempts in table or column config
    bad_table = PostgresKBConnector(
        "kb_postgres",
        {"dsn": "postgresql://x", "table": "kb_articles; DROP TABLE users;--"},
    )
    with pytest.raises(ValueError, match="Unsafe SQL identifier"):
        bad_table._build_query()

    bad_col = PostgresKBConnector(
        "kb_postgres",
        {
            "dsn": "postgresql://x",
            "table": "kb_articles",
            "metadata_columns": ["component FROM secrets --"],
        },
    )
    with pytest.raises(ValueError, match="Unsafe SQL identifier"):
        bad_col._build_query()

    # Verify connect_timeout is forwarded to psycopg.connect
    connect_calls: list[dict[str, Any]] = []

    class FakePGConn:
        def __enter__(self) -> FakePGConn:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def execute(self, _q: Any, _params: Any = None) -> MagicMock:
            cur = MagicMock()
            cur.fetchall.return_value = [
                {
                    "id": 10,
                    "title": "PG KB Entry",
                    "body_markdown": "Content body",
                    "updated_at": datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc),
                    "component": "db",
                    "status": "active",
                }
            ]
            return cur

    def fake_connect(dsn: str, **kwargs: Any) -> FakePGConn:
        connect_calls.append({"dsn": dsn, **kwargs})
        return FakePGConn()

    monkeypatch.setattr("tracehound.connectors.postgres_kb.psycopg.connect", fake_connect)
    docs = list(connector.fetch_updates(None))
    assert len(docs) == 1
    assert docs[0].parent_doc_id == "kb_postgres:10"
    assert connect_calls[0]["connect_timeout"] == 6.0
    assert connector.health_check().ok is True
    assert connect_calls[1]["connect_timeout"] == 6.0


# ---------------------------------------------------------------------------
# 9. CLI commands tests (migrate, serve-mcp, reindex, rollback, check-models, api-key)
# ---------------------------------------------------------------------------


def test_cli_migrate_warns_and_serve_mcp_uses_mcp_only_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prod_settings = Settings(
        app=AppSection(environment="production", json_logs=False),
        auth=AuthConfig(mode="none"),
    )
    state = InMemoryStateStore()
    state.migrate = MagicMock()  # type: ignore[attr-defined]
    qdrant = InMemoryQdrant()
    embedder = FakeEmbedder()

    monkeypatch.setattr("tracehound.cli.load_settings", lambda _d=None: prod_settings)
    monkeypatch.setattr("tracehound.cli._build_state_store", lambda _s: state)
    monkeypatch.setattr("tracehound.cli.QdrantStore", lambda *a, **kw: qdrant)
    monkeypatch.setattr("tracehound.cli.build_embedding_provider", lambda _m: embedder)
    monkeypatch.setattr("tracehound.cli.ensure_collection_ready", lambda *a, **kw: "coll_v1")

    res = runner.invoke(cli_app, ["migrate"])
    assert res.exit_code == 0
    assert "Migrations complete. Active collection: coll_v1" in res.stdout
    assert "WARNING:" in res.output
    assert embedder.closed is True and qdrant.closed is True and state.closed is True

    uvicorn_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(
        "tracehound.cli.uvicorn.run",
        lambda *a, **kw: uvicorn_calls.append((a, kw)),
    )
    res_mcp = runner.invoke(cli_app, ["serve-mcp", "--port", "8099"])
    assert res_mcp.exit_code == 0
    assert uvicorn_calls[0][0] == ("tracehound.api.app:create_mcp_only_app",)
    assert uvicorn_calls[0][1]["factory"] is True
    assert uvicorn_calls[0][1]["port"] == 8099


def test_cli_reindex_and_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings()
    state = InMemoryStateStore()
    qdrant = InMemoryQdrant(["tracehound_emb_test_fp_768d_v1", "tracehound_emb_test_fp_768d_v2"])
    embedder = FakeEmbedder()
    sparse = FakeSparse()

    monkeypatch.setattr("tracehound.cli.load_settings", lambda _d=None: settings)
    monkeypatch.setattr("tracehound.cli._build_state_store", lambda _s: state)
    monkeypatch.setattr("tracehound.cli.QdrantStore", lambda *a, **kw: qdrant)
    monkeypatch.setattr("tracehound.cli.build_embedding_provider", lambda _m: embedder)
    monkeypatch.setattr("tracehound.cli.build_sparse_provider", lambda _m: sparse)

    captured_reindex: dict[str, Any] = {}

    async def fake_reindex(**kwargs: Any) -> dict[str, Any]:
        captured_reindex.update(kwargs)
        return {"new_collection": "tracehound_emb_test_fp_768d_v3", "swapped": kwargs["swap"]}

    monkeypatch.setattr("tracehound.cli.run_blue_green_reindex", fake_reindex)

    res = runner.invoke(cli_app, ["reindex", "--no-swap"])
    assert res.exit_code == 0
    assert captured_reindex["swap"] is False
    assert captured_reindex["drop_old"] is False
    assert json.loads(res.stdout)["new_collection"] == "tracehound_emb_test_fp_768d_v3"

    # Rollback to existing collection succeeds and infers fingerprint + dimensions
    res_rb = runner.invoke(
        cli_app,
        ["rollback", "--collection", "tracehound_emb_test_fp_768d_v1"],
    )
    assert res_rb.exit_code == 0
    rb_data = json.loads(res_rb.stdout)
    assert rb_data["embedding_fingerprint"] == "test_fp_768d"
    assert rb_data["embedding_dimensions"] == 768
    assert qdrant.aliases["tracehound_active"] == "tracehound_emb_test_fp_768d_v1"

    # Rollback to non-existent collection exits with code 1
    res_missing = runner.invoke(cli_app, ["rollback", "--collection", "does_not_exist"])
    assert res_missing.exit_code == 1


def test_cli_check_models_ok_and_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    @dataclass(frozen=True)
    class FakeModelHealth:
        ok: bool
        provider: str
        model: str
        endpoint: str
        detail: str = ""

    class ProbedEmbedder(FakeEmbedder):
        def __init__(self, ok: bool) -> None:
            super().__init__()
            self._ok = ok

        async def health_check(self) -> FakeModelHealth:
            return FakeModelHealth(
                ok=self._ok,
                provider="openai_compatible",
                model="test-embed",
                endpoint="http://vllm:8000/v1",
                detail="ok" if self._ok else "unreachable",
            )

    settings = Settings()
    state = MagicMock()
    state.ping.return_value = True
    qdrant = MagicMock()
    qdrant.ping.return_value = True

    monkeypatch.setattr("tracehound.cli.load_settings", lambda _d=None: settings)
    monkeypatch.setattr("tracehound.cli._build_state_store", lambda _s: state)
    monkeypatch.setattr("tracehound.cli.QdrantStore", lambda *a, **kw: qdrant)
    monkeypatch.setattr("tracehound.cli.build_llm_provider", lambda _m: None)
    monkeypatch.setattr("tracehound.cli.build_reranker_provider", lambda _m: None)

    monkeypatch.setattr(
        "tracehound.cli.build_embedding_provider",
        lambda _m: ProbedEmbedder(ok=True),
    )
    res_ok = runner.invoke(cli_app, ["check-models"])
    assert res_ok.exit_code == 0
    assert json.loads(res_ok.stdout)["ok"] is True

    monkeypatch.setattr(
        "tracehound.cli.build_embedding_provider",
        lambda _m: ProbedEmbedder(ok=False),
    )
    res_fail = runner.invoke(cli_app, ["check-models"])
    assert res_fail.exit_code == 1
    assert json.loads(res_fail.stdout)["ok"] is False


def test_cli_api_key_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings()
    stored: dict[int, dict[str, Any]] = {}

    class FakeKeyStore:
        def create_api_key(
            self,
            name: str,
            key_hash: str,
            is_admin: bool = False,
            principals: list[str] | None = None,
        ) -> int:
            kid = len(stored) + 1
            stored[kid] = {
                "id": kid,
                "name": name,
                "key_hash": key_hash,
                "is_admin": is_admin,
                "principals": principals or ["public:internal"],
                "revoked_at": None,
            }
            return kid

        def list_api_keys(self) -> list[dict[str, Any]]:
            return [
                {k: v for k, v in row.items() if k != "key_hash"}
                for row in stored.values()
            ]

        def revoke_api_key(self, key_id: int) -> bool:
            if key_id not in stored or stored[key_id]["revoked_at"] is not None:
                return False
            stored[key_id]["revoked_at"] = "2026-11-25T00:00:00Z"
            return True

        def close(self) -> None:
            pass

    fake_store = FakeKeyStore()
    monkeypatch.setattr("tracehound.cli.load_settings", lambda _d=None: settings)
    monkeypatch.setattr("tracehound.cli._build_state_store", lambda _s: fake_store)

    res_create = runner.invoke(cli_app, ["api-key", "create", "--name", "ops-cli", "--admin"])
    assert res_create.exit_code == 0
    created = json.loads(res_create.stdout)
    assert created["id"] == 1
    assert created["is_admin"] is True
    assert created["token"].startswith("th_live_")
    expected_hash = hashlib.sha256(created["token"].encode("utf-8")).hexdigest()
    assert stored[1]["key_hash"] == expected_hash

    res_list = runner.invoke(cli_app, ["api-key", "list"])
    assert res_list.exit_code == 0
    listed = json.loads(res_list.stdout)
    assert len(listed) == 1 and listed[0]["name"] == "ops-cli"
    assert "key_hash" not in listed[0]

    res_revoke = runner.invoke(cli_app, ["api-key", "revoke", "1"])
    assert res_revoke.exit_code == 0
    assert "Revoked API key 1" in res_revoke.stdout

    res_revoke_again = runner.invoke(cli_app, ["api-key", "revoke", "1"])
    assert res_revoke_again.exit_code == 1
