"""Safe raster image verification, EXIF stripping, and WebP thumbnail generation (§5.3)."""

from __future__ import annotations

import asyncio
import io
import warnings
from dataclasses import dataclass

from PIL import Image, ImageOps, UnidentifiedImageError

from workbench.core.errors import ValidationError

MAX_IMAGE_PIXELS = 40_000_000  # 40 megapixels decompression-bomb guard (§5.3)
MAX_IMAGE_DIMENSION = 12_000  # Max width or height in pixels (§5.3)
DEFAULT_THUMB_MAX_DIMENSION = 512
DEFAULT_THUMB_QUALITY = 82
ALLOWED_PIL_FORMATS: frozenset[str] = frozenset({"PNG", "JPEG", "WEBP", "GIF"})

# Enforce module-level Pillow decompression bomb guard immediately on import.
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS


@dataclass(frozen=True, slots=True)
class ProcessedImage:
    """Validated image metadata and EXIF-stripped WebP thumbnail bytes."""

    source_format: str
    width: int
    height: int
    thumb_width: int
    thumb_height: int
    thumb_bytes: bytes
    thumb_content_type: str = "image/webp"


def _validate_dimensions(
    width: int,
    height: int,
    *,
    max_pixels: int,
    max_dimension: int,
) -> None:
    if width <= 0 or height <= 0:
        raise ValidationError(
            "Image dimensions must be positive.",
            code="INVALID_IMAGE_DIMENSIONS",
        )
    if width > max_dimension or height > max_dimension:
        raise ValidationError(
            f"Image dimensions ({width}x{height}) exceed maximum allowed "
            f"({max_dimension}x{max_dimension}).",
            code="IMAGE_DIMENSIONS_EXCEEDED",
            details={"width": width, "height": height, "max_dimension": max_dimension},
        )
    if width * height > max_pixels:
        raise ValidationError(
            f"Image pixel count ({width * height}) exceeds decompression-bomb limit "
            f"({max_pixels} pixels).",
            code="IMAGE_DECOMPRESSION_BOMB",
            details={"width": width, "height": height, "max_pixels": max_pixels},
        )


def process_image_bytes(
    image_bytes: bytes,
    *,
    max_thumb_dimension: int = DEFAULT_THUMB_MAX_DIMENSION,
    thumb_quality: int = DEFAULT_THUMB_QUALITY,
    max_pixels: int = MAX_IMAGE_PIXELS,
    max_dimension: int = MAX_IMAGE_DIMENSION,
) -> ProcessedImage:
    """Validate raster image bytes, strip all EXIF/ICC metadata, and render `thumb.webp` (§5.3)."""
    if not image_bytes:
        raise ValidationError("Image payload is empty.", code="EMPTY_IMAGE")

    prev_limit = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = max_pixels
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)

            # Pass 1: Structural verify() + format & header dimension guard before pixel decode.
            try:
                with Image.open(io.BytesIO(image_bytes)) as probe:
                    source_format = (probe.format or "").upper()
                    if source_format not in ALLOWED_PIL_FORMATS:
                        raise ValidationError(
                            f"Unsupported image format '{source_format or 'unknown'}'. "
                            "Allowed: PNG, JPEG, WEBP, GIF.",
                            code="UNSUPPORTED_IMAGE_FORMAT",
                        )
                    _validate_dimensions(
                        probe.width,
                        probe.height,
                        max_pixels=max_pixels,
                        max_dimension=max_dimension,
                    )
                    probe.verify()
            except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
                raise ValidationError(
                    "Image rejected by decompression-bomb pixel limit.",
                    code="IMAGE_DECOMPRESSION_BOMB",
                ) from exc
            except ValidationError:
                raise
            except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
                raise ValidationError(
                    f"Corrupt or unreadable image file: {exc}",
                    code="INVALID_IMAGE_FILE",
                ) from exc

            # Pass 2: Full decode, frame-0 selection for animations, EXIF transpose, metadata strip.
            try:
                with Image.open(io.BytesIO(image_bytes)) as raw_img:
                    if getattr(raw_img, "is_animated", False):
                        raw_img.seek(0)
                    raw_img.load()
                    oriented = ImageOps.exif_transpose(raw_img)
                    if oriented is None:
                        oriented = raw_img

                    width, height = oriented.size
                    _validate_dimensions(
                        width,
                        height,
                        max_pixels=max_pixels,
                        max_dimension=max_dimension,
                    )

                    has_alpha = oriented.mode in ("RGBA", "LA", "PA") or (
                        oriented.mode == "P" and "transparency" in oriented.info
                    )
                    target_mode = "RGBA" if has_alpha else "RGB"
                    converted = (
                        oriented if oriented.mode == target_mode else oriented.convert(target_mode)
                    )

                    # Copy raw pixels into a brand-new image so ALL EXIF, ICC, XMP, and text chunks
                    # are completely stripped (§5.3).
                    clean = Image.new(target_mode, converted.size)
                    clean.paste(converted)

                    clean.thumbnail(
                        (max_thumb_dimension, max_thumb_dimension),
                        Image.Resampling.LANCZOS,
                    )
                    thumb_width, thumb_height = clean.size

                    out_buf = io.BytesIO()
                    clean.save(
                        out_buf,
                        format="WEBP",
                        quality=thumb_quality,
                        method=4,
                    )
                    thumb_bytes = out_buf.getvalue()
            except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
                raise ValidationError(
                    "Image rejected by decompression-bomb pixel limit.",
                    code="IMAGE_DECOMPRESSION_BOMB",
                ) from exc
            except ValidationError:
                raise
            except (UnidentifiedImageError, OSError, ValueError) as exc:
                raise ValidationError(
                    f"Failed to decode or thumbnail image: {exc}",
                    code="IMAGE_PROCESSING_FAILED",
                ) from exc
    finally:
        Image.MAX_IMAGE_PIXELS = prev_limit if prev_limit is not None else MAX_IMAGE_PIXELS

    return ProcessedImage(
        source_format=source_format,
        width=width,
        height=height,
        thumb_width=thumb_width,
        thumb_height=thumb_height,
        thumb_bytes=thumb_bytes,
    )


async def process_image_async(
    image_bytes: bytes,
    *,
    max_thumb_dimension: int = DEFAULT_THUMB_MAX_DIMENSION,
    thumb_quality: int = DEFAULT_THUMB_QUALITY,
    max_pixels: int = MAX_IMAGE_PIXELS,
    max_dimension: int = MAX_IMAGE_DIMENSION,
) -> ProcessedImage:
    """Async wrapper running Pillow image processing off the event loop."""
    return await asyncio.to_thread(
        process_image_bytes,
        image_bytes,
        max_thumb_dimension=max_thumb_dimension,
        thumb_quality=thumb_quality,
        max_pixels=max_pixels,
        max_dimension=max_dimension,
    )
