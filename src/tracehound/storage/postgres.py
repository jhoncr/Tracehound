from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import psycopg
from psycopg.rows import dict_row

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
"""


@dataclass(frozen=True)
class DocumentRecord:
    content_hash: str
    metadata_hash: str
    sync_version: int
    chunk_count: int


class PostgresStateStore:
    """PostgreSQL state store for sync watermarks, document hashes, locks, and DLQ."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    def _connect(self) -> psycopg.Connection[dict[str, Any]]:
        return psycopg.connect(self._dsn, row_factory=dict_row)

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
                "SELECT last_cursor FROM sync_state WHERE source_name = %s AND collection_name = %s",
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
                    last_success_at = COALESCE(EXCLUDED.last_success_at, sync_state.last_success_at),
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
                    next_retry_at = NOW() + (INTERVAL '5 minutes' * LEAST(sync_dlq.retry_count + 1, 12)),
                    updated_at = NOW()
                """,
                (source_name, collection_name, parent_doc_id, error_message[:4000]),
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
