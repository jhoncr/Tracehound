from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from mcp.server.mcpserver import MCPServer

from tracehound.core.auth import CURRENT_PRINCIPAL_CTX
from tracehound.core.config import Settings
from tracehound.core.models import AnswerRequest, SearchRequest
from tracehound.core.observability import ANSWER_REQUESTS, SEARCH_LATENCY, SEARCH_REQUESTS
from tracehound.search.rag import RAGService
from tracehound.search.service import SearchService
from tracehound.storage.postgres import PostgresStateStore


def _resolve_principals(settings: Settings) -> list[str]:
    caller = CURRENT_PRINCIPAL_CTX.get()
    if caller is not None:
        return list(caller.principals)
    return list(settings.auth.default_principals)


def create_mcp_server(
    settings: Settings,
    search_service: SearchService,
    rag_service: RAGService,
    state_store: PostgresStateStore,
) -> MCPServer:
    """Create the Tracehound MCP server for search, document context, and optional RAG."""
    mcp = MCPServer("tracehound")

    @mcp.tool()
    async def search_knowledge(
        query: str,
        source_types: list[str] | None = None,
        filters: dict[str, str | list[str]] | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 10,
        group_by_doc: bool = True,
    ) -> dict[str, Any]:
        """Hybrid semantic + BM25 + exact error-code search over KBs, Jira, Slack, and logs."""
        principals = _resolve_principals(settings)
        start = time.perf_counter()
        try:
            req = SearchRequest(
                query=query,
                source_types=source_types,
                filters=filters or {},
                date_from=datetime.fromisoformat(date_from) if date_from else None,
                date_to=datetime.fromisoformat(date_to) if date_to else None,
                limit=min(limit, settings.search.max_limit),
                group_by_doc=group_by_doc,
            )
            resp = await search_service.search(req, principals=principals)
            SEARCH_REQUESTS.labels(interface="mcp", status="ok").inc()
            return resp.model_dump(mode="json")
        except Exception:
            SEARCH_REQUESTS.labels(interface="mcp", status="error").inc()
            raise
        finally:
            SEARCH_LATENCY.observe(time.perf_counter() - start)

    @mcp.tool()
    async def get_document_context(
        parent_doc_id: str,
        chunk_index: int | None = None,
        window: int = 2,
    ) -> dict[str, Any]:
        """Fetch neighboring chunks around a hit (or the full document) for deep inspection."""
        principals = _resolve_principals(settings)
        chunks = await search_service.get_document_context(
            parent_doc_id=parent_doc_id,
            chunk_index=chunk_index,
            window=window,
            principals=principals,
        )
        return {"parent_doc_id": parent_doc_id, "chunks": chunks}

    @mcp.tool()
    async def ask_knowledge(
        question: str,
        source_types: list[str] | None = None,
        filters: dict[str, str | list[str]] | None = None,
    ) -> dict[str, Any]:
        """Single-turn grounded answer synthesis with citations (when LLM is enabled)."""
        if not rag_service.enabled:
            ANSWER_REQUESTS.labels(interface="mcp", stream="false", status="disabled").inc()
            return {
                "enabled": False,
                "message": "LLM answer synthesis is disabled. Use search_knowledge instead.",
            }
        principals = _resolve_principals(settings)
        try:
            resp = await rag_service.answer(
                AnswerRequest(
                    query=question,
                    source_types=source_types,
                    filters=filters or {},
                ),
                principals=principals,
            )
            ANSWER_REQUESTS.labels(interface="mcp", stream="false", status="ok").inc()
            return resp.model_dump(mode="json")
        except Exception:
            ANSWER_REQUESTS.labels(interface="mcp", stream="false", status="error").inc()
            raise

    @mcp.tool()
    async def list_sources() -> dict[str, Any]:
        """List configured data sources, indexed document counts, and sync freshness."""
        active = state_store.get_active_collection(settings.storage.qdrant_alias)
        collection = active["collection_name"] if active else settings.storage.qdrant_alias
        statuses = state_store.list_source_statuses(collection)
        return {
            "active_collection": collection,
            "llm_enabled": rag_service.enabled,
            "sources": statuses,
        }

    @mcp.resource("tracehound://documents/{parent_doc_id}")
    async def read_document_resource(parent_doc_id: str) -> str:
        """Read-only Markdown representation of an indexed canonical document."""
        principals = _resolve_principals(settings)
        chunks = await search_service.get_document_context(
            parent_doc_id=parent_doc_id,
            principals=principals,
        )
        if not chunks:
            return f"# Not Found\n\nDocument `{parent_doc_id}` was not found."
        first = chunks[0]
        header = (
            f"# {first.get('title', parent_doc_id)}\n\n"
            f"- Source: {first.get('source_type')}\n"
            f"- URL: {first.get('url')}\n\n"
        )
        body = "\n\n".join(str(c.get("text", "")) for c in chunks)
        return header + body

    return mcp
