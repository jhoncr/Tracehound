from __future__ import annotations

from datetime import datetime
from typing import Any

from mcp.server.fastmcp import FastMCP

from tracehound.core.config import Settings
from tracehound.core.models import AnswerRequest, SearchRequest
from tracehound.search.rag import RAGService
from tracehound.search.service import SearchService
from tracehound.storage.postgres import PostgresStateStore


def create_mcp_server(
    settings: Settings,
    search_service: SearchService,
    rag_service: RAGService,
    state_store: PostgresStateStore,
) -> FastMCP:
    """Create the Tracehound MCP server exposing search, document context, and optional RAG tools."""
    mcp = FastMCP("tracehound", stateless_http=True)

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
        """Hybrid semantic + BM25 + exact error-code search over KBs, Jira tickets, Slack, and logs."""
        req = SearchRequest(
            query=query,
            source_types=source_types,
            filters=filters or {},
            date_from=datetime.fromisoformat(date_from) if date_from else None,
            date_to=datetime.fromisoformat(date_to) if date_to else None,
            limit=min(limit, settings.search.max_limit),
            group_by_doc=group_by_doc,
        )
        resp = await search_service.search(req, principals=settings.auth.default_principals)
        return resp.model_dump(mode="json")

    @mcp.tool()
    async def get_document_context(
        parent_doc_id: str,
        chunk_index: int | None = None,
        window: int = 2,
    ) -> dict[str, Any]:
        """Fetch neighboring chunks around a hit (or the full document) for deep inspection."""
        chunks = await search_service.get_document_context(
            parent_doc_id=parent_doc_id,
            chunk_index=chunk_index,
            window=window,
            principals=settings.auth.default_principals,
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
            return {
                "enabled": False,
                "message": "LLM answer synthesis is disabled. Use search_knowledge instead.",
            }
        resp = await rag_service.answer(
            AnswerRequest(
                query=question,
                source_types=source_types,
                filters=filters or {},
            ),
            principals=settings.auth.default_principals,
        )
        return resp.model_dump(mode="json")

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
        chunks = await search_service.get_document_context(
            parent_doc_id=parent_doc_id,
            principals=settings.auth.default_principals,
        )
        if not chunks:
            return f"# Not Found\n\nDocument `{parent_doc_id}` was not found."
        first = chunks[0]
        header = f"# {first.get('title', parent_doc_id)}\n\n- Source: {first.get('source_type')}\n- URL: {first.get('url')}\n\n"
        body = "\n\n".join(str(c.get("text", "")) for c in chunks)
        return header + body

    return mcp
