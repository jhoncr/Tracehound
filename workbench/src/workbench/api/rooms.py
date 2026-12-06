from __future__ import annotations

import base64
import json
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import BaseModel, Field

from workbench.auth.dependencies import (
    get_current_user,
    get_request_id,
    get_settings,
    get_store,
    get_vector_store,
    require_csrf,
)
from workbench.core.config import WorkbenchSettings
from workbench.core.errors import NotFoundError, ValidationError
from workbench.core.models import (
    AuthenticatedUser,
    RoomDetail,
    RoomGroupGrantRecord,
    RoomMemberRecord,
    RoomPinnedDocRecord,
    RoomRecord,
    RoomRole,
    RoomSummary,
    RoomVisibility,
)
from workbench.core.rbac import require_room_access, validate_group_grant_role
from workbench.storage.room_vector_store import RoomVectorStore

router = APIRouter(prefix="/v1/rooms", tags=["rooms"])


def _encode_offset_cursor(offset: int) -> str:
    raw = json.dumps({"offset": offset}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_offset_cursor(cursor: str | None) -> int:
    if not cursor:
        return 0
    padded = cursor + "=" * (-len(cursor) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        offset = int(payload["offset"])
        if offset < 0:
            raise ValueError("negative offset")
        return offset
    except Exception as exc:
        raise ValidationError("Invalid pagination cursor.", code="INVALID_CURSOR") from exc


class CreateRoomRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    system_instructions: str = Field(default="", max_length=16000)
    visibility: RoomVisibility = "private"
    default_search_scope: dict[str, Any] = Field(default_factory=dict)


class UpdateRoomRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    system_instructions: str | None = Field(default=None, max_length=16000)
    visibility: RoomVisibility | None = None
    default_search_scope: dict[str, Any] | None = None
    archived: bool | None = None


class AddMemberRequest(BaseModel):
    email_or_subject: str = Field(min_length=1, max_length=320)
    role: RoomRole = "viewer"


class UpdateMemberRequest(BaseModel):
    role: RoomRole


class AddGroupGrantRequest(BaseModel):
    okta_group: str = Field(min_length=1, max_length=255)
    role: str = Field(min_length=1, max_length=32)


class CreatePinRequest(BaseModel):
    parent_doc_id: str = Field(min_length=1, max_length=1024)
    title: str = Field(min_length=1, max_length=512)
    source_type: str = Field(min_length=1, max_length=128)
    url: str = Field(default="", max_length=2048)
    note: str = Field(default="", max_length=2000)


class RoomSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=1000)
    artifact_ids: list[UUID] | None = None
    limit: int = Field(default=10, ge=1, le=50)


async def _require_room(
    store: Any,
    room_id: UUID,
    user: AuthenticatedUser,
    required_role: RoomRole,
) -> tuple[RoomRecord, RoomRole]:
    room, effective_role = await store.resolve_room_role(room_id, user.subject, user.groups)
    resolved_role = require_room_access(
        effective_role,
        required_role,
        resource_label="Room",
    )
    assert room is not None
    return room, resolved_role


async def _build_room_detail(
    store: Any,
    room: RoomRecord,
    effective_role: RoomRole,
) -> RoomDetail:
    members = await store.list_room_members(room.id)
    skills = await store.list_room_skills(room.id)
    mcps = await store.list_room_mcp_servers(room.id)
    return RoomDetail(
        id=room.id,
        name=room.name,
        description=room.description,
        owner_subject=room.owner_subject,
        visibility=room.visibility,
        effective_role=effective_role,
        storage_quota_bytes=room.storage_quota_bytes,
        storage_used_bytes=room.storage_used_bytes,
        storage_reserved_bytes=room.storage_reserved_bytes,
        archived_at=room.archived_at,
        created_at=room.created_at,
        updated_at=room.updated_at,
        system_instructions=room.system_instructions,
        default_search_scope=dict(room.default_search_scope),
        member_count=len(members),
        enabled_skill_ids=[s.id for s in skills],
        enabled_mcp_server_ids=[m.id for m in mcps],
    )


async def _enrich_member(store: Any, member: RoomMemberRecord) -> RoomMemberRecord:
    if member.email is not None and member.display_name is not None:
        return member
    profile = await store.get_user_profile(member.user_subject)
    if profile is None:
        return member
    return member.model_copy(
        update={
            "email": member.email or profile.email,
            "display_name": member.display_name or profile.display_name,
        }
    )


@router.get("")
async def list_rooms(
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
    scope: Annotated[Literal["mine", "shared", "org_wide"] | None, Query()] = None,
    q: Annotated[str | None, Query()] = None,
    archived: Annotated[bool, Query()] = False,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> dict[str, Any]:
    """List rooms visible to the caller with effective RBAC role and cursor pagination (§8.2)."""
    offset = _decode_offset_cursor(cursor)
    rows: list[tuple[RoomRecord, RoomRole]] = await store.list_rooms_for_user(
        user.subject,
        user.groups,
        scope=scope,
        query=q,
        archived=archived,
        limit=limit + 1,
        offset=offset,
    )
    has_more = len(rows) > limit
    page = rows[:limit]
    items = [
        RoomSummary(
            id=room.id,
            name=room.name,
            description=room.description,
            owner_subject=room.owner_subject,
            visibility=room.visibility,
            effective_role=role,
            storage_quota_bytes=room.storage_quota_bytes,
            storage_used_bytes=room.storage_used_bytes,
            archived_at=room.archived_at,
            created_at=room.created_at,
            updated_at=room.updated_at,
        )
        for room, role in page
    ]
    next_cursor = _encode_offset_cursor(offset + limit) if has_more else None
    return {"items": items, "next_cursor": next_cursor}


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=RoomDetail,
    dependencies=[Depends(require_csrf)],
)
async def create_room(
    request: Request,
    payload: CreateRoomRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    settings: Annotated[WorkbenchSettings, Depends(get_settings)],
    store: Annotated[Any, Depends(get_store)],
) -> RoomDetail:
    """Create a new room owned by the authenticated caller (§8.2)."""
    room: RoomRecord = await store.create_room(
        name=payload.name.strip(),
        owner_subject=user.subject,
        description=payload.description,
        system_instructions=payload.system_instructions,
        visibility=payload.visibility,
        default_search_scope=payload.default_search_scope,
        storage_quota_bytes=settings.storage.default_room_quota_bytes,
    )
    await store.record_audit_log(
        actor_subject=user.subject,
        action="room.create",
        resource_type="room",
        resource_id=str(room.id),
        metadata={"name": room.name, "visibility": room.visibility},
        request_id=get_request_id(request) or None,
    )
    return await _build_room_detail(store, room, "owner")


@router.get("/{room_id}", response_model=RoomDetail)
async def get_room(
    room_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> RoomDetail:
    """Get room detail (viewer+; 404 anti-enumeration for non-members)."""
    room, role = await _require_room(store, room_id, user, "viewer")
    return await _build_room_detail(store, room, role)


@router.patch(
    "/{room_id}",
    response_model=RoomDetail,
    dependencies=[Depends(require_csrf)],
)
async def update_room(
    room_id: UUID,
    request: Request,
    payload: UpdateRoomRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> RoomDetail:
    """Update room settings, system instructions, visibility, or archive status (owner only)."""
    _room, role = await _require_room(store, room_id, user, "owner")
    updated: RoomRecord | None = await store.update_room(
        room_id,
        name=payload.name.strip() if payload.name is not None else None,
        description=payload.description,
        system_instructions=payload.system_instructions,
        visibility=payload.visibility,
        default_search_scope=payload.default_search_scope,
        archived=payload.archived,
    )
    if updated is None:
        raise NotFoundError("Room not found.")
    await store.record_audit_log(
        actor_subject=user.subject,
        action="room.update",
        resource_type="room",
        resource_id=str(room_id),
        metadata={
            "fields": sorted(payload.model_fields_set),
            "visibility": updated.visibility,
            "archived": updated.archived_at is not None,
        },
        request_id=get_request_id(request) or None,
    )
    return await _build_room_detail(store, updated, role)


@router.delete(
    "/{room_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_csrf)],
)
async def delete_room(
    room_id: UUID,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> Response:
    """Soft-delete room and immediately enqueue delete_vectors jobs for active artifacts (§5.4)."""
    await _require_room(store, room_id, user, "owner")
    artifacts = await store.list_room_artifacts(room_id, limit=1000)
    deleted = await store.soft_delete_room(room_id)
    if not deleted:
        raise NotFoundError("Room not found.")

    enqueued_jobs = 0
    for art in artifacts:
        await store.enqueue_processing_job(
            room_id=room_id,
            artifact_id=art.id,
            job_type="delete_vectors",
            priority=10,
        )
        enqueued_jobs += 1

    await store.record_audit_log(
        actor_subject=user.subject,
        action="room.delete",
        resource_type="room",
        resource_id=str(room_id),
        metadata={"enqueued_delete_vector_jobs": enqueued_jobs},
        request_id=get_request_id(request) or None,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Members & Okta Group Grants ---


@router.get("/{room_id}/members")
async def list_room_members(
    room_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> dict[str, Any]:
    """List explicit room members and Okta group grants (viewer+)."""
    await _require_room(store, room_id, user, "viewer")
    raw_members = await store.list_room_members(room_id)
    members = [await _enrich_member(store, m) for m in raw_members]
    group_grants = await store.list_room_group_grants(room_id)
    return {"members": members, "group_grants": group_grants}


@router.post(
    "/{room_id}/members",
    status_code=status.HTTP_201_CREATED,
    response_model=RoomMemberRecord,
    dependencies=[Depends(require_csrf)],
)
async def add_room_member(
    room_id: UUID,
    request: Request,
    payload: AddMemberRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> RoomMemberRecord:
    """Invite or update a room member by Okta subject or email via user_profiles (owner only)."""
    await _require_room(store, room_id, user, "owner")
    lookup = payload.email_or_subject.strip()
    target = await store.get_user_profile(lookup)
    if target is None:
        target = await store.get_user_profile_by_email(lookup)
    if target is None:
        raise NotFoundError(
            "User not found. Invited users must sign in to Workbench at least once.",
            code="USER_NOT_FOUND",
        )

    member: RoomMemberRecord = await store.upsert_room_member(
        room_id,
        target.subject,
        payload.role,
        added_by=user.subject,
    )
    enriched = member.model_copy(
        update={"email": target.email, "display_name": target.display_name}
    )
    await store.record_audit_log(
        actor_subject=user.subject,
        action="room.member.add",
        resource_type="room",
        resource_id=str(room_id),
        metadata={"target_subject": target.subject, "role": payload.role},
        request_id=get_request_id(request) or None,
    )
    return enriched


@router.patch(
    "/{room_id}/members/{subject}",
    response_model=RoomMemberRecord,
    dependencies=[Depends(require_csrf)],
)
async def update_room_member(
    room_id: UUID,
    subject: str,
    request: Request,
    payload: UpdateMemberRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> RoomMemberRecord:
    """Update a room member's role; enforces last-owner protection (owner only)."""
    await _require_room(store, room_id, user, "owner")
    existing = await store.get_room_member(room_id, subject)
    if existing is None:
        raise NotFoundError("Room member not found.")

    member: RoomMemberRecord = await store.upsert_room_member(
        room_id,
        subject,
        payload.role,
        added_by=user.subject,
    )
    enriched = await _enrich_member(store, member)
    await store.record_audit_log(
        actor_subject=user.subject,
        action="room.member.update",
        resource_type="room",
        resource_id=str(room_id),
        metadata={"target_subject": subject, "role": payload.role},
        request_id=get_request_id(request) or None,
    )
    return enriched


@router.delete(
    "/{room_id}/members/{subject}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_csrf)],
)
async def delete_room_member(
    room_id: UUID,
    subject: str,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> Response:
    """Remove a room member; rejects removing the last explicit owner (owner only)."""
    await _require_room(store, room_id, user, "owner")
    deleted = await store.delete_room_member(room_id, subject)
    if not deleted:
        raise NotFoundError("Room member not found.")

    await store.record_audit_log(
        actor_subject=user.subject,
        action="room.member.remove",
        resource_type="room",
        resource_id=str(room_id),
        metadata={"target_subject": subject},
        request_id=get_request_id(request) or None,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{room_id}/groups",
    status_code=status.HTTP_201_CREATED,
    response_model=RoomGroupGrantRecord,
    dependencies=[Depends(require_csrf)],
)
async def add_room_group_grant(
    room_id: UUID,
    request: Request,
    payload: AddGroupGrantRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> RoomGroupGrantRecord:
    """Grant an Okta group 'editor' or 'viewer' access to a room (owner only; never 'owner')."""
    await _require_room(store, room_id, user, "owner")
    validated_role = validate_group_grant_role(payload.role)
    grant: RoomGroupGrantRecord = await store.upsert_room_group_grant(
        room_id,
        payload.okta_group.strip(),
        validated_role,
        added_by=user.subject,
    )
    await store.record_audit_log(
        actor_subject=user.subject,
        action="room.group.grant",
        resource_type="room",
        resource_id=str(room_id),
        metadata={"okta_group": grant.okta_group, "role": grant.role},
        request_id=get_request_id(request) or None,
    )
    return grant


@router.delete(
    "/{room_id}/groups/{okta_group}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_csrf)],
)
async def delete_room_group_grant(
    room_id: UUID,
    okta_group: str,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> Response:
    """Revoke an Okta group grant from a room (owner only)."""
    await _require_room(store, room_id, user, "owner")
    deleted = await store.delete_room_group_grant(room_id, okta_group)
    if not deleted:
        raise NotFoundError("Group grant not found.")

    await store.record_audit_log(
        actor_subject=user.subject,
        action="room.group.revoke",
        resource_type="room",
        resource_id=str(room_id),
        metadata={"okta_group": okta_group},
        request_id=get_request_id(request) or None,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Pinned Tracehound Docs ---


@router.get("/{room_id}/pins")
async def list_room_pins(
    room_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> dict[str, list[RoomPinnedDocRecord]]:
    """List Tracehound documents pinned to a room (viewer+)."""
    await _require_room(store, room_id, user, "viewer")
    pins: list[RoomPinnedDocRecord] = await store.list_room_pins(room_id)
    return {"items": pins}


@router.post(
    "/{room_id}/pins",
    status_code=status.HTTP_201_CREATED,
    response_model=RoomPinnedDocRecord,
    dependencies=[Depends(require_csrf)],
)
async def create_room_pin(
    room_id: UUID,
    request: Request,
    payload: CreatePinRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> RoomPinnedDocRecord:
    """Pin a Tracehound document to a room (editor+)."""
    await _require_room(store, room_id, user, "editor")
    pin: RoomPinnedDocRecord = await store.create_room_pin(
        room_id=room_id,
        parent_doc_id=payload.parent_doc_id.strip(),
        title=payload.title.strip(),
        source_type=payload.source_type.strip(),
        url=payload.url.strip(),
        pinned_by=user.subject,
        note=payload.note,
    )
    await store.record_audit_log(
        actor_subject=user.subject,
        action="room.pin.create",
        resource_type="room",
        resource_id=str(room_id),
        metadata={"pin_id": str(pin.id), "parent_doc_id": pin.parent_doc_id},
        request_id=get_request_id(request) or None,
    )
    return pin


@router.delete(
    "/{room_id}/pins/{pin_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_csrf)],
)
async def delete_room_pin(
    room_id: UUID,
    pin_id: UUID,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> Response:
    """Unpin a Tracehound document from a room (editor+)."""
    await _require_room(store, room_id, user, "editor")
    deleted = await store.delete_room_pin(room_id, pin_id)
    if not deleted:
        raise NotFoundError("Pinned document not found.")

    await store.record_audit_log(
        actor_subject=user.subject,
        action="room.pin.delete",
        resource_type="room",
        resource_id=str(room_id),
        metadata={"pin_id": str(pin_id)},
        request_id=get_request_id(request) or None,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Room-Scoped Hybrid Artifact Search ---


@router.post("/{room_id}/search", dependencies=[Depends(require_csrf)])
async def search_room_artifacts(
    room_id: UUID,
    payload: RoomSearchRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
    vector_store: Annotated[RoomVectorStore, Depends(get_vector_store)],
) -> dict[str, Any]:
    """Room-scoped hybrid Qdrant + Postgres FTS artifact search with soft-delete filtering."""
    await _require_room(store, room_id, user, "viewer")

    active_artifacts = await store.list_room_artifacts(room_id, limit=1000)
    active_by_id = {a.id: a for a in active_artifacts if a.deleted_at is None}

    vector_hits = await vector_store.search(
        room_id,
        payload.query,
        artifact_ids=payload.artifact_ids,
        limit=payload.limit,
    )
    fts_hits = await store.search_room_artifacts_fts(
        room_id,
        payload.query,
        artifact_ids=payload.artifact_ids,
        limit=payload.limit,
    )

    merged: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, int, int | None]] = set()

    for hit in vector_hits:
        art = active_by_id.get(hit.artifact_id)
        if art is None or hit.version != art.current_version:
            continue
        key = (str(hit.artifact_id), hit.version, hit.chunk_index)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        merged.append(
            {
                "artifact_id": str(hit.artifact_id),
                "artifact_name": hit.artifact_name or art.name,
                "version": hit.version,
                "chunk_index": hit.chunk_index,
                "page_number": hit.page_number,
                "snippet": hit.text,
                "score": hit.score,
                "source": "vector",
            }
        )

    for fts in fts_hits:
        art_id = fts["artifact_id"]
        art = active_by_id.get(art_id)
        if art is None or int(fts["version"]) != art.current_version:
            continue
        if any(item["artifact_id"] == str(art_id) for item in merged):
            continue
        merged.append(
            {
                "artifact_id": str(art_id),
                "artifact_name": str(fts.get("artifact_name") or art.name),
                "version": int(fts["version"]),
                "chunk_index": 0,
                "page_number": None,
                "snippet": "",
                "score": float(fts.get("score", 0.0)),
                "source": "fts",
            }
        )

    merged.sort(key=lambda item: float(item["score"]), reverse=True)
    top_hits = merged[: payload.limit]
    return {"query": payload.query, "hits": top_hits, "items": top_hits}
