from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from tracehound.core.models import SyncCursor

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS collection_metadata (
    alias_name TEXT PRIMARY KEY,
    collection_name TEXT NOT NULL,
    embedding_fingerprint TEXT NOT NULL,
    embedding_model TEXT NOT NULL,
    embedding_dimensions INTEGER NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS sync_state (
    source_name TEXT NOT NULL,
    collection_name TEXT NOT NULL,
    last_cursor JSONB NOT NULL DEFAULT '{}'::jsonb,
    last_run_status TEXT NOT NULL DEFAULT 'never',
    last_error TEXT,
    last_success_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (source_name, collection_name)
);

CREATE TABLE IF NOT EXISTS document_registry (
    collection_name TEXT NOT NULL,
    parent_doc_id TEXT NOT NULL,
    source_name TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    metadata_hash TEXT NOT NULL,
    sync_version BIGINT NOT NULL,
    chunk_count INTEGER NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    indexed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (collection_name, parent_doc_id)
);

CREATE INDEX IF NOT EXISTS idx_doc_registry_source
    ON document_registry (collection_name, source_name);

CREATE TABLE IF NOT EXISTS sync_dlq (
    id BIGSERIAL PRIMARY KEY,
    source_name TEXT NOT NULL,
    collection_name TEXT NOT NULL,
    parent_doc_id TEXT NOT NULL,
    error_message TEXT NOT NULL,
    retry_count INTEGER NOT NULL DEFAULT 1,
    next_retry_at TIMESTAMPTZ NOT NULL DEFAULT NOW() + INTERVAL '5 minutes',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (source_name, collection_name, parent_doc_id)
);

CREATE TABLE IF NOT EXISTS search_feedback (
    id BIGSERIAL PRIMARY KEY,
    query TEXT NOT NULL,
    parent_doc_id TEXT,
    signal TEXT NOT NULL,
    subject TEXT,
    comment TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS api_keys (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    is_admin BOOLEAN NOT NULL DEFAULT FALSE,
    principals JSONB NOT NULL DEFAULT '["public:internal"]'::jsonb,
    revoked_at TIMESTAMPTZ,
    last_used_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS sync_requests (
    id BIGSERIAL PRIMARY KEY,
    source_name TEXT NOT NULL,
    full_backfill BOOLEAN NOT NULL DEFAULT FALSE,
    status TEXT NOT NULL DEFAULT 'pending',
    requested_by TEXT NOT NULL DEFAULT '',
    error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    started_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_sync_requests_status
    ON sync_requests (status, created_at);
"""


@dataclass(frozen=True)
class DocumentRecord:
    content_hash: str
    metadata_hash: str
    sync_version: int
    chunk_count: int


class PostgresStateStore:
    """PostgreSQL state store for sync watermarks, document hashes, locks, API keys, and DLQ."""

    def __init__(
        self,
        dsn: str,
        min_size: int = 2,
        max_size: int = 16,
        connect_timeout: float = 10.0,
    ) -> None:
        self._dsn = dsn
        self._min_size = min_size
        self._max_size = max_size
        self._connect_timeout = connect_timeout
        self._pool: ConnectionPool[psycopg.Connection[dict[str, Any]]] | None = None
        self._pool_lock = threading.Lock()

    def _get_pool(self) -> ConnectionPool[psycopg.Connection[dict[str, Any]]]:
        if self._pool is None:
            with self._pool_lock:
                if self._pool is None:
                    self._pool = ConnectionPool(
                        conninfo=self._dsn,
                        min_size=self._min_size,
                        max_size=self._max_size,
                        open=True,
                        kwargs={
                            "row_factory": dict_row,
                            "connect_timeout": self._connect_timeout,
                        },
                    )
        return self._pool

    @contextmanager
    def _connect(self) -> Iterator[psycopg.Connection[dict[str, Any]]]:
        with self._get_pool().connection() as conn:
            yield conn

    def close(self) -> None:
        """Close the underlying connection pool if initialized."""
        with self._pool_lock:
            if self._pool is not None:
                self._pool.close()
                self._pool = None

    def migrate(self) -> None:
        with self._connect() as conn:
            conn.execute(SCHEMA_SQL)
            conn.commit()

    def ping(self) -> bool:
        try:
            with self._connect() as conn:
                conn.execute("SELECT 1")
            return True
        except Exception:
            return False

    @contextmanager
    def source_lock(self, source_name: str) -> Iterator[bool]:
        """Acquire a non-blocking PostgreSQL advisory lock for a connector source."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT pg_try_advisory_lock(hashtext(%s)) AS acquired",
                (f"tracehound:sync:{source_name}",),
            ).fetchone()
            acquired = bool(row and row["acquired"])
            try:
                yield acquired
            finally:
                if acquired:
                    conn.execute(
                        "SELECT pg_advisory_unlock(hashtext(%s))",
                        (f"tracehound:sync:{source_name}",),
                    )
                    conn.commit()

    def get_active_collection(self, alias_name: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM collection_metadata WHERE alias_name = %s",
                (alias_name,),
            ).fetchone()

    def upsert_active_collection(
        self,
        alias_name: str,
        collection_name: str,
        embedding_fingerprint: str,
        embedding_model: str,
        embedding_dimensions: int,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO collection_metadata (
                    alias_name, collection_name, embedding_fingerprint,
                    embedding_model, embedding_dimensions, updated_at
                ) VALUES (%s, %s, %s, %s, %s, NOW())
                ON CONFLICT (alias_name) DO UPDATE SET
                    collection_name = EXCLUDED.collection_name,
                    embedding_fingerprint = EXCLUDED.embedding_fingerprint,
                    embedding_model = EXCLUDED.embedding_model,
                    embedding_dimensions = EXCLUDED.embedding_dimensions,
                    updated_at = NOW()
                """,
                (
                    alias_name,
                    collection_name,
                    embedding_fingerprint,
                    embedding_model,
                    embedding_dimensions,
                ),
            )
            conn.commit()

    def get_sync_cursor(self, source_name: str, collection_name: str) -> SyncCursor | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT last_cursor
                FROM sync_state
                WHERE source_name = %s AND collection_name = %s
                """,
                (source_name, collection_name),
            ).fetchone()
        if not row or not row["last_cursor"]:
            return None
        return SyncCursor.model_validate(row["last_cursor"])

    def update_sync_state(
        self,
        source_name: str,
        collection_name: str,
        cursor: SyncCursor | None,
        status: str,
        error: str | None = None,
    ) -> None:
        cursor_json = cursor.model_dump(mode="json") if cursor else {}
        success_ts = datetime.now(timezone.utc) if status == "ok" else None
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sync_state (
                    source_name, collection_name, last_cursor, last_run_status,
                    last_error, last_success_at, updated_at
                ) VALUES (%s, %s, %s::jsonb, %s, %s, %s, NOW())
                ON CONFLICT (source_name, collection_name) DO UPDATE SET
                    last_cursor = CASE
                        WHEN EXCLUDED.last_run_status = 'ok' THEN EXCLUDED.last_cursor
                        ELSE sync_state.last_cursor
                    END,
                    last_run_status = EXCLUDED.last_run_status,
                    last_error = EXCLUDED.last_error,
                    last_success_at = COALESCE(
                        EXCLUDED.last_success_at, sync_state.last_success_at
                    ),
                    updated_at = NOW()
                """,
                (
                    source_name,
                    collection_name,
                    json.dumps(cursor_json),
                    status,
                    error,
                    success_ts,
                ),
            )
            conn.commit()

    def get_document_record(
        self, collection_name: str, parent_doc_id: str
    ) -> DocumentRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT content_hash, metadata_hash, sync_version, chunk_count
                FROM document_registry
                WHERE collection_name = %s AND parent_doc_id = %s
                """,
                (collection_name, parent_doc_id),
            ).fetchone()
        if not row:
            return None
        return DocumentRecord(
            content_hash=row["content_hash"],
            metadata_hash=row["metadata_hash"],
            sync_version=int(row["sync_version"]),
            chunk_count=int(row["chunk_count"]),
        )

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
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO document_registry (
                    collection_name, parent_doc_id, source_name, content_hash,
                    metadata_hash, sync_version, chunk_count, updated_at, indexed_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (collection_name, parent_doc_id) DO UPDATE SET
                    content_hash = EXCLUDED.content_hash,
                    metadata_hash = EXCLUDED.metadata_hash,
                    sync_version = EXCLUDED.sync_version,
                    chunk_count = EXCLUDED.chunk_count,
                    updated_at = EXCLUDED.updated_at,
                    indexed_at = NOW()
                """,
                (
                    collection_name,
                    parent_doc_id,
                    source_name,
                    content_hash,
                    metadata_hash,
                    sync_version,
                    chunk_count,
                    updated_at,
                ),
            )
            conn.commit()

    def delete_document_record(self, collection_name: str, parent_doc_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM document_registry WHERE collection_name = %s AND parent_doc_id = %s",
                (collection_name, parent_doc_id),
            )
            conn.commit()

    def record_dlq(
        self,
        source_name: str,
        collection_name: str,
        parent_doc_id: str,
        error_message: str,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sync_dlq (source_name, collection_name, parent_doc_id, error_message)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (source_name, collection_name, parent_doc_id) DO UPDATE SET
                    error_message = EXCLUDED.error_message,
                    retry_count = sync_dlq.retry_count + 1,
                    next_retry_at = NOW() + (
                        INTERVAL '5 minutes' * LEAST(sync_dlq.retry_count + 1, 12)
                    ),
                    updated_at = NOW()
                """,
                (source_name, collection_name, parent_doc_id, error_message[:4000]),
            )
            conn.commit()

    def list_dlq(
        self,
        collection_name: str,
        source_name: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if source_name:
                rows = conn.execute(
                    """
                    SELECT
                        id, source_name, collection_name, parent_doc_id,
                        error_message, retry_count, next_retry_at, created_at, updated_at
                    FROM sync_dlq
                    WHERE collection_name = %s AND source_name = %s
                    ORDER BY updated_at DESC, id DESC
                    LIMIT %s OFFSET %s
                    """,
                    (collection_name, source_name, limit, offset),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT
                        id, source_name, collection_name, parent_doc_id,
                        error_message, retry_count, next_retry_at, created_at, updated_at
                    FROM sync_dlq
                    WHERE collection_name = %s
                    ORDER BY updated_at DESC, id DESC
                    LIMIT %s OFFSET %s
                    """,
                    (collection_name, limit, offset),
                ).fetchall()
            return [dict(r) for r in rows]

    def retry_dlq(
        self,
        collection_name: str,
        source_name: str | None = None,
        parent_doc_ids: list[str] | None = None,
    ) -> int:
        conditions = ["collection_name = %s"]
        params: list[Any] = [collection_name]
        if source_name:
            conditions.append("source_name = %s")
            params.append(source_name)
        if parent_doc_ids:
            conditions.append("parent_doc_id = ANY(%s)")
            params.append(parent_doc_ids)

        where_clause = " AND ".join(conditions)
        with self._connect() as conn:
            cur = conn.execute(
                f"""
                UPDATE sync_dlq
                SET retry_count = 0,
                    next_retry_at = NOW(),
                    updated_at = NOW()
                WHERE {where_clause}
                """,
                params,
            )
            count = int(cur.rowcount or 0)
            conn.commit()
            return count

    def clear_dlq_entry(
        self,
        source_name: str,
        collection_name: str,
        parent_doc_id: str,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                DELETE FROM sync_dlq
                WHERE source_name = %s AND collection_name = %s AND parent_doc_id = %s
                """,
                (source_name, collection_name, parent_doc_id),
            )
            conn.commit()

    def get_dlq_counts(self, collection_name: str) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT source_name, COUNT(*) AS cnt
                FROM sync_dlq
                WHERE collection_name = %s
                GROUP BY source_name
                """,
                (collection_name,),
            ).fetchall()
        return {str(row["source_name"]): int(row["cnt"]) for row in rows}

    def create_api_key(
        self,
        name: str,
        key_hash: str,
        is_admin: bool = False,
        principals: list[str] | None = None,
    ) -> int:
        resolved_principals = principals if principals is not None else ["public:internal"]
        with self._connect() as conn:
            row = conn.execute(
                """
                INSERT INTO api_keys (name, key_hash, is_admin, principals)
                VALUES (%s, %s, %s, %s::jsonb)
                RETURNING id
                """,
                (name, key_hash, is_admin, json.dumps(resolved_principals)),
            ).fetchone()
            conn.commit()
        if not row:
            raise RuntimeError("Failed to create API key record.")
        return int(row["id"])

    def lookup_api_key(self, key_hash: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, name, is_admin, principals, revoked_at
                FROM api_keys
                WHERE key_hash = %s AND revoked_at IS NULL
                """,
                (key_hash,),
            ).fetchone()
            if not row:
                return None
            result = dict(row)
            try:
                conn.execute(
                    "UPDATE api_keys SET last_used_at = NOW() WHERE id = %s",
                    (result["id"],),
                )
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
            return result

    def list_api_keys(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, name, is_admin, principals, revoked_at, last_used_at, created_at
                FROM api_keys
                ORDER BY id ASC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def revoke_api_key(self, key_id: int) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """
                UPDATE api_keys
                SET revoked_at = NOW()
                WHERE id = %s AND revoked_at IS NULL
                RETURNING id
                """,
                (key_id,),
            ).fetchone()
            conn.commit()
        return row is not None

    def enqueue_sync_request(
        self,
        source_name: str,
        full_backfill: bool = False,
        requested_by: str = "",
    ) -> int:
        with self._connect() as conn:
            row = conn.execute(
                """
                INSERT INTO sync_requests (source_name, full_backfill, status, requested_by)
                VALUES (%s, %s, 'pending', %s)
                RETURNING id
                """,
                (source_name, full_backfill, requested_by),
            ).fetchone()
            conn.commit()
        if not row:
            raise RuntimeError("Failed to enqueue sync request.")
        return int(row["id"])

    def claim_pending_sync_requests(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                WITH claimed AS (
                    SELECT id
                    FROM sync_requests
                    WHERE status = 'pending'
                    ORDER BY created_at ASC, id ASC
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE sync_requests sr
                SET status = 'running', started_at = NOW()
                FROM claimed
                WHERE sr.id = claimed.id
                RETURNING
                    sr.id, sr.source_name, sr.full_backfill, sr.status,
                    sr.requested_by, sr.created_at, sr.started_at
                """
            ).fetchall()
            conn.commit()
        return [dict(r) for r in rows]

    def complete_sync_request(
        self,
        request_id: int,
        status: str,
        error: str | None = None,
    ) -> None:
        truncated_error = error[:4000] if error is not None else None
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE sync_requests
                SET status = %s,
                    error = %s,
                    completed_at = NOW()
                WHERE id = %s
                """,
                (status, truncated_error, request_id),
            )
            conn.commit()

    def list_source_statuses(self, collection_name: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            return list(
                conn.execute(
                    """
                    SELECT
                        s.source_name,
                        s.last_run_status,
                        s.last_success_at,
                        s.last_error,
                        COALESCE(d.doc_count, 0) AS doc_count,
                        COALESCE(d.chunk_count, 0) AS chunk_count,
                        COALESCE(q.dlq_count, 0) AS dlq_count
                    FROM sync_state s
                    LEFT JOIN (
                        SELECT source_name, COUNT(*) AS doc_count, SUM(chunk_count) AS chunk_count
                        FROM document_registry
                        WHERE collection_name = %s
                        GROUP BY source_name
                    ) d ON d.source_name = s.source_name
                    LEFT JOIN (
                        SELECT source_name, COUNT(*) AS dlq_count
                        FROM sync_dlq
                        WHERE collection_name = %s
                        GROUP BY source_name
                    ) q ON q.source_name = s.source_name
                    WHERE s.collection_name = %s
                    ORDER BY s.source_name
                    """,
                    (collection_name, collection_name, collection_name),
                ).fetchall()
            )

    def record_feedback(
        self,
        query: str,
        signal: str,
        parent_doc_id: str | None = None,
        subject: str | None = None,
        comment: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO search_feedback (query, parent_doc_id, signal, subject, comment)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (query, parent_doc_id, signal, subject, comment),
            )
            conn.commit()
