from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from tracehound.core.chunker import DocumentChunker, extract_exact_tokens
from tracehound.core.config import ChunkingConfig, load_settings
from tracehound.core.models import CanonicalDocument


def test_load_default_configs() -> None:
    settings = load_settings(Path("config"))
    assert settings.app.name == "tracehound"
    assert settings.models.embedding.provider == "openai_compatible"
    assert settings.models.llm.enabled is False
    assert settings.auth.acl_enforcement is False


def test_canonical_document_hashes() -> None:
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    doc_a = CanonicalDocument(
        parent_doc_id="kb_postgres:KB-100",
        source_type="kb_postgres",
        external_id="KB-100",
        title="OOM Troubleshooting",
        content="Check memory limits.",
        updated_at=now,
        url="https://kb.internal/KB-100",
        metadata={"component": "payments"},
    )
    doc_b = doc_a.model_copy(update={"metadata": {"component": "billing"}})
    assert doc_a.content_hash == doc_b.content_hash
    assert doc_a.metadata_hash != doc_b.metadata_hash


def test_chunker_separates_prose_and_logs_and_extracts_tokens() -> None:
    doc = CanonicalDocument(
        parent_doc_id="jira:ENG-9912",
        source_type="jira",
        external_id="ENG-9912",
        title="Redis connection failure",
        content="# Summary\nService fails during failover with ERR_CONN_REFUSED.",
        log_snippets=[
            "2026-11-20T12:00:01Z ERROR NullPointerException at 0x80040154\n"
            "2026-11-20T12:00:02Z WARN retrying ENG-9912"
        ],
        updated_at=datetime(2026, 11, 20, tzinfo=timezone.utc),
        url="https://jira.internal/browse/ENG-9912",
    )
    chunks = DocumentChunker(ChunkingConfig()).chunk(doc)
    assert len(chunks) == 2
    assert chunks[0].chunk_type == "prose"
    assert chunks[1].chunk_type == "log"
    assert "ENG-9912" in chunks[0].exact_tokens
    assert "ERR_CONN_REFUSED" in chunks[0].exact_tokens
    assert "NullPointerException" in chunks[1].exact_tokens
    assert "0x80040154" in chunks[1].exact_tokens


def test_extract_exact_tokens_deduplicates() -> None:
    tokens = extract_exact_tokens("ERR_TIMEOUT ERR_TIMEOUT ENG-42")
    assert tokens == ["ERR_TIMEOUT", "ENG-42"]
