from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from tracehound.connectors.base import BaseConnector
from tracehound.core.models import CanonicalDocument, HealthStatus, SyncCursor


class PostgresKBConnector(BaseConnector):
    """Keyset-paginated PostgreSQL Knowledge Base connector."""

    source_type = "postgres_kb"

    def fetch_updates(self, since: SyncCursor | None) -> Iterator[CanonicalDocument]:
        dsn = self.config.get("dsn")
        if not dsn:
            return

        table = self.config["table"]
        id_col = self.config.get("id_column", "id")
        title_col = self.config.get("title_column", "title")
        content_col = self.config.get("content_column", "body_markdown")
        logs_col = self.config.get("logs_column")
        updated_col = self.config.get("updated_at_column", "updated_at")
        url_template = self.config.get("url_template", "{id}")
        meta_cols: list[str] = list(self.config.get("metadata_columns", []))
        page_size = int(self.config.get("page_size", 200))

        wm_ts = since.updated_at if since and since.updated_at else datetime(1970, 1, 1, tzinfo=timezone.utc)
        wm_id = since.last_id if since and since.last_id else ""

        select_cols = [id_col, title_col, content_col, updated_col, *meta_cols]
        if logs_col:
            select_cols.append(logs_col)

        query = sql.SQL(
            """
            SELECT {fields}
            FROM {table}
            WHERE ({updated_col}, {id_col}::text) > (%s, %s)
            ORDER BY {updated_col} ASC, {id_col} ASC
            LIMIT %s
            """
        ).format(
            fields=sql.SQL(", ").join(sql.Identifier(c) for c in select_cols),
            table=sql.Identifier(table),
            updated_col=sql.Identifier(updated_col),
            id_col=sql.Identifier(id_col),
        )

        with psycopg.connect(dsn, row_factory=dict_row) as conn:
            while True:
                rows = conn.execute(query, (wm_ts, wm_id, page_size)).fetchall()
                if not rows:
                    break
                for row in rows:
                    external_id = str(row[id_col])
                    updated_at = row[updated_col]
                    if isinstance(updated_at, datetime) and updated_at.tzinfo is None:
                        updated_at = updated_at.replace(tzinfo=timezone.utc)

                    raw_logs = row.get(logs_col) if logs_col else None
                    log_snippets: list[str] = []
                    if isinstance(raw_logs, list):
                        log_snippets = [str(item) for item in raw_logs if item]
                    elif isinstance(raw_logs, str) and raw_logs.strip():
                        log_snippets = [raw_logs]

                    metadata: dict[str, Any] = {
                        col: row[col] for col in meta_cols if row.get(col) is not None
                    }
                    yield CanonicalDocument(
                        parent_doc_id=f"{self.source_name}:{external_id}",
                        source_type=self.source_name,
                        external_id=external_id,
                        title=str(row[title_col] or external_id),
                        content=str(row[content_col] or ""),
                        log_snippets=log_snippets,
                        updated_at=updated_at,
                        url=url_template.format(id=external_id),
                        metadata=metadata,
                    )
                    wm_ts = updated_at
                    wm_id = external_id

                if len(rows) < page_size:
                    break

    def health_check(self) -> HealthStatus:
        dsn = self.config.get("dsn")
        if not dsn:
            return HealthStatus(ok=False, detail="KB_SOURCE_POSTGRES_DSN is not configured.")
        try:
            with psycopg.connect(dsn) as conn:
                conn.execute("SELECT 1")
            return HealthStatus(ok=True, detail="Postgres KB source reachable.")
        except Exception as exc:
            return HealthStatus(ok=False, detail=str(exc))
