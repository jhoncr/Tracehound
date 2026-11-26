from __future__ import annotations

import re

from tracehound.core.config import ChunkingConfig
from tracehound.core.models import CanonicalDocument, Chunk

# Extract ticket keys (ENG-9912), error macros (ERR_CONN_REFUSED), hex codes (0x80040154),
# HTTP 5xx/4xx patterns, and CamelCase exceptions (NullPointerException).
_EXACT_TOKEN_RE = re.compile(
    r"\b(?:[A-Z]{2,10}-\d{1,7}|[A-Z][A-Z0-9_]{3,}|0x[0-9a-fA-F]{4,16}|[A-Z][a-zA-Z0-9]*(?:Error|Exception|Fault))\b"
)

_LOG_TIMESTAMP_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}"
    r"|\[\d{4}-\d{2}-\d{2}|\w{3}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2})"
)

_MD_HEADER_RE = re.compile(r"(?m)^#{1,4}\s+")


def extract_exact_tokens(text: str, max_tokens: int = 64) -> list[str]:
    """Extract high-signal identifiers/error codes preserved verbatim for exact matching."""
    seen: set[str] = set()
    ordered: list[str] = []
    for match in _EXACT_TOKEN_RE.findall(text):
        if match not in seen:
            seen.add(match)
            ordered.append(match)
            if len(ordered) >= max_tokens:
                break
    return ordered


def _approx_tokens(text: str) -> int:
    # Fast deterministic proxy (~4 chars per token for technical text/logs).
    return max(1, len(text) // 4)


def _split_prose(text: str, target_tokens: int, overlap_tokens: int) -> list[str]:
    text = text.strip()
    if not text:
        return []

    target_chars = target_tokens * 4
    overlap_chars = overlap_tokens * 4

    # First split on Markdown heading boundaries to preserve topical cohesion.
    sections = _MD_HEADER_RE.split(text)
    headers = _MD_HEADER_RE.findall(text)
    blocks: list[str] = []
    for idx, section in enumerate(sections):
        prefix = headers[idx - 1] if idx > 0 else ""
        combined = f"{prefix}{section}".strip()
        if combined:
            blocks.append(combined)

    chunks: list[str] = []
    for block in blocks:
        if len(block) <= target_chars:
            chunks.append(block)
            continue

        paragraphs = [p.strip() for p in re.split(r"\n{2,}", block) if p.strip()]
        current = ""
        for para in paragraphs:
            if len(current) + len(para) + 2 <= target_chars:
                current = f"{current}\n\n{para}".strip()
            else:
                if current:
                    chunks.append(current)
                if len(para) <= target_chars:
                    tail = current[-overlap_chars:] if current and overlap_chars > 0 else ""
                    current = f"{tail}\n\n{para}".strip() if tail else para
                else:
                    # Hard recursive character window for very long paragraphs
                    step = max(1, target_chars - overlap_chars)
                    for start in range(0, len(para), step):
                        chunks.append(para[start : start + target_chars].strip())
                    current = ""
        if current:
            chunks.append(current)

    return [c for c in chunks if c]


def _split_log_block(log_text: str, target_tokens: int, overlap_lines: int) -> list[str]:
    """Split log snippets on timestamp or blank-line boundaries to keep stack traces intact."""
    lines = [line.rstrip() for line in log_text.strip().splitlines()]
    if not lines:
        return []

    target_chars = target_tokens * 4
    chunks: list[str] = []
    buf: list[str] = []
    buf_len = 0

    for line in lines:
        is_boundary = bool(_LOG_TIMESTAMP_RE.match(line)) or line == ""
        if (
            buf
            and buf_len + len(line) + 1 > target_chars
            and (is_boundary or buf_len > target_chars * 1.25)
        ):
            chunks.append("\n".join(buf).strip())
            buf = buf[-overlap_lines:] if overlap_lines > 0 else []
            buf_len = sum(len(x) + 1 for x in buf)
        buf.append(line)
        buf_len += len(line) + 1

    if buf:
        chunks.append("\n".join(buf).strip())

    return [c for c in chunks if c]


class DocumentChunker:
    """Splits CanonicalDocuments into contextual prose and log chunks."""

    def __init__(self, config: ChunkingConfig) -> None:
        self._config = config

    def chunk(self, doc: CanonicalDocument) -> list[Chunk]:
        raw_items: list[tuple[str, str]] = []

        for prose in _split_prose(
            doc.content,
            target_tokens=self._config.prose_target_tokens,
            overlap_tokens=self._config.prose_overlap_tokens,
        ):
            raw_items.append(("prose", prose))

        for snippet in doc.log_snippets:
            for log_chunk in _split_log_block(
                snippet,
                target_tokens=self._config.log_target_tokens,
                overlap_lines=self._config.log_overlap_lines,
            ):
                raw_items.append(("log", log_chunk))

        if not raw_items:
            raw_items.append(("prose", doc.title))

        total = len(raw_items)
        header = f"Title: {doc.title} | Source: {doc.source_type} | ID: {doc.external_id}\n"
        chunks: list[Chunk] = []

        for idx, (chunk_type, text) in enumerate(raw_items):
            exact_tokens = extract_exact_tokens(f"{doc.external_id} {doc.title} {text}")
            chunks.append(
                Chunk(
                    parent_doc_id=doc.parent_doc_id,
                    source_type=doc.source_type,
                    external_id=doc.external_id,
                    title=doc.title,
                    chunk_index=idx,
                    total_chunks=total,
                    chunk_type="log" if chunk_type == "log" else "prose",
                    text=text,
                    embedding_text=f"{header}{text}",
                    exact_tokens=exact_tokens,
                    updated_at=doc.updated_at,
                    url=doc.url,
                    acl_principals=list(doc.acl_principals),
                    metadata=dict(doc.metadata),
                )
            )
        return chunks
