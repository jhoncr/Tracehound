"""Artifacts REST API router: inline upload, two-step S3 presigned upload, preview, diff, search."""

from __future__ import annotations

import base64
import difflib
import hashlib
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

import structlog
from fastapi import APIRouter, Depends, Query, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from workbench.auth.dependencies import (
    get_blob_store,
    get_current_user,
    get_request_id,
    get_settings,
    get_store,
    get_vector_store,
    require_csrf,
)
from workbench.core.config import WorkbenchSettings
from workbench.core.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    QuotaExceededError,
    ValidationError,
)
from workbench.core.models import (
    ArtifactKind,
    ArtifactRecord,
    ArtifactVersionRecord,
    AuthenticatedUser,
    JobType,
    PresignedPut,
    ProcessingStatus,
    RoomRole,
    UploadStatus,
    utcnow,
)
from workbench.core.observability import UPLOAD_BYTES_TOTAL
from workbench.core.rbac import require_room_access
from workbench.media.validators import (
    SANDBOXED_DOWNLOAD_CSP,
    SANDBOXED_HTML_CSP,
    SANDBOXED_MARKUP_KINDS,
    TEXT_LIKE_KINDS,
    build_content_disposition,
    classify_and_verify_bytes,
    enforce_size_limit,
    validate_artifact_name,
    validate_declared_kind_and_mime,
)
from workbench.storage.blob_store import BlobStore
from workbench.storage.room_vector_store import RoomVectorStore

logger = structlog.get_logger(__name__)

router = APIRouter(tags=["artifacts"])

PRESIGN_PUT_EXPIRES_SECONDS = 600  # 10 minutes (§5.2)
PRESIGN_GET_EXPIRES_SECONDS = 300  # 5 minutes (§5.3)
UPLOAD_RESERVATION_TTL_MINUTES = 15
MAX_INLINE_PREVIEW_BYTES = 2 * 1024 * 1024  # 2 MiB preview cap
DELETE_VECTORS_JOB_PRIORITY = 100

CurrentUserDep = Annotated[AuthenticatedUser, Depends(get_current_user)]
SettingsDep = Annotated[WorkbenchSettings, Depends(get_settings)]
StoreDep = Annotated[Any, Depends(get_store)]
BlobStoreDep = Annotated[BlobStore, Depends(get_blob_store)]
VectorStoreDep = Annotated[RoomVectorStore, Depends(get_vector_store)]
RequestIdDep = Annotated[str, Depends(get_request_id)]


# --- Request / Response Schemas ---


class InlineArtifactCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    kind: ArtifactKind
    mime_type: str = "text/plain"
    content: str
    change_summary: str = Field(default="", max_length=500)
    artifact_id: UUID | None = None


class UploadInitRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    kind: ArtifactKind
    mime_type: str
    declared_size_bytes: int = Field(..., gt=0)
    content_md5: str | None = None
    content_sha256: str | None = None
    artifact_id: UUID | None = None
    change_summary: str = Field(default="", max_length=500)


class UploadInitResponse(BaseModel):
    upload_id: UUID
    artifact_id: UUID
    version_id: UUID
    version: int
    put_url: str
    required_headers: dict[str, str]
    expires_at: datetime
    presigned_put: PresignedPut


class UploadCompleteRequest(BaseModel):
    etag: str | None = None


class RevertArtifactRequest(BaseModel):
    target_version: int = Field(..., ge=1)
    change_summary: str = Field(default="", max_length=500)


class RoomArtifactSearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=1000)
    artifact_ids: list[UUID] | None = None
    limit: int = Field(default=10, ge=1, le=50)


class ArtifactVersionResponse(BaseModel):
    id: UUID
    artifact_id: UUID
    room_id: UUID
    version: int
    size_bytes: int
    expected_mime_type: str
    content_sha256: str | None = None
    page_count: int | None = None
    extraction_truncated: bool = False
    upload_status: UploadStatus
    processing_status: ProcessingStatus
    change_summary: str = ""
    created_by: str
    created_at: datetime


class ArtifactSummaryResponse(BaseModel):
    id: UUID
    room_id: UUID
    name: str
    mime_type: str
    kind: ArtifactKind
    current_version: int
    size_bytes: int
    processing_status: ProcessingStatus = "queued"
    page_count: int | None = None
    extraction_truncated: bool = False
    has_thumb: bool = False
    created_by: str
    created_at: datetime
    updated_at: datetime


class ArtifactDetailResponse(ArtifactSummaryResponse):
    versions: list[ArtifactVersionResponse] = Field(default_factory=list)


class ArtifactListResponse(BaseModel):
    items: list[ArtifactSummaryResponse]
    next_cursor: str | None = None


class ArtifactVersionsListResponse(BaseModel):
    versions: list[ArtifactVersionResponse]


class ArtifactPreviewResponse(BaseModel):
    artifact_id: UUID
    version: int
    kind: ArtifactKind
    mime_type: str
    content_text: str
    truncated: bool = False
    csp_meta: str | None = None
    sandbox_policy: str | None = None


class ArtifactPresignViewResponse(BaseModel):
    url: str
    expires_at: datetime


class ArtifactDiffResponse(BaseModel):
    artifact_id: UUID
    from_version: int
    to_version: int
    diff: str
    additions: int
    deletions: int


class RoomSearchHitResponse(BaseModel):
    artifact_id: UUID
    artifact_name: str
    version: int
    page_number: int | None = None
    chunk_index: int
    snippet: str
    score: float


class RoomSearchResponse(BaseModel):
    query: str
    hits: list[RoomSearchHitResponse]


# --- Internal Helpers ---


def _artifact_raw_key(room_id: UUID, artifact_id: UUID, version: int) -> str:
    return f"rooms/{room_id}/artifacts/{artifact_id}/v{version}/raw"


def _job_type_for_kind(kind: ArtifactKind) -> JobType:
    if kind == "pdf":
        return "extract_pdf"
    if kind == "image":
        return "generate_thumb"
    return "index_text"


def _encode_offset_cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(str(offset).encode("ascii")).decode("ascii")


def _decode_offset_cursor(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("ascii")
        val = int(raw)
        if val < 0:
            raise ValueError("negative")
        return val
    except Exception as exc:
        raise ValidationError("Invalid pagination cursor.", code="INVALID_CURSOR") from exc


def _version_to_response(ver: ArtifactVersionRecord) -> ArtifactVersionResponse:
    return ArtifactVersionResponse(
        id=ver.id,
        artifact_id=ver.artifact_id,
        room_id=ver.room_id,
        version=ver.version,
        size_bytes=ver.size_bytes,
        expected_mime_type=ver.expected_mime_type,
        content_sha256=ver.content_sha256,
        page_count=ver.page_count,
        extraction_truncated=ver.extraction_truncated,
        upload_status=ver.upload_status,
        processing_status=ver.processing_status,
        change_summary=ver.change_summary,
        created_by=ver.created_by,
        created_at=ver.created_at,
    )


async def _require_room_role(
    store: Any,
    room_id: UUID,
    user: AuthenticatedUser,
    required: RoomRole,
    *,
    resource_label: str = "Room",
) -> RoomRole:
    _, effective = await store.resolve_room_role(room_id, user.subject, user.groups)
    return require_room_access(effective, required, resource_label=resource_label)


async def _load_artifact_with_rbac(
    store: Any,
    artifact_id: UUID,
    user: AuthenticatedUser,
    required: RoomRole,
    *,
    expected_room_id: UUID | None = None,
) -> ArtifactRecord:
    artifact: ArtifactRecord | None = await store.get_artifact(artifact_id)
    if artifact is None:
        raise NotFoundError("Artifact not found.")
    if expected_room_id is not None and artifact.room_id != expected_room_id:
        raise NotFoundError("Artifact not found.")
    await _require_room_role(
        store,
        artifact.room_id,
        user,
        required,
        resource_label="Artifact",
    )
    return artifact


async def _build_artifact_summary(
    store: Any,
    artifact: ArtifactRecord,
    *,
    current_ver: ArtifactVersionRecord | None = None,
) -> ArtifactSummaryResponse:
    ver = current_ver
    if ver is None and artifact.current_version > 0:
        ver = await store.get_artifact_version(artifact.id, artifact.current_version)
    return ArtifactSummaryResponse(
        id=artifact.id,
        room_id=artifact.room_id,
        name=artifact.name,
        mime_type=artifact.mime_type,
        kind=artifact.kind,
        current_version=artifact.current_version,
        size_bytes=artifact.size_bytes,
        processing_status=ver.processing_status if ver is not None else "queued",
        page_count=ver.page_count if ver is not None else None,
        extraction_truncated=ver.extraction_truncated if ver is not None else False,
        has_thumb=bool(ver is not None and ver.thumb_key),
        created_by=artifact.created_by,
        created_at=artifact.created_at,
        updated_at=artifact.updated_at,
    )


async def _build_artifact_detail(
    store: Any,
    artifact: ArtifactRecord,
) -> ArtifactDetailResponse:
    versions: list[ArtifactVersionRecord] = await store.list_artifact_versions(artifact.id)
    current_ver = next((v for v in versions if v.version == artifact.current_version), None)
    summary = await _build_artifact_summary(store, artifact, current_ver=current_ver)
    return ArtifactDetailResponse(
        **summary.model_dump(),
        versions=[_version_to_response(v) for v in versions],
    )


async def _resolve_uploaded_version(
    store: Any,
    artifact: ArtifactRecord,
    version: int | None,
) -> ArtifactVersionRecord:
    target_ver = version if version is not None else artifact.current_version
    if target_ver <= 0:
        raise NotFoundError("Artifact has no uploaded versions.")
    ver: ArtifactVersionRecord | None = await store.get_artifact_version(artifact.id, target_ver)
    if ver is None or ver.upload_status != "uploaded" or not ver.storage_key:
        raise NotFoundError(f"Artifact version {target_ver} not found.")
    return ver


def _build_preview_json_response(
    artifact: ArtifactRecord,
    ver: ArtifactVersionRecord,
    raw_bytes: bytes,
    *,
    truncated: bool,
    extra: dict[str, Any] | None = None,
) -> JSONResponse:
    text = raw_bytes.decode("utf-8", errors="replace")
    is_markup = artifact.kind in SANDBOXED_MARKUP_KINDS
    payload: dict[str, Any] = {
        "artifact_id": str(artifact.id),
        "version": ver.version,
        "kind": artifact.kind,
        "mime_type": artifact.mime_type,
        "content_text": text,
        "truncated": truncated,
        "csp_meta": SANDBOXED_HTML_CSP if is_markup else None,
        "sandbox_policy": (
            "default=''; interactive='allow-scripts' (forbid allow-same-origin)"
            if is_markup
            else None
        ),
    }
    if extra:
        payload.update(extra)
    return JSONResponse(
        content=payload,
        media_type="application/json",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


async def search_room_artifacts_hybrid(
    *,
    store: Any,
    vector_store: RoomVectorStore,
    room_id: UUID,
    query: str,
    artifact_ids: list[UUID] | None = None,
    limit: int = 10,
) -> RoomSearchResponse:
    """Room-scoped hybrid search combining RoomVectorStore + Postgres FTS with active post-filter.

    Enforces §5.4 tenant isolation and soft-delete leakage prevention:
    - Both Qdrant and Postgres FTS strictly filter by `room_id`.
    - Every vector hit is post-filtered against active Postgres `room_artifacts`
      (`deleted_at IS NULL AND version == current_version`).
    """
    fetch_limit = max(limit * 2, 16)
    vector_hits = await vector_store.search(
        room_id,
        query,
        artifact_ids=artifact_ids,
        limit=fetch_limit,
    )
    fts_rows: list[dict[str, Any]] = await store.search_room_artifacts_fts(
        room_id,
        query,
        artifact_ids=artifact_ids,
        limit=fetch_limit,
    )

    # Cache active artifact verification so we never leak soft-deleted or stale-version hits (§5.4).
    artifact_cache: dict[UUID, ArtifactRecord | None] = {}

    async def _get_active_artifact(aid: UUID) -> ArtifactRecord | None:
        if aid not in artifact_cache:
            art: ArtifactRecord | None = await store.get_artifact(aid)
            if art is not None and (art.room_id != room_id or art.deleted_at is not None):
                art = None
            artifact_cache[aid] = art
        return artifact_cache[aid]

    rrf_k = 60.0
    combined: dict[tuple[UUID, int], dict[str, Any]] = {}
    first_chunk_by_artifact: dict[UUID, int] = {}

    for rank, hit in enumerate(vector_hits, start=1):
        if hit.room_id != room_id:
            continue
        art = await _get_active_artifact(hit.artifact_id)
        if art is None or hit.version != art.current_version:
            continue
        key = (hit.artifact_id, hit.chunk_index)
        rrf_score = 1.0 / (rrf_k + rank)
        if key not in combined:
            combined[key] = {
                "artifact_id": hit.artifact_id,
                "artifact_name": hit.artifact_name or art.name,
                "version": hit.version,
                "page_number": hit.page_number,
                "chunk_index": hit.chunk_index,
                "snippet": hit.text[:600],
                "score": rrf_score,
            }
            first_chunk_by_artifact.setdefault(hit.artifact_id, hit.chunk_index)
        else:
            combined[key]["score"] += rrf_score

    for rank, row in enumerate(fts_rows, start=1):
        aid = row["artifact_id"] if isinstance(row["artifact_id"], UUID) else UUID(
            str(row["artifact_id"])
        )
        art = await _get_active_artifact(aid)
        if art is None:
            continue
        ver_num = int(row.get("version", art.current_version))
        if ver_num != art.current_version:
            continue
        rrf_score = 1.0 / (rrf_k + rank)
        if aid in first_chunk_by_artifact:
            key = (aid, first_chunk_by_artifact[aid])
            combined[key]["score"] += rrf_score
        else:
            key = (aid, 0)
            combined[key] = {
                "artifact_id": aid,
                "artifact_name": str(row.get("artifact_name", art.name)),
                "version": ver_num,
                "page_number": None,
                "chunk_index": 0,
                "snippet": f"Full-text match in {art.name}",
                "score": rrf_score,
            }

    ranked = sorted(combined.values(), key=lambda item: (-item["score"], item["chunk_index"]))
    return RoomSearchResponse(
        query=query,
        hits=[RoomSearchHitResponse(**item) for item in ranked[:limit]],
    )


# --- Core Endpoint Logic Helpers ---


async def _do_inline_upload(
    *,
    room_id: UUID,
    body: InlineArtifactCreateRequest,
    user: AuthenticatedUser,
    settings: WorkbenchSettings,
    store: Any,
    blob_store: BlobStore,
    request_id: str,
) -> ArtifactDetailResponse:
    await _require_room_role(store, room_id, user, "editor", resource_label="Room")

    clean_name = validate_artifact_name(body.name)
    raw_bytes = body.content.encode("utf-8")
    enforce_size_limit(
        body.kind,
        len(raw_bytes),
        inline=True,
        storage_config=settings.storage,
    )
    classification = classify_and_verify_bytes(
        raw_bytes,
        declared_kind=body.kind,
        declared_mime=body.mime_type,
        is_prefix_sample=False,
    )

    if body.artifact_id is not None:
        existing = await store.get_artifact(body.artifact_id)
        if existing is None or existing.room_id != room_id:
            raise NotFoundError("Artifact not found.")

    reserved = await store.reserve_room_quota(room_id, len(raw_bytes))
    if not reserved:
        raise QuotaExceededError(
            "Room storage quota exceeded.",
            code="QUOTA_EXCEEDED",
            details={"requested_bytes": len(raw_bytes)},
        )

    version_rec: ArtifactVersionRecord | None = None
    committed = False
    try:
        artifact: ArtifactRecord = await store.create_or_get_artifact(
            room_id=room_id,
            name=clean_name,
            mime_type=classification.mime_type,
            kind=classification.kind,
            created_by=user.subject,
            artifact_id=body.artifact_id,
        )
        version_rec = await store.allocate_next_artifact_version(
            artifact_id=artifact.id,
            room_id=room_id,
            pending_key=None,
            storage_key=None,
            expected_size_bytes=len(raw_bytes),
            expected_mime_type=classification.mime_type,
            created_by=user.subject,
            upload_status="completing",
            processing_status="queued",
            change_summary=body.change_summary,
            max_versions=settings.storage.max_versions_per_artifact,
        )
        storage_key = _artifact_raw_key(room_id, artifact.id, version_rec.version)
        # Never store raw HTML/SVG with inline executable content-type in S3 (§5.2, §5.3).
        await blob_store.put_bytes(
            storage_key,
            raw_bytes,
            content_type="application/octet-stream",
        )
        content_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        finalized = await store.finalize_artifact_version_upload(
            version_rec.id,
            storage_key=storage_key,
            size_bytes=len(raw_bytes),
            content_sha256=content_sha256,
            mime_type=classification.mime_type,
            processing_status="queued",
        )
        if finalized is None:
            raise ConflictError("Failed to finalize inline upload.", code="UPLOAD_FINALIZE_FAILED")
        committed = True
    except Exception:
        if not committed:
            await store.release_room_quota_reservation(room_id, len(raw_bytes))
            if version_rec is not None:
                await store.transition_upload_status(
                    version_rec.id,
                    from_status="completing",
                    to_status="failed",
                )
        UPLOAD_BYTES_TOTAL.labels(kind=classification.kind, status="failed").inc(0)
        raise

    UPLOAD_BYTES_TOTAL.labels(kind=classification.kind, status="ok").inc(len(raw_bytes))
    await store.enqueue_processing_job(
        room_id=room_id,
        artifact_id=artifact.id,
        artifact_version_id=version_rec.id,
        job_type="index_text",
    )
    await store.record_audit_log(
        actor_subject=user.subject,
        action="artifact.inline_upload",
        resource_type="artifact",
        resource_id=str(artifact.id),
        metadata={
            "room_id": str(room_id),
            "version": version_rec.version,
            "kind": classification.kind,
            "size_bytes": len(raw_bytes),
        },
        request_id=request_id or None,
    )
    refreshed = await store.get_artifact(artifact.id)
    assert refreshed is not None
    return await _build_artifact_detail(store, refreshed)


async def _do_upload_init(
    *,
    room_id: UUID,
    body: UploadInitRequest,
    user: AuthenticatedUser,
    settings: WorkbenchSettings,
    store: Any,
    blob_store: BlobStore,
) -> UploadInitResponse:
    await _require_room_role(store, room_id, user, "editor", resource_label="Room")

    clean_name = validate_artifact_name(body.name)
    norm_mime = validate_declared_kind_and_mime(body.kind, body.mime_type)
    enforce_size_limit(
        body.kind,
        body.declared_size_bytes,
        inline=False,
        storage_config=settings.storage,
    )

    if body.artifact_id is not None:
        existing = await store.get_artifact(body.artifact_id)
        if existing is None or existing.room_id != room_id:
            raise NotFoundError("Artifact not found.")

    reserved = await store.reserve_room_quota(room_id, body.declared_size_bytes)
    if not reserved:
        raise QuotaExceededError(
            "Room storage quota exceeded.",
            code="QUOTA_EXCEEDED",
            details={"requested_bytes": body.declared_size_bytes},
        )

    pending_key = f"pending/{uuid4()}"
    try:
        artifact: ArtifactRecord = await store.create_or_get_artifact(
            room_id=room_id,
            name=clean_name,
            mime_type=norm_mime,
            kind=body.kind,
            created_by=user.subject,
            artifact_id=body.artifact_id,
        )
        version_rec: ArtifactVersionRecord = await store.allocate_next_artifact_version(
            artifact_id=artifact.id,
            room_id=room_id,
            pending_key=pending_key,
            storage_key=None,
            expected_size_bytes=body.declared_size_bytes,
            expected_mime_type=norm_mime,
            created_by=user.subject,
            upload_status="pending",
            processing_status="queued",
            change_summary=body.change_summary,
            upload_expires_at=utcnow() + timedelta(minutes=UPLOAD_RESERVATION_TTL_MINUTES),
            max_versions=settings.storage.max_versions_per_artifact,
        )
        presigned = await blob_store.presign_put(
            pending_key,
            content_length=body.declared_size_bytes,
            content_type=norm_mime,
            content_md5=body.content_md5,
            expires_seconds=PRESIGN_PUT_EXPIRES_SECONDS,
        )
    except Exception:
        await store.release_room_quota_reservation(room_id, body.declared_size_bytes)
        raise

    return UploadInitResponse(
        upload_id=version_rec.id,
        artifact_id=artifact.id,
        version_id=version_rec.id,
        version=version_rec.version,
        put_url=presigned.url,
        required_headers=presigned.required_headers,
        expires_at=presigned.expires_at,
        presigned_put=presigned,
    )


async def _do_upload_complete(
    *,
    room_id: UUID,
    version_id: UUID,
    expected_artifact_id: UUID | None,
    user: AuthenticatedUser,
    store: Any,
    blob_store: BlobStore,
    request_id: str,
) -> ArtifactDetailResponse:
    await _require_room_role(store, room_id, user, "editor", resource_label="Room")

    version_rec: ArtifactVersionRecord | None = await store.get_artifact_version_by_id(version_id)
    if version_rec is None or version_rec.room_id != room_id:
        raise NotFoundError("Upload not found.")
    if expected_artifact_id is not None and version_rec.artifact_id != expected_artifact_id:
        raise NotFoundError("Upload not found.")
    if version_rec.created_by != user.subject:
        raise ForbiddenError(
            "Only the user who initiated this upload may complete it.",
            code="UPLOADER_MISMATCH",
        )

    # Check expiry before acquiring completion transition.
    if (
        version_rec.upload_status == "pending"
        and version_rec.upload_expires_at is not None
        and utcnow() > version_rec.upload_expires_at
    ):
        expired = await store.transition_upload_status(
            version_rec.id,
            from_status="pending",
            to_status="expired",
        )
        if expired is not None:
            await store.release_room_quota_reservation(room_id, version_rec.expected_size_bytes)
            if version_rec.pending_key:
                try:
                    await blob_store.delete_object(version_rec.pending_key)
                except Exception:
                    pass
        raise ConflictError("Upload reservation has expired.", code="UPLOAD_EXPIRED")

    # Race-safe atomic pending -> completing transition so DB tx never spans S3 I/O (§5.2).
    claimed = await store.transition_upload_status(
        version_rec.id,
        from_status="pending",
        to_status="completing",
    )
    if claimed is None:
        fresh = await store.get_artifact_version_by_id(version_rec.id)
        status = fresh.upload_status if fresh is not None else "unknown"
        raise ConflictError(
            f"Upload cannot be completed from status '{status}'.",
            code="UPLOAD_ALREADY_PROCESSED",
            details={"upload_status": status},
        )

    pending_key = claimed.pending_key
    committed = False
    artifact: ArtifactRecord | None = None

    try:
        if not pending_key:
            raise ValidationError(
                "Upload is missing staging object key.",
                code="MISSING_PENDING_KEY",
            )

        artifact = await store.get_artifact(claimed.artifact_id)
        if artifact is None or artifact.room_id != room_id:
            raise NotFoundError("Artifact not found.")

        meta = await blob_store.head_object(pending_key)
        if meta is None:
            raise ValidationError(
                "Uploaded object was not found in staging storage.",
                code="UPLOAD_OBJECT_MISSING",
            )

        if meta.content_length != claimed.expected_size_bytes:
            raise ValidationError(
                f"Uploaded object size ({meta.content_length} bytes) does not match "
                f"declared size ({claimed.expected_size_bytes} bytes).",
                code="UPLOAD_SIZE_MISMATCH",
                details={
                    "expected_size_bytes": claimed.expected_size_bytes,
                    "actual_size_bytes": meta.content_length,
                },
            )

        sample_bytes = b""
        if meta.content_length > 0:
            sample_end = min(meta.content_length - 1, 4095)
            sample_bytes = await blob_store.get_range(pending_key, 0, sample_end)

        classification = classify_and_verify_bytes(
            sample_bytes,
            declared_kind=artifact.kind,
            declared_mime=claimed.expected_mime_type,
            is_prefix_sample=(meta.content_length > 4096),
        )
        if classification.reclassified_markup and classification.kind != artifact.kind:
            raise ValidationError(
                f"Uploaded content sniffed as '{classification.kind}' markup; "
                f"must be uploaded with kind='{classification.kind}' instead of '{artifact.kind}'.",
                code="DISGUISED_MARKUP_REJECTED",
                details={
                    "declared_kind": artifact.kind,
                    "detected_kind": classification.kind,
                },
            )

        dst_key = _artifact_raw_key(room_id, artifact.id, claimed.version)
        safe_disposition = build_content_disposition(artifact.name, disposition="attachment")
        # Server-side CopyObject with MetadataDirective='REPLACE', octet-stream & attachment (§5.2).
        await blob_store.copy_object(
            pending_key,
            dst_key,
            content_type="application/octet-stream",
            content_disposition=safe_disposition,
        )

        content_digest = meta.etag or hashlib.sha256(sample_bytes).hexdigest()
        finalized = await store.finalize_artifact_version_upload(
            claimed.id,
            storage_key=dst_key,
            size_bytes=meta.content_length,
            content_sha256=content_digest,
            mime_type=classification.mime_type,
            processing_status="queued",
        )
        if finalized is None:
            raise ConflictError("Upload could not be finalized.", code="UPLOAD_FINALIZE_CONFLICT")
        committed = True
    except Exception:
        if not committed:
            await store.transition_upload_status(
                claimed.id,
                from_status="completing",
                to_status="failed",
            )
            await store.release_room_quota_reservation(room_id, claimed.expected_size_bytes)
            if pending_key:
                try:
                    await blob_store.delete_object(pending_key)
                except Exception:
                    pass
        kind_label = artifact.kind if artifact is not None else "unknown"
        UPLOAD_BYTES_TOTAL.labels(kind=kind_label, status="failed").inc(0)
        raise

    # Best-effort delete pending staging object after durable copy & DB commit.
    try:
        await blob_store.delete_object(pending_key)
    except Exception as exc:
        logger.warning("pending_object_delete_failed", key=pending_key, error=str(exc))

    job_type = _job_type_for_kind(artifact.kind)
    await store.enqueue_processing_job(
        room_id=room_id,
        artifact_id=artifact.id,
        artifact_version_id=claimed.id,
        job_type=job_type,
    )
    UPLOAD_BYTES_TOTAL.labels(kind=artifact.kind, status="ok").inc(meta.content_length)
    await store.record_audit_log(
        actor_subject=user.subject,
        action="artifact.upload_complete",
        resource_type="artifact",
        resource_id=str(artifact.id),
        metadata={
            "room_id": str(room_id),
            "version": claimed.version,
            "kind": artifact.kind,
            "size_bytes": meta.content_length,
            "job_type": job_type,
        },
        request_id=request_id or None,
    )

    refreshed = await store.get_artifact(artifact.id)
    assert refreshed is not None
    return await _build_artifact_detail(store, refreshed)


async def _do_revert_artifact(
    *,
    artifact: ArtifactRecord,
    body: RevertArtifactRequest,
    user: AuthenticatedUser,
    settings: WorkbenchSettings,
    store: Any,
    blob_store: BlobStore,
    request_id: str,
) -> ArtifactDetailResponse:
    target = await _resolve_uploaded_version(store, artifact, body.target_version)
    assert target.storage_key is not None

    reserved = await store.reserve_room_quota(artifact.room_id, target.size_bytes)
    if not reserved:
        raise QuotaExceededError("Room storage quota exceeded.", code="QUOTA_EXCEEDED")

    new_ver: ArtifactVersionRecord | None = None
    committed = False
    try:
        summary = body.change_summary or f"Reverted to v{target.version}"
        new_ver = await store.allocate_next_artifact_version(
            artifact_id=artifact.id,
            room_id=artifact.room_id,
            pending_key=None,
            storage_key=None,
            expected_size_bytes=target.size_bytes,
            expected_mime_type=target.expected_mime_type,
            created_by=user.subject,
            upload_status="completing",
            processing_status="queued",
            change_summary=summary,
            max_versions=settings.storage.max_versions_per_artifact,
        )
        dst_key = _artifact_raw_key(artifact.room_id, artifact.id, new_ver.version)
        safe_disp = build_content_disposition(artifact.name, disposition="attachment")
        await blob_store.copy_object(
            target.storage_key,
            dst_key,
            content_type="application/octet-stream",
            content_disposition=safe_disp,
        )
        finalized = await store.finalize_artifact_version_upload(
            new_ver.id,
            storage_key=dst_key,
            size_bytes=target.size_bytes,
            content_sha256=target.content_sha256 or "",
            mime_type=target.expected_mime_type,
            processing_status="queued",
        )
        if finalized is None:
            raise ConflictError("Failed to finalize artifact revert.", code="REVERT_FAILED")
        committed = True
    except Exception:
        if not committed:
            await store.release_room_quota_reservation(artifact.room_id, target.size_bytes)
            if new_ver is not None:
                await store.transition_upload_status(
                    new_ver.id,
                    from_status="completing",
                    to_status="failed",
                )
        raise

    await store.enqueue_processing_job(
        room_id=artifact.room_id,
        artifact_id=artifact.id,
        artifact_version_id=new_ver.id,
        job_type=_job_type_for_kind(artifact.kind),
    )
    await store.record_audit_log(
        actor_subject=user.subject,
        action="artifact.revert",
        resource_type="artifact",
        resource_id=str(artifact.id),
        metadata={
            "room_id": str(artifact.room_id),
            "target_version": target.version,
            "new_version": new_ver.version,
        },
        request_id=request_id or None,
    )
    refreshed = await store.get_artifact(artifact.id)
    assert refreshed is not None
    return await _build_artifact_detail(store, refreshed)


async def _do_soft_delete_artifact(
    *,
    artifact: ArtifactRecord,
    user: AuthenticatedUser,
    store: Any,
    request_id: str,
) -> Response:
    deleted = await store.soft_delete_artifact(artifact.id)
    if not deleted:
        raise NotFoundError("Artifact not found.")

    # Immediately enqueue high-priority delete_vectors job (§5.4).
    await store.enqueue_processing_job(
        room_id=artifact.room_id,
        artifact_id=artifact.id,
        artifact_version_id=None,
        job_type="delete_vectors",
        priority=DELETE_VECTORS_JOB_PRIORITY,
    )
    await store.record_audit_log(
        actor_subject=user.subject,
        action="artifact.soft_delete",
        resource_type="artifact",
        resource_id=str(artifact.id),
        metadata={"room_id": str(artifact.room_id), "name": artifact.name},
        request_id=request_id or None,
    )
    return Response(status_code=204)


async def _do_diff_artifact(
    *,
    artifact: ArtifactRecord,
    from_version: int,
    to_version: int,
    settings: WorkbenchSettings,
    store: Any,
    blob_store: BlobStore,
) -> ArtifactDiffResponse:
    if artifact.kind not in TEXT_LIKE_KINDS:
        raise ValidationError(
            "Unified diff is only supported for text/code/markup artifacts, "
            f"not '{artifact.kind}'.",
            code="DIFF_NOT_SUPPORTED_FOR_KIND",
        )
    v_from = await _resolve_uploaded_version(store, artifact, from_version)
    v_to = await _resolve_uploaded_version(store, artifact, to_version)
    assert v_from.storage_key is not None and v_to.storage_key is not None

    max_bytes = settings.storage.max_text_bytes
    from_bytes = await blob_store.get_bytes(v_from.storage_key, max_bytes=max_bytes)
    to_bytes = await blob_store.get_bytes(v_to.storage_key, max_bytes=max_bytes)

    from_lines = from_bytes.decode("utf-8", errors="replace").splitlines(keepends=True)
    to_lines = to_bytes.decode("utf-8", errors="replace").splitlines(keepends=True)

    diff_lines = list(
        difflib.unified_diff(
            from_lines,
            to_lines,
            fromfile=f"{artifact.name}@v{v_from.version}",
            tofile=f"{artifact.name}@v{v_to.version}",
        )
    )
    additions = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    deletions = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))

    return ArtifactDiffResponse(
        artifact_id=artifact.id,
        from_version=v_from.version,
        to_version=v_to.version,
        diff="".join(diff_lines),
        additions=additions,
        deletions=deletions,
    )


async def _do_download_artifact(
    *,
    artifact: ArtifactRecord,
    version: int | None,
    settings: WorkbenchSettings,
    store: Any,
    blob_store: BlobStore,
) -> Response:
    ver = await _resolve_uploaded_version(store, artifact, version)
    assert ver.storage_key is not None
    max_bytes = max(
        settings.storage.max_pdf_bytes,
        settings.storage.max_image_bytes,
        settings.storage.max_text_bytes,
    )
    raw_bytes = await blob_store.get_bytes(ver.storage_key, max_bytes=max_bytes)
    disposition = build_content_disposition(artifact.name, disposition="attachment")
    return Response(
        content=raw_bytes,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": disposition,
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": SANDBOXED_DOWNLOAD_CSP,
            "Cache-Control": "no-store",
        },
    )


# --- Routes: Room-Scoped Collections & Uploads ---


@router.get("/v1/rooms/{room_id}/artifacts", response_model=ArtifactListResponse)
async def list_room_artifacts(
    room_id: UUID,
    user: CurrentUserDep,
    store: StoreDep,
    kind: Annotated[ArtifactKind | None, Query()] = None,
    q: Annotated[str | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> ArtifactListResponse:
    """List active uploaded artifacts in a room (viewer+)."""
    await _require_room_role(store, room_id, user, "viewer", resource_label="Room")
    offset = _decode_offset_cursor(cursor)
    records: list[ArtifactRecord] = await store.list_room_artifacts(
        room_id,
        kind=kind,
        query=q,
        limit=limit + 1,
        offset=offset,
    )
    has_more = len(records) > limit
    page = records[:limit]
    items = [await _build_artifact_summary(store, art) for art in page]
    next_cursor = _encode_offset_cursor(offset + limit) if has_more else None
    return ArtifactListResponse(items=items, next_cursor=next_cursor)


@router.post(
    "/v1/rooms/{room_id}/artifacts",
    response_model=ArtifactDetailResponse,
    status_code=201,
    dependencies=[Depends(require_csrf)],
)
@router.post(
    "/v1/rooms/{room_id}/artifacts/inline",
    response_model=ArtifactDetailResponse,
    status_code=201,
    dependencies=[Depends(require_csrf)],
)
async def create_inline_artifact(
    room_id: UUID,
    body: InlineArtifactCreateRequest,
    user: CurrentUserDep,
    settings: SettingsDep,
    store: StoreDep,
    blob_store: BlobStoreDep,
    request_id: RequestIdDep,
) -> ArtifactDetailResponse:
    """Create or version a text/code/MD/HTML/SVG artifact inline (<= 2 MiB, editor+)."""
    return await _do_inline_upload(
        room_id=room_id,
        body=body,
        user=user,
        settings=settings,
        store=store,
        blob_store=blob_store,
        request_id=request_id,
    )


@router.post(
    "/v1/rooms/{room_id}/artifacts/uploads/init",
    response_model=UploadInitResponse,
    status_code=201,
    dependencies=[Depends(require_csrf)],
)
@router.post(
    "/v1/rooms/{room_id}/artifacts/upload-init",
    response_model=UploadInitResponse,
    status_code=201,
    dependencies=[Depends(require_csrf)],
)
async def init_artifact_upload(
    room_id: UUID,
    body: UploadInitRequest,
    user: CurrentUserDep,
    settings: SettingsDep,
    store: StoreDep,
    blob_store: BlobStoreDep,
) -> UploadInitResponse:
    """Step 1 of two-step presigned upload: reserve quota and issue 10-min SigV4 PUT (§5.2)."""
    return await _do_upload_init(
        room_id=room_id,
        body=body,
        user=user,
        settings=settings,
        store=store,
        blob_store=blob_store,
    )


@router.post(
    "/v1/rooms/{room_id}/artifacts/uploads/{upload_id}/complete",
    response_model=ArtifactDetailResponse,
    dependencies=[Depends(require_csrf)],
)
async def complete_artifact_upload_by_id(
    room_id: UUID,
    upload_id: UUID,
    user: CurrentUserDep,
    store: StoreDep,
    blob_store: BlobStoreDep,
    request_id: RequestIdDep,
    _body: UploadCompleteRequest | None = None,
) -> ArtifactDetailResponse:
    """Step 3 of presigned upload (TRD §8.2 path): verify HeadObject + magic bytes + CopyObject."""
    return await _do_upload_complete(
        room_id=room_id,
        version_id=upload_id,
        expected_artifact_id=None,
        user=user,
        store=store,
        blob_store=blob_store,
        request_id=request_id,
    )


@router.post(
    "/v1/rooms/{room_id}/artifacts/{artifact_id}/versions/{version_id}/complete",
    response_model=ArtifactDetailResponse,
    dependencies=[Depends(require_csrf)],
)
async def complete_artifact_version_upload(
    room_id: UUID,
    artifact_id: UUID,
    version_id: UUID,
    user: CurrentUserDep,
    store: StoreDep,
    blob_store: BlobStoreDep,
    request_id: RequestIdDep,
    _body: UploadCompleteRequest | None = None,
) -> ArtifactDetailResponse:
    """Step 3 of presigned upload (room/artifact/version path): verify + CopyObject + enqueue."""
    return await _do_upload_complete(
        room_id=room_id,
        version_id=version_id,
        expected_artifact_id=artifact_id,
        user=user,
        store=store,
        blob_store=blob_store,
        request_id=request_id,
    )


@router.post(
    "/v1/rooms/{room_id}/artifacts/search",
    response_model=RoomSearchResponse,
    dependencies=[Depends(require_csrf)],
)
async def search_room_artifacts_endpoint(
    room_id: UUID,
    body: RoomArtifactSearchRequest,
    user: CurrentUserDep,
    store: StoreDep,
    vector_store: VectorStoreDep,
) -> RoomSearchResponse:
    """Hybrid room-scoped artifact search combining Qdrant RoomVectorStore + Postgres FTS."""
    await _require_room_role(store, room_id, user, "viewer", resource_label="Room")
    return await search_room_artifacts_hybrid(
        store=store,
        vector_store=vector_store,
        room_id=room_id,
        query=body.query,
        artifact_ids=body.artifact_ids,
        limit=body.limit,
    )


# --- Routes: Single Artifact Operations (Both Room-Scoped and Direct Artifact-ID Paths) ---


@router.get("/v1/rooms/{room_id}/artifacts/{artifact_id}", response_model=ArtifactDetailResponse)
async def get_room_artifact(
    room_id: UUID,
    artifact_id: UUID,
    user: CurrentUserDep,
    store: StoreDep,
) -> ArtifactDetailResponse:
    """Get artifact metadata and version history within a room (viewer+)."""
    artifact = await _load_artifact_with_rbac(
        store, artifact_id, user, "viewer", expected_room_id=room_id
    )
    return await _build_artifact_detail(store, artifact)


@router.get("/v1/artifacts/{artifact_id}", response_model=ArtifactDetailResponse)
async def get_artifact(
    artifact_id: UUID,
    user: CurrentUserDep,
    store: StoreDep,
) -> ArtifactDetailResponse:
    """Get artifact metadata and version history by artifact_id (viewer+, anti-enumeration 404)."""
    artifact = await _load_artifact_with_rbac(store, artifact_id, user, "viewer")
    return await _build_artifact_detail(store, artifact)


@router.get(
    "/v1/artifacts/{artifact_id}/versions",
    response_model=ArtifactVersionsListResponse,
)
async def list_artifact_versions(
    artifact_id: UUID,
    user: CurrentUserDep,
    store: StoreDep,
) -> ArtifactVersionsListResponse:
    """List uploaded versions for an artifact (viewer+)."""
    artifact = await _load_artifact_with_rbac(store, artifact_id, user, "viewer")
    versions: list[ArtifactVersionRecord] = await store.list_artifact_versions(artifact.id)
    return ArtifactVersionsListResponse(versions=[_version_to_response(v) for v in versions])


@router.get(
    "/v1/rooms/{room_id}/artifacts/{artifact_id}/versions",
    response_model=ArtifactVersionsListResponse,
)
async def list_room_artifact_versions(
    room_id: UUID,
    artifact_id: UUID,
    user: CurrentUserDep,
    store: StoreDep,
) -> ArtifactVersionsListResponse:
    """List uploaded versions for a room artifact (viewer+)."""
    artifact = await _load_artifact_with_rbac(
        store, artifact_id, user, "viewer", expected_room_id=room_id
    )
    versions: list[ArtifactVersionRecord] = await store.list_artifact_versions(artifact.id)
    return ArtifactVersionsListResponse(versions=[_version_to_response(v) for v in versions])


@router.get("/v1/rooms/{room_id}/artifacts/{artifact_id}/content")
async def get_room_artifact_content(
    room_id: UUID,
    artifact_id: UUID,
    user: CurrentUserDep,
    store: StoreDep,
    blob_store: BlobStoreDep,
    version: Annotated[int | None, Query(ge=1)] = None,
    variant: Annotated[Literal["raw", "thumb"], Query()] = "raw",
    download: Annotated[bool, Query()] = False,
) -> JSONResponse:
    """Safe artifact content endpoint: JSON envelope for text/HTML/SVG; presigned GET for binary.

    NEVER serves raw `text/html` or `image/svg+xml` directly (§5.3).
    """
    artifact = await _load_artifact_with_rbac(
        store, artifact_id, user, "viewer", expected_room_id=room_id
    )
    ver = await _resolve_uploaded_version(store, artifact, version)
    assert ver.storage_key is not None

    if download:
        disposition = build_content_disposition(artifact.name, disposition="attachment")
        url = await blob_store.presign_get(
            ver.storage_key,
            response_content_type="application/octet-stream",
            response_content_disposition=disposition,
            expires_seconds=PRESIGN_GET_EXPIRES_SECONDS,
        )
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=PRESIGN_GET_EXPIRES_SECONDS)
        return JSONResponse(
            content={
                "mode": "presigned_download",
                "artifact_id": str(artifact.id),
                "version": ver.version,
                "kind": artifact.kind,
                "url": url,
                "expires_at": expires_at.isoformat(),
                "content_type": "application/octet-stream",
                "content_disposition": disposition,
            },
            media_type="application/json",
            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"},
        )

    if artifact.kind in TEXT_LIKE_KINDS:
        truncated = ver.size_bytes > MAX_INLINE_PREVIEW_BYTES
        if truncated:
            raw_bytes = await blob_store.get_range(
                ver.storage_key, 0, MAX_INLINE_PREVIEW_BYTES - 1
            )
        else:
            raw_bytes = await blob_store.get_bytes(
                ver.storage_key, max_bytes=MAX_INLINE_PREVIEW_BYTES
            )
        return _build_preview_json_response(
            artifact,
            ver,
            raw_bytes,
            truncated=truncated,
            extra={"mode": "inline_json"},
        )

    # PDF or raster image -> presigned GET URL.
    if variant == "thumb":
        if not ver.thumb_key:
            raise NotFoundError("Thumbnail is not available for this artifact version.")
        key = ver.thumb_key
        resp_ct = "image/webp"
        resp_disp = "inline"
    else:
        key = ver.storage_key
        resp_ct = "application/pdf" if artifact.kind == "pdf" else artifact.mime_type
        resp_disp = build_content_disposition(artifact.name, disposition="inline")

    url = await blob_store.presign_get(
        key,
        response_content_type=resp_ct,
        response_content_disposition=resp_disp,
        expires_seconds=PRESIGN_GET_EXPIRES_SECONDS,
    )
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=PRESIGN_GET_EXPIRES_SECONDS)
    return JSONResponse(
        content={
            "mode": "presigned_view",
            "artifact_id": str(artifact.id),
            "version": ver.version,
            "kind": artifact.kind,
            "variant": variant,
            "url": url,
            "expires_at": expires_at.isoformat(),
        },
        media_type="application/json",
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"},
    )


@router.get("/v1/artifacts/{artifact_id}/preview")
async def get_artifact_preview(
    artifact_id: UUID,
    user: CurrentUserDep,
    store: StoreDep,
    blob_store: BlobStoreDep,
    version: Annotated[int | None, Query(ge=1)] = None,
) -> JSONResponse:
    """Return JSON preview for text/code/MD/HTML/SVG (never raw text/html, §5.3, §8.2)."""
    artifact = await _load_artifact_with_rbac(store, artifact_id, user, "viewer")
    if artifact.kind not in TEXT_LIKE_KINDS:
        raise ValidationError(
            f"Text preview is not available for '{artifact.kind}'; use presign-view.",
            code="PREVIEW_NOT_AVAILABLE_FOR_KIND",
        )
    ver = await _resolve_uploaded_version(store, artifact, version)
    assert ver.storage_key is not None

    truncated = ver.size_bytes > MAX_INLINE_PREVIEW_BYTES
    if truncated:
        raw_bytes = await blob_store.get_range(ver.storage_key, 0, MAX_INLINE_PREVIEW_BYTES - 1)
    else:
        raw_bytes = await blob_store.get_bytes(ver.storage_key, max_bytes=MAX_INLINE_PREVIEW_BYTES)

    return _build_preview_json_response(artifact, ver, raw_bytes, truncated=truncated)


@router.get(
    "/v1/artifacts/{artifact_id}/presign-view",
    response_model=ArtifactPresignViewResponse,
)
async def presign_artifact_view(
    artifact_id: UUID,
    user: CurrentUserDep,
    store: StoreDep,
    blob_store: BlobStoreDep,
    version: Annotated[int | None, Query(ge=1)] = None,
    variant: Annotated[Literal["raw", "thumb"], Query()] = "raw",
) -> ArtifactPresignViewResponse:
    """Return short-lived presigned GET URL ONLY for PDFs and raster images (§5.3, §8.2)."""
    artifact = await _load_artifact_with_rbac(store, artifact_id, user, "viewer")
    if artifact.kind not in ("pdf", "image"):
        raise ForbiddenError(
            f"Direct presigned view is forbidden for '{artifact.kind}' artifacts; "
            "use the JSON /preview endpoint.",
            code="PRESIGN_VIEW_FORBIDDEN_FOR_KIND",
        )
    ver = await _resolve_uploaded_version(store, artifact, version)
    assert ver.storage_key is not None

    if variant == "thumb":
        if not ver.thumb_key:
            raise NotFoundError("Thumbnail is not available for this artifact version.")
        key = ver.thumb_key
        resp_ct = "image/webp"
        resp_disp = "inline"
    else:
        key = ver.storage_key
        resp_ct = "application/pdf" if artifact.kind == "pdf" else artifact.mime_type
        resp_disp = build_content_disposition(artifact.name, disposition="inline")

    url = await blob_store.presign_get(
        key,
        response_content_type=resp_ct,
        response_content_disposition=resp_disp,
        expires_seconds=PRESIGN_GET_EXPIRES_SECONDS,
    )
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=PRESIGN_GET_EXPIRES_SECONDS)
    return ArtifactPresignViewResponse(url=url, expires_at=expires_at)


@router.get("/v1/artifacts/{artifact_id}/download")
async def download_artifact(
    artifact_id: UUID,
    user: CurrentUserDep,
    settings: SettingsDep,
    store: StoreDep,
    blob_store: BlobStoreDep,
    version: Annotated[int | None, Query(ge=1)] = None,
) -> Response:
    """Download artifact bytes with strict attachment + sandboxed CSP headers (§5.3)."""
    artifact = await _load_artifact_with_rbac(store, artifact_id, user, "viewer")
    return await _do_download_artifact(
        artifact=artifact,
        version=version,
        settings=settings,
        store=store,
        blob_store=blob_store,
    )


@router.get("/v1/rooms/{room_id}/artifacts/{artifact_id}/download")
async def download_room_artifact(
    room_id: UUID,
    artifact_id: UUID,
    user: CurrentUserDep,
    settings: SettingsDep,
    store: StoreDep,
    blob_store: BlobStoreDep,
    version: Annotated[int | None, Query(ge=1)] = None,
) -> Response:
    """Download room artifact bytes with strict attachment + sandboxed CSP headers (§5.3)."""
    artifact = await _load_artifact_with_rbac(
        store, artifact_id, user, "viewer", expected_room_id=room_id
    )
    return await _do_download_artifact(
        artifact=artifact,
        version=version,
        settings=settings,
        store=store,
        blob_store=blob_store,
    )


@router.get(
    "/v1/rooms/{room_id}/artifacts/{artifact_id}/diff",
    response_model=ArtifactDiffResponse,
)
async def diff_room_artifact(
    room_id: UUID,
    artifact_id: UUID,
    from_version: Annotated[int, Query(ge=1)],
    to_version: Annotated[int, Query(ge=1)],
    user: CurrentUserDep,
    settings: SettingsDep,
    store: StoreDep,
    blob_store: BlobStoreDep,
) -> ArtifactDiffResponse:
    """Compute a unified diff between two versions of a text/code/markup room artifact."""
    artifact = await _load_artifact_with_rbac(
        store, artifact_id, user, "viewer", expected_room_id=room_id
    )
    return await _do_diff_artifact(
        artifact=artifact,
        from_version=from_version,
        to_version=to_version,
        settings=settings,
        store=store,
        blob_store=blob_store,
    )


@router.get(
    "/v1/artifacts/{artifact_id}/diff",
    response_model=ArtifactDiffResponse,
)
async def diff_artifact(
    artifact_id: UUID,
    from_version: Annotated[int, Query(ge=1)],
    to_version: Annotated[int, Query(ge=1)],
    user: CurrentUserDep,
    settings: SettingsDep,
    store: StoreDep,
    blob_store: BlobStoreDep,
) -> ArtifactDiffResponse:
    """Compute a unified diff between two versions of a text/code/markup artifact."""
    artifact = await _load_artifact_with_rbac(store, artifact_id, user, "viewer")
    return await _do_diff_artifact(
        artifact=artifact,
        from_version=from_version,
        to_version=to_version,
        settings=settings,
        store=store,
        blob_store=blob_store,
    )


@router.post(
    "/v1/rooms/{room_id}/artifacts/{artifact_id}/revert",
    response_model=ArtifactDetailResponse,
    dependencies=[Depends(require_csrf)],
)
async def revert_room_artifact(
    room_id: UUID,
    artifact_id: UUID,
    body: RevertArtifactRequest,
    user: CurrentUserDep,
    settings: SettingsDep,
    store: StoreDep,
    blob_store: BlobStoreDep,
    request_id: RequestIdDep,
) -> ArtifactDetailResponse:
    """Create a new version copying a previous version of a room artifact (editor+)."""
    artifact = await _load_artifact_with_rbac(
        store, artifact_id, user, "editor", expected_room_id=room_id
    )
    return await _do_revert_artifact(
        artifact=artifact,
        body=body,
        user=user,
        settings=settings,
        store=store,
        blob_store=blob_store,
        request_id=request_id,
    )


@router.post(
    "/v1/artifacts/{artifact_id}/revert",
    response_model=ArtifactDetailResponse,
    dependencies=[Depends(require_csrf)],
)
async def revert_artifact(
    artifact_id: UUID,
    body: RevertArtifactRequest,
    user: CurrentUserDep,
    settings: SettingsDep,
    store: StoreDep,
    blob_store: BlobStoreDep,
    request_id: RequestIdDep,
) -> ArtifactDetailResponse:
    """Create a new version copying a previous version of an artifact (editor+)."""
    artifact = await _load_artifact_with_rbac(store, artifact_id, user, "editor")
    return await _do_revert_artifact(
        artifact=artifact,
        body=body,
        user=user,
        settings=settings,
        store=store,
        blob_store=blob_store,
        request_id=request_id,
    )


@router.delete(
    "/v1/rooms/{room_id}/artifacts/{artifact_id}",
    status_code=204,
    dependencies=[Depends(require_csrf)],
)
async def delete_room_artifact(
    room_id: UUID,
    artifact_id: UUID,
    user: CurrentUserDep,
    store: StoreDep,
    request_id: RequestIdDep,
) -> Response:
    """Soft-delete a room artifact and immediately enqueue high-priority vector deletion (§5.4)."""
    artifact = await _load_artifact_with_rbac(
        store, artifact_id, user, "editor", expected_room_id=room_id
    )
    return await _do_soft_delete_artifact(
        artifact=artifact,
        user=user,
        store=store,
        request_id=request_id,
    )


@router.delete(
    "/v1/artifacts/{artifact_id}",
    status_code=204,
    dependencies=[Depends(require_csrf)],
)
async def delete_artifact(
    artifact_id: UUID,
    user: CurrentUserDep,
    store: StoreDep,
    request_id: RequestIdDep,
) -> Response:
    """Soft-delete an artifact and immediately enqueue high-priority vector deletion (§5.4)."""
    artifact = await _load_artifact_with_rbac(store, artifact_id, user, "editor")
    return await _do_soft_delete_artifact(
        artifact=artifact,
        user=user,
        store=store,
        request_id=request_id,
    )
