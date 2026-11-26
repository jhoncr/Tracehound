from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from tracehound.connectors.base import BaseConnector
from tracehound.core.models import CanonicalDocument, HealthStatus, SyncCursor

_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _validate_identifier(name: str, *, allow_schema: bool = False) -> sql.Identifier:
    raw = str(name).strip()
    if not raw:
        raise ValueError("SQL identifier must not be empty.")
    parts = raw.split(".") if allow_schema else [raw]
    if allow_schema and len(parts) > 2:
        raise ValueError(f"Invalid SQL table identifier: '{name}'")
    for part in parts:
        if not _SAFE_IDENT_RE.match(part):
            raise ValueError(f"Unsafe SQL identifier: '{name}'")
    return sql.Identifier(*parts)


class PostgresKBConnector(BaseConnector):
    """Keyset-paginated PostgreSQL Knowledge Base connector with safe SQL identifier quoting."""

    source_type = "postgres_kb"

    def _build_query(self) -> tuple[sql.Composed, dict[str, Any]]:
        table = str(self.config["table"])
        id_col = str(self.config.get("id_column", "id"))
        title_col = str(self.config.get("title_column", "title"))
        content_col = str(self.config.get("content_column", "body_markdown"))
        logs_col = self.config.get("logs_column")
        updated_col = str(self.config.get("updated_at_column", "updated_at"))
        meta_cols: list[str] = [str(c) for c in self.config.get("metadata_columns", [])]

        select_cols: list[str] = []
        for col in [id_col, title_col, content_col, updated_col, *meta_cols]:
            if col not in select_cols:
                select_cols.append(col)
        if logs_col:
            logs_col_str = str(logs_col)
            if logs_col_str not in select_cols:
                select_cols.append(logs_col_str)
        else:
            logs_col_str = None

        table_ident = _validate_identifier(table, allow_schema=True)
        field_idents = [_validate_identifier(c) for c in select_cols]
        updated_ident = _validate_identifier(updated_col)
        id_ident = _validate_identifier(id_col)

        query = sql.SQL(
            """
            SELECT {fields}
            FROM {table}
            WHERE ({updated_col}, {id_col}::text) > (%s, %s)
            ORDER BY {updated_col} ASC, {id_col}::text ASC
            LIMIT %s
            """
        ).format(
            fields=sql.SQL(", ").join(field_idents),
            table=table_ident,
            updated_col=updated_ident,
            id_col=id_ident,
        )

        columns = {
            "id_col": id_col,
            "title_col": title_col,
            "content_col": content_col,
            "logs_col": logs_col_str,
            "updated_col": updated_col,
            "meta_cols": meta_cols,
        }
        return query, columns

    def fetch_updates(self, since: SyncCursor | None) -> Iterator[CanonicalDocument]:
        dsn = self.config.get("dsn")
        if not dsn:
            return

        query, cols = self._build_query()
        id_col = cols["id_col"]
        title_col = cols["title_col"]
        content_col = cols["content_col"]
        logs_col = cols["logs_col"]
        updated_col = cols["updated_col"]
        meta_cols: list[str] = cols["meta_cols"]

        url_template = str(self.config.get("url_template", "{id}"))
        page_size = max(1, int(self.config.get("page_size", 200)))
        connect_timeout = max(1, int(float(self.config.get("connect_timeout_seconds", 10.0))))
        acl_principals = list(self.config.get("acl_principals", ["public:internal"]))

        wm_ts = (
            since.updated_at
            if since and since.updated_at
            else datetime(1970, 1, 1, tzinfo=timezone.utc)
        )
        wm_id = since.last_id if since and since.last_id else ""

        with psycopg.connect(
            dsn,
            row_factory=dict_row,
            connect_timeout=connect_timeout,
        ) as conn:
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
                        acl_principals=acl_principals,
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
        connect_timeout = max(1, int(float(self.config.get("connect_timeout_seconds", 10.0))))
        try:
            with psycopg.connect(dsn, connect_timeout=connect_timeout) as conn:
                conn.execute("SELECT 1")
            return HealthStatus(ok=True, detail="Postgres KB source reachable.")
        except Exception as exc:
            return HealthStatus(ok=False, detail=str(exc))
