"""Isolated subprocess PDF text extraction using pypdf (§5.3)."""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from workbench.core.errors import ValidationError, WorkbenchError
from workbench.core.models import ArtifactChunk
from workbench.media.text_indexer import (
    DEFAULT_CHUNK_OVERLAP,
    DEFAULT_CHUNK_SIZE,
    chunk_text,
    normalize_text_for_fts,
)

DEFAULT_PDF_TIMEOUT_SECONDS = 60.0
DEFAULT_PDF_MAX_PAGES = 500
DEFAULT_PDF_MAX_TEXT_BYTES = 10 * 1024 * 1024  # 10 MiB extracted text cap (§5.3)
DEFAULT_PDF_MAX_MEMORY_MB = 512


class PDFExtractionError(WorkbenchError):
    """Raised when isolated PDF extraction fails, times out, or encounters corrupt/encrypted PDF."""

    default_status_code = 422
    default_code = "PDF_EXTRACTION_FAILED"


@dataclass(frozen=True, slots=True)
class PageText:
    """Extracted plain text for a single 1-indexed PDF page."""

    page_number: int
    text: str


@dataclass(frozen=True, slots=True)
class PDFExtractionResult:
    """Complete output of isolated PDF extraction ready for S3, Postgres FTS, and Qdrant."""

    pages: list[PageText]
    page_count: int
    extraction_truncated: bool
    fts_text: str
    extracted_gzip_bytes: bytes
    chunks: list[ArtifactChunk]


# Self-contained pure-Python child script that imports ONLY stdlib + pypdf
# (no FastAPI/NumPy/Qdrant), keeping virtual memory well below RLIMIT_AS=512MB (§5.3).
_PDF_SUBPROCESS_SCRIPT = r"""
import json
import sys
from pathlib import Path

def apply_rlimit(max_memory_mb: int) -> None:
    if max_memory_mb <= 0:
        return
    try:
        import resource
        limit_bytes = max_memory_mb * 1024 * 1024
        _soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        if hard != resource.RLIM_INFINITY and limit_bytes > hard:
            limit_bytes = hard
        resource.setrlimit(resource.RLIMIT_AS, (limit_bytes, hard))
    except Exception:
        return

def main() -> None:
    input_path = sys.argv[1]
    output_path = sys.argv[2]
    max_pages = int(sys.argv[3])
    max_text_bytes = int(sys.argv[4])
    max_memory_mb = int(sys.argv[5])

    apply_rlimit(max_memory_mb)
    try:
        from pypdf import PdfReader

        reader = PdfReader(input_path, strict=False)
        if reader.is_encrypted:
            decrypted = False
            try:
                decrypted = bool(reader.decrypt(""))
            except Exception:
                decrypted = False
            if not decrypted:
                payload = {
                    "ok": False,
                    "code": "PDF_ENCRYPTED",
                    "error": "PDF document is password-protected and cannot be extracted.",
                }
                Path(output_path).write_text(json.dumps(payload), encoding="utf-8")
                return

        total_pages = len(reader.pages)
        extraction_truncated = total_pages > max_pages
        pages_to_read = min(total_pages, max_pages)

        pages_out = []
        accumulated_bytes = 0

        for idx in range(pages_to_read):
            raw_text = reader.pages[idx].extract_text() or ""
            encoded = raw_text.encode("utf-8", errors="replace")
            if accumulated_bytes + len(encoded) > max_text_bytes:
                remaining = max(0, max_text_bytes - accumulated_bytes)
                if remaining > 0:
                    clipped = encoded[:remaining].decode("utf-8", errors="ignore")
                    if clipped:
                        pages_out.append({"page_number": idx + 1, "text": clipped})
                extraction_truncated = True
                break
            accumulated_bytes += len(encoded)
            pages_out.append({"page_number": idx + 1, "text": raw_text})

        payload = {
            "ok": True,
            "page_count": total_pages,
            "extraction_truncated": extraction_truncated,
            "pages": pages_out,
        }
    except MemoryError:
        payload = {
            "ok": False,
            "code": "PDF_MEMORY_LIMIT_EXCEEDED",
            "error": "PDF extraction exceeded subprocess memory limit.",
        }
    except Exception as exc:
        payload = {
            "ok": False,
            "code": "PDF_CORRUPT_OR_INVALID",
            "error": f"Failed to parse PDF document: {exc}",
        }

    Path(output_path).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

if __name__ == "__main__":
    main()
"""


def _kill_process_group(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def extract_pdf_bytes(
    pdf_bytes: bytes,
    *,
    artifact_name: str = "document.pdf",
    timeout_seconds: float = DEFAULT_PDF_TIMEOUT_SECONDS,
    max_pages: int = DEFAULT_PDF_MAX_PAGES,
    max_text_bytes: int = DEFAULT_PDF_MAX_TEXT_BYTES,
    max_memory_mb: int = DEFAULT_PDF_MAX_MEMORY_MB,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
) -> PDFExtractionResult:
    """Extract per-page text from PDF bytes inside a bounded isolated subprocess (§5.3).

    Produces:
    - Per-page `PageText(page_number, text)` list (1-indexed)
    - `page_count` and `extraction_truncated` flags
    - Gzip-compressed JSON payload for `extracted.gz`
    - Page-aware overlapping `ArtifactChunk`s preserving `page_number`
    - Normalized combined Postgres FTS text
    """
    if not pdf_bytes.startswith(b"%PDF-"):
        raise ValidationError("Input bytes do not start with '%PDF-' header.", code="INVALID_PDF")

    with tempfile.TemporaryDirectory(prefix="wb-pdf-") as tmp_dir:
        in_path = os.path.join(tmp_dir, "input.pdf")
        out_path = os.path.join(tmp_dir, "output.json")
        Path(in_path).write_bytes(pdf_bytes)

        cmd = [
            sys.executable,
            "-c",
            _PDF_SUBPROCESS_SCRIPT,
            in_path,
            out_path,
            str(max_pages),
            str(max_text_bytes),
            str(max_memory_mb),
        ]
        # Minimal scrubbed environment for untrusted PDF parsing.
        sub_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=sub_env,
            start_new_session=True,
        )
        try:
            _, stderr_bytes = proc.communicate(timeout=timeout_seconds)
        except subprocess.TimeoutExpired as exc:
            _kill_process_group(proc)
            proc.wait(timeout=5.0)
            raise PDFExtractionError(
                f"PDF extraction timed out after {timeout_seconds:.1f}s.",
                code="PDF_EXTRACTION_TIMEOUT",
            ) from exc

        out_file = Path(out_path)
        if not out_file.exists():
            stderr_snippet = (stderr_bytes or b"").decode("utf-8", errors="replace")[:500]
            raise PDFExtractionError(
                f"PDF extraction subprocess exited abnormally (exitcode={proc.returncode}).",
                code="PDF_EXTRACTION_CRASHED",
                details={"exitcode": proc.returncode, "stderr": stderr_snippet},
            )

        try:
            raw_result = json.loads(out_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise PDFExtractionError(
                "PDF extraction subprocess produced malformed output.",
                code="PDF_EXTRACTION_FAILED",
            ) from exc

        if not raw_result.get("ok"):
            raise PDFExtractionError(
                str(raw_result.get("error", "PDF extraction failed.")),
                code=str(raw_result.get("code", "PDF_EXTRACTION_FAILED")),
            )

        page_count = int(raw_result.get("page_count", 0))
        extraction_truncated = bool(raw_result.get("extraction_truncated", False))
        pages: list[PageText] = [
            PageText(
                page_number=int(item["page_number"]),
                text=str(item.get("text", "")),
            )
            for item in raw_result.get("pages", [])
        ]

    # Build gzipped JSON artifact for S3 (`extracted.gz`).
    extracted_doc = {
        "page_count": page_count,
        "extraction_truncated": extraction_truncated,
        "pages": [{"page_number": p.page_number, "text": p.text} for p in pages],
    }
    extracted_json = json.dumps(extracted_doc, ensure_ascii=False).encode("utf-8")
    extracted_gzip_bytes = gzip.compress(extracted_json, compresslevel=6)

    # Build overlapping page-aware chunks preserving exact 1-based page_number.
    all_chunks: list[ArtifactChunk] = []
    next_chunk_idx = 0
    fts_parts: list[str] = []
    for page in pages:
        cleaned_page = normalize_text_for_fts(page.text)
        if cleaned_page:
            fts_parts.append(cleaned_page)
            page_chunks = chunk_text(
                cleaned_page,
                artifact_name=artifact_name,
                kind="pdf",
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
                page_number=page.page_number,
                start_index=next_chunk_idx,
            )
            all_chunks.extend(page_chunks)
            next_chunk_idx += len(page_chunks)

    fts_text = normalize_text_for_fts("\n\n".join(fts_parts))
    return PDFExtractionResult(
        pages=pages,
        page_count=page_count,
        extraction_truncated=extraction_truncated,
        fts_text=fts_text,
        extracted_gzip_bytes=extracted_gzip_bytes,
        chunks=all_chunks,
    )


async def extract_pdf_async(
    pdf_bytes: bytes,
    *,
    artifact_name: str = "document.pdf",
    timeout_seconds: float = DEFAULT_PDF_TIMEOUT_SECONDS,
    max_pages: int = DEFAULT_PDF_MAX_PAGES,
    max_text_bytes: int = DEFAULT_PDF_MAX_TEXT_BYTES,
    max_memory_mb: int = DEFAULT_PDF_MAX_MEMORY_MB,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
) -> PDFExtractionResult:
    """Async wrapper running isolated PDF extraction off the event loop."""
    return await asyncio.to_thread(
        extract_pdf_bytes,
        pdf_bytes,
        artifact_name=artifact_name,
        timeout_seconds=timeout_seconds,
        max_pages=max_pages,
        max_text_bytes=max_text_bytes,
        max_memory_mb=max_memory_mb,
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
    )
