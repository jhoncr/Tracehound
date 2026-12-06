"""Text normalization and chunking for Postgres FTS and Qdrant RoomVectorStore (§5.3, §5.4)."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from workbench.core.models import ArtifactChunk, ArtifactKind
from workbench.media.validators import SANDBOXED_MARKUP_KINDS, strip_html_svg_to_text

DEFAULT_CHUNK_SIZE = 1200
DEFAULT_CHUNK_OVERLAP = 200
MAX_FTS_CHARS = 900_000  # Stay comfortably below Postgres tsvector 1 MiB limit

_NON_PRINTABLE_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MULTI_BLANK_LINES_RE = re.compile(r"\n{3,}")


@dataclass(frozen=True, slots=True)
class TextIndexResult:
    """Normalized Postgres FTS text and overlapping Qdrant chunks for a text/markup artifact."""

    fts_text: str
    chunks: list[ArtifactChunk]
    normalized_text: str


def normalize_text_for_fts(text: str, *, max_chars: int = MAX_FTS_CHARS) -> str:
    """Normalize arbitrary UTF-8 text into clean, bounded text suitable for Postgres FTS."""
    normalized = unicodedata.normalize("NFC", text)
    normalized = normalized.replace("\r\n", "\n").replace("\r", "\n")
    normalized = _NON_PRINTABLE_CTRL_RE.sub(" ", normalized)
    normalized = _MULTI_BLANK_LINES_RE.sub("\n\n", normalized)
    normalized = normalized.strip()
    if len(normalized) > max_chars:
        normalized = normalized[:max_chars]
    return normalized


def chunk_text(
    text: str,
    *,
    artifact_name: str,
    kind: ArtifactKind = "text",
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
    page_number: int | None = None,
    start_index: int = 0,
) -> list[ArtifactChunk]:
    """Split text into overlapping ArtifactChunk units while preferring natural boundaries."""
    cleaned = text.strip()
    if not cleaned:
        return []
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    if chunk_overlap < 0 or chunk_overlap >= chunk_size:
        raise ValueError("chunk_overlap must be >= 0 and < chunk_size")

    chunks: list[ArtifactChunk] = []
    n = len(cleaned)
    pos = 0
    idx = start_index

    while pos < n:
        end = min(pos + chunk_size, n)
        if end < n:
            # Prefer breaking on paragraph, newline, sentence, or whitespace boundary
            # within the last 25% of the chunk window.
            search_floor = pos + int(chunk_size * 0.7)
            split_at = -1
            for sep in ("\n\n", "\n", ". ", " "):
                candidate = cleaned.rfind(sep, search_floor, end)
                if candidate != -1:
                    split_at = candidate + len(sep)
                    break
            if split_at > pos:
                end = split_at

        piece = cleaned[pos:end].strip()
        if piece:
            chunks.append(
                ArtifactChunk(
                    chunk_index=idx,
                    text=piece,
                    page_number=page_number,
                    artifact_name=artifact_name,
                    kind=kind,
                )
            )
            idx += 1

        if end >= n:
            break
        next_pos = end - chunk_overlap
        pos = next_pos if next_pos > pos else end

    return chunks


def prepare_text_artifact_for_indexing(
    raw_bytes: bytes,
    *,
    artifact_name: str,
    kind: ArtifactKind,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
    max_fts_chars: int = MAX_FTS_CHARS,
) -> TextIndexResult:
    """Decode raw artifact bytes, strip HTML/SVG safely for FTS, and produce vector chunks.

    Raw HTML/SVG stored in S3 is never modified; only the indexed search representation
    is tag-stripped (§5.3).
    """
    decoded = raw_bytes.decode("utf-8", errors="replace")
    if kind in SANDBOXED_MARKUP_KINDS:
        searchable = strip_html_svg_to_text(decoded)
    else:
        searchable = decoded

    fts_text = normalize_text_for_fts(searchable, max_chars=max_fts_chars)
    chunks = chunk_text(
        fts_text,
        artifact_name=artifact_name,
        kind=kind,
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
    )
    return TextIndexResult(fts_text=fts_text, chunks=chunks, normalized_text=fts_text)
