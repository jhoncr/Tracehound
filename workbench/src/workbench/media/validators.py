"""Content validation, magic-byte verification, HTML/SVG sniffing, and safe headers (§5.2, §5.3)."""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Literal

from workbench.core.config import StorageConfig
from workbench.core.errors import QuotaExceededError, ValidationError
from workbench.core.models import ArtifactKind

TEXT_LIKE_KINDS: frozenset[ArtifactKind] = frozenset(
    {"text", "markdown", "code", "json", "csv", "log", "html", "svg"}
)
SANDBOXED_MARKUP_KINDS: frozenset[ArtifactKind] = frozenset({"html", "svg"})
BINARY_KINDS: frozenset[ArtifactKind] = frozenset({"pdf", "image"})
ALL_ARTIFACT_KINDS: frozenset[ArtifactKind] = TEXT_LIKE_KINDS | BINARY_KINDS

# Default size limits (§5.2, §5.3)
DEFAULT_MAX_INLINE_BYTES = 2 * 1024 * 1024  # 2 MiB
DEFAULT_MAX_TEXT_BYTES = 10 * 1024 * 1024  # 10 MiB
DEFAULT_MAX_IMAGE_BYTES = 25 * 1024 * 1024  # 25 MiB
DEFAULT_MAX_PDF_BYTES = 100 * 1024 * 1024  # 100 MiB

# CSP injected for sandboxed HTML/SVG iframe previews (§5.3)
SANDBOXED_HTML_CSP = (
    "default-src 'none'; "
    "script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; "
    "img-src data: blob:; "
    "font-src data:; "
    "connect-src 'none'; "
    "form-action 'none'; "
    "base-uri 'none';"
)
SANDBOXED_DOWNLOAD_CSP = "default-src 'none'; sandbox"

# Allowed raster image MIME types & magic signatures
RASTER_IMAGE_MIMES: dict[str, str] = {
    "png": "image/png",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
}

_KNOWN_DISALLOWED_BINARY_PREFIXES: tuple[tuple[bytes, str], ...] = (
    (b"\x7fELF", "ELF executable"),
    (b"PK\x03\x04", "ZIP archive"),
    (b"PK\x05\x06", "ZIP archive"),
    (b"\x1f\x8b\x08", "GZIP archive"),
    (b"BZh", "BZIP2 archive"),
    (b"\xfd7zXZ\x00", "XZ archive"),
    (b"7z\xbc\xaf\x27\x1c", "7z archive"),
    (b"Rar!\x1a\x07", "RAR archive"),
    (b"\xca\xfe\xba\xbe", "Mach-O/Java class binary"),
    (b"\xcf\xfa\xed\xfe", "Mach-O binary"),
    (b"\xfe\xed\xfa\xcf", "Mach-O binary"),
    (b"\xce\xfa\xed\xfe", "Mach-O binary"),
    (b"\xfe\xed\xfa\xce", "Mach-O binary"),
    (b"\x00asm", "WebAssembly binary"),
    (b"SQLite format 3\x00", "SQLite database"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "OLE2 compound binary"),
)

_SVG_MIME_SET = frozenset({"image/svg+xml", "image/svg"})
_HTML_MIME_SET = frozenset({"text/html", "application/xhtml+xml"})

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_UNSAFE_FILENAME_CHARS_RE = re.compile(r'[^A-Za-z0-9._\- ()\[\]]+')
_WHITESPACE_RE = re.compile(r"\s+")
_XML_DECL_OR_PI_RE = re.compile(r"^\s*<\?.*?\?>", re.DOTALL)
_HTML_COMMENT_RE = re.compile(r"^\s*<!--.*?-->", re.DOTALL)
_DOCTYPE_SVG_RE = re.compile(r"^\s*<!doctype\s+svg\b[^>]*>", re.IGNORECASE | re.DOTALL)
_DOCTYPE_HTML_RE = re.compile(r"^\s*<!doctype\s+html\b[^>]*>", re.IGNORECASE | re.DOTALL)
_DOCTYPE_GENERIC_RE = re.compile(r"^\s*<!doctype\b[^>]*>", re.IGNORECASE | re.DOTALL)
_SVG_ROOT_RE = re.compile(r"^\s*<svg(?:\s|>|/)", re.IGNORECASE)
_HTML_ROOT_RE = re.compile(
    r"^\s*<(?:html|head|body|script|iframe|frameset|object|embed|applet|style|meta|link|title)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class ContentClassification:
    """Result of sniffing and validating uploaded artifact bytes."""

    kind: ArtifactKind
    mime_type: str
    detected_format: str
    reclassified_markup: bool = False


def max_bytes_for_kind(
    kind: ArtifactKind,
    *,
    inline: bool = False,
    storage_config: StorageConfig | None = None,
) -> int:
    """Return the maximum permitted byte size for an artifact kind (§5.2, §5.3)."""
    if inline:
        if kind not in TEXT_LIKE_KINDS:
            raise ValidationError(
                f"Inline upload is only supported for text/code/HTML/SVG artifacts, not '{kind}'.",
                code="INLINE_KIND_NOT_ALLOWED",
                details={"kind": kind},
            )
        return storage_config.max_inline_bytes if storage_config else DEFAULT_MAX_INLINE_BYTES

    if kind == "pdf":
        return storage_config.max_pdf_bytes if storage_config else DEFAULT_MAX_PDF_BYTES
    if kind == "image":
        return storage_config.max_image_bytes if storage_config else DEFAULT_MAX_IMAGE_BYTES
    if kind in TEXT_LIKE_KINDS:
        return storage_config.max_text_bytes if storage_config else DEFAULT_MAX_TEXT_BYTES
    raise ValidationError(f"Unsupported artifact kind: '{kind}'.", code="INVALID_ARTIFACT_KIND")


def enforce_size_limit(
    kind: ArtifactKind,
    size_bytes: int,
    *,
    inline: bool = False,
    storage_config: StorageConfig | None = None,
) -> int:
    """Validate that `size_bytes` fits within per-kind limits; raises 413/422 on violation."""
    if size_bytes < 0:
        raise ValidationError("File size cannot be negative.", code="INVALID_FILE_SIZE")
    if size_bytes == 0 and not inline:
        raise ValidationError("Uploaded file cannot be empty.", code="EMPTY_UPLOAD")
    limit = max_bytes_for_kind(kind, inline=inline, storage_config=storage_config)
    if size_bytes > limit:
        raise QuotaExceededError(
            f"Artifact size ({size_bytes} bytes) exceeds maximum allowed for '{kind}' "
            f"({limit} bytes).",
            code="FILE_SIZE_LIMIT_EXCEEDED",
            details={"kind": kind, "size_bytes": size_bytes, "max_bytes": limit, "inline": inline},
        )
    return limit


def normalize_mime_type(mime_type: str) -> str:
    """Strip parameters (e.g. '; charset=utf-8') and normalize MIME type to lowercase."""
    base = mime_type.split(";", 1)[0].strip().lower()
    return base or "application/octet-stream"


def validate_artifact_name(name: str) -> str:
    """Validate a room artifact display name (no path traversal or control chars)."""
    cleaned = name.strip()
    if not cleaned or len(cleaned) > 255:
        raise ValidationError(
            "Artifact name must be between 1 and 255 characters.",
            code="INVALID_ARTIFACT_NAME",
        )
    if _CONTROL_CHARS_RE.search(cleaned):
        raise ValidationError(
            "Artifact name cannot contain control characters.",
            code="INVALID_ARTIFACT_NAME",
        )
    if "/" in cleaned or "\\" in cleaned or cleaned in (".", "..") or ".." in cleaned.split("/"):
        raise ValidationError(
            "Artifact name cannot contain path separators or traversal segments.",
            code="INVALID_ARTIFACT_NAME",
        )
    return cleaned


def sanitize_filename(name: str, *, default: str = "artifact") -> str:
    """Sanitize a filename for safe HTTP Content-Disposition headers (§5.3)."""
    # Strip any directory components first.
    leaf = name.replace("\\", "/").rsplit("/", 1)[-1]
    leaf = _CONTROL_CHARS_RE.sub("", leaf).strip()
    leaf = leaf.strip(". ")
    leaf = _UNSAFE_FILENAME_CHARS_RE.sub("_", leaf)
    leaf = re.sub(r"_+", "_", leaf).strip("._ ")
    if not leaf or leaf in (".", ".."):
        return default
    if len(leaf) > 200:
        stem, dot, ext = leaf.rpartition(".")
        if dot and ext and len(ext) <= 16:
            leaf = f"{stem[: 200 - len(ext) - 1]}.{ext}"
        else:
            leaf = leaf[:200]
    return leaf


def build_content_disposition(
    filename: str,
    *,
    disposition: Literal["attachment", "inline"] = "attachment",
) -> str:
    """Build an injection-safe Content-Disposition header value (§5.3)."""
    if disposition not in ("attachment", "inline"):
        raise ValidationError("Invalid Content-Disposition mode.", code="INVALID_DISPOSITION")
    safe_ascii = sanitize_filename(filename)
    # Remove any remaining quotes or backslashes defensively.
    safe_ascii = safe_ascii.replace('"', "_").replace("\\", "_").replace(";", "_")
    encoded = urllib.parse.quote(safe_ascii, safe="")
    return f'{disposition}; filename="{safe_ascii}"; filename*=UTF-8\'\'{encoded}'


def detect_magic_format(header: bytes) -> str | None:
    """Detect known binary media/document magic signatures from leading bytes."""
    if header.startswith(b"%PDF-"):
        return "pdf"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if header.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "webp"
    for prefix, label in _KNOWN_DISALLOWED_BINARY_PREFIXES:
        if header.startswith(prefix):
            return f"disallowed:{label}"
    # PE/DOS executable (MZ + NUL bytes in header)
    if header.startswith(b"MZ") and b"\x00" in header[:256]:
        return "disallowed:PE/DOS executable"
    return None


def _decode_utf8_sample(data: bytes, *, is_prefix_sample: bool = False) -> str:
    """Validate UTF-8 encoding, tolerating a split trailing codepoint on prefix reads."""
    if b"\x00" in data:
        raise ValidationError(
            "Binary NUL bytes are not allowed in text/markup artifacts.",
            code="BINARY_CONTENT_IN_TEXT",
        )
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        if is_prefix_sample and len(data) > 4:
            # Trim up to 3 trailing bytes in case a 4096-byte Range cut mid-codepoint.
            for trim in (1, 2, 3):
                try:
                    return data[:-trim].decode("utf-8")
                except UnicodeDecodeError:
                    continue
        raise ValidationError(
            "File content is not valid UTF-8 text.",
            code="INVALID_UTF8",
        ) from exc


def sniff_markup_kind(text: str) -> Literal["svg", "html"] | None:
    """Sniff disguised SVG/HTML markup even after BOM, XML declarations, and HTML comments.

    Explicitly catches payloads like `<!-- comment --><svg onload=...>`,
    `<?xml version="1.0"?><!-- x --><svg>`, and `<!-- banner --><!DOCTYPE html>`.
    """
    remaining = text.lstrip("\ufeff \t\r\n")
    if not remaining:
        return None

    saw_doctype_svg = False
    saw_doctype_html = False

    # Iteratively strip leading XML declarations, processing instructions, comments, and doctypes.
    # Bounded loop prevents pathological backtracking on crafted inputs.
    for _ in range(64):
        remaining = remaining.lstrip(" \t\r\n")
        if not remaining:
            break
        m = _XML_DECL_OR_PI_RE.match(remaining)
        if m:
            remaining = remaining[m.end() :]
            continue
        m = _HTML_COMMENT_RE.match(remaining)
        if m:
            remaining = remaining[m.end() :]
            continue
        if _DOCTYPE_SVG_RE.match(remaining):
            saw_doctype_svg = True
            m = _DOCTYPE_SVG_RE.match(remaining)
            assert m is not None
            remaining = remaining[m.end() :]
            continue
        if _DOCTYPE_HTML_RE.match(remaining):
            saw_doctype_html = True
            m = _DOCTYPE_HTML_RE.match(remaining)
            assert m is not None
            remaining = remaining[m.end() :]
            continue
        m = _DOCTYPE_GENERIC_RE.match(remaining)
        if m:
            remaining = remaining[m.end() :]
            continue
        break

    if saw_doctype_svg or _SVG_ROOT_RE.match(remaining):
        return "svg"
    if saw_doctype_html or _HTML_ROOT_RE.match(remaining):
        return "html"

    # Also catch an unclosed comment prefix followed by <svg or <script in a prefix snippet.
    lower_head = remaining[:2048].lower()
    if "<svg" in lower_head and (
        "xmlns=\"http://www.w3.org/2000/svg\"" in lower_head
        or "xmlns='http://www.w3.org/2000/svg'" in lower_head
        or re.search(r"<svg\b[^>]*>", lower_head) is not None
    ):
        return "svg"
    return None


def validate_declared_kind_and_mime(kind: ArtifactKind, mime_type: str) -> str:
    """Pre-upload validation of declared kind & MIME before quota reservation (§5.2, §5.3)."""
    if kind not in ALL_ARTIFACT_KINDS:
        raise ValidationError(f"Unsupported artifact kind: '{kind}'.", code="INVALID_ARTIFACT_KIND")
    norm_mime = normalize_mime_type(mime_type)

    # SVG must NEVER be classified as raster image (§5.3).
    if kind == "image" and norm_mime in _SVG_MIME_SET:
        raise ValidationError(
            "SVG files ('image/svg+xml') must be uploaded with kind='svg', never kind='image'.",
            code="SVG_NOT_ALLOWED_AS_IMAGE",
        )
    if kind == "image" and norm_mime not in set(RASTER_IMAGE_MIMES.values()):
        raise ValidationError(
            f"Unsupported raster image MIME type '{norm_mime}'. "
            "Allowed: image/png, image/jpeg, image/webp, image/gif.",
            code="UNSUPPORTED_IMAGE_MIME",
            details={"mime_type": norm_mime},
        )
    if kind == "pdf" and norm_mime not in ("application/pdf", "application/x-pdf"):
        raise ValidationError(
            f"PDF artifacts must declare 'application/pdf', got '{norm_mime}'.",
            code="INVALID_PDF_MIME",
            details={"mime_type": norm_mime},
        )
    return norm_mime


def classify_and_verify_bytes(
    data: bytes,
    *,
    declared_kind: ArtifactKind,
    declared_mime: str,
    is_prefix_sample: bool = False,
) -> ContentClassification:
    """Verify uploaded bytes against magic headers, UTF-8 validity, and SVG/HTML sniffing."""
    norm_mime = validate_declared_kind_and_mime(declared_kind, declared_mime)
    magic = detect_magic_format(data)

    if magic is not None and magic.startswith("disallowed:"):
        raise ValidationError(
            f"Unsupported binary file format rejected ({magic.split(':', 1)[1]}).",
            code="UNSUPPORTED_BINARY_FORMAT",
            details={"detected": magic},
        )

    # --- PDF ---
    if declared_kind == "pdf":
        if magic != "pdf":
            raise ValidationError(
                "File header does not match '%PDF-' magic bytes.",
                code="MAGIC_BYTES_MISMATCH",
                details={"declared_kind": declared_kind, "detected": magic or "unknown"},
            )
        return ContentClassification(
            kind="pdf",
            mime_type="application/pdf",
            detected_format="pdf",
        )

    # --- Raster Image ---
    if declared_kind == "image":
        if magic in RASTER_IMAGE_MIMES:
            detected_mime = RASTER_IMAGE_MIMES[magic]
            if norm_mime != detected_mime:
                raise ValidationError(
                    f"Declared MIME '{norm_mime}' does not match detected image format "
                    f"'{detected_mime}'.",
                    code="MAGIC_BYTES_MISMATCH",
                    details={"declared_mime": norm_mime, "detected_mime": detected_mime},
                )
            return ContentClassification(
                kind="image",
                mime_type=detected_mime,
                detected_format=magic,
            )
        # Check if an attacker disguised SVG/HTML as a raster image!
        if b"\x00" not in data:
            try:
                sample_text = _decode_utf8_sample(data, is_prefix_sample=is_prefix_sample)
            except ValidationError:
                sample_text = ""
            if sample_text:
                markup = sniff_markup_kind(sample_text)
                if markup == "svg":
                    raise ValidationError(
                        "Disguised SVG content rejected for raster 'image' upload; use kind='svg'.",
                        code="SVG_NOT_ALLOWED_AS_IMAGE",
                    )
                if markup == "html":
                    raise ValidationError(
                        "Disguised HTML content rejected for raster 'image' upload.",
                        code="MAGIC_BYTES_MISMATCH",
                    )
        raise ValidationError(
            "File header does not match PNG, JPEG, WebP, or GIF magic bytes.",
            code="MAGIC_BYTES_MISMATCH",
            details={"declared_kind": declared_kind, "detected": magic or "unknown"},
        )

    # --- Text, Code, Markdown, JSON, CSV, Log, HTML, SVG ---
    if magic is not None:
        raise ValidationError(
            f"Binary file ({magic}) cannot be uploaded as '{declared_kind}'.",
            code="MAGIC_BYTES_MISMATCH",
            details={"declared_kind": declared_kind, "detected": magic},
        )

    text_sample = _decode_utf8_sample(data, is_prefix_sample=is_prefix_sample)
    sniffed_markup = sniff_markup_kind(text_sample)

    if sniffed_markup == "svg":
        reclassified = declared_kind != "svg"
        return ContentClassification(
            kind="svg",
            mime_type="image/svg+xml",
            detected_format="svg",
            reclassified_markup=reclassified,
        )
    if sniffed_markup == "html":
        # Preserve explicit 'svg' only if genuinely svg; otherwise classify HTML safely.
        reclassified = declared_kind != "html"
        return ContentClassification(
            kind="html",
            mime_type="text/html",
            detected_format="html",
            reclassified_markup=reclassified,
        )

    # If caller declared HTML or SVG MIME explicitly, ensure kind stays sandboxed.
    if norm_mime in _SVG_MIME_SET:
        return ContentClassification(
            kind="svg",
            mime_type="image/svg+xml",
            detected_format="svg",
            reclassified_markup=(declared_kind != "svg"),
        )
    if norm_mime in _HTML_MIME_SET:
        return ContentClassification(
            kind="html",
            mime_type="text/html",
            detected_format="html",
            reclassified_markup=(declared_kind != "html"),
        )

    return ContentClassification(
        kind=declared_kind,
        mime_type=norm_mime,
        detected_format=declared_kind,
        reclassified_markup=False,
    )


class _SafeTextExtractor(HTMLParser):
    """HTML/SVG parser that strips all tags and discards script/style/template subtrees."""

    _SKIP_TAGS: frozenset[str] = frozenset({"script", "style", "noscript", "template"})
    _BLOCK_TAGS: frozenset[str] = frozenset(
        {
            "p",
            "div",
            "br",
            "hr",
            "li",
            "tr",
            "td",
            "th",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "section",
            "article",
            "header",
            "footer",
            "title",
            "text",
            "tspan",
            "desc",
        }
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if low in self._BLOCK_TAGS:
            self._parts.append(" ")
        for attr_name, attr_val in attrs:
            if attr_val and attr_name.lower() in ("alt", "aria-label", "title"):
                cleaned = attr_val.strip()
                if cleaned:
                    self._parts.append(f" {cleaned} ")

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._skip_depth == 0 and low in self._BLOCK_TAGS:
            self._parts.append(" ")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        raw = _CONTROL_CHARS_RE.sub(" ", raw)
        return _WHITESPACE_RE.sub(" ", raw).strip()


def strip_html_svg_to_text(markup: str) -> str:
    """Safely strip HTML/SVG tags and scripts/styles into plain text for Postgres FTS (§5.3)."""
    parser = _SafeTextExtractor()
    parser.feed(markup)
    parser.close()
    return parser.get_text()
