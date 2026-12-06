"""Safe artifact hydration (/workspace/inputs/) and output promotion (/workspace/outputs/).

Enforces strict path sanitization, output count/size caps, room quota checks, and
content-based MIME/kind re-classification (never trusting filename extensions alone).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Literal

from workbench.sandbox.protocol import (
    SandboxHandle,
    SandboxManager,
    SandboxSecurityError,
    validate_sandbox_rel_path,
)

ArtifactKind = Literal[
    "text",
    "markdown",
    "code",
    "json",
    "csv",
    "log",
    "html",
    "svg",
    "pdf",
    "image",
]

DEFAULT_MAX_OUTPUT_FILES = 20
DEFAULT_MAX_OUTPUT_FILE_BYTES = 25 * 1024 * 1024  # 25 MiB
DEFAULT_MAX_OUTPUT_TOTAL_BYTES = 50 * 1024 * 1024  # 50 MiB
DEFAULT_MAX_INPUT_FILE_BYTES = 100 * 1024 * 1024  # 100 MiB

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"
_GIF87_MAGIC = b"GIF87a"
_GIF89_MAGIC = b"GIF89a"
_PDF_MAGIC = b"%PDF-"

_SVG_RE = re.compile(r"<\s*svg(?:\s|>|/)", re.IGNORECASE)
_HTML_PREFIX_RE = re.compile(
    r"^\s*(?:<!doctype\s+html\b|<\s*html\b|<\s*head\b|<\s*body\b|<\s*script\b|<\s*iframe\b)",
    re.IGNORECASE,
)
_HTML_TAG_RE = re.compile(
    r"<\s*(?:script|iframe|object|embed|html|head|body)\b", re.IGNORECASE
)

_CODE_EXTENSIONS: dict[str, str] = {
    ".py": "text/x-python",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".ts": "text/typescript",
    ".tsx": "text/typescript",
    ".jsx": "text/javascript",
    ".sh": "text/x-shellscript",
    ".bash": "text/x-shellscript",
    ".sql": "text/x-sql",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".toml": "application/toml",
    ".css": "text/css",
    ".xml": "application/xml",
    ".go": "text/x-go",
    ".rs": "text/x-rust",
    ".java": "text/x-java-source",
    ".c": "text/x-c",
    ".cpp": "text/x-c++",
    ".h": "text/x-c",
    ".rb": "text/x-ruby",
}


@dataclass(slots=True)
class ClassifiedArtifact:
    """Result of content-based MIME and Workbench artifact kind classification."""

    kind: ArtifactKind
    mime_type: str


@dataclass(slots=True)
class InputArtifactSpec:
    """Authorized room artifact to hydrate into `/workspace/inputs/`."""

    rel_path: str
    stream_factory: Callable[[], AsyncIterator[bytes]]
    size_bytes: int | None = None


@dataclass(slots=True)
class PromotedOutput:
    """Validated regular file pulled from `/workspace/outputs/` ready for S3 promotion."""

    rel_path: str
    filename: str
    kind: ArtifactKind
    mime_type: str
    size_bytes: int
    sha256: str
    content: bytes


@dataclass(slots=True)
class SkippedOutput:
    """Record of an output file skipped due to caps, quota, or security policy."""

    rel_path: str
    reason: str


@dataclass(slots=True)
class PromotionReport:
    """Outcome of syncing `/workspace/outputs/` back to the control plane."""

    promoted: list[PromotedOutput] = field(default_factory=list)
    skipped: list[SkippedOutput] = field(default_factory=list)
    total_promoted_bytes: int = 0


def sanitize_workspace_path(rel_path: str) -> str:
    """Validate and normalize a relative path for `/workspace/inputs` or `/workspace/outputs`."""
    return validate_sandbox_rel_path(rel_path)


def classify_artifact_content(filename: str, content_bytes: bytes) -> ClassifiedArtifact:
    """Classify artifact kind and MIME strictly by magic bytes and content sniffing.

    Security invariants (TRD §5.3 & §7.3):
    - Never trusts filename extension alone.
    - PDF requires `%PDF-` magic header at offset 0.
    - Raster images require PNG, JPEG, GIF, or WebP magic bytes.
    - SVG (`<svg...`) is ALWAYS classified as `svg` (`image/svg+xml`), NEVER `image`.
    - HTML content (even disguised with `.txt`/`.png` extension) is ALWAYS classified as `html`.
    - Unknown/executable binary files (e.g. ELF, Mach-O, ZIP, random bytes with NUL) are rejected.
    """
    head = content_bytes[:4096]
    ext = PurePosixPath(filename).suffix.lower()

    # 1. Inspect allowlisted binary magic signatures first.
    if head.startswith(_PDF_MAGIC):
        return ClassifiedArtifact(kind="pdf", mime_type="application/pdf")
    if head.startswith(_PNG_MAGIC):
        return ClassifiedArtifact(kind="image", mime_type="image/png")
    if head.startswith(_JPEG_MAGIC):
        return ClassifiedArtifact(kind="image", mime_type="image/jpeg")
    if head.startswith(_GIF87_MAGIC) or head.startswith(_GIF89_MAGIC):
        return ClassifiedArtifact(kind="image", mime_type="image/gif")
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ClassifiedArtifact(kind="image", mime_type="image/webp")

    # 2. Reject any other binary payloads (NUL bytes or invalid UTF-8).
    if b"\x00" in content_bytes:
        raise SandboxSecurityError(
            f"Disallowed binary content (contains NUL bytes) in {filename!r}"
        )
    try:
        text_sample = head.decode("utf-8")
        # Ensure full payload is valid UTF-8 so binary tails cannot smuggle past.
        content_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SandboxSecurityError(
            f"Disallowed non-UTF-8 binary content in {filename!r}"
        ) from exc

    stripped = text_sample.lstrip("\ufeff \t\r\n")

    # 3. Sniff SVG / HTML regardless of filename extension (XSS defense).
    disguisable_exts = (
        ".svg",
        ".xml",
        ".txt",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".pdf",
        "",
    )
    if _SVG_RE.search(stripped[:2048]) and (
        stripped.lower().startswith("<svg")
        or stripped.lower().startswith("<?xml")
        or stripped.lower().startswith("<!doctype svg")
        or ext in disguisable_exts
    ):
        return ClassifiedArtifact(kind="svg", mime_type="image/svg+xml")

    if ext == ".svg":
        return ClassifiedArtifact(kind="svg", mime_type="image/svg+xml")

    if _HTML_PREFIX_RE.match(stripped) or (
        ext in (".html", ".htm", ".xhtml")
    ) or (
        ext in (".txt", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf", "")
        and _HTML_TAG_RE.search(stripped[:2048])
    ):
        return ClassifiedArtifact(kind="html", mime_type="text/html")

    # 4. Safe text-based artifact classification.
    if ext == ".json":
        try:
            json.loads(content_bytes.decode("utf-8"))
            return ClassifiedArtifact(kind="json", mime_type="application/json")
        except json.JSONDecodeError:
            return ClassifiedArtifact(kind="text", mime_type="text/plain")

    if ext == ".csv":
        return ClassifiedArtifact(kind="csv", mime_type="text/csv")

    if ext in (".md", ".markdown"):
        return ClassifiedArtifact(kind="markdown", mime_type="text/markdown")

    if ext == ".log":
        return ClassifiedArtifact(kind="log", mime_type="text/plain")

    if ext in _CODE_EXTENSIONS:
        return ClassifiedArtifact(kind="code", mime_type=_CODE_EXTENSIONS[ext])

    return ClassifiedArtifact(kind="text", mime_type="text/plain")


class WorkspaceSync:
    """Coordinates safe artifact hydration into inputs/ and promotion from outputs/."""

    def __init__(
        self,
        manager: SandboxManager,
        *,
        max_output_files: int = DEFAULT_MAX_OUTPUT_FILES,
        max_output_file_bytes: int = DEFAULT_MAX_OUTPUT_FILE_BYTES,
        max_output_total_bytes: int = DEFAULT_MAX_OUTPUT_TOTAL_BYTES,
        max_input_file_bytes: int = DEFAULT_MAX_INPUT_FILE_BYTES,
    ) -> None:
        self._manager = manager
        self.max_output_files = max_output_files
        self.max_output_file_bytes = max_output_file_bytes
        self.max_output_total_bytes = max_output_total_bytes
        self.max_input_file_bytes = max_input_file_bytes

    async def hydrate_inputs(
        self,
        handle: SandboxHandle,
        artifacts: Sequence[InputArtifactSpec],
    ) -> list[str]:
        """Stream authorized room artifacts into `/workspace/inputs/`."""
        hydrated: list[str] = []
        for spec in artifacts:
            clean_path = sanitize_workspace_path(spec.rel_path)
            if spec.size_bytes is not None and spec.size_bytes > self.max_input_file_bytes:
                raise SandboxSecurityError(
                    f"Input artifact {clean_path!r} exceeds max size {self.max_input_file_bytes}"
                )

            async def _bounded_stream(
                factory: Callable[[], AsyncIterator[bytes]] = spec.stream_factory,
                path_label: str = clean_path,
            ) -> AsyncIterator[bytes]:
                seen = 0
                async for chunk in factory():
                    seen += len(chunk)
                    if seen > self.max_input_file_bytes:
                        raise SandboxSecurityError(
                            f"Input artifact {path_label!r} stream exceeded size cap"
                        )
                    yield chunk

            await self._manager.push_input_file(handle, clean_path, _bounded_stream())
            hydrated.append(clean_path)
        return hydrated

    async def promote_outputs(
        self,
        handle: SandboxHandle,
        *,
        room_quota_remaining_bytes: int | None = None,
        on_promote: Callable[[PromotedOutput], Awaitable[Any]] | None = None,
    ) -> PromotionReport:
        """Pull regular files from `/workspace/outputs/`, validate, classify, and promote."""
        report = PromotionReport()
        listed = await self._manager.list_output_files(handle)

        for info in listed:
            try:
                clean_path = sanitize_workspace_path(info.path)
            except SandboxSecurityError as exc:
                report.skipped.append(SkippedOutput(rel_path=info.path, reason=str(exc)))
                continue

            if len(report.promoted) >= self.max_output_files:
                report.skipped.append(
                    SkippedOutput(rel_path=clean_path, reason="max_output_files_exceeded")
                )
                continue

            if info.size_bytes > self.max_output_file_bytes:
                report.skipped.append(
                    SkippedOutput(rel_path=clean_path, reason="max_output_file_bytes_exceeded")
                )
                continue

            if report.total_promoted_bytes + info.size_bytes > self.max_output_total_bytes:
                report.skipped.append(
                    SkippedOutput(rel_path=clean_path, reason="max_output_total_bytes_exceeded")
                )
                continue

            if (
                room_quota_remaining_bytes is not None
                and report.total_promoted_bytes + info.size_bytes > room_quota_remaining_bytes
            ):
                report.skipped.append(
                    SkippedOutput(rel_path=clean_path, reason="room_storage_quota_exceeded")
                )
                continue

            # Stream file from runner and independently enforce byte caps & SHA-256.
            buf = bytearray()
            exceeded = False
            async for chunk in self._manager.pull_output_file(handle, clean_path):
                if (
                    len(buf) + len(chunk) > self.max_output_file_bytes
                    or report.total_promoted_bytes + len(buf) + len(chunk)
                    > self.max_output_total_bytes
                    or (
                        room_quota_remaining_bytes is not None
                        and report.total_promoted_bytes + len(buf) + len(chunk)
                        > room_quota_remaining_bytes
                    )
                ):
                    exceeded = True
                    break
                buf.extend(chunk)

            if exceeded:
                report.skipped.append(
                    SkippedOutput(rel_path=clean_path, reason="stream_size_cap_exceeded")
                )
                continue

            raw_bytes = bytes(buf)
            actual_sha256 = hashlib.sha256(raw_bytes).hexdigest()
            filename = PurePosixPath(clean_path).name

            try:
                classified = classify_artifact_content(filename, raw_bytes)
            except SandboxSecurityError as exc:
                report.skipped.append(SkippedOutput(rel_path=clean_path, reason=str(exc)))
                continue

            promoted = PromotedOutput(
                rel_path=clean_path,
                filename=filename,
                kind=classified.kind,
                mime_type=classified.mime_type,
                size_bytes=len(raw_bytes),
                sha256=actual_sha256,
                content=raw_bytes,
            )
            if on_promote is not None:
                await on_promote(promoted)
            report.promoted.append(promoted)
            report.total_promoted_bytes += len(raw_bytes)

        return report
