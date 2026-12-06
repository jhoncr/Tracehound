"""Comprehensive unit and integration tests for WS-3 (Media Worker, GC & Artifacts API)."""

from __future__ import annotations

import asyncio
import gzip
import io
import json
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from PIL import Image
from pypdf import PdfWriter

from workbench.api import artifacts as artifacts_api
from workbench.auth.dependencies import (
    get_blob_store,
    get_current_user,
    get_request_id,
    get_settings,
    get_store,
    get_vector_store,
    require_csrf,
)
from workbench.core.config import StorageConfig, WorkbenchSettings
from workbench.core.errors import QuotaExceededError, ValidationError, WorkbenchError
from workbench.core.models import AuthenticatedUser, utcnow
from workbench.core.observability import JOB_DLQ_DEPTH
from workbench.media.gc import GC_ADVISORY_LOCK_KEY, SoftDeleteGC
from workbench.media.image_processor import process_image_bytes
from workbench.media.pdf_extractor import PDFExtractionError, extract_pdf_bytes
from workbench.media.text_indexer import prepare_text_artifact_for_indexing
from workbench.media.validators import (
    build_content_disposition,
    classify_and_verify_bytes,
    enforce_size_limit,
    sanitize_filename,
    sniff_markup_kind,
    strip_html_svg_to_text,
)
from workbench.media.worker import MediaWorker
from workbench.storage.blob_store import LocalFSBlobStore
from workbench.storage.postgres import InMemoryWorkbenchStore
from workbench.storage.room_vector_store import InMemoryRoomVectorStore

# ---------------------------------------------------------------------------
# Test Media Generators (Real PDFs & Real Pillow Images)
# ---------------------------------------------------------------------------


def _escape_pdf_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def build_minimal_pdf(pages: list[str]) -> bytes:
    """Build a valid multi-page PDF with real extractable Type1 Helvetica text."""
    objects: list[bytes] = []

    # 1: Catalog, 2: Pages, 3: Font (Helvetica)
    page_obj_ids: list[int] = []
    content_obj_ids: list[int] = []
    next_id = 4
    for _ in pages:
        page_obj_ids.append(next_id)
        content_obj_ids.append(next_id + 1)
        next_id += 2

    kids_str = " ".join(f"{pid} 0 R" for pid in page_obj_ids)
    objects.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    objects.append(
        f"2 0 obj\n<< /Type /Pages /Kids [{kids_str}] /Count {len(pages)} >>\nendobj\n".encode(
            "ascii"
        )
    )
    objects.append(
        b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n"
    )

    for text, pid, cid in zip(pages, page_obj_ids, content_obj_ids, strict=True):
        stream_str = f"BT /F1 12 Tf 72 720 Td ({_escape_pdf_text(text)}) Tj ET"
        stream_bytes = stream_str.encode("latin-1")
        page_obj = (
            f"{pid} 0 obj\n"
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {cid} 0 R >>\n"
            f"endobj\n"
        ).encode("ascii")
        content_obj = (
            f"{cid} 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"\nendstream\nendobj\n"
        )
        objects.append(page_obj)
        objects.append(content_obj)

    buf = io.BytesIO()
    buf.write(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(buf.tell())
        buf.write(obj)

    xref_pos = buf.tell()
    buf.write(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.write(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.write(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.write(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return buf.getvalue()


def build_encrypted_pdf(password: str = "secret") -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.encrypt(password)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def build_png_bytes(width: int = 800, height: int = 600, mode: str = "RGBA") -> bytes:
    color: Any = (30, 120, 220, 180) if mode == "RGBA" else (30, 120, 220)
    img = Image.new(mode, (width, height), color=color)
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def build_jpeg_with_exif_bytes(width: int = 1200, height: int = 600) -> bytes:
    """Create a real JPEG containing EXIF Artist + Orientation=6 (90 deg CW rotate)."""
    img = Image.new("RGB", (width, height), color=(200, 80, 40))
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: Rotate 90 CW (swaps width/height after exif_transpose)
    exif[0x013B] = "Sensitive Author Name"  # Artist tag that MUST be stripped
    out = io.BytesIO()
    img.save(out, format="JPEG", exif=exif.tobytes(), quality=85)
    return out.getvalue()


def _extract_pending_key_from_presigned_url(url: str) -> str:
    """Extract the `pending/<uuid>` key from LocalFSBlobStore's presigned URL."""
    parsed = urlparse(url)
    # LocalFSBlobStore URL format: http://localhost:9000/workbench-artifacts/pending/<uuid>?...
    idx = parsed.path.index("pending/")
    return parsed.path[idx:]


# ---------------------------------------------------------------------------
# Test App Harness
# ---------------------------------------------------------------------------


def build_test_app(
    *,
    store: InMemoryWorkbenchStore,
    blob_store: LocalFSBlobStore,
    vector_store: InMemoryRoomVectorStore,
    settings: WorkbenchSettings,
    user_holder: dict[str, AuthenticatedUser],
) -> FastAPI:
    app = FastAPI()

    @app.exception_handler(WorkbenchError)
    async def _handle_wb_error(_request: Request, exc: WorkbenchError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.to_dict(request_id="test-req-id"),
        )

    app.include_router(artifacts_api.router)

    async def _noop_csrf() -> None:
        return None

    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_blob_store] = lambda: blob_store
    app.dependency_overrides[get_vector_store] = lambda: vector_store
    app.dependency_overrides[get_current_user] = lambda: user_holder["user"]
    app.dependency_overrides[get_request_id] = lambda: "test-req-id"
    app.dependency_overrides[require_csrf] = _noop_csrf
    return app


# ---------------------------------------------------------------------------
# 1. Validators, Sniffing & HTML/SVG Stripping Tests
# ---------------------------------------------------------------------------


def test_validators_magic_bytes_and_disguised_svg_html() -> None:
    # Valid PDF & raster images pass
    pdf_res = classify_and_verify_bytes(
        b"%PDF-1.7\n...", declared_kind="pdf", declared_mime="application/pdf"
    )
    assert pdf_res.kind == "pdf"
    assert pdf_res.mime_type == "application/pdf"

    png_bytes = build_png_bytes(16, 16)
    png_res = classify_and_verify_bytes(
        png_bytes, declared_kind="image", declared_mime="image/png"
    )
    assert png_res.kind == "image"
    assert png_res.detected_format == "png"

    # Disguised SVG with HTML comment prefix MUST be detected as svg
    disguised_svg = b"<!-- harmless comment --><svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"
    assert sniff_markup_kind(disguised_svg.decode("utf-8")) == "svg"

    # Disguised SVG uploaded as image MUST be rejected
    with pytest.raises(ValidationError) as exc_img_svg:
        classify_and_verify_bytes(disguised_svg, declared_kind="image", declared_mime="image/png")
    assert exc_img_svg.value.code == "SVG_NOT_ALLOWED_AS_IMAGE"

    # Explicit image/svg+xml as kind='image' MUST be rejected
    with pytest.raises(ValidationError) as exc_mime_svg:
        classify_and_verify_bytes(
            disguised_svg, declared_kind="image", declared_mime="image/svg+xml"
        )
    assert exc_mime_svg.value.code == "SVG_NOT_ALLOWED_AS_IMAGE"

    # Disguised SVG uploaded as kind='text' is flagged & reclassified as sandboxed svg
    reclassified = classify_and_verify_bytes(
        disguised_svg, declared_kind="text", declared_mime="text/plain"
    )
    assert reclassified.kind == "svg"
    assert reclassified.mime_type == "image/svg+xml"
    assert reclassified.reclassified_markup is True

    # Unknown binary (ELF) rejected
    with pytest.raises(ValidationError) as exc_elf:
        classify_and_verify_bytes(
            b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 32,
            declared_kind="text",
            declared_mime="text/plain",
        )
    assert exc_elf.value.code == "UNSUPPORTED_BINARY_FORMAT"

    # Wrong magic bytes for PDF rejected
    with pytest.raises(ValidationError) as exc_bad_pdf:
        classify_and_verify_bytes(
            b"not a pdf at all", declared_kind="pdf", declared_mime="application/pdf"
        )
    assert exc_bad_pdf.value.code == "MAGIC_BYTES_MISMATCH"


def test_validators_size_limits_sanitization_and_html_stripper() -> None:
    cfg = StorageConfig()
    # Inline <= 2 MiB; text <= 10 MiB; image <= 25 MiB; PDF <= 100 MiB
    enforce_size_limit("text", 2 * 1024 * 1024, inline=True, storage_config=cfg)
    with pytest.raises(QuotaExceededError):
        enforce_size_limit("text", 2 * 1024 * 1024 + 1, inline=True, storage_config=cfg)
    with pytest.raises(QuotaExceededError):
        enforce_size_limit("text", 10 * 1024 * 1024 + 1, inline=False, storage_config=cfg)
    with pytest.raises(QuotaExceededError):
        enforce_size_limit("image", 25 * 1024 * 1024 + 1, inline=False, storage_config=cfg)
    with pytest.raises(QuotaExceededError):
        enforce_size_limit("pdf", 100 * 1024 * 1024 + 1, inline=False, storage_config=cfg)

    # Filename sanitization & header injection defense
    assert sanitize_filename("../../etc/passwd") == "passwd"
    disp = build_content_disposition('report"\r\nX-Injected: evil.html')
    assert "\r" not in disp and "\n" not in disp
    assert disp.startswith('attachment; filename="')

    # HTML/SVG stripper removes <script> and <style> while retaining searchable text
    html = (
        "<html><head><title>Runbook</title><style>body{color:red}</style></head>"
        "<body><h1>Outage Mitigation</h1><script>alert('xss')</script>"
        "<p>Restart pgBouncer safely.</p></body></html>"
    )
    stripped = strip_html_svg_to_text(html)
    assert "Outage Mitigation" in stripped
    assert "Restart pgBouncer safely." in stripped
    assert "alert" not in stripped
    assert "color:red" not in stripped

    idx_res = prepare_text_artifact_for_indexing(
        html.encode("utf-8"), artifact_name="runbook.html", kind="html"
    )
    assert "Outage Mitigation" in idx_res.fts_text
    assert "alert" not in idx_res.fts_text
    assert len(idx_res.chunks) == 1


# ---------------------------------------------------------------------------
# 2. Real Subprocess PDF Extraction Tests
# ---------------------------------------------------------------------------


def test_real_subprocess_pdf_extraction_multipage_and_limits() -> None:
    pdf_bytes = build_minimal_pdf(
        [
            "Page One: Tracehound Architecture Overview and PgBouncer rules.",
            "Page Two: Nutanix S3 presigned upload security and Qdrant tenant isolation.",
        ]
    )
    result = extract_pdf_bytes(
        pdf_bytes,
        artifact_name="architecture.pdf",
        timeout_seconds=30.0,
        max_pages=500,
    )
    assert result.page_count == 2
    assert result.extraction_truncated is False
    assert len(result.pages) == 2
    assert result.pages[0].page_number == 1
    assert "PgBouncer" in result.pages[0].text
    assert result.pages[1].page_number == 2
    assert "Nutanix" in result.pages[1].text

    # Verify extracted.gz round-trips as valid JSON
    extracted_doc = json.loads(gzip.decompress(result.extracted_gzip_bytes).decode("utf-8"))
    assert extracted_doc["page_count"] == 2
    assert extracted_doc["pages"][1]["page_number"] == 2
    assert "Qdrant" in extracted_doc["pages"][1]["text"]

    # Verify chunks preserve page_number
    page_nums = {c.page_number for c in result.chunks}
    assert page_nums == {1, 2}

    # Max page cap sets extraction_truncated=True
    truncated = extract_pdf_bytes(pdf_bytes, artifact_name="architecture.pdf", max_pages=1)
    assert truncated.page_count == 2
    assert truncated.extraction_truncated is True
    assert len(truncated.pages) == 1

    # Corrupt PDF fails cleanly
    with pytest.raises(PDFExtractionError) as exc_corrupt:
        extract_pdf_bytes(b"%PDF-1.4\nthis is corrupted garbage %%%")
    assert exc_corrupt.value.code == "PDF_CORRUPT_OR_INVALID"

    # Encrypted PDF fails cleanly with PDF_ENCRYPTED
    encrypted_pdf = build_encrypted_pdf("top-secret")
    with pytest.raises(PDFExtractionError) as exc_enc:
        extract_pdf_bytes(encrypted_pdf)
    assert exc_enc.value.code == "PDF_ENCRYPTED"


# ---------------------------------------------------------------------------
# 3. Real Pillow Image Processing & Decompression-Bomb Guard Tests
# ---------------------------------------------------------------------------


def test_real_pillow_image_thumbnail_exif_strip_and_bomb_guard() -> None:
    # PNG with alpha -> thumb.webp bounded to <= 512px
    png_bytes = build_png_bytes(1024, 512, mode="RGBA")
    proc_png = process_image_bytes(png_bytes, max_thumb_dimension=512)
    assert proc_png.source_format == "PNG"
    assert proc_png.width == 1024
    assert proc_png.height == 512
    assert proc_png.thumb_width == 512
    assert proc_png.thumb_height == 256
    assert proc_png.thumb_bytes[:4] == b"RIFF" and proc_png.thumb_bytes[8:12] == b"WEBP"

    # JPEG with EXIF Orientation=6 (1200x600 -> rotated to 600x1200) and Artist metadata
    jpeg_bytes = build_jpeg_with_exif_bytes(1200, 600)
    proc_jpg = process_image_bytes(jpeg_bytes, max_thumb_dimension=512)
    assert proc_jpg.source_format == "JPEG"
    # Auto-oriented via exif_transpose: width and height swapped!
    assert proc_jpg.width == 600
    assert proc_jpg.height == 1200
    assert proc_jpg.thumb_width == 256
    assert proc_jpg.thumb_height == 512
    # Verify ALL EXIF metadata is stripped from thumb.webp
    with Image.open(io.BytesIO(proc_jpg.thumb_bytes)) as thumb_img:
        assert len(thumb_img.getexif()) == 0
        assert b"Sensitive Author Name" not in proc_jpg.thumb_bytes

    # Decompression-bomb pixel cap rejection (using a low max_pixels threshold to stay fast)
    with pytest.raises(ValidationError) as exc_bomb:
        process_image_bytes(png_bytes, max_pixels=100_000)
    assert exc_bomb.value.code == "IMAGE_DECOMPRESSION_BOMB"

    # Oversized dimension bound rejection
    with pytest.raises(ValidationError) as exc_dim:
        process_image_bytes(png_bytes, max_dimension=500)
    assert exc_dim.value.code == "IMAGE_DIMENSIONS_EXCEEDED"


# ---------------------------------------------------------------------------
# 4. Artifacts REST API End-to-End Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_artifacts_api_inline_html_preview_diff_revert_and_rbac(tmp_path: Path) -> None:
    store = InMemoryWorkbenchStore()
    blob_store = LocalFSBlobStore(tmp_path / "blobs")
    vector_store = InMemoryRoomVectorStore()
    settings = WorkbenchSettings(
        storage=StorageConfig(backend="local_fs", local_root_dir=str(tmp_path / "blobs"))
    )

    owner = AuthenticatedUser(subject="user-owner", email="owner@corp.local", display_name="Owner")
    viewer = AuthenticatedUser(
        subject="user-viewer", email="viewer@corp.local", display_name="Viewer"
    )
    outsider = AuthenticatedUser(
        subject="user-outsider", email="outsider@corp.local", display_name="Outsider"
    )
    user_holder = {"user": owner}

    await store.upsert_user_profile(owner.subject, owner.email, owner.display_name)
    await store.upsert_user_profile(viewer.subject, viewer.email, viewer.display_name)
    room = await store.create_room(name="Incident Room", owner_subject=owner.subject)
    await store.upsert_room_member(room.id, viewer.subject, "viewer", added_by=owner.subject)

    app = build_test_app(
        store=store,
        blob_store=blob_store,
        vector_store=vector_store,
        settings=settings,
        user_holder=user_holder,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Inline HTML upload (v1)
        html_v1 = (
            "<html><body><h1>Status</h1>"
            "<script>alert(1)</script><p>All clear.</p></body></html>"
        )
        r1 = await client.post(
            f"/v1/rooms/{room.id}/artifacts/inline",
            json={
                "name": "status.html",
                "kind": "html",
                "mime_type": "text/html",
                "content": html_v1,
                "change_summary": "initial",
            },
        )
        assert r1.status_code == 201, r1.text
        art_v1 = r1.json()
        art_id = art_v1["id"]
        assert art_v1["current_version"] == 1
        assert art_v1["kind"] == "html"

        # 2. HTML preview returns JSON envelope (NEVER raw text/html!) + safe CSP metadata
        rc = await client.get(f"/v1/rooms/{room.id}/artifacts/{art_id}/content")
        assert rc.status_code == 200
        assert rc.headers["content-type"].startswith("application/json")
        assert rc.headers["x-content-type-options"] == "nosniff"
        body_c = rc.json()
        assert body_c["content_text"] == html_v1
        assert "default-src 'none'" in body_c["csp_meta"]

        # TRD /preview also returns JSON, and /presign-view FORBIDS html/svg
        rp = await client.get(f"/v1/artifacts/{art_id}/preview")
        assert rp.status_code == 200
        assert rp.headers["content-type"].startswith("application/json")

        r_forbid = await client.get(f"/v1/artifacts/{art_id}/presign-view")
        assert r_forbid.status_code == 403
        assert r_forbid.json()["error"]["code"] == "PRESIGN_VIEW_FORBIDDEN_FOR_KIND"

        # Download forces octet-stream + attachment + sandboxed CSP
        r_dl = await client.get(f"/v1/artifacts/{art_id}/download")
        assert r_dl.status_code == 200
        assert r_dl.headers["content-type"] == "application/octet-stream"
        assert r_dl.headers["content-disposition"].startswith('attachment; filename="status.html"')
        assert "sandbox" in r_dl.headers["content-security-policy"]

        # Run worker: verifies raw HTML stays intact in S3 while FTS text is stripped!
        worker = MediaWorker(store, blob_store, vector_store, settings)
        stats = await worker.run_once()
        assert stats.jobs_completed == 1
        fts_hits = await store.search_room_artifacts_fts(room.id, "All clear")
        assert len(fts_hits) == 1
        fts_xss = await store.search_room_artifacts_fts(room.id, "alert")
        assert len(fts_xss) == 0

        # 3. Upload v2 & compute unified diff
        html_v2 = "<html><body><h1>Status</h1><p>Degraded latency.</p></body></html>"
        r2 = await client.post(
            f"/v1/rooms/{room.id}/artifacts/inline",
            json={
                "name": "status.html",
                "kind": "html",
                "mime_type": "text/html",
                "content": html_v2,
                "artifact_id": art_id,
                "change_summary": "updated status",
            },
        )
        assert r2.status_code == 201
        assert r2.json()["current_version"] == 2

        r_diff = await client.get(
            f"/v1/rooms/{room.id}/artifacts/{art_id}/diff",
            params={"from_version": 1, "to_version": 2},
        )
        assert r_diff.status_code == 200
        diff_data = r_diff.json()
        assert diff_data["from_version"] == 1
        assert diff_data["to_version"] == 2
        assert "Degraded latency." in diff_data["diff"]
        assert diff_data["additions"] >= 1
        assert diff_data["deletions"] >= 1

        # 4. Revert to v1 -> creates v3 matching v1 content
        r_rev = await client.post(
            f"/v1/rooms/{room.id}/artifacts/{art_id}/revert",
            json={"target_version": 1, "change_summary": "rollback"},
        )
        assert r_rev.status_code == 200
        assert r_rev.json()["current_version"] == 3
        rc3 = await client.get(f"/v1/rooms/{room.id}/artifacts/{art_id}/content")
        assert rc3.json()["content_text"] == html_v1

        # 5. RBAC checks: viewer can read (200) but cannot upload/revert/delete (403);
        # outsider receives 404 (anti-enumeration)
        user_holder["user"] = viewer
        assert (await client.get(f"/v1/rooms/{room.id}/artifacts")).status_code == 200
        assert (
            await client.post(
                f"/v1/rooms/{room.id}/artifacts/inline",
                json={"name": "v.txt", "kind": "text", "mime_type": "text/plain", "content": "x"},
            )
        ).status_code == 403
        assert (await client.delete(f"/v1/rooms/{room.id}/artifacts/{art_id}")).status_code == 403

        user_holder["user"] = outsider
        assert (await client.get(f"/v1/rooms/{room.id}/artifacts")).status_code == 404
        assert (await client.get(f"/v1/artifacts/{art_id}")).status_code == 404


@pytest.mark.asyncio
async def test_two_step_presigned_upload_validation_rollback_race_and_quota(
    tmp_path: Path,
) -> None:
    store = InMemoryWorkbenchStore()
    blob_store = LocalFSBlobStore(tmp_path / "blobs")
    vector_store = InMemoryRoomVectorStore()
    settings = WorkbenchSettings(
        storage=StorageConfig(
            backend="local_fs",
            local_root_dir=str(tmp_path / "blobs"),
            max_versions_per_artifact=2,
        )
    )
    owner = AuthenticatedUser(subject="user-a", email="a@corp.local", display_name="User A")
    user_holder = {"user": owner}
    await store.upsert_user_profile(owner.subject, owner.email, owner.display_name)
    # Small room quota (10 KB) to test 413 QUOTA_EXCEEDED
    room = await store.create_room(
        name="Upload Room", owner_subject=owner.subject, storage_quota_bytes=10_000
    )

    app = build_test_app(
        store=store,
        blob_store=blob_store,
        vector_store=vector_store,
        settings=settings,
        user_holder=user_holder,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Quota exceeded returns 413
        r_quota = await client.post(
            f"/v1/rooms/{room.id}/artifacts/upload-init",
            json={
                "name": "huge.pdf",
                "kind": "pdf",
                "mime_type": "application/pdf",
                "declared_size_bytes": 50_000,
            },
        )
        assert r_quota.status_code == 413
        assert r_quota.json()["error"]["code"] == "QUOTA_EXCEEDED"
        assert (await store.get_room(room.id)).storage_reserved_bytes == 0  # type: ignore[union-attr]

        # 2. Magic-byte rejection on /complete rolls back reserved quota & deletes pending key
        bad_bytes = b"THIS IS NOT A PDF FILE AT ALL"
        r_init_bad = await client.post(
            f"/v1/rooms/{room.id}/artifacts/upload-init",
            json={
                "name": "fake.pdf",
                "kind": "pdf",
                "mime_type": "application/pdf",
                "declared_size_bytes": len(bad_bytes),
            },
        )
        assert r_init_bad.status_code == 201
        init_bad = r_init_bad.json()
        pending_key_bad = _extract_pending_key_from_presigned_url(init_bad["put_url"])
        await blob_store.put_bytes(pending_key_bad, bad_bytes, content_type="application/pdf")

        # Quota is currently reserved
        assert (await store.get_room(room.id)).storage_reserved_bytes == len(bad_bytes)  # type: ignore[union-attr]

        r_comp_bad = await client.post(
            f"/v1/rooms/{room.id}/artifacts/{init_bad['artifact_id']}/versions/{init_bad['version_id']}/complete",
            json={},
        )
        assert r_comp_bad.status_code == 422
        assert r_comp_bad.json()["error"]["code"] == "MAGIC_BYTES_MISMATCH"
        # Reserved quota rolled back to 0 and pending key deleted!
        room_after_bad = await store.get_room(room.id)
        assert room_after_bad is not None
        assert room_after_bad.storage_reserved_bytes == 0
        assert room_after_bad.storage_used_bytes == 0
        assert await blob_store.head_object(pending_key_bad) is None

        # 3. Size mismatch rollback on /complete
        r_init_sz = await client.post(
            f"/v1/rooms/{room.id}/artifacts/upload-init",
            json={
                "name": "mismatch.pdf",
                "kind": "pdf",
                "mime_type": "application/pdf",
                "declared_size_bytes": 500,
            },
        )
        assert r_init_sz.status_code == 201
        init_sz = r_init_sz.json()
        pending_key_sz = _extract_pending_key_from_presigned_url(init_sz["put_url"])
        await blob_store.put_bytes(
            pending_key_sz, b"%PDF-1.4\nshort", content_type="application/pdf"
        )

        r_comp_sz = await client.post(
            f"/v1/rooms/{room.id}/artifacts/uploads/{init_sz['upload_id']}/complete",
            json={},
        )
        assert r_comp_sz.status_code == 422
        assert r_comp_sz.json()["error"]["code"] == "UPLOAD_SIZE_MISMATCH"
        assert (await store.get_room(room.id)).storage_reserved_bytes == 0  # type: ignore[union-attr]
        assert await blob_store.head_object(pending_key_sz) is None

        # 4. Valid PDF upload + duplicate/concurrent /complete race rejection
        pdf_bytes = build_minimal_pdf(["Page 1: Runbook recovery steps for cluster-alpha."])
        r_init_ok = await client.post(
            f"/v1/rooms/{room.id}/artifacts/upload-init",
            json={
                "name": "runbook.pdf",
                "kind": "pdf",
                "mime_type": "application/pdf",
                "declared_size_bytes": len(pdf_bytes),
            },
        )
        assert r_init_ok.status_code == 201
        init_ok = r_init_ok.json()
        assert init_ok["presigned_put"]["url"] == init_ok["put_url"]
        pending_key_ok = _extract_pending_key_from_presigned_url(init_ok["put_url"])
        await blob_store.put_bytes(pending_key_ok, pdf_bytes, content_type="application/pdf")

        complete_url = (
            f"/v1/rooms/{room.id}/artifacts/{init_ok['artifact_id']}"
            f"/versions/{init_ok['version_id']}/complete"
        )
        resp_a, resp_b = await asyncio.gather(
            client.post(complete_url, json={}),
            client.post(complete_url, json={}),
        )
        statuses = sorted([resp_a.status_code, resp_b.status_code])
        assert statuses == [200, 409], (resp_a.text, resp_b.text)

        # Sequential duplicate /complete also rejected with 409
        resp_c = await client.post(complete_url, json={})
        assert resp_c.status_code == 409

        # Verify quota committed exactly once, pending object removed, final key stored
        room_ok = await store.get_room(room.id)
        assert room_ok is not None
        assert room_ok.storage_reserved_bytes == 0
        assert room_ok.storage_used_bytes == len(pdf_bytes)
        assert await blob_store.head_object(pending_key_ok) is None
        final_key = f"rooms/{room.id}/artifacts/{init_ok['artifact_id']}/v1/raw"
        assert await blob_store.head_object(final_key) is not None

        # Presign-view works for PDF
        r_pv = await client.get(f"/v1/artifacts/{init_ok['artifact_id']}/presign-view")
        assert r_pv.status_code == 200
        assert "application%2Fpdf" in r_pv.json()["url"]


@pytest.mark.asyncio
async def test_pdf_worker_extraction_room_isolated_search_and_soft_delete_vectors(
    tmp_path: Path,
) -> None:
    store = InMemoryWorkbenchStore()
    blob_store = LocalFSBlobStore(tmp_path / "blobs")
    vector_store = InMemoryRoomVectorStore()
    settings = WorkbenchSettings(
        storage=StorageConfig(backend="local_fs", local_root_dir=str(tmp_path / "blobs"))
    )
    owner = AuthenticatedUser(subject="user-1", email="u1@corp.local", display_name="U1")
    user_holder = {"user": owner}
    await store.upsert_user_profile(owner.subject, owner.email, owner.display_name)

    room_a = await store.create_room(name="Room Alpha", owner_subject=owner.subject)
    room_b = await store.create_room(name="Room Beta", owner_subject=owner.subject)

    app = build_test_app(
        store=store,
        blob_store=blob_store,
        vector_store=vector_store,
        settings=settings,
        user_holder=user_holder,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        pdf_bytes = build_minimal_pdf(
            [
                "Introductory overview on page one.",
                "Secret nebula quantum catalyst protocol details on page two.",
            ]
        )
        init_resp = (
            await client.post(
                f"/v1/rooms/{room_a.id}/artifacts/uploads/init",
                json={
                    "name": "nebula.pdf",
                    "kind": "pdf",
                    "mime_type": "application/pdf",
                    "declared_size_bytes": len(pdf_bytes),
                },
            )
        ).json()
        pending_key = _extract_pending_key_from_presigned_url(init_resp["put_url"])
        await blob_store.put_bytes(pending_key, pdf_bytes, content_type="application/pdf")
        comp_resp = await client.post(
            f"/v1/rooms/{room_a.id}/artifacts/uploads/{init_resp['upload_id']}/complete",
            json={},
        )
        assert comp_resp.status_code == 200
        art_id = UUID(init_resp["artifact_id"])

        # Run worker to extract PDF, write extracted.gz, index Qdrant + FTS
        worker = MediaWorker(store, blob_store, vector_store, settings)
        w_stats = await worker.run_once()
        assert w_stats.jobs_completed == 1

        # Verify version updated with extracted.gz and page_count=2
        ver = await store.get_artifact_version(art_id, 1)
        assert ver is not None
        assert ver.processing_status == "ready"
        assert ver.page_count == 2
        assert ver.extracted_key is not None
        ext_bytes = await blob_store.get_bytes(ver.extracted_key, max_bytes=1024 * 1024)
        ext_json = json.loads(gzip.decompress(ext_bytes).decode("utf-8"))
        assert ext_json["page_count"] == 2

        # Search in Room A returns hit with page_number == 2
        s_a = await client.post(
            f"/v1/rooms/{room_a.id}/artifacts/search",
            json={"query": "nebula quantum catalyst", "limit": 5},
        )
        assert s_a.status_code == 200
        hits_a = s_a.json()["hits"]
        assert len(hits_a) >= 1
        assert hits_a[0]["artifact_id"] == str(art_id)
        assert hits_a[0]["page_number"] == 2

        # Room isolation: Search in Room B returns ZERO hits!
        s_b = await client.post(
            f"/v1/rooms/{room_b.id}/artifacts/search",
            json={"query": "nebula quantum catalyst", "limit": 5},
        )
        assert s_b.status_code == 200
        assert s_b.json()["hits"] == []

        # Soft-delete artifact -> immediate search post-filter hides it + delete_vectors enqueued
        r_del = await client.delete(f"/v1/rooms/{room_a.id}/artifacts/{art_id}")
        assert r_del.status_code == 204
        # Audit log recorded
        audit_logs = await store.list_audit_logs()
        assert any(
            log.action == "artifact.soft_delete" and log.resource_id == str(art_id)
            for log in audit_logs
        )
        # Even BEFORE worker runs delete_vectors, search post-filter prevents leakage!
        s_after_del = await client.post(
            f"/v1/rooms/{room_a.id}/artifacts/search",
            json={"query": "nebula quantum catalyst", "limit": 5},
        )
        assert s_after_del.json()["hits"] == []

        # Worker executes high-priority delete_vectors job and purges vector store
        assert len(vector_store._points) > 0
        w_del = await worker.run_once()
        assert w_del.jobs_completed == 1
        assert len(vector_store._points) == 0


# ---------------------------------------------------------------------------
# 5. Worker Retry / DLQ, Stale-Lease Reclaim, Upload Reaper & S3-First GC Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_worker_retry_dlq_stale_lease_reclaim_and_image_job(tmp_path: Path) -> None:
    store = InMemoryWorkbenchStore()
    blob_store = LocalFSBlobStore(tmp_path / "blobs")
    vector_store = InMemoryRoomVectorStore()
    settings = WorkbenchSettings(
        storage=StorageConfig(backend="local_fs", local_root_dir=str(tmp_path / "blobs"))
    )

    await store.upsert_user_profile("u1", "u1@corp.local", "U1")
    room = await store.create_room(name="Worker Room", owner_subject="u1")

    # 1. Image thumbnail job succeeds end-to-end
    img_art = await store.create_or_get_artifact(
        room_id=room.id, name="diagram.jpg", mime_type="image/jpeg", kind="image", created_by="u1"
    )
    img_bytes = build_jpeg_with_exif_bytes(1000, 500)
    raw_key = f"rooms/{room.id}/artifacts/{img_art.id}/v1/raw"
    await blob_store.put_bytes(raw_key, img_bytes, content_type="application/octet-stream")
    img_ver = await store.allocate_next_artifact_version(
        artifact_id=img_art.id,
        room_id=room.id,
        pending_key=None,
        storage_key=raw_key,
        expected_size_bytes=len(img_bytes),
        expected_mime_type="image/jpeg",
        created_by="u1",
        upload_status="completing",
    )
    await store.finalize_artifact_version_upload(
        img_ver.id,
        storage_key=raw_key,
        size_bytes=len(img_bytes),
        content_sha256="abc",
    )
    await store.enqueue_processing_job(
        room_id=room.id,
        artifact_id=img_art.id,
        artifact_version_id=img_ver.id,
        job_type="generate_thumb",
    )

    worker = MediaWorker(store, blob_store, vector_store, settings)
    stats = await worker.run_once()
    assert stats.jobs_completed == 1
    updated_img_ver = await store.get_artifact_version_by_id(img_ver.id)
    assert updated_img_ver is not None
    assert updated_img_ver.processing_status == "ready"
    assert updated_img_ver.thumb_key is not None
    thumb_bytes = await blob_store.get_bytes(updated_img_ver.thumb_key, max_bytes=1024 * 1024)
    assert thumb_bytes[:4] == b"RIFF" and thumb_bytes[8:12] == b"WEBP"

    # 2. Retry backoff -> dead_letter after max_attempts=3
    bad_pdf_art = await store.create_or_get_artifact(
        room_id=room.id, name="broken.pdf", mime_type="application/pdf", kind="pdf", created_by="u1"
    )
    bad_key = f"rooms/{room.id}/artifacts/{bad_pdf_art.id}/v1/raw"
    await blob_store.put_bytes(
        bad_key, b"%PDF-1.4\ncorrupt", content_type="application/octet-stream"
    )
    bad_ver = await store.allocate_next_artifact_version(
        artifact_id=bad_pdf_art.id,
        room_id=room.id,
        pending_key=None,
        storage_key=bad_key,
        expected_size_bytes=16,
        expected_mime_type="application/pdf",
        created_by="u1",
        upload_status="completing",
    )
    await store.finalize_artifact_version_upload(
        bad_ver.id, storage_key=bad_key, size_bytes=16, content_sha256="bad"
    )
    job = await store.enqueue_processing_job(
        room_id=room.id,
        artifact_id=bad_pdf_art.id,
        artifact_version_id=bad_ver.id,
        job_type="extract_pdf",
        max_attempts=3,
    )

    for attempt in range(1, 4):
        # Reset run_after to now so test doesn't sleep for backoff
        store.jobs[job.id] = store.jobs[job.id].model_copy(
            update={"run_after": utcnow() - timedelta(seconds=1)}
        )
        with pytest.raises(PDFExtractionError):
            await worker.process_next_job()
        cur_job = store.jobs[job.id]
        assert cur_job.attempts == attempt
        if attempt < 3:
            assert cur_job.status == "queued"
        else:
            assert cur_job.status == "dead_letter"

    failed_ver = await store.get_artifact_version_by_id(bad_ver.id)
    assert failed_ver is not None
    assert failed_ver.processing_status == "failed"
    assert JOB_DLQ_DEPTH.labels(job_type="extract_pdf")._value.get() >= 1.0

    # 3. Stale-lease reclaim + expired pending upload reaper
    stale_job = await store.enqueue_processing_job(
        room_id=room.id,
        artifact_id=img_art.id,
        artifact_version_id=img_ver.id,
        job_type="generate_thumb",
    )
    claimed_stale = await store.claim_next_processing_job("dead-worker", lease_seconds=1)
    assert claimed_stale is not None
    store.jobs[stale_job.id] = store.jobs[stale_job.id].model_copy(
        update={"lease_expires_at": utcnow() - timedelta(minutes=10)}
    )

    # Create an expired pending upload reservation
    assert await store.reserve_room_quota(room.id, 4096)
    await store.allocate_next_artifact_version(
        artifact_id=img_art.id,
        room_id=room.id,
        pending_key="pending/expired-test",
        storage_key=None,
        expected_size_bytes=4096,
        expected_mime_type="image/jpeg",
        created_by="u1",
        upload_status="pending",
        upload_expires_at=utcnow() - timedelta(minutes=5),
    )

    reclaimed, reaped, _ = await worker.run_maintenance(run_gc=False)
    assert reclaimed == 1
    assert reaped == 1
    assert store.jobs[stale_job.id].status == "queued"
    assert (await store.get_room(room.id)).storage_reserved_bytes == 0  # type: ignore[union-attr]


class _FlakyDeleteBlobStore(LocalFSBlobStore):
    """Test double that fails delete_object once to verify S3-first crash safety."""

    def __init__(self, root_dir: Path) -> None:
        super().__init__(root_dir)
        self.fail_deletes = True
        self.deleted_keys: list[str] = []

    async def delete_object(self, key: str) -> None:
        if self.fail_deletes:
            raise RuntimeError("Transient S3 503 outage")
        self.deleted_keys.append(key)
        await super().delete_object(key)


@pytest.mark.asyncio
async def test_soft_delete_gc_s3_first_crash_safety_and_advisory_lock(tmp_path: Path) -> None:
    store = InMemoryWorkbenchStore()
    flaky_blobs = _FlakyDeleteBlobStore(tmp_path / "blobs")
    vector_store = InMemoryRoomVectorStore()

    await store.upsert_user_profile("u1", "u1@corp.local", "U1")
    room = await store.create_room(name="GC Room", owner_subject="u1")

    art = await store.create_or_get_artifact(
        room_id=room.id, name="old.txt", mime_type="text/plain", kind="text", created_by="u1"
    )
    raw_key = f"rooms/{room.id}/artifacts/{art.id}/v1/raw"
    ext_key = f"rooms/{room.id}/artifacts/{art.id}/v1/extracted.gz"
    await flaky_blobs.put_bytes(raw_key, b"old data", content_type="application/octet-stream")
    await flaky_blobs.put_bytes(ext_key, b"gzipped", content_type="application/gzip")

    assert await store.reserve_room_quota(room.id, 8)
    ver = await store.allocate_next_artifact_version(
        artifact_id=art.id,
        room_id=room.id,
        pending_key=None,
        storage_key=raw_key,
        expected_size_bytes=8,
        expected_mime_type="text/plain",
        created_by="u1",
        upload_status="completing",
    )
    await store.finalize_artifact_version_upload(
        ver.id, storage_key=raw_key, size_bytes=8, content_sha256="hash"
    )
    await store.update_artifact_version_processing(
        ver.id, processing_status="ready", extracted_key=ext_key
    )
    # Seed a vector for this artifact
    idx = prepare_text_artifact_for_indexing(b"old data", artifact_name="old.txt", kind="text")
    await vector_store.upsert_artifact_chunks(room.id, art.id, 1, idx.chunks)

    # Soft-delete 35 days ago (> 30 day retention)
    store.artifacts[art.id] = store.artifacts[art.id].model_copy(
        update={"deleted_at": utcnow() - timedelta(days=35)}
    )

    gc = SoftDeleteGC(store, flaky_blobs, vector_store, retention_days=30)

    # 1. Advisory lock contention skips GC safely
    async with store.advisory_lock(GC_ADVISORY_LOCK_KEY) as acquired:
        assert acquired is True
        skipped = await gc.run_once()
        assert skipped.lock_acquired is False
        assert skipped.artifacts_deleted == 0

    # 2. When S3 delete fails, vectors and Postgres rows MUST remain untouched (crash-safe)
    flaky_blobs.fail_deletes = True
    failed_pass = await gc.run_once()
    assert failed_pass.lock_acquired is True
    assert failed_pass.errors == 1
    assert failed_pass.artifacts_deleted == 0
    assert await store.get_artifact(art.id, include_deleted=True) is not None
    assert len(vector_store._points) == 1

    # 3. Once S3 recovers, GC deletes S3 FIRST -> Qdrant SECOND -> Postgres LAST + reclaims quota
    flaky_blobs.fail_deletes = False
    ok_pass = await gc.run_once()
    assert ok_pass.errors == 0
    assert ok_pass.artifacts_deleted == 1
    assert ok_pass.objects_deleted == 2
    assert ok_pass.bytes_reclaimed == 8
    assert await flaky_blobs.head_object(raw_key) is None
    assert await flaky_blobs.head_object(ext_key) is None
    assert len(vector_store._points) == 0
    assert await store.get_artifact(art.id, include_deleted=True) is None
    room_after = await store.get_room(room.id)
    assert room_after is not None
    assert room_after.storage_used_bytes == 0


@pytest.mark.asyncio
async def test_max_versions_disguised_presigned_svg_and_create_app_integration(
    tmp_path: Path,
) -> None:
    from workbench.api.app import create_app

    store = InMemoryWorkbenchStore()
    blob_store = LocalFSBlobStore(tmp_path / "blobs")
    vector_store = InMemoryRoomVectorStore()
    settings = WorkbenchSettings(
        storage=StorageConfig(
            backend="local_fs",
            local_root_dir=str(tmp_path / "blobs"),
            max_versions_per_artifact=2,
        )
    )
    app = create_app(
        settings=settings,
        store=store,
        blob_store=blob_store,
        vector_store=vector_store,
    )
    await store.upsert_user_profile(
        settings.auth.dev_subject,
        settings.auth.dev_email,
        settings.auth.dev_display_name,
    )
    room = await store.create_room(name="Full App Room", owner_subject=settings.auth.dev_subject)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        me = await client.get("/v1/auth/me")
        assert me.status_code == 200
        csrf_headers = {
            "Origin": settings.app.public_origin,
            "X-CSRF-Token": me.json()["csrf_token"],
        }

        # 1. max_versions_per_artifact=2 enforced cleanly with 409 and zero quota leak
        r1 = await client.post(
            f"/v1/rooms/{room.id}/artifacts/inline",
            headers=csrf_headers,
            json={
                "name": "notes.md",
                "kind": "markdown",
                "mime_type": "text/markdown",
                "content": "v1",
            },
        )
        assert r1.status_code == 201
        art_id = r1.json()["id"]

        r2 = await client.post(
            f"/v1/rooms/{room.id}/artifacts/inline",
            headers=csrf_headers,
            json={
                "name": "notes.md",
                "kind": "markdown",
                "mime_type": "text/markdown",
                "content": "v2",
                "artifact_id": art_id,
            },
        )
        assert r2.status_code == 201

        r3 = await client.post(
            f"/v1/rooms/{room.id}/artifacts/upload-init",
            headers=csrf_headers,
            json={
                "name": "notes.md",
                "kind": "markdown",
                "mime_type": "text/markdown",
                "declared_size_bytes": 100,
                "artifact_id": art_id,
            },
        )
        assert r3.status_code == 409
        assert r3.json()["error"]["code"] == "MAX_VERSIONS_EXCEEDED"
        assert (await store.get_room(room.id)).storage_reserved_bytes == 0  # type: ignore[union-attr]

        # 2. Disguised <!-- comment --><svg> uploaded via presigned upload as kind='text' rejected
        disguised = b"<!-- sneaky --><svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"
        r_init = await client.post(
            f"/v1/rooms/{room.id}/artifacts/upload-init",
            headers=csrf_headers,
            json={
                "name": "not-plain.txt",
                "kind": "text",
                "mime_type": "text/plain",
                "declared_size_bytes": len(disguised),
            },
        )
        assert r_init.status_code == 201
        init_data = r_init.json()
        pending_key = _extract_pending_key_from_presigned_url(init_data["put_url"])
        await blob_store.put_bytes(pending_key, disguised, content_type="text/plain")

        r_comp = await client.post(
            f"/v1/rooms/{room.id}/artifacts/{init_data['artifact_id']}/versions/{init_data['version_id']}/complete",
            headers=csrf_headers,
            json={},
        )
        assert r_comp.status_code == 422
        assert r_comp.json()["error"]["code"] == "DISGUISED_MARKUP_REJECTED"
        assert (await store.get_room(room.id)).storage_reserved_bytes == 0  # type: ignore[union-attr]
        assert await blob_store.head_object(pending_key) is None

