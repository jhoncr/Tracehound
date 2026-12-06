from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import BaseModel, Field

from workbench.agent.skills import DefaultSkillLoader, SkillLoader
from workbench.auth.dependencies import (
    get_current_user,
    get_store,
    require_csrf,
)
from workbench.core.errors import NotFoundError
from workbench.core.models import (
    AuthenticatedUser,
    SkillRecord,
    SkillVersionRecord,
    SkillVisibility,
)
from workbench.core.rbac import (
    require_room_access,
    require_skill_edit_access,
    require_skill_read_access,
)

router = APIRouter(tags=["skills"])


class CreateSkillRequest(BaseModel):
    skill_markdown: str = Field(..., min_length=1, max_length=131_072)
    visibility: SkillVisibility = "private"
    group_grants: list[str] = Field(default_factory=list)
    change_summary: str = Field(default="", max_length=500)


class UpdateSkillRequest(BaseModel):
    skill_markdown: str | None = Field(default=None, min_length=1, max_length=131_072)
    visibility: SkillVisibility | None = None
    group_grants: list[str] | None = None
    change_summary: str = Field(default="", max_length=500)


class SetRoomSkillsRequest(BaseModel):
    skill_ids: list[UUID] = Field(default_factory=list)


def _get_skill_loader(request: Request) -> SkillLoader:
    loader: SkillLoader | None = getattr(request.app.state, "skill_loader", None)
    if loader is None:
        loader = DefaultSkillLoader()
        request.app.state.skill_loader = loader
    return loader


def _serialize_skill_summary(skill: SkillRecord, group_grants: list[str]) -> dict[str, Any]:
    data = skill.model_dump(mode="json")
    data.pop("body_markdown", None)
    data["group_grants"] = group_grants
    return data


def _serialize_skill_detail(
    skill: SkillRecord,
    *,
    group_grants: list[str],
    versions: list[SkillVersionRecord] | None = None,
) -> dict[str, Any]:
    data = skill.model_dump(mode="json")
    data["group_grants"] = group_grants
    if versions is not None:
        data["versions"] = [v.model_dump(mode="json") for v in versions]
        if versions:
            data["raw_skill_markdown"] = versions[0].raw_skill_markdown
    return data


@router.get("/v1/skills")
async def list_skills(
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
    scope: str | None = Query(default=None),
    q: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
) -> dict[str, Any]:
    skills = await store.list_accessible_skills(
        user.subject,
        user.groups,
        scope=scope,
        query=q,
        limit=limit,
    )
    items: list[dict[str, Any]] = []
    for skill in skills:
        grants = await store.list_skill_group_grants(skill.id)
        items.append(_serialize_skill_summary(skill, grants))
    return {"items": items, "next_cursor": None}


@router.post(
    "/v1/skills",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_csrf)],
)
async def create_skill(
    request: Request,
    payload: CreateSkillRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> dict[str, Any]:
    loader = _get_skill_loader(request)
    parsed = loader.parse_skill_markdown(payload.skill_markdown)
    record = SkillRecord(
        slug=parsed.slug,
        name=parsed.name,
        description=parsed.description,
        body_markdown=parsed.body_markdown,
        tags=parsed.tags,
        allowed_tools=parsed.allowed_tools,
        owner_subject=user.subject,
        visibility=payload.visibility,
        is_org_curated=False,
        current_version=1,
    )
    created = await store.create_skill(
        record,
        raw_skill_markdown=payload.skill_markdown,
        group_grants=payload.group_grants,
        change_summary=payload.change_summary or "Initial version",
    )
    versions = await store.list_skill_versions(created.id)
    grants = await store.list_skill_group_grants(created.id)
    return _serialize_skill_detail(created, group_grants=grants, versions=versions)


@router.get("/v1/skills/{skill_id}")
async def get_skill(
    skill_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> dict[str, Any]:
    skill = await store.get_skill(skill_id)
    grants = await store.list_skill_group_grants(skill_id) if skill is not None else []
    resolved = require_skill_read_access(
        skill,
        user_subject=user.subject,
        user_groups=user.groups,
        skill_groups=grants,
    )
    versions = await store.list_skill_versions(resolved.id)
    return _serialize_skill_detail(resolved, group_grants=grants, versions=versions)


@router.get("/v1/skills/{skill_id}/versions")
async def list_skill_versions(
    skill_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> dict[str, Any]:
    skill = await store.get_skill(skill_id)
    grants = await store.list_skill_group_grants(skill_id) if skill is not None else []
    resolved = require_skill_read_access(
        skill,
        user_subject=user.subject,
        user_groups=user.groups,
        skill_groups=grants,
    )
    versions = await store.list_skill_versions(resolved.id)
    serialized = [v.model_dump(mode="json") for v in versions]
    return {"versions": serialized, "items": serialized}


async def _update_skill_impl(
    request: Request,
    skill_id: UUID,
    payload: UpdateSkillRequest,
    user: AuthenticatedUser,
    store: Any,
) -> dict[str, Any]:
    skill = await store.get_skill(skill_id)
    grants = await store.list_skill_group_grants(skill_id) if skill is not None else []
    resolved = require_skill_edit_access(
        skill,
        user_subject=user.subject,
        user_groups=user.groups,
        skill_groups=grants,
        is_admin=user.is_admin,
    )

    versions = await store.list_skill_versions(resolved.id)
    latest_raw = versions[0].raw_skill_markdown if versions else resolved.body_markdown

    if payload.skill_markdown is not None:
        loader = _get_skill_loader(request)
        parsed = loader.parse_skill_markdown(payload.skill_markdown)
        name = parsed.name
        description = parsed.description
        body_markdown = parsed.body_markdown
        tags = parsed.tags
        allowed_tools = parsed.allowed_tools
        raw_markdown = payload.skill_markdown
    else:
        name = resolved.name
        description = resolved.description
        body_markdown = resolved.body_markdown
        tags = list(resolved.tags)
        allowed_tools = list(resolved.allowed_tools)
        raw_markdown = latest_raw

    updated = await store.update_skill(
        resolved.id,
        name=name,
        description=description,
        body_markdown=body_markdown,
        tags=tags,
        allowed_tools=allowed_tools,
        raw_skill_markdown=raw_markdown,
        updated_by=user.subject,
        visibility=payload.visibility,
        group_grants=payload.group_grants,
        change_summary=payload.change_summary,
    )
    if updated is None:
        raise NotFoundError("Skill not found.")
    new_versions = await store.list_skill_versions(updated.id)
    new_grants = await store.list_skill_group_grants(updated.id)
    return _serialize_skill_detail(updated, group_grants=new_grants, versions=new_versions)


@router.put("/v1/skills/{skill_id}", dependencies=[Depends(require_csrf)])
async def put_skill(
    request: Request,
    skill_id: UUID,
    payload: UpdateSkillRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> dict[str, Any]:
    return await _update_skill_impl(request, skill_id, payload, user, store)


@router.patch("/v1/skills/{skill_id}", dependencies=[Depends(require_csrf)])
async def patch_skill(
    request: Request,
    skill_id: UUID,
    payload: UpdateSkillRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> dict[str, Any]:
    return await _update_skill_impl(request, skill_id, payload, user, store)


@router.delete(
    "/v1/skills/{skill_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_csrf)],
)
async def delete_skill(
    skill_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> Response:
    skill = await store.get_skill(skill_id)
    grants = await store.list_skill_group_grants(skill_id) if skill is not None else []
    resolved = require_skill_edit_access(
        skill,
        user_subject=user.subject,
        user_groups=user.groups,
        skill_groups=grants,
        is_admin=user.is_admin,
    )
    await store.delete_skill(resolved.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _require_room_editor(store: Any, room_id: UUID, user: AuthenticatedUser) -> None:
    room, effective = await store.resolve_room_role(room_id, user.subject, user.groups)
    if room is None or room.deleted_at is not None:
        raise NotFoundError("Room not found.")
    require_room_access(effective, "editor", resource_label="Room")


@router.put("/v1/rooms/{room_id}/skills", dependencies=[Depends(require_csrf)])
async def set_room_skills(
    room_id: UUID,
    payload: SetRoomSkillsRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> dict[str, Any]:
    await _require_room_editor(store, room_id, user)
    unique_ids: list[UUID] = []
    for sid in payload.skill_ids:
        if sid in unique_ids:
            continue
        skill = await store.get_skill(sid)
        grants = await store.list_skill_group_grants(sid) if skill is not None else []
        require_skill_read_access(
            skill,
            user_subject=user.subject,
            user_groups=user.groups,
            skill_groups=grants,
        )
        unique_ids.append(sid)

    saved = await store.set_room_skills(room_id, unique_ids, enabled_by=user.subject)
    return {"room_id": str(room_id), "skill_ids": [str(sid) for sid in saved]}


@router.post("/v1/rooms/{room_id}/skills/{skill_id}", dependencies=[Depends(require_csrf)])
async def enable_room_skill(
    room_id: UUID,
    skill_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> dict[str, Any]:
    await _require_room_editor(store, room_id, user)
    skill = await store.get_skill(skill_id)
    grants = await store.list_skill_group_grants(skill_id) if skill is not None else []
    require_skill_read_access(
        skill,
        user_subject=user.subject,
        user_groups=user.groups,
        skill_groups=grants,
    )
    current = await store.list_room_skills(room_id)
    ids = [s.id for s in current]
    if skill_id not in ids:
        ids.append(skill_id)
    saved = await store.set_room_skills(room_id, ids, enabled_by=user.subject)
    return {"room_id": str(room_id), "skill_ids": [str(sid) for sid in saved]}


@router.delete(
    "/v1/rooms/{room_id}/skills/{skill_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_csrf)],
)
async def disable_room_skill(
    room_id: UUID,
    skill_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> Response:
    await _require_room_editor(store, room_id, user)
    current = await store.list_room_skills(room_id)
    remaining = [s.id for s in current if s.id != skill_id]
    await store.set_room_skills(room_id, remaining, enabled_by=user.subject)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
